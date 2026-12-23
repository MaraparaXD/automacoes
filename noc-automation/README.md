# NOC Automation (noc-atendimento)

**Versão 0.3** · em evolução, hoje em laboratório

Automação que assume a parte repetitiva do atendimento de quedas num NOC: percebe que um host
caiu no Checkmk, confirma que a queda é real, avisa o cliente pelo WhatsApp, registra tudo no
sistema de acompanhamento e chama o analista quando o problema se arrasta.

> **Autoria:** projeto meu (Tiago Marapara Leão), feito com um objetivo bem simples: **deixar o meu
> trabalho mais fácil**. Hoje eu faço esse atendimento na mão, host por host. A ideia é que a
> máquina faça o chato e eu só entre no que precisa de cabeça. 😄
>
> Todos os clientes, hosts, telefones e empresas deste repositório são **fictícios**.

---

## O problema

Quando um host cai, alguém precisa:

1. perceber a queda (e saber se não é alarme falso);
2. descobrir se a causa é o próprio host, um firewall, uma VPN ou um gateway;
3. avisar o cliente certo, uma vez só, sem mandar mensagem repetida ou para a pessoa errada;
4. registrar no sistema (comentário, tag, quem foi contatado, o que o cliente respondeu);
5. lembrar de acompanhar e acionar o NOC N1 se a queda continuar;
6. avisar o cliente quando voltar.

Fazer isso várias vezes por dia, para vários clientes, é lento e sujeito a esquecimento. É isso que
este projeto automatiza.

## O que ele faz

```mermaid
flowchart LR
    A[Checkmk: host DOWN] --> B{Validação independente<br/>ping, agente, serviços,<br/>pais, gateway}
    B -- falso alarme --> Z[Descarta]
    B -- queda confirmada --> C{15 min de queda<br/>e ninguém atendendo?}
    C -- sim --> D[WhatsApp ao cliente<br/>+ reconhece no Checkmk<br/>+ comentário com o telefone]
    D --> E[Webhook: entregue / lida / resposta]
    E --> F[Resposta do cliente<br/>vira comentário no host]
    D --> G{30 min de queda?}
    G -- sim --> H[Aviso ao NOC N1]
    A -. host volta .-> I[Normalização confirmada<br/>aviso ao cliente + tag restaurada]
```

- **Valida antes de agir.** Não confia só no Checkmk: faz ping, testa a porta e o processo do
  agente, olha os hosts pai e o gateway. Uma falha isolada nunca confirma a queda.
- **Uma mensagem por cliente e por causa.** Se o firewall cai e leva três servidores, o cliente
  recebe **um** aviso, não três.
- **Respeita quem já está atendendo.** Se um analista já assumiu o caso, a automação não contata
  o cliente e só avisa o NOC N1 (nos cenários simulados; veja as limitações).
- **Mensagem enviada não é mensagem entregue.** O aceite da Meta vale apenas como "recebi". O
  contato só é dado como feito quando o webhook confirma `delivered`/`read`. Sem confirmação no
  prazo, vai para análise humana e **nunca é reenviado sozinho**.
- **Nunca repete envio.** Um razão de envios grava cada fato (tipo, cliente, hosts e início da
  queda) antes de chamar a Meta. Reiniciar, rodar duas instâncias ou apagar o banco não manda a
  mesma mensagem duas vezes.
- **Registra no Checkmk.** Reconhece o problema (comentário persistente, o host sai de
  *Unhandled problems*), grava a tag de contato e comenta quem foi contatado, com o telefone.
- **Guarda a resposta do cliente.** O que o cliente responde ("foi queda de energia") entra como
  comentário no host da queda.
- **Fecha o ciclo.** Quando o host volta, confirma a estabilidade, avisa o cliente e devolve a
  tag ao estado anterior.

### Regras de tempo

| Situação | Padrão do laboratório | Configuração |
| --- | --- | --- |
| Queda contínua até o noc-atendimento contatar o cliente | 15 min | `DOWN_THRESHOLD_MINUTES` / `--minutos` |
| Aviso ao NOC N1 | 15 min depois do contato (30 min de queda) | `--ticket-minutos` |
| Confirmação de normalização | 1 min estável | `RECOVERY_STABLE_MINUTES` |
| Prazo para a Meta confirmar a entrega | 30 min | `DELIVERY_CONFIRMATION_MINUTES` |

