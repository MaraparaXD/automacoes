"""Comandos de terminal, executados em diretório temporário."""

import json
import re
from pathlib import Path

import pytest

from noc_automation.cli import main


@pytest.fixture
def cli(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")

    def run(*args: str) -> tuple[int, str]:
        code = main(list(args))
        return code, capsys.readouterr().out

    return run


def test_run_once_creates_database_and_is_idempotent(cli):
    code, out = cli("run-once")
    assert code == 0 and "srv-app01" in out
    assert Path("data/noc_automation.db").exists()
    cli("run-once")
    code, out = cli("incidents", "list")
    assert code == 0 and out.count("srv-app01") == 1


def test_run_stops_after_requested_cycles(cli):
    code, out = cli("run", "--max-cycles", "1")
    assert code == 0 and "Serviço encerrado" in out


def test_simulation_is_separate_from_service_database(cli):
    code, out = cli("simulate", "--scenario", "host-down-15min")
    assert code == 0 and "[DRY-RUN]" in out and "FALHOU" not in out
    assert not Path("data/noc_automation.db").exists()
    assert "srv-app01" in cli("incidents", "list", "--scenario", "host-down-15min")[1]
    assert "--scenario" in cli("incidents", "list")[1]


def test_show_status_and_report(cli, tmp_path):
    cli("simulate", "--scenario", "15")
    code, out = cli("incidents", "show", "1", "--scenario", "15")
    assert code == 0
    for text in ("Histórico de estados", "Validações", "Ações no IND", "FOLLOWUP | CANCELLED"):
        assert text in out
    assert "SIMULAÇÃO" in cli("status", "--scenario", "15")[1]
    code, out = cli("report", "--scenario", "15", "--output", "r.txt")
    assert code == 0 and "1h15min" in out
    assert "Transportes Cedro" in Path("r.txt").read_text(encoding="utf-8")


def test_phone_never_reaches_terminal_or_log(cli):
    out = cli("simulate", "--scenario", "host-down-15min")[1]
    out += cli("incidents", "show", "1", "--scenario", "host-down-15min")[1]
    log = Path("logs/simulation.log").read_text(encoding="utf-8")
    assert "0900000003" not in out + log
    assert all(json.loads(line)["simulated"] for line in log.splitlines())


def test_errors_are_reported(cli):
    assert cli("incidents", "show", "99")[0] == 1
    assert cli("simulate", "--scenario", "inexistente")[0] == 1
    assert cli("status", "--scenario", "vpn-down")[0] == 1  # ainda não executado


def test_invalid_environment_is_reported(cli, monkeypatch):
    monkeypatch.setenv("DOWN_THRESHOLD_MINUTES", "zero")
    code, out = cli("status")
    assert code == 2 and "DOWN_THRESHOLD_MINUTES" in out


def test_list_shows_all_scenarios(cli):
    out = cli("simulate", "--list")[1]
    assert len(re.findall(r"│ \d\d │", out)) == 22


def _inventory_with_review_case() -> str:
    """Cliente sem autorização de contato e host já em queda não existem no roteiro padrão."""
    return (
        '[[sites]]\nname = "s"\n[[clients]]\ncode = "C"\nname = "Cliente Fictício"\n'
        '[[hosts]]\nname = "h1"\nsite = "s"\nclient = "C"\n'
    )


def test_analyst_can_release_and_close(cli, monkeypatch):
    from datetime import timedelta

    from noc_automation import app
    from noc_automation.clock import SystemClock

    Path("inv.toml").write_text(_inventory_with_review_case(), encoding="utf-8")
    monkeypatch.setenv("INVENTORY_FILE", "inv.toml")
    start = SystemClock().now() - timedelta(minutes=30)
    original = app.SimulatedWorld

    def already_down(*args, **kwargs):
        world = original(*args, **kwargs)
        world.down("h1", at=start)
        return world

    monkeypatch.setattr(app, "SimulatedWorld", already_down)
    decide = ("--reason", "verificado", "--analyst", "ana")
    cli("run-once")
    assert "MANUAL_REVIEW" in cli("incidents", "list")[1]
    assert "VALIDATING" in cli("incidents", "release", "1", *decide)[1]
    cli("run-once")  # segue sem contato cadastrado: volta para análise e avisa de novo
    assert cli("report")[1].count("análise humana: 2") == 1
    assert "CLOSED" in cli("incidents", "close", "1", *decide)[1]
    cli("run-once")  # a mesma queda não reabre
    out = cli("incidents", "list")[1]
    assert out.count("h1") == 1 and "CLOSED" in out
    assert "analista:ana" in cli("incidents", "show", "1")[1]
    assert cli("incidents", "close", "1", *decide)[0] == 1
