"""Integrações reais do laboratório: WhatsApp (API oficial da Meta) e comentários no Checkmk.

Toda mensagem vai para o número de teste de whatsapp.env, seja qual for o cliente.
"""

import contextlib
import http.client
import json
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import lab

from noc_automation.domain.models import HostKey, IndHostInfo
from noc_automation.providers.base import (
    DeliveryError,
    DeliveryStatus,
    MessageProvider,
    ProviderError,
    RetryableDeliveryError,
)
from noc_automation.providers.mock.providers import MockIndProvider

META_HOST = "graph.facebook.com"
API_VERSION = "v27.0"
MAX_TEXT = 4096  # limite da Meta para mensagens de texto
CONFIG_FILE = lab.ROOT / "whatsapp.env"
HINTS = {
    190: "token vencido ou inválido: gere outro e rode configurar_whatsapp.py",
    131030: "número fora da lista de destinatários de teste da Meta. No Brasil, confira também "
    "se ele foi cadastrado com ou sem o 9 depois do DDD",
}

_LOCAL = ("127.0.0.1", "::1", "localhost")
_meta_open = False


@contextlib.contextmanager
def _meta_connection() -> Iterator[None]:
    global _meta_open
    _meta_open = True
    try:
        yield
    finally:
        _meta_open = False


def network_allowed(event: str, args: tuple) -> bool:
    """Regra do bloqueio de rede: só este computador e, durante um envio, a Meta."""
    if event == "socket.connect":
        address = args[1]
        if not isinstance(address, tuple):
            return False
        return address[0] in _LOCAL or (_meta_open and address[1] == 443)
    if event in ("socket.getaddrinfo", "socket.gethostbyname"):
        return args[0] in _LOCAL or (_meta_open and args[0] == META_HOST)
    return event != "socket.sendto"


@dataclass(frozen=True)
class WhatsAppConfig:
    token: str
    phone_number_id: str
    test_number: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"\d{5,25}", self.phone_number_id):
            raise ValueError("o ID do número de telefone tem apenas dígitos")
        if not re.fullmatch(r"\d{11,15}", self.test_number):
            raise ValueError("use o número com país e DDD, só dígitos. Exemplo: 5511912345678")
        if not re.fullmatch(r"[\x21-\x7e]{20,}", self.token):
            raise ValueError("o token parece incompleto")

    @property
    def masked_number(self) -> str:
        return f"***{self.test_number[-4:]}"

    @classmethod
    def load(cls) -> "WhatsAppConfig":
        if not CONFIG_FILE.exists():
            raise SystemExit(
                "WhatsApp não configurado. Rode: python infra/local/configurar_whatsapp.py"
            )
        lines = CONFIG_FILE.read_text(encoding="ascii").splitlines()
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        return cls(
            values["WHATSAPP_TOKEN"],
            values["WHATSAPP_PHONE_NUMBER_ID"],
            values["WHATSAPP_NUMERO_TESTE"],
        )

    def save(self) -> None:
        CONFIG_FILE.write_text(
            f"WHATSAPP_TOKEN={self.token}\n"
            f"WHATSAPP_PHONE_NUMBER_ID={self.phone_number_id}\n"
            f"WHATSAPP_NUMERO_TESTE={self.test_number}\n",
            encoding="ascii",
        )


