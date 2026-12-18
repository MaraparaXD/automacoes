# VPS de laboratório: Checkmk 2.5 + NOC Automation (simulação)

Instala na VPS pessoal o Checkmk 2.5.0p24 Community com o agente (a VPS passa a ser o
primeiro host monitorado). Depois instala o NOC Automation e roda os 22 cenários de
simulação. A aplicação continua 100% simulada: não acessa o Checkmk e roda sem rede.

Tudo roda no WSL (Ubuntu). Os comandos abaixo partem de `infra/ansible`.

```bash
export ANSIBLE_CONFIG=$PWD/ansible.cfg   # em /mnt/c ou /mnt/d o Ansible ignoraria o arquivo
```

## Segredos

| Segredo | Onde fica |
|---|---|
| Senha do sudo na VPS | `group_vars/vps/vault.yml`, criptografado (`vault_become_password`) |
| Senha do `cmkadmin` | o mesmo vault, gerada aleatoriamente (`vault_checkmk_admin_password`) |
| Senha do vault | `~/.config/noc-automation/vault-pass` no WSL (permissão 600), gerada aleatoriamente |
| Chave SSH da automação | `~/.ssh/noc_ansible_vps` no WSL (600), sem passphrase, usada só por este projeto |

Nenhum script mostra uma senha. As tarefas que as usam têm `no_log`.

## Primeira execução

Antes, copie `inventory.example.yml` para `inventory.yml` e preencha. Crie a chave da automação no
WSL com `ssh-keygen -t ed25519 -N "" -f ~/.ssh/noc_ansible_vps` e copie o arquivo `.pub` para `files/`.
Os scripts supõem um atalho `vps-pessoal` em `~/.ssh/config` e a sua chave em `~/.ssh/vps_pessoal_v3`.

1. **Configurar o acesso** (PowerShell comum, sem administrador):

   ```powershell
   powershell -ExecutionPolicy Bypass -File infra\ansible\scripts\configurar-acesso.ps1
   ```

   O script autoriza a chave da automação (pede a passphrase da sua chave v3), instala o
   Ansible no WSL, cria o vault e testa o sudo. A senha vem do arquivo
   indicado em `local.env` (`password_file=...`) ou é pedida sem aparecer na tela.
   Se a VPS recusar a senha, ele pede a atual sem mostrá-la. Pode ser repetido.

   Depois de trocar a senha do sudo, rode `bash scripts/criar-vault.sh --perguntar`.

2. **Executar:**

   ```bash
   ansible-playbook site.yml --check --diff   # opcional: mostra o que mudaria
   ansible-playbook site.yml
   ```

   Os playbooks também rodam separados: `playbooks/checkmk.yml` e `playbooks/noc_automation.yml`.

## O que o playbook do Checkmk faz

- **Recusa a execução** se a VPS não for x86_64, se a distribuição não estiver entre noble, jammy, bookworm e trixie, ou se tiver menos de 2 GB de RAM.
- **Protege o servidor web existente.** Interrompe se o Apache já estava instalado. Outro servidor nas portas 80/443 não é tocado, porque o Apache passa a escutar só na 8080.
- **Baixa o pacote oficial** e confere o SHA-256 publicado em `stable_downloads.json`.
- **Prende o Apache em localhost.** O Apache do sistema escuta só em `127.0.0.1:8080` e o site padrão fica desativado.
- **Cria o site `noc`**, instala o agente do próprio site e cadastra o host `vps-pessoal`.
- **Registra o agente por TLS**, descobre os serviços e ativa as mudanças.
- **Não mexe no firewall.** No fim, lista as portas do Checkmk abertas para fora de localhost.

## Revogar o acesso da automação

Na VPS, remova a linha terminada em `noc-ansible@...` de `~/.ssh/authorized_keys`. No WSL,
apague `~/.ssh/noc_ansible_vps` e `~/.config/noc-automation/vault-pass`.

## Acesso à interface

```bash
ssh -N -L 8080:127.0.0.1:8080 vps-pessoal
```

Abra <http://localhost:8080/noc/> e entre com o usuário `cmkadmin`. Para ver a senha sem
gravá-la em disco: `ansible-vault view group_vars/vps/vault.yml`.

## NOC Automation na VPS

| Item | Local |
|---|---|
| Código e venv | `/opt/noc-automation` |
| Configuração | `/etc/noc-automation/noc-automation.env` (criada uma vez a partir de `.env.example`) |
| Banco, logs e mundo simulado | `/var/lib/noc-automation` |
| Serviço | `noc-automation.service` (sem rede, `DRY_RUN` obrigatório) |

Comandos úteis na VPS:

```bash
sudo systemctl status noc-automation
sudo journalctl -u noc-automation -f
sudo tail -f /var/lib/noc-automation/logs/noc_automation.log
```
