"""Validadores e regra de decisão sobre a indisponibilidade."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from noc_automation.db.models import Client, Host
from noc_automation.domain.enums import CauseType, CheckStatus, HostState, HostType, Verdict
from noc_automation.domain.models import (
    Assessment,
    Cause,
    HostSnapshot,
    ProbeResult,
    ValidatorResult,
)
from noc_automation.services.context import CycleContext
from noc_automation.services.correlation import CachedProbes, Correlator


@dataclass
class ValidationTarget:
    ctx: CycleContext
    host: Host
    client: Client
    snap: HostSnapshot
    probes: CachedProbes
    correlator: Correlator


class Validator(ABC):
    name: str

    @abstractmethod
    def check(self, target: ValidationTarget) -> ProbeResult: ...


class MonitoringServerValidator(Validator):
    name = "servidor_monitoramento"

    def check(self, target: ValidationTarget) -> ProbeResult:
        site = target.snap.key.site
        if target.ctx.site_alive(site):
            return ProbeResult(CheckStatus.OK, f"site {site} respondendo")
        return ProbeResult(CheckStatus.FAIL, f"site {site} sem resposta")


class VpnValidator(Validator):
    name = "vpn"

    def check(self, target: ValidationTarget) -> ProbeResult:
        return target.probes.vpn(target.client)


class GatewayValidator(Validator):
    name = "gateway"

    def check(self, target: ValidationTarget) -> ProbeResult:
        return target.probes.gateway(target.client)


class ParentsValidator(Validator):
    name = "hosts_pais"

    def check(self, target: ValidationTarget) -> ProbeResult:
        if not target.snap.parents:
            return ProbeResult(CheckStatus.NOT_APPLICABLE, "sem hosts pais cadastrados")
        root = target.correlator.root_ancestor(target.snap.key)
        if root is None:
            return ProbeResult(CheckStatus.OK, "há caminho disponível pelos hosts pais")
        return ProbeResult(CheckStatus.FAIL, f"host pai indisponível: {root.name}")


class IcmpValidator(Validator):
    name = "icmp"

    def check(self, target: ValidationTarget) -> ProbeResult:
        return target.probes.icmp(target.host)


class AgentValidator(Validator):
    name = "agente_checkmk"

    def check(self, target: ValidationTarget) -> ProbeResult:
        return target.probes.agent(target.host)


class ServicesValidator(Validator):
    name = "servicos"

    def check(self, target: ValidationTarget) -> ProbeResult:
        return target.probes.services(target.host)


class SimultaneousValidator(Validator):
    name = "quedas_simultaneas"

    def check(self, target: ValidationTarget) -> ProbeResult:
        count = len(target.correlator.simultaneous(target.host, target.snap))
        status = CheckStatus.FAIL if count >= target.correlator.min_hosts else CheckStatus.OK
        return ProbeResult(status, f"{count} queda(s) sem causa externa no mesmo intervalo")


VALIDATORS: tuple[Validator, ...] = (
    MonitoringServerValidator(),
    VpnValidator(),
    GatewayValidator(),
    ParentsValidator(),
    IcmpValidator(),
    AgentValidator(),
    ServicesValidator(),
    SimultaneousValidator(),
)


def assess(target: ValidationTarget) -> Assessment:
    results = []
    for validator in VALIDATORS:
        outcome = validator.check(target)
        results.append(ValidatorResult(validator.name, outcome.status, outcome.detail))
    verdict, reason, cause = _decide(target, {r.validator: r.status for r in results})
    return Assessment(verdict, reason, cause, tuple(results))


def _decide(
    target: ValidationTarget, status: dict[str, CheckStatus]
) -> tuple[Verdict, str, Cause | None]:
    # 1. Evidência de que o host está funcionando tem prioridade sobre qualquer outra.
    for name, label in (("agente_checkmk", "agente Checkmk"), ("servicos", "serviços")):
        if status[name] is CheckStatus.OK:
            return Verdict.REFUTED, f"{label} respondendo; queda não confirmada", None

    # 2. Causa externa ao host.
    cause = target.correlator.shared_cause(target.host, target.snap)
    if cause is not None:
        return Verdict.SHARED_CAUSE, f"causa provável: {cause.label}", cause

    # 3. Não é possível descartar uma causa externa, ou as fontes se contradizem.
    blind = [name for name in ("vpn", "gateway") if status[name] is CheckStatus.UNKNOWN]
    if blind:
        return Verdict.INCONCLUSIVE, f"estado desconhecido: {', '.join(blind)}", None
    if target.snap.state is HostState.UNREACHABLE:
        return Verdict.INCONCLUSIVE, "host UNREACHABLE sem causa identificada", None
    if status["icmp"] is CheckStatus.OK:
        return Verdict.INCONCLUSIVE, "host responde a ping, mas consta como DOWN", None

    # 4. São exigidas duas evidências independentes; ping isolado não basta.
    evidence = ["icmp", "agente_checkmk", "servicos"]
    if target.host.host_type is HostType.FIREWALL:
        evidence.append("gateway")
    failed = [name for name in evidence if status[name] is CheckStatus.FAIL]
    if len(failed) >= 2:
        own = Cause(CauseType.HOST, f"host {target.host.name}", target.snap.key)
        return Verdict.CONFIRMED, f"indisponibilidade confirmada por {', '.join(failed)}", own
    found = ", ".join(failed) or "nenhum teste falhou"
    return Verdict.INCONCLUSIVE, f"evidência insuficiente ({found})", None