def post_message(config: WhatsAppConfig, content: dict) -> str:
    """Envia ao número de teste e devolve o identificador dado pela Meta.

    ``DeliveryError`` significa que a mensagem comprovadamente não saiu.
    """
    request = urllib.request.Request(
        f"https://{META_HOST}/{API_VERSION}/{config.phone_number_id}/messages",
        method="POST",
        data=json.dumps(
            {
                **content,
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": config.test_number,
            }
        ).encode(),
        headers={
            "Authorization": f"Bearer {config.token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _meta_connection(), urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)["messages"][0]["id"]
    except urllib.error.HTTPError as error:
        message = _describe(error)
        if error.code == 429:
            raw_retry_after = error.headers.get("Retry-After")
            retry_after = None
            try:
                if raw_retry_after:
                    retry_after = timedelta(seconds=max(0, int(raw_retry_after)))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(raw_retry_after)
                    retry_after = max(timedelta(0), retry_at - datetime.now(UTC))
                except (TypeError, ValueError, OverflowError):
                    pass
            raise RetryableDeliveryError(
                message, retry_after
            ) from None
        if error.code < 500:
            raise DeliveryError(message) from None
        raise ProviderError(message) from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, socket.gaierror | ConnectionRefusedError):
            raise DeliveryError(f"sem conexão com a Meta: {error.reason}") from None
        raise ProviderError(f"envio sem confirmação: {error.reason}") from None
    except (OSError, ValueError, LookupError, http.client.HTTPException) as error:
        raise ProviderError(f"resposta inesperada da Meta: {type(error).__name__}") from None


def _describe(error: urllib.error.HTTPError) -> str:
    try:
        details = json.loads(error.read())["error"]
        code, message = details["code"], details["message"]
    except (OSError, ValueError, LookupError, TypeError):
        return f"a Meta respondeu HTTP {error.code}"
    hint = f" ({HINTS[code]})" if code in HINTS else ""
    return f"a Meta recusou: {code} {message}{hint}"


class MetaMessenger(MessageProvider):
    """Mensagens aos clientes e alertas do NOC, todos desviados para o número de teste.

    A Meta responde com "aceita", não com "entregue": a confirmação de entrega viria por
    webhook, que exige um endereço público.
    """

    def __init__(self, config: WhatsAppConfig, clients: Mapping[str, str], sent_file: Path):
        self.config, self.clients, self.sent_file = config, clients, sent_file

    def _sent(self) -> dict[str, str]:
        if not self.sent_file.exists():
            return {}
        return json.loads(self.sent_file.read_text(encoding="utf-8"))

    def send(self, reference: str, recipient: str, body: str) -> str:
        target = self.clients.get(recipient, "NOC N1")
        text = f"*[TESTE] Para: {target}*\n\n{body}"
        message_id = post_message(
            self.config,
            {"type": "text", "text": {"preview_url": False, "body": text[:MAX_TEXT]}},
        )
        temporary = self.sent_file.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({**self._sent(), reference: message_id}, indent=2), encoding="utf-8"
        )
        temporary.replace(self.sent_file)
        return message_id

    def lookup(self, reference: str) -> DeliveryStatus:
        # A Meta não permite consultar por referência: sem registro local, não há como saber.
        return DeliveryStatus.ACCEPTED if reference in self._sent() else DeliveryStatus.UNKNOWN


class CheckmkIndProvider(MockIndProvider):
    """Lê os comentários do host no Checkmk e, se ``write``, grava neles os da automação.

    A tag continua simulada.
    """

    def __init__(self, world, *, write: bool) -> None:
        super().__init__(world)
        self.write = write
        self.simulated = not write

    def get_host_info(self, key: HostKey) -> IndHostInfo:
        info = super().get_host_info(key)
        comments = (*info.comments, *self.world.live_comments.get(key, ()))
        return IndHostInfo(info.tag, info.tag_changed_at, comments, info.manual_attendance)

    def add_comment(self, reference: str, key: HostKey, text: str) -> None:
        if not self.write:
            super().add_comment(reference, key, text)
            return
        try:
            current = lab.host_states("comments_with_extra_info")[key.name]
            if any(comment[2] == text for comment in current["comments_with_extra_info"]):
                return
            lab.api(
                "POST",
                "/domain-types/comment/collections/host",
                {
                    "comment_type": "host",
                    "host_name": key.name,
                    "comment": text,
                    "persistent": True,
                },
            )
        except (SystemExit, OSError) as error:  # lab.api encerra o programa em caso de erro
            raise ProviderError(f"Checkmk recusou o comentário: {error}") from None
