"""Serviço de webhook (assinatura, validação, fila durável), consumidor local e fim-a-fim."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from noc_webhook.app import WebhookSettings, create_internal_app, create_public_app
from noc_webhook.parser import sender_hash
from noc_webhook.security import sign
from noc_webhook.store import EventStore

from noc_automation import safety
from noc_automation.app import build_engine
from noc_automation.db.database import Database
from noc_automation.db.models import Interaction, ProviderEvent
from noc_automation.domain.enums import IncidentState, NotificationKind, NotificationStatus
from noc_automation.providers.mock.providers import MockWhatsAppProvider
from noc_automation.services.delivery import recipient_hash

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "local"))

import consumidor

SECRET = "s" * 32
VERIFY = "verify-token-123"
INTERNAL = "internal-token-456"
PHONE_ID, WABA = "123456789012345", "999000111"
PATH = "/webhook/prod"


@pytest.fixture(autouse=True)
def loopback_for_asyncio(monkeypatch):
    """O TestClient precisa de um socketpair em loopback (asyncio no Windows).

    Testes de CLI instalam, de forma irreversível, o guard de rede do pacote; aqui ele é
    neutralizado só durante estes testes. A fixture global continua proibindo qualquer
    destino que não seja 127.0.0.1/::1.
    """
    monkeypatch.setattr(safety, "_BLOCKED_EVENTS", frozenset())


def make_settings(tmp_path, **overrides) -> WebhookSettings:
    values = {
        "app_secret": SECRET,
        "verify_token": VERIFY,
        "phone_number_id": PHONE_ID,
        "business_account_id": WABA,
        "db_path": tmp_path / "events.db",
        "internal_token": INTERNAL,
        **overrides,
    }
    return WebhookSettings(**values)


@pytest.fixture
def store(tmp_path):
    instance = EventStore(tmp_path / "events.db")
    yield instance
    instance.close()


@pytest.fixture
def public(tmp_path, store):
    return TestClient(create_public_app(make_settings(tmp_path), store))


@pytest.fixture
def internal(tmp_path, store):
    return TestClient(
        create_internal_app(make_settings(tmp_path), store),
        headers={"Authorization": f"Bearer {INTERNAL}"},
    )


def payload(statuses=(), messages=(), phone=PHONE_ID, waba=WABA) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": waba,
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": phone,
                            },
                            "statuses": list(statuses),
                            "messages": list(messages),
                        },
                    }
                ],
            }
        ],
    }


def status(wamid="wamid.A", state="delivered", ts=1_800_000_000, **extra) -> dict:
    return {
        "id": wamid,
        "status": state,
        "timestamp": str(ts),
        "recipient_id": "5511999999999",
        **extra,
    }


def post(client, body: dict | bytes, secret=SECRET, signature=None, **kwargs):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {
        "X-Hub-Signature-256": signature or sign(secret, raw),
        "Content-Type": "application/json",
    }
    return client.post(PATH, content=raw, headers=headers, **kwargs)


# --- verificação inicial (GET) ------------------------------------------------------------


def test_verification_echoes_the_challenge(public):
    reply = public.get(
        PATH,
        params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1158201444"},
    )
    assert reply.status_code == 200 and reply.text == "1158201444"


@pytest.mark.parametrize(
    "params",
    [
        {"hub.mode": "subscribe", "hub.verify_token": "errado", "hub.challenge": "1"},
        {"hub.mode": "unsubscribe", "hub.verify_token": VERIFY, "hub.challenge": "1"},
        {"hub.mode": "subscribe", "hub.challenge": "1"},
        {},
    ],
)
def test_verification_with_wrong_token_or_mode_is_refused(public, params):
    assert public.get(PATH, params=params).status_code == 403


def test_verification_rejects_a_hostile_challenge(public):
    params = {"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "<script>"}
    assert public.get(PATH, params=params).status_code == 400


# --- assinatura e recebimento (POST) ------------------------------------------------------


def test_signed_event_is_stored_without_private_data(public, store):
    body = payload(
        statuses=[status("wamid.A", "delivered"), status("wamid.A", "read", ts=1_800_000_005)],
        messages=[
            {
                "id": "wamid.IN",
                "from": "5511999999999",
                "timestamp": "1800000100",
                "type": "text",
                "text": {"body": "segredo"},
            }
        ],
    )
    reply = post(public, body)
    assert reply.status_code == 200 and reply.json() == {"received": 3, "new": 3}
    rows = store.pending()
    assert {r["event_id"] for r in rows} == {
        "st:wamid.A:delivered",
        "st:wamid.A:read",
        "in:wamid.IN",
    }
    dump = json.dumps(rows)
    # Telefone nunca é guardado. O texto só existe na mensagem RECEBIDA (a resposta do cliente,
    # que o NOC registra no IND), nunca nos eventos de status.
    assert "5511999999999" not in dump
    assert [r["text"] for r in rows if r["kind"] == "STATUS"] == [None, None]
    inbound = next(r for r in rows if r["kind"] == "INBOUND")
    assert inbound["text"] == "segredo"
    assert inbound["sender_hash"] == sender_hash("5511999999999") == recipient_hash("5511999999999")


@pytest.mark.parametrize("header", [None, "", "sha256=", "sha256=00", "md5=abc"])
def test_missing_or_malformed_signature_is_refused(public, store, header):
    raw = json.dumps(payload([status()])).encode()
    headers = {} if header is None else {"X-Hub-Signature-256": header}
    assert public.post(PATH, content=raw, headers=headers).status_code == 403
    assert store.pending() == []


def test_signature_made_with_another_secret_is_refused(public, store):
    assert post(public, payload([status()]), secret="outro-segredo").status_code == 403
    assert store.pending() == []


def test_signature_is_checked_on_the_original_bytes(public, store):
    body = payload([status()])
    original = json.dumps(body).encode()
    reformatted = json.dumps(body, indent=4).encode()  # mesmo JSON, bytes diferentes
    assert post(public, reformatted, signature=sign(SECRET, original)).status_code == 403
    assert store.pending() == []


def test_tampered_body_is_refused(public, store):
    raw = json.dumps(payload([status(state="delivered")])).encode()
    tampered = raw.replace(b"delivered", b"read")
    assert post(public, tampered, signature=sign(SECRET, raw)).status_code == 403
    assert store.pending() == []


def test_invalid_payload_with_a_valid_signature_is_refused(public, store):
    assert post(public, b"isto nao e json").status_code == 400
    assert post(public, {"object": "page", "entry": []}).status_code == 400
    assert (
        post(public, payload([{"id": "x", "status": "inventado", "timestamp": "1"}])).status_code
        == 400
    )
    assert post(public, payload([status(ts="nada")])).status_code == 400
    assert store.pending() == []


def test_oversized_body_is_refused_before_processing(tmp_path, store):
    client = TestClient(create_public_app(make_settings(tmp_path, max_body_bytes=2000), store))
    huge = payload([status(wamid="w" * 5000)])
    assert post(client, huge).status_code == 413
    assert store.pending() == []


def test_events_for_another_account_or_number_are_ignored(public, store):
    assert post(public, payload([status()], phone="999")).json() == {"received": 0, "new": 0}
    assert post(public, payload([status()], waba="outra")).json() == {"received": 0, "new": 0}
    assert store.pending() == []


def test_duplicate_delivery_of_the_same_event_is_stored_once(public, store):
    body = payload([status()])
    assert post(public, body).json()["new"] == 1
    assert post(public, body).json() == {"received": 1, "new": 0}
    assert len(store.pending()) == 1


def test_failure_event_keeps_the_error_code(public, store):
    body = payload(
        [status(state="failed", errors=[{"code": 131026, "title": "Message undeliverable"}])]
    )
    post(public, body)
    [row] = store.pending()
    assert (row["status"], row["error_code"], row["error_title"]) == (
        "failed",
        "131026",
        "Message undeliverable",
    )


def test_docs_and_internal_routes_are_not_public(public):
    for path in ("/docs", "/openapi.json", "/internal/events", "/healthz"):
        assert public.get(path).status_code == 404


def test_requests_are_not_logged_with_query_strings_or_tokens(public, caplog):
    caplog.set_level("DEBUG")
    public.get(
        PATH,
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "errado-secreto",
            "hub.challenge": "1",
        },
    )
    post(public, payload([status()]), secret="x")
    # Só os logs do SERVIÇO contam: o cliente de teste (httpx) registra a própria URL.
    server_logs = " ".join(
        r.getMessage() for r in caplog.records if r.name.startswith(("noc_webhook", "uvicorn"))
    )
    assert server_logs  # o serviço registrou a recusa...
    assert "errado-secreto" not in server_logs and SECRET not in server_logs  # ...sem segredos


# --- fila durável e API interna -----------------------------------------------------------


def test_events_survive_a_restart_while_the_local_machine_is_off(tmp_path):
    first = EventStore(tmp_path / "q.db")
    client = TestClient(create_public_app(make_settings(tmp_path), first))
    post(client, payload([status("wamid.1"), status("wamid.2")]))
    first.close()
    second = EventStore(tmp_path / "q.db")  # reinício do serviço
    assert [r["provider_message_id"] for r in second.pending()] == ["wamid.1", "wamid.2"]
    second.close()


def test_internal_api_requires_the_token(tmp_path, store):
    app = create_internal_app(make_settings(tmp_path), store)
    anonymous = TestClient(app)
    assert anonymous.get("/internal/events").status_code == 401
    assert (
        anonymous.get("/internal/events", headers={"Authorization": "Bearer errado"}).status_code
        == 401
    )
    assert anonymous.post("/internal/ack", json={"seqs": [1]}).status_code == 401
    disabled = TestClient(create_internal_app(make_settings(tmp_path, internal_token=""), store))
    assert disabled.get("/internal/events", headers={"Authorization": "Bearer "}).status_code == 503


def test_ack_is_idempotent_and_removes_only_confirmed_events(public, internal, store):
    post(public, payload([status("wamid.1"), status("wamid.2")]))
    events = internal.get("/internal/events").json()["events"]
    assert [e["provider_message_id"] for e in events] == ["wamid.1", "wamid.2"]
    assert internal.post("/internal/ack", json={"seqs": [events[0]["seq"]]}).json() == {"acked": 1}
    assert internal.post("/internal/ack", json={"seqs": [events[0]["seq"]]}).json() == {"acked": 0}
    assert [
        e["provider_message_id"] for e in internal.get("/internal/events").json()["events"]
    ] == ["wamid.2"]
    assert internal.get("/healthz").json()["pending"] == 1


def test_secrets_are_required_and_the_path_is_validated(tmp_path):
    with pytest.raises(ValueError):
        WebhookSettings(app_secret="", verify_token="x")
    with pytest.raises(ValueError):
        make_settings(tmp_path, path="/../etc")


# --- consumidor local ---------------------------------------------------------------------


@pytest.fixture
def local_db(tmp_path):
    database = Database(f"sqlite:///{(tmp_path / 'noc.db').as_posix()}", durable=False)
    database.initialize()
    yield database
    database.dispose()


def count_events(database) -> int:
    with database.session() as session:
        return session.query(ProviderEvent).count()


def test_consumer_stores_then_acks_and_never_duplicates(public, internal, store, local_db):
    post(public, payload([status("wamid.1"), status("wamid.1", "read")]))
    assert consumidor.pull_once(internal, local_db) == 2
    assert count_events(local_db) == 2 and store.pending() == []
    assert consumidor.pull_once(internal, local_db) == 0


def test_crash_between_storing_and_acking_replays_without_duplicates(
    public, internal, store, local_db
):
    post(public, payload([status("wamid.1")]))
    events = internal.get("/internal/events").json()["events"]
    consumidor.store_events(local_db, events)  # gravou, mas caiu antes do ack
    assert len(store.pending()) == 1
    assert consumidor.pull_once(internal, local_db) == 1  # volta a buscar o mesmo evento
    assert count_events(local_db) == 1 and store.pending() == []


class FlakyTunnel:
    """O túnel cai nas duas primeiras tentativas e depois volta."""

    def __init__(self, real: TestClient) -> None:
        self.real, self.calls = real, 0

    def get(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= 2:
            raise httpx.ConnectError("túnel SSH fora do ar")
        return self.real.get(*args, **kwargs)

    def post(self, *args, **kwargs):
        return self.real.post(*args, **kwargs)


def test_consumer_reconnects_after_the_tunnel_drops(public, internal, local_db, monkeypatch):
    post(public, payload([status("wamid.1")]))
    tunnel, stop = FlakyTunnel(internal), threading.Event()
    monkeypatch.setattr(consumidor.random, "uniform", lambda *_: 0.001)
    worker = threading.Thread(
        target=consumidor.run_consumer,
        args=("http://127.0.0.1:1", "x", local_db),
        kwargs={"interval": 0.01, "stop": stop, "client": tunnel},
    )
    worker.start()
    deadline = time.monotonic() + 10
    while count_events(local_db) < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    stop.set()
    worker.join(5)
    assert tunnel.calls >= 3 and count_events(local_db) == 1


# --- fim a fim ----------------------------------------------------------------------------


class MetaLike(MockWhatsAppProvider):
    def send(self, reference, recipient, body):
        super().send(reference, recipient, body)
        return "wamid.E2E"


def test_end_to_end_signed_delivery_confirms_the_contact(
    make_lab, tmp_path, store, internal, public
):
    lab = make_lab()
    lab.engine = build_engine(
        lab.settings, lab.clock, lab.database, lab.world, whatsapp=MetaLike(lab.world)
    )
    lab.down("srv-app01", ago=20)
    lab.run(1)
    assert lab.state("srv-app01") == IncidentState.CONTACT_PENDING  # aceito, ainda sem entrega

    # O computador local "desligou": a Meta entrega o evento ao webhook mesmo assim.
    now = int(lab.clock.now().timestamp())
    assert post(public, payload([status("wamid.E2E", "delivered", ts=now)])).status_code == 200
    assert post(public, payload([status("wamid.E2E", "delivered", ts=now)])).json()["new"] == 0

    # O computador volta: o consumidor traz o evento e o ciclo seguinte confirma o contato.
    assert consumidor.pull_once(internal, lab.database) == 1
    lab.run(1)
    [contact] = lab.notifications(NotificationKind.CLIENT_CONTACT)
    assert contact.status is NotificationStatus.DELIVERED
    assert lab.state("srv-app01") == IncidentState.MONITORING
    assert len(lab.query(Interaction)) == 1
    lab.run(2)
    assert len(lab.query(Interaction)) == 1 and len(lab.messages) == 1
