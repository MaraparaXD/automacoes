"""Linha de comando do webhook.

python -m noc_webhook serve   --env-file ARQUIVO     (VPS: loopback; Nginx na frente)
python -m noc_webhook stats   --env-file ARQUIVO
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from pathlib import Path

from noc_webhook.app import WebhookSettings, create_internal_app, create_public_app
from noc_webhook.store import EventStore


class JsonFormatter(logging.Formatter):
    """Logs estruturados. Só campos explícitos: nunca corpo, query string ou telefone."""

    _EXTRA = ("received", "new", "ignored", "fetched")

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "at": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        data.update({k: getattr(record, k) for k in self._EXTRA if hasattr(record, k)})
        return json.dumps(data, ensure_ascii=True)


def setup_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def read_env_file(path: str | None) -> dict[str, str]:
    values = dict(os.environ)
    if path:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


async def serve(settings: WebhookSettings, host: str, port: int, internal_port: int) -> None:
    import uvicorn

    store = EventStore(settings.db_path)

    def server(app, bind_port: int) -> uvicorn.Server:
        config = uvicorn.Config(
            app, host=host, port=bind_port, log_config=None, access_log=False,
            server_header=False, date_header=False, limit_concurrency=64,
        )  # fmt: skip
        instance = uvicorn.Server(config)
        instance.install_signal_handlers = lambda: None
        return instance

    servers = [
        server(create_public_app(settings, store), port),
        server(create_internal_app(settings, store), internal_port),
    ]
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM"):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(
                getattr(signal, name), lambda: [setattr(s, "should_exit", True) for s in servers]
            )
    try:
        await asyncio.gather(*(s.serve() for s in servers))
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="noc-webhook")
    parser.add_argument("command", choices=["serve", "stats"])
    parser.add_argument("--env-file")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--internal-port", type=int, default=8082)
    args = parser.parse_args(argv)
    setup_logging()
    env = read_env_file(args.env_file)
    try:
        settings = WebhookSettings.from_env(env)
    except ValueError as error:
        print(f"Configuração inválida: {error}", file=sys.stderr)
        return 2
    if args.command == "stats":
        store = EventStore(settings.db_path)
        print(json.dumps(store.stats()))
        return 0
    if args.host not in ("127.0.0.1", "::1"):
        print("O webhook só escuta em loopback; o Nginx faz a exposição.", file=sys.stderr)
        return 2
    asyncio.run(serve(settings, args.host, args.port, args.internal_port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
