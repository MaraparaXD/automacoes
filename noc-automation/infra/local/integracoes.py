"""Integrações reais do laboratório: WhatsApp (API oficial da Meta) e comentários/tags no Checkmk.

Toda mensagem vai para o número de teste, seja qual for o cliente. O destinatário vem somente
da configuração: nada que chegue no conteúdo da mensagem pode alterá-lo.
"""

import contextlib
import hashlib
import http.client
import json
import logging
import os
import re
import socket
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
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

log = logging.getLogger("noc_automation.lab")
META_HOST = "graph.facebook.com"
DEFAULT_API_VERSION = "v27.0"
MAX_TEXT = 4096  # limite da Meta para mensagens de texto
SECRETS_DIR = Path(
    os.environ.get("NOC_SECRETS_DIR") or Path(__file__).resolve().parents[2] / "secrets"
)
CONFIG_FILE = Path(os.environ.get("NOC_SECRETS_FILE") or SECRETS_DIR / "whatsapp.env")
KILL_SWITCH = CONFIG_FILE.parent / "DISABLE_REAL_SENDS"
CLIENT_LABEL = "[TESTE - NOC-ATENDIMENTO]"
ALERT_LABEL = "[TESTE - NOC N1]"
WINDOW_RETRY = timedelta(minutes=5)
HINTS = {
    190: "token vencido ou inválido: gere outro no painel da Meta e atualize o arquivo de segredos",
    131030: "número fora da lista de destinatários de teste da Meta. No Brasil, confira também "
    "se ele foi cadastrado com ou sem o 9 depois do DDD",
    131047: "fora da janela de 24 horas: o destinatário precisa escrever antes (ou use um modelo)",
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
    """Credenciais e destino do laboratório. Os segredos nunca aparecem no ``repr``."""

    token: str = field(repr=False)
    phone_number_id: str
    test_number: str
    api_version: str = DEFAULT_API_VERSION
    business_account_id: str = ""
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    verify_token: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(r"\d{5,25}", self.phone_number_id):
            raise ValueError("o ID do número de telefone tem apenas dígitos")
        if not re.fullmatch(r"\d{11,15}", self.test_number):
            raise ValueError("use o número com país e DDD, só dígitos. Exemplo: 5511912345678")
        if not re.fullmatch(r"[\x21-\x7e]{20,}", self.token):
            raise ValueError("o token parece incompleto")
        if not re.fullmatch(r"v\d{1,3}\.\d{1,2}", self.api_version):
            raise ValueError("versão da Graph API inválida; use o formato v27.0")

    @property
    def masked_number(self) -> str:
        return f"***{self.test_number[-4:]}"

    @classmethod
    def load(cls, path: Path | None = None, *, require_number: bool = True) -> "WhatsAppConfig":
        """``require_number=False`` só serve a consultas de leitura (verificar-meta)."""
        path = path or CONFIG_FILE
        if not path.exists():
            raise SystemExit(
                f"WhatsApp não configurado: arquivo de segredos ausente ({path}). "
                "Veja o README, seção 'Credenciais da Meta'."
            )
        values: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
        number = values.get("WHATSAPP_TEST_NUMBER") or values.get("WHATSAPP_NUMERO_TESTE", "")
        number = re.sub(r"[\s+()\-.]", "", number)  # aceita "+55 (11) 91234-5678"
        if not number and not require_number:
            number = NO_RECIPIENT  # marcador: sem destinatário real, nada pode ser enviado
        if not number:
            raise SystemExit(
                f"Preencha WHATSAPP_TEST_NUMBER em {path} com o SEU número (somente dígitos, "
                "com país e DDD; exemplo: 5511912345678). Nenhuma mensagem foi enviada."
            )
        try:
            return cls(
                values["WHATSAPP_TOKEN"],
                values["WHATSAPP_PHONE_NUMBER_ID"],
                number,
                values.get("WHATSAPP_API_VERSION") or DEFAULT_API_VERSION,
                values.get("WHATSAPP_BUSINESS_ACCOUNT_ID", ""),
                values.get("WHATSAPP_APP_ID", ""),
                values.get("WHATSAPP_APP_SECRET", ""),
                values.get("WHATSAPP_VERIFY_TOKEN", ""),
            )
        except KeyError as missing:
            raise SystemExit(f"Campo ausente em {path}: {missing.args[0]}") from None
        except ValueError as problem:
            raise SystemExit(f"Configuração inválida em {path}: {problem}") from None


class WindowClosedError(RetryableDeliveryError):
    """Texto livre fora da janela de 24 horas: só pode sair depois que o destinatário escrever."""


def sends_disabled() -> bool:
    return KILL_SWITCH.exists()


def _retry_after(raw: str | None) -> timedelta | None:
    if not raw:
        return None
    try:
        return timedelta(seconds=max(0, int(raw)))
    except ValueError:
        try:
            return max(timedelta(0), parsedate_to_datetime(raw) - datetime.now(UTC))
        except (TypeError, ValueError, OverflowError):
            return None


def post_message(config: WhatsAppConfig, content: dict) -> str:
    """Envia ao número de teste e devolve o identificador dado pela Meta.

    ``DeliveryError`` significa que a mensagem comprovadamente não saiu.
    """
    if config.test_number == NO_RECIPIENT:
        raise SystemExit("Nenhum destinatário de teste configurado: envio recusado.")
    request = urllib.request.Request(
        f"https://{META_HOST}/{config.api_version}/{config.phone_number_id}/messages",
        method="POST",
        data=json.dumps(
            {
                **content,
                # Vêm depois do conteúdo de propósito: nada nele altera o destino.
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
        with _meta_connection(), urllib.request.urlopen(request, timeout=30) as response:  # nosec B310 (https fixo para a Meta)
            return json.load(response)["messages"][0]["id"]
    except urllib.error.HTTPError as error:
        message = _describe(error)
        if error.code == 429:
            raise RetryableDeliveryError(
                message, _retry_after(error.headers.get("Retry-After"))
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


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


class SendLedger:
    """Razão persistente dos envios reais, independente do banco da aplicação.

    A reserva acontece ANTES da chamada à Meta e dentro de uma transação exclusiva, então:
    um reinício, dois processos ao mesmo tempo, uma troca de parâmetros ou a recriação do
    banco da aplicação não conseguem enviar duas vezes o mesmo fato. Uma reserva sem
    resultado (queda no meio do envio) nunca é repetida: vira revisão humana.
    """

    def __init__(self, path: Path, environment: str) -> None:
        self.path, self.environment = path, environment
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS sends ("
                " environment TEXT NOT NULL, ref TEXT NOT NULL, recipient TEXT NOT NULL,"
                " kind TEXT NOT NULL, state TEXT NOT NULL, wamid TEXT, created_at TEXT NOT NULL,"
                " PRIMARY KEY (environment, ref, recipient, kind))"
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    def reserve(self, ref: str, recipient: str, kind: str) -> tuple[str, str | None]:
        """Devolve ``("NEW", None)``, ``("DONE", wamid)`` ou ``("IN_DOUBT", None)``."""
        key = (self.environment, ref, recipient, kind)
        with contextlib.closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT state, wamid FROM sends WHERE environment=? AND ref=? AND recipient=?"
                    " AND kind=?",
                    key,
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO sends VALUES (?, ?, ?, ?, 'RESERVED', NULL, ?)",
                        (*key, datetime.now(UTC).isoformat()),
                    )
                    state = ("NEW", None)
                else:
                    state = ("DONE", row[1]) if row[0] == "DONE" else ("IN_DOUBT", None)
                connection.execute("COMMIT")
                return state
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    def complete(self, ref: str, recipient: str, kind: str, wamid: str) -> None:
        with contextlib.closing(self._connect()) as connection:
            connection.execute(
                "UPDATE sends SET state='DONE', wamid=? WHERE environment=? AND ref=? AND"
                " recipient=? AND kind=?",
                (wamid, self.environment, ref, recipient, kind),
            )

    def release(self, ref: str, recipient: str, kind: str) -> None:
        """Só para falha comprovada: a mensagem não saiu, então a reserva pode ser desfeita."""
        with contextlib.closing(self._connect()) as connection:
            connection.execute(
                "DELETE FROM sends WHERE environment=? AND ref=? AND recipient=? AND kind=?"
                " AND state='RESERVED'",
                (self.environment, ref, recipient, kind),
            )

    def state(self, ref: str, recipient: str, kind: str) -> tuple[str, str | None] | None:
        with contextlib.closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT state, wamid FROM sends WHERE environment=? AND ref=? AND recipient=?"
                " AND kind=?",
                (self.environment, ref, recipient, kind),
            ).fetchone()
        return None if row is None else (row[0], row[1])


class MetaMessenger(MessageProvider):
    """Envia pela Cloud API, sempre ao número de teste e no máximo uma vez por fato.

    ``label`` identifica o remetente nas mensagens de teste (``[TESTE - NOC-ATENDIMENTO]`` para
    o cliente, ``[TESTE - NOC N1]`` para o alerta interno). A Meta responde "aceita", não
    "entregue": a entrega é confirmada depois, por webhook.
    """

    def __init__(
        self,
        config: WhatsAppConfig,
        clients: Mapping[str, str],
        ledger: SendLedger,
        *,
        label: str = CLIENT_LABEL,
        kind: str = "client",
        resolve_ref: Callable[[str], str] | None = None,
        window_open: Callable[[], bool] | None = None,
    ):
        self.config, self.clients, self.ledger = config, clients, ledger
        self.label, self.kind = label, kind
        self.resolve_ref = resolve_ref or (lambda reference: reference)
        self.window_open = window_open

    def _recipient_key(self) -> str:
        """O destinatário que conta é o real: o número de teste, nunca o do cliente fictício."""
        return digest(self.config.test_number)

    def send(self, reference: str, recipient: str, body: str) -> str:
        if sends_disabled():
            raise RetryableDeliveryError(
                "envios reais desabilitados (kill switch ativo)", timedelta(minutes=1)
            )
        ref, to = self.resolve_ref(reference), self._recipient_key()
        state, wamid = self.ledger.reserve(ref, to, self.kind)
        if state == "DONE":
            return wamid  # o mesmo fato já foi enviado, mesmo que por outro perfil ou processo
        if state == "IN_DOUBT":
            raise ProviderError("envio anterior sem resultado conhecido; não será repetido")
        if self.window_open is not None and not self.window_open():
            self.ledger.release(ref, to, self.kind)
            raise WindowClosedError(
                "fora da janela de 24 horas: responda a uma mensagem do número de teste",
                WINDOW_RETRY,
            )
        text = f"{self.label}\n\n{body}"
        try:
            message_id = post_message(
                self.config,
                {"type": "text", "text": {"preview_url": False, "body": text[:MAX_TEXT]}},
            )
        except DeliveryError:
            self.ledger.release(ref, to, self.kind)  # comprovadamente não saiu
            raise
        self.ledger.complete(ref, to, self.kind, message_id)
        return message_id

    def lookup(self, reference: str) -> DeliveryStatus:
        # A Meta não permite consultar por referência; só o razão local sabe o que ocorreu.
        found = self.ledger.state(self.resolve_ref(reference), self._recipient_key(), self.kind)
        if found is None:
            return DeliveryStatus.NOT_FOUND
        return DeliveryStatus.ACCEPTED if found[0] == "DONE" else DeliveryStatus.UNKNOWN


def send_template(
    config: WhatsAppConfig, name: str = "hello_world", language: str = "en_US"
) -> str:
    """Modelo aprovado: o único conteúdo permitido fora da janela de 24 horas."""
    return post_message(
        config, {"type": "template", "template": {"name": name, "language": {"code": language}}}
    )


NO_RECIPIENT = "00000000000"  # marcador de leitura: `post_message` o recusa
TAG_GROUP = "noc_contato"
TAG_GROUP_TITLE = "NOC: contato com o cliente"
TAG_ATTRIBUTE = f"tag_{TAG_GROUP}"
NO_CONTACT = "sem_contato"
# Título (o que a automação conhece) -> identificador no Checkmk. O primeiro é o padrão.
TAGS = {
    "Sem contato": NO_CONTACT,
    "Contato para o Zap": "contato_zap",
    "Aguardando retorno": "aguardando_retorno",
    "Ticket de acompanhamento": "ticket_acompanhamento",
}
_TITLE_BY_ID = {identifier: title for title, identifier in TAGS.items()}


class CheckmkIndProvider(MockIndProvider):
    """Lê comentários e tag do host no Checkmk e, se ``write``, grava neles os da automação.

    A tag usa um grupo exclusivo do laboratório (``noc_contato``): as demais tags e atributos
    do host nunca são tocados (``update_attributes`` altera só esta chave). A ativação NUNCA
    inclui mudanças pendentes de outros usuários (``force_foreign_changes`` é sempre falso).
    """

    def __init__(self, world, *, write: bool) -> None:
        super().__init__(world)
        self.write = write
        self.simulated = not write
        self._group_ready = False
        self.activation_deferred = 0  # ativações recusadas por haver mudanças de terceiros

    def get_host_info(self, key: HostKey) -> IndHostInfo:
        info = super().get_host_info(key)
        comments = (*info.comments, *self.world.live_comments.get(key, ()))
        tag = self._read_tag(key) if self.write else info.tag
        return IndHostInfo(tag, info.tag_changed_at, comments, info.manual_attendance)

    # --- tag ------------------------------------------------------------------------------

    def _read_tag(self, key: HostKey) -> str | None:
        try:
            _, host = lab.api("GET", f"/objects/host_config/{key.name}", ok=(200,))
        except (SystemExit, OSError) as error:
            raise ProviderError(f"Checkmk recusou a leitura da tag: {error}") from None
        identifier = host["extensions"]["attributes"].get(TAG_ATTRIBUTE)
        if identifier in (None, NO_CONTACT):
            return None
        return _TITLE_BY_ID.get(identifier, identifier)

    def _ensure_tag_group(self) -> None:
        if self._group_ready:
            return
        status, _ = lab.api("GET", f"/objects/host_tag_group/{TAG_GROUP}", ok=(200, 404))
        if status == 404:
            lab.api(
                "POST",
                "/domain-types/host_tag_group/collections/all",
                {
                    "id": TAG_GROUP,
                    "title": TAG_GROUP_TITLE,
                    "topic": "NOC",
                    "tags": [{"id": i, "title": t} for t, i in TAGS.items()],
                },
            )
            self._activate()
        self._group_ready = True

    def update_tag(self, reference: str, key: HostKey, tag: str) -> None:
        if not self.write:
            super().update_tag(reference, key, tag)
            return
        identifier = TAGS.get(tag) if tag else NO_CONTACT
        if identifier is None:
            raise ProviderError(f"tag desconhecida para o laboratório: {tag!r}")
        try:
            self._ensure_tag_group()
            if (self._read_tag(key) or None) == (tag or None):
                return  # já está assim: nada a gravar, nada a ativar
            lab.api(
                "PUT",
                f"/objects/host_config/{key.name}",
                {"update_attributes": {TAG_ATTRIBUTE: identifier}},
            )
            self._activate()
        except (SystemExit, OSError) as error:
            raise ProviderError(f"Checkmk recusou a tag: {error}") from None

    def _activate(self) -> None:
        """Ativa só o que é da automação. Havendo mudanças de outros usuários, não ativa."""
        status, _ = lab.api(
            "POST",
            "/domain-types/activation_run/actions/activate-changes/invoke",
            {"redirect": False, "sites": [lab.SITE], "force_foreign_changes": False},
            ok=(200, 204, 401, 422),
        )
        if status == 401:  # "changes from other users and foreign changes are not allowed"
            self.activation_deferred += 1
            log.warning(
                "Checkmk: há mudanças pendentes de outros usuários; a ativação ficou para o "
                "analista (nada foi forçado)"
            )

    def _acknowledge(self, key: HostKey, text: str) -> bool:
        """Reconhece a queda no Checkmk, tirando o host de "Unhandled problems".

        O comentário do reconhecimento é persistente (``persistent``): continua no host depois
        que o reconhecimento expira ou o host normaliza. ``True`` se o Checkmk aceitou.
        """
        status, _ = lab.api(
            "POST",
            "/domain-types/acknowledge/collections/host",
            {
                "acknowledge_type": "host",
                "host_name": key.name,
                "comment": text,
                "sticky": False,
                "persistent": True,
                "notify": False,
            },
            ok=(200, 204, 400, 422),  # recusa se o host já está reconhecido ou não está em queda
        )
        return status in (200, 204)

    def add_comment(self, reference: str, key: HostKey, text: str) -> None:
        if not self.write:
            super().add_comment(reference, key, text)
            return
        try:
            current = lab.host_states("comments_with_extra_info")[key.name]
            if any(comment[2] == text for comment in current["comments_with_extra_info"]):
                return
            if reference.startswith("IND_CONTACT_COMMENT:") and self._acknowledge(key, text):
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
