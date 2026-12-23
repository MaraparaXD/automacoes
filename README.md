# Automações

Coleção de automações que desenvolvo para eliminar trabalho manual e repetitivo:
monitoramento, infraestrutura, deploy, atendimento e o que mais valer a pena
automatizar.

Cada pasta é um projeto independente, com README, dependências e instruções de
uso próprias.

## Projetos

| Projeto | Área | O que faz | Stack |
|---|---|---|---|
| [`noc-automation`](./noc-automation) | Monitoramento | Detecta hosts em queda no Checkmk, valida a causa, avisa o cliente pelo WhatsApp e acompanha até a normalização | Python, SQLAlchemy, Pydantic, FastAPI, API REST do Checkmk, WhatsApp Cloud API, Docker, Ansible, pytest |
| [`checkmk-pipeline`](./checkmk-pipeline) | CI/CD | Atualiza a versão de sites Checkmk em Docker Compose para centenas de clientes, com backup, health check e rollback automático | Python, Docker Compose, GitLab CI, Ansible/AWX, API REST do Checkmk, LDAP |

### noc-automation

Projeto meu (versão 0.3), feito para deixar o meu trabalho no NOC mais fácil e, no futuro, dispensá-lo
do trabalho repetitivo.

**Problema:** quando um host cai, alguém precisa perceber, descobrir se a causa
é o próprio host, um firewall ou uma VPN, avisar o cliente, registrar tudo e
lembrar de acompanhar o caso.

**Solução:**

- Valida a queda de forma independente (ping, agente, serviços, hosts pai) antes de agir e reúne em
  um só aviso os hosts afetados pela mesma causa.
- Avisa o cliente pelo WhatsApp só quando a entrega é confirmada pelo webhook da Meta, sem nunca
  repetir um envio.
- Reconhece a queda no Checkmk, grava tag e comentários (inclusive a resposta do cliente) e chama o
  NOC N1 se a queda se prolonga.
- O pacote opera somente em simulação. Um laboratório local em Docker permite testar com um
  Checkmk de verdade.
- **Próximos passos:** IA para entender as respostas dos clientes e redigir as mensagens, rumo a
  uma operação totalmente automática. Como testar, limitações e roadmap no
  [README do projeto](./noc-automation).

```bash
cd noc-automation
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -m noc_automation simulate --scenario host-down
```

### checkmk-pipeline

Versão generalizada de uma automação que desenvolvi em ambiente profissional.
Nomes de empresa, domínios internos e identificadores de clientes foram
removidos ou trocados por exemplos genéricos.

**Problema:** atualizar manualmente, um por um, centenas de sites Checkmk, cada
um isolado em seu próprio host, é lento e arriscado.

**Solução:**

- **Atualização segura por site:** backup, troca de versão, health check e
  rollback se algo falhar.
- **Execução em escala:** um site piloto primeiro, depois lotes paralelos com
  tamanho e paralelismo configuráveis.
- **Duas formas de disparar:** job por site no GitLab CI ou via AWX/Ansible.
- **Inventário automático** a partir do AWX ou do Checkmk Master.

```bash
cd checkmk-pipeline
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp inventory.example.yaml inventory.yaml
python3 -m checkmk_pipeline.orchestrator --versao 2.5.0p9 --simulacao
```

## Padrões do repositório

- **Um projeto por pasta**, sem dependência entre eles.
- **Modo simulação:** dá para ver o que seria feito antes de mexer em algo real.
- **Nenhum segredo no código:** senhas e tokens ficam em variáveis de ambiente ou
  arquivos ignorados pelo Git. O repositório traz só arquivos de exemplo.
- **Dados fictícios** em exemplos, testes e documentação.

Para incluir uma automação, crie uma pasta com README próprio e acrescente uma
linha na tabela de projetos.

## Autor

**Tiago Marapara Leão**, Sistemas de Informação (UFOPA)
[LinkedIn](https://www.linkedin.com/in/tiagomaraparaleao) · [GitHub](https://github.com/MaraparaXD)
