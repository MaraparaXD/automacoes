"""Problema 04: verificações independentes do laboratório (ICMP, agente, serviços, gateway)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from noc_automation.app import build_engine
from noc_automation.domain.enums import CheckStatus, IncidentState
from noc_automation.domain.models import HostKey
from noc_automation.safety import authorize_lab_provider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "local"))

import lab
import sondas

HOST = "srv-app01"
OK, FAIL, UNKNOWN = CheckStatus.OK, CheckStatus.FAIL, CheckStatus.UNKNOWN


class FakeDocker:
    """Responde aos comandos como o laboratório responderia e guarda o que foi pedido."""

    def __init__(self, **state) -> None:
        self.calls: list[list[str]] = []
        self.ping = state.get("ping", [0])  # códigos sucessivos; o último se repete
        self.gateway_ping = state.get("gateway_ping", 0)
        self.agent = state.get("agent", 0)
        self.running = state.get("running", ["checkmk", *lab.HOSTS])
        self.pgrep = state.get("pgrep", 0)
        self.docker_ok = state.get("docker_ok", True)
        self._pings = 0

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if not self.docker_ok:
            return 127, "docker não encontrado"
        if argv[0] == "ps":
            return 0, "\n".join(self.running)
        if "ping" in argv and argv[-1] == sondas.GATEWAY_IP:
            return self.gateway_ping, ""
        if "ping" in argv:
            code = self.ping[min(self._pings, len(self.ping) - 1)]
            self._pings += 1
            return code, ""
        if "bash" in argv:
            return self.agent, ""
        if "pgrep" in argv:
            return self.pgrep, ""
        raise AssertionError(f"comando inesperado: {argv}")


def key(name: str = "cliente02-srv01") -> HostKey:
    return HostKey("noc", name)


def test_icmp_ok_with_the_first_reply_and_stops():
    docker = FakeDocker(ping=[0])
    assert sondas.LabProbeProvider(docker).icmp(key()).status is OK
    assert len(docker.calls) == 1


def test_isolated_ping_loss_is_not_a_failure():
    docker = FakeDocker(ping=[1, 1, 0])
    assert sondas.LabProbeProvider(docker).icmp(key()).status is OK
    assert len(docker.calls) == 3


def test_icmp_fails_only_after_every_attempt_fails():
    docker = FakeDocker(ping=[1])
    result = sondas.LabProbeProvider(docker).icmp(key())
    assert result.status is FAIL and len(docker.calls) == sondas.PING_ATTEMPTS


@pytest.mark.parametrize("code", [127, 2, 124])
def test_a_broken_test_is_unknown_never_a_failure(code):
    assert sondas.LabProbeProvider(FakeDocker(ping=[code])).icmp(key()).status is UNKNOWN
    assert sondas.LabProbeProvider(FakeDocker(docker_ok=False)).icmp(key()).status is UNKNOWN


def test_only_the_authorized_inventory_is_ever_tested():
    docker = FakeDocker()
    probes = sondas.LabProbeProvider(docker)
    for stranger in ("8.8.8.8", "srv-externo", "cliente02-srv01; rm -rf /"):
        assert probes.icmp(key(stranger)).status is UNKNOWN
        assert probes.agent(key(stranger)).status is UNKNOWN
        assert probes.services(key(stranger), ["cmk-agent-ctl"]).status is UNKNOWN
    assert docker.calls == []  # nenhum comando chegou a ser executado


def test_ping_targets_come_from_the_inventory_and_use_fixed_arguments():
    docker = FakeDocker(ping=[0])
    sondas.LabProbeProvider(docker).icmp(key("cliente02-srv01"))
    assert docker.calls[0] == [
        "exec", "-T", "checkmk", "ping", "-c", "1", "-W", "1", lab.HOSTS["cliente02-srv01"].ip
    ]  # fmt: skip


def test_agent_address_is_a_positional_argument_not_interpolated():
    docker = FakeDocker(agent=0)
    assert sondas.LabProbeProvider(docker).agent(key()).status is OK
    command = docker.calls[0]
    assert command[-2:] == [lab.HOSTS["cliente02-srv01"].ip, "6556"]
    assert "$0" in command[command.index("-c") + 1]


@pytest.mark.parametrize(("code", "expected"), [(1, FAIL), (124, FAIL), (127, UNKNOWN)])
def test_agent_results(code, expected):
    assert sondas.LabProbeProvider(FakeDocker(agent=code)).agent(key()).status is expected


def test_services_distinguish_stopped_container_stopped_process_and_healthy():
    host, services = key(), ["cmk-agent-ctl"]
    healthy = FakeDocker()
    assert sondas.LabProbeProvider(healthy).services(host, services).status is OK
    stopped = FakeDocker(running=["checkmk"])
    result = sondas.LabProbeProvider(stopped).services(host, services)
    assert result.status is FAIL and "parado" in result.detail
    assert not [c for c in stopped.calls if "pgrep" in c]
    dead_process = FakeDocker(pgrep=1)
    assert sondas.LabProbeProvider(dead_process).services(host, services).status is FAIL
    assert (
        sondas.LabProbeProvider(FakeDocker(docker_ok=False)).services(host, services).status
        is UNKNOWN
    )


def test_service_names_are_validated():
    docker = FakeDocker()
    result = sondas.LabProbeProvider(docker).services(key(), ["ok", "a b; reboot"])
    assert result.status is UNKNOWN and docker.calls == []


def test_gateway_is_the_lab_network_gateway_and_has_no_vpn():
    docker = FakeDocker(gateway_ping=1)
    probes = sondas.LabProbeProvider(docker)
    assert probes.gateway("CLIENTE02").status is FAIL
    assert docker.calls[0][-1] == sondas.GATEWAY_IP
    assert probes.vpn("CLIENTE02").status is CheckStatus.NOT_APPLICABLE


def test_lab_health_reports_monitoring_server_containers_and_gateway():
    docker = FakeDocker(running=["checkmk", "cliente01-fw01"])
    report = sondas.lab_health(docker, api=lambda *a, **k: (200, {}))
    by_name = {name: status for name, status, _ in report}
    assert by_name["site Checkmk"] is OK and by_name["contêiner checkmk"] is OK
    assert by_name["contêiner cliente02-srv01"] is FAIL
    assert by_name["gateway simulado"] is OK
    broken = sondas.lab_health(docker, api=lambda *a, **k: (503, {}))
    assert {n: s for n, s, _ in broken}["site Checkmk"] is FAIL


# --- integração com a regra de decisão: o Checkmk NÃO é a fonte da prova --------------------


def engine_with(lab_env, docker):
    probes = sondas.LabProbeProvider(docker, hosts={HOST: lab.LabHost("172.30.77.99")})
    authorize_lab_provider(probes)
    lab_env.engine = build_engine(
        lab_env.settings, lab_env.clock, lab_env.database, lab_env.world, probes=probes
    )


def test_checkmk_saying_down_is_not_enough_when_independent_tests_say_alive(lab):
    engine_with(lab, FakeDocker(ping=[0], agent=0, pgrep=0))  # o host, de fato, responde
    lab.down(HOST, ago=20)
    lab.run(3)
    assert lab.messages == []
    assert lab.state(HOST) != IncidentState.MONITORING


def test_independent_failures_confirm_the_outage_and_contact_the_client(lab):
    engine_with(lab, FakeDocker(ping=[1], agent=1, pgrep=1, running=["checkmk"]))
    lab.down(HOST, ago=20)
    lab.run(2)
    assert len(lab.messages) == 1
    assert lab.state(HOST) == IncidentState.MONITORING


def test_ping_failure_alone_never_confirms_the_outage(lab):
    # Ping falha, mas o agente e os serviços respondem: a queda não é confirmada.
    engine_with(lab, FakeDocker(ping=[1], agent=0, pgrep=0))
    lab.down(HOST, ago=20)
    lab.run(3)
    assert lab.messages == []
