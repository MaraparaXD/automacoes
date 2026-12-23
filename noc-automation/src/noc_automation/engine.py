"""Ciclo de monitoramento: consulta, rastreia, decide, acompanha e encerra."""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from noc_automation import timeutils
from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.database import Database, acquire_lock, release_lock
from noc_automation.db.models import Host, Incident, IncidentGroup, Site
from noc_automation.domain.enums import (
    CauseType,
    CheckStatus,
    HostState,
    IncidentState,
    NotificationKind,
)
from noc_automation.domain.models import HostKey, HostSnapshot
from noc_automation.providers.base import (
    AlertProvider,
    IndProvider,
    MonitoringProvider,
    ProbeProvider,
    WhatsAppProvider,
)
from noc_automation.safety import require_simulated
from noc_automation.services.contact import ContactService
from noc_automation.services.context import CycleContext, Journal, LockLostError
from noc_automation.services.correlation import CachedProbes, Correlator
from noc_automation.services.delivery import DeliveryService
from noc_automation.services.ind_actions import IndActionService
from noc_automation.services.messages import MessageBuilder, MessageTemplates
from noc_automation.services.notifications import NotificationService
from noc_automation.services.recovery import RecoveryService
from noc_automation.services.triage import TriageService

log = logging.getLogger("noc_automation.engine")
S = IncidentState


@dataclass(frozen=True)
class Providers:
    monitoring: MonitoringProvider
    ind: IndProvider
    probes: ProbeProvider
    whatsapp: WhatsAppProvider
    alerts: AlertProvider


@dataclass
class CycleResult:
    executed: bool
    hosts: int = 0
    down: int = 0
    active: int = 0
    errors: int = 0
    states: Counter = field(default_factory=Counter)

    def __str__(self) -> str:
        if not self.executed:
            return "ciclo não executado"
        states = ", ".join(f"{k}={v}" for k, v in sorted(self.states.items())) or "nenhuma"
        return (
            f"{self.hosts} hosts, {self.down} indisponíveis, {self.active} ocorrências ativas "
            f"({states}), {self.errors} falhas"
        )


