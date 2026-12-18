"""Configura e testa o envio pela API oficial do WhatsApp, para um número de teste.

python infra/local/configurar_whatsapp.py           pede os dados, grava e testa
python infra/local/configurar_whatsapp.py --testar  só envia outro teste

O token não aparece na tela e fica em infra/local/whatsapp.env, que não deve ser versionado.
"""

import getpass
import re
import sys

from integracoes import CONFIG_FILE, WhatsAppConfig, post_message

from noc_automation.providers.base import ProviderError

TEXT = "*[TESTE]* NOC Automation: o envio de mensagens está funcionando."


def ask() -> WhatsAppConfig:
    print("Dados da tela 'API Setup' (Configuração da API) do seu app na Meta.\n")
    while True:
        phone_id = input("ID do número de telefone (Phone number ID): ").strip()
        number = re.sub(r"\D", "", input("Seu WhatsApp, com 55 e DDD: "))
        token = getpass.getpass("Token de acesso (não aparece ao colar): ").strip()
        try:
            return WhatsAppConfig(token, phone_id, number)
        except ValueError as error:
            print(f"\nDados inválidos: {error}. Tente de novo.\n")


def main() -> int:
    if sys.argv[1:] == ["--testar"]:
        config = WhatsAppConfig.load()
    elif not sys.argv[1:]:
        config = ask()
        config.save()
        print(f"Configuração gravada em {CONFIG_FILE}")
    else:
        raise SystemExit(__doc__)

    try:
        post_message(
            config,
            {
                "type": "template",
                "template": {"name": "hello_world", "language": {"code": "en_US"}},
            },
        )
        print(f"\n1/2 Modelo 'hello_world' aceito pela Meta para {config.masked_number}.")
    except ProviderError as error:
        print(f"\n1/2 O modelo de teste falhou: {error}")
        return 1
    print("Quando ele chegar no seu WhatsApp, RESPONDA com qualquer texto (ex.: oi).")
    print("A resposta libera mensagens de texto livre por 24 horas.")
    input("Depois de responder, tecle Enter aqui... ")
    try:
        post_message(config, {"type": "text", "text": {"preview_url": False, "body": TEXT}})
    except ProviderError as error:
        print(f"2/2 O texto livre falhou: {error}")
        return 1
    print("2/2 Texto aceito pela Meta. Se ele NÃO chegar, a janela de 24 horas não abriu.")
    print("\nPara usar: python infra/local/automacao.py --whatsapp")
    return 0


if __name__ == "__main__":
    sys.exit(main())
