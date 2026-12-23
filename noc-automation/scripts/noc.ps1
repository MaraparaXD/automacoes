<#
.SYNOPSIS
  Atalhos do NOC Automation (laboratorio local + homologacao real).
  Uso: .\scripts\noc.ps1 <comando> [argumentos]   (sem comando: lista a ajuda)
#>
param(
    [Parameter(Position = 0)][string]$Comando = "ajuda",
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Resto
)
$ErrorActionPreference = "Stop"
$Raiz = Split-Path $PSScriptRoot -Parent
$Py = Join-Path $Raiz ".venv\Scripts\python.exe"
$Lab = Join-Path $Raiz "infra\local"
$Segredos = Join-Path (Split-Path $PSScriptRoot -Parent) "secrets"

function Invoke-Py {
    & $Py @args
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}

switch ($Comando) {
    "lab-subir"       { Invoke-Py "$Lab\lab.py" subir }
    "lab-parar"       { Invoke-Py "$Lab\lab.py" parar }
    "lab-situacao"    { Invoke-Py "$Lab\lab.py" situacao }
    "derrubar"        { Invoke-Py "$Lab\lab.py" derrubar $Resto[0] }
    "recuperar"       { Invoke-Py "$Lab\lab.py" recuperar $Resto[0] }
    "saude"           { Invoke-Py "$Lab\homologacao.py" saude }
    # Tudo simulado: nenhuma mensagem sai.
    "automacao"       { Invoke-Py "$Lab\automacao.py" @Resto }
    # WhatsApp REAL de teste (somente o numero configurado) + comentarios e tag no Checkmk.
    "homologar"       { Invoke-Py "$Lab\automacao.py" --whatsapp --comentar @Resto }
    "verificar-meta"  { Invoke-Py "$Lab\homologacao.py" verificar }
    "hello"           { Invoke-Py "$Lab\homologacao.py" hello @Resto }
    "janela"          { Invoke-Py "$Lab\homologacao.py" janela }
    "pendentes"       { Invoke-Py "$Lab\homologacao.py" pendentes }
    "entregues"       { Invoke-Py "$Lab\homologacao.py" entregues }
    "incidentes"      { Invoke-Py "$Lab\homologacao.py" incidentes }
    "eventos"         { Invoke-Py "$Lab\homologacao.py" webhook }
    # KILL SWITCH: com ele ligado nada real sai, nem que a automacao esteja rodando.
    "desligar-envios" { Invoke-Py "$Lab\homologacao.py" desligar-envios }
    "ligar-envios"    { Invoke-Py "$Lab\homologacao.py" ligar-envios }
    "webhook-local"   {
        Invoke-Py "$Lab\homologacao.py" token-webhook
        $env:PYTHONPATH = Join-Path $Raiz "webhook\src"
        Invoke-Py -m noc_webhook serve --env-file (Join-Path $Segredos "whatsapp.env")
    }
    "tunel-publico"   {
        # Expoe SOMENTE /webhook/* e /healthz (porta publica 8081) em https://noc.exemplo.com.br.
        # A API interna (8082) nunca passa pelo tunel. Tudo fica dentro desta pasta.
        $Cf = Join-Path $Raiz ".tools\cloudflared\cloudflared.exe"
        $Dir = Join-Path $Segredos "cloudflared"
        $Cfg = Join-Path $Dir "config.yml"
        $Cred = (Join-Path $Dir "noc-webhook.json").Replace('\', '/')
        # Seu dominio fica FORA do Git: NOC_PUBLIC_HOST=noc.seu-dominio.com.br em secrets\whatsapp.env
        $Publico = "noc.exemplo.com.br"
        $Linha = Select-String -Path (Join-Path $Segredos "whatsapp.env") -Pattern '^NOC_PUBLIC_HOST=(.+)$' -ErrorAction SilentlyContinue
        if ($Linha) { $Publico = $Linha.Matches[0].Groups[1].Value.Trim() }
        @"
tunnel: noc-webhook
credentials-file: $Cred
ingress:
  - hostname: $Publico
    path: ^/(webhook/.*|healthz)$
    service: http://127.0.0.1:8081
  - service: http_status:404
"@ | Set-Content -Path $Cfg -Encoding ascii
        & $Cf --config $Cfg tunnel --no-autoupdate run noc-webhook
    }
    "consumidor"      { Invoke-Py "$Lab\consumidor.py" @Resto }
    "logs"            { Get-Content (Join-Path $Raiz "logs\laboratorio\lab-real\laboratorio.log") -Tail 40 -Wait }
    "testes" {
        Invoke-Py -m pytest -q
        Invoke-Py -m ruff check src tests infra webhook
        Invoke-Py -m ruff format --check src tests infra webhook
    }
    default {
        @"
Comandos:
  lab-subir | lab-parar | lab-situacao | saude     Checkmk e hosts ficticios (Docker)
  derrubar <alvo> | recuperar <alvo>               Ex.: derrubar cliente02-srv01
  automacao [--minutos 2] [--ticket-minutos 5]      Automacao SIMULADA (nada e enviado)
  homologar                                         Automacao com WhatsApp REAL de teste
  verificar-meta | hello | janela                   Credenciais Meta, hello_world, janela de 24 h
  pendentes | entregues | incidentes | eventos      Consultas ao banco da homologacao
  webhook-local | consumidor                        Receptor de webhook e consumo dos eventos
  tunel-publico                                     Publica o webhook em https://noc.exemplo.com.br (Cloudflare)
  desligar-envios | ligar-envios                    KILL SWITCH dos envios reais
  logs | testes
"@
    }
}
