<#
.SYNOPSIS
  Tunel SSH iniciado por ESTE computador para a API interna do webhook na VPS.
  Reconecta sozinho. Nada e exposto na VPS: o destino e o loopback dela.
.DESCRIPTION
  Defina antes (variaveis de ambiente, nunca no repositorio):
    NOC_VPS_SSH   usuario@host        (ex.: noc-tunnel@vps)
    NOC_VPS_KEY   caminho da chave privada
  A API interna da VPS escuta em 127.0.0.1:8082; localmente ela aparece em 127.0.0.1:18082,
  que e o endereco padrao do consumidor (scripts\noc.ps1 consumidor).
  NAO usado ate a implantacao na VPS ser autorizada.
#>
$ErrorActionPreference = "Stop"
if (-not $env:NOC_VPS_SSH -or -not $env:NOC_VPS_KEY) {
    throw "Defina NOC_VPS_SSH e NOC_VPS_KEY (veja o cabecalho deste script)."
}
while ($true) {
    ssh -N -i $env:NOC_VPS_KEY `
        -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 `
        -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes `
        -L 127.0.0.1:18082:127.0.0.1:8082 $env:NOC_VPS_SSH
    Write-Warning "Tunel caiu (codigo $LASTEXITCODE); nova tentativa em 10 s."
    Start-Sleep -Seconds 10
}
