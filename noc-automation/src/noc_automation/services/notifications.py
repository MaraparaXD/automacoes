"""Envio de mensagens com garantia de no máximo uma entrega por chave.

Ordem: grava a intenção (PENDING), reserva (SENDING), chama o provedor e grava o resultado.
Se o processo cair após a reserva, o ciclo seguinte pergunta ao provedor o que aconteceu em
vez de reenviar.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from sqlalchemy import select, update

from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.models import Client, Incident, IncidentGroup, Notification
from noc_automation.domain.enums import (
    AWAITING_DELIVERY,
    CLIENT_KINDS,
    CONFIRMED_STATUSES,
    Channel,
    NotificationKind,
    NotificationStatus,
)
from noc_automation.logging_setup import DRY_RUN, mask_contact
from noc_automation.providers.base import (
    AlertProvider,
    DeliveryError,
    DeliveryStatus,
    MessageProvider,
    RetryableDeliveryError,
    WhatsAppProvider,
)
from noc_automation.safety import require_simulated
from noc_automation.services.context import CycleContext, Journal

log = logging.getLogger("noc_automation.notifications")

INTERNAL_RECIPIENT = "equipe-noc"
Handler = Callable[[CycleContext, Notification], None]
Status = NotificationStatus


def client_recipient(client: Client) -> str | None:
    if client.preferred_channel is Channel.WHATSAPP_GROUP:
        return client.group_ref
    return client.phone


class NotificationService:
    def __init__(
        self,
        whatsapp: WhatsAppProvider,
        alerts: AlertProvider,
        journal: Journal,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self.whatsapp, self.alerts = whatsapp, alerts
        self.journal, self.clock = journal, clock
        self.contact_retry = timedelta(minutes=settings.contact_retry_minutes)
        self.contact_max_attempts = settings.contact_max_attempts
        self.alert_max_attempts = settings.alert_max_attempts
        self.confirmation_timeout = timedelta(minutes=settings.delivery_confirmation_minutes)
        # Reação ao resultado do envio, executada na mesma transação que o registra.
        self.handlers: dict[NotificationKind, Handler] = {}

    def find(self, ctx: CycleContext, key: str) -> Notification | None:
        return ctx.session.scalar(select(Notification).where(Notification.key == key))

    def create(
        self,
        ctx: CycleContext,
        *,
        key: str,
        kind: NotificationKind,
        body: str = "",
        incidents: Sequence[Incident] = (),
        client: Client | None = None,
        group: IncidentGroup | None = None,
        status: NotificationStatus = Status.PENDING,
    ) -> Notification:
        channel, recipient = Channel.INTERNAL, INTERNAL_RECIPIENT
        if kind in CLIENT_KINDS:
            channel = client.preferred_channel
            recipient = mask_contact(client_recipient(client))
        notification = Notification(
            key=key,
            kind=kind,
            channel=channel,
            recipient=recipient,
            client_id=client.id if client else None,
            group_id=group.id if group else None,
            body=body,
            status=status,
            created_at=self.clock.now(),
            incidents=list(incidents),
        )
        ctx.session.add(notification)
        ctx.session.flush()
        return notification

    def dispatch(self, ctx: CycleContext, notification: Notification) -> None:
        provider = self._provider(notification)
        require_simulated(provider)
        recipient = INTERNAL_RECIPIENT
        if notification.channel is not Channel.INTERNAL:
            recipient = client_recipient(ctx.session.get(Client, notification.client_id))
        ctx.session.flush()
        claimed = ctx.session.execute(
            update(Notification)
            .where(
                Notification.id == notification.id,
                Notification.status.in_([Status.PENDING, Status.FAILED]),
                Notification.attempts < self._max_attempts(notification),
            )
            .values(
                status=Status.SENDING,
                attempts=Notification.attempts + 1,
                last_attempt_at=self.clock.now(),
            )
            .execution_options(synchronize_session=False)
        )
        ctx.session.commit()
        ctx.session.refresh(notification, ["status", "attempts", "last_attempt_at"])
        if claimed.rowcount != 1:
            return
        try:
            provider_message_id = provider.send(notification.key, recipient, notification.body)
        except RetryableDeliveryError as exc:
            self.settle(ctx, notification, Status.FAILED, str(exc))
            if exc.retry_after is not None:
                notification.next_attempt_at = max(
                    notification.next_attempt_at,
                    self.clock.now() + exc.retry_after,
                )
                ctx.session.commit()
        except DeliveryError as exc:
            self.settle(ctx, notification, Status.UNKNOWN, str(exc))
        except Exception as exc:
            # Resultado desconhecido: permanece SENDING e é resolvido no próximo ciclo.
            log.warning("Envio sem confirmação (%s): %s", notification.key, exc)
            notification.last_error = str(exc)
            for incident in notification.incidents:
                incident.next_attempt_at = self.clock.now() + self.contact_retry
            ctx.session.commit()
        else:
            if provider_message_id:
                # O aceite HTTP não é entrega: aguarda o evento do provedor (webhook).
                notification.provider_message_id = provider_message_id
                self.settle(ctx, notification, Status.ACCEPTED)
            else:
                # Provedor simulado: sem identificador, a entrega é imediata.
                self.settle(ctx, notification, Status.DELIVERED)

    def expire_unconfirmed(self, ctx: CycleContext) -> None:
        """Mensagem aceita que não foi confirmada no prazo vai para análise humana.

        Nunca é reenviada: a entrega é desconhecida e uma segunda mensagem poderia duplicá-la.
        """
        limit = self.confirmation_timeout
        waiting = ctx.session.scalars(
            select(Notification).where(Notification.status.in_(AWAITING_DELIVERY))
        ).all()
        for notification in waiting:
            since = notification.accepted_at or notification.sent_at or notification.last_attempt_at
            if since is None or ctx.now - since < limit:
                continue
            with ctx.guard(f"prazo de confirmação {notification.key}"):
                minutes = int(limit.total_seconds() // 60)
                self.settle(
                    ctx,
                    notification,
                    Status.UNKNOWN,
                    f"entrega não confirmada em {minutes} min; análise humana necessária",
                )

    def resolve_in_doubt(self, ctx: CycleContext) -> None:
        """Resolve envios interrompidos por queda do processo ou falta de resposta."""
        pending = ctx.session.scalars(
            select(Notification).where(Notification.status == Status.SENDING)
        ).all()
        for notification in pending:
            with ctx.guard(f"conferência do envio {notification.key}"):
                found = self._provider(notification).lookup(notification.key)
                log.warning("Envio interrompido (%s): provedor informa %s", notification.key, found)
                if found is DeliveryStatus.DELIVERED:
                    self.settle(ctx, notification, Status.DELIVERED)
                elif found is DeliveryStatus.ACCEPTED:
                    notification.status = Status.ACCEPTED
                    notification.accepted_at = self.clock.now()
                    notification.sent_at = notification.last_attempt_at
                    notification.next_attempt_at = None
                    ctx.session.commit()
                elif found is DeliveryStatus.NOT_FOUND:
                    self.settle(ctx, notification, Status.FAILED, "envio interrompido")
                else:
                    self.settle(ctx, notification, Status.UNKNOWN, "entrega não confirmada")

    def retry_internal(self, ctx: CycleContext) -> None:
        exhausted = ctx.session.scalars(
            select(Notification).where(
                Notification.channel == Channel.INTERNAL,
                Notification.status == Status.FAILED,
                Notification.attempts >= self.alert_max_attempts,
                Notification.next_attempt_at <= self.clock.now(),
            )
        ).all()
        for notification in exhausted:
            with ctx.guard(f"revisão do alerta interno {notification.key}"):
                self.settle(
                    ctx,
                    notification,
                    Status.UNKNOWN,
                    "limite de tentativas atingido; revisão humana necessária",
                )
        pending = ctx.session.scalars(
            select(Notification).where(
                Notification.channel == Channel.INTERNAL,
                Notification.status.in_([Status.PENDING, Status.FAILED]),
                (
                    Notification.next_attempt_at.is_(None)
                    | (Notification.next_attempt_at <= self.clock.now())
                ),
                Notification.attempts < self.alert_max_attempts,
            )
        ).all()
        for notification in pending:
            with ctx.guard(f"alerta interno {notification.key}"):
                self.dispatch(ctx, notification)

    def _max_attempts(self, notification: Notification) -> int:
        internal = notification.channel is Channel.INTERNAL
        return self.alert_max_attempts if internal else self.contact_max_attempts

    def _provider(self, notification: Notification) -> MessageProvider:
        return self.alerts if notification.channel is Channel.INTERNAL else self.whatsapp

    def settle(
        self,
        ctx: CycleContext,
        notification: Notification,
        status: NotificationStatus,
        error: str | None = None,
        *,
        at: datetime | None = None,
    ) -> None:
        """Grava o resultado. ``at`` é o horário do fato, quando o provedor o informa."""
        now = self.clock.now()
        internal = notification.channel is Channel.INTERNAL
        notification.status = status
        notification.last_error = error
        # Em um envio interrompido, vale o horário da tentativa, não o da conferência.
        if status in AWAITING_DELIVERY or status in CONFIRMED_STATUSES:
            notification.sent_at = notification.sent_at or notification.last_attempt_at
        if status is Status.ACCEPTED:
            notification.accepted_at = notification.accepted_at or now
        if status in CONFIRMED_STATUSES:
            notification.delivered_at = (
                notification.delivered_at or at or notification.last_attempt_at
            )
        if status is Status.READ:
            notification.read_at = notification.read_at or at or now
        notification.next_attempt_at = (
            now + self._retry_delay(notification.attempts) if status is Status.FAILED else None
        )
        if status is Status.ACCEPTED:
            log.info("Provedor aceitou %s; aguardando confirmação de entrega", notification.key)
        elif status in AWAITING_DELIVERY:
            log.info("Provedor informa %s para %s", status, notification.key)
        elif status in CONFIRMED_STATUSES and internal:
            log.warning("%s", notification.body)
        elif status in CONFIRMED_STATUSES:
            channel = "grupo" if notification.channel is Channel.WHATSAPP_GROUP else "individual"
            simulated = self.whatsapp.simulated
            log.log(
                DRY_RUN if simulated else logging.INFO,
                "WhatsApp simulado (%s, %s). NENHUMA mensagem real foi enviada:\n%s"
                if simulated
                else "WhatsApp REAL com entrega confirmada (%s, %s):\n%s",
                channel,
                notification.recipient,
                notification.body,
                extra={"event": "client_contact"},
            )
        else:
            log.warning("Falha no envio %s: %s", notification.key, error)
        if internal and status is Status.UNKNOWN:
            # O canal de alertas falhou: o aviso vai para o log e a auditoria, nunca para um
            # novo alerta pelo mesmo canal (evita laço de alertas sobre alertas).
            log.error(
                "ALERTA INTERNO NÃO ENTREGUE (%s): revisão humana necessária. Conteúdo:\n%s",
                notification.key,
                notification.body,
            )
            self.journal.audit(
                ctx.session,
                "INTERNAL_ALERT_UNDELIVERED",
                f"{notification.key}: {error or notification.last_error}",
                cycle_id=ctx.cycle_id,
            )
        self.journal.audit(
            ctx.session,
            f"{notification.kind}_{status}",
            f"{notification.key} (tentativa {notification.attempts})"
            + (f": {error}" if error else ""),
            client_code=notification.client.code if notification.client else None,
            cycle_id=ctx.cycle_id,
        )
        handler = self.handlers.get(notification.kind)
        if handler is not None and status not in AWAITING_DELIVERY:
            handler(ctx, notification)
        ctx.session.commit()

    def _retry_delay(self, attempts: int) -> timedelta:
        """Bounded increasing delay; small jitter prevents synchronized retry bursts."""
        import random

        multiplier = min(2 ** max(attempts - 1, 0), 16)
        return self.contact_retry * multiplier * random.uniform(0.9, 1.1)
