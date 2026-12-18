"""As travas de simulação não dependem de configuração."""

import subprocess
import sys
from pathlib import Path

import pytest

import noc_automation
from noc_automation.cli import main
from noc_automation.config import Settings
from noc_automation.engine import NocEngine, Providers
from noc_automation.safety import SafetyError, assert_simulation_only

PACKAGE = Path(noc_automation.__file__).parent


def test_default_configuration_is_accepted():
    assert_simulation_only(Settings())


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DRY_RUN", "false"),
        ("APP_ENV", "production"),
        ("ENABLE_REAL_NOTIFICATIONS", "true"),
        ("ENABLE_CHECKMK_WRITES", "true"),
        ("ENABLE_IND_WRITES", "true"),
        ("CHECKMK_PROVIDER", "rest"),
        ("IND_PROVIDER", "real"),
        ("WHATSAPP_PROVIDER", "meta"),
        ("PROBE_PROVIDER", "icmp"),
        ("ALERT_PROVIDER", "email"),
    ],
)
def test_environment_cannot_enable_real_operations(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    assert main(["run-once"]) == 2
    assert name in capsys.readouterr().out
    assert not Path("data").exists()


def test_engine_rejects_provider_not_marked_as_simulated(lab):
    class RealLookingProvider:
        simulated = False

    providers = Providers(**{**vars(lab.engine.providers), "whatsapp": RealLookingProvider()})
    with pytest.raises(SafetyError):
        NocEngine(lab.settings, lab.clock, lab.database, providers)


def test_provider_swapped_after_startup_is_rejected_before_sending(lab):
    class RealLookingProvider:
        simulated = False

        def send(self, *_args):
            raise AssertionError("não deveria ser chamado")

    lab.engine.notifications.whatsapp = RealLookingProvider()
    lab.down("srv-app01", ago=20)
    assert lab.cycle().errors == 1
    assert lab.incidents("srv-app01")[0].contacted_at is None


def test_network_guard_blocks_connections_in_process():
    code = (
        "import socket\n"
        "from noc_automation.safety import SafetyError, install_network_guard\n"
        "install_network_guard()\n"
        "for call in (lambda: socket.create_connection(('127.0.0.1', 9)),\n"
        "             lambda: socket.getaddrinfo('localhost', 80)):\n"
        "    try:\n"
        "        call()\n"
        "    except SafetyError:\n"
        "        print('bloqueado')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.stdout.split() == ["bloqueado", "bloqueado"], result.stderr


def test_source_has_no_network_client():
    forbidden = ("import httpx", "import requests", "urllib.request", "http.client", "subprocess")
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not [f for f in forbidden if f in text], path