class NocEngine:
    def __init__(
        self, settings: Settings, clock: Clock, database: Database, providers: Providers
    ) -> None:
        for provider in vars(providers).values():
            require_simulated(provider)
        self.settings, self.clock, self.db, self.providers = settings, clock, database, providers
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.lease = timedelta(seconds=settings.lock_lease_seconds)

        self.journal = Journal(clock)
        messages = MessageBuilder(
            MessageTemplates(settings.message_templates_file),
            settings,
            simulated=providers.whatsapp.simulated,
        )
        self.notifications = NotificationService(
            providers.whatsapp, providers.alerts, self.journal, clock, settings
        )
        self.actions = IndActionService(
            providers.ind, self.notifications, self.journal, clock, settings
        )
        self.deliveries = DeliveryService(
            self.notifications, self.journal, clock, actions=self.actions, messages=messages
        )
        self.contacts = ContactService(
            self.notifications, self.actions, messages, self.journal, clock, settings
        )
        self.recovery = RecoveryService(
            self.actions, self.notifications, messages, self.journal, clock, settings
        )
        self.triage = TriageService(
            providers.ind, providers.probes, self.contacts, self.journal, clock, settings
        )

    # --- Ciclo -----------------------------------------------------------------------

    def run_cycle(self) -> CycleResult:
        started = self.clock.now()
        with self.db.session() as session:
            if not acquire_lock(session, self.owner, started, self.lease):
                log.warning("Outro processo está executando o ciclo; nada foi feito")
                return CycleResult(executed=False)
            self._renewed_at = time.monotonic()
            summary = "interrompido"
            try:
                result = self._cycle(session, started)
                summary = str(result)
                log.debug("Ciclo concluído: %s", summary, extra={"event": "cycle"})
                return result
            except LockLostError:
                log.error("A trava do ciclo foi perdida; ciclo abandonado")
                return CycleResult(executed=False, errors=1)
            except Exception:
                log.exception("Falha no ciclo; nova tentativa no próximo intervalo")
                return CycleResult(executed=False, errors=1)
            finally:
                session.rollback()
                release_lock(session, self.owner, started, self.clock.now(), summary)

    def _cycle(self, session: Session, now: datetime) -> CycleResult:
        sites = {s.name: s for s in self.providers.monitoring.fetch_sites()}
        snapshots = {h.key: h for h in self.providers.monitoring.fetch_hosts()}
        ctx = CycleContext(
            cycle_id=f"{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}",
            now=now,
            session=session,
            sites=sites,
            snapshots=snapshots,
            stale_after=timedelta(minutes=self.settings.stale_data_minutes),
            heartbeat=lambda: self._renew_lock(session),
        )
        self._load_hosts(ctx)
        ctx.active = {
            i.host_id: i
            for i in session.scalars(select(Incident).where(Incident.closed_at.is_(None)))
        }
        probes = CachedProbes(self.providers.probes)

        # Eventos do provedor primeiro: confirmação dentro do prazo vale mais que o vencimento.
        self.deliveries.process_events(ctx)
        self.notifications.resolve_in_doubt(ctx)
        self.notifications.expire_unconfirmed(ctx)
        self._check_sites(ctx)
        for snap in snapshots.values():
            with ctx.guard(f"host {snap.key}"):
                self._track(ctx, snap)
        self._touch(ctx)
        self._close_groups(ctx, probes)
        self.triage.run(ctx, probes, Correlator(ctx, probes, self.settings))
        self.contacts.process_followups(ctx)
        self.contacts.process_client_notices(ctx)
        self.actions.process(ctx)
        self.notifications.retry_internal(ctx)

        return CycleResult(
            executed=True,
            hosts=len(snapshots),
            down=sum(s.is_out for s in snapshots.values()),
            active=len(ctx.active),
            errors=ctx.errors,
            states=Counter(i.state for i in ctx.active.values()),
        )

    def _renew_lock(self, session: Session) -> None:
        """Renova a trava em ciclos longos, medindo o tempo real decorrido."""
        if time.monotonic() - self._renewed_at < self.lease.total_seconds() / 3:
            return
        if not acquire_lock(session, self.owner, self.clock.now(), self.lease):
            raise LockLostError
        self._renewed_at = time.monotonic()

    def _load_hosts(self, ctx: CycleContext) -> None:
        ctx.hosts = {h.key: h for h in ctx.session.scalars(select(Host))}
        unknown = [key for key in ctx.snapshots if key not in ctx.hosts]
        if not unknown:
            return
        sites = {s.name: s for s in ctx.session.scalars(select(Site))}
        for key in unknown:
            site = sites.setdefault(key.site, Site(name=key.site, alias=key.site))
            host = Host(site=site, name=key.name, services=[])
            ctx.session.add(host)
            ctx.hosts[key] = host
            log.warning("Host %s não consta no inventário; registrado sem cliente", key)
        ctx.session.commit()

    # --- Sites de monitoramento ------------------------------------------------------

    def _check_sites(self, ctx: CycleContext) -> None:
        for site in ctx.session.scalars(select(Site)).all():
            with ctx.guard(f"site {site.name}"):
                if ctx.site_alive(site.name):
                    if site.down_since is not None:
                        log.info("Site de monitoramento %s normalizado", site.name)
                        self.journal.audit(
                            ctx.session, "SITE_RECOVERED", site.name, cycle_id=ctx.cycle_id
                        )
                        site.down_since = None
                    continue
                if site.down_since is None:
                    site.down_since = ctx.now
                    log.warning("Site de monitoramento %s sem resposta", site.name)
                    self.journal.audit(ctx.session, "SITE_DOWN", site.name, cycle_id=ctx.cycle_id)
                grace = timedelta(minutes=self.settings.site_down_alert_minutes)
                key = f"site-down:{site.id}:{site.down_since:%Y%m%dT%H%M%S}"
                if ctx.now - site.down_since < grace or self.notifications.find(ctx, key):
                    continue
                hosts = sum(k.site == site.name for k in ctx.hosts)
                since = timeutils.full(site.down_since, self.settings.tz)
                alert = self.notifications.create(
                    ctx,
                    key=key,
                    kind=NotificationKind.SITE_DOWN,
                    body=f"[SITE DE MONITORAMENTO INDISPONÍVEL]\n\nSite: {site.name}\n"
                    f"Sem resposta desde: {since}\nHosts sem dados confiáveis: {hosts}\n\n"
                    "Nenhum cliente será contatado sobre hosts deste site até a normalização.",
                )
                self.notifications.dispatch(ctx, alert)

    # --- Rastreamento ----------------------------------------------------------------

    def _track(self, ctx: CycleContext, snap: HostSnapshot) -> None:
        host = ctx.hosts[snap.key]
        incident = ctx.active.get(host.id)
        if not snap.is_out:
            if incident is not None:
                self._track_up(ctx, incident, snap)
            return
        if incident is None:
            self._open(ctx, host, snap)
        elif snap.down_since > incident.continuous_since:
            self._track_new_fall(ctx, incident, host, snap)

    @staticmethod
    def _touch(ctx: CycleContext) -> None:
        """Registra de uma só vez quem foi visto indisponível neste ciclo."""
        with ctx.guard("atualização das ocorrências ativas"):
            for incident in ctx.active.values():
                snap = ctx.snapshot_of(incident)
                if snap is not None and snap.is_out and ctx.is_reliable(snap):
                    incident.last_seen_down_at = ctx.now
                    incident.up_seen_at = None

    def _open(self, ctx: CycleContext, host: Host, snap: HostSnapshot) -> None:
        known = ctx.session.scalar(
            select(Incident).where(
                Incident.host_id == host.id, Incident.down_since == snap.down_since
            )
        )
        if known is not None:
            log.debug("Host %s: queda já encerrada na ocorrência #%s", host.name, known.id)
            return
        incident = Incident(
            host=host,
            host_id=host.id,
            client=host.client,
            client_id=host.client_id,
            down_since=snap.down_since,
            continuous_since=snap.down_since,
            detected_at=ctx.now,
            last_seen_down_at=ctx.now,
            validation_attempts=0,
            review_round=0,
        )
        since = timeutils.hm(snap.down_since, self.settings.tz, ctx.now)
        self.journal.transition(incident, S.DOWN_DETECTED, f"{snap.state} desde {since}")
        ctx.session.add(incident)
        ctx.session.flush()
        ctx.active[host.id] = incident
        self.journal.decide(
            ctx, incident, "DOWN_DETECTED", f"identificado como {snap.state} desde {since}"
        )

    def _track_up(self, ctx: CycleContext, incident: Incident, snap: HostSnapshot) -> None:
        if not ctx.is_reliable(snap) or snap.is_flapping or snap.state is not HostState.UP:
            return
        incident.up_seen_at = snap.state_since
        if ctx.now - snap.state_since >= self.settings.recovery_stable:
            self.recovery.recover(ctx, incident, snap.state_since, "recuperação confirmada")
        else:
            self.journal.decide(
                ctx, incident, "RECOVERY_PENDING", "voltou a responder; confirmando estabilidade"
            )

    def _track_new_fall(
        self, ctx: CycleContext, incident: Incident, host: Host, snap: HostSnapshot
    ) -> None:
        """O host voltou e caiu de novo entre dois ciclos, ou com a aplicação parada."""
        up_since = incident.up_seen_at or incident.last_seen_down_at
        if snap.down_since - up_since > self.settings.recovery_stable and not snap.is_flapping:
            estimated = "" if incident.up_seen_at else " (horário estimado)"
            self.recovery.recover(
                ctx, incident, up_since, f"normalização anterior à nova queda{estimated}"
            )
            ctx.session.flush()
            self._open(ctx, host, snap)
            return
        incident.continuous_since = snap.down_since
        if incident.contacted_at is None:
            incident.next_attempt_at = None
        self.journal.decide(
            ctx,
            incident,
            "BRIEF_RECOVERY",
            "oscilação breve; contagem de indisponibilidade contínua reiniciada",
        )

    def _close_groups(self, ctx: CycleContext, probes: CachedProbes) -> None:
        """Fecha grupos cuja causa terminou, para que uma nova queda gere novo contato."""
        open_groups = ctx.session.scalars(
            select(IncidentGroup).where(IncidentGroup.closed_at.is_(None))
        ).all()
        for group in open_groups:
            with ctx.guard(f"grupo #{group.id}"):
                active = any(i.closed_at is None for i in group.incidents)
                if group.root_host is not None:
                    ongoing = self._root_is_out(ctx, group.root_host.key)
                elif group.cause_type is CauseType.VPN:
                    ongoing = probes.vpn(group.client).status is not CheckStatus.OK
                elif group.cause_type is CauseType.GATEWAY:
                    ongoing = probes.gateway(group.client).status is not CheckStatus.OK
                else:
                    ongoing = True
                if not active or not ongoing:
                    group.closed_at = ctx.now
                    text = f"grupo #{group.id} encerrado ({group.cause_label})"
                    log.info("Cliente %s: %s", group.client.name, text)
                    self.journal.audit(
                        ctx.session,
                        "GROUP_CLOSED",
                        text,
                        client_code=group.client.code,
                        cycle_id=ctx.cycle_id,
                    )

    @staticmethod
    def _root_is_out(ctx: CycleContext, key: HostKey) -> bool:
        return ctx.incident_for(key) is not None
