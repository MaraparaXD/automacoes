"""Cenários fictícios e o resultado esperado de cada um."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from noc_automation.domain.enums import (
    ActionStatus,
    ActionType,
    CheckStatus,
    HostState,
    IncidentState,
    NotificationKind,
    NotificationStatus,
)
from noc_automation.domain.models import Acknowledgement, Comment, Downtime
from noc_automation.simulation.world import ScriptedEvent, SimulatedWorld

if TYPE_CHECKING:
    from noc_automation.simulation.runner import Outcome

S = IncidentState
K = NotificationKind


class Check(NamedTuple):
    label: str
    ok: bool


Setup = Callable[[SimulatedWorld, datetime], None]
Verify = Callable[["Outcome"], list[Check]]


@dataclass(frozen=True)
class Scenario:
    number: int
    slug: str
    title: str
    minutes: int
    setup: Setup
    verify: Verify
    restart_at: tuple[int, ...] = ()


def _at(t0: datetime, minutes: float, action) -> ScriptedEvent:
    return ScriptedEvent(t0 + timedelta(minutes=minutes), action)


def _down(host: str, minutes: float = 0) -> Setup:
    def setup(world: SimulatedWorld, t0: datetime) -> None:
        world.schedule([_at(t0, minutes, lambda w, t: w.down(host, at=t))])

    return setup


def _no_contact(o: Outcome) -> list[Check]:
    return [
        Check("nenhuma mensagem ao cliente", not o.messages()),
        Check("nenhuma ação no IND", not o.actions()),
        Check(
            "nenhum incidente marcado como contatado",
            all(i.contacted_at is None for i in o.incidents()),
        ),
    ]


def _state(o: Outcome, host: str, expected: S) -> Check:
    return Check(f"{host} em {expected}", o.state(host) is expected)


def _reason(o: Outcome, host: str, code: str) -> Check:
    found = o.incidents(host)
    return Check(f"motivo registrado: {code}", bool(found) and found[-1].decision_code == code)


# --- 00: ciclo completo -------------------------------------------------------------------


def _setup_lifecycle(w: SimulatedWorld, t0: datetime) -> None:
    w.schedule(
        [
            _at(t0, 0, lambda w, t: w.down("srv-app01", at=t)),
            _at(t0, 345, lambda w, t: w.up("srv-app01", at=t)),
        ]
    )


def _verify_lifecycle(o: Outcome) -> list[Check]:
    incident = o.incidents("srv-app01")[0]
    path = [h.to_state for h in incident.history]
    return [
        Check(
            "percorreu o ciclo completo de estados",
            path
            == [
                S.DOWN_DETECTED,
                S.WAITING_THRESHOLD,
                S.VALIDATING,
                S.CONTACT_PENDING,
                S.CONTACTED,
                S.MONITORING,
                S.FOLLOWUP_REQUIRED,
                S.FOLLOWUP_NOTIFIED,
                S.RECOVERED,
                S.CLOSED,
            ],
        ),
        Check("contato aos 15 minutos", incident.contacted_at - o.start == timedelta(minutes=15)),
        Check(
            "um contato e um aviso de normalização",
            len(o.messages()) == 2 and len(o.messages("Host voltou a comunicar")) == 1,
        ),
        Check("um único alerta de ticket", len(o.alerts(K.FOLLOWUP)) == 1),
        Check("duração total de 5h45min", incident.duration_seconds == 345 * 60),
    ]


# --- 01 a 04: limite de 15 minutos --------------------------------------------------------


def _verify_waiting(o: Outcome) -> list[Check]:
    return [_state(o, "srv-app01", S.WAITING_THRESHOLD), *_no_contact(o)]


def _verify_single_contact(o: Outcome) -> list[Check]:
    incident = o.incidents("srv-app01")[0]
    return [
        _state(o, "srv-app01", S.MONITORING),
        Check("contato no primeiro ciclo", incident.contacted_at == o.start),
        Check("uma única mensagem", len(o.messages()) == 1),
        Check("mensagem cita o host", len(o.messages("srv-app01")) == 1),
        Check(
            "comentário e tag registrados",
            len(o.actions(status=ActionStatus.DONE)) == 2
            and o.world.ind_host("srv-app01").tag == "Contato para o Zap",
        ),
        Check("interação completa registrada", len(o.interactions()) == 1),
    ]


def _setup_quick_recovery(w: SimulatedWorld, t0: datetime) -> None:
    w.schedule(
        [
            _at(t0, 0, lambda w, t: w.down("srv-app01", at=t)),
            _at(t0, 10, lambda w, t: w.up("srv-app01", at=t)),
        ]
    )


def _verify_quick_recovery(o: Outcome) -> list[Check]:
    incident = o.incidents("srv-app01")[0]
    return [
        _state(o, "srv-app01", S.CLOSED),
        Check("duração de 10 minutos", incident.duration_seconds == 600),
        *_no_contact(o),
    ]


# --- 05 a 08: motivos para não contatar ---------------------------------------------------


def _setup_downtime(w: SimulatedWorld, t0: datetime) -> None:
    w.host("estrela-erp01").downtime = Downtime(
        "analista.ficticio",
        "Atualização programada",
        t0 - timedelta(minutes=30),
        t0 + timedelta(hours=2),
    )
    _down("estrela-erp01", -20)(w, t0)


def _verify_downtime(o: Outcome) -> list[Check]:
    return [
        _state(o, "estrela-erp01", S.SUPPRESSED),
        _reason(o, "estrela-erp01", "SCHEDULED_DOWNTIME"),
        *_no_contact(o),
    ]


def _setup_manual(w: SimulatedWorld, t0: datetime) -> None:
    w.host("srv-db01").acknowledgement = Acknowledgement("analista.ficticio", "Em análise")
    w.ind_host("srv-arquivos01").manual_attendance = "analista.ficticio"
    _down("srv-db01", -20)(w, t0)
    _down("srv-arquivos01", -25)(w, t0)


def _analyst_action(o: Outcome, hosts: int) -> list[Check]:
    notes = o.actions(ActionType.IND_ANALYST_NOTE, ActionStatus.DONE)
    return [
        Check("nenhuma mensagem ao cliente", not o.messages()),
        Check("ação do analista comentada no IND", len(notes) == hosts),
        Check("NOC N1 avisado uma vez por host", len(o.alerts(K.ANALYST_ACTION)) == hosts),
        Check("nenhuma tag alterada", not o.actions(ActionType.IND_TAG_UPDATE)),
    ]


def _verify_manual(o: Outcome) -> list[Check]:
    return [
        _state(o, "srv-db01", S.SUPPRESSED),
        _state(o, "srv-arquivos01", S.SUPPRESSED),
        _reason(o, "srv-db01", "MANUAL_ATTENDANCE"),
        _reason(o, "srv-arquivos01", "MANUAL_ATTENDANCE"),
        *_analyst_action(o, 2),
    ]


def _setup_previous_contact(w: SimulatedWorld, t0: datetime) -> None:
    ind = w.ind_host("srv-app01")
    ind.comments.append(
        Comment(
            "analista.ficticio",
            "Contato realizado com o cliente pelo WhatsApp.",
            t0 - timedelta(minutes=10),
        )
    )
    _down("srv-app01", -40)(w, t0)


def _verify_previous_contact(o: Outcome) -> list[Check]:
    return [
        _state(o, "srv-app01", S.SUPPRESSED),
        _reason(o, "srv-app01", "PREVIOUS_CONTACT"),
        *_analyst_action(o, 1),
    ]


def _setup_agent_ok(w: SimulatedWorld, t0: datetime) -> None:
    w.set_probe("srv-app01", "icmp", CheckStatus.FAIL)
    w.set_probe("srv-app01", "agent", CheckStatus.OK)
    w.set_probe("srv-app01", "services", CheckStatus.OK)
    _down("srv-app01", -15)(w, t0)


def _verify_agent_ok(o: Outcome) -> list[Check]:
    path = [h.to_state for h in o.incidents("srv-app01")[0].history]
    return [
        Check("validação não confirmou a queda", S.VALIDATION_FAILED in path),
        _state(o, "srv-app01", S.MANUAL_REVIEW),
        Check("um aviso para análise humana", len(o.alerts(K.MANUAL_REVIEW)) == 1),
        *_no_contact(o),
    ]


# --- 09 a 11: causas compartilhadas -------------------------------------------------------


def _setup_vpn(w: SimulatedWorld, t0: datetime) -> None:
    def cut(w: SimulatedWorld, _t: datetime) -> None:
        w.vpn_down.add("AURORA")

    events = [_at(t0, 0, cut)]
    for index, name in enumerate(w.client_hosts("AURORA")):
        events.append(_at(t0, index % 4, lambda w, t, name=name: w.down(name, at=t)))
    # Queda independente de outro cliente, para demonstrar o isolamento.
    events.append(_at(t0, 1, lambda w, t: w.down("estrela-erp01", at=t)))
    w.schedule(events)


def _verify_vpn(o: Outcome) -> list[Check]:
    aurora = o.world.client_hosts("AURORA")
    message = o.messages("VPN de Rede Aurora")
    other = o.messages("estrela-erp01")
    return [
        Check("uma única mensagem para os 20 hosts", len(message) == 1 and len(aurora) == 20),
        Check("a mensagem lista os 20 hosts", all(f"- {h} " in message[0] for h in aurora)),
        Check(
            "20 hosts no mesmo grupo e em acompanhamento",
            all(o.state(h) is S.MONITORING for h in aurora)
            and len({o.incidents(h)[0].group_id for h in aurora}) == 1,
        ),
        Check(
            "clientes isolados em mensagens diferentes",
            len(o.messages()) == 2
            and "estrela" not in message[0].lower()
            and len(other) == 1
            and "aurora" not in other[0].lower(),
        ),
    ]


def _setup_firewall(w: SimulatedWorld, t0: datetime) -> None:
    events = [_at(t0, 0, lambda w, t: w.down("cedro-fw01", at=t))]
    for delay, name in ((1, "srv-app01"), (1, "srv-db01"), (2, "srv-arquivos01")):
        events.append(
            _at(
                t0,
                delay,
                lambda w, t, name=name: w.down(name, at=t, state=HostState.UNREACHABLE),
            )
        )
    events.append(_at(t0, 2, lambda w, t: w.down("srv-impressao01", at=t)))
    w.schedule(events)


def _verify_firewall(o: Outcome) -> list[Check]:
    hosts = o.world.client_hosts("CEDRO")
    messages = o.messages()
    return [
        Check("uma única mensagem", len(messages) == 1),
        Check("a mensagem aponta o firewall", "o firewall cedro-fw01" in messages[0]),
        Check("a mensagem lista os 5 equipamentos", all(f"- {h} " in messages[0] for h in hosts)),
        Check("todos em acompanhamento", all(o.state(h) is S.MONITORING for h in hosts)),
        Check(
            "comentário e tag em cada host",
            len(o.actions(status=ActionStatus.DONE)) == 2 * len(hosts),
        ),
    ]


def _setup_monitoring_server(w: SimulatedWorld, t0: datetime) -> None:
    def fail(w: SimulatedWorld, t: datetime) -> None:
        w.down("boreal-mon01", at=t)
        w.sites_down.add("boreal")
        for host in w.hosts.values():
            if host.entry.site == "boreal":
                host.frozen_at = t

    w.schedule([_at(t0, -10, lambda w, t: w.down("boreal-app01", at=t)), _at(t0, 0, fail)])


def _verify_monitoring_server(o: Outcome) -> list[Check]:
    return [
        Check("um único alerta interno sobre o site", len(o.alerts(K.SITE_DOWN)) == 1),
        Check(
            "única mensagem é sobre o servidor de monitoramento",
            len(o.messages()) == 1 and len(o.messages("boreal-mon01")) == 1,
        ),
        _state(o, "boreal-app01", S.SUPPRESSED),
        _reason(o, "boreal-app01", "SITE_UNAVAILABLE"),
        Check("hosts sem dados não geram novas ocorrências", o.state("boreal-db01") is None),
    ]


# --- 12 a 13: falhas de contato -----------------------------------------------------------


def _verify_no_contact(o: Outcome) -> list[Check]:
    return [
        _state(o, "delta-srv01", S.MANUAL_REVIEW),
        _reason(o, "delta-srv01", "NO_CONTACT_REGISTERED"),
        Check("um aviso para análise humana", len(o.alerts(K.MANUAL_REVIEW)) == 1),
        *_no_contact(o),
    ]


def _setup_whatsapp_failure(w: SimulatedWorld, t0: datetime) -> None:
    w.whatsapp_failures = 1000
    _down("srv-app01", -15)(w, t0)


def _verify_whatsapp_failure(o: Outcome) -> list[Check]:
    path = [h.to_state for h in o.incidents("srv-app01")[0].history]
    contact = o.notifications(K.CLIENT_CONTACT)
    return [
        Check(
            "três tentativas na mesma notificação", len(contact) == 1 and contact[0].attempts == 3
        ),
        Check("passou por CONTACT_FAILED", S.CONTACT_FAILED in path),
        Check("nunca passou por CONTACTED", S.CONTACTED not in path),
        _state(o, "srv-app01", S.MANUAL_REVIEW),
        Check(
            "aviso ao analista traz o texto pronto",
            "servidor de aplicação srv-app01" in o.alerts(K.MANUAL_REVIEW)[0].body,
        ),
        *_no_contact(o),
    ]


# --- 14 a 16: acompanhamento --------------------------------------------------------------


def _verify_followup(o: Outcome) -> list[Check]:
    alerts = o.alerts(K.FOLLOWUP)
    body = alerts[0].body if alerts else ""
    return [
        _state(o, "srv-app01", S.FOLLOWUP_NOTIFIED),
        Check("um único alerta, sem repetição", len(alerts) == 1),
        Check(
            "alerta exatamente 5h após o contato",
            bool(alerts) and alerts[0].sent_at - o.start == timedelta(hours=5),
        ),
        Check(
            "alerta informa os tempos",
            "indisponibilidade: 5h15min" in body and "desde o contato: 5h\n" in body,
        ),
        Check(
            "sugestão de chamado com histórico e validações",
            bool(alerts) and "Validações:" in (alerts[0].ticket_suggestion or ""),
        ),
        Check("cliente contatado uma única vez", len(o.messages()) == 1),
    ]


def _setup_recovery(w: SimulatedWorld, t0: datetime) -> None:
    w.schedule(
        [
            _at(t0, -15, lambda w, t: w.down("srv-app01", at=t)),
            _at(t0, 60, lambda w, t: w.up("srv-app01", at=t)),
        ]
    )


def _verify_recovery(o: Outcome) -> list[Check]:
    incident = o.incidents("srv-app01")[0]
    followup = o.notifications(K.FOLLOWUP)
    return [
        _state(o, "srv-app01", S.CLOSED),
        Check("duração total de 1h15min", incident.duration_seconds == 75 * 60),
        Check(
            "alerta de acompanhamento cancelado",
            [n.status for n in followup] == [NotificationStatus.CANCELLED],
        ),
        Check(
            "comentário de normalização gerado",
            len(o.actions(ActionType.IND_RECOVERY_COMMENT, ActionStatus.DONE)) == 1,
        ),
        Check("tag anterior restaurada", o.world.ind_host("srv-app01").tag == "Produção"),
        Check(
            "cliente avisado da normalização",
            len(o.messages("comunicação com srv-app01 às 15h30")) == 1,
        ),
        Check("histórico preservado", len(incident.history) >= 7),
    ]


def _setup_restart(w: SimulatedWorld, t0: datetime) -> None:
    w.crash_after_next_send = True
    _down("srv-app01", 0)(w, t0)


def _verify_restart(o: Outcome) -> list[Check]:
    return [
        Check("a aplicação reiniciou duas vezes", o.restarts == 2),
        Check("uma única ocorrência", len(o.incidents()) == 1),
        Check("uma única mensagem, apesar da queda durante o envio", len(o.messages()) == 1),
        Check(
            "horário do contato é o do envio original",
            o.incidents()[0].contacted_at - o.start == timedelta(minutes=15),
        ),
        Check("um único alerta de ticket", len(o.alerts(K.FOLLOWUP)) == 1),
        _state(o, "srv-app01", S.FOLLOWUP_NOTIFIED),
    ]


# --- 17 a 21 ------------------------------------------------------------------------------


def _setup_flapping(w: SimulatedWorld, t0: datetime) -> None:
    w.host("srv-app01").flapping = True
    events = [_at(t0, -20, lambda w, t: w.down("srv-app01", at=t))]
    for minute in range(3, 24, 6):
        events.append(_at(t0, minute, lambda w, t: w.up("srv-app01", at=t)))
        events.append(_at(t0, minute + 3, lambda w, t: w.down("srv-app01", at=t)))
    w.schedule(events)


def _verify_flapping(o: Outcome) -> list[Check]:
    return [
        Check("uma única ocorrência, apesar das oscilações", len(o.incidents()) == 1),
        _state(o, "srv-app01", S.SUPPRESSED),
        _reason(o, "srv-app01", "FLAPPING"),
        *_no_contact(o),
    ]


def _setup_new_outage(w: SimulatedWorld, t0: datetime) -> None:
    w.schedule(
        [
            _at(t0, -15, lambda w, t: w.down("srv-app01", at=t)),
            _at(t0, 30, lambda w, t: w.up("srv-app01", at=t)),
            _at(t0, 60, lambda w, t: w.down("srv-app01", at=t)),
        ]
    )


def _verify_new_outage(o: Outcome) -> list[Check]:
    states = [i.state for i in o.incidents("srv-app01")]
    return [
        Check("duas ocorrências independentes", states == [S.CLOSED, S.MONITORING]),
        Check("um contato por ocorrência", len(o.messages("perdeu comunicação")) == 2),
        Check("aviso de normalização da primeira", len(o.messages("voltou a comunicar")) == 1),
    ]


def _setup_stale(w: SimulatedWorld, t0: datetime) -> None:
    w.host("srv-db01").frozen_at = t0 - timedelta(minutes=10)
    _down("srv-db01", -20)(w, t0)


def _verify_stale(o: Outcome) -> list[Check]:
    return [
        _state(o, "srv-db01", S.SUPPRESSED),
        _reason(o, "srv-db01", "STALE_DATA"),
        *_no_contact(o),
    ]


def _setup_ind_failure(w: SimulatedWorld, t0: datetime) -> None:
    w.ind_comment_failures = 2
    _down("srv-app01", -15)(w, t0)


def _verify_ind_failure(o: Outcome) -> list[Check]:
    comment = o.actions(ActionType.IND_CONTACT_COMMENT)
    return [
        Check("cliente contatado uma única vez", len(o.messages()) == 1),
        Check(
            "comentário registrado na terceira tentativa",
            len(comment) == 1
            and comment[0].status is ActionStatus.DONE
            and comment[0].attempts == 3,
        ),
        Check("um único comentário no IND", len(o.world.ind_host("srv-app01").comments) == 1),
        _state(o, "srv-app01", S.MONITORING),
    ]


_MASS = ("srv-app01", "srv-db01", "srv-arquivos01")


def _setup_mass(w: SimulatedWorld, t0: datetime) -> None:
    w.schedule(
        [
            _at(t0, index, lambda w, t, name=name: w.down(name, at=t))
            for index, name in enumerate(_MASS)
        ]
    )


def _verify_mass(o: Outcome) -> list[Check]:
    reviews = o.alerts(K.MANUAL_REVIEW)
    body = reviews[0].body if reviews else ""
    return [
        Check("um único aviso para análise humana", len(reviews) == 1),
        Check(
            "aviso traz sugestão consolidada com os 3 hosts",
            "NÃO enviada" in body and all(f"- {h} " in body for h in _MASS),
        ),
        *(_state(o, h, S.MANUAL_REVIEW) for h in _MASS),
        *_no_contact(o),
    ]


_ALL = (
    Scenario(0, "host-down", "Ciclo completo: queda, contato, alerta de ticket e normalização",
             350, _setup_lifecycle, _verify_lifecycle),
    Scenario(1, "host-down-5min", "Host indisponível há 5 minutos",
             1, _down("srv-app01", -5), _verify_waiting),
    Scenario(2, "host-down-15min", "Host indisponível há 15 minutos",
             5, _down("srv-app01", -15), _verify_single_contact),
    Scenario(3, "host-down-30min", "Host indisponível há 30 minutos",
             5, _down("srv-app01", -30), _verify_single_contact),
    Scenario(4, "recovered-before-threshold", "Host recuperado antes dos 15 minutos",
             20, _setup_quick_recovery, _verify_quick_recovery),
    Scenario(5, "scheduled-downtime", "Host em manutenção programada",
             30, _setup_downtime, _verify_downtime),
    Scenario(6, "manual-attendance", "Host com atendimento manual",
             30, _setup_manual, _verify_manual),
    Scenario(7, "previous-contact", "Host com contato anterior",
             30, _setup_previous_contact, _verify_previous_contact),
    Scenario(8, "ping-fail-agent-ok", "Falha de ping com agente respondendo",
             20, _setup_agent_ok, _verify_agent_ok),
    Scenario(9, "vpn-down", "VPN do cliente indisponível (20 hosts)",
             30, _setup_vpn, _verify_vpn),
    Scenario(10, "firewall-down", "Firewall indisponível com múltiplos hosts afetados",
             30, _setup_firewall, _verify_firewall),
    Scenario(11, "monitoring-server-down", "Servidor de monitoramento indisponível",
             30, _setup_monitoring_server, _verify_monitoring_server),
    Scenario(12, "no-contact-registered", "Cliente sem contato cadastrado",
             10, _down("delta-srv01", -20), _verify_no_contact),
    Scenario(13, "whatsapp-failure", "Falha no envio do WhatsApp",
             30, _setup_whatsapp_failure, _verify_whatsapp_failure),
    Scenario(14, "followup-5h", "Host indisponível por cinco horas após o contato",
             360, _down("srv-app01", -15), _verify_followup),
    Scenario(15, "recovery-after-contact", "Normalização após contato",
             320, _setup_recovery, _verify_recovery),
    Scenario(16, "app-restart", "Reinicialização da aplicação durante uma ocorrência",
             330, _setup_restart, _verify_restart, restart_at=(60,)),
    Scenario(17, "flapping", "Host apresentando flapping",
             45, _setup_flapping, _verify_flapping),
    Scenario(18, "new-outage-after-recovery", "Nova queda após normalização",
             80, _setup_new_outage, _verify_new_outage),
    Scenario(19, "stale-data", "Dados de monitoramento desatualizados",
             30, _setup_stale, _verify_stale),
    Scenario(20, "ind-comment-failure", "Falha ao registrar comentário após contato",
             10, _setup_ind_failure, _verify_ind_failure),
    Scenario(21, "mass-outage", "Quedas simultâneas sem causa identificada",
             30, _setup_mass, _verify_mass),
)  # fmt: skip

SCENARIOS = {s.slug: s for s in _ALL}


def find_scenario(name: str) -> Scenario | None:
    """Aceita o nome ou o número do cenário."""
    if name.isdigit():
        return next((s for s in _ALL if s.number == int(name)), None)
    return SCENARIOS.get(name)
