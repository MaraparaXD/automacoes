"""Fila de escritas simuladas no IND, com novas tentativas."""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import or_, select

from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.models import Incident, SimulatedAction
from noc_automation.domain.enums import ActionStatus, ActionType, NotificationKind
from noc_automation.logging_setup import DRY_RUN
from noc_automation.providers.base import IndProvider
from noc_automation.safety import require_simulated
from noc_automation.services.context import CycleContext, Journal
from noc_automation.services.notifications import NotificationService

log = logging.getLogger("noc_automation.ind")

_COMMENTS = (
    ActionType.IND_CONTACT_COMMENT,
    ActionType.IND_ANALYST_NOTE,
    ActionType.IND_RECOVERY_COMMENT,
    ActionType.IND_CLIENT_REPLY,
)


class IndActionService:
    def __init__(
        self,
        ind: IndProvider,
        notifications: NotificationService,
        journal: Journal,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self.ind, self.notifications = ind, notifications
        self.journal, self.clock, self.settings = journal, clock, settings

    def enqueue(
        self,
        ctx: CycleContext,
        incident: Incident,
        type_: ActionType,
        value: str,
        suffix: str = "",
    ) -> None:
        key = f"{type_}:{incident.id}" + (f":{suffix}" if suffix else "")
        if any(a.key == key for a in incident.actions):
            return
        incident.actions.append(
            SimulatedAction(
                key=key,
                type=type_,
                value=value,
                status=ActionStatus.PENDING,
                created_at=self.clock.now(),
            )
        )

    def process(self, ctx: CycleContext) -> None:
        pending = ctx.session.scalars(
            select(SimulatedAction)
            .where(
                SimulatedAction.status == ActionStatus.PENDING,
                or_(
                    SimulatedAction.next_attempt_at.is_(None),
                    SimulatedAction.next_attempt_at <= self.clock.now(),
                ),
            )
            .order_by(SimulatedAction.id)
        ).all()
        for action in pending:
            with ctx.guard(f"ação {action.key}"):
                self._execute(ctx, action)

    def _execute(self, ctx: CycleContext, action: SimulatedAction) -> None:
        require_simulated(self.ind)
        incident = action.incident
        action.attempts += 1
        try:
            done = self._apply(ctx, action)
        except Exception as exc:
            self._register_failure(ctx, action, exc)
            return
        action.last_error = None
        action.status = ActionStatus.DONE if done else ActionStatus.CANCELLED
        action.executed_at = self.clock.now() if done else None
        if done:
            text = {
                ActionType.IND_CONTACT_COMMENT: f"Comentário IND gerado: {action.value}",
                ActionType.IND_ANALYST_NOTE: f"Comentário IND gerado: {action.value}",
                ActionType.IND_RECOVERY_COMMENT: f"Comentário IND gerado: {action.value}",
                ActionType.IND_CLIENT_REPLY: f"Comentário IND gerado: {action.value}",
                ActionType.IND_TAG_UPDATE: f"Tag '{action.value}' sugerida",
                ActionType.IND_TAG_RESTORE: "Restauração da tag anterior sugerida: "
                + (f"'{action.value}'" if action.value else "sem tag"),
            }[action.type]
            # A tag é simulada mesmo quando o laboratório grava os comentários no Checkmk.
            real = action.type in _COMMENTS and not self.ind.simulated
            level = logging.INFO if real else DRY_RUN
            log.log(level, "%s: %s", incident.host.name, text, extra={"event": "ind_action"})
            self.journal.audit(ctx.session, f"{action.type}_DONE", text, incident)

    def _apply(self, ctx: CycleContext, action: SimulatedAction) -> bool:
        """Executa a escrita simulada. Devolve ``False`` se uma alteração manual a impediu."""
        incident, key = action.incident, action.incident.host.key
        if action.type in _COMMENTS:
            self.ind.add_comment(action.key, key, action.value)
            return True
        # Só altera a tag se ela ainda for a que a automação conhece.
        current = self.ind.get_host_info(key).tag
        if action.type is ActionType.IND_TAG_UPDATE:
            expected = incident.previous_tag
        else:
            expected = self.settings.contact_tag
        if current not in (expected, action.value or None):
            text = f"tag alterada manualmente para '{current}'; alteração preservada"
            log.info("Host %s: %s", incident.host.name, text)
            self.journal.audit(ctx.session, "MANUAL_TAG_PRESERVED", text, incident)
            action.last_error = text
            return False
        self.ind.update_tag(action.key, key, action.value)
        return True

    def _register_failure(
        self, ctx: CycleContext, action: SimulatedAction, error: Exception
    ) -> None:
        action.last_error = str(error)
        host = action.incident.host.name
        text = f"falha em {action.type} (tentativa {action.attempts}): {error}"
        log.warning("Host %s: %s", host, text)
        self.journal.audit(ctx.session, f"{action.type}_FAILED", text, action.incident)
        if action.attempts < self.settings.ind_max_attempts:
            action.next_attempt_at = self.clock.now() + timedelta(
                minutes=self.settings.ind_retry_minutes
            )
            return
        action.status = ActionStatus.FAILED
        alert = self.notifications.create(
            ctx,
            key=f"action-failed:{action.id}",
            kind=NotificationKind.ACTION_FAILED,
            body=f"[REGISTRO MANUAL NECESSÁRIO]\n\nHost: {action.incident.host.key}\n"
            f"Ação: {action.type}\nConteúdo: {action.value or '(sem tag)'}\nErro: {error}",
            incidents=[action.incident],
            client=action.incident.client,
        )
        self.notifications.dispatch(ctx, alert)
