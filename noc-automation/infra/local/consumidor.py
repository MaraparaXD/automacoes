"""Consumidor local (infra/local): traz os eventos da fila do webhook ao banco da automação.

A ordem é: gravar no banco local (com deduplicação por ``event_id``), confirmar o commit e só
então enviar o ``ack``. Se qualquer coisa cair no meio, o evento volta na próxima busca e a
deduplicação impede o efeito duplo. Se a conexão (túnel SSH) cair, tenta de novo com espera
progressiva; a fila na outra ponta guarda tudo enquanto o computador estiver desligado.
"""

from __future__ import annotations

import logging
import random
import threading
from datetime import UTC, datetime

import httpx

from noc_automation.db.database import Database
from noc_automation.services.delivery import record_provider_event

log = logging.getLogger("noc_automation.consumer")
MAX_BACKOFF = 60.0


def store_events(database: Database, events: list[dict]) -> int:
    """Grava no banco da automação. Devolve quantos eram novos."""
    now = datetime.now(UTC)
    new = 0
    with database.session() as session:
        for event in events:
            stored = record_provider_event(
                session,
                event_id=event["event_id"],
                kind=event["kind"],
                provider_message_id=event.get("provider_message_id"),
                status=event.get("status"),
                occurred_at=datetime.fromtimestamp(event["occurred_at"], UTC),
                received_at=now,
                error_code=event.get("error_code"),
                error_title=event.get("error_title"),
                sender_hash=event.get("sender_hash"),
                text=event.get("text"),
            )
            new += stored
        session.commit()
    return new


def pull_once(client: httpx.Client, database: Database, limit: int = 200) -> int:
    """Uma rodada: busca, grava, confirma. Devolve quantos eventos foram buscados."""
    response = client.get("/internal/events", params={"limit": limit})
    response.raise_for_status()
    events = response.json()["events"]
    if not events:
        return 0
    new = store_events(database, events)
    ack = client.post("/internal/ack", json={"seqs": [e["seq"] for e in events]})
    ack.raise_for_status()
    log.info("eventos consumidos", extra={"fetched": len(events), "new": new})
    return len(events)


def run_consumer(
    api_url: str,
    token: str,
    database: Database,
    *,
    interval: float = 5.0,
    stop: threading.Event | None = None,
    client: httpx.Client | None = None,
) -> None:
    stop = stop or threading.Event()
    own_client = client is None
    client = client or httpx.Client(
        base_url=api_url, headers={"Authorization": f"Bearer {token}"}, timeout=15.0
    )
    failures = 0
    try:
        while not stop.is_set():
            try:
                busy = pull_once(client, database) > 0
                failures = 0
                wait = 0.0 if busy else interval
            except (httpx.HTTPError, OSError, KeyError, ValueError) as error:
                failures += 1
                wait = min(MAX_BACKOFF, interval * 2**failures) * random.uniform(0.8, 1.2)
                log.warning(
                    "fila indisponível (%s); nova tentativa em %.0fs", type(error).__name__, wait
                )
            stop.wait(wait)
    finally:
        if own_client:
            client.close()


def main(argv: list[str] | None = None) -> int:
    """Uso: python infra/local/consumidor.py [--api-url URL] [--ambiente lab-real]."""
    import argparse
    import os
    import signal
    import sys
    from pathlib import Path

    import integracoes

    parser = argparse.ArgumentParser(description="Consome os eventos do webhook da VPS")
    parser.add_argument("--api-url", default="http://127.0.0.1:8082")
    parser.add_argument("--ambiente", default="lab-real", choices=["lab-real", "offline"])
    parser.add_argument("--intervalo", type=float, default=5.0)
    args = parser.parse_args(argv)
    token = os.environ.get("WEBHOOK_INTERNAL_TOKEN", "")
    secrets_file = integracoes.SECRETS_DIR / "webhook-consumer.env"
    if not token and secrets_file.exists():
        for line in secrets_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("WEBHOOK_INTERNAL_TOKEN="):
                token = line.split("=", 1)[1].strip()
    if not token:
        print(f"Defina WEBHOOK_INTERNAL_TOKEN (ou grave-o em {secrets_file}).", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    data = Path(__file__).resolve().parents[2] / "data" / "laboratorio" / args.ambiente / "noc.db"
    database = Database(f"sqlite:///{data.as_posix()}")
    database.initialize()
    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: stop.set())
    run_consumer(args.api_url, token, database, interval=args.intervalo, stop=stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
