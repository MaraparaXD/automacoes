"""Comandos de operação da homologação real (WhatsApp de teste).

    python infra/local/homologacao.py verificar       valida token, número e conta na Meta
    python infra/local/homologacao.py hello           envia UMA vez o modelo hello_world
    python infra/local/homologacao.py criar-modelo    cria o modelo noc_teste_aviso (pt_BR) na Meta
    python infra/local/homologacao.py aviso           envia UMA vez o modelo noc_teste_aviso
    python infra/local/homologacao.py janela          mostra se a janela de 24 h está aberta
    python infra/local/homologacao.py desligar-envios kill switch: nada real sai até religar
    python infra/local/homologacao.py ligar-envios    remove o kill switch
    python infra/local/homologacao.py pendentes       mensagens aceitas, sem confirmação de entrega
    python infra/local/homologacao.py entregues       mensagens com entrega/leitura confirmada
    python infra/local/homologacao.py incidentes      ocorrências e seus estados
    python infra/local/homologacao.py webhook         eventos recentes no banco local
    python infra/local/homologacao.py saude           servidor, contêineres e gateway do laboratório
    python infra/local/homologacao.py token-webhook   gera o token da API interna do webhook

Nenhum comando imprime tokens, segredos ou o número completo de teste.
"""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import integracoes
from integracoes import (
    KILL_SWITCH,
    NO_RECIPIENT,
    SendLedger,
    WhatsAppConfig,
    digest,
    send_template,
)
from sqlalchemy import select

from noc_automation.db.database import Database
from noc_automation.db.models import Incident, Notification, ProviderEvent
from noc_automation.domain.enums import AWAITING_DELIVERY, CONFIRMED_STATUSES
from noc_automation.providers.base import ProviderError
from noc_automation.services.delivery import conversation_window_open

ROOT = Path(__file__).resolve().parents[2]
ENVIRONMENT = "lab-real"
DATA = ROOT / "data" / "laboratorio" / ENVIRONMENT


def _get(config: WhatsAppConfig, path: str, **params) -> tuple[int, dict]:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"https://{integracoes.META_HOST}/{config.api_version}/{path}" + (
        f"?{query}" if query else ""
    )
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {config.token}"})
    try:
        with integracoes._meta_connection(), urllib.request.urlopen(request, timeout=20) as reply:  # nosec B310 (https fixo para a Meta)
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.load(error)
        except ValueError:
            return error.code, {}


def verify() -> int:
    config = WhatsAppConfig.load(require_number=False)
    problems = 0
    status, body = _get(
        config,
        config.phone_number_id,
        fields="display_phone_number,verified_name,quality_rating,code_verification_status",
    )
    if status == 200:
        shown = body.get("display_phone_number", "")
        print(
            f"Remetente: {shown[:4]}***{shown[-2:]}  nome verificado: {body.get('verified_name')}"
        )
        print(
            f"  qualidade: {body.get('quality_rating')}  "
            f"verificação: {body.get('code_verification_status')}"
        )
    else:
        problems += 1
        print(
            f"Número de telefone: FALHOU (HTTP {status}, "
            f"código {body.get('error', {}).get('code')})"
        )
    status, body = _get(config, "debug_token", input_token=config.token)
    data = body.get("data", {}) if status == 200 else {}
    if data:
        print(
            f"Token: válido={data.get('is_valid')} tipo={data.get('type')} "
            f"expira={data.get('expires_at')}"
        )
        print(f"  escopos: {', '.join(data.get('scopes', []))}")
    else:
        problems += 1
        print(f"Token: não foi possível inspecionar (HTTP {status})")
    if config.test_number == NO_RECIPIENT:
        print("Destinatário de teste: NÃO CONFIGURADO (preencha WHATSAPP_TEST_NUMBER).")
    else:
        print(f"Destinatário de teste: {config.masked_number} (único permitido)")
    if config.business_account_id:
        status, body = _get(
            config,
            f"{config.business_account_id}/message_templates",
            fields="name,status",
            limit=50,
        )
        if status == 200:
            names = {t["name"]: t["status"] for t in body.get("data", [])}
            print(
                f"Modelos: hello_world={names.get('hello_world', 'ausente')} (total {len(names)})"
            )
        else:
            problems += 1
            print(f"Modelos: FALHOU (HTTP {status})")
        status, body = _get(config, f"{config.business_account_id}/subscribed_apps")
        print(
            "Aplicativos assinados na conta: "
            + (str(len(body.get("data", []))) if status == 200 else f"erro HTTP {status}")
        )
    else:
        print(
            "WABA ID ausente (WHATSAPP_BUSINESS_ACCOUNT_ID): modelos e assinaturas não verificados."
        )
    return 1 if problems else 0


