"""Validação e normalização do payload da Meta.

Só o necessário é extraído: identificador, estágio, horário e código de erro. Telefones nunca
são guardados (o remetente vira um hash). O texto só é guardado nas mensagens RECEBIDAS do
destinatário (a resposta do cliente, que o NOC registra no IND), limitado a ``MAX_TEXT``.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

KNOWN_STATUSES = frozenset({"sent", "delivered", "read", "failed", "deleted"})
MAX_ENTRIES = 100
MAX_ITEMS = 500
MAX_TEXT = 1000


class PayloadError(ValueError):
    """O corpo não tem o formato de um webhook da WhatsApp Business Account."""


@dataclass(frozen=True)
class Event:
    event_id: str
    kind: str  # STATUS ou INBOUND
    occurred_at: int  # segundos desde a época (UTC)
    provider_message_id: str | None = None
    status: str | None = None
    error_code: str | None = None
    error_title: str | None = None
    sender_hash: str | None = None
    text: str | None = None  # só em INBOUND de texto


@dataclass(frozen=True)
class Parsed:
    events: list[Event]
    ignored: int  # itens de outra conta/número ou de campos que não interessam


def sender_hash(number: str) -> str:
    digits = "".join(ch for ch in number if ch.isdigit())
    # Mesma regra de ``recipient_hash`` na aplicação: celular brasileiro com ou sem o nono dígito.
    if len(digits) == 13 and digits.startswith("55") and digits[4] == "9":
        digits = digits[:4] + digits[5:]
    return hashlib.sha256(digits.encode()).hexdigest()


def _text(value: Any, limit: int = 200) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _epoch(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise PayloadError("horário inválido") from None
    if number <= 0:
        raise PayloadError("horário inválido")
    return number


def parse(payload: Any, *, waba_id: str = "", phone_number_id: str = "") -> Parsed:
    """Converte o payload em eventos. Itens de outra conta ou número são ignorados."""
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        raise PayloadError("objeto inesperado")
    entries = payload.get("entry")
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise PayloadError("entradas inválidas")
    events: list[Event] = []
    ignored = 0
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("changes"), list):
            raise PayloadError("entrada inválida")
        if waba_id and str(entry.get("id")) != waba_id:
            ignored += 1
            continue
        for change in entry["changes"]:
            value = change.get("value") if isinstance(change, dict) else None
            if not isinstance(value, dict) or change.get("field") != "messages":
                ignored += 1
                continue
            metadata = value.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            if phone_number_id and str(metadata.get("phone_number_id")) != phone_number_id:
                ignored += 1
                continue
            events += _statuses(value.get("statuses"))
            events += _inbound(value.get("messages"))
    return Parsed(events, ignored)


def _statuses(items: Any) -> list[Event]:
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise PayloadError("statuses inválido")
    events = []
    for item in items:
        if not isinstance(item, dict):
            raise PayloadError("status inválido")
        wamid, status = _text(item.get("id")), item.get("status")
        if not wamid or status not in KNOWN_STATUSES:
            raise PayloadError("status sem identificador ou estágio conhecido")
        errors = item.get("errors")
        error = (
            errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
        )
        events.append(
            Event(
                event_id=f"st:{wamid}:{status}",
                kind="STATUS",
                occurred_at=_epoch(item.get("timestamp")),
                provider_message_id=wamid,
                status=status,
                error_code=_text(str(error.get("code")) if "code" in error else None, 50),
                error_title=_text(error.get("title") or error.get("message"), 300),
            )
        )
    return events


def _inbound(items: Any) -> list[Event]:
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise PayloadError("messages inválido")
    events = []
    for item in items:
        if not isinstance(item, dict):
            raise PayloadError("mensagem inválida")
        message_id, sender = _text(item.get("id")), _text(item.get("from"), 30)
        if not message_id or not sender:
            raise PayloadError("mensagem sem identificador ou remetente")
        body = item.get("text") if item.get("type") == "text" else None
        events.append(
            Event(
                event_id=f"in:{message_id}",
                kind="INBOUND",
                occurred_at=_epoch(item.get("timestamp")),
                provider_message_id=message_id,
                sender_hash=sender_hash(sender),
                text=_text(body.get("body") if isinstance(body, dict) else None, MAX_TEXT),
            )
        )
    return events
