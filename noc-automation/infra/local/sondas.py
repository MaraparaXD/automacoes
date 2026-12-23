"""Verificações independentes do laboratório (Problema 04).

Estas sondas NÃO consultam o estado que o Checkmk informa: testam os hosts por conta própria,
a partir de um ponto com acesso legítimo à rede do laboratório (o contêiner ``checkmk``, que
está na mesma rede Docker dos hosts fictícios).

Restrições deliberadas:
- só os hosts do inventário autorizado (``lab.HOSTS``) e o gateway do laboratório são testados;
- nenhuma varredura de rede: cada teste tem um único alvo, vindo do inventário;
- os comandos são listas fixas de argumentos (sem shell), com nomes validados;
- uma falha isolada nunca confirma queda: o ICMP tenta três vezes e a regra de decisão da
  aplicação ainda exige uma segunda evidência independente (agente ou serviços).
"""

import re
import subprocess
from collections.abc import Callable, Sequence

import lab

from noc_automation.domain.enums import CheckStatus
from noc_automation.domain.models import HostKey, ProbeResult
from noc_automation.providers.base import ProbeProvider

PROBE_POINT = "checkmk"  # serviço do docker compose usado como ponto de teste
GATEWAY_IP = "172.30.77.1"  # gateway da rede Docker do laboratório (o "gateway simulado")
AGENT_PORT = 6556
PING_ATTEMPTS = 3
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# Resultado de um comando: (código de saída, saída). Código 127 = programa ausente.
Runner = Callable[[Sequence[str], float], tuple[int, str]]


def docker_runner(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    """Executa ``docker compose <argv>`` na pasta do laboratório."""
    try:
        done = subprocess.run(
            ["docker", "compose", *argv],
            cwd=lab.ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return 127, "docker não encontrado"
    except subprocess.TimeoutExpired:
        return 124, "tempo esgotado"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


class LabProbeProvider(ProbeProvider):
    simulated = False

    def __init__(self, runner: Runner = docker_runner, hosts: dict | None = None) -> None:
        self.run = runner
        self.hosts = lab.HOSTS if hosts is None else hosts

    # --- ICMP e agente -----------------------------------------------------------------

    def _address(self, key: HostKey) -> str | None:
        host = self.hosts.get(key.name)
        return host.ip if host is not None else None

    def _ping(self, address: str) -> ProbeResult:
        errors = 0
        for _ in range(PING_ATTEMPTS):
            code, _ = self.run(
                ["exec", "-T", PROBE_POINT, "ping", "-c", "1", "-W", "1", address], 10
            )
            if code == 0:
                return ProbeResult(CheckStatus.OK, f"{address} responde a ping")
            if code != 1:  # 1 = sem resposta; qualquer outro código é falha do teste em si
                errors += 1
        if errors:
            return ProbeResult(CheckStatus.UNKNOWN, "o teste de ping não pôde ser executado")
        return ProbeResult(CheckStatus.FAIL, f"{address} não responde a {PING_ATTEMPTS} pings")

    def icmp(self, key: HostKey) -> ProbeResult:
        address = self._address(key)
        if address is None:
            return ProbeResult(CheckStatus.UNKNOWN, "host fora do inventário autorizado")
        return self._ping(address)

    def agent(self, key: HostKey) -> ProbeResult:
        address = self._address(key)
        if address is None:
            return ProbeResult(CheckStatus.UNKNOWN, "host fora do inventário autorizado")
        # O endereço é passado como argumento posicional, nunca interpolado no comando.
        code, _ = self.run(
            [
                "exec", "-T", PROBE_POINT, "bash", "-c",
                'timeout 3 bash -c "exec 3<>/dev/tcp/$0/$1"', address, str(AGENT_PORT),
            ],
            10,
        )  # fmt: skip
        if code == 0:
            return ProbeResult(CheckStatus.OK, f"agente aceita conexões em {address}:{AGENT_PORT}")
        if code in (1, 124):  # recusada ou sem resposta
            return ProbeResult(CheckStatus.FAIL, f"agente sem resposta em {address}:{AGENT_PORT}")
        return ProbeResult(CheckStatus.UNKNOWN, "o teste do agente não pôde ser executado")

    # --- serviços, VPN e gateway ---------------------------------------------------------

    def services(self, key: HostKey, services: Sequence[str]) -> ProbeResult:
        if key.name not in self.hosts or not _NAME.fullmatch(key.name):
            return ProbeResult(CheckStatus.UNKNOWN, "host fora do inventário autorizado")
        if any(not _NAME.fullmatch(name) for name in services):
            return ProbeResult(CheckStatus.UNKNOWN, "nome de serviço inválido")
        code, listing = self.run(["ps", "--status", "running", "--services"], 20)
        if code != 0:
            return ProbeResult(CheckStatus.UNKNOWN, "estado dos contêineres indisponível")
        if key.name not in listing.split():
            return ProbeResult(CheckStatus.FAIL, "contêiner do host parado")
        down = []
        for name in services:
            code, _ = self.run(["exec", "-T", key.name, "pgrep", "-x", name], 10)
            if code == 1:
                down.append(name)
            elif code != 0:
                return ProbeResult(
                    CheckStatus.UNKNOWN, "o teste de serviços não pôde ser executado"
                )
        if down:
            return ProbeResult(CheckStatus.FAIL, f"sem resposta: {', '.join(down)}")
        return ProbeResult(CheckStatus.OK, f"respondendo: {', '.join(services)}")

    def vpn(self, client_code: str) -> ProbeResult:
        return ProbeResult(CheckStatus.NOT_APPLICABLE, "o laboratório não tem VPN")

    def gateway(self, client_code: str) -> ProbeResult:
        """O gateway simulado é o da rede do laboratório: alcançável pelo ponto de teste."""
        result = self._ping(GATEWAY_IP)
        return ProbeResult(
            result.status, result.detail.replace(GATEWAY_IP, "gateway do laboratório")
        )


def lab_health(runner: Runner = docker_runner, api=None) -> list[tuple[str, CheckStatus, str]]:
    """Saúde do ambiente: servidor de monitoramento, contêineres e gateway simulado."""
    api = api or lab.api
    report: list[tuple[str, CheckStatus, str]] = []
    code, listing = runner(["ps", "--status", "running", "--services"], 20)
    if code != 0:
        report.append(("docker", CheckStatus.UNKNOWN, "docker compose indisponível"))
    else:
        running = set(listing.split())
        for name in (PROBE_POINT, *lab.HOSTS):
            ok = name in running
            report.append(
                (f"contêiner {name}", CheckStatus.OK if ok else CheckStatus.FAIL,
                 "em execução" if ok else "parado")
            )  # fmt: skip
    try:
        status, _ = api("GET", "/version", ok=(200, 401, 404, 500, 502, 503))
        healthy = status == 200
        report.append(
            ("site Checkmk", CheckStatus.OK if healthy else CheckStatus.FAIL, f"HTTP {status}")
        )
    except (SystemExit, OSError) as error:
        report.append(("site Checkmk", CheckStatus.FAIL, str(error)[:120]))
    probes = LabProbeProvider(runner)
    gateway = probes.gateway("")
    report.append(("gateway simulado", gateway.status, gateway.detail))
    return report
