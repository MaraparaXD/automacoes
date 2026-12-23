# Laboratório local: Checkmk 2.5 + NOC Automation

Checkmk 2.5.0p24 Community em Docker, com hosts fictícios monitorados pelo agente oficial via TLS.
A automação observa esse Checkmk. Por padrão nada é enviado; com `--whatsapp`, as mensagens saem
de verdade, **sempre e somente para o seu número de teste**.

> **Estado desta máquina (22/12/2026):** Docker 29.10 e WSL instalados; o laboratório sobe com lab-subir e foi executado contra o Checkmk real (queda, tag, comentários, normalização). Ainda não houve envio real pelo WhatsApp: falta WHATSAPP_TEST_NUMBER.

| Cliente (grupo de contato) | Hosts |
|---|---|
| `cliente01` | `cliente01-fw01` (firewall), `cliente01-srv01` e `cliente01-srv02` (atrás do firewall) |
| `cliente02` | `cliente02-srv01` |
| `cliente03` | `cliente03-srv01` |
| `cliente04` | `cliente04-srv01` |

O `srv-demo-01` não tem cliente e por isso a automação o ignora (proteção contra contato indevido).

## Pré-requisitos (uma vez, como administrador)

1. PowerShell **como administrador**: `wsl --install --no-distribution` e reinicie o Windows
   (a virtualização já está ligada no firmware desta máquina).