O pacote, sozinho, usa 15 min até o contato e **5 horas** depois do contato para o alerta de
acompanhamento (`FOLLOWUP_THRESHOLD_HOURS`); o laboratório já roda com 15 + 15 minutos.

## Tecnologias

| Camada | O que uso |
| --- | --- |
| Linguagem e dados | Python 3.12, SQLAlchemy 2, Pydantic, SQLite |
| Monitoramento | Checkmk 2.5 (API REST: hosts, comentários, tags, reconhecimento, ativação) |
| Mensagens | WhatsApp Cloud API da Meta (modelos, janela de 24 h, webhooks de status) |
| Webhook | FastAPI + Uvicorn, assinatura HMAC-SHA256, fila durável em SQLite |
| Laboratório | Docker Compose: um Checkmk e sete hosts fictícios com agente TLS |
| Exposição do webhook | Cloudflare Tunnel (o Checkmk nunca é exposto na internet) |
| Deploy de referência | systemd, Nginx e Ansible (preparados) |
| Qualidade | pytest (mais de 470 testes), Ruff, Bandit, pip-audit |
| Automação local | Scripts PowerShell e WSL (`scripts/noc.ps1`, `scripts/noc.sh`) |

## Como o projeto é organizado

```
src/noc_automation/   núcleo: regras, estados, banco. Não faz rede de propósito (opera só em simulação)
infra/local/          laboratório: Checkmk em Docker, sondas, integração com a Meta e com o Checkmk
webhook/              receptor de webhooks da Meta (FastAPI) e fila durável
scripts/              atalhos de operação (PowerShell e WSL)
docs/                 arquitetura, regras de negócio, relatório de testes
tests/                suíte de testes
```

A separação é proposital: o **núcleo só decide**, e quem fala com o mundo real fica em `infra/` e
`webhook/`. Assim dá para testar toda a lógica em simulação e ligar o real aos poucos.

## Segurança e cuidados

- Mensagens reais só vão para **um número de teste configurado**; o destinatário nunca vem do
  conteúdo da mensagem. Há um interruptor de emergência (`desligar-envios`).
- Segredos ficam em `secrets/` (ignorado pelo Git). O repositório traz só exemplos
  ([`infra/local/whatsapp.env.example`](infra/local/whatsapp.env.example)).
- Telefones são guardados só como hash. O texto só é guardado nas mensagens **recebidas** do
  cliente, para registrar a resposta.
- Webhook com assinatura verificada, limite de tamanho e API interna só em `localhost`.
- Nada é ativado no Checkmk à força: mudanças pendentes de outras pessoas nunca são aplicadas.

## Limitações atuais

Este é um projeto em evolução, e vale ser honesto sobre o que ainda não existe:

- **Só roda em laboratório.** Clientes, hosts e telefones são fictícios, e as mensagens reais vão
  para o meu número de teste. Ainda não está ligado a clientes de verdade.
- **O IND é representado por comentários e tags no Checkmk.** Não há integração com um sistema de
  chamados real, e a automação **não abre tickets**: ela avisa o analista para abrir.
- **Mensagem fora da janela de 24 h exige modelo aprovado pela Meta.** Dentro da janela vai texto
  livre; fora dela depende de um modelo aprovado, e a conta precisa estar com o nome de exibição
  aprovado.
- **Confirmação de entrega depende de uma URL pública** para a Meta chamar (aqui, um túnel).
- **Uma instância só**, com SQLite. Não foi pensado ainda para alta disponibilidade.
- **As sondas saem do contêiner do Checkmk.** Não testam a rede do cliente por fora, e não
  escaneiam a rede de propósito.
- **Atendimento manual só nos cenários simulados.** A regra "não contatar se um analista já
  assumiu" está implementada e testada, mas o laboratório ainda não lê o reconhecimento feito por
  uma pessoa no Checkmk real.
- **Um telefone por cliente** (campo *Pager address* do usuário no Checkmk). Sem rodízio de
  contatos ou horário comercial por cliente.
- **Validado num Checkmk 2.5.0p24 em Docker.** Outras versões ou instalações podem exigir ajustes
  nos corpos da API REST.
- **Só texto.** Respostas com áudio, imagem ou anexo ainda não são interpretadas.

## Para onde quero levar

O objetivo final é ser **totalmente automático**: o NOC só assume o que a máquina não consegue
resolver. Os próximos passos, em ordem de risco:

