"""Montagem da aplicação e execução contínua."""

from __future__ import annotations

import logging
import signal
import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from sqlalchemy.exc import IntegrityError, OperationalError

from noc_automation.clock import Clock
from noc_automation.config import Settings
from noc_automation.db.database import Database
from noc_automation.engine import NocEngine, Providers
from noc_automation.inventory import Inventory, load_inventory, sync_inventory
from noc_automation.providers.base import Provider
from noc_automation.providers.mock.providers import (
    MockAlertProvider,
    MockIndProvider,
    MockMonitoringProvider,
    MockProbeProvider,
    MockWhatsAppProvider,
)
from noc_automation.safety import assert_simulation_only
from noc_automation.simulation.world import ScriptedEvent, SimulatedWorld

log = logging.getLogger("noc_automation.app")

WORLD_FILE = "mock_world.json"


def build_engine(
    settings: Settings,
    clock: Clock,
    database: Database,
    world: SimulatedWorld,
    **replacements: Provider,
) -> NocEngine:
    """Ponto único de escolha dos provedores. O pacote só tem os simulados.

    ``replacements`` troca provedores pelo nome do campo (uso do laboratório). Os não
    simulados são recusados se não tiverem sido autorizados por código.
    """
    assert_simulation_only(settings)
    _prepare_database(database, world.inventory)
    providers = Providers(
        monitoring=MockMonitoringProvider(world),
        ind=MockIndProvider(world),
        probes=MockProbeProvider(world),
        whatsapp=MockWhatsAppProvider(world),
        alerts=MockAlertProvider(world),
    )
    return NocEngine(settings, clock, database, replace(providers, **replacements))


def _prepare_database(database: Database, inventory: Inventory) -> None:
    """Cria o esquema e o cadastro, tolerando outro processo que faça o mesmo agora."""
    for attempt in range(3):
        try:
            database.initialize()
            with database.session() as session:
                sync_inventory(session, inventory)
            return
        except (IntegrityError, OperationalError):
            if attempt == 2:
                raise
            time.sleep(0.5)


def build_service_world(settings: Settings, clock: Clock) -> SimulatedWorld:
    """Mundo do modo serviço: persiste em disco e segue um roteiro de demonstração."""
    state_file = Path(settings.simulation_dir).parent / WORLD_FILE
    world = SimulatedWorld(load_inventory(settings.inventory_file), clock, state_file=state_file)
    world.restore()
    if settings.inventory_file is None:
        world.schedule(_demo_script(world))
    return world


def _demo_script(world: SimulatedWorld) -> list[ScriptedEvent]:
    """Quedas fictícias contadas a partir da primeira execução do serviço."""

    def at(minutes: int, action) -> ScriptedEvent:
        return ScriptedEvent(world.started_at + timedelta(minutes=minutes), action)

    def vpn_down(w: SimulatedWorld, t) -> None:
        w.vpn_down.add("AURORA")
        w.down(*w.client_hosts("AURORA"), at=t)

    def vpn_up(w: SimulatedWorld, t) -> None:
        w.vpn_down.discard("AURORA")
        w.up(*w.client_hosts("AURORA"), at=t)

    return [
        at(-14, lambda w, t: w.down("srv-app01", at=t)),
        at(-5, lambda w, t: w.down("estrela-cont01", at=t)),
        at(3, vpn_down),
        at(5, lambda w, t: w.up("estrela-cont01", at=t)),
        at(30, lambda w, t: w.up("srv-app01", at=t)),
        at(45, vpn_up),
    ]


def run_service(engine: NocEngine, interval: int, max_cycles: int | None = None) -> None:
    """Executa ciclos em série até receber SIGTERM/SIGINT. Nunca há dois ciclos simultâneos."""
    stop = threading.Event()

    def request_stop(signum: int, _frame: object) -> None:
        log.info("Sinal %s recebido; encerrando após o ciclo atual", signal.Signals(signum).name)
        stop.set()

    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), request_stop)

    log.info("Serviço iniciado; ciclo a cada %d segundos", interval)
    cycles = 0
    next_run = time.monotonic()
    while not stop.is_set():
        result = engine.run_cycle()
        log.info("Ciclo concluído: %s", result)
        cycles += 1
        if max_cycles is not None and cycles >= max_cycles:
            break
        # Um ciclo demorado atrasa o seguinte, sem acumular execuções.
        next_run = max(next_run + interval, time.monotonic())
        stop.wait(next_run - time.monotonic())
    log.info("Serviço encerrado")