2. Instale o Docker Desktop (<https://www.docker.com/products/docker-desktop/>) com o backend WSL2.
3. Teste: `docker version` e `docker compose version`.

Depois, tudo é feito sem administrador.

## Atalhos

`.\scripts\noc.ps1 <comando>` no PowerShell, ou `./scripts/noc.sh <comando>` no WSL
(sem argumentos, lista os comandos). Os principais:

| Comando | O que faz |
|---|---|
| `lab-subir` / `lab-parar` / `lab-situacao` | Liga, para (preservando dados) e mostra o estado dos hosts |
| `saude` | Servidor de monitoramento, contêineres e gateway simulado |
| `derrubar cliente02-srv01` / `recuperar cliente02-srv01` | Para / religa **só o contêiner** daquele host |
| `automacao` | Automação **simulada**: nada é enviado |
| `homologar` | Automação com WhatsApp **real de teste** + comentários e tag no Checkmk |
| `verificar-meta`, `hello`, `janela` | Valida credenciais; envia `hello_world` (uma vez); estado da janela de 24 h |
| `pendentes`, `entregues`, `incidentes`, `eventos` | Consultas ao banco da homologação |
| `webhook-local`, `consumidor` | Receptor do webhook e consumo dos eventos |
| `desligar-envios` / `ligar-envios` | **Kill switch** dos envios reais |

## Como simular (sem enviar nada)

1. `lab-subir` (a primeira vez baixa as imagens e registra os agentes via TLS).
2. Janela 1: `automacao` (`Ctrl+C` encerra).
3. Janela 2: `derrubar cliente02-srv01`. Resultado esperado: mensagem simulada após 2 minutos e
   alerta de ticket 5 minutos depois da entrega confirmada; `recuperar cliente02-srv01` gera o
   aviso de normalização após 1 minuto estável.

Outros casos: derrubar `cliente01-fw01` (**uma** mensagem, firewall como causa dos 3 hosts);
reconhecer o problema (*Acknowledge*) antes de 2 minutos (nenhuma mensagem; comentário e aviso ao
NOC N1); manutenção programada (nenhuma ação). Prazos reais: `--minutos 15 --ticket-minutos 300`.

## Ambientes e idempotência

Há **dois ambientes**, escolhidos pelo provedor de mensagens, não pelas opções:

| Ambiente | Quando | Dados |
|---|---|---|
| `offline` | sem `--whatsapp` | `data/laboratorio/offline/` |
| `lab-real` | com `--whatsapp` (com ou sem `--comentar`) | `data/laboratorio/lab-real/` |

Todas as execuções de um ambiente compartilham banco, trava de ciclo e o **razão de envios**
(`ledger.db`). O razão identifica o *fato* (tipo, cliente, hosts e início da queda) e é gravado
**antes** da chamada à Meta: reiniciar, rodar duas instâncias, ligar `--comentar`, trocar os
prazos ou até apagar o banco da aplicação não reenvia a mesma queda. Um envio que caiu no meio
(sem resultado conhecido) **nunca é repetido**: vai para análise humana.

## Envio real pelo WhatsApp (número de teste)

Credenciais em `secrets\whatsapp.env`, dentro desta pasta (permissão só do seu usuário; a pasta
`secrets/` é ignorada pelo Git). Variáveis: `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`,
`WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_APP_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`,
`WHATSAPP_TEST_NUMBER`, `WHATSAPP_API_VERSION`.

1. Preencha `WHATSAPP_TEST_NUMBER` com o **seu** número (só dígitos, com país e DDD, ex.:
   `5511912345678`) e, se souber, `WHATSAPP_BUSINESS_ACCOUNT_ID`.
2. `verificar-meta` confirma token, remetente, escopos e (com o WABA) o modelo `hello_world`.
3. `hello` envia o modelo `hello_world` **uma única vez**. Responda no WhatsApp: isso abre a janela
   de 24 horas (`janela` mostra o estado). Texto livre só sai com a janela aberta.
4. `homologar`.

- Todas as mensagens de clientes saem com `[TESTE - NOC-ATENDIMENTO]` e os alertas do NOC N1 com
  `[TESTE - NOC N1]`. O destinatário vem **só** da configuração; nada no conteúdo o altera.
- A Meta responde "aceita", **não** "entregue". O contato só é confirmado pelo webhook
  (`delivered`/`read`). Sem confirmação em `DELIVERY_CONFIRMATION_MINUTES` (padrão 30), a
  mensagem vai para análise humana e **não é reenviada**.
- Falha do canal de alertas do NOC N1: tentativas com espera progressiva, jitter e `Retry-After`;
  esgotadas, o aviso vai só para o log e a auditoria (`INTERNAL_ALERT_UNDELIVERED`), sem novo
  alerta pelo mesmo canal.

### Webhook (confirmação de entrega)

A Meta só entrega webhooks a uma URL **pública em HTTPS**. Aqui ela é `https://noc.exemplo.com.br/webhook/prod`,
um subdomínio novo de `exemplo.com.br` que a Cloudflare liga a **este computador** por um túnel (sem VPS). O
`cloudflared` fica em `.tools\cloudflared`, e o certificado e as credenciais do túnel em
`secrets\cloudflared` (ignorados pelo Git). Os registros que já existiam em `exemplo.com.br` não foram
alterados: só foi criado o CNAME `noc`.

Para receber confirmações, mantenha rodando (3 janelas): `webhook-local`, `tunel-publico` e
`consumidor`. O túnel expõe **somente** `/webhook/*`; a API interna (porta 8082), `/docs` e
`/healthz` ficam inacessíveis pela internet. O serviço usa assinatura HMAC-SHA256 sobre o corpo
original e uma fila durável. A URL foi registrada na Meta com
`python infra/local/homologacao.py registrar-webhook https://noc.exemplo.com.br/webhook/prod`.
Para desfazer: pare o túnel e remova a assinatura no painel da Meta; para apagar o subdomínio,
`cloudflared tunnel delete noc-webhook` e remova o CNAME `noc` na Cloudflare.
## Regras do noc-atendimento

- **15 minutos** de queda: o noc-atendimento contata o cliente. **30 minutos** de queda (15 depois do
  contato): avisa o NOC N1. São os padrões de `--minutos 15 --ticket-minutos 15`; para testar rápido,
  use por exemplo `--minutos 2 --ticket-minutos 3`.
- Ao contatar, o host é **reconhecido** (*Acknowledge*) no Checkmk com a opção *Keep comment after
  acknowledgment expires (persistent comment)*: sai de *Unhandled problems* e fica só em *Problems*.
  O comentário do IND traz o **telefone com quem se falou**.
- A **resposta do cliente** (texto recebido pelo webhook) é gravada como comentário no host da queda
  que ele está respondendo, com o telefone. O texto recebido é guardado só no banco local; telefones
  nunca são guardados (só um hash).
- Há **um usuário do Checkmk por cliente** (`cliente01` a `cliente04`, papel *user*, no grupo de
  contato do cliente). O *Pager address* de cada um é o telefone do cliente; aqui é o seu número de
  teste (`WHATSAPP_TEST_NUMBER`), para você receber e validar. `lab-subir` cria os usuários, ou
  `python infra/local/lab.py usuarios`. As senhas ficam em `secrets\checkmk-usuarios.env`.

## Comentários e tag no Checkmk

Com `--comentar` (já incluído em `homologar`), a automação grava no host:

- **Comentários** de contato, normalização e ação de outro analista (sem duplicar).
- **Tag** no grupo exclusivo `noc_contato` ("NOC: contato com o cliente"), criado se não existir:
  *Sem contato* (padrão), *Contato para o Zap*, *Aguardando retorno*, *Ticket de acompanhamento*.

Só a chave `tag_noc_contato` é alterada; as demais tags e atributos do host não são tocados. Se um
analista mudar a tag durante a queda, a alteração é preservada (`MANUAL_TAG_PRESERVED`). Ao
normalizar, a tag volta ao estado anterior quando é seguro. A ativação **nunca** usa
`force_foreign_changes`: mudanças pendentes de outros usuários não são ativadas.

> Validado contra o Checkmk 2.5.0p24 real (22/12/2026): o corpo de criação do grupo de tags usa `id` (não `ident`), e update_attributes com 	ag_noc_contato grava e restaura a tag. Comentários de contato e de normalização foram gravados no host.

## Verificações independentes

Por padrão a automação **não** confia só no estado informado pelo Checkmk: testa por conta própria,
a partir do contêiner `checkmk` (mesma rede dos hosts fictícios) e restrita ao inventário:

ICMP (3 tentativas), porta do agente (6556), processo do agente em cada host, contêiner em
execução e gateway simulado. Uma falha isolada nunca confirma queda: a decisão exige duas
evidências independentes. Falha da própria ferramenta resulta em "desconhecido" (análise humana),
nunca em "queda confirmada". `--sondas-simuladas` volta ao comportamento anterior.

## Incluir um host novo

Cadastre o host no Checkmk, associe-o ao grupo de contato de **um** cliente, ative as mudanças e
reinicie a automação. Para tratá-lo como firewall, use o label `noc/tipo:firewall`. Para as sondas
independentes, inclua também o host (nome e IP) em `HOSTS`, no `lab.py`.

## Limites

- A ponte (`automacao.py`) bloqueia conexões para fora deste computador, exceto com a Meta durante
  um envio. O pacote `noc_automation` segue sem acesso à rede.
- Os telefones dos clientes são fictícios (DDD 00) e nunca são usados como destino.
- Máquina física (`estacao-fisica`): não está ligada ao laboratório; não há agente instalado.

Interface: <http://localhost:8080/noc/> (somente neste computador), usuário `cmkadmin`, senha em
`infra/local/.env`. Banco: `data/laboratorio/<ambiente>/noc.db`. Log:
`logs/laboratorio/<ambiente>/laboratorio.log`. Não versione `.env` nem `whatsapp.env`.