def hello(again: bool = False, template: str = "hello_world", language: str = "en_US") -> int:
    config = WhatsAppConfig.load()
    if integracoes.sends_disabled():
        print(f"Envios desabilitados (kill switch em {KILL_SWITCH}). Nada foi enviado.")
        return 1
    ledger = SendLedger(DATA / "ledger.db", ENVIRONMENT)
    to = digest(config.test_number)
    ref = template + (f"|{__import__('time').time_ns()}" if again else "")
    state, wamid = ledger.reserve(ref, to, "template")
    if state == "DONE":
        print(f"{template} já foi enviado neste ambiente. Use '--novamente' para repetir.")
        return 0
    if state == "IN_DOUBT":
        print("Um envio anterior ficou sem resultado conhecido; não será repetido automaticamente.")
        return 1
    try:
        wamid = send_template(config, template, language)
    except ProviderError as error:
        # Falha comprovada libera a reserva; resultado desconhecido a mantém (sem repetir).
        if isinstance(error, integracoes.DeliveryError):
            ledger.release(ref, to, "template")
        print(f"Falhou: {error}")
        return 1
    ledger.complete(ref, to, "template", wamid)
    print(f"{template} ACEITO pela Meta para {config.masked_number}.")
    print("Aceito não é entregue: a entrega só é confirmada pelo webhook. Responda no WhatsApp")
    print("para abrir a janela de 24 horas (necessária para as mensagens de texto).")
    return 0


def _database() -> Database:
    database = Database(f"sqlite:///{(DATA / 'noc.db').as_posix()}")
    database.initialize()
    return database


def window() -> int:
    config = WhatsAppConfig.load()
    from noc_automation.clock import SystemClock

    with _database().session() as session:
        opened = conversation_window_open(session, config.test_number, SystemClock().now())
    print("Janela de 24 horas: " + ("ABERTA (texto livre permitido)" if opened else "FECHADA"))
    return 0


def _notifications(statuses) -> int:
    with _database().session() as session:
        rows = session.scalars(
            select(Notification).where(Notification.status.in_(statuses)).order_by(Notification.id)
        ).all()
        for n in rows:
            when = n.delivered_at or n.accepted_at or n.created_at
            print(f"#{n.id:<4} {n.kind:<16} {n.status:<10} {when:%d/%m %H:%M:%S}  {n.key}")
            if n.last_error:
                print(f"       erro: {n.last_error}")
        print(f"{len(rows)} mensagem(ns).")
    return 0


def incidents() -> int:
    with _database().session() as session:
        for i in session.scalars(select(Incident).order_by(Incident.id)):
            print(
                f"#{i.id:<4} {i.host.name:<18} {i.state:<18} queda desde {i.down_since:%d/%m %H:%M}"
                + (f"  contato {i.contacted_at:%H:%M:%S}" if i.contacted_at else "")
            )
    return 0


def webhook_events() -> int:
    with _database().session() as session:
        rows = session.scalars(
            select(ProviderEvent).order_by(ProviderEvent.id.desc()).limit(30)
        ).all()
        for e in rows:
            print(
                f"#{e.id:<4} {e.kind:<8} {e.status or '-':<10} "
                f"{'aplicado' if e.processed_at else 'PENDENTE':<9} {e.outcome or ''}"
            )
        print(f"{len(rows)} evento(s) recentes.")
    return 0


def health() -> int:
    import sondas

    worst = 0
    for name, status, detail in sondas.lab_health():
        print(f"{name:<28} {status:<14} {detail}")
        worst = max(worst, 0 if status.name == "OK" else 1)
    return worst


def webhook_token() -> int:
    """Gera (uma vez) o token da API interna do webhook, para o serviço e para o consumidor."""
    import secrets

    target = integracoes.CONFIG_FILE
    text = target.read_text(encoding="utf-8") if target.exists() else ""
    if "WEBHOOK_INTERNAL_TOKEN=" not in text:
        token = secrets.token_urlsafe(32)
        with target.open("a", encoding="utf-8") as file:
            file.write(f"WEBHOOK_INTERNAL_TOKEN={token}\n")
        consumer = target.parent / "webhook-consumer.env"
        consumer.write_text(f"WEBHOOK_INTERNAL_TOKEN={token}\n", encoding="utf-8")
        print("Token da API interna gerado (não exibido).")
    else:
        print("Token da API interna já existe.")
    return 0


