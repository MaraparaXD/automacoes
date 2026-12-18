# Laboratório local: Checkmk 2.5 + NOC Automation

Checkmk 2.5.0p24 Community em Docker, com hosts fictícios monitorados pelo agente oficial via TLS.
A automação observa esse Checkmk e simula o atendimento. Por padrão nada é enviado; com
`--whatsapp`, as mensagens saem de verdade, **sempre para o seu número de teste**.

| Cliente (grupo de contato) | Hosts |
|---|---|
| `cliente01` | `cliente01-fw01` (firewall), `cliente01-srv01` e `cliente01-srv02` (atrás do firewall) |
| `cliente02` | `cliente02-srv01` |
| `cliente03` | `cliente03-srv01` |
| `cliente04` | `cliente04-srv01` |

O `srv-demo-01` não tem cliente e por isso a automação o ignora.

## Como simular

Com o Docker Desktop ligado, a partir da pasta do projeto:

1. **Ligar o laboratório:** `.venv\Scripts\python infra\local\lab.py subir`
2. **Janela 1, automação** (`Ctrl+C` encerra): `.venv\Scripts\python infra\local\automacao.py`
3. **Janela 2, quedas:**

| Comando | O que deve acontecer |
|---|---|
| `.venv\Scripts\python infra\local\lab.py derrubar cliente02` | Mensagem ao cliente após 2 minutos; alerta de ticket 5 minutos depois |
| `.venv\Scripts\python infra\local\lab.py recuperar cliente02` | "Host voltou a comunicar" após 1 minuto estável |
| `.venv\Scripts\python infra\local\lab.py derrubar cliente01` | **Uma** mensagem, apontando o firewall como causa dos 3 hosts |
| Derrubar o `cliente03` e reconhecer o problema na tela do Checkmk (*Acknowledge problems*) antes de 2 minutos | Nenhuma mensagem ao cliente; comentário no IND e aviso ao NOC N1 |
| Programar manutenção para o `cliente04` no Checkmk e depois derrubá-lo | Nenhuma ação durante a manutenção |

Os prazos são curtos para o teste. Para usar os reais:
`automacao.py --minutos 15 --ticket-minutos 300`.

Derrubar o mesmo host várias vezes seguidas faz o Checkmk marcá-lo como *flapping*. Enquanto isso
durar, a automação não contata o cliente nem avisa que o host voltou. Alterne os clientes ou aguarde.

Outros comandos do `lab.py`: `situacao`, `parar` (preserva os dados) e `apagar` (**remove também
os usuários e grupos criados no Checkmk**).

## Envio real pelo WhatsApp (número de teste)

Usa a API oficial da Meta. Todas as mensagens, dos quatro clientes e os alertas do NOC N1, vão para
um único número: o seu. A primeira linha diz para quem seriam.

1. Em <https://developers.facebook.com/apps>, crie um app com o caso de uso de WhatsApp.
2. Na tela **API Setup**, gere o token e cadastre o seu WhatsApp como destinatário (**To**).
3. Rode `.venv\Scripts\python infra\local\configurar_whatsapp.py` e informe o **Phone number ID**,
   o seu número e o token.
4. Responda "oi" à mensagem de teste. Isso libera texto livre por 24 horas.
5. Rode `.venv\Scripts\python infra\local\automacao.py --whatsapp`.

- O token da tela API Setup vence rápido. Para não trocá-lo sempre, crie um usuário do sistema e
  gere um token permanente (passo 5 do guia da Meta).
- A Meta responde "aceita", não "entregue". Fora da janela de 24 horas, ela aceita o texto livre e
  não o entrega. Para contatar clientes de verdade serão necessários **modelos aprovados**.
- Modelos, grupos e confirmação de entrega (webhook) ainda não estão implementados.

Documentação: <https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started>

## Comentários no Checkmk (IND)

Com `--comentar`, os comentários da automação são gravados no host, no Checkmk do laboratório. Com ou
sem a opção, a automação lê os comentários existentes: se um analista escrever, durante a queda, algo
como "Contato feito via WhatsApp", ela não contata o cliente e avisa o N1. A tag "Contato para o Zap"
continua simulada.

## Incluir um host novo

Cadastre o host no Checkmk, associe-o ao grupo de contato de **um** cliente, ative as mudanças e
reinicie a automação. Para tratá-lo como firewall, use o label `noc/tipo:firewall`.

## Limites

- A ponte (`automacao.py`) bloqueia conexões para fora deste computador, exceto com a Meta durante
  um envio. Ela não faz parte do pacote `noc_automation`, que segue sem acesso à rede.
- Os testes de ping e agente repetem o estado informado pelo Checkmk. Na integração real, eles
  precisam ser independentes.
- Os telefones dos clientes são fictícios (DDD 00) e nunca são usados como destino.

Interface: <http://localhost:8080/noc/>, usuário `cmkadmin`, senha em `infra/local/.env`. O
token do WhatsApp fica em `infra/local/whatsapp.env` (não versione nenhum dos dois). Banco da automação: `data/laboratorio/`. Log: `logs/laboratorio.log`.
