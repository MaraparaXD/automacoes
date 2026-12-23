"""Textos: mensagens ao cliente, comentários do IND e alertas internos."""

from __future__ import annotations

import string
import tomllib
from collections.abc import Sequence
from datetime import datetime
from importlib import resources
from pathlib import Path

from noc_automation import timeutils
from noc_automation.config import Settings
from noc_automation.db.models import Client, Incident
from noc_automation.domain.enums import CauseType, HostType
from noc_automation.domain.models import Cause, HostSnapshot

_FIELDS = frozenset(
    {
        "saudacao",
        "empresa",
        "cliente",
        "hostname",
        "horario_queda",
        "total_hosts",
        "lista_hosts",
        "horario_normalizacao",
    }
)
_CONSOLIDATED = (CauseType.VPN, CauseType.GATEWAY, CauseType.PARENT, CauseType.MASS_OUTAGE)
_MAX_LISTED = 30


class ClientIsolationError(RuntimeError):
    """Uma mensagem externa misturaria dados de clientes diferentes."""


class TemplateError(ValueError):
    pass


class MessageTemplates:
    def __init__(self, custom_file: Path | None = None) -> None:
        default = resources.files("noc_automation.resources").joinpath("message_templates.toml")
        data = tomllib.loads(default.read_text(encoding="utf-8"))
        if custom_file is not None:
            custom = tomllib.loads(Path(custom_file).read_text(encoding="utf-8"))
            for section, texts in custom.items():
                if section not in data:
                    raise TemplateError(f"seção desconhecida nos templates: [{section}]")
                data[section].update(texts)
        self.host = _load(data["host"], [t.value for t in HostType])
        self.consolidated = _load(data["consolidated"], [c.value for c in _CONSOLIDATED])
        self.recovery = _load(data["recovery"], ["HOST", "GROUP"])


def _load(texts: dict[str, str], expected: list[str]) -> dict[str, str]:
    if set(texts) != set(expected):
        raise TemplateError(f"templates divergentes: {sorted(set(texts) ^ set(expected))}")
    for name, text in texts.items():
        try:
            fields = {f for _, f, _, _ in string.Formatter().parse(text) if f is not None}
        except ValueError as exc:
            raise TemplateError(f"template {name} malformado: {exc}") from exc
        if unknown := fields - _FIELDS:
            raise TemplateError(f"template {name} usa campos desconhecidos: {sorted(unknown)}")
    return {name: text.strip() for name, text in texts.items()}


def format_phone(phone: str) -> str:
    """Telefone legível: ``+55 (92) 99276-2711``. Outros formatos saem só com ``+`` e dígitos."""
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("55") and len(digits) in (12, 13):
        local = digits[4:]
        return f"+55 ({digits[2:4]}) {local[:-4]}-{local[-4:]}"
    return f"+{digits}"


