# Regras de negócio

## Fluxo operacional

```mermaid
flowchart TD
    A[Ciclo a cada 60 s] --> B{Host DOWN em estado HARD?}
    B -- não --> Z[Nenhuma ação]
    B -- sim --> C[Abrir ou atualizar ocorrência]
    C --> D{Dados confiáveis, sem manutenção,<br/>flapping ou atendimento manual?}
    D -- não --> E[SUPPRESSED<br/>reavaliar a cada ciclo]
    D -- sim --> F{15 min contínuos?}
    F -- não --> G[WAITING_THRESHOLD]
    F -- sim --> H{Já houve contato<br/>nesta queda?}
    H -- sim --> E
    H -- não --> I[VALIDATING]
    I --> J{Resultado}
    J -- agente ou serviço responde --> K[VALIDATION_FAILED<br/>nova tentativa]
    K -- 3 tentativas --> L[MANUAL_REVIEW]
    J -- inconclusivo ou causa incerta --> L
    J -- confirmado --> M[CONTACT_PENDING]
    J -- causa compartilhada --> N[Agrupar por cliente e causa] --> M
    M --> O{Contato permitido?}
    O -- sem cadastro ou autorização --> L
    O -- fora do horário --> M
    O -- sim --> P[Uma mensagem simulada]
    P -- falha --> Q[CONTACT_FAILED<br/>nova tentativa] --> I
    Q -- 3 tentativas --> L
    P -- sucesso --> R[CONTACTED<br/>comentário e tag no IND]
    R --> S[MONITORING]
    S --> T{DOWN 5 h após o contato?}
    T -- sim --> U[FOLLOWUP_REQUIRED<br/>alerta e sugestão de chamado]
    U --> V[FOLLOWUP_NOTIFIED<br/>o analista abre o ticket]
    S & V & L & E & G --> W{UP por 2 min?}
    W -- sim --> X[RECOVERED<br/>comentário, tag anterior] --> Y[CLOSED]
```

A normalização pode ocorrer em qualquer estado ativo. Transições fora da tabela em
`domain/state_machine.py` geram erro.

## Quando o cliente é contatado

Todas as condições precisam ser verdadeiras:

- Estado DOWN confirmado (HARD) e pelo menos 15 minutos contínuos de queda.
- Dados com até 5 minutos e site de monitoramento respondendo.
- Sem manutenção programada, flapping ou atendimento manual.
- Sem contato anterior na mesma queda, seja da automação ou de um analista.
- Queda confirmada pela validação, ou causa compartilhada identificada com certeza.
- Cliente com contato cadastrado, autorização e horário permitido.

Se o host voltar por menos de 2 minutos, a ocorrência continua a mesma, mas os 15 minutos
recomeçam. Se o IND não responder, o contato é suspenso: não há como saber se um analista já agiu.

**Contato anterior** é reconhecido por um comentário que mencione contato por WhatsApp ou Zap após o
início da queda, ou pela tag `Contato para o Zap`. Uma tag comprovadamente anterior à queda é
ignorada; sem data de alteração, ela bloqueia o contato.

## Como a queda é validada

| Evidência | Resultado |
| --- | --- |
| Agente ou serviço responde | Queda não confirmada; nova validação em 5 minutos, até 3 vezes |
| Gateway, VPN ou host pai fora | Causa compartilhada |
| Estado da VPN ou do gateway desconhecido | Análise humana |
| Ping responde, mas o host consta como DOWN | Análise humana |
| Duas falhas independentes (ping, agente, serviços) | Queda confirmada |
| Apenas o ping falha | Análise humana |

Para firewalls, o teste do gateway conta como evidência, pois eles não têm agente.

## Como as quedas são agrupadas

A busca da causa segue esta ordem, sempre dentro de um único cliente:

1. **Gateway ou firewall indisponível.** Tem prioridade sobre a VPN, que termina nele.
2. **VPN indisponível.**
3. **Host pai indisponível.** Com pais redundantes, só conta se todos estiverem fora.
4. **Três ou mais quedas em 10 minutos, sem causa encontrada.** Causa incerta: análise humana, com
   sugestão de mensagem consolidada que não é enviada.

Consequências:

- Uma única mensagem cita todos os equipamentos afetados, inclusive os que ainda não completaram 15
  minutos. Quem se tornar elegível depois é vinculado ao mesmo contato.
- Cada host recebe seu próprio comentário e sua própria tag no IND.
- Se o equipamento que causou a queda está em manutenção ou atendimento manual, os dependentes
  também não geram contato.
- Se o host pai pertence a outro cliente, o caso vai para análise humana sem citar esse cliente.
- Encerrada a causa, uma nova queda gera novo grupo e novo contato.

## Site de monitoramento indisponível

Após 5 minutos sem resposta, a equipe recebe um único alerta interno. Os hosts desse site não geram
contato nem são considerados normalizados. O servidor de monitoramento, se for um host monitorado
por outro site, segue o fluxo normal.

## Acompanhamento

- O prazo de 5 horas conta do envio da mensagem.
- O alerta é único por contato e lista só os hosts ainda indisponíveis. Inclui a sugestão de
  descrição do chamado.
- Se no vencimento o estado não puder ser confirmado, ou se o host estiver em manutenção, o alerta
  aguarda.
- Um host vinculado ao contato depois que o alerta já saiu ganha prazo próprio de 5 horas.
- A aplicação nunca abre tickets.

## Ação de outro analista

Quando um analista já atua na queda (contato registrado, atendimento manual no IND ou
acknowledgment no Checkmk), a automação não envia mensagem nem emite o alerta de 5 horas. Ao atingir
os 15 minutos, ela registra um comentário no IND e avisa o NOC N1, uma única vez por ocorrência.

## Normalização

- Exige UP por 2 minutos, com dados atualizados e sem flapping.
- A hora registrada é a do retorno, não a da confirmação.
- Alertas pendentes são cancelados e o histórico é preservado.
- O comentário de normalização só é gerado para quedas com contato registrado.
- O cliente contatado recebe "Host voltou a comunicar". Em um contato consolidado, o aviso sai uma
  única vez, quando todos os hosts citados normalizarem, e respeita o horário permitido.
- A tag anterior só é restaurada se a atual ainda for `Contato para o Zap`.

## Análise humana

A automação não contata mais o cliente nesse caso. O analista decide:

- `incidents release`: reinicia as validações, com as mesmas regras.
- `incidents close`: encerra. A mesma queda não é reaberta; uma nova queda gera outra ocorrência.

## Decisões da operação (18/12/2026)

1. **Ação de outro analista:** comentar no IND e avisar o NOC N1.
2. **Quedas simultâneas:** a partir de três sem causa comum, análise humana, para não enviar várias
   mensagens ao cliente (`CORRELATION_MIN_HOSTS=3`).
3. **Normalização:** avisar o cliente com "Host voltou a comunicar".

Ainda a confirmar: hosts UNREACHABLE são tratados como indisponíveis, mas nunca confirmados
isoladamente.