1. **IA para entender o cliente.** Classificar as respostas (queda de energia, problema na
   operadora, "pode ignorar"), extrair o motivo e a previsão de retorno, e preencher o IND sozinha.
2. **IA para redigir.** Mensagens mais naturais e por tipo de problema, resumo da ocorrência e
   rascunho do chamado para o analista.
3. **Decisões assistidas.** Sugerir a causa provável cruzando histórico, outras quedas
   simultâneas e o que o cliente disse, com a justificativa registrada.
4. **Conversa de ida e volta.** Responder perguntas simples do cliente ("já tem previsão?") e
   pedir uma informação a mais quando fizer diferença.
5. **Abertura automática de chamado**, com aprovação humana no começo e, quando a confiança
   estiver comprovada, sem ela.
6. **Operação sem supervisão** em clientes reais, com trilha de auditoria completa, limites de
   volume e o botão de desligar sempre à mão.

A regra para todos os passos é a mesma do projeto até aqui: começar em simulação, provar com
testes, ligar no real com poucos casos e só então aumentar a autonomia.

## Como testar a automação (até agora)

Do mais simples (não precisa de nada instalado além do Python) ao mais completo (Checkmk em Docker e
WhatsApp de verdade). Cada nível se apoia no anterior; comece pelo 1.

### 1. Testes automatizados (só Python)

```bash
pip install -e '.[dev]'
pytest                              # mais de 470 testes: regras, estados, webhook, Checkmk simulado
ruff check src tests infra webhook  # estilo
```

Tudo passa sem rede, sem Docker e sem credenciais.

### 2. Simulação dos cenários (só Python)

```bash
python -m noc_automation simulate --list                       # cenários disponíveis
python -m noc_automation simulate --scenario host-down         # queda, contato, alerta, normalização
python -m noc_automation simulate --scenario firewall-down     # um aviso para 3 hosts atrás do firewall
python -m noc_automation incidents list --scenario host-down   # consulta o que aconteceu
```

Usa um relógio virtual: horas de queda passam em segundos. Nada é enviado.

### 3. Checkmk de verdade em Docker (sem enviar mensagens)

Pré-requisitos: Windows com WSL2 e Docker Desktop (ou Linux/WSL com Docker).

```powershell
.\scripts\noc.ps1 lab-subir                        # Checkmk + 7 hosts fictícios + um usuário por cliente
.\scripts\noc.ps1 automacao --comentar --minutos 2 --ticket-minutos 3   # automação (WhatsApp simulado)
.\scripts\noc.ps1 derrubar cliente02-srv01         # em outra janela: derruba só o contêiner
.\scripts\noc.ps1 recuperar cliente02-srv01        # religa
```

O que conferir, em <http://localhost:8080/noc/> (usuário `cmkadmin`, senha em `infra/local/.env`):

- o host `cliente02-srv01` aparece **DOWN** e, após o contato, **reconhecido** (sai de *Unhandled
  problems*);
- o host tem a tag *Contato para o Zap* e os comentários do noc-atendimento;
- depois de recuperar, a tag volta a *Sem contato* e entra o comentário de normalização.

Variações úteis: derrubar `cliente01-fw01` (**um** aviso para os três hosts atrás do firewall) e
reconhecer o problema à mão antes do prazo (a automação não contata o cliente).

### 4. WhatsApp de verdade (só para o seu número de teste)

Pré-requisitos: conta do WhatsApp Business Cloud API, `secrets/whatsapp.env` preenchido (modelo em
[`infra/local/whatsapp.env.example`](infra/local/whatsapp.env.example)) e o seu número em
`WHATSAPP_TEST_NUMBER`.

```powershell
.\scripts\noc.ps1 verificar-meta     # confere token, remetente e destinatário (só leitura)
```

1. **Abra a janela de 24 h:** mande um "oi" do seu celular para o número da empresa. Texto livre só
   é aceito depois disso (`.\scripts\noc.ps1 janela` mostra se está aberta).
2. **Receba a confirmação de entrega:** o webhook precisa de uma URL pública. Em três janelas:
   `webhook-local`, `tunel-publico` (Cloudflare Tunnel) e `consumidor`. Cadastre a URL na Meta com
   `python infra/local/homologacao.py registrar-webhook https://SEU-DOMINIO/webhook/prod`.
