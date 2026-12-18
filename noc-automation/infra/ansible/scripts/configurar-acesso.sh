#!/usr/bin/env bash
# Parte do WSL de configurar-acesso.ps1. Pode ser repetido: só refaz o que faltar.
#   configurar-acesso.sh conexao   confia na identidade da VPS e testa a chave (0 = acesso OK)
#   configurar-acesso.sh chave CHAVE   autoriza a chave da automação usando a sua CHAVE pessoal
#   configurar-acesso.sh vault     instala o Ansible, cria o vault e testa o sudo
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
export ANSIBLE_CONFIG="$PWD/ansible.cfg"
vps_ip=$(sed -nE 's/^ *ansible_host: *([^ #]+).*/\1/p' inventory.yml)
vps_user=$(sed -nE 's/^ *ansible_user: *([^ #]+).*/\1/p' inventory.yml)
key=~/.ssh/noc_ansible_vps
password_file="" # opcional, em local.env: arquivo com a linha "senha: ..."
[[ -f local.env ]] && source local.env
windows_known_hosts=${2:-}

trust_host() {
    ssh-keygen -F "$vps_ip" >/dev/null 2>&1 && return
    # Reaproveita a identidade que o Windows já validou, em vez de aceitar qualquer uma.
    local entries
    entries=$(ssh-keygen -F "$vps_ip" -f "$windows_known_hosts" | grep -v '^#' | tr -d '\r') || true
    if [[ -z $entries ]]; then
        echo "A VPS não está no known_hosts do Windows. Rode 'ssh vps-pessoal' uma vez." >&2
        exit 2
    fi
    printf '%s\n' "$entries" >> ~/.ssh/known_hosts
}

# Destrava a chave pessoal antes de conectar: errar a passphrase não consome o tempo de
# login do servidor. O agente e a cópia (ainda cifrada) da chave somem ao final.
authorize_key() {
    local personal_key=$1 public_key auth
    public_key=$(tr -d '\r\n' < files/noc_ansible_vps.pub)
    [[ $public_key =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+\ [A-Za-z0-9_.@-]+$ ]] || {
        echo "Chave pública inesperada." >&2; exit 1; }

    key_dir=$(mktemp -d)
    eval "$(ssh-agent -s)" >/dev/null
    trap 'ssh-agent -k >/dev/null 2>&1; rm -rf "$key_dir"' EXIT
    install -m 600 "$personal_key" "$key_dir/vps_pessoal_v3"

    echo "Digite a passphrase da chave v3 (nada aparece ao digitar)."
    echo "Se não lembrar, tecle Enter vazio para usar a senha do usuário $vps_user na VPS."
    if env -u SSH_ASKPASS ssh-add -q "$key_dir/vps_pessoal_v3"; then
        auth=publickey
    else
        echo "Digite a senha do usuário $vps_user na VPS."
        auth=password
    fi
    # Sem quebra de linha final no arquivo, a chave nova seria colada à última existente.
    ssh -o IdentityFile=none -o PreferredAuthentications="$auth" -o ConnectTimeout=10 \
        "$vps_user@$vps_ip" sh -s <<REMOTE
set -e
umask 077
mkdir -p ~/.ssh
cd ~/.ssh
touch authorized_keys
if ! grep -qxF '$public_key' authorized_keys; then
    cp authorized_keys authorized_keys.antes-noc-ansible-\$(date +%Y%m%d-%H%M%S)
    if tail -c1 authorized_keys | grep -q .; then echo >> authorized_keys; fi
    echo '$public_key' >> authorized_keys
fi
REMOTE
    echo "Chave da automação autorizada."
}

install_ansible() {
    command -v ansible-playbook >/dev/null && return
    if ! command -v uv >/dev/null; then
        echo "Falta o uv no WSL: https://docs.astral.sh/uv/getting-started/installation/" >&2
        exit 1
    fi
    echo "Instalando o Ansible no WSL..."
    uv tool install --python 3.12 'ansible-core~=2.18.0'
}

# Retorna 0 se o sudo funcionou e 3 se a senha está errada; outro erro encerra o script.
test_sudo() {
    local output
    if output=$(ansible vps -b -m ansible.builtin.command -a 'id -u' 2>&1); then
        return 0
    fi
    grep -qiE '(incorrect|missing) sudo password' <<< "$output" && return 3
    printf '%s\n' "$output" >&2
    exit 1
}

prepare_vault() {
    if [[ ! -e group_vars/vps/vault.yml ]]; then
        if [[ -n $password_file && -r $password_file ]]; then
            bash scripts/criar-vault.sh "$password_file"
        else
            bash scripts/criar-vault.sh --perguntar
        fi
    fi
    echo "Testando o sudo na VPS com a senha do vault..."
    local attempt
    for attempt in 1 2 3; do
        test_sudo && return
        echo "A VPS recusou a senha do sudo. Digite a senha atual."
        bash scripts/criar-vault.sh --perguntar
    done
    test_sudo || { echo "Senha recusada novamente. Confira a senha e repita." >&2; exit 1; }
}

case ${1:-} in
    conexao)
        trust_host
        ssh -i "$key" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 \
            "$vps_user@$vps_ip" true 2>/dev/null
        ;;
    chave)
        authorize_key "${2:?informe a chave pessoal}"
        ;;
    vault)
        install_ansible
        prepare_vault
        echo "Tudo certo: acesso por chave e sudo pelo vault funcionando."
        ;;
    *)
        echo "Uso: $0 conexao|chave|vault" >&2
        exit 64
        ;;
esac
