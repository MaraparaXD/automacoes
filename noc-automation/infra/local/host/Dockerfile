FROM debian:13-slim
# O pacote do agente é extraído do próprio site Checkmk pelo lab.py.
COPY .build/agent.deb /tmp/agent.deb
# Sem systemd, o pacote não cria o usuário nem instala o controlador: feito aqui.
RUN apt-get update \
    && apt-get install -y --no-install-recommends socat iproute2 procps /tmp/agent.deb \
    && useradd --system --home-dir /var/lib/cmk-agent --shell /usr/sbin/nologin cmk-agent \
    && gunzip -c /var/lib/cmk-agent/cmk-agent-ctl.gz > /usr/bin/cmk-agent-ctl \
    && chmod 755 /usr/bin/cmk-agent-ctl \
    && rm -rf /var/lib/apt/lists/* /tmp/agent.deb
COPY host/entrypoint.sh /entrypoint.sh
CMD ["sh", "/entrypoint.sh"]
