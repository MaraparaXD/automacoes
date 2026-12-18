"""Integração simulada: cada cenário declara e verifica o próprio resultado esperado."""

import pytest

from noc_automation.config import Settings
from noc_automation.simulation.runner import run_scenario
from noc_automation.simulation.scenarios import SCENARIOS, find_scenario


@pytest.mark.parametrize("slug", SCENARIOS)
def test_scenario(slug, tmp_path):
    result = run_scenario(Settings(simulation_dir=tmp_path), SCENARIOS[slug])
    assert [c.label for c in result.checks if not c.ok] == []


def test_all_required_scenarios_exist():
    assert {s.number for s in SCENARIOS.values()} >= set(range(1, 21))
    assert find_scenario("9") is SCENARIOS["vpn-down"]
    assert find_scenario("inexistente") is None