3. **Rode a automação real:** `.\scripts\noc.ps1 homologar --minutos 2 --ticket-minutos 3` (os
   padrões de produção são 15 e 15).
4. **Derrube um host:** `.\scripts\noc.ps1 derrubar cliente02-srv01`.
5. **O que você deve ver:**
   - após 2 min, a mensagem do `[TESTE - NOC-ATENDIMENTO]` chega no seu WhatsApp;
   - responda ao cliente ("foi queda de energia"): a resposta vira comentário no host, no Checkmk;
   - 3 min depois da entrega, o aviso `[TESTE - NOC N1]`;
   - `recuperar cliente02-srv01`: o aviso de normalização chega e a tag volta ao normal.
6. **Acompanhe:** `pendentes`, `entregues`, `incidentes`, `eventos` e `logs` mostram o estado das
   mensagens, das ocorrências e dos eventos do webhook.

Para parar tudo na hora: `.\scripts\noc.ps1 desligar-envios`.

> **Atenção:** se a Meta recusar o envio com o erro `131037`, o nome de exibição do número ainda
> não foi aprovado no WhatsApp Manager. O restante do fluxo continua testável até esse ponto.
## Início rápido

Requer Python 3.12+. Funciona em Linux, WSL e Windows.

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e '.[dev]'
python -m noc_automation simulate --scenario host-down
```

O último comando mostra o ciclo completo (queda, validação, contato, alerta e normalização) em
poucos segundos, com relógio virtual. Para listar os cenários: `python -m noc_automation simulate
--list`.

### Rodando contra um Checkmk de verdade (laboratório)

Com Docker instalado, o [laboratório local](infra/local/README.md) sobe um Checkmk com sete hosts
fictícios. Os atalhos (`scripts/noc.ps1` no PowerShell ou `scripts/noc.sh` no WSL):

| Comando | O que faz |
| --- | --- |
| `lab-subir` / `lab-parar` / `lab-situacao` | Liga, para e mostra o estado do laboratório |
| `automacao` | Roda a automação simulada (nada é enviado) |
| `derrubar cliente02-srv01` / `recuperar cliente02-srv01` | Para e religa só o contêiner daquele host |
| `homologar` | Automação com WhatsApp real (número de teste) e escrita no Checkmk |
| `desligar-envios` / `ligar-envios` | Interruptor de emergência dos envios reais |

O passo a passo completo (credenciais, webhook, modelos da Meta) está em
[`infra/local/README.md`](infra/local/README.md).

### Comandos do núcleo

| Comando | O que faz |
| --- | --- |
| `python -m noc_automation run` | Executa continuamente, um ciclo a cada 60 s |
| `python -m noc_automation run-once` | Executa um único ciclo |
| `python -m noc_automation simulate` | Executa e verifica todos os cenários |
| `python -m noc_automation incidents list` | Lista ocorrências (`--active`, `--state`, `--client`) |
| `python -m noc_automation incidents show 1` | Histórico, validações, mensagens e ações |
| `python -m noc_automation incidents release 1 --reason "..." --analyst ana` | Devolve à automação um caso em análise humana |
| `python -m noc_automation status` | Último ciclo e ocorrências ativas |
| `python -m noc_automation report --output relatorio.txt` | Relatório consolidado |

Todas as opções de configuração estão em [`.env.example`](.env.example).

## Testes automatizados

```bash
pytest                                     # suíte completa
ruff check src tests infra webhook         # estilo
uvx bandit -r src webhook/src infra/local  # segurança do código
```

## Versões

| Versão | O que tem |
| --- | --- |
| **0.3** | Resposta do cliente registrada no IND, reconhecimento persistente no Checkmk, telefone de contato nos comentários, usuários por cliente, webhook público por túnel, prazos 15 + 15 min |
| 0.2 | Confirmação de entrega pela Meta, razão de envios sem duplicidade, canal de alertas do NOC N1, sondas independentes |
| 0.1 | Núcleo em simulação: validação, contato, acompanhamento e normalização |

## Documentação

- [Arquitetura](docs/ARQUITETURA.md)
- [Regras de negócio e fluxo operacional](docs/REGRAS_DE_NEGOCIO.md)
- [Integrações futuras](docs/INTEGRACOES_FUTURAS.md)
- [Relatório de testes](docs/RELATORIO_TESTES.md)
- [Laboratório local](infra/local/README.md) e [webhook](webhook/README.md)
