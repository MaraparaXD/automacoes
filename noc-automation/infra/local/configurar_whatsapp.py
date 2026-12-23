"""Grava o SEU número de teste no arquivo de segredos do WhatsApp.

python infra/local/configurar_whatsapp.py              pergunta o número e grava
python infra/local/configurar_whatsapp.py 5511912345678  grava o número informado

O arquivo (secrets\\whatsapp.env) já contém token, Phone Number ID e
App Secret; aqui só se define o destinatário único da homologação. Nada é enviado. Para enviar
o modelo hello_world: python infra/local/homologacao.py hello
"""

import re
import sys

from integracoes import CONFIG_FILE, WhatsAppConfig


def main(args: list[str]) -> int:
    if not CONFIG_FILE.exists():
        print(f"Arquivo de segredos ausente: {CONFIG_FILE}. Veja o README (Envio real).")
        return 1
    number = re.sub(r"\D", "", args[0] if args else input("Seu WhatsApp, com país e DDD: "))
    if not re.fullmatch(r"\d{11,15}", number):
        print("Número inválido: use só dígitos, com país e DDD. Exemplo: 5511912345678")
        return 1
    lines = CONFIG_FILE.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if not line.startswith("WHATSAPP_TEST_NUMBER=")]
    CONFIG_FILE.write_text("\n".join([*kept, f"WHATSAPP_TEST_NUMBER={number}"]) + "\n", "utf-8")
    config = WhatsAppConfig.load()  # valida o conjunto, sem imprimir segredos
    print(f"Número de teste gravado: {config.masked_number}. Próximo passo: hello.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