NOTICE_TEMPLATE = "noc_teste_aviso"


def create_notice_template() -> int:
    """Cria o modelo de utilidade usado fora da janela de 24 h (a Meta o analisa antes)."""
    config = WhatsAppConfig.load(require_number=False)
    if not config.business_account_id:
        print("Preencha WHATSAPP_BUSINESS_ACCOUNT_ID.")
        return 1
    body = json.dumps(
        {
            "name": NOTICE_TEMPLATE,
            "language": "pt_BR",
            "category": "UTILITY",
            "components": [
                {
                    "type": "BODY",
                    "text": "[TESTE - NOC AUTOMATION] Mensagem de teste do laboratório de "
                    "monitoramento. Nenhuma ação é necessária.",
                }
            ],
        }
    ).encode()
    request = urllib.request.Request(
        f"https://{integracoes.META_HOST}/{config.api_version}/{config.business_account_id}"
        "/message_templates",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {config.token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with integracoes._meta_connection(), urllib.request.urlopen(request, timeout=30) as reply:  # nosec B310 (https fixo para a Meta)
            answer = json.load(reply)
        print(f"Modelo {NOTICE_TEMPLATE} enviado para análise: {answer.get('status', '?')}")
        return 0
    except urllib.error.HTTPError as error:
        try:
            detail = (json.load(error).get("error") or {}).get("error_user_msg") or "sem detalhe"
        except ValueError:
            detail = "sem detalhe"
        print(f"A Meta recusou (HTTP {error.code}): {detail}")
        return 1


def register_webhook(url: str) -> int:
    """Aponta a assinatura ``messages`` do app para a URL pública (a Meta verifica a URL antes)."""
    import urllib.parse

    config = WhatsAppConfig.load(require_number=False)
    if not url.startswith("https://") or not (config.app_id and config.app_secret):
        print("Informe uma URL https e preencha WHATSAPP_APP_ID/WHATSAPP_APP_SECRET.")
        return 1
    if not config.verify_token:
        print("Falta WHATSAPP_VERIFY_TOKEN.")
        return 1
    body = urllib.parse.urlencode(
        {
            "object": "whatsapp_business_account",
            "callback_url": url,
            "verify_token": config.verify_token,
            "fields": "messages",
            "access_token": f"{config.app_id}|{config.app_secret}",
        }
    ).encode()
    request = urllib.request.Request(
        f"https://{integracoes.META_HOST}/{config.api_version}/{config.app_id}/subscriptions",
        data=body,
        method="POST",
    )
    try:
        with integracoes._meta_connection(), urllib.request.urlopen(request, timeout=30) as reply:  # nosec B310 (https fixo para a Meta)
            status, answer = reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        status = error.code
        try:
            answer = json.load(error)
        except ValueError:
            answer = {}
    if status == 200 and answer.get("success"):
        print(f"Assinatura 'messages' registrada para {url}")
        return 0
    detail = (answer.get("error") or {}).get("message", "sem detalhe")
    print(f"A Meta recusou o registro (HTTP {status}): {detail}")
    return 1


def main(args: list[str]) -> int:
    match args:
        case ["verificar"]:
            return verify()
        case ["hello"]:
            return hello()
        case ["hello", "--novamente"]:
            return hello(again=True)
        case ["criar-modelo"]:
            return create_notice_template()
        case ["aviso"]:
            return hello(template=NOTICE_TEMPLATE, language="pt_BR")
        case ["aviso", "--novamente"]:
            return hello(again=True, template=NOTICE_TEMPLATE, language="pt_BR")
        case ["janela"]:
            return window()
        case ["desligar-envios"]:
            KILL_SWITCH.parent.mkdir(parents=True, exist_ok=True)
            KILL_SWITCH.write_text("desligado\n", encoding="utf-8")
            print("Envios reais DESLIGADOS. Nada mais sai para a Meta até 'ligar-envios'.")
            return 0
        case ["ligar-envios"]:
            KILL_SWITCH.unlink(missing_ok=True)
            print("Envios reais religados.")
            return 0
        case ["pendentes"]:
            return _notifications(AWAITING_DELIVERY)
        case ["entregues"]:
            return _notifications(CONFIRMED_STATUSES)
        case ["incidentes"]:
            return incidents()
        case ["webhook"]:
            return webhook_events()
        case ["saude"]:
            return health()
        case ["registrar-webhook", url]:
            return register_webhook(url)
        case ["token-webhook"]:
            return webhook_token()
        case _:
            print(__doc__)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
