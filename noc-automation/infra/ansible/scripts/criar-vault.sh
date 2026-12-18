#!/usr/bin/env bash
# Cria ou atualiza group_vars/vps/vault.yml (criptografado) sem exibir nenhum segredo.
#   bash scripts/criar-vault.sh /caminho/senha.txt      lê a linha "senha: ..."
#   bash scripts/criar-vault.sh --perguntar                     digita a senha (não aparece)
# - A senha do vault é gerada aleatoriamente em ~/.config/noc-automation/vault-pass (600).
# - A senha do cmkadmin é gerada na primeira vez e preservada nas atualizações.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
# A senha do vault vem do ansible.cfg. Repetir --vault-password-file faz o encrypt falhar
# por encontrar duas identidades de vault.
export ANSIBLE_CONFIG="$PWD/ansible.cfg"
source_arg=${1:?informe o arquivo com a senha do sudo ou --perguntar}
vault_pass=~/.config/noc-automation/vault-pass
target=group_vars/vps/vault.yml

umask 077
mkdir -p "$(dirname "$vault_pass")"
if [[ ! -s $vault_pass ]]; then
    if [[ -e $target ]]; then
        echo "$target existe, mas a senha do vault ($vault_pass) não. Restaure-a ou apague o vault." >&2
        exit 1
    fi
    head -c 48 /dev/urandom | base64 | tr -d '\n/+=' > "$vault_pass"
fi

new_vault=$(mktemp)
trap 'rm -f "$new_vault"' EXIT

python3 - "$source_arg" "$target" <<'PY' | ansible-vault encrypt --output - - > "$new_vault"
import getpass, os, re, secrets, subprocess, sys

source, target = sys.argv[1:]
if source == "--perguntar":
    password = getpass.getpass("Senha do sudo na VPS (não aparece ao digitar): ")
else:
    text = open(source, encoding="utf-8-sig").read()
    match = re.search(r"^\s*senha\s*[:=]\s*(\S.*?)\s*$", text, re.MULTILINE | re.IGNORECASE)
    password = match.group(1) if match else ""
if not password:
    sys.exit("Senha do sudo não encontrada.")

admin_line = None
if os.path.exists(target):
    current = subprocess.run(
        ["ansible-vault", "view", target], check=True, capture_output=True, text=True,
        env={**os.environ, "PAGER": "cat"},
    ).stdout
    admin_line = next(
        (l for l in current.splitlines() if l.startswith("vault_checkmk_admin_password:")), None
    )

def quote(value):  # YAML com aspas simples: só o apóstrofo precisa ser duplicado
    return "'" + value.replace("'", "''") + "'"

print("vault_become_password: " + quote(password))
print(admin_line or "vault_checkmk_admin_password: " + quote(secrets.token_urlsafe(24)))
PY

head -n 1 "$new_vault" | grep -q '^\$ANSIBLE_VAULT;' || { echo "Falha ao criptografar o vault." >&2; exit 1; }
cp "$new_vault" "$target"
echo "Vault criptografado em $target. Senha do vault: guardada em $vault_pass"
