"""Problema 01: aceite HTTP da Meta não é entrega confirmada.

Estes testes usam um provedor que devolve um identificador de mensagem (como a Meta) e
simulam os eventos de webhook já validados, entregues à aplicação por ``provider_events``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from noc_automation.app import build_engine
from noc_automation.db.database import Database
from noc_automation.db.models import AuditLog, Interaction, Notification, ProviderEvent
from noc_automation.domain.enums import IncidentState, NotificationKind, NotificationStatus
from noc_automation.providers.mock.providers import MockWhatsAppProvider
from noc_automation.services.delivery import record_provider_event

K = NotificationKind
S = NotificationStatus


class MetaLikeWhatsApp(MockWhatsAppProvider):
    """Aceita a mensagem e devolve um identificador, sem confirmar a entrega."""

    counter = 0

    def send(self, reference, recipient, body):
        super().send(reference, recipient, body)
        MetaLikeWhatsApp.counter += 1
        return f"wamid.TEST{MetaLikeWhatsApp.counter}"


@pytest.fixture
def meta_lab(make_lab):
    lab = make_lab()
    lab.engine = build_engine(
        lab.settings, lab.clock, lab.database, lab.world, whatsapp=MetaLikeWhatsApp(lab.world)
    )
    MetaLikeWhatsApp.counter = 0
    return lab


def contact(lab) -> Notification:
    return lab.notifications(K.CLIENT_CONTACT)[0]


def emit(lab, wamid: str, status: str, minutes: float = 0, event_id: str | None = None, **extra):
    with lab.database.session() as session:
        stored = record_provider_event(
            session,
            event_id=event_id or f"{wamid}:{status}",
            kind="STATUS",
            provider_message_id=wamid,
            status=status,
            occurred_at=lab.at(minutes),
            received_at=lab.clock.now(),
            **extra,
        )
        session.commit()
    return stored


def drop_and_wait_for_contact(lab) -> Notification:
    lab.down("srv-app01", ago=20)
    lab.run(1)
    return contact(lab)


def test_accepted_message_keeps_the_incident_pending_until_delivery_is_confirmed(meta_lab):
    notification = drop_and_wait_for_contact(meta_lab)
    assert notification.status is S.ACCEPTED
    assert notification.provider_message_id == "wamid.TEST1"
    assert meta_lab.state("srv-app01") == IncidentState.CONTACT_PENDING
    assert not meta_lab.query(Interaction)
    meta_lab.run(3)
    assert meta_lab.state("srv-app01") == IncidentState.CONTACT_PENDING
    assert len(meta_lab.world.whatsapp_sent) == 1


def test_first_delivered_event_confirms_the_contact_and_schedules_the_followup(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "delivered")
    meta_lab.run(1)
    notification = contact(meta_lab)
    assert notification.status is S.DELIVERED
    assert notification.delivered_at is not None
    assert meta_lab.state("srv-app01") == IncidentState.MONITORING
    interaction = meta_lab.query(Interaction)[0]
    assert interaction.contacted_at == notification.delivered_at
    followup = meta_lab.notifications(K.FOLLOWUP)[0]
    assert followup.status is S.SCHEDULED
    assert (
        followup.scheduled_for == notification.delivered_at + meta_lab.settings.followup_threshold
    )


def test_read_before_delivered_still_confirms_once(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "read", minutes=1)
    meta_lab.run(1)
    emit(meta_lab, "wamid.TEST1", "delivered", minutes=0)  # chegou depois, mas é anterior
    meta_lab.run(1)
    assert contact(meta_lab).status is S.READ
    assert len(meta_lab.query(Interaction)) == 1
    assert len(meta_lab.notifications(K.FOLLOWUP)) == 1


def test_duplicate_and_replayed_events_are_noops(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    first = emit(meta_lab, "wamid.TEST1", "delivered")
    again = emit(meta_lab, "wamid.TEST1", "delivered")
    assert first is True and again is False
    meta_lab.run(1)
    emit(meta_lab, "wamid.TEST1", "delivered", event_id="outra-entrega-do-mesmo-fato")
    meta_lab.run(2)
    assert len(meta_lab.query(Interaction)) == 1
    assert len(meta_lab.notifications(K.FOLLOWUP)) == 1
    assert contact(meta_lab).status is S.DELIVERED


def test_event_arriving_before_the_message_is_known_waits_for_it(meta_lab):
    emit(meta_lab, "wamid.TEST1", "delivered")  # a mensagem ainda não existe
    meta_lab.run(1)
    with meta_lab.database.session() as session:
        pending = session.scalars(select(ProviderEvent)).one()
        assert pending.processed_at is None
    drop_and_wait_for_contact(meta_lab)
    meta_lab.run(1)
    assert contact(meta_lab).status is S.DELIVERED


def test_sent_event_alone_does_not_confirm_the_contact(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "sent")
    meta_lab.run(1)
    assert contact(meta_lab).status is S.SENT
    assert meta_lab.state("srv-app01") == IncidentState.CONTACT_PENDING


def test_unconfirmed_message_goes_to_human_review_and_is_never_resent(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    timeout = meta_lab.settings.delivery_confirmation_minutes
    meta_lab.run(timeout + 2)
    notification = contact(meta_lab)
    assert notification.status is S.UNKNOWN
    assert meta_lab.state("srv-app01") == IncidentState.MANUAL_REVIEW
    assert len(meta_lab.world.whatsapp_sent) == 1
    meta_lab.run(10)
    assert len(meta_lab.world.whatsapp_sent) == 1


def test_definitive_failure_event_is_recorded_and_not_confirmed(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "failed", error_code="131026", error_title="undeliverable")
    meta_lab.run(1)
    notification = contact(meta_lab)
    assert notification.status is S.FAILED
    assert "131026" in notification.last_error
    assert not meta_lab.query(Interaction)


def test_failed_event_after_delivery_is_ignored_as_out_of_order(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "delivered")
    meta_lab.run(1)
    emit(meta_lab, "wamid.TEST1", "failed", error_code="1", error_title="x")
    meta_lab.run(1)
    assert contact(meta_lab).status is S.DELIVERED


def test_late_delivery_after_timeout_is_recorded_without_reopening_the_review(meta_lab):
    drop_and_wait_for_contact(meta_lab)
    meta_lab.run(meta_lab.settings.delivery_confirmation_minutes + 2)
    emit(meta_lab, "wamid.TEST1", "delivered", minutes=1)
    meta_lab.run(1)
    notification = contact(meta_lab)
    assert notification.status is S.DELIVERED
    assert meta_lab.state("srv-app01") == IncidentState.MANUAL_REVIEW
    assert meta_lab.query(AuditLog, AuditLog.decision == "LATE_DELIVERY_CONFIRMATION")


def test_simulated_provider_confirms_immediately_without_message_id(lab):
    lab.down("srv-app01", ago=20)
    lab.run(1)
    assert contact(lab).status is S.DELIVERED
    assert lab.state("srv-app01") == IncidentState.MONITORING


def test_legacy_sent_rows_are_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.db"
    database = Database(f"sqlite:///{path.as_posix()}", durable=False)
    database.initialize()
    database.dispose()
    with sqlite3.connect(path) as connection:
        for column in ("accepted_at", "delivered_at", "read_at"):
            connection.execute(f"ALTER TABLE notifications DROP COLUMN {column}")
        for key, wamid in (("legacy:with-id", "wamid.OLD"), ("legacy:no-id", None)):
            connection.execute(
                "INSERT INTO notifications (key, kind, channel, recipient, body, status, attempts,"
                " created_at, sent_at, provider_message_id, simulated) VALUES (?, 'CLIENT_CONTACT',"
                " 'WHATSAPP_INDIVIDUAL', '***', '', 'SENT', 1, '2026-12-01 10:00:00',"
                " '2026-12-01 10:00:00', ?, 1)",
                (key, wamid),
            )
    database = Database(f"sqlite:///{path.as_posix()}", durable=False)
    database.initialize()
    with database.session() as session:
        rows = {n.key: n for n in session.scalars(select(Notification))}
        assert rows["legacy:with-id"].status is S.ACCEPTED
        assert rows["legacy:no-id"].status is S.DELIVERED
        assert rows["legacy:no-id"].delivered_at == rows["legacy:no-id"].sent_at
    database.dispose()


def test_brazilian_numbers_hash_the_same_with_or_without_the_ninth_digit():
    from noc_automation.services.delivery import recipient_hash

    assert recipient_hash("5511912345678") == recipient_hash("551112345678")
    assert recipient_hash("+55 (11) 91234-5678") == recipient_hash("551112345678")
    assert recipient_hash("5511912345678") != recipient_hash("5511912345679")
    assert recipient_hash("14155550100") != recipient_hash("5511912345678")


def inbound(lab, event_id: str, phone: str, text: str | None, minutes: float = 0) -> None:
    from noc_automation.services.delivery import recipient_hash

    with lab.database.session() as session:
        record_provider_event(
            session,
            event_id=event_id,
            kind="INBOUND",
            provider_message_id=event_id,
            occurred_at=lab.at(minutes),
            received_at=lab.clock.now(),
            sender_hash=recipient_hash(phone),
            text=text,
        )
        session.commit()


def test_contact_comment_names_the_phone_that_received_the_message(meta_lab):
    from noc_automation.services.messages import format_phone

    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "delivered")
    meta_lab.run(1)
    interaction = meta_lab.query(Interaction)[0]
    phone = meta_lab.world.host("srv-app01").entry.client
    assert phone and format_phone("+5511912345678") == "+55 (11) 91234-5678"
    assert "[NOC-ATENDIMENTO]" in interaction.comment
    assert " com +" in interaction.comment  # o telefone de quem recebeu a mensagem


def test_client_reply_is_registered_in_the_ind_with_the_phone(meta_lab):
    from noc_automation.db.models import Incident, SimulatedAction
    from noc_automation.domain.enums import ActionType

    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "delivered")
    meta_lab.run(1)
    with meta_lab.database.session() as session:
        phone = session.scalars(select(Incident)).first().client.phone
    inbound(meta_lab, "in:wamid.R1", phone, "Foi queda de energia\n no prédio", minutes=0.1)
    meta_lab.run(2)
    replies = meta_lab.query(SimulatedAction, SimulatedAction.type == ActionType.IND_CLIENT_REPLY)
    assert len(replies) == 1
    assert "Resposta do cliente" in replies[0].value
    assert "Foi queda de energia no prédio" in replies[0].value  # quebra de linha vira espaço
    assert replies[0].status == "DONE"
    assert meta_lab.query(AuditLog, AuditLog.decision == "CLIENT_REPLY_REGISTERED")
    # o mesmo evento nunca duplica o comentário
    meta_lab.run(3)
    assert (
        len(meta_lab.query(SimulatedAction, SimulatedAction.type == ActionType.IND_CLIENT_REPLY))
        == 1
    )


def test_reply_from_an_unknown_number_only_opens_the_window(meta_lab):
    from noc_automation.db.models import SimulatedAction
    from noc_automation.domain.enums import ActionType

    drop_and_wait_for_contact(meta_lab)
    emit(meta_lab, "wamid.TEST1", "delivered")
    meta_lab.run(1)
    inbound(meta_lab, "in:wamid.R2", "5511900000999", "quem é?", minutes=0.1)
    meta_lab.run(2)
    assert not meta_lab.query(SimulatedAction, SimulatedAction.type == ActionType.IND_CLIENT_REPLY)
    assert meta_lab.query(AuditLog, AuditLog.decision == "CLIENT_REPLY_UNMATCHED")
