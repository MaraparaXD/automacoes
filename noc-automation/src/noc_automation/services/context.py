"""Estado de um ciclo e registro de decisões."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from noc_automation.clock import Clock
from noc_automation.db.models import AuditLog, Host, Incident, StateHistory
from noc_automation.domain.enums import IncidentState
from noc_automation.domain.models import HostKey, HostSnapshot, SiteStatus
from noc_automation.domain.state_machine import ensure_transition

log = logging.getLogger("noc_automation.engine")

ACTOR = "noc-automation"


class LockLostError(RuntimeError):
    """Outro processo assumiu o ciclo; este deve parar imediatamente."""


@dataclass
class CycleContext:
    cycle_id: str
    now: datetime
    session: Session
    sites: dict[str, SiteStatus]
    snapshots: dict[HostKey, HostSnapshot]
    stale_after: timedelta
    hosts: dict[HostKey, Host] = field(default_factory=dict)
    active: dict[int, Incident] = field(default_factory=dict)  # por host_id
    errors: int = 0
    heartbeat: Callable[[], None] = lambda: None

    @contextmanager
    def guard(self, what: str) -> Iterator[None]:
        """Isola uma etapa: confirma ao final ou desfaz e segue para a próxima."""
        self.heartbeat()
        try:
            yield
            self.session.commit()
        except LockLostError:
            raise
        except Exception:
            self.session.rollback()
            self.errors += 1
            log.exception("Falha em %s; será reavaliado no próximo ciclo", what)

    def site_alive(self, name: str) -> bool:
        status = self.sites.get(name)
        return status is not None and status.alive

    def is_stale(self, snap: HostSnapshot) -> bool:
        return self.now - snap.last_check > self.stale_after

    def is_reliable(self, snap: HostSnapshot) -> bool:
        return self.site_alive(snap.key.site) and not self.is_stale(snap)

    def snapshot_of(self, incident: Incident) -> HostSnapshot | None:
        return self.snapshots.get(incident.host.key)

    def incident_for(self, key: HostKey) -> Incident | None:
        host = self.hosts.get(key)
        return self.active.get(host.id) if host else None


class Journal:
    """Única porta para mudar o estado de uma ocorrência; registra log e auditoria."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock

    def transition(
        self, incident: Incident, target: IncidentState, reason: str, actor: str = ACTOR
    ) -> None:
        source = incident.state
        ensure_transition(source, target)
        incident.state = target
        incident.history.append(
            StateHistory(
                from_state=source, to_state=target, at=self.clock.now(), reason=reason, actor=actor
            )
        )
        log.debug(
            "Ocorrência #%s (%s): %s -> %s: %s",
            incident.id,
            incident.host.name,
            source,
            target,
            reason,
            extra=_extra(incident, event="transition"),
        )

    def decide(
        self,
        ctx: CycleContext,
        incident: Incident,
        code: str,
        reason: str,
        level: int = logging.INFO,
    ) -> None:
        """Registra a decisão. Repetições em ciclos seguidos ficam só no log em arquivo."""
        repeated = incident.decision_code == code
        log.log(
            logging.DEBUG if repeated else level,
            "Host %s: %s",
            incident.host.name,
            reason,
            extra=_extra(incident, event="decision", decision=code, cycle_id=ctx.cycle_id),
        )
        if not repeated:
            incident.decision_code = code
            incident.decision_reason = reason
            self.audit(ctx.session, code, reason, incident, cycle_id=ctx.cycle_id)

    def audit(
        self,
        session: Session,
        decision: str,
        reason: str,
        incident: Incident | None = None,
        *,
        client_code: str | None = None,
        cycle_id: str | None = None,
        actor: str = ACTOR,
    ) -> None:
        if incident is not None and incident.client is not None:
            client_code = incident.client.code
        session.add(
            AuditLog(
                at=self.clock.now(),
                cycle_id=cycle_id,
                incident_id=incident.id if incident else None,
                client_code=client_code,
                host=str(incident.host.key) if incident else None,
                decision=decision,
                reason=reason,
                actor=actor,
            )
        )


def _extra(incident: Incident, **fields: str) -> dict:
    return {
        "incident_id": incident.id,
        "host": incident.host.name,
        "site": incident.host.site.name,
        "client": incident.client.code if incident.client else None,
        **fields,
    }
