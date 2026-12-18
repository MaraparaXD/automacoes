"""Decide o que fazer com cada queda que ainda não gerou contato."""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta

from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.models import Client, Incident, Validation
from noc_automation.domain.enums import CauseType, IncidentState, Verdict
from noc_automation.domain.models import Assessment, Cause, HostKey
from noc_automation.domain.state_machine import PRE_CONTACT, WAITING
from noc_automation.providers.base import IndProvider, ProbeProvider
from noc_automation.services.contact import ContactService
from noc_automation.services.context import CycleContext, Journal
from noc_automation.services.correlation import CachedProbes, Correlator
from noc_automation.services.gates import Gate, ind_gate, monitoring_gate
from noc_automation.services.validation import ValidationTarget, assess

log = logging.getLogger("noc_automation.triage")
S = IncidentState
BucketKey = tuple[str, HostKey | None]
_ANALYST_ACTION = frozenset({"MANUAL_ATTENDANCE", "PREVIOUS_CONTACT"})


def bucket_key(cause: Cause) -> BucketKey:
    """Ocorrências com a mesma chave (e mesmo cliente) são tratadas juntas."""
    if not cause.certain:
        return (f"INCERTA:{cause.type}", None)
    if cause.root is not None:
        return ("RAIZ", cause.root)
    return (str(cause.type), None)


