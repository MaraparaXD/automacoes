"""Executa um cenário com relógio virtual, do início ao fim, em poucos segundos."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from noc_automation.app import build_engine
from noc_automation.clock import Clock, VirtualClock
from noc_automation.config import Settings
from noc_automation.db.database import Database
from noc_automation.db.models import Incident, Interaction, Notification, SimulatedAction
from noc_automation.domain.enums import (
    ActionStatus,
    ActionType,
    IncidentState,
    NotificationKind,
    NotificationStatus,
)
from noc_automation.inventory import load_inventory
from noc_automation.simulation.scenarios import Check, Scenario
from noc_automation.simulation.world import SimulatedCrash, SimulatedWorld

log = logging.getLogger("noc_automation.simulation")

START = datetime.fromisoformat("2026-03-10T14:30:00-03:00")  # terça-feira
STEP = timedelta(minutes=1)


@dataclass
class Outcome:
    """Estado final de uma simulação, com as consultas usadas nas verificações."""

    session: Session
    world: SimulatedWorld
    start: datetime
    restarts: int = 0
    cycle_errors: int = 0

    def incidents(self, host: str | None = None) -> list[Incident]:
        found = self.session.scalars(select(Incident).order_by(Incident.id)).all()
        return [i for i in found if host is None or i.host.name == host]

    def state(self, host: str) -> IncidentState | None:
        found = self.incidents(host)
        return found[-1].state if found else None

    def messages(self, text: str = "") -> list[str]:
        return [m.body for m in self.world.whatsapp_sent if text in m.body]

    def alerts(self, kind: NotificationKind) -> list[Notification]:
        return list(
            self.session.scalars(
                select(Notification).where(
                    Notification.kind == kind, Notification.status == NotificationStatus.SENT
                )
            )
        )

    def notifications(self, kind: NotificationKind) -> list[Notification]:
        return list(self.session.scalars(select(Notification).where(Notification.kind == kind)))

    def actions(
        self, type_: ActionType | None = None, status: ActionStatus | None = None
    ) -> list[SimulatedAction]:
        return [
            a
            for a in self.session.scalars(select(SimulatedAction))
            if type_ in (None, a.type) and status in (None, a.status)
        ]

    def interactions(self) -> list[Interaction]:
        return list(self.session.scalars(select(Interaction)))


@dataclass
class ScenarioResult:
    scenario: Scenario
    checks: list[Check]
    database: Path
    messages: int = 0
    states: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(check.ok for check in self.checks)


def scenario_database(settings: Settings, slug: str) -> Path:
    return Path(settings.simulation_dir) / f"{slug}.db"


def run_scenario(
    settings: Settings,
    scenario: Scenario,
    on_start: Callable[[Clock], None] | None = None,
) -> ScenarioResult:
    clock = VirtualClock(START)
    if on_start is not None:
        on_start(clock)
    # Os cenários citam hosts específicos: usam sempre o inventário fictício do pacote.
    world = SimulatedWorld(load_inventory(), clock)
    scenario.setup(world, clock.now())

    path = scenario_database(settings, scenario.slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    def start() -> tuple[Database, object]:
        database = Database(f"sqlite:///{path.as_posix()}", durable=False)
        return database, build_engine(settings, clock, database, world)

    log.info("Cenário %02d: %s", scenario.number, scenario.title)
    database, engine = start()
    restarts = errors = 0
    for minute in range(scenario.minutes + 1):
        if minute in scenario.restart_at:
            log.warning("Aplicação reiniciada pela simulação")
            database.dispose()
            database, engine = start()
            restarts += 1
        try:
            errors += engine.run_cycle().errors
        except SimulatedCrash:
            log.error("Queda simulada do processo logo após o envio; reiniciando")
            database.dispose()
            database, engine = start()
            restarts += 1
        if minute < scenario.minutes:
            clock.advance(STEP)

    with database.session() as session:
        outcome = Outcome(session, world, START, restarts, errors)
        checks = [Check("nenhuma falha interna nos ciclos", errors == 0)]
        checks += scenario.verify(outcome)
        states = {f"#{i.id} {i.host.name}": str(i.state) for i in outcome.incidents()}
    database.dispose()
    return ScenarioResult(scenario, checks, path, len(world.whatsapp_sent), states)
