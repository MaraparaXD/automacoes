"""Mundo fictício observado pelos provedores simulados.

Faz o papel do Checkmk, do IND, do WhatsApp e da rede dos clientes. Sobrevive ao reinício da
aplicação, como aconteceria com os sistemas externos verdadeiros.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from noc_automation.clock import Clock
from noc_automation.domain.enums import CheckStatus, HostState, HostType, StateType
from noc_automation.domain.models import Acknowledgement, Comment, Downtime, HostKey
from noc_automation.inventory import HostEntry, Inventory


class SimulatedCrash(BaseException):
    """Queda do processo. Não herda de Exception para não ser tratada como erro comum."""


@dataclass
class SimHost:
    entry: HostEntry
    state_since: datetime
    state: HostState = HostState.UP
    state_type: StateType = StateType.HARD
    down_since: datetime | None = None
    frozen_at: datetime | None = None  # última verificação, quando os dados param de chegar
    flapping: bool = False
    downtime: Downtime | None = None
    acknowledgement: Acknowledgement | None = None


@dataclass
class SimIndHost:
    tag: str | None = None
    tag_changed_at: datetime | None = None
    comments: list[Comment] = field(default_factory=list)
    references: set[str] = field(default_factory=set)
    manual_attendance: str | None = None


@dataclass(frozen=True)
class SentMessage:
    reference: str
    recipient: str
    body: str
    at: datetime


@dataclass(frozen=True)
class ScriptedEvent:
    """Mudança no mundo aplicada quando o relógio alcança ``at``."""

    at: datetime
    apply: Callable[[SimulatedWorld, datetime], None]


class SimulatedWorld:
    def __init__(
        self, inventory: Inventory, clock: Clock, *, state_file: Path | None = None
    ) -> None:
        self.inventory, self.clock, self.state_file = inventory, clock, state_file
        self.started_at = clock.now()
        self.hosts = {
            h.key: SimHost(h, state_since=self.started_at - timedelta(days=30))
            for h in inventory.hosts
        }
        self.ind = {h.key: SimIndHost(tag=h.tag) for h in inventory.hosts}
        self.sites_down: set[str] = set()
        self.vpn_down: set[str] = set()
        self.probe_overrides: dict[tuple[str, str], CheckStatus] = {}
        self.whatsapp_sent: list[SentMessage] = []
        self.alerts_sent: list[SentMessage] = []
        self.whatsapp_failures = 0
        self.ind_comment_failures = 0
        self.crash_after_next_send = False
        self._script: list[ScriptedEvent] = []
        self._keys_by_name = {h.name: h.key for h in inventory.hosts}

    # --- Roteiro ---------------------------------------------------------------------

    def schedule(self, events: Iterable[ScriptedEvent]) -> None:
        self._script = sorted([*self._script, *events], key=lambda e: e.at)

    def advance(self) -> None:
        """Aplica os eventos vencidos com o horário previsto, não com o da consulta."""
        now = self.clock.now()
        while self._script and self._script[0].at <= now:
            event = self._script.pop(0)
            event.apply(self, event.at)

    # --- Mudanças de estado ----------------------------------------------------------

    def host(self, name: str) -> SimHost:
        return self.hosts[self._keys_by_name[name]]

    def ind_host(self, name: str) -> SimIndHost:
        return self.ind[self._keys_by_name[name]]

    def client_hosts(self, code: str) -> list[str]:
        return [h.name for h in self.inventory.hosts if h.client == code]

    def down(self, *names: str, at: datetime, state: HostState = HostState.DOWN) -> None:
        for name in names:
            host = self.host(name)
            if host.state is HostState.UP:
                host.down_since = at
            host.state, host.state_since = state, at

    def up(self, *names: str, at: datetime) -> None:
        for name in names:
            host = self.host(name)
            host.state, host.state_since, host.down_since = HostState.UP, at, None

    def set_probe(self, name: str, probe: str, status: CheckStatus) -> None:
        self.probe_overrides[(name, probe)] = status

    # --- Testes ativos ---------------------------------------------------------------

    def probe_host(self, key: HostKey, probe: str) -> CheckStatus:
        override = self.probe_overrides.get((key.name, probe))
        if override is not None:
            return override
        up = self.hosts[key].state is HostState.UP
        return CheckStatus.OK if up else CheckStatus.FAIL

    def probe_vpn(self, client: str) -> CheckStatus:
        override = self.probe_overrides.get((client, "vpn"))
        if override is not None:
            return override
        # A VPN termina no firewall: sem ele, também não responde.
        broken = client in self.vpn_down or self.probe_gateway(client) is CheckStatus.FAIL
        return CheckStatus.FAIL if broken else CheckStatus.OK

    def probe_gateway(self, client: str) -> CheckStatus:
        override = self.probe_overrides.get((client, "gateway"))
        if override is not None:
            return override
        firewalls = [
            h
            for h in self.hosts.values()
            if h.entry.client == client and h.entry.type is HostType.FIREWALL
        ]
        if client in self.vpn_down or not firewalls:
            return CheckStatus.OK
        down = all(h.state is not HostState.UP for h in firewalls)
        return CheckStatus.FAIL if down else CheckStatus.OK

    # --- Persistência opcional (modo serviço) ----------------------------------------

    def save(self) -> None:
        if self.state_file is None:
            return
        data = {
            "started_at": self.started_at.isoformat(),
            "ind": {
                f"{key.site}/{key.name}": {
                    "tag": ind.tag,
                    "tag_changed_at": ind.tag_changed_at,
                    "comments": [asdict(c) for c in ind.comments],
                    "references": sorted(ind.references),
                }
                for key, ind in self.ind.items()
                if ind.references
            },
            "whatsapp": [asdict(m) for m in self.whatsapp_sent],
            "alerts": [asdict(m) for m in self.alerts_sent],
        }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix(".tmp")
        text = json.dumps(data, ensure_ascii=False, indent=2, default=datetime.isoformat)
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(self.state_file)

    def restore(self) -> None:
        """Retoma o mundo anterior, para que o reinício do serviço seja coerente."""
        if self.state_file is None or not self.state_file.exists():
            self.save()
            return
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.started_at = datetime.fromisoformat(data["started_at"])
        for host in self.hosts.values():
            host.state_since = self.started_at - timedelta(days=30)
        for name, saved in data["ind"].items():
            ind = self.ind.get(HostKey(*name.split("/", 1)))
            if ind is None:
                continue
            changed = saved["tag_changed_at"]
            ind.tag = saved["tag"]
            ind.tag_changed_at = datetime.fromisoformat(changed) if changed else None
            ind.references = set(saved["references"])
            ind.comments = [
                Comment(c["author"], c["text"], datetime.fromisoformat(c["created_at"]))
                for c in saved["comments"]
            ]
        self.whatsapp_sent, self.alerts_sent = (
            [SentMessage(**{**m, "at": datetime.fromisoformat(m["at"])}) for m in data[name]]
            for name in ("whatsapp", "alerts")
        )