class TriageService:
    def __init__(
        self,
        ind: IndProvider,
        probes: ProbeProvider,
        contacts: ContactService,
        journal: Journal,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self.ind, self.probes, self.contacts = ind, probes, contacts
        self.journal, self.clock, self.settings = journal, clock, settings

    def run(self, ctx: CycleContext, probes: CachedProbes, correlator: Correlator) -> None:
        by_client: dict[int | None, list[Incident]] = defaultdict(list)
        for incident in list(ctx.active.values()):
            if incident.state not in PRE_CONTACT:
                continue
            with ctx.guard(f"elegibilidade de {incident.host.name}"):
                if self._eligible(ctx, incident):
                    by_client[incident.client_id].append(incident)
        # O agrupamento por cliente é a primeira barreira contra misturar clientes.
        for incidents in by_client.values():
            self._triage_client(ctx, incidents, probes, correlator)

    # --- Elegibilidade ---------------------------------------------------------------

    def _eligible(self, ctx: CycleContext, incident: Incident) -> bool:
        snap = ctx.snapshot_of(incident)
        if snap is None:
            self.journal.decide(
                ctx, incident, "HOST_MISSING", "host ausente na consulta ao monitoramento"
            )
            return False
        if not snap.is_out:
            return False  # recuperação ainda não confirmada
        if gate := monitoring_gate(ctx, snap, self.settings):
            self._suppress(ctx, incident, gate)
            return False
        elapsed = ctx.now - incident.continuous_since
        if elapsed < self.settings.down_threshold:
            if incident.state is not S.WAITING_THRESHOLD:
                self.journal.transition(
                    incident, S.WAITING_THRESHOLD, "queda inferior ao limite configurado"
                )
            self.journal.decide(
                ctx,
                incident,
                "WAITING_THRESHOLD",
                f"aguardando limite de {self.settings.down_threshold_minutes} minutos",
            )
            return False
        try:
            info = self.ind.get_host_info(incident.host.key)
        except Exception as exc:
            gate = Gate("IND_UNAVAILABLE", f"IND indisponível; não é seguro contatar ({exc})")
        else:
            incident.previous_tag = info.tag
            gate = ind_gate(ctx, snap, info, self.settings)
        if gate:
            self._suppress(ctx, incident, gate)
            return False
        return incident.next_attempt_at is None or incident.next_attempt_at <= ctx.now

    def _suppress(self, ctx: CycleContext, incident: Incident, gate: Gate) -> None:
        if incident.state is not S.SUPPRESSED:
            self.journal.transition(incident, S.SUPPRESSED, gate.reason)
        self.journal.decide(ctx, incident, gate.code, f"contato suspenso: {gate.reason}")
        # Quando a automação já agiria, registra a ação do colega e avisa o NOC N1.
        if (
            gate.code in _ANALYST_ACTION
            and ctx.now - incident.continuous_since >= self.settings.down_threshold
        ):
            self.contacts.notify_analyst_action(ctx, incident, gate.reason)

    # --- Validação e agrupamento -----------------------------------------------------

    def _triage_client(
        self,
        ctx: CycleContext,
        incidents: list[Incident],
        probes: CachedProbes,
        correlator: Correlator,
    ) -> None:
        client = incidents[0].client
        buckets: dict[BucketKey, list[tuple[Incident, Cause]]] = defaultdict(list)
        # Casos individuais primeiro: o estado de um host raiz precisa estar definido
        # antes de decidir sobre os hosts que dependem dele.
        for incident in incidents:
            with ctx.guard(f"validação de {incident.host.name}"):
                if client is None:
                    self.contacts.to_validating(incident)
                    reason = "host sem cliente cadastrado"
                    self.contacts.manual_review(ctx, None, [incident], None, "NO_CLIENT", reason)
                    continue
                assessment = self._validate(ctx, incident, client, probes, correlator)
                if assessment.cause is None:
                    self._handle_unconfirmed(ctx, incident, client, assessment)
                else:
                    buckets[bucket_key(assessment.cause)].append((incident, assessment.cause))
        for key, items in buckets.items():
            with ctx.guard(f"tratamento de {items[0][1].label}"):
                members = [incident for incident, _ in items]
                self._handle_bucket(ctx, client, key, members, items[0][1], correlator)

    def _validate(
        self,
        ctx: CycleContext,
        incident: Incident,
        client: Client,
        probes: CachedProbes,
        correlator: Correlator,
    ) -> Assessment:
        # Um host suprimido só sai desse estado se o resultado mudar a decisão.
        if incident.state not in (S.SUPPRESSED, S.VALIDATING):
            self.contacts.to_validating(incident)
            self.journal.decide(ctx, incident, "VALIDATING", "iniciando validações")
        snap = ctx.snapshot_of(incident)
        assessment = assess(ValidationTarget(ctx, incident.host, client, snap, probes, correlator))
        now = self.clock.now()
        incident.validated_at = now
        latest = {v.validator: (v.status, v.detail) for v in incident.validations}
        if any(latest.get(r.validator) != (r.status, r.detail) for r in assessment.results):
            for r in assessment.results:
                incident.validations.append(
                    Validation(at=now, validator=r.validator, status=r.status, detail=r.detail)
                )
            summary = ", ".join(f"{r.validator}={r.status}" for r in assessment.results)
            log.info("Host %s: validações (simuladas): %s", incident.host.name, summary)
            self.journal.decide(ctx, incident, assessment.verdict, assessment.reason)
        return assessment

    def _handle_unconfirmed(
        self, ctx: CycleContext, incident: Incident, client: Client, assessment: Assessment
    ) -> None:
        self.contacts.to_validating(incident)
        if assessment.verdict is Verdict.INCONCLUSIVE:
            own = Cause(CauseType.HOST, f"host {incident.host.name}", incident.host.key)
            self.contacts.manual_review(
                ctx, client, [incident], None, "INCONCLUSIVE", assessment.reason, suggest=own
            )
            return
        incident.validation_attempts += 1
        if incident.validation_attempts >= self.settings.validation_max_attempts:
            reason = (
                f"{assessment.reason}, mas o Checkmk mantém o estado DOWN após "
                f"{incident.validation_attempts} validações"
            )
            self.contacts.manual_review(
                ctx, client, [incident], None, "VALIDATION_CONFLICT", reason
            )
            return
        self.journal.transition(incident, S.VALIDATION_FAILED, assessment.reason)
        self.journal.decide(
            ctx,
            incident,
            f"REFUTED_{incident.validation_attempts}",
            f"cliente não contatado: {assessment.reason}; nova validação em "
            f"{self.settings.validation_retry_minutes} minutos",
        )
        incident.next_attempt_at = self.clock.now() + timedelta(
            minutes=self.settings.validation_retry_minutes
        )

    def _handle_bucket(
        self,
        ctx: CycleContext,
        client: Client,
        key: BucketKey,
        members: list[Incident],
        cause: Cause,
        correlator: Correlator,
    ) -> None:
        waiting: list[Incident] = []
        for other in ctx.active.values():
            snap = ctx.snapshot_of(other)
            if (
                other.client_id == client.id
                and other.state in WAITING
                and snap is not None
                and snap.is_out
                and (shared := correlator.shared_cause(other.host, snap)) is not None
                and bucket_key(shared) == key
            ):
                waiting.append(other)
                if not cause.is_shared:
                    cause = shared

        if not cause.certain:
            group = self.contacts.ensure_group(ctx, client, cause, members)
            self.contacts.manual_review(
                ctx,
                client,
                members,
                group,
                "UNCERTAIN_CAUSE",
                cause.label,
                suggest=cause,
                waiting=waiting,
            )
            return
        root = ctx.incident_for(cause.root) if cause.root else None
        if cause.root is None or root in members:
            # A causa compartilhada prevalece sobre a do próprio host raiz.
            for incident in members:
                shared = correlator.shared_cause(incident.host, ctx.snapshot_of(incident))
                if shared is not None:
                    cause = shared
                    break
            self.contacts.contact(ctx, client, cause, members, waiting, root)
        else:
            self._follow_root(ctx, client, cause, members, root)

    def _follow_root(
        self,
        ctx: CycleContext,
        client: Client,
        cause: Cause,
        members: list[Incident],
        root: Incident | None,
    ) -> None:
        """Hosts dependentes acompanham a situação do equipamento que causou a queda."""
        name = cause.root.name
        if root is None or root.state is S.MANUAL_REVIEW:
            detail = "está em análise humana" if root else "não tem ocorrência ativa"
            group = self.contacts.ensure_group(ctx, client, cause, members, root)
            reason = f"a causa provável ({name}) {detail}"
            self.contacts.manual_review(
                ctx, client, members, group, "ROOT_IN_REVIEW", reason, suggest=cause
            )
        elif root.contact_id is not None:
            self.contacts.contact(ctx, client, cause, members, [], root)
        elif root.state is S.SUPPRESSED:
            gate = Gate("ROOT_SUPPRESSED", f"causa provável {name}: {root.decision_reason}")
            for incident in members:
                self._suppress(ctx, incident, gate)
        elif root.state in (S.CONTACT_PENDING, S.CONTACT_FAILED) and root.next_attempt_at:
            self.contacts.hold(
                ctx, members, root.next_attempt_at, f"aguardando o contato referente a {name}"
            )
        else:
            for incident in members:
                self.contacts.to_validating(incident)
                self.journal.decide(
                    ctx, incident, "WAITING_ROOT", f"aguardando definição sobre {name}"
                )
