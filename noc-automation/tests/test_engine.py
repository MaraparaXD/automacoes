"""Regras de negócio sobre a aplicação completa, com foco em casos de borda."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from noc_automation.db.database import acquire_lock
from noc_automation.db.models import (
    Incident,
    IncidentGroup,
    Interaction,
    Notification,
    SimulatedAction,
)
from noc_automation.domain.enums import (
    ActionStatus,
    ActionType,
    Channel,
    CheckStatus,
    HostState,
    NotificationKind,
    NotificationStatus,
    StateType,
)
from noc_automation.domain.enums import IncidentState as S
from noc_automation.domain.models import Acknowledgement, Comment, Downtime, HostKey
from noc_automation.providers.base import DeliveryError, DeliveryStatus

K = NotificationKind


# --- Idempotência, reinício e concorrência ------------------------------------------------


def test_restart_every_cycle_never_duplicates(lab):
    lab.down("srv-app01", ago=14)
    for _ in range(20):
        lab.restart()
        lab.run(1)
    assert len(lab.messages) == 1
    assert len(lab.incidents()) == 1
    assert len(lab.query(SimulatedAction)) == 2


def test_second_process_skips_while_cycle_is_locked(lab):
    lab.down("srv-app01", ago=20)
    with lab.database.session() as session:
        assert acquire_lock(session, "outro", lab.clock.now(), timedelta(minutes=5))
    assert not lab.engine.run_cycle().executed
    assert lab.messages == []
    # O prazo vence se o outro processo morrer sem liberar a trava.
    lab.clock.advance(timedelta(minutes=5))
    assert lab.cycle().errors == 0
    assert len(lab.messages) == 1


def test_lock_lost_mid_cycle_aborts_before_sending(lab, monkeypatch):
    lab.down("srv-app01", ago=20)
    lab.engine.lease = timedelta(0)  # força a renovação a cada etapa

    original = lab.engine._load_hosts

    def steal(ctx):
        original(ctx)
        with lab.database.session() as session:
            session.execute(
                Incident.metadata.tables["cycle_lock"]
                .update()
                .values(owner="outro", expires_at=lab.at(60))
            )
            session.commit()

    monkeypatch.setattr(lab.engine, "_load_hosts", steal)
    assert not lab.engine.run_cycle().executed
    assert lab.messages == []


def test_concurrent_engines_send_once(lab):
    lab.down("srv-app01", ago=20)
    engines = [lab.new_engine() for _ in range(4)]
    barrier = threading.Barrier(len(engines))
    results = []

    def work(engine):
        barrier.wait()
        results.append(engine.run_cycle())

    threads = [threading.Thread(target=work, args=(e,)) for e in engines]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert any(r.executed for r in results)
    assert sum(r.errors for r in results) == 0
    assert len(lab.messages) == 1
    assert len(lab.incidents()) == 1


def test_notification_claimed_elsewhere_is_not_sent(lab):
    """Segunda barreira: mesmo sem a trava de ciclo, cada notificação sai uma única vez."""
    lab.down("srv-app01", ago=20)
    lab.cycle()
    with lab.database.session() as session:
        contact = session.scalar(select(Notification).where(Notification.kind == K.CLIENT_CONTACT))
        ctx = SimpleNamespace(session=session, cycle_id="x")
        for status in (NotificationStatus.DELIVERED, NotificationStatus.SENDING):
            contact.status = status
            session.commit()
            lab.engine.notifications.dispatch(ctx, contact)
    assert len(lab.messages) == 1


def test_database_itself_rejects_duplicates(lab):
    lab.down("srv-app01", ago=20)
    lab.cycle()
    original = lab.incidents()[0]
    with lab.database.session() as session:
        session.add(
            Incident(
                host_id=original.host_id,
                state=S.DOWN_DETECTED,
                down_since=lab.at(),
                continuous_since=lab.at(),
                detected_at=lab.at(),
                last_seen_down_at=lab.at(),
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def test_naive_datetime_is_never_stored(lab):
    with lab.database.session() as session:
        session.add(Interaction(incident_id=1, notification_id=1, down_since=datetime(2026, 1, 1)))
        with pytest.raises(Exception, match="sem fuso"):
            session.flush()


def test_unanswered_send_is_not_repeated_blindly(lab, monkeypatch):
    """Tempo esgotado no envio: a aplicação consulta o provedor antes de decidir."""
    lab.down("srv-app01", ago=20)
    whatsapp = lab.engine.providers.whatsapp
    original = whatsapp.send

    def deliver_then_timeout(*args):
        original(*args)
        raise TimeoutError("sem resposta")

    monkeypatch.setattr(whatsapp, "send", deliver_then_timeout)
    lab.cycle()
    assert lab.state("srv-app01") == S.CONTACT_PENDING
    assert lab.incidents()[0].contacted_at is None
    monkeypatch.undo()
    lab.run(10)
    assert lab.state("srv-app01") == S.MONITORING
    assert len(lab.messages) == 1


def test_internal_uncertain_send_is_not_retried_in_resolution_cycle(lab, monkeypatch):
    """A just-resolved timeout must not be retried in the same cycle."""
    provider = lab.engine.providers.alerts
    calls = []
    monkeypatch.setattr(provider, "send", lambda *args: calls.append(args))
    monkeypatch.setattr(provider, "lookup", lambda _reference: DeliveryStatus.NOT_FOUND)
    with lab.database.session() as session:
        notification = Notification(
            key="internal-timeout-once",
            kind=K.SITE_DOWN,
            channel=Channel.INTERNAL,
            recipient="equipe-noc",
            body="synthetic test alert",
            status=NotificationStatus.SENDING,
            attempts=1,
            created_at=lab.clock.now(),
            last_attempt_at=lab.clock.now(),
        )
        session.add(notification)
        session.commit()
        ctx = SimpleNamespace(
            session=session,
            cycle_id="resolution-cycle",
            guard=lambda _what: nullcontext(),
        )
        lab.engine.notifications.resolve_in_doubt(ctx)
        lab.engine.notifications.retry_internal(ctx)
    assert calls == []


def test_unsent_interrupted_message_is_retried(lab, monkeypatch):
    lab.down("srv-app01", ago=20)
    whatsapp = lab.engine.providers.whatsapp

    def timeout(*_args):
        raise TimeoutError("sem resposta")

    monkeypatch.setattr(whatsapp, "send", timeout)
    lab.cycle()
    monkeypatch.undo()
    lab.run(10)
    assert len(lab.messages) == 1
    assert lab.state("srv-app01") == S.MONITORING


def test_unknown_delivery_goes_to_a_human(lab, monkeypatch):
    lab.down("srv-app01", ago=20)
    whatsapp = lab.engine.providers.whatsapp

    def timeout(*_args):
        raise TimeoutError("sem resposta")

    monkeypatch.setattr(whatsapp, "send", timeout)
    monkeypatch.setattr(whatsapp, "lookup", lambda _ref: DeliveryStatus.UNKNOWN)
    lab.cycle()
    lab.run(10)
    assert lab.messages == []
    assert lab.state("srv-app01") == S.MANUAL_REVIEW
    assert len(lab.notifications(K.MANUAL_REVIEW)) == 1


def test_failure_in_one_host_does_not_stop_the_others(lab, monkeypatch):
    lab.down("srv-app01", "estrela-erp01", ago=20)
    ind = lab.engine.providers.ind
    original = ind.get_host_info

    def fail_for_one(key):
        if key.name == "srv-app01":
            raise ConnectionError("IND fora do ar")
        return original(key)

    monkeypatch.setattr(ind, "get_host_info", fail_for_one)
    lab.cycle()
    assert lab.state("estrela-erp01") == S.MONITORING
    # Sem conseguir consultar o IND, não se sabe se um analista já fez contato.
    assert lab.state("srv-app01") == S.SUPPRESSED
    monkeypatch.undo()
    lab.run(1)
    assert lab.state("srv-app01") == S.MONITORING


def test_monitoring_outage_aborts_cycle_and_recovers(lab, monkeypatch):
    lab.down("srv-app01", ago=20)

    def fail():
        raise ConnectionError("Checkmk fora do ar")

    monkeypatch.setattr(lab.engine.providers.monitoring, "fetch_hosts", fail)
    result = lab.engine.run_cycle()
    assert not result.executed and result.errors == 1
    monkeypatch.undo()
    assert lab.cycle().errors == 0  # a trava foi liberada
    assert len(lab.messages) == 1


# --- Detecção e normalização --------------------------------------------------------------


def test_soft_down_is_ignored(lab):
    lab.down("srv-app01", ago=20)
    lab.world.host("srv-app01").state_type = StateType.SOFT
    lab.cycle()
    assert lab.incidents() == []


def test_threshold_boundary(lab):
    lab.down("srv-app01", ago=0)
    lab.cycle()
    lab.run(14)
    assert lab.messages == []
    lab.run(1)
    assert len(lab.messages) == 1


def test_brief_recovery_restarts_the_continuous_count(lab):
    lab.down("srv-app01")
    lab.cycle()
    lab.run(12)
    lab.up("srv-app01")
    lab.run(1)
    lab.down("srv-app01")
    lab.run(14)
    assert lab.messages == []  # 27 min desde a primeira queda, mas só 14 contínuos
    assert len(lab.incidents()) == 1
    lab.run(1)
    assert len(lab.messages) == 1


def test_brief_recovery_after_contact_does_not_contact_again(lab):
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.up("srv-app01")
    lab.run(1)
    lab.down("srv-app01")
    lab.run(60)
    assert len(lab.messages) == 1
    assert len(lab.incidents()) == 1


def test_new_outage_while_application_was_stopped(lab):
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.clock.advance(timedelta(hours=2))
    lab.up("srv-app01")
    lab.clock.advance(timedelta(hours=1))
    lab.down("srv-app01")
    lab.clock.advance(timedelta(minutes=20))
    lab.restart()
    lab.cycle()
    assert [i.state for i in lab.incidents("srv-app01")] == [S.CLOSED, S.MONITORING]
    assert len([m for m in lab.messages if "perdeu comunicação" in m]) == 2


def test_stale_up_does_not_close_the_incident(lab):
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.up("srv-app01")
    lab.world.host("srv-app01").frozen_at = lab.at(-10)
    lab.run(10)
    assert lab.state("srv-app01") == S.MONITORING


def test_unknown_host_is_registered_and_reviewed(lab):
    entry = lab.world.host("srv-app01").entry.model_copy(update={"name": "novo", "parents": []})
    host = lab.world.host("srv-app01")
    key = HostKey("central", "novo")
    lab.world.hosts[key] = type(host)(entry, state_since=lab.at(-60))
    lab.world.ind[key] = type(lab.world.ind_host("srv-app01"))()
    lab.world._keys_by_name["novo"] = key
    lab.down("novo", ago=20)
    lab.cycle()
    assert lab.state("novo") == S.MANUAL_REVIEW
    assert lab.messages == []


# --- Política de contato ------------------------------------------------------------------


def test_contact_waits_for_allowed_hours(make_lab):
    lab = make_lab(start=datetime.fromisoformat("2026-03-13T17:50:00-03:00"))  # sexta
    lab.down("estrela-erp01")
    lab.cycle()
    lab.run(60)
    assert lab.messages == []
    assert lab.state("estrela-erp01") == S.CONTACT_PENDING
    lab.run(61 * 60, step=10)  # segunda-feira, 07h50
    assert lab.messages == []
    lab.run(10)
    assert len(lab.messages) == 1
    assert lab.messages[0].startswith("Bom dia") and "17h50 de 13/03" in lab.messages[0]


def test_recovery_before_the_window_opens_cancels_the_contact(make_lab):
    lab = make_lab(start=datetime.fromisoformat("2026-03-10T20:00:00-03:00"))
    lab.down("estrela-erp01", ago=20)
    lab.cycle()
    lab.up("estrela-erp01")
    lab.run(14 * 60, step=5)
    assert lab.messages == []
    assert lab.state("estrela-erp01") == S.CLOSED


def test_client_without_authorization_goes_to_review_with_suggestion(lab):
    lab.down("farol-srv01", ago=20)
    lab.cycle()
    assert lab.messages == []
    assert lab.state("farol-srv01") == S.MANUAL_REVIEW
    body = lab.notifications(K.MANUAL_REVIEW)[0].body
    assert "não autoriza" in body and "servidor farol-srv01" in body


def test_manual_attendance_started_during_retry_stops_the_contact(lab):
    lab.world.whatsapp_failures = 1
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.state("srv-app01") == S.CONTACT_FAILED
    lab.world.ind_host("srv-app01").manual_attendance = "analista.ficticio"
    lab.run(10)
    assert lab.state("srv-app01") == S.SUPPRESSED
    assert lab.messages == []


def test_transient_failure_is_retried_after_interval(lab):
    lab.world.whatsapp_failures = 1
    lab.down("srv-app01", ago=20)
    lab.cycle()
    lab.run(4)
    assert lab.messages == []
    notification = lab.notifications(K.CLIENT_CONTACT)[0]
    assert notification.next_attempt_at is not None
    lab.clock.advance(notification.next_attempt_at - lab.clock.now())
    lab.cycle()
    assert len(lab.messages) == 1
    assert lab.notifications(K.CLIENT_CONTACT)[0].attempts == 2


def test_permanent_delivery_failure_requires_review_without_retry(lab, monkeypatch):
    provider = lab.engine.providers.whatsapp
    calls = []

    def reject(*_args):
        calls.append(1)
        raise DeliveryError("synthetic permanent rejection")

    monkeypatch.setattr(provider, "send", reject)
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.state("srv-app01") == S.MANUAL_REVIEW
    lab.run(20)
    assert calls == [1]


def test_contact_resumes_when_downtime_ends(lab):
    lab.world.host("srv-app01").downtime = Downtime("x", "y", lab.at(-30), lab.at(10))
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.state("srv-app01") == S.SUPPRESSED
    lab.world.host("srv-app01").downtime = None
    lab.run(1)
    assert lab.state("srv-app01") == S.MONITORING


def test_contact_from_an_older_outage_does_not_block(lab):
    ind = lab.world.ind_host("srv-app01")
    ind.comments.append(Comment("a", "Contato via WhatsApp", lab.at(-600)))
    ind.tag, ind.tag_changed_at = "Contato para o Zap", lab.at(-600)
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert len(lab.messages) == 1


def test_contact_tag_without_date_blocks(lab):
    lab.world.ind_host("srv-app01").tag = "Contato para o Zap"
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.messages == []
    assert lab.incidents()[0].decision_code == "PREVIOUS_CONTACT"


# --- Validação ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("probes", "state"),
    [
        ({}, S.MONITORING),
        ({"icmp": "UNKNOWN"}, S.MONITORING),  # agente e serviços bastam
        ({"agent": "UNKNOWN", "services": "UNKNOWN"}, S.MANUAL_REVIEW),  # só ping
        ({"icmp": "OK"}, S.MANUAL_REVIEW),
        ({"agent": "OK"}, S.VALIDATION_FAILED),
        ({"services": "OK"}, S.VALIDATION_FAILED),
        ({"icmp": "UNKNOWN", "agent": "UNKNOWN", "services": "UNKNOWN"}, S.MANUAL_REVIEW),
    ],
)
def test_evidence_rules(lab, probes, state):
    for probe, status in probes.items():
        lab.world.set_probe("srv-app01", probe, CheckStatus(status))
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.state("srv-app01") == state
    assert len(lab.messages) == (1 if state == S.MONITORING else 0)


@pytest.mark.parametrize("probe", ["vpn", "gateway"])
def test_unknown_shared_infrastructure_is_inconclusive(lab, probe):
    lab.world.set_probe("CEDRO", probe, CheckStatus.UNKNOWN)
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.state("srv-app01") == S.MANUAL_REVIEW
    assert lab.messages == []


def test_refuted_outage_is_contacted_if_evidence_changes(lab):
    lab.world.set_probe("srv-app01", "agent", CheckStatus.OK)
    lab.down("srv-app01", ago=20)
    lab.cycle()
    lab.world.probe_overrides.clear()
    lab.run(5)
    assert lab.state("srv-app01") == S.MONITORING


# --- Correlação ---------------------------------------------------------------------------


def test_children_wait_for_a_root_below_the_threshold(lab):
    """Os dependentes caíram antes do firewall ser detectado: aguardam a causa raiz."""
    lab.down("srv-app01", "srv-db01", ago=15)
    lab.down("cedro-fw01", ago=10)
    lab.cycle()
    assert lab.messages == []
    assert {i.decision_code for i in lab.incidents("srv-app01")} == {"WAITING_ROOT"}
    lab.run(5)
    assert len(lab.messages) == 1
    assert "firewall cedro-fw01" in lab.messages[0]


def test_children_follow_root_in_downtime_without_history_noise(lab):
    lab.world.host("cedro-fw01").downtime = Downtime("x", "y", lab.at(-60), lab.at(60))
    lab.down("cedro-fw01", "srv-app01", "srv-db01", ago=20)
    lab.cycle()
    lab.run(10)
    assert lab.messages == []
    incident = lab.incidents("srv-app01")[0]
    assert incident.state == S.SUPPRESSED and incident.decision_code == "ROOT_SUPPRESSED"
    with lab.database.session() as session:
        assert len(session.get(Incident, incident.id).history) <= 4


def test_host_contacted_alone_then_becomes_root(lab):
    lab.down("cedro-fw01", ago=15)
    lab.cycle()
    lab.run(30)
    lab.down("srv-app01", "srv-db01")
    lab.run(20)
    assert len(lab.messages) == 1
    assert lab.state("srv-app01") == S.MONITORING
    results = {i.host: i.result for i in lab.query(Interaction)}
    assert results["srv-app01"] == "VINCULADO_A_CONTATO_EXISTENTE"


def test_redundant_parents_only_block_when_all_are_down(lab):
    lab.world.host("srv-app01").entry.parents.append("srv-arquivos01")
    lab.world.set_probe("CEDRO", "gateway", CheckStatus.OK)
    lab.world.set_probe("CEDRO", "vpn", CheckStatus.OK)
    lab.down("srv-app01", "cedro-fw01", ago=20)
    lab.cycle()
    group = lab.incidents("srv-app01")[0].group_id
    assert group is None  # ainda há caminho por srv-arquivos01


def test_topology_cycle_does_not_hang(lab):
    lab.world.host("cedro-fw01").entry.parents.append("srv-app01")
    lab.down("cedro-fw01", "srv-app01", ago=20)
    assert lab.cycle().errors == 0


def test_parent_of_another_client_is_never_disclosed(lab):
    lab.world.host("delta-srv01").entry.parents.append("boreal-mon01")
    lab.down("boreal-mon01", ago=20)
    lab.down("delta-srv01", ago=20)
    lab.cycle()
    assert lab.state("delta-srv01") == S.MANUAL_REVIEW
    assert all("delta" not in m for m in lab.messages)
    review = lab.notifications(K.MANUAL_REVIEW)[0]
    assert "boreal" not in review.body


def test_simultaneous_failures_of_different_clients_are_not_grouped(lab):
    lab.down("srv-app01", "estrela-erp01", "boreal-app01", ago=20)
    lab.cycle()
    assert len(lab.messages) == 3
    assert lab.query(IncidentGroup) == []


def test_vpn_falling_again_generates_new_contact(lab):
    hosts = lab.world.client_hosts("AURORA")
    for _ in range(2):
        lab.world.vpn_down.add("AURORA")
        lab.down(*hosts)
        lab.run(20)
        lab.world.vpn_down.clear()
        lab.up(*hosts)
        lab.run(5)
    contacts = [m for m in lab.messages if "VPN de Rede Aurora" in m]
    notices = [m for m in lab.messages if "voltaram a comunicar" in m]
    assert len(contacts) == 2 and len(notices) == 2
    assert all(g.closed_at for g in lab.query(IncidentGroup))


def test_gateway_down_but_firewall_reported_up_is_uncertain(lab):
    lab.world.set_probe("CEDRO", "gateway", CheckStatus.FAIL)
    lab.down("srv-app01", ago=20)
    lab.cycle()
    assert lab.state("srv-app01") == S.MANUAL_REVIEW
    assert lab.messages == []


def test_unreachable_without_cause_is_reviewed(lab):
    lab.down("srv-app01", ago=20, state=HostState.UNREACHABLE)
    lab.cycle()
    assert lab.state("srv-app01") == S.MANUAL_REVIEW


# --- Acompanhamento -----------------------------------------------------------------------


def test_group_followup_lists_only_hosts_still_down(lab):
    lab.down("cedro-fw01", "srv-app01", "srv-db01", ago=15)
    lab.cycle()
    lab.run(60)
    lab.world.set_probe("CEDRO", "gateway", CheckStatus.OK)
    lab.up("cedro-fw01", "srv-app01")
    lab.run(245, step=5)
    alerts = lab.notifications(K.FOLLOWUP)
    assert len(alerts) == 1 and alerts[0].status == NotificationStatus.DELIVERED
    assert "srv-db01" in alerts[0].body and "srv-app01" not in alerts[0].body
    assert lab.state("srv-db01") == S.FOLLOWUP_NOTIFIED


def test_followup_waits_for_reliable_data(lab):
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.run(280, step=5)
    lab.world.host("srv-app01").frozen_at = lab.at()
    lab.run(60, step=5)
    assert lab.notifications(K.FOLLOWUP)[0].status == NotificationStatus.SCHEDULED
    lab.world.host("srv-app01").frozen_at = None
    lab.run(5, step=5)
    assert lab.notifications(K.FOLLOWUP)[0].status == NotificationStatus.DELIVERED


def test_late_host_after_group_alert_gets_its_own_deadline(lab):
    lab.down("cedro-fw01", ago=15)
    lab.cycle()
    lab.run(310, step=5)
    lab.down("srv-app01")
    lab.run(20, step=5)
    assert lab.state("srv-app01") == S.MONITORING
    lab.run(290, step=5)
    assert len([n for n in lab.notifications(K.FOLLOWUP) if n.sent_at]) == 1
    lab.run(10, step=5)
    sent = [n for n in lab.notifications(K.FOLLOWUP) if n.sent_at]
    assert len(sent) == 2 and "Host: srv-app01" in sent[1].body


def test_internal_alert_failure_is_retried_without_repeating(lab, monkeypatch):
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.run(295, step=5)

    def fail(*_args):
        raise ConnectionError("canal interno fora do ar")

    monkeypatch.setattr(lab.engine.providers.alerts, "send", fail)
    lab.run(5, step=5)
    assert lab.state("srv-app01") == S.FOLLOWUP_REQUIRED
    monkeypatch.undo()
    lab.run(30, step=5)
    assert lab.state("srv-app01") == S.FOLLOWUP_NOTIFIED
    assert len(lab.world.alerts_sent) == 1


# --- IND ----------------------------------------------------------------------------------


def test_manual_tag_change_is_preserved_on_recovery(lab):
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.world.ind_host("srv-app01").tag = "Aguardando peça"
    lab.up("srv-app01")
    lab.run(5)
    assert lab.world.ind_host("srv-app01").tag == "Aguardando peça"
    restore = [a for a in lab.query(SimulatedAction) if a.type == ActionType.IND_TAG_RESTORE]
    assert restore[0].status == ActionStatus.CANCELLED
    assert len(lab.audit("MANUAL_TAG_PRESERVED")) == 1


def test_host_without_tag_returns_to_no_tag(lab):
    lab.down("srv-arquivos01", ago=15)
    lab.cycle()
    assert lab.world.ind_host("srv-arquivos01").tag == "Contato para o Zap"
    lab.up("srv-arquivos01")
    lab.run(5)
    assert lab.world.ind_host("srv-arquivos01").tag is None


def test_exhausted_ind_action_alerts_once(lab):
    lab.world.ind_comment_failures = 1000
    lab.down("srv-app01", ago=15)
    lab.cycle()
    lab.run(60)
    comment = next(
        a for a in lab.query(SimulatedAction) if a.type == ActionType.IND_CONTACT_COMMENT
    )
    assert comment.status == ActionStatus.FAILED
    assert comment.attempts == lab.settings.ind_max_attempts
    assert len(lab.notifications(K.ACTION_FAILED)) == 1
    assert len(lab.messages) == 1


def test_every_decision_is_audited_without_repetition(lab):
    lab.down("srv-app01", ago=0)
    lab.cycle()
    lab.run(30)
    assert len(lab.audit("WAITING_THRESHOLD")) == 1
    assert len(lab.audit("CONFIRMED")) == 1
    assert len(lab.audit("CLIENT_CONTACT_DELIVERED")) == 1


# --- Regras definidas pela operação ------------------------------------------------------


def test_recovery_notice_waits_for_every_host_of_the_contact(lab):
    lab.down("cedro-fw01", "srv-app01", "srv-db01", ago=15)
    lab.cycle()
    lab.world.set_probe("CEDRO", "gateway", CheckStatus.OK)
    lab.up("cedro-fw01", "srv-app01")
    lab.run(30)
    assert not [m for m in lab.messages if "voltaram a comunicar" in m]
    lab.up("srv-db01")
    lab.run(5)
    notices = [m for m in lab.messages if "voltaram a comunicar" in m]
    assert len(notices) == 1
    assert all(f"- {h} (às" in notices[0] for h in ("cedro-fw01", "srv-app01", "srv-db01"))


def test_recovery_notice_respects_contact_hours(make_lab):
    lab = make_lab(start=datetime.fromisoformat("2026-03-10T17:30:00-03:00"))
    lab.down("estrela-erp01", ago=15)
    lab.cycle()
    lab.run(40)
    lab.up("estrela-erp01")  # 18h10, fora do horário do cliente
    lab.run(60, step=5)
    assert len(lab.messages) == 1
    lab.run(14 * 60, step=10)  # dia seguinte, após 08h00
    assert len(lab.messages) == 2
    assert lab.messages[1].startswith("Bom dia") and "às 18h10 de 10/03" in lab.messages[1]


def test_no_recovery_notice_without_contact(lab):
    lab.world.ind_host("srv-app01").manual_attendance = "analista.ficticio"
    lab.down("srv-app01", ago=20)
    lab.cycle()
    lab.up("srv-app01")
    lab.run(10)
    assert lab.messages == []


def test_analyst_action_is_reported_once(lab):
    lab.world.host("srv-app01").acknowledgement = Acknowledgement("ana", "verificando")
    lab.down("srv-app01")
    lab.cycle()
    lab.run(14)
    assert lab.notifications(K.ANALYST_ACTION) == []  # antes do limite, apenas aguarda
    lab.run(60)
    alerts = lab.notifications(K.ANALYST_ACTION)
    assert len(alerts) == 1 and "ana" in alerts[0].body
    notes = [a for a in lab.query(SimulatedAction) if a.type == ActionType.IND_ANALYST_NOTE]
    assert len(notes) == 1 and notes[0].status == ActionStatus.DONE


def test_own_analyst_note_does_not_block_a_later_outage(lab):
    lab.world.ind_host("srv-app01").manual_attendance = "analista.ficticio"
    lab.down("srv-app01", ago=20)
    lab.cycle()
    lab.world.ind_host("srv-app01").manual_attendance = None
    lab.up("srv-app01")
    lab.run(10)
    lab.down("srv-app01")
    lab.run(16)
    assert len(lab.messages) == 1
