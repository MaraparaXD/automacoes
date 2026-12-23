"""Encerramento de ocorrências após a normalização."""

from __future__ import annotations

import logging
from datetime import datetime

from noc_automation import timeutils
from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.models import Incident
from noc_automation.domain.enums import (
    CONFIRMED_STATUSES,
    ActionStatus,
    ActionType,
    IncidentState,
    NotificationKind,
    NotificationStatus,
)
from noc_automation.services.contact import next_contact_window
from noc_automation.services.context import CycleContext, Journal
from noc_automation.services.ind_actions import IndActionService
from noc_automation.services.messages import MessageBuilder
from noc_automation.services.notifications import NotificationService

log = logging.getLogger("noc_automation.recovery")

_CANCELLABLE = (
    NotificationStatus.SCHEDULED,
    NotificationStatus.PENDING,
    NotificationStatus.FAILED,
)


class RecoveryService:
    def __init__(
        self,
        actions: IndActionService,
        notifications: NotificationService,
        messages: MessageBuilder,
        journal: Journal,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self.actions, self.messages, self.journal = actions, messages, journal
        self.clock, self.settings = clock, settings
        self.notifications = notifications

    def recover(
        self, ctx: CycleContext, incident: Incident, recovered_at: datetime, reason: str
    ) -> None:
        incident.recovered_at = max(recovered_at, incident.down_since)
        elapsed = incident.recovered_at - incident.down_since
        incident.duration_seconds = int(elapsed.total_seconds())
        self.journal.transition(incident, IncidentState.RECOVERED, reason)
        self.journal.decide(
            ctx,
            incident,
            "RECOVERED",
            f"normalizado às {timeutils.hm(incident.recovered_at, self.settings.tz)} "
            f"após {timeutils.duration(elapsed)}; {reason}",
        )
        self._cancel_notifications(ctx, incident)
        self._register_in_ind(ctx, incident)
        self.close(incident, "ocorrência encerrada após normalização")
        ctx.active.pop(incident.host_id, None)
        self._schedule_client_notice(ctx, incident)

    def close(self, incident: Incident, reason: str, **kwargs: str) -> None:
        self.journal.transition(incident, IncidentState.CLOSED, reason, **kwargs)
        incident.closed_at = self.clock.now()
        incident.next_attempt_at = None

    def _cancel_notifications(self, ctx: CycleContext, incident: Incident) -> None:
        for notification in list(incident.notifications):
            if notification.status not in _CANCELLABLE:
                continue
            others = [
                i for i in notification.incidents if i is not incident and i.closed_at is None
            ]
            if others:
                notification.incidents.remove(incident)
                continue
            notification.status = NotificationStatus.CANCELLED
            text = f"{notification.key} cancelada por normalização"
            log.info("Host %s: notificação %s", incident.host.name, text)
            self.journal.audit(ctx.session, "NOTIFICATION_CANCELLED", text, incident)

    def _schedule_client_notice(self, ctx: CycleContext, incident: Incident) -> None:
        """Avisa o cliente quando TODOS os hosts do mesmo contato voltaram a comunicar."""
        contact = incident.contact
        if contact is None or contact.status not in CONFIRMED_STATUSES:
            return
        if any(i.closed_at is None for i in contact.incidents):
            log.info(
                "Host %s: aviso de normalização aguarda os demais hosts do contato",
                incident.host.name,
            )
            return
        key = f"recovery:{contact.id}"
        if self.notifications.find(ctx, key) is not None:
            return
        opens_at = next_contact_window(contact.client, self.clock.now(), self.settings.tz)
        if opens_at is None:
            return
        notice = self.notifications.create(
            ctx,
            key=key,
            kind=NotificationKind.CLIENT_RECOVERY,
            incidents=list(contact.incidents),
            client=contact.client,
            group=incident.group,
            status=NotificationStatus.SCHEDULED,
        )
        notice.contact_id = contact.id
        notice.scheduled_for = opens_at

    def _register_in_ind(self, ctx: CycleContext, incident: Incident) -> None:
        if incident.contacted_at is None:
            return  # nada foi registrado no IND para esta queda
        self.actions.enqueue(
            ctx,
            incident,
            ActionType.IND_RECOVERY_COMMENT,
            self.messages.recovery_comment(incident),
        )
        update = next((a for a in incident.actions if a.type is ActionType.IND_TAG_UPDATE), None)
        if update is None:
            return
        if update.status is ActionStatus.DONE:
            self.actions.enqueue(
                ctx, incident, ActionType.IND_TAG_RESTORE, incident.previous_tag or ""
            )
        elif update.status is ActionStatus.PENDING:
            update.status = ActionStatus.CANCELLED
