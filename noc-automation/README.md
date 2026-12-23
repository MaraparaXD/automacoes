# NOC Automation

Automatiza a identificação, a validação, a comunicação e o acompanhamento de hosts indisponíveis
monitorados pelo Checkmk. Roda em segundo plano, sem interface gráfica e sem API HTTP.

> **O pacote `noc_automation` opera somente em simulação.** Nenhuma variável de ambiente habilita
> operações reais e o pacote não importa nenhum cliente de rede. As integrações reais (WhatsApp da
> Meta, Checkmk, sondas, webhook) ficam fora dele, em [`infra/local`](infra/local/README.md) e
> [`webhook/`](webhook/README.md), e só falam com um número de teste. Todos os clientes, hosts e
> telefones são fictícios.

Para ver a automação reagindo a um Checkmk de verdade, em Docker, e enviar mensagens ao seu número
de teste, use o [laboratório local](infra/local/README.md) e os atalhos `scripts/noc.ps1` (PowerShell)
ou `scripts/noc.sh` (WSL).

## Ciclo de vida de uma mensagem

`PENDING → SENDING → ACCEPTED → SENT → DELIVERED → READ` (e `FAILED`/`UNKNOWN`). O aceite HTTP da
Meta (`ACCEPTED`) **não** confirma o contato: só o primeiro evento `delivered`/`read` do webhook
registra o contato, comenta no Checkmk, atualiza a tag e agenda o alerta de acompanhamento. Sem
confirmação em `DELIVERY_CONFIRMATION_MINUTES`, a mensagem vai para análise humana e **nunca é
reenviada automaticamente**. Registros antigos são migrados ao abrir o banco (`SENT` com
identificador de mensagem vira `ACCEPTED`; sem identificador vira `DELIVERED`).

## Início rápido

Requer Python 3.12 ou superior. Funciona em Linux, WSL e Windows.

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e '.[dev]'
cp .env.example .env               # opcional: os valores padrão já funcionam

