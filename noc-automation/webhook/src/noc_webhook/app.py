"""Aplicações HTTP: o webhook público da Meta e a API interna de consumo dos eventos.

São DUAS aplicações em portas de loopback diferentes. O Nginx expõe somente a rota do webhook
(a pública); a interna é alcançada apenas por túnel SSH, com token.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from noc_webhook.parser import PayloadError, parse
from noc_webhook.security import same_secret, valid_signature
from noc_webhook.store import EventStore

log = logging.getLogger("noc_webhook")
_CHALLENGE = re.compile(r"[0-9A-Za-z_-]{1,200}")


@dataclass(frozen=True)
class WebhookSettings:
    app_secret: str
    verify_token: str
    phone_number_id: str = ""
    business_account_id: str = ""
    path: str = "/webhook/prod"
    db_path: Path = Path("data/webhook/events.db")
    max_body_bytes: int = 256 * 1024
    internal_token: str = ""

    def __post_init__(self) -> None:
        if not self.app_secret or not self.verify_token:
            raise ValueError("WHATSAPP_APP_SECRET e WHATSAPP_VERIFY_TOKEN são obrigatórios")
        if not re.fullmatch(r"/[A-Za-z0-9/_-]{1,100}", self.path):
            raise ValueError("WEBHOOK_PATH inválido")

    @classmethod
    def from_env(cls, env: dict[str, str]) -> WebhookSettings:
        return cls(
            app_secret=env.get("WHATSAPP_APP_SECRET", ""),
            verify_token=env.get("WHATSAPP_VERIFY_TOKEN", ""),
            phone_number_id=env.get("WHATSAPP_PHONE_NUMBER_ID", ""),
            business_account_id=env.get("WHATSAPP_BUSINESS_ACCOUNT_ID", ""),
            path=env.get("WEBHOOK_PATH", "/webhook/prod"),
            db_path=Path(env.get("WEBHOOK_DB", "data/webhook/events.db")),
            max_body_bytes=int(env.get("WEBHOOK_MAX_BODY_BYTES", 256 * 1024)),
            internal_token=env.get("WEBHOOK_INTERNAL_TOKEN", ""),
        )


def _bare_app() -> FastAPI:
    return FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


async def _read_limited(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="corpo grande demais")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="corpo grande demais")
        chunks.append(chunk)
    return b"".join(chunks)


def create_public_app(settings: WebhookSettings, store: EventStore) -> FastAPI:
    """Somente: verificação inicial (GET) e recebimento de eventos (POST)."""
    app = _bare_app()

    @app.get(settings.path)
    async def verify(
        mode: str | None = Query(None, alias="hub.mode"),
        token: str | None = Query(None, alias="hub.verify_token"),
        challenge: str | None = Query(None, alias="hub.challenge"),
    ) -> PlainTextResponse:
        # Nunca registra a query string: ela carrega o token de verificação.
        if mode != "subscribe" or not same_secret(settings.verify_token, token):
            log.warning("verificação recusada")
            raise HTTPException(status_code=403, detail="recusado")
        if challenge is None or not _CHALLENGE.fullmatch(challenge):
            raise HTTPException(status_code=400, detail="challenge inválido")
        return PlainTextResponse(challenge)

    @app.post(settings.path)
    async def receive(request: Request) -> JSONResponse:
        body = await _read_limited(request, settings.max_body_bytes)
        # A assinatura vale para o corpo ORIGINAL; nada é interpretado antes de conferi-la.
        if not valid_signature(
            settings.app_secret, body, request.headers.get("x-hub-signature-256")
        ):
            log.warning("assinatura inválida; requisição descartada")
            raise HTTPException(status_code=403, detail="assinatura inválida")
        try:
            parsed = parse(
                json.loads(body),
                waba_id=settings.business_account_id,
                phone_number_id=settings.phone_number_id,
            )
        except (ValueError, PayloadError):
            log.warning("payload inválido; requisição descartada")
            raise HTTPException(status_code=400, detail="payload inválido") from None
        added = await run_in_threadpool(store.add, parsed.events)
        log.info(
            "eventos recebidos",
            extra={"received": len(parsed.events), "new": added, "ignored": parsed.ignored},
        )
        return JSONResponse({"received": len(parsed.events), "new": added})

    return app


class AckRequest(BaseModel):
    seqs: list[int] = Field(max_length=500)


def create_internal_app(settings: WebhookSettings, store: EventStore) -> FastAPI:
    """Consumo dos eventos pela automação local. Exige token; nunca deve ser exposta."""
    app = _bare_app()

    def authorize(request: Request) -> None:
        if not settings.internal_token:
            raise HTTPException(status_code=503, detail="API interna desabilitada")
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer ") or not same_secret(settings.internal_token, header[7:]):
            raise HTTPException(status_code=401, detail="não autorizado")

    @app.get("/healthz")
    async def health() -> dict:
        return {"status": "ok", **await run_in_threadpool(store.stats)}

    @app.get("/internal/events")
    async def events(request: Request, limit: int = 100) -> dict:
        authorize(request)
        return {"events": await run_in_threadpool(store.pending, limit)}

    @app.post("/internal/ack")
    async def ack(request: Request, body: AckRequest) -> dict:
        authorize(request)
        return {"acked": await run_in_threadpool(store.ack, body.seqs)}

    @app.get("/internal/stats")
    async def stats(request: Request) -> dict:
        authorize(request)
        return await run_in_threadpool(store.stats)

    return app
