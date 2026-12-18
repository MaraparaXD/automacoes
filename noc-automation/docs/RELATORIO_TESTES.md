# Relatório de testes

Execução de 18/12/2026, versão 0.1.0, após as regras definidas pela operação.

| Ambiente | Python | Resultado |
| --- | --- | --- |
| Windows 11 | 3.13.14 | 360 aprovados, 0 falhas |
| Linux (container `python:3.12-slim`, kernel WSL2) | 3.12.16 | 355 aprovados (execução de 17/12, antes das regras novas) |

Cobertura com ramificações: 96%. Ruff: sem pendências.

## Distribuição

| Arquivo | Testes | Conteúdo |
| --- | --- | --- |
| `test_state_machine.py` | 214 | Todos os pares de transição, válidos e inválidos (casos gerados) |
| `test_engine.py` | 60 | Idempotência, concorrência, correlação, falhas parciais, acompanhamento |
| `test_text_and_config.py` | 39 | Mensagens, horários de contato, configuração, mascaramento de logs |
| `test_scenarios.py` | 23 | Os 22 cenários de ponta a ponta |
| `test_safety.py` | 15 | Travas de simulação e bloqueio de rede |
| `test_cli.py` | 9 | Comandos de terminal |

## Cenários

Todos aprovados. "Mensagens" é o total simulado ao cliente.

| Nº | Cenário | Mensagens | Estado final |
| --- | --- | --- | --- |
| 00 | Ciclo completo (`host-down`) | 2 (contato e normalização) | CLOSED |
| 01 | Indisponível há 5 minutos | 0 | WAITING_THRESHOLD |
| 02 | Indisponível há 15 minutos | 1 | MONITORING |
| 03 | Indisponível há 30 minutos | 1 | MONITORING |
| 04 | Recuperado antes dos 15 minutos | 0 | CLOSED |
| 05 | Manutenção programada | 0 | SUPPRESSED |
| 06 | Atendimento manual | 0 | SUPPRESSED; comentário no IND e aviso ao N1 |
| 07 | Contato anterior | 0 | SUPPRESSED; comentário no IND e aviso ao N1 |
| 08 | Ping falha, agente responde | 0 | MANUAL_REVIEW |
| 09 | VPN indisponível, 20 hosts | 2 (uma por cliente) | MONITORING |
| 10 | Firewall indisponível, 5 hosts | 1 | MONITORING |
| 11 | Servidor de monitoramento indisponível | 1 | MONITORING; hosts do site em SUPPRESSED |
| 12 | Cliente sem contato cadastrado | 0 | MANUAL_REVIEW |
| 13 | Falha no envio do WhatsApp | 0 | MANUAL_REVIEW, após 3 tentativas |
| 14 | Cinco horas após o contato | 1 | FOLLOWUP_NOTIFIED, com um alerta |
| 15 | Normalização após contato | 2 (contato e normalização) | CLOSED |
| 16 | Reinício durante a ocorrência | 1 | FOLLOWUP_NOTIFIED |
| 17 | Flapping | 0 | SUPPRESSED |
| 18 | Nova queda após normalização | 3 (dois contatos e uma normalização) | CLOSED e MONITORING |
| 19 | Dados desatualizados | 0 | SUPPRESSED |
| 20 | Falha ao registrar comentário | 1 | MONITORING |
| 21 | Quedas simultâneas sem causa (adicional) | 0 | MANUAL_REVIEW |

## Verificações adicionais

Feitas manualmente, fora da suíte automatizada:

- **Detecção de defeitos.** 14 erros foram introduzidos de propósito em regras críticas, um por vez.
  Todos foram detectados pelos testes.
- **Processos concorrentes.** Seis `run-once` simultâneos em um banco novo, no Linux: nenhuma falha e
  nenhuma ocorrência duplicada.
- **Queda e reinício.** Serviço encerrado com `kill -9` após um contato e reiniciado: nenhuma nova
  mensagem. SIGTERM encerra com código 0.
- **Configuração insegura.** `DRY_RUN=false` impede o início, com código 2.
- **Unidade systemd.** Sintaxe verificada com `systemd-analyze verify`.

## O que não foi testado

- Integração com Checkmk, IND ou WhatsApp reais.
- Instalação e execução contínua sob systemd.
- Carga com centenas ou milhares de hosts.
- Operação por vários dias seguidos.

## Como reproduzir

```bash
pytest --cov=noc_automation --cov-branch
python -m noc_automation simulate
```
