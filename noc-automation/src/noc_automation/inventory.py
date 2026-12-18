"""Cadastro de sites, clientes e hosts, lido de um arquivo TOML."""

from __future__ import annotations

import tomllib
from importlib import resources
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from noc_automation.db.models import Client, Host, Site
from noc_automation.domain.enums import Channel, HostType
from noc_automation.domain.models import HostKey
from noc_automation.services.contact import parse_time


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SiteEntry(_Entry):
    name: str
    alias: str = ""


class ClientEntry(_Entry):
    code: str
    name: str
    phone: str | None = None
    group_ref: str | None = None
    preferred_channel: Channel = Channel.WHATSAPP_INDIVIDUAL
    contact_start: str = "00:00"
    contact_end: str = "24:00"
    contact_days: list[int] = Field(default_factory=lambda: list(range(7)))
    auto_contact_allowed: bool = False
    has_vpn: bool = False

    @field_validator("contact_start", "contact_end")
    @classmethod
    def _valid_time(cls, value: str) -> str:
        parse_time(value)
        return value

    @field_validator("contact_days")
    @classmethod
    def _valid_days(cls, value: list[int]) -> list[int]:
        if any(day not in range(7) for day in value):
            raise ValueError("contact_days usa 0 (segunda-feira) a 6 (domingo)")
        return value

    @field_validator("preferred_channel")
    @classmethod
    def _external(cls, value: Channel) -> Channel:
        if value is Channel.INTERNAL:
            raise ValueError("o canal interno não serve para contato com clientes")
        return value


class HostEntry(_Entry):
    name: str
    site: str
    client: str
    type: HostType = HostType.GENERIC
    parents: list[str] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)
    has_agent: bool = True
    tag: str | None = None
    # Site cujo servidor de monitoramento é este host (usado apenas pela simulação).
    serves_site: str | None = None

    @property
    def key(self) -> HostKey:
        return HostKey(self.site, self.name)


class Inventory(_Entry):
    sites: list[SiteEntry]
    clients: list[ClientEntry]
    hosts: list[HostEntry]

    @model_validator(mode="after")
    def _references(self) -> Inventory:
        sites = {s.name for s in self.sites}
        clients = {c.code for c in self.clients}
        keys = {h.key for h in self.hosts}
        if len(sites) < len(self.sites) or len(clients) < len(self.clients):
            raise ValueError("site ou cliente duplicado no inventário")
        if len(keys) < len(self.hosts):
            raise ValueError("host duplicado no mesmo site")
        for host in self.hosts:
            if host.site not in sites or host.client not in clients:
                raise ValueError(f"{host.key}: site ou cliente inexistente")
            if missing := [p for p in host.parents if HostKey(host.site, p) not in keys]:
                raise ValueError(f"{host.key}: hosts pais inexistentes: {missing}")
        return self


def load_inventory(path: Path | None = None) -> Inventory:
    if path is not None:
        text = Path(path).read_text(encoding="utf-8")
    else:
        resource = resources.files("noc_automation.resources").joinpath("demo_inventory.toml")
        text = resource.read_text(encoding="utf-8")
    return Inventory.model_validate(tomllib.loads(text))


def sync_inventory(session: Session, inventory: Inventory) -> None:
    """Cria ou atualiza o cadastro. Nada é removido, para preservar o histórico."""
    sites = {s.name: s for s in session.scalars(select(Site))}
    for entry in inventory.sites:
        site = sites.setdefault(entry.name, Site(name=entry.name))
        site.alias = entry.alias
        session.add(site)
    clients = {c.code: c for c in session.scalars(select(Client))}
    for entry in inventory.clients:
        client = clients.setdefault(entry.code, Client(code=entry.code))
        for field, value in entry.model_dump(exclude={"code"}).items():
            setattr(client, field, value)
        session.add(client)
    hosts = {h.key: h for h in session.scalars(select(Host))}
    for entry in inventory.hosts:
        host = hosts.get(entry.key)
        if host is None:
            host = Host(name=entry.name, site=sites[entry.site])
            session.add(host)
        host.client = clients[entry.client]
        host.host_type = entry.type
        host.has_agent = entry.has_agent
        host.services = entry.services
    session.commit()
