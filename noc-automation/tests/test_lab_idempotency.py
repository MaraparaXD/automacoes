"""Problemas 02 e 03: idempotência entre perfis e canal de alertas internos do NOC N1."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest

from noc_automation.app import build_engine
from noc_automation.db.database import Database
from noc_automation.db.models import AuditLog, Notification
from noc_automation.domain.enums import NotificationKind, NotificationStatus
from noc_automation.providers.base import ProviderError, RetryableDeliveryError
from noc_automation.providers.mock.providers import MockAlertProvider
from noc_automation.safety import authorize_lab_provider
from noc_automation.services.delivery import (
    conversation_window_open,
    recipient_hash,
    record_provider_event,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "local"))

import automacao
import integracoes

CONFIG = integracoes.WhatsAppConfig("t" * 40, "123456789012345", "5511900000000")


@pytest.fixture
def meta(monkeypatch):
    class Meta:
        requests: list
        reply: object = None
        counter = 0

        def __call__(self, request, timeout):
            self.requests.append(request)
            if isinstance(self.reply, Exception):
                raise self.reply
            Meta.counter += 1
            return io.BytesIO(json.dumps({"messages": [{"id": f"wamid.{Meta.counter}"}]}).encode())

    fake = Meta()
    fake.requests = []
    monkeypatch.setattr(integracoes.urllib.request, "urlopen", fake)
    monkeypatch.setattr(integracoes, "KILL_SWITCH", Path("nao-existe") / "DISABLE")
    return fake


def real_engine(lab, tmp_path, database=None, window=None):
    """Monta o que ``automacao.py --whatsapp`` monta: clientes e NOC N1 sobre o mesmo razão."""
    database = database or lab.database
    ledger = integracoes.SendLedger(tmp_path / "ledger.db", "lab-real")
    resolve = automacao.stable_reference(database)
    client = integracoes.MetaMessenger(
        CONFIG, {}, ledger, label=integracoes.CLIENT_LABEL, kind="client", resolve_ref=resolve,
        window_open=window,
    )  # fmt: skip
    alerts = integracoes.MetaMessenger(
        CONFIG, {}, ledger, label=integracoes.ALERT_LABEL, kind="noc-n1", resolve_ref=resolve,
        window_open=window,
    )  # fmt: skip
    for provider in (client, alerts):
        authorize_lab_provider(provider)
    return build_engine(
        lab.settings, lab.clock, database, lab.world, whatsapp=client, alerts=alerts
    )


def test_second_run_with_the_same_flags_sends_nothing(lab, meta, tmp_path):
    lab.down("srv-app01", ago=20)
    lab.engine = real_engine(lab, tmp_path)
    lab.run(1)
    for _ in range(3):
        lab.engine = real_engine(lab, tmp_path)  # reinício do serviço
        lab.run(1)
    assert len(meta.requests) == 1


def test_adding_comentar_never_notifies_an_attended_incident_again(lab, meta, tmp_path):
    """Sequência reproduzida na revisão: --whatsapp, --whatsapp, --whatsapp --comentar."""
    lab.down("srv-app01", ago=20)
    lab.engine = real_engine(lab, tmp_path)
    lab.run(1)
    lab.engine = real_engine(lab, tmp_path)
    lab.run(1)
    # A terceira execução usa o mesmo ambiente (mesmo banco e razão): outro provedor de IND.
    assert automacao.runtime_paths(whatsapp=True, comentar=True) == automacao.runtime_paths(
        whatsapp=True, comentar=False
    )
    lab.engine = real_engine(lab, tmp_path)
    lab.run(3)
    assert len(meta.requests) == 1


def test_recreated_database_cannot_resend_the_same_outage(lab, meta, tmp_path):
    """Troca de parâmetros ou perda do banco: o razão reconhece o mesmo fato."""
    lab.down("srv-app01", ago=20)
    lab.engine = real_engine(lab, tmp_path)
    lab.run(1)
    assert len(meta.requests) == 1
    other = Database(f"sqlite:///{(tmp_path / 'novo.db').as_posix()}", durable=False)
    lab.databases.append(other)
    lab.database = other
    lab.engine = real_engine(lab, tmp_path, database=other)
    lab.run(2)
    assert len(meta.requests) == 1
    [contact] = lab.notifications(NotificationKind.CLIENT_CONTACT)
    assert contact.status is NotificationStatus.ACCEPTED  # sem webhook, nunca "entregue"


def test_offline_and_real_environments_never_share_a_ledger():
    assert automacao.environment_for(whatsapp=False) != automacao.environment_for(whatsapp=True)


def test_concurrent_reservation_allows_one_sender(tmp_path):
    ledger = integracoes.SendLedger(tmp_path / "l.db", "lab-real")
    other = integracoes.SendLedger(tmp_path / "l.db", "lab-real")
    assert ledger.reserve("ref", "dest", "client") == ("NEW", None)
    assert other.reserve("ref", "dest", "client") == ("IN_DOUBT", None)
    ledger.complete("ref", "dest", "client", "wamid.9")
    assert other.reserve("ref", "dest", "client") == ("DONE", "wamid.9")


def test_send_in_doubt_is_never_repeated(meta, tmp_path):
    ledger = integracoes.SendLedger(tmp_path / "l.db", "lab-real")
    channel = integracoes.MetaMessenger(CONFIG, {}, ledger)
    ledger.reserve("ref", channel._recipient_key(), "client")  # queda no meio do envio
    with pytest.raises(ProviderError, match="não será repetido"):
        channel.send("ref", "x", "corpo")
    assert meta.requests == []
    assert channel.lookup("ref").name == "UNKNOWN"


def test_provably_failed_send_releases_the_reservation(meta, tmp_path):
    channel = integracoes.MetaMessenger(
        CONFIG, {}, integracoes.SendLedger(tmp_path / "l.db", "lab-real")
    )
    meta.reply = urllib.error.HTTPError("u", 400, "x", {}, io.BytesIO(b"{}"))
    with pytest.raises(integracoes.DeliveryError):
        channel.send("ref", "x", "corpo")
    meta.reply = None
    assert channel.send("ref", "x", "corpo").startswith("wamid.")


def test_kill_switch_blocks_every_real_send(meta, tmp_path, monkeypatch):
    switch = tmp_path / "DISABLE_REAL_SENDS"
    monkeypatch.setattr(integracoes, "KILL_SWITCH", switch)
    channel = integracoes.MetaMessenger(
        CONFIG, {}, integracoes.SendLedger(tmp_path / "l.db", "lab-real")
    )
    switch.write_text("off")
    with pytest.raises(RetryableDeliveryError, match="kill switch"):
        channel.send("ref", "x", "corpo")
    assert meta.requests == []
    switch.unlink()
    assert channel.send("ref", "x", "corpo")


def test_free_text_outside_the_24h_window_is_refused_without_burning_the_send(meta, tmp_path):
    open_window = {"value": False}
    channel = integracoes.MetaMessenger(
        CONFIG,
        {},
        integracoes.SendLedger(tmp_path / "l.db", "lab-real"),
        window_open=lambda: open_window["value"],
    )
    with pytest.raises(integracoes.WindowClosedError):
        channel.send("ref", "x", "corpo")
    assert meta.requests == []
    open_window["value"] = True
    assert channel.send("ref", "x", "corpo")
    assert len(meta.requests) == 1


def test_inbound_message_opens_the_conversation_window(lab):
    now = lab.clock.now()
    number = CONFIG.test_number
    with lab.database.session() as session:
        assert not conversation_window_open(session, number, now)
        record_provider_event(
            session,
            event_id="in:1",
            kind="INBOUND",
            occurred_at=now,
            received_at=now,
            sender_hash=recipient_hash(number),
        )
        session.commit()
    lab.run(1)
    with lab.database.session() as session:
        assert conversation_window_open(session, number, lab.clock.now())
        assert not conversation_window_open(session, number, lab.clock.now() + timedelta(hours=25))


def test_hello_world_template_uses_the_configured_recipient_only(meta):
    integracoes.send_template(CONFIG)
    body = json.loads(meta.requests[0].data)
    assert body["to"] == CONFIG.test_number
    assert body["type"] == "template" and body["template"]["name"] == "hello_world"


# --- configuração e segredos --------------------------------------------------------------


def write_env(path: Path, **overrides: str) -> Path:
    values = {
        "WHATSAPP_API_VERSION": "v27.0",
        "WHATSAPP_TOKEN": "T" * 60,
        "WHATSAPP_PHONE_NUMBER_ID": "123456789012345",
        "WHATSAPP_BUSINESS_ACCOUNT_ID": "111",
        "WHATSAPP_APP_ID": "222",
        "WHATSAPP_APP_SECRET": "S" * 32,
        "WHATSAPP_VERIFY_TOKEN": "V" * 40,
        "WHATSAPP_TEST_NUMBER": "5511900000000",
        **overrides,
    }
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


def test_config_loads_every_documented_variable(tmp_path):
    config = integracoes.WhatsAppConfig.load(write_env(tmp_path / "w.env"))
    assert config.api_version == "v27.0" and config.test_number == "5511900000000"
    assert (config.business_account_id, config.app_id) == ("111", "222")


def test_secrets_never_appear_in_repr_or_errors(tmp_path):
    config = integracoes.WhatsAppConfig.load(write_env(tmp_path / "w.env"))
    assert "T" * 20 not in repr(config) and "S" * 20 not in repr(config)
    with pytest.raises(SystemExit) as caught:
        integracoes.WhatsAppConfig.load(write_env(tmp_path / "x.env", WHATSAPP_TEST_NUMBER=""))
    assert "WHATSAPP_TEST_NUMBER" in str(caught.value) and "T" * 20 not in str(caught.value)


def test_missing_test_number_blocks_any_send(tmp_path):
    env = write_env(tmp_path / "w.env", WHATSAPP_TEST_NUMBER="")
    with pytest.raises(SystemExit):
        integracoes.WhatsAppConfig.load(env)


@pytest.mark.parametrize("version", ["27", "v27", "latest", "v27.0; DROP"])
def test_invalid_api_version_is_refused(version):
    with pytest.raises(ValueError):
        integracoes.WhatsAppConfig("t" * 40, "123456789012345", "5511900000000", version)


# --- Problema 03: canal de alertas internos -----------------------------------------------


class FailingAlerts(MockAlertProvider):
    calls = 0

    def send(self, reference, recipient, body):
        FailingAlerts.calls += 1
        raise RetryableDeliveryError("canal de alertas indisponível", timedelta(minutes=2))


def test_alert_channel_failure_ends_in_human_review_without_alerting_itself(lab):
    FailingAlerts.calls = 0
    lab.engine = build_engine(
        lab.settings, lab.clock, lab.database, lab.world, alerts=FailingAlerts(lab.world)
    )
    lab.down("srv-app01", ago=20)
    lab.run(1)
    lab.run(6 * 60, step=5)
    alerts = lab.notifications(NotificationKind.FOLLOWUP)
    assert len(alerts) == 1 and alerts[0].status is NotificationStatus.UNKNOWN
    assert FailingAlerts.calls == lab.settings.alert_max_attempts
    undelivered = lab.query(AuditLog, AuditLog.decision == "INTERNAL_ALERT_UNDELIVERED")
    assert len(undelivered) == 1
    internal = [n for n in lab.query(Notification) if n.kind is not NotificationKind.CLIENT_CONTACT]
    assert [n.kind for n in internal] == [NotificationKind.FOLLOWUP]  # nenhum alerta sobre o alerta


def test_marker_recipient_never_sends(monkeypatch, tmp_path):
    """A verificação de leitura usa um marcador no lugar do número: enviar com ele é recusado."""
    calls = []
    monkeypatch.setattr(integracoes.urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    env = tmp_path / "w.env"
    env.write_text(
        "WHATSAPP_TOKEN=" + "t" * 40 + "\nWHATSAPP_PHONE_NUMBER_ID=123456789012345\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit):
        integracoes.WhatsAppConfig.load(env)  # envio normal exige o número
    config = integracoes.WhatsAppConfig.load(env, require_number=False)
    assert config.test_number == integracoes.NO_RECIPIENT
    with pytest.raises(SystemExit):
        integracoes.post_message(config, {"type": "text", "text": {"body": "x"}})
    assert calls == []


def test_number_accepts_common_phone_formatting(tmp_path):
    env = tmp_path / "w.env"
    env.write_text(
        "WHATSAPP_TOKEN=" + "t" * 40 + "\nWHATSAPP_PHONE_NUMBER_ID=123456789012345\n"
        "WHATSAPP_TEST_NUMBER=+55 (11) 91234-5678\n",
        encoding="utf-8",
    )
    assert integracoes.WhatsAppConfig.load(env).test_number == "5511912345678"
