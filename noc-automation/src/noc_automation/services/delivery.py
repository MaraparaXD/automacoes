"""Aplicação dos eventos do provedor (webhook) às notificações.

Os eventos chegam já autenticados (assinatura verificada pelo serviço de webhook) e são
gravados em ``provider_events``, que é a caixa de entrada durável da aplicação. Aqui cada
evento é aplicado uma única vez, em ordem de ocorrência, sem nunca retroceder o estado:

* ``delivered``/``read`` confirmam o contato (a primeira confirmação inicia o acompanhamento);
* ``sent`` apenas registra que a mensagem saiu do provedor;
* ``failed`` é falha definitiva, ignorada se a entrega já foi confirmada (evento atrasado);
* evento de mensagem ainda desconhecida aguarda; passado o prazo, é descartado como órfão;
* mensagem recebida do destinatário abre a janela de atendimento de 24 horas.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from noc_automation.clock import Clock
from noc_automation.db.models import ConversationWindow, Incident, Notification, ProviderEvent
from noc_automation.domain.enums import (
    AWAITING_DELIVERY,
    CONFIRMED_STATUSES,
    DELIVERY_RANK,
    ActionType,
    IncidentState,
    NotificationStatus,
)
from noc_automation.services.context import CycleContext, Journal
from noc_automation.services.ind_actions import IndActionService
from noc_automation.services.messages import MessageBuilder
from noc_automation.services.notifications import NotificationService

log = logging.getLogger("noc_automation.delivery")
Status = NotificationStatus

STATUS_EVENTS = {
    "sent": Status.SENT,
    "delivered": Status.DELIVERED,
    "read": Status.READ,
    "failed": Status.FAILED,
}
WINDOW = timedelta(hours=24)
BATCH = 500


def recipient_hash(number: str) -> str:
    """Identificador estável de um destinatário, sem guardar o telefone."""
    digits = "".join(ch for ch in number if ch.isdigit())
    # A Meta informa celulares brasileiros sem o nono dígito (55 + DDD + 8), mas o envio usa
    # o número completo (55 + DDD + 9 + 8). As duas formas são o mesmo destinatário.
    if len(digits) == 13 and digits.startswith("55") and digits[4] == "9":
        digits = digits[:4] + digits[5:]
    return hashlib.sha256(digits.encode()).hexdigest()


def record_provider_event(
    session: Session,
    *,
    event_id: str,
    kind: str,
    occurred_at: datetime,
    received_at: datetime,
    provider_message_id: str | None = None,
    status: str | None = None,
    error_code: str | None = None,
    error_title: str | None = None,
    sender_hash: str | None = None,
    text: str | None = None,
) -> bool:
    """Grava o evento na caixa de entrada. Devolve ``False`` se já havia sido gravado."""
    try:
        with session.begin_nested():
            session.add(
                ProviderEvent(
                    event_id=event_id[:200],
                    kind=kind,
                    provider_message_id=provider_message_id,
                    status=status,
                    occurred_at=occurred_at,
                    received_at=received_at,
                    error_code=error_code,
                    error_title=(error_title or None) and error_title[:300],
                    sender_hash=sender_hash,
                    text=(text or None) and text[:1000],
                )
            )
    except IntegrityError:
        return False
    return True


def conversation_window_open(session: Session, number: str, now: datetime) -> bool:
    """``True`` se o destinatário escreveu nas últimas 24 horas (texto livre permitido)."""
    window = session.get(ConversationWindow, recipient_hash(number))
    return window is not None and now - window.last_inbound_at < WINDOW


class DeliveryService:
    def __init__(
        self,
        notifications: NotificationService,
        journal: Journal,
        clock: Clock,
        orphan_after: timedelta = timedelta(hours=24),
        *,
        actions: IndActionService | None = None,
        messages: MessageBuilder | None = None,
    ) -> None:
        self.notifications, self.journal, self.clock = notifications, journal, clock
        self.actions, self.messages = actions, messages
        self.orphan_after = orphan_after

    def process_events(self, ctx: CycleContext) -> None:
        events = ctx.session.scalars(
            select(ProviderEvent)
            .where(ProviderEvent.processed_at.is_(None))
            .order_by(ProviderEvent.occurred_at, ProviderEvent.id)
            .limit(BATCH)
        ).all()
        for event in events:
            with ctx.guard(f"evento do provedor {event.event_id}"):
                outcome = self._apply(ctx, event)
                if outcome is None:
                    if ctx.now - event.received_at < self.orphan_after:
                        continue  # a mensagem pode ainda não ter sido gravada
                    outcome = "ORPHAN"
                event.processed_at = ctx.now
                event.outcome = outcome

    def _apply(self, ctx: CycleContext, event: ProviderEvent) -> str | None:
        if event.kind == "INBOUND":
            return self._inbound(ctx, event)
        notification = ctx.session.scalar(
            select(Notification).where(
                Notification.provider_message_id == event.provider_message_id
            )
        )
        if notification is None:
            return None
        target = STATUS_EVENTS.get(event.status or "")
        if target is None:
            return "IGNORED_STATUS"
        current = notification.status
        if target is Status.FAILED:
            return self._failed(ctx, notification, event)
        if current is Status.UNKNOWN:
            return self._late(ctx, notification, event, target)
        rank = DELIVERY_RANK.get(current)
        if rank is None:
            return "IGNORED_STATE"
        if DELIVERY_RANK[target] <= rank:
            if target in CONFIRMED_STATUSES and notification.delivered_at is None:
                notification.delivered_at = event.occurred_at
            return "IGNORED_NOT_NEWER"
        self.notifications.settle(ctx, notification, target, at=event.occurred_at)
        return "APPLIED"

    def _failed(self, ctx: CycleContext, notification: Notification, event: ProviderEvent) -> str:
        if notification.status in CONFIRMED_STATUSES or notification.status in (
            Status.FAILED,
            Status.CANCELLED,
        ):
            return "IGNORED_OUT_OF_ORDER"
        if (
            notification.status not in AWAITING_DELIVERY
            and notification.status is not Status.UNKNOWN
        ):
            return "IGNORED_STATE"
        detail = " ".join(part for part in (event.error_code, event.error_title) if part)
        self.notifications.settle(
            ctx,
            notification,
            Status.FAILED,
            f"falha informada pelo provedor: {detail or 'sem detalhe'}",
        )
        return "FAILED_APPLIED"

    def _late(
        self,
        ctx: CycleContext,
        notification: Notification,
        event: ProviderEvent,
        target: NotificationStatus,
    ) -> str:
        """Confirmação depois de a mensagem ter ido para análise humana.

        O estado da mensagem é corrigido e o fato auditado, mas a ocorrência não é retomada
        pela automação: quem a analisa decide, já sabendo que o cliente foi contatado.
        """
        if target not in CONFIRMED_STATUSES:
            return "IGNORED_LATE"
        notification.status = target
        notification.delivered_at = notification.delivered_at or event.occurred_at
        if target is Status.READ:
            notification.read_at = notification.read_at or event.occurred_at
        notification.last_error = None
        text = f"{notification.key}: entrega confirmada após o prazo ({target})"
        log.warning("Confirmação tardia: %s", text)
        self.journal.audit(ctx.session, "LATE_DELIVERY_CONFIRMATION", text, cycle_id=ctx.cycle_id)
        return "LATE_CONFIRMATION"

    def _inbound(self, ctx: CycleContext, event: ProviderEvent) -> str:
        if not event.sender_hash:
            return "IGNORED_INBOUND"
        window = ctx.session.get(ConversationWindow, event.sender_hash)
        if window is None:
            ctx.session.add(
                ConversationWindow(
                    recipient_hash=event.sender_hash, last_inbound_at=event.occurred_at
                )
            )
        elif event.occurred_at > window.last_inbound_at:
            window.last_inbound_at = event.occurred_at
        if event.text and self.actions and self.messages:
            self._register_reply(ctx, event)
        return "WINDOW_OPENED"

    def _register_reply(self, ctx: CycleContext, event: ProviderEvent) -> None:
        """Grava no IND a resposta do cliente, no host da ocorrência que ele está respondendo.

        O destinatário que escreve é o do contato mais recente ainda em acompanhamento (ou
        recuperado há pouco, se a resposta chegou logo depois da normalização).
        """
        followed = (
            IncidentState.MONITORING,
            IncidentState.FOLLOWUP_REQUIRED,
            IncidentState.FOLLOWUP_NOTIFIED,
        )
        incidents = ctx.session.scalars(
            select(Incident).where(
                Incident.contact_id.is_not(None),
                Incident.state.in_((*followed, IncidentState.RECOVERED)),
            )
        ).all()
        recent = event.occurred_at - timedelta(hours=2)
        candidates = [
            i
            for i in incidents
            if i.client is not None
            and recipient_hash(i.client.phone) == event.sender_hash
            and (i.state in followed or (i.recovered_at and i.recovered_at >= recent))
            and i.contacted_at is not None
            and i.contacted_at <= event.occurred_at
        ]
        if not candidates:
            self.journal.audit(
                ctx.session, "CLIENT_REPLY_UNMATCHED", "resposta sem ocorrência em acompanhamento"
            )
            return
        incident = max(candidates, key=lambda i: i.contacted_at)
        comment = self.messages.client_reply_comment(incident, event.text, event.occurred_at)
        self.actions.enqueue(
            ctx, incident, ActionType.IND_CLIENT_REPLY, comment, suffix=event.event_id
        )
        self.journal.audit(
            ctx.session,
            "CLIENT_REPLY_REGISTERED",
            f"resposta do cliente registrada no IND ({incident.host.name})",
            incident,
        )
