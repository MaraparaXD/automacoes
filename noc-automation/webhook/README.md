# Webhook da WhatsApp Cloud API

Serviço independente (FastAPI + Uvicorn) que recebe os eventos da Meta (entregue, lido, falha,
resposta do destinatário), autentica e **guarda** em uma fila durável (SQLite). Não envia
mensagens e não conhece a regra de negócio. A automação consome a fila e aplica os eventos
(`services/delivery.py`), inclusive os que chegaram com o computador desligado.

```
Meta ──HTTPS──> Nginx ──> 127.0.0.1:8081  /webhook/prod   (público: GET verificação, POST eventos)
                          127.0.0.1:8082  /internal/*     (privado: só por túnel SSH, com token)
computador local ──ssh -L 18082:127.0.0.1:8082──> consumidor ──> banco da automação (dedupe)
```

## O que o serviço garante

- `GET /webhook/prod`: `hub.mode=subscribe`, `hub.verify_token` (comparação em tempo constante) e
  devolve `hub.challenge` (validado). A query string nunca é registrada.
- `POST /webhook/prod`: limite de tamanho (413), **`X-Hub-Signature-256` = HMAC-SHA256 do corpo
  original** com o App Secret, em tempo constante, **antes** de interpretar qualquer coisa
  (403 se inválida); payload validado; conta (WABA) e Phone Number ID conferidos (outros são
  ignorados); resposta rápida após gravar de forma durável (`synchronous=FULL`).
- Deduplicação por `event_id` (`st:<wamid>:<estágio>`, `in:<id>`); repetir é inofensivo.
- Eventos fora de ordem e a ordem de aplicação são tratados na automação (estágio só avança).
- Não são guardados texto de mensagens nem telefones (o remetente vira hash SHA-256).
- API interna: `Authorization: Bearer <WEBHOOK_INTERNAL_TOKEN>`; porta separada; sem `/docs`.
- Escuta **somente em loopback**; recusa `--host` diferente.

## Configuração (variáveis, em arquivo `0640` fora do repositório)

`WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`,
`WHATSAPP_BUSINESS_ACCOUNT_ID` (opcional, mas recomendado), `WEBHOOK_INTERNAL_TOKEN`,
`WEBHOOK_PATH` (padrão `/webhook/prod`), `WEBHOOK_DB`, `WEBHOOK_MAX_BODY_BYTES`.

## Executar localmente

`scripts\noc.ps1 webhook-local` (gera o token interno uma vez e sobe as duas portas) e, em outra
janela, `scripts\noc.ps1 consumidor`. Para a Meta alcançar o serviço é preciso uma URL pública
HTTPS (VPS ou túnel); sem ela os eventos reais não chegam.

## Implantação na VPS (**não executada**; aguarda autorização)

Arquivos prontos: [`deploy/noc-webhook.service`](deploy/noc-webhook.service) (usuário dedicado,
`MemoryMax=256M`, `CPUQuota=50%`, endurecimento, restart controlado) e
[`deploy/nginx-webhook.conf`](deploy/nginx-webhook.conf) (rota única, log sem query string).

1. **Backup** do que será alterado: `cp -a /etc/nginx /root/backup-nginx-$(date +%F)`.
2. `useradd --system --home /var/lib/noc-webhook --shell /usr/sbin/nologin noc-webhook`;
   código em `/opt/noc-webhook/{src,.venv}`; `pip install fastapi uvicorn`.
3. `/etc/noc-webhook/webhook.env` (`install -m 0640 -o root -g noc-webhook`).
4. Unidade systemd: `daemon-reload`, `enable --now noc-webhook`; conferir `curl -s
   http://127.0.0.1:8082/healthz`.
5. Nginx: incluir o trecho **dentro** do `server` existente de `exemplo.com.br` (sem tocar nas outras
   rotas), `nginx -t` e só então `systemctl reload nginx`. Nunca `restart`.
6. No painel da Meta (WhatsApp › Configuração › Webhook): URL `https://exemplo.com.br/webhook/prod`,
   o Verify Token do arquivo de segredos, assinar o campo **messages**; conferir que o app está
   assinado na WABA (`GET /{WABA}/subscribed_apps`).

**Rollback:** `systemctl disable --now noc-webhook`; remover o `location` e `nginx -t && systemctl
reload nginx` (ou restaurar o backup); remover a unidade e `/opt/noc-webhook`. As demais
aplicações não são tocadas em nenhum passo.
