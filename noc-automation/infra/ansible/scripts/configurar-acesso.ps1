# Prepara o acesso da automação à VPS: chave SSH, Ansible no WSL e vault criptografado.
# Rode no PowerShell comum (não precisa ser administrador):
#   powershell -ExecutionPolicy Bypass -File infra\ansible\scripts\configurar-acesso.ps1
# Pode ser repetido: só refaz o que faltar. Nenhuma senha é exibida.
$ErrorActionPreference = "Stop"
$distro = "Ubuntu-22.04"

function ConvertTo-WslPath([string]$Path) {
    "/mnt/" + $Path.Substring(0, 1).ToLower() + $Path.Substring(2).Replace("\", "/")
}
$script = ConvertTo-WslPath (Join-Path $PSScriptRoot "configurar-acesso.sh")
$knownHosts = ConvertTo-WslPath (Join-Path $env:USERPROFILE ".ssh\known_hosts")

function Test-VpsKey {
    wsl.exe -d $distro -- bash $script conexao $knownHosts | Out-Host
    if ($LASTEXITCODE -eq 2) { throw "Identidade da VPS desconhecida." }
    $LASTEXITCODE -eq 0
}

Write-Host "1/2 Chave SSH"
if (-not (Test-VpsKey)) {
    $personalKey = ConvertTo-WslPath (Join-Path $env:USERPROFILE ".ssh\vps_pessoal_v3")
    wsl.exe -d $distro -- bash $script chave $personalKey
    if ($LASTEXITCODE -ne 0) { throw "Não foi possível autorizar a chave (veja a mensagem acima)." }
    if (-not (Test-VpsKey)) { throw "A chave foi enviada, mas a VPS ainda recusa o acesso." }
}
Write-Host "Acesso por chave funcionando."

Write-Host "2/2 Ansible e vault"
wsl.exe -d $distro -- bash $script vault
if ($LASTEXITCODE -ne 0) { throw "A configuração do vault falhou (veja a mensagem acima)." }
