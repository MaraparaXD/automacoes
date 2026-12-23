"""Ambiente de teste: relógio virtual, mundo fictício e banco temporário."""

from __future__ import annotations

import socket
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from noc_automation.app import build_engine
from noc_automation.clock import VirtualClock
from noc_automation.config import Settings
from noc_automation.db.database import Database
from noc_automation.db.models import AuditLog, Incident, Notification
from noc_automation.inventory import load_inventory
from noc_automation.simulation.runner import START
from noc_automation.simulation.world import SimulatedWorld


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Sem rede, sem .env do desenvolvedor e com arquivos apenas em diretório temporário."""

    def blocked(*_args, **_kwargs):
        raise AssertionError("teste tentou acessar a rede")

    real_connect = socket.socket.connect

    def loopback_only(self, address, *args, **kwargs):
        # O asyncio do Windows monta um socketpair em 127.0.0.1 (usado pelo TestClient do
        # FastAPI). Qualquer outro destino continua proibido.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return real_connect(self, address, *args, **kwargs)
        raise AssertionError("teste tentou acessar a rede")

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.chdir(tmp_path)


class Lab:
    """Aplicação completa sobre provedores simulados, com controle do tempo."""

    def __init__(self, tmp_path, start: datetime = START, **overrides) -> None:
        self.settings = Settings(
            database_url=f"sqlite:///{(tmp_path / 'lab.db').as_posix()}", **overrides
        )
        self.clock = VirtualClock(start)
        self.world = SimulatedWorld(load_inventory(), self.clock)
        self.database = Database(self.settings.database_url, durable=False)
        self.databases = [self.database]
        self.engine = build_engine(self.settings, self.clock, self.database, self.world)

    def new_engine(self):
        """Outro processo, ou o mesmo após um reinício, sobre o mesmo banco."""
        database = Database(self.settings.database_url, durable=False)
        self.databases.append(database)
        return build_engine(self.settings, self.clock, database, self.world)

    def restart(self) -> None:
        self.engine = self.new_engine()

    def at(self, minutes: float = 0) -> datetime:
        return self.clock.now() + timedelta(minutes=minutes)

    def down(self, *hosts: str, ago: float = 0, **kwargs) -> None:
        self.world.down(*hosts, at=self.at(-ago), **kwargs)

    def up(self, *hosts: str) -> None:
        self.world.up(*hosts, at=self.at())

    def cycle(self):
        result = self.engine.run_cycle()
        assert result.executed
        return result

    def run(self, minutes: int, step: int = 1) -> None:
        """Avança o relógio executando um ciclo a cada ``step`` minutos."""
        for _ in range(0, minutes, step):
            self.clock.advance(timedelta(minutes=step))
            assert self.cycle().errors == 0

    def query(self, model, *conditions):
        with self.database.session() as session:
            return list(session.scalars(select(model).where(*conditions).order_by(model.id)))

    def incidents(self, host: str | None = None) -> list[Incident]:
        return [i for i in self.query(Incident) if host is None or i.host.name == host]

    def state(self, host: str) -> str:
        return self.incidents(host)[-1].state

    def notifications(self, kind) -> list[Notification]:
        return self.query(Notification, Notification.kind == kind)

    def audit(self, decision: str) -> list[AuditLog]:
        return self.query(AuditLog, AuditLog.decision == decision)

    @property
    def messages(self) -> list[str]:
        return [m.body for m in self.world.whatsapp_sent]


@pytest.fixture
def make_lab(tmp_path):
    labs = []

    def factory(**kwargs) -> Lab:
        lab = Lab(tmp_path, **kwargs)
        labs.append(lab)
        return lab

    yield factory
    for lab in labs:
        for database in lab.databases:
            database.dispose()


@pytest.fixture
def lab(make_lab) -> Lab:
    return make_lab()
