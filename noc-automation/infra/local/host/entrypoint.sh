#!/bin/sh
# Sem systemd no container, o socat faz o papel de check-mk-agent.socket.
set -e
rm -f /run/check-mk-agent.socket
socat UNIX-LISTEN:/run/check-mk-agent.socket,fork,mode=0666 EXEC:/usr/bin/check_mk_agent &
chown -R cmk-agent: /var/lib/cmk-agent
exec setpriv --reuid=cmk-agent --regid=cmk-agent --init-groups cmk-agent-ctl daemon
