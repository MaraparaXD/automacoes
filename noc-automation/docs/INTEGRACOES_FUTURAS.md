# Integrações futuras

Nenhum adaptador real existe no pacote. O laboratório (`infra/local`) já lê um Checkmk local, grava
comentários nele e envia WhatsApp a um número de teste. Este guia descreve o que implementar para
produção e o que precisa ser confirmado antes. Nada aqui foi testado contra o ambiente da empresa.

## Passos comuns

1. Implementar a interface correspondente de `providers/base.py`.
2. Escrever testes com respostas gravadas e sem dados reais de clientes.
3. Incluir o provedor na fábrica (`build_engine`, em `app.py`).
4. Revisar `safety.py`. Liberar leitura e escrita separadamente e manter o bloqueio de rede para
   tudo que não for um destino autorizado.
5. Operar primeiro com leitura real e escrita simulada, comparando as decisões com as dos analistas.
6. Só então habilitar escritas, uma integração e um cliente por vez.

Na etapa 5, a tag do IND não será alterada de fato. A restauração da tag aparecerá como cancelada
por alteração manual; isso é esperado.

## Checkmk 2.5 (`MonitoringProvider`)

Livestatus é o candidato natural para a leitura periódica, pois uma consulta traz todos os hosts de
um site. A REST API serve para consultas pontuais e, no futuro, para escritas.

Colunas da tabela `hosts` do Livestatus a confirmar na versão instalada:

| Campo de `HostSnapshot` | Colunas candidatas |
| --- | --- |
| `key` | site consultado + `name` |
| `state`, `state_type` | `state`, `state_type`, `hard_state` |
| `state_since` | `last_state_change` |
| `down_since` | derivar de `last_time_up` e `last_state_change` |
| `last_check` | `last_check` |
| `is_flapping` | `is_flapping` |
| `downtime` | `scheduled_downtime_depth`, `downtimes_with_info` |
| `acknowledgement` | `acknowledged`, `comments_with_info` |
| `parents`, `comments`, `tags` | `parents`, `comments_with_info`, `tags` |

Cuidados:

- `down_since` deve indicar a última vez em que o host deixou de estar UP. Usar somente
  `last_state_change` erra quando ele alterna entre DOWN e UNREACHABLE e pode gerar contato
  repetido.
- O valor de `down_since` precisa ser idêntico entre consultas da mesma queda: ele identifica a
  ocorrência.
- Um site sem resposta deve ser devolvido por `fetch_sites` com `alive=False`, não como lista vazia.

A confirmar: lista de sites, forma de acesso (TCP com TLS ou SSH), usuário de automação com permissão
mínima e se os hosts têm pais cadastrados.

## IND (`IndProvider`)

A implementação do IND é desconhecida, por isso ele é tratado como um sistema independente.
A confirmar:

- Existe API? Com qual autenticação e quais limites? Ou o IND é uma visão do próprio Checkmk?
- Como um comentário e uma tag são representados e gravados?
- Há data da última alteração da tag? Sem ela, a tag `Contato para o Zap` sempre bloqueia o contato.
- Como se identifica um atendimento manual em andamento?
- É possível enviar uma referência única por escrita? Sem isso, o adaptador deve procurar o
  comentário antes de repetir a gravação.

## Testes ativos (`ProbeProvider`)

A confirmar: de onde os testes podem partir, quais portas são permitidas e como consultar o estado
da VPN e do gateway de cada cliente. Um teste que não pôde ser executado deve devolver `UNKNOWN`, e
nunca `FAIL`.

## WhatsApp (`WhatsAppProvider`)

A confirmar: fornecedor, suporte a grupos, modelos de mensagem pré-aprovados e consentimento dos
clientes.

- `send` deve lançar `DeliveryError` somente quando a mensagem comprovadamente não saiu. Tempo
  esgotado é resultado desconhecido.
- `lookup` deve consultar pela referência. Se o fornecedor não permitir, devolva `UNKNOWN`: o caso
  vai para análise humana em vez de arriscar uma mensagem repetida.

## Alertas internos (`AlertProvider`)

Hoje os alertas aparecem no log e no banco. Definir o destino real: e-mail, chat da equipe ou painel
existente. A abertura de tickets continua manual.

## Antes da produção

- Substituir o cadastro fictício por uma fonte oficial de clientes, contatos e horários.
- Guardar credenciais fora do `.env`, por exemplo com `LoadCredential=` do systemd.
- Remover `PrivateNetwork=true` da unidade systemd e restringir os destinos permitidos.
- Adotar migrações de banco e definir a retenção de `audit_log`.
- Avaliar PostgreSQL se houver mais de uma instância ou volume elevado.
- Validar com o jurídico o tratamento de dados de contato (LGPD).