class MessageBuilder:
    def __init__(
        self, templates: MessageTemplates, settings: Settings, *, simulated: bool = True
    ) -> None:
        self.templates, self.settings, self.tz = templates, settings, settings.tz
        # O envio real só existe no laboratório, para um número de teste.
        self.label = "[NOC-ATENDIMENTO][SIMULAÇÃO]" if simulated else "[NOC-ATENDIMENTO][TESTE]"
        self.channel = "WhatsApp simulado" if simulated else "WhatsApp (número de teste)"

    def client_message(
        self, client: Client, cause: Cause, incidents: Sequence[Incident], now: datetime
    ) -> str:
        """Mensagem para UM cliente. Vários hosts produzem um único texto consolidado."""
        if not incidents or {i.client_id for i in incidents} != {client.id}:
            raise ClientIsolationError(f"ocorrências não pertencem só ao cliente {client.code}")
        ordered = sorted(incidents, key=lambda i: (i.down_since, i.host.name))
        root = next((i for i in ordered if i.host.key == cause.root), None)
        reference = root or ordered[0]
        count = len(ordered)
        values = {
            "saudacao": timeutils.greeting(now, self.tz),
            "empresa": self.settings.company_name,
            "cliente": client.name,
            "hostname": reference.host.name,
            "horario_queda": timeutils.hm(reference.down_since, self.tz, now),
            "total_hosts": "1 equipamento" if count == 1 else f"{count} equipamentos",
            "lista_hosts": self._host_list(ordered, now),
        }
        if cause.type is CauseType.VPN:
            template = self.templates.consolidated[CauseType.VPN]
        elif count == 1:
            template = self.templates.host[reference.host.host_type]
        elif root is not None and cause.type in (CauseType.GATEWAY, CauseType.PARENT):
            template = self.templates.consolidated[cause.type]
        else:
            # Sem equipamento raiz conhecido, não se afirma qual deles causou a queda.
            template = self.templates.consolidated[CauseType.MASS_OUTAGE]
        return template.format(**values)

    def _host_list(self, incidents: Sequence[Incident], now: datetime) -> str:
        lines = [
            f"- {i.host.name} (desde as {timeutils.hm(i.down_since, self.tz, now)})"
            for i in incidents[:_MAX_LISTED]
        ]
        if len(incidents) > _MAX_LISTED:
            lines.append(f"- e mais {len(incidents) - _MAX_LISTED}")
        return "\n".join(lines)

    def recovery_message(self, client: Client, incidents: Sequence[Incident], now: datetime) -> str:
        """Aviso ao cliente de que os hosts do contato voltaram a comunicar."""
        if not incidents or {i.client_id for i in incidents} != {client.id}:
            raise ClientIsolationError(f"ocorrências não pertencem só ao cliente {client.code}")
        ordered = sorted(incidents, key=lambda i: (i.recovered_at, i.host.name))
        last = ordered[-1].recovered_at
        values = {
            "saudacao": timeutils.greeting(now, self.tz),
            "empresa": self.settings.company_name,
            "cliente": client.name,
            "hostname": ordered[0].host.name,
            "horario_queda": timeutils.hm(min(i.down_since for i in ordered), self.tz, now),
            "horario_normalizacao": timeutils.hm(last, self.tz, now),
            "total_hosts": f"{len(ordered)} equipamentos",
            "lista_hosts": "\n".join(
                f"- {i.host.name} (às {timeutils.hm(i.recovered_at, self.tz, now)})"
                for i in ordered[:_MAX_LISTED]
            ),
        }
        template = self.templates.recovery["HOST" if len(ordered) == 1 else "GROUP"]
        return template.format(**values)

    # --- IND -------------------------------------------------------------------------

    def contact_comment(
        self, incident: Incident, shared_cause: str | None, attached: bool = False
    ) -> str:
        at = incident.contacted_at
        verb = "Vinculado ao contato via" if attached else "Contato via"
        shared = f" Causa provável compartilhada: {shared_cause}." if shared_cause else ""
        phone = f" com {format_phone(incident.client.phone)}" if incident.client else ""
        return (
            f"{self.label} Indisponibilidade identificada às "
            f"{timeutils.hm(incident.down_since, self.tz, at)}. Validações realizadas.{shared} "
            f"{verb} {self.channel}{phone} às {timeutils.hm(at, self.tz)}. "
            f"Aguardando retorno do cliente."
        )

    def client_reply_comment(self, incident: Incident, text: str, at: datetime) -> str:
        """Resposta do cliente ao contato, com o telefone de quem respondeu."""
        phone = f" ({format_phone(incident.client.phone)})" if incident.client else ""
        reply = " ".join(text.split())[:500]
        return (
            f"{self.label} Resposta do cliente{phone} às {timeutils.hm(at, self.tz)}: "
            f"\u201c{reply}\u201d"
        )

    def analyst_note(self, incident: Incident, reason: str, now: datetime) -> str:
        return (
            f"{self.label} Indisponibilidade identificada às "
            f"{timeutils.hm(incident.down_since, self.tz, now)}. Ação de outro analista "
            f"identificada ({reason}). A automação não enviará mensagem ao cliente. "
            f"NOC N1 avisado às {timeutils.hm(now, self.tz)}."
        )

    def analyst_alert(self, incident: Incident, reason: str) -> str:
        client = incident.client.name if incident.client else "não identificado"
        return "\n".join(
            [
                "[AVISO AO NOC N1: AÇÃO DE OUTRO ANALISTA]",
                "",
                f"Cliente: {client}",
                f"Host: {incident.host.key}",
                f"DOWN desde: {timeutils.full(incident.down_since, self.tz)}",
                f"Situação: {reason}",
                "",
                "A automação não fará contato nem emitirá o alerta de acompanhamento.",
                "O acompanhamento fica com o analista responsável.",
            ]
        )

    def recovery_comment(self, incident: Incident) -> str:
        elapsed = incident.recovered_at - incident.down_since
        return (
            f"{self.label} Host normalizado às "
            f"{timeutils.hm(incident.recovered_at, self.tz)}. Duração total da "
            f"indisponibilidade: {timeutils.duration(elapsed)}. Acompanhamento encerrado."
        )

    # --- Alertas internos ------------------------------------------------------------

    def manual_review(
        self, client: Client | None, incidents: Sequence[Incident], reason: str, suggestion: str
    ) -> str:
        lines = [
            "[ANÁLISE HUMANA NECESSÁRIA]",
            "",
            f"Cliente: {client.name if client else 'não identificado'}",
            f"Motivo: {reason}",
            f"Equipamentos ({len(incidents)}):",
        ]
        for i in incidents:
            lines.append(f"- {i.host.key}, DOWN desde {timeutils.full(i.down_since, self.tz)}")
        if suggestion:
            lines += ["", "Sugestão de mensagem (NÃO enviada):", "", suggestion]
        return "\n".join(lines)

    def followup_alert(
        self,
        incidents: Sequence[Incident],
        snapshots: Sequence[HostSnapshot],
        contacted_at: datetime,
        now: datetime,
    ) -> str:
        first = min(incidents, key=lambda i: i.down_since)
        plural = "s" if len(incidents) > 1 else ""
        sites = sorted({i.host.site.name for i in incidents})
        lines = [
            "[ALERTA DE ACOMPANHAMENTO]",
            "",
            f"Cliente: {first.client.name}",
            f"Host{plural}: {', '.join(i.host.name for i in incidents)}",
            f"Site: {', '.join(sites)}",
            f"Início da queda: {timeutils.hm(first.down_since, self.tz, now)}",
            f"Primeiro contato: {timeutils.hm(contacted_at, self.tz, now)}",
            f"Horário atual: {timeutils.hm(now, self.tz)}",
            f"Tempo de indisponibilidade: {timeutils.duration(now - first.down_since)}",
            f"Tempo desde o contato: {timeutils.duration(now - contacted_at)}",
            f"Estado atual: {', '.join(sorted({s.state for s in snapshots}))}",
        ]
        if any(s.acknowledgement for s in snapshots):
            lines.append("Observação: há acknowledgment registrado no Checkmk")
        lines += ["", "Ação necessária:", "Abrir ticket de acompanhamento no Service Desk."]
        return "\n".join(lines)

    def ticket_suggestion(
        self, incidents: Sequence[Incident], contacted_at: datetime, now: datetime
    ) -> str:
        """Descrição sugerida do chamado. A abertura é sempre feita por uma pessoa."""
        first = min(incidents, key=lambda i: i.down_since)
        names = ", ".join(i.host.name for i in incidents)
        lines = [
            f"Título: [NOC] Indisponibilidade prolongada - {first.client.name} - {names}",
            "",
            f"Cliente: {first.client.name}",
            f"Início da indisponibilidade: {timeutils.full(first.down_since, self.tz)}",
            f"Contato com o cliente: {timeutils.full(contacted_at, self.tz)} ({self.channel})",
            f"Duração até o momento: {timeutils.duration(now - first.down_since)}",
        ]
        if first.group is not None:
            lines.append(f"Causa provável: {first.group.cause_label}")
        for incident in incidents:
            lines += ["", f"Host {incident.host.key}", "  Validações:"]
            latest = {v.validator: v for v in incident.validations}
            lines += [f"  - {v.validator}: {v.status} ({v.detail})" for v in latest.values()]
            lines.append("  Histórico:")
            for h in incident.history:
                lines.append(f"  - {timeutils.full(h.at, self.tz)} {h.to_state}: {h.reason}")
        return "\n".join(lines)