python -m noc_automation simulate --scenario host-down
```

O último comando demonstra o ciclo de vida completo (queda, validação, contato, alerta de ticket
após cinco horas e normalização) em poucos segundos, com relógio virtual.

## Comandos

| Comando | O que faz |
| --- | --- |
| `python -m noc_automation run` | Executa continuamente, um ciclo a cada 60 segundos |
| `python -m noc_automation run --max-cycles 5` | Encerra após cinco ciclos |
| `python -m noc_automation run-once` | Executa um único ciclo |
| `python -m noc_automation simulate` | Executa e verifica todos os cenários |
| `python -m noc_automation simulate --list` | Lista os cenários |
| `python -m noc_automation simulate --scenario vpn-down` | Executa um cenário, com os logs no terminal |
| `python -m noc_automation incidents list` | Lista ocorrências (`--active`, `--state`, `--client`) |
| `python -m noc_automation incidents show 1` | Exibe histórico, validações, mensagens e ações |
| `python -m noc_automation incidents release 1 --reason "..." --analyst ana` | Devolve à automação um caso em análise humana |
| `python -m noc_automation incidents close 1 --reason "..." --analyst ana` | Encerra um caso em análise humana |
| `python -m noc_automation status` | Último ciclo e ocorrências ativas |
| `python -m noc_automation report --output relatorio.txt` | Relatório consolidado |

Códigos de saída: `0` sucesso, `1` falha, `2` configuração recusada.

### Dois bancos: serviço e simulação

`run` e `run-once` usam o banco de `DATABASE_URL`. Cada cenário de `simulate` recria o seu próprio
banco em `data/simulation/`, para que uma demonstração nunca se misture à operação. Para consultar
uma simulação, informe o cenário:

```bash
python -m noc_automation simulate --scenario firewall-down
python -m noc_automation incidents list --scenario firewall-down
python -m noc_automation incidents show 1 --scenario firewall-down
```

`incidents list`, `incidents show`, `status` e `report` aceitam `--scenario`.

### O que o serviço mostra nesta versão

Sem Checkmk real, `run` segue um roteiro fictício contado a partir da primeira execução:
`srv-app01` é contatado após um minuto, a VPN de um cliente cai aos 3 minutos (contato consolidado
aos 18) e tudo se normaliza até os 45 minutos. O estado desse mundo fica em `data/mock_world.json`.
Para recomeçar, pare o serviço e apague esse arquivo e `data/noc_automation.db`.

## Configuração

Todas as opções estão em [`.env.example`](.env.example). As principais:

| Variável | Padrão | Significado |
| --- | --- | --- |
| `CHECK_INTERVAL_SECONDS` | 60 | Intervalo entre ciclos |
| `DOWN_THRESHOLD_MINUTES` | 15 | Queda contínua mínima para contato |
| `FOLLOWUP_THRESHOLD_HOURS` | 5 | Prazo entre o contato e o alerta de ticket |
| `RECOVERY_STABLE_MINUTES` | 2 | Tempo em UP para confirmar a normalização |
| `STALE_DATA_MINUTES` | 5 | Idade máxima dos dados de monitoramento |
| `CORRELATION_MIN_HOSTS` | 3 | Quedas simultâneas que caracterizam causa comum |
| `INVENTORY_FILE` | vazio | Cadastro próprio de sites, clientes e hosts (TOML) |
| `MESSAGE_TEMPLATES_FILE` | vazio | Textos próprios por tipo de host (TOML) |
| `DELIVERY_CONFIRMATION_MINUTES` | 30 | Prazo para a Meta confirmar a entrega; depois, análise humana |
| `ALERT_MAX_ATTEMPTS` | 3 | Tentativas de um alerta interno antes da revisão humana |

Use como modelo os arquivos que acompanham o pacote:
[`demo_inventory.toml`](src/noc_automation/resources/demo_inventory.toml) e
[`message_templates.toml`](src/noc_automation/resources/message_templates.toml).

## Execução como serviço

Exemplo para Linux com systemd, a partir da pasta do projeto:

```bash
sudo useradd --system --home-dir /var/lib/noc-automation --shell /usr/sbin/nologin noc-automation
sudo mkdir -p /opt/noc-automation /etc/noc-automation
sudo cp -r src pyproject.toml README.md /opt/noc-automation/
sudo python3 -m venv /opt/noc-automation/.venv
sudo /opt/noc-automation/.venv/bin/pip install /opt/noc-automation
sudo install -m 640 -g noc-automation .env.example /etc/noc-automation/noc-automation.env
sudo install -m 644 deploy/noc-automation.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now noc-automation
journalctl -u noc-automation -f
```

Banco e logs ficam em `/var/lib/noc-automation`. Para consultar o banco do serviço:

```bash
sudo -u noc-automation sh -c 'cd /var/lib/noc-automation && /opt/noc-automation/.venv/bin/python -m noc_automation status'
```

Execute uma única instância. Se outra for iniciada por engano, uma trava no banco impede que o
mesmo ciclo rode duas vezes.

## Logs

- **Terminal:** decisões novas e ações simuladas, no formato `[14:45:00] [DRY-RUN] ...`.
- **Arquivo:** `logs/noc_automation.log`, um JSON por linha, com rotação por tamanho. Inclui também
  as decisões repetidas a cada ciclo.

Telefones, senhas e tokens são mascarados nos dois destinos.

## Testes

```bash
pip install -e '.[dev]'                  # inclui fastapi/uvicorn/httpx usados nos testes
pytest                                   # suíte completa
pytest --cov=noc_automation --cov-branch # com cobertura
ruff check src tests infra webhook && ruff format --check src tests infra webhook
```

Verificações de segurança: `uvx bandit -r src webhook/src infra/local -x infra/local/.build` e
`uvx pip-audit --path .venv/Lib/site-packages` (no Linux: `.venv/lib/python3.12/site-packages`).

## Documentação

- [Arquitetura](docs/ARQUITETURA.md)
- [Regras de negócio e fluxo operacional](docs/REGRAS_DE_NEGOCIO.md)
- [Integrações futuras](docs/INTEGRACOES_FUTURAS.md)
- [Relatório de testes](docs/RELATORIO_TESTES.md)
