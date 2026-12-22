"""Provedores simulados. Só leem e alteram o mundo fictício em memória."""

from __future__ import annotations

from collections.abc import Sequence

from noc_automation.domain.enums import CheckStatus
from noc_automation.domain.models import (
    Comment,
    HostKey,
    HostSnapshot,
    IndHostInfo,
    ProbeResult,
    SiteStatus,
)
from noc_automation.providers.base import (
    AlertProvider,
    DeliveryStatus,
    IndProvider,
    MonitoringProvider,
    ProbeProvider,
    ProviderError,
    RetryableDeliveryError,
    WhatsAppProvider,
)
from noc_automation.simulation.world import SentMessage, SimulatedCrash, SimulatedWorld


class _MockProvider:
    simulated = True

    def __init__(self, world: SimulatedWorld) -> None:
        self.world = world


class MockMonitoringProvider(_MockProvider, MonitoringProvider):
    def fetch_sites(self) -> Sequence[SiteStatus]:
        self.world.advance()
        return [
            SiteStatus(s.name, alive=s.name not in self.world.sites_down)
            for s in self.world.inventory.sites
        ]

    def fetch_hosts(self) -> Sequence[HostSnapshot]:
        self.world.advance()
        now = self.world.clock.now()
        return [
            HostSnapshot(
                key=key,
                state=host.state,
                state_type=host.state_type,
                state_since=host.state_since,
                last_check=host.frozen_at or now,
                down_since=host.down_since,
                is_flapping=host.flapping,
                downtime=host.downtime,
                acknowledgement=host.acknowledgement,
                parents=tuple(host.entry.parents),
            )
            for key, host in self.world.hosts.items()
        ]


class MockIndProvider(_MockProvider, IndProvider):
    AUTHOR = "noc-automation"

    def get_host_info(self, key: HostKey) -> IndHostInfo:
        ind = self.world.ind[key]
        return IndHostInfo(
            tag=ind.tag,
            tag_changed_at=ind.tag_changed_at,
            comments=tuple(ind.comments),
            manual_attendance=ind.manual_attendance,
        )

    def add_comment(self, reference: str, key: HostKey, text: str) -> None:
        if self.world.ind_comment_failures > 0:
            self.world.ind_comment_failures -= 1
            raise ProviderError("IND simulado recusou o comentário")
        ind = self.world.ind[key]
        if reference in ind.references:
            return
        ind.references.add(reference)
        ind.comments.append(Comment(self.AUTHOR, text, self.world.clock.now()))
        self.world.save()

    def update_tag(self, reference: str, key: HostKey, tag: str) -> None:
        ind = self.world.ind[key]
        ind.references.add(reference)
        ind.tag = tag or None
        ind.tag_changed_at = self.world.clock.now()
        self.world.save()


class MockProbeProvider(_MockProvider, ProbeProvider):
    def _host(self, key: HostKey, probe: str, ok: str, fail: str) -> ProbeResult:
        status = self.world.probe_host(key, probe)
        text = {CheckStatus.OK: ok, CheckStatus.FAIL: fail}.get(status, "sem resultado")
        return ProbeResult(status, text)

    def icmp(self, key: HostKey) -> ProbeResult:
        return self._host(key, "icmp", "responde a ping", "não responde a ping")

    def agent(self, key: HostKey) -> ProbeResult:
        return self._host(key, "agent", "agente respondendo", "agente sem resposta")

    def services(self, key: HostKey, services: Sequence[str]) -> ProbeResult:
        names = ", ".join(services)
        return self._host(key, "services", f"respondendo: {names}", f"sem resposta: {names}")

    def vpn(self, client_code: str) -> ProbeResult:
        status = self.world.probe_vpn(client_code)
        return ProbeResult(
            status, "VPN disponível" if status is CheckStatus.OK else "VPN sem resposta"
        )

    def gateway(self, client_code: str) -> ProbeResult:
        status = self.world.probe_gateway(client_code)
        return ProbeResult(
            status, "gateway disponível" if status is CheckStatus.OK else "gateway sem resposta"
        )


def _lookup(messages: list[SentMessage], reference: str) -> DeliveryStatus:
    found = any(m.reference == reference for m in messages)
    return DeliveryStatus.DELIVERED if found else DeliveryStatus.NOT_FOUND


class MockWhatsAppProvider(_MockProvider, WhatsAppProvider):
    """Guarda a mensagem em memória. Nunca envia nada."""

    def send(self, reference: str, recipient: str, body: str) -> None:
        if self.world.whatsapp_failures > 0:
            self.world.whatsapp_failures -= 1
            raise RetryableDeliveryError("provedor de WhatsApp simulado indisponível")
        self.world.whatsapp_sent.append(
            SentMessage(reference, recipient, body, self.world.clock.now())
        )
        self.world.save()
        if self.world.crash_after_next_send:
            self.world.crash_after_next_send = False
            raise SimulatedCrash

    def lookup(self, reference: str) -> DeliveryStatus:
        return _lookup(self.world.whatsapp_sent, reference)


class MockAlertProvider(_MockProvider, AlertProvider):
    """O alerta aparece no log da aplicação e fica gravado no banco."""

    def send(self, reference: str, recipient: str, body: str) -> None:
        self.world.alerts_sent.append(
            SentMessage(reference, recipient, body, self.world.clock.now())
        )
        self.world.save()

    def lookup(self, reference: str) -> DeliveryStatus:
        return _lookup(self.world.alerts_sent, reference)
