#!/usr/bin/env bash
# Atalhos do NOC Automation para WSL/Linux. Uso: ./scripts/noc.sh <comando> [argumentos]
# Equivale ao scripts/noc.ps1. Rode a partir de um clone no sistema de arquivos do WSL.
set -euo pipefail
RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$RAIZ/.venv/bin/python"
[ -x "$PY" ] || PY="python3"
LAB="$RAIZ/infra/local"
SEGREDOS="${NOC_SECRETS_DIR:-$RAIZ/secrets}"
cmd="${1:-ajuda}"; shift || true

case "$cmd" in
  lab-subir)       "$PY" "$LAB/lab.py" subir ;;
  lab-parar)       "$PY" "$LAB/lab.py" parar ;;
  lab-situacao)    "$PY" "$LAB/lab.py" situacao ;;
  derrubar)        "$PY" "$LAB/lab.py" derrubar "$1" ;;
  recuperar)       "$PY" "$LAB/lab.py" recuperar "$1" ;;
  saude)           "$PY" "$LAB/homologacao.py" saude ;;
  automacao)       "$PY" "$LAB/automacao.py" "$@" ;;
  homologar)       "$PY" "$LAB/automacao.py" --whatsapp --comentar "$@" ;;
  verificar-meta)  "$PY" "$LAB/homologacao.py" verificar ;;
  hello)           "$PY" "$LAB/homologacao.py" hello "$@" ;;
  janela)          "$PY" "$LAB/homologacao.py" janela ;;
  pendentes)       "$PY" "$LAB/homologacao.py" pendentes ;;
  entregues)       "$PY" "$LAB/homologacao.py" entregues ;;
  incidentes)      "$PY" "$LAB/homologacao.py" incidentes ;;
  eventos)         "$PY" "$LAB/homologacao.py" webhook ;;
  desligar-envios) "$PY" "$LAB/homologacao.py" desligar-envios ;;
  ligar-envios)    "$PY" "$LAB/homologacao.py" ligar-envios ;;
  webhook-local)
    "$PY" "$LAB/homologacao.py" token-webhook
    PYTHONPATH="$RAIZ/webhook/src" "$PY" -m noc_webhook serve --env-file "$SEGREDOS/whatsapp.env" ;;
  consumidor)      "$PY" "$LAB/consumidor.py" "$@" ;;
  logs)            tail -n 40 -f "$RAIZ/logs/laboratorio/lab-real/laboratorio.log" ;;
  testes)
    "$PY" -m pytest -q
    "$PY" -m ruff check src tests infra webhook
    "$PY" -m ruff format --check src tests infra webhook ;;
  *) sed -n '2,3p' "$0"; echo "Comandos: lab-subir lab-parar lab-situacao saude derrubar recuperar automacao homologar"
     echo "          verificar-meta hello janela pendentes entregues incidentes eventos"
     echo "          desligar-envios ligar-envios webhook-local consumidor logs testes" ;;
esac
