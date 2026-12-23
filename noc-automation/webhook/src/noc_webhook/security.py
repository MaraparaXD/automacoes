"""Autenticação de requisições: assinatura da Meta e token do consumidor."""

from __future__ import annotations

import hashlib
import hmac

SIGNATURE_PREFIX = "sha256="


def sign(secret: str, raw_body: bytes) -> str:
    """Assinatura que a Meta envia em ``X-Hub-Signature-256``."""
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return SIGNATURE_PREFIX + digest


def valid_signature(secret: str, raw_body: bytes, header: str | None) -> bool:
    """HMAC-SHA256 sobre o corpo ORIGINAL, comparado em tempo constante."""
    if not secret or not header or not header.startswith(SIGNATURE_PREFIX):
        return False
    return hmac.compare_digest(sign(secret, raw_body), header)


def same_secret(expected: str, given: str | None) -> bool:
    """Comparação em tempo constante de tokens (verificação do webhook, consumidor)."""
    if not expected or not given:
        return False
    return hmac.compare_digest(expected.encode(), given.encode())
