"""Integrações do laboratório (infra/local), com a Meta e o Checkmk substituídos."""

import io
import json
import socket
import sys
import urllib.error
from pathlib import Path

import pytest

import noc_automation
from noc_automation.db.models import Notification
from noc_automation.domain.enums import NotificationKind
from noc_automation.engine import NocEngine
from noc_automation.providers.base import (
    DeliveryError,
    DeliveryStatus,
    ProviderError,
    RetryableDeliveryError,
)
from noc_automation.safety import SafetyError, authorize_lab_provider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "local"))

import automacao
import integracoes

CONFIG = integracoes.WhatsAppConfig("t" * 40, "123456789012345", "5511900000000")


@pytest.fixture
def meta(monkeypatch):
    """Meta fictícia: registra os pedidos e responde com ``meta.reply``."""

    class Meta:
        requests: list = []
        reply: object = {"messages": [{"id": "wamid.1"}]}

        def __call__(self, request, timeout):
            self.requests.append(request)
            if isinstance(self.reply, Exception):
                raise self.reply
            return io.BytesIO(json.dumps(self.reply).encode())

    fake = Meta()
    fake.requests = []
    monkeypatch.setattr(integracoes.urllib.request, "urlopen", fake)
    return fake


def http_error(status, body, headers=None):
    return urllib.error.HTTPError(
        "u", status, "x", headers or {}, io.BytesIO(json.dumps(body).encode())
    )


def messenger(tmp_path, **clients):
    return integracoes.MetaMessenger(CONFIG, clients, tmp_path / "enviadas.json")


def test_every_message_goes_to_the_test_number(meta, tmp_path):
    channel = integracoes.MetaMessenger(
        CONFIG, {"+5500900000001": "Cliente Teste 01"}, tmp_path / "enviadas.json"
    )
    channel.send("a", "+5500900000001", "corpo")
    channel.send("b", "equipe-noc", "alerta")
    bodies = [json.loads(r.data) for r in meta.requests]
    assert {b["to"] for b in bodies} == {"5511900000000"}
    assert bodies[0]["text"]["body"] == "*[TESTE] Para: Cliente Teste 01*\n\ncorpo"
    assert bodies[1]["text"]["body"].startswith("*[TESTE] Para: NOC N1*")
    assert meta.requests[0].full_url == (
        "https://graph.facebook.com/v27.0/123456789012345/messages"
    )
    assert channel.lookup("a") is DeliveryStatus.ACCEPTED
    assert channel.lookup("outra") is DeliveryStatus.UNKNOWN


def test_message_content_cannot_override_the_test_destination(meta):
    integracoes.post_message(
        CONFIG,
        {
            "type": "text",
            "to": "5511999999999",
            "messaging_product": "other",
            "text": {"body": "synthetic"},
        },
    )
    body = json.loads(meta.requests[0].data)
    assert body["to"] == CONFIG.test_number
    assert body["messaging_product"] == "whatsapp"


def test_rate_limit_honors_retry_after(meta):
    meta.reply = http_error(429, {}, {"Retry-After": "45"})
    with pytest.raises(RetryableDeliveryError) as caught:
        integracoes.post_message(CONFIG, {"type": "text"})
    assert caught.value.retry_after.total_seconds() == 45


def test_runtime_profiles_never_share_persistent_state_or_logs():
    profiles = {
        automacao.runtime_paths(whatsapp=whatsapp, comentar=comentar)
        for whatsapp, comentar in ((False, False), (True, False), (False, True), (True, True))
    }
    assert len(profiles) == 4
    assert len({data for data, _logs in profiles}) == 4
    assert len({logs for _data, logs in profiles}) == 4


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (http_error(401, {"error": {"code": 190, "message": "expired"}}), DeliveryError),
        (http_error(400, {}), DeliveryError),
        (http_error(503, {}), ProviderError),
        (urllib.error.URLError(socket.gaierror("dns")), DeliveryError),
        (urllib.error.URLError(TimeoutError("lento")), ProviderError),
        (TimeoutError("lento"), ProviderError),
        ({"inesperado": True}, ProviderError),
    ],
)
def test_only_proven_failures_allow_resending(meta, reply, expected):
    meta.reply = reply
    with pytest.raises(ProviderError) as caught:
        integracoes.post_message(CONFIG, {"type": "text"})
    assert type(caught.value) is expected
    assert CONFIG.token not in str(caught.value)


def test_network_rule_only_opens_meta_during_a_send():
    allowed = integracoes.network_allowed
    meta_ip = (None, ("157.240.0.1", 443))
    assert allowed("socket.connect", (None, ("127.0.0.1", 8080)))
    assert not allowed("socket.connect", meta_ip)
    assert not allowed("socket.getaddrinfo", ("graph.facebook.com", 443))
    with integracoes._meta_connection():
        assert allowed("socket.connect", meta_ip)
        assert allowed("socket.getaddrinfo", ("graph.facebook.com", 443))
        assert not allowed("socket.getaddrinfo", ("example.com", 443))
        assert not allowed("socket.connect", (None, ("157.240.0.1", 80)))
    assert not allowed("socket.connect", meta_ip)


@pytest.mark.parametrize(
    ("phone_id", "number"), [("abc", "5511900000000"), ("123456", "11900"), ("", "")]
)
def test_invalid_configuration_is_refused(phone_id, number):
    with pytest.raises(ValueError):
        integracoes.WhatsAppConfig("t" * 40, phone_id, number)


def test_unauthorized_real_provider_is_rejected(lab, tmp_path):
    providers = {**vars(lab.engine.providers), "whatsapp": messenger(tmp_path)}
    with pytest.raises(SafetyError):
        NocEngine(lab.settings, lab.clock, lab.database, type(lab.engine.providers)(**providers))


def test_package_never_authorizes_real_providers():
    package = Path(noc_automation.__file__).parent
    callers = [
        path.name
        for path in package.rglob("*.py")
        if "authorize_lab_provider(" in path.read_text(encoding="utf-8")
    ]
    assert callers == ["safety.py"]


def test_full_flow_with_authorized_whatsapp(lab, meta, tmp_path):
    from noc_automation.app import build_engine

    channel = messenger(tmp_path)
    authorize_lab_provider(channel)
    lab.engine = build_engine(
        lab.settings, lab.clock, lab.database, lab.world, whatsapp=channel, alerts=channel
    )
    lab.down("srv-app01", ago=20)
    assert lab.cycle().errors == 0
    assert len(meta.requests) == 1
    assert lab.world.whatsapp_sent == []
    with lab.database.session() as session:
        [sent] = session.query(Notification).filter_by(kind=NotificationKind.CLIENT_CONTACT)
        assert sent.status.name == "ACCEPTED"
        assert sent.provider_message_id == "wamid.1"
    assert lab.incidents("srv-app01")[0].contacted_at is None
    assert lab.world.ind_host("srv-app01").comments == []


def test_refused_checkmk_comment_is_retried(lab, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise SystemExit("API do Checkmk: 500")

    monkeypatch.setattr(integracoes.lab, "api", refuse)
    lab.world.live_comments = {}
    provider = integracoes.CheckmkIndProvider(lab.world, write=True)
    with pytest.raises(ProviderError):
        provider.add_comment("r", lab.world.host("srv-app01").entry.key, "texto")
