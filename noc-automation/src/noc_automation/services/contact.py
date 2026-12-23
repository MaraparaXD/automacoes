"""Contato com o cliente, encaminhamento para análise humana e acompanhamento."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select

from noc_automation import timeutils
from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.models import Client, Incident, IncidentGroup, Interaction, Notification
from noc_automation.domain.enums import (
    AWAITING_DELIVERY,
    CONFIRMED_STATUSES,
    ActionType,
    IncidentState,
    NotificationKind,
)
from noc_automation.domain.enums import NotificationStatus as Status
from noc_automation.domain.models import Cause
from noc_automation.services.context import CycleContext, Journal
from noc_automation.services.ind_actions import IndActionService
from noc_automation.services.messages import MessageBuilder
from noc_automation.services.notifications import NotificationService, client_recipient

log = logging.getLogger("noc_automation.contact")
S = IncidentState


def parse_time(value: str) -> timedelta:
    """Aceita de ``00:00`` a ``24:00``."""
    hours, minutes = (int(part) for part in value.split(":"))
    result = timedelta(hours=hours, minutes=minutes)
    if not (0 <= minutes < 60 and timedelta(0) <= result <= timedelta(hours=24)):
        raise ValueError(f"horário inválido: {value}")
    return result


def next_contact_window(client: Client, now: datetime, tz: ZoneInfo) -> datetime | None:
    """``now`` se o contato é permitido agora; senão, a próxima abertura da janela.

    Janelas que cruzam a meia-noite (22:00 a 06:00) pertencem ao dia em que começam.
    """
    local = now.astimezone(tz)
    start, end = parse_time(client.contact_start), parse_time(client.contact_end)
    if end <= start:
        end += timedelta(days=1)
    for offset in range(-1, 8):
        day = local.date() + timedelta(days=offset)
        if day.weekday() not in client.contact_days:
            continue
        midnight = datetime.combine(day, time(), tz)
        if midnight + start <= local < midnight + end:
            return now
        if midnight + start > local:
            return (midnight + start).astimezone(now.tzinfo)
    return None


class ContactService:
    def __init__(
        self,
        notifications: NotificationService,
        actions: IndActionService,
        messages: MessageBuilder,
        journal: Journal,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self.notifications, self.actions, self.messages = notifications, actions, messages
        self.journal, self.clock, self.settings = journal, clock, settings
        simulated = notifications.whatsapp.simulated
        self._sent_reason = (
            "mensagem simulada enviada" if simulated else "mensagem de teste enviada"
        )
        self._result = "ENVIO_SIMULADO" if simulated else "ENVIO_DE_TESTE"
        notifications.handlers[NotificationKind.CLIENT_CONTACT] = self._on_contact_settled
        notifications.handlers[NotificationKind.FOLLOWUP] = self._on_followup_settled

    # --- Contato ---------------------------------------------------------------------

    def contact(
        self,
        ctx: CycleContext,
        client: Client,
        cause: Cause,
        members: Sequence[Incident],
        waiting: Sequence[Incident],
        root: Incident | None,
    ) -> None:
        """Envia no máximo uma mensagem para ``members``.

        ``waiting`` são hosts com a mesma causa que ainda não atingiram o limite: são citados
        na mensagem e vinculados a este contato quando se tornarem elegíveis.
        """
        affected = [*members, *waiting]
        group = None
        if cause.is_shared or len(affected) > 1:
            group = self.ensure_group(ctx, client, cause, members, root)
        if existing := self._existing_contact(ctx, group, root):
            self._attach(ctx, existing, group, members)
            return
        if problem := self._policy_problem(client):
            self.manual_review(ctx, client, members, group, *problem, suggest=cause)
            return

        now = self.clock.now()
        opens_at = next_contact_window(client, now, self.settings.tz)
        if opens_at > now:
            when = timeutils.full(opens_at, self.settings.tz)
            self.hold(ctx, members, opens_at, f"fora do horário de contato; liberado em {when}")
            return
        key = f"contact:group:{group.id}" if group else f"contact:incident:{members[0].id}"
        notification = self.notifications.find(ctx, key)
        if notification is not None:
            if notification.status is Status.UNKNOWN:
                reason = "a entrega da mensagem anterior não pôde ser confirmada"
                self.manual_review(ctx, client, members, group, "DELIVERY_UNKNOWN", reason)
                return
            if notification.status in AWAITING_DELIVERY:
                until = now + self.notifications.contact_retry
                self.hold(ctx, members, until, "aguardando confirmação de entrega da mensagem")
                return
            if notification.status is Status.SENDING or (
                notification.next_attempt_at and notification.next_attempt_at > now
            ):
                until = notification.next_attempt_at or now + self.notifications.contact_retry
                self.hold(ctx, members, until, "aguardando nova tentativa de envio")
                return
        body = self.messages.client_message(client, cause, affected, now)
        for incident in members:
            self._to_pending(incident, "elegível para contato")
        if notification is None:
            notification = self.notifications.create(
                ctx,
                key=key,
                kind=NotificationKind.CLIENT_CONTACT,
                body=body,
                incidents=members,
                client=client,
                group=group,
            )
        else:
            notification.body = body
            notification.incidents = list(members)
            if notification.status is Status.CANCELLED:
                notification.status = Status.PENDING
        self.notifications.dispatch(ctx, notification)
        if notification.status in CONFIRMED_STATUSES:
            self.actions.process(ctx)
            log.info(
                "Acompanhamento iniciado para %d host(s) de %s. Ticket a partir de %s.",
                len(members),
                client.name,
                timeutils.full(
                    notification.delivered_at + self.settings.followup_threshold, self.settings.tz
                ),
            )

    def hold(
        self, ctx: CycleContext, members: Sequence[Incident], until: datetime, reason: str
    ) -> None:
        for incident in members:
            self._to_pending(incident, reason)
            incident.next_attempt_at = until
            self.journal.decide(ctx, incident, "CONTACT_ON_HOLD", reason)

    @staticmethod
    def _policy_problem(client: Client) -> tuple[str, str] | None:
        if not client_recipient(client):
            return "NO_CONTACT_REGISTERED", "cliente sem contato cadastrado para o canal preferido"
        if not client.auto_contact_allowed:
            return "AUTO_CONTACT_DENIED", "cliente não autoriza comunicação automática"
        if not client.contact_days:
            return "NO_CONTACT_WINDOW", "cliente sem dias permitidos para contato"
        return None

    def _existing_contact(
        self, ctx: CycleContext, group: IncidentGroup | None, root: Incident | None
    ) -> Notification | None:
        if root is not None and root.contact is not None:
            return root.contact
        if group is None:
            return None
        return ctx.session.scalar(
            select(Notification).where(
                Notification.group_id == group.id,
                Notification.kind == NotificationKind.CLIENT_CONTACT,
                Notification.status.in_(CONFIRMED_STATUSES),
            )
        )

    def ensure_group(
        self,
        ctx: CycleContext,
        client: Client,
        cause: Cause,
        members: Sequence[Incident],
        root: Incident | None = None,
    ) -> IncidentGroup:
        key = f"{client.code}:{cause.type}:{cause.root or '-'}"
        group = ctx.session.scalar(
            select(IncidentGroup).where(
                IncidentGroup.cause_key == key, IncidentGroup.closed_at.is_(None)
            )
        )
        if group is None:
            group = IncidentGroup(
                cause_key=key,
                client_id=client.id,
                cause_type=cause.type,
                cause_label=cause.label,
                root_host_id=root.host_id if root else None,
                created_at=self.clock.now(),
            )
            ctx.session.add(group)
            ctx.session.flush()
            text = f"causa compartilhada ({cause.label}): grupo #{group.id}"
            log.info("Cliente %s: %s", client.name, text)
            self.journal.audit(
                ctx.session, "GROUP_OPENED", text, client_code=client.code, cycle_id=ctx.cycle_id
            )
        for incident in {*members, *([root] if root else [])}:
            incident.group = group
        return group

    def _to_pending(self, incident: Incident, reason: str) -> None:
        if incident.state is S.CONTACT_PENDING:
            return
        self.to_validating(incident)
        self.journal.transition(incident, S.CONTACT_PENDING, reason)

    def to_validating(self, incident: Incident) -> None:
        if incident.state is not S.VALIDATING:
            self.journal.transition(incident, S.VALIDATING, "validações em andamento")

    def _on_contact_settled(self, ctx: CycleContext, notification: Notification) -> None:
        members = [i for i in notification.incidents if i.closed_at is None and not i.contact_id]
        if not members:
            return
        if notification.status in CONFIRMED_STATUSES:
            for incident in members:
                self._mark_contacted(ctx, incident, notification, self._sent_reason)
            self._schedule_followup(ctx, notification, members, notification.delivered_at)
            return
        error = notification.last_error
        exhausted = notification.attempts >= self.settings.contact_max_attempts
        if notification.status is Status.UNKNOWN or exhausted:
            code = "CONTACT_FAILED" if exhausted else "DELIVERY_UNKNOWN"
            reason = f"contato não concluído após {notification.attempts} tentativa(s): {error}"
            self.manual_review(
                ctx,
                notification.client,
                members,
                members[0].group,
                code,
                reason,
                text=notification.body,
            )
            return
        for incident in members:
            self._to_pending(incident, "envio em andamento")
            self.journal.transition(incident, S.CONTACT_FAILED, f"falha no envio: {error}")
            incident.next_attempt_at = notification.next_attempt_at
            self.journal.decide(
                ctx,
                incident,
                f"CONTACT_FAILED_{notification.attempts}",
                "cliente NÃO contatado; nova tentativa às "
                + timeutils.hm(notification.next_attempt_at, self.settings.tz),
                logging.WARNING,
            )

    def _mark_contacted(
        self, ctx: CycleContext, incident: Incident, contact: Notification, reason: str
    ) -> None:
        attached = incident not in contact.incidents
        if attached:
            contact.incidents.append(incident)
        self._to_pending(incident, "elegível para contato")
        self.journal.transition(incident, S.CONTACTED, reason)
        incident.contact = contact
        incident.contacted_at = contact.delivered_at
        incident.next_attempt_at = None
        comment = self.messages.contact_comment(
            incident, incident.group.cause_label if incident.group else None, attached
        )
        tag = self.settings.contact_tag
        ctx.session.add(
            Interaction(
                incident_id=incident.id,
                notification_id=contact.id,
                host=incident.host.name,
                client=incident.client.name,
                site=incident.host.site.name,
                down_since=incident.down_since,
                validated_at=incident.validated_at,
                contacted_at=contact.delivered_at,
                channel=contact.channel,
                comment=comment,
                previous_tag=incident.previous_tag,
                suggested_tag=tag,
                result="VINCULADO_A_CONTATO_EXISTENTE" if attached else self._result,
            )
        )
        self.actions.enqueue(ctx, incident, ActionType.IND_CONTACT_COMMENT, comment)
        if incident.previous_tag != tag:
            self.actions.enqueue(ctx, incident, ActionType.IND_TAG_UPDATE, tag)
        self.journal.transition(incident, S.MONITORING, "acompanhamento iniciado")
        self.journal.decide(ctx, incident, "CONTACTED", reason, logging.DEBUG)

    def _attach(
        self,
        ctx: CycleContext,
        contact: Notification,
        group: IncidentGroup | None,
        members: Sequence[Incident],
    ) -> None:
        for incident in members:
            log.info("Host %s: coberto pelo contato já realizado", incident.host.name)
            self._mark_contacted(
                ctx, incident, contact, f"coberto pelo contato consolidado #{contact.id}"
            )
        pending = ctx.session.scalar(
            select(Notification).where(
                Notification.contact_id == contact.id,
                Notification.kind == NotificationKind.FOLLOWUP,
                Notification.status == Status.SCHEDULED,
            )
        )
        if pending is not None:
            pending.incidents.extend(members)
        else:  # o alerta do grupo já saiu: estes hosts ganham prazo próprio
            self._schedule_followup(ctx, contact, members, self.clock.now())
        ctx.session.commit()
        self.actions.process(ctx)

    # --- Ação de outro analista --------------------------------------------------------

    def notify_analyst_action(self, ctx: CycleContext, incident: Incident, reason: str) -> None:
        """Comenta no IND e avisa o NOC N1, uma única vez por ocorrência."""
        key = f"analyst-action:{incident.id}"
        if self.notifications.find(ctx, key) is not None:
            return
        log.info(
            "Host %s: ação de outro analista; comentando no IND e avisando o NOC N1",
            incident.host.name,
        )
        self.actions.enqueue(
            ctx,
            incident,
            ActionType.IND_ANALYST_NOTE,
            self.messages.analyst_note(incident, reason, self.clock.now()),
        )
        alert = self.notifications.create(
            ctx,
            key=key,
            kind=NotificationKind.ANALYST_ACTION,
            body=self.messages.analyst_alert(incident, reason),
            incidents=[incident],
            client=incident.client,
        )
        self.notifications.dispatch(ctx, alert)

    # --- Aviso de normalização ao cliente ----------------------------------------------

    def process_client_notices(self, ctx: CycleContext) -> None:
        notices = ctx.session.scalars(
            select(Notification).where(
                Notification.kind == NotificationKind.CLIENT_RECOVERY,
                or_(
                    and_(
                        Notification.status == Status.SCHEDULED,
                        Notification.scheduled_for <= ctx.now,
                    ),
                    and_(
                        Notification.status == Status.FAILED,
                        Notification.next_attempt_at <= ctx.now,
                        Notification.attempts < self.settings.contact_max_attempts,
                    ),
                ),
            )
        ).all()
        for notice in notices:
            with ctx.guard(f"aviso de normalização {notice.key}"):
                # O texto é gerado no envio, para a saudação corresponder ao horário.
                notice.body = self.messages.recovery_message(
                    notice.client, notice.incidents, self.clock.now()
                )
                if notice.status is Status.SCHEDULED:
                    notice.status = Status.PENDING
                ctx.session.commit()
                self.notifications.dispatch(ctx, notice)

    # --- Análise humana --------------------------------------------------------------

    def manual_review(
        self,
        ctx: CycleContext,
        client: Client | None,
        members: Sequence[Incident],
        group: IncidentGroup | None,
        code: str,
        reason: str,
        suggest: Cause | None = None,
        waiting: Sequence[Incident] = (),
        text: str = "",
    ) -> None:
        """Avisa a equipe uma única vez. ``waiting`` são quedas relacionadas ainda recentes."""
        listed = [*members, *waiting]
        for incident in members:
            if incident.state is S.SUPPRESSED:
                self.to_validating(incident)
            self.journal.transition(incident, S.MANUAL_REVIEW, reason)
            incident.next_attempt_at = None
            self.journal.decide(
                ctx, incident, code, f"encaminhado para análise humana: {reason}", logging.WARNING
            )
        round_ = max(i.review_round for i in members)
        scope = f"group:{group.id}" if group else f"incident:{members[0].id}"
        key = f"review:{scope}:{round_}"
        existing = self.notifications.find(ctx, key)
        if existing is not None:  # a equipe já foi avisada sobre este grupo
            existing.incidents.extend(i for i in members if i not in existing.incidents)
            ctx.session.commit()
            return
        if client is not None and suggest is not None:
            text = self.messages.client_message(client, suggest, listed, self.clock.now())
        notification = self.notifications.create(
            ctx,
            key=key,
            kind=NotificationKind.MANUAL_REVIEW,
            body=self.messages.manual_review(client, listed, reason, text),
            incidents=members,
            client=client,
            group=group,
        )
        self.notifications.dispatch(ctx, notification)

    # --- Acompanhamento --------------------------------------------------------------

    def _schedule_followup(
        self,
        ctx: CycleContext,
        contact: Notification,
        members: Sequence[Incident],
        base: datetime,
    ) -> None:
        count = ctx.session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.contact_id == contact.id,
                Notification.kind == NotificationKind.FOLLOWUP,
            )
        )
        followup = self.notifications.create(
            ctx,
            key=f"followup:{contact.id}:{count + 1}",
            kind=NotificationKind.FOLLOWUP,
            incidents=members,
            client=contact.client,
            status=Status.SCHEDULED,
        )
        followup.contact_id = contact.id
        followup.scheduled_for = base + self.settings.followup_threshold

    def process_followups(self, ctx: CycleContext) -> None:
        due = ctx.session.scalars(
            select(Notification).where(
                Notification.kind == NotificationKind.FOLLOWUP,
                Notification.status == Status.SCHEDULED,
                Notification.scheduled_for <= ctx.now,
            )
        ).all()
        for followup in due:
            with ctx.guard(f"acompanhamento {followup.key}"):
                self._alert_followup(ctx, followup)

    def _alert_followup(self, ctx: CycleContext, followup: Notification) -> None:
        active = [i for i in followup.incidents if i.state is S.MONITORING]
        if not active:
            followup.status = Status.CANCELLED
            return
        ready: list[Incident] = []
        for incident in active:
            snap = ctx.snapshot_of(incident)
            if snap and snap.is_out and snap.downtime is None and ctx.is_reliable(snap):
                ready.append(incident)
            else:
                reason = "prazo atingido, mas o estado DOWN não pôde ser confirmado agora"
                self.journal.decide(ctx, incident, "FOLLOWUP_ON_HOLD", reason)
        if not ready:
            return
        contact = ctx.session.get(Notification, followup.contact_id)
        if held := [i for i in active if i not in ready]:
            self._schedule_followup(
                ctx, contact, held, followup.scheduled_for - self.settings.followup_threshold
            )
        followup.incidents = ready
        snapshots = [ctx.snapshot_of(i) for i in ready]
        followup.body = self.messages.followup_alert(
            ready, snapshots, contact.delivered_at, ctx.now
        )
        followup.ticket_suggestion = self.messages.ticket_suggestion(
            ready, contact.delivered_at, ctx.now
        )
        followup.status = Status.PENDING
        hours = timeutils.duration(self.settings.followup_threshold)
        for incident in ready:
            reason = f"host permanece indisponível {hours} após o contato"
            self.journal.transition(incident, S.FOLLOWUP_REQUIRED, reason)
            self.journal.decide(ctx, incident, "FOLLOWUP_REQUIRED", reason, logging.DEBUG)
        ctx.session.commit()
        self.notifications.dispatch(ctx, followup)

    def _on_followup_settled(self, ctx: CycleContext, followup: Notification) -> None:
        if followup.status not in CONFIRMED_STATUSES:
            return
        for incident in followup.incidents:
            if incident.state is S.FOLLOWUP_REQUIRED:
                self.journal.transition(
                    incident, S.FOLLOWUP_NOTIFIED, "analista avisado para abrir o ticket"
                )
                incident.followup_notified_at = followup.delivered_at
