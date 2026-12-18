# Arquitetura

## Visão geral

```mermaid
flowchart LR
    CLI[cli.py] --> APP[app.py]
    APP --> ENG[engine.py<br/>ciclo]
    ENG --> TRI[triage<br/>elegibilidade e decisão]
    TRI --> VAL[validation<br/>correlation<br/>gates]
    TRI --> CON[contact<br/>contato e acompanhamento]
    ENG --> REC[recovery<br/>normalização]
    CON --> NOT[notifications]
    CON --> IND[ind_actions]
    REC --> IND
    ENG -.-> IF{{providers/base.py<br/>interfaces}}
    NOT -.-> IF
    IND -.-> IF
    IF -.-> MOCK[providers/mock]
    MOCK --> WORLD[simulation/world.py<br/>mundo fictício]
    ENG --> DB[(SQLite)]
```

As regras de negócio conhecem apenas as interfaces de `providers/base.py`. Trocar um sistema
externo não altera os serviços.

| Módulo | Responsabilidade |
| --- | --- |
| `config.py`, `safety.py` | Configuração e travas de simulação |
| `clock.py` | Relógio real ou virtual; nenhuma regra lê a hora do sistema diretamente |
| `domain/` | Enumerações, dados trocados com provedores e máquina de estados |
| `db/` | Tabelas, conexão e trava de ciclo |
| `providers/` | Interfaces e implementações simuladas |
| `services/` | Regras de negócio |
| `engine.py` | Ordem das etapas de um ciclo |
| `simulation/` | Mundo fictício, cenários e executor |
| `resources/` | Cadastro fictício e textos das mensagens |

## Etapas de um ciclo

1. Obter a trava e consultar sites e hosts.
2. Resolver envios interrompidos em um ciclo anterior.
3. Verificar os sites de monitoramento.
4. Abrir, atualizar ou encerrar ocorrências.
5. Fechar grupos cuja causa terminou.
6. Avaliar elegibilidade, validar, correlacionar e contatar.
7. Emitir alertas de acompanhamento vencidos.
8. Executar ações pendentes do IND e repetir alertas internos que falharam.
9. Liberar a trava e gravar o resumo do ciclo.

Cada host ou grupo é tratado em sua própria transação. Uma falha é registrada e desfeita sem
interromper os demais.

## Banco de dados

| Tabela | Conteúdo |
| --- | --- |
| `clients`, `hosts`, `monitoring_sites` | Cadastro |
| `incidents` | Uma linha por queda de um host |
| `incident_groups` | Quedas de um cliente com a mesma causa |
| `state_history` | Cada mudança de estado, com horário, motivo e autor |
| `validations` | Resultado de cada validador, gravado quando muda |
| `notifications` | Mensagens ao cliente e alertas internos |
| `notification_incidents` | Ocorrências cobertas por cada notificação |
| `interactions` | Registro consolidado do contato de cada host |
| `simulated_actions` | Escritas que seriam feitas no IND |
| `audit_log` | Todas as decisões |
| `cycle_lock` | Trava entre processos e resultado do último ciclo |

Horários são gravados em UTC; um valor sem fuso é recusado. A conversão para `TIMEZONE` ocorre só
na exibição.

## Como a duplicidade é evitada

| Risco | Proteção |
| --- | --- |
| Dois processos no mesmo ciclo | Trava com prazo, obtida em um único `UPDATE` condicional |
| Duas ocorrências para a mesma queda | Restrições únicas: host + início da queda, e uma ativa por host |
| Duas mensagens para a mesma ocorrência | Chave única por notificação e reserva atômica antes do envio |
| Processo morto durante o envio | A notificação fica em `SENDING`; no próximo ciclo, o provedor informa se ela saiu |
| Provedor sem resposta sobre a entrega | Encaminhamento para análise humana, sem reenvio |
| Comentário repetido no IND | Referência única enviada em cada escrita |
| Analista e serviço alterando juntos | Controle de versão da ocorrência |

Se o processo for morto à força, a trava expira em `LOCK_LEASE_SECONDS` (300 segundos por padrão).
Nesse intervalo o serviço reiniciado registra que o ciclo está ocupado e aguarda.

## Travas de simulação

São independentes; nenhuma depende apenas de configuração:

1. `SIMULATION_ONLY` é uma constante no código.
2. Qualquer variável que peça operação real impede a inicialização (código de saída 2).
3. Somente provedores com `simulated = True` são aceitos, na inicialização e antes de cada escrita.
   A exceção é um provedor autorizado por código com `authorize_lab_provider`. Só o laboratório
   (`infra/local`) faz isso, e um teste garante que o pacote nunca a chama.
4. Conexões de rede são bloqueadas no processo inteiro.
5. A fábrica em `app.py` só conhece os provedores simulados.

## Decisões de projeto

- **Laço próprio em vez do APScheduler.** Há uma única tarefa, que não pode se sobrepor. Um laço
  com espera interrompível garante isso e encerra de forma limpa com SIGTERM.
- **HTTPX é opcional** (`pip install '.[integrations]'`). O código atual não o importa, o que
  reforça a garantia de ausência de rede.
- **Journal padrão do SQLite, sem WAL.** O modo WAL falha em discos do Windows montados no WSL.
- **Sem migrações nesta versão.** As tabelas são criadas automaticamente, mas alterações de esquema
  exigirão uma ferramenta como o Alembic antes do uso em produção.
