"""Identifica causas compartilhadas, sempre dentro de um único cliente."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

from noc_automation.config import Settings
from noc_automation.db.models import Client, Host
from noc_automation.domain.enums import CauseType, CheckStatus, HostState, HostType
from noc_automation.domain.models import Cause, HostKey, HostSnapshot, ProbeResult
from noc_automation.providers.base import ProbeProvider
from noc_automation.services.context import CycleContext


class CachedProbes:
    """Executa cada teste no máximo uma vez por ciclo; exceções viram UNKNOWN."""

    def __init__(self, provider: ProbeProvider) -> None:
        self._provider = provider
        self._cache: dict[tuple, ProbeResult] = {}

    def _run(self, key: tuple, probe: Callable[[], ProbeResult]) -> ProbeResult:
        if key not in self._cache:
            try:
                self._cache[key] = probe()
            except Exception as exc:
                self._cache[key] = ProbeResult(CheckStatus.UNKNOWN, f"erro no teste: {exc}")
        return self._cache[key]

    def icmp(self, host: Host) -> ProbeResult:
        return self._run(("icmp", host.key), lambda: self._provider.icmp(host.key))

    def agent(self, host: Host) -> ProbeResult:
        if not host.has_agent:
            return ProbeResult(CheckStatus.NOT_APPLICABLE, "host sem agente Checkmk")
        return self._run(("agent", host.key), lambda: self._provider.agent(host.key))

    def services(self, host: Host) -> ProbeResult:
        if not host.services:
            return ProbeResult(CheckStatus.NOT_APPLICABLE, "nenhum serviço cadastrado")
        return self._run(
            ("services", host.key), lambda: self._provider.services(host.key, host.services)
        )

    def vpn(self, client: Client) -> ProbeResult:
        if not client.has_vpn:
            return ProbeResult(CheckStatus.NOT_APPLICABLE, "cliente sem VPN cadastrada")
        return self._run(("vpn", client.code), lambda: self._provider.vpn(client.code))

    def gateway(self, client: Client) -> ProbeResult:
        return self._run(("gateway", client.code), lambda: self._provider.gateway(client.code))


class Correlator:
    def __init__(self, ctx: CycleContext, probes: CachedProbes, settings: Settings) -> None:
        self.ctx, self.probes = ctx, probes
        self.min_hosts = settings.correlation_min_hosts
        self.window = timedelta(minutes=settings.correlation_window_minutes)

    def root_ancestor(self, key: HostKey) -> HostKey | None:
        """Ancestral indisponível mais alto na topologia.

        Com pais redundantes, só há bloqueio quando TODOS estão indisponíveis.
        """
        current, visited = key, {key}
        while True:
            snap = self.ctx.snapshots.get(current)
            parents = [HostKey(current.site, name) for name in (snap.parents if snap else ())]
            known = [self.ctx.snapshots[p] for p in parents if p in self.ctx.snapshots]
            if not known or not all(p.is_out for p in known):
                break
            # Prefere um pai DOWN: UNREACHABLE é consequência, não causa.
            best = min(known, key=lambda p: (p.state is not HostState.DOWN, p.key))
            if best.key in visited:  # ciclo na topologia cadastrada
                break
            visited.add(best.key)
            current = best.key
        return None if current == key else current

    def shared_cause(self, host: Host, snap: HostSnapshot) -> Cause | None:
        """Causa externa ao host, da mais abrangente para a mais específica."""
        client = host.client
        if client is None:
            return None
        is_gateway = host.host_type is HostType.FIREWALL
        gateway_down = self.probes.gateway(client).status is CheckStatus.FAIL
        if gateway_down and not is_gateway:
            return self._gateway_cause(client)
        own_gateway_down = is_gateway and gateway_down
        if self.probes.vpn(client).status is CheckStatus.FAIL and not own_gateway_down:
            return Cause(CauseType.VPN, f"VPN de {client.name}")
        root = self.root_ancestor(snap.key)
        if root is not None:
            root_host = self.ctx.hosts.get(root)
            if root_host is None or root_host.client_id != client.id:
                return Cause(
                    CauseType.EXTERNAL_PARENT,
                    "dependência em infraestrutura que não pertence ao cliente",
                    certain=False,
                )
            if root_host.host_type is HostType.FIREWALL:
                return Cause(CauseType.GATEWAY, f"firewall {root.name}", root)
            return Cause(CauseType.PARENT, f"equipamento {root.name}", root)
        if not own_gateway_down and len(self.simultaneous(host, snap)) >= self.min_hosts:
            return Cause(
                CauseType.MASS_OUTAGE, "quedas simultâneas sem causa identificada", certain=False
            )
        return None

    def _gateway_cause(self, client: Client) -> Cause:
        firewalls = [
            h.key
            for h in self.ctx.hosts.values()
            if h.client_id == client.id and h.host_type is HostType.FIREWALL
        ]
        down = sorted(
            k for k in firewalls if (s := self.ctx.snapshots.get(k)) is not None and s.is_out
        )
        if down:
            return Cause(CauseType.GATEWAY, f"firewall {down[0].name}", down[0])
        if firewalls:
            return Cause(
                CauseType.GATEWAY,
                "gateway não responde, mas o firewall não consta como DOWN no monitoramento",
                certain=False,
            )
        return Cause(CauseType.GATEWAY, f"gateway de {client.name}")

    def simultaneous(self, host: Host, snap: HostSnapshot) -> list[HostKey]:
        """Quedas próximas no tempo, do mesmo cliente e sem outra explicação."""
        found = []
        for key, other in self.ctx.snapshots.items():
            record = self.ctx.hosts.get(key)
            if (
                record is not None
                and record.client_id == host.client_id
                and other.is_out
                and other.down_since is not None
                and snap.down_since is not None
                and abs(other.down_since - snap.down_since) <= self.window
                and other.downtime is None
                and other.acknowledgement is None
                and self.ctx.is_reliable(other)
                and self.root_ancestor(key) is None
            ):
                found.append(key)
        return sorted(found)
