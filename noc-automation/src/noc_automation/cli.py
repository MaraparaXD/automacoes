"""Interface de linha de comando."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import timedelta
from pathlib import Path

from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from noc_automation import __version__, timeutils
from noc_automation.app import build_engine, build_service_world, run_service
from noc_automation.clock import SystemClock
from noc_automation.config import Settings
from noc_automation.db.database import LOCK_NAME, Database
from noc_automation.db.models import Client, CycleLock, Host, Incident, Interaction, Notification
from noc_automation.domain.enums import (
    CONFIRMED_STATUSES,
    IncidentState,
    NotificationKind,
    NotificationStatus,
)
from noc_automation.logging_setup import make_console, setup_logging
from noc_automation.safety import SafetyError, assert_simulation_only, install_network_guard
from noc_automation.services.context import Journal
from noc_automation.services.messages import TemplateError
from noc_automation.simulation.runner import run_scenario, scenario_database
from noc_automation.simulation.scenarios import SCENARIOS, find_scenario

EXIT_FAILURE = 1
EXIT_CONFIG = 2


class CliError(RuntimeError):
    pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="noc_automation",
        description="Automação de indisponibilidades para o NOC (somente simulação).",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True, metavar="comando")

    run = commands.add_parser("run", help="executa continuamente (uso com systemd)")
    run.add_argument("--max-cycles", type=int, help="encerra após N ciclos")
    commands.add_parser("run-once", help="executa um único ciclo")

    simulate = commands.add_parser("simulate", help="executa cenários com relógio virtual")
    simulate.add_argument("--scenario", help="nome ou número; sem a opção, executa todos")
    simulate.add_argument("--list", action="store_true", help="lista os cenários")
    simulate.add_argument("--verbose", action="store_true", help="exibe os logs ao executar todos")

    source = argparse.ArgumentParser(add_help=False)
    source.add_argument(
        "--scenario", help="consulta o banco gerado por um cenário, e não o do serviço"
    )
    incidents = commands.add_parser("incidents", help="consulta e administra ocorrências")
    actions = incidents.add_subparsers(dest="action", required=True, metavar="ação")
    listing = actions.add_parser("list", parents=[source], help="lista as ocorrências")
    listing.add_argument("--active", action="store_true", help="somente as não encerradas")
    listing.add_argument("--state", choices=[s.value for s in IncidentState], metavar="ESTADO")
    listing.add_argument("--client", help="código do cliente")
    show = actions.add_parser("show", parents=[source], help="exibe uma ocorrência")
    show.add_argument("id", type=int)
    for name, text in (
        ("release", "devolve à automação uma ocorrência em análise humana"),
        ("close", "encerra uma ocorrência em análise humana"),
    ):
        command = actions.add_parser(name, help=text)
        command.set_defaults(scenario=None)
        command.add_argument("id", type=int)
        command.add_argument("--reason", required=True, help="motivo, gravado na auditoria")
        command.add_argument("--analyst", required=True, help="quem tomou a decisão")

    commands.add_parser("status", parents=[source], help="situação atual da aplicação")
    report = commands.add_parser("report", parents=[source], help="relatório consolidado")
    report.add_argument("--output", type=Path, help="grava também em arquivo texto")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    console = make_console()
    try:
        settings = Settings()
        assert_simulation_only(settings)
    except ValidationError as exc:
        console.print("[bold red]Configuração inválida:[/]")
        for error in exc.errors():
            name = ".".join(str(p) for p in error["loc"]).upper()
            console.print(f"  {escape(name)}: {escape(error['msg'])}")
        return EXIT_CONFIG
    except SafetyError as exc:
        console.print(f"[bold red]{escape(str(exc))}[/]")
        return EXIT_CONFIG
    install_network_guard()
    try:
        return _COMMANDS[args.command](args, settings, console)
    except (CliError, TemplateError) as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        return EXIT_FAILURE


# --- Execução ------------------------------------------------------------------------------


def _run(args: argparse.Namespace, settings: Settings, console: Console) -> int:
    clock = SystemClock()
    setup_logging(settings, clock, console=console, filename="noc_automation.log")
    database = Database(settings.database_url)
    try:
        engine = build_engine(settings, clock, database, build_service_world(settings, clock))
        if args.command == "run":
            run_service(engine, settings.check_interval_seconds, args.max_cycles)
            return 0
        result = engine.run_cycle()
        console.print(f"Resultado: {result}")
        return 0 if result.executed and not result.errors else EXIT_FAILURE
    finally:
        database.dispose()


def _simulate(args: argparse.Namespace, settings: Settings, console: Console) -> int:
    if args.list:
        table = Table("Nº", "Cenário", "Descrição", title="Cenários de simulação")
        for s in SCENARIOS.values():
            table.add_row(f"{s.number:02d}", s.slug, s.title)
        console.print(table)
        return 0
    selected = list(SCENARIOS.values())
    if args.scenario:
        found = find_scenario(args.scenario)
        if found is None:
            raise CliError(f"Cenário desconhecido: {args.scenario}. Use 'simulate --list'.")
        selected = [found]
    single = len(selected) == 1
    terminal = console if single or args.verbose else None

    results = []
    for scenario in selected:
        result = run_scenario(
            settings,
            scenario,
            on_start=lambda clock: setup_logging(
                settings, clock, console=terminal, filename="simulation.log"
            ),
        )
        results.append(result)
        if single:
            console.print()
            for check in result.checks:
                mark = "[green]OK[/]    " if check.ok else "[bold red]FALHOU[/]"
                console.print(f"{mark} {escape(check.label)}")
    table = Table("Nº", "Cenário", "Mensagens", "Verificações", "Resultado", title="Simulação")
    for r in results:
        passed = sum(c.ok for c in r.checks)
        table.add_row(
            f"{r.scenario.number:02d}",
            r.scenario.title,
            str(r.messages),
            f"{passed}/{len(r.checks)}",
            "[green]OK[/]" if r.passed else "[bold red]FALHOU[/]",
        )
    console.print(table)
    if not single:
        for r in results:
            for check in r.checks:
                if not check.ok:
                    console.print(f"[red]{r.scenario.slug}: {escape(check.label)}[/]")
    slug = results[0].scenario.slug if single else "<cenário>"
    console.print(
        "Nenhuma operação real foi executada. Detalhes: "
        + escape(f"python -m noc_automation incidents list --scenario {slug}")
    )
    return 0 if all(r.passed for r in results) else EXIT_FAILURE


# --- Consultas -----------------------------------------------------------------------------


def _open_database(args: argparse.Namespace, settings: Settings) -> Database:
    if args.scenario is None:
        database = Database(settings.database_url)
        database.initialize()
        return database
    scenario = find_scenario(args.scenario)
    if scenario is None:
        raise CliError(f"Cenário desconhecido: {args.scenario}")
    path = scenario_database(settings, scenario.slug)
    if not path.exists():
        raise CliError(f"Cenário ainda não executado. Use 'simulate --scenario {scenario.slug}'.")
    return Database(f"sqlite:///{path.as_posix()}")


def _incidents(args: argparse.Namespace, settings: Settings, console: Console) -> int:
    database = _open_database(args, settings)
    try:
        with database.session() as session:
            if args.action == "list":
                _list_incidents(args, session, settings, console)
                return 0
            incident = session.get(Incident, args.id)
            if incident is None:
                raise CliError(f"Ocorrência #{args.id} não encontrada.")
            if args.action == "show":
                _show_incident(session, incident, settings, console)
            else:
                _decide_manually(args, session, incident)
                console.print(f"Ocorrência #{incident.id} agora em {incident.state}.")
            return 0
    finally:
        database.dispose()


def _list_incidents(
    args: argparse.Namespace, session: Session, settings: Settings, console: Console
) -> None:
    query = select(Incident).order_by(Incident.id)
    if args.active:
        query = query.where(Incident.closed_at.is_(None))
    if args.state:
        query = query.where(Incident.state == IncidentState(args.state))
    if args.client:
        query = query.join(Client, Incident.client_id == Client.id).where(
            Client.code == args.client.upper()
        )
    incidents = session.scalars(query).all()
    if not incidents:
        console.print("Nenhuma ocorrência encontrada.")
        if args.scenario is None:
            console.print(
                "Este é o banco do serviço. Para ver simulações, informe --scenario <cenário>."
            )
        return
    table = Table(
        "ID", "Host", "Site", "Cliente", "Estado", "Queda", "Contato", "Grupo", "Situação",
        title="Ocorrências (SIMULAÇÃO)",
    )  # fmt: skip
    for i in incidents:
        table.add_row(
            str(i.id),
            escape(i.host.name),
            escape(i.host.site.name),
            escape(i.client.name if i.client else "-"),
            i.state,
            _short(i.down_since, settings),
            _short(i.contacted_at, settings),
            str(i.group_id or "-"),
            escape(i.decision_reason or "-"),
        )
    console.print(table)


def _short(moment, settings: Settings) -> str:
    return "-" if moment is None else f"{moment.astimezone(settings.tz):%d/%m %H:%M}"


def _show_incident(
    session: Session, incident: Incident, settings: Settings, console: Console
) -> None:
    tz = settings.tz
    end = incident.recovered_at or incident.last_seen_down_at
    group = incident.group
    fields = {
        "Host": incident.host.key,
        "Cliente": incident.client.name if incident.client else "não identificado",
        "Estado": incident.state,
        "Situação": incident.decision_reason or "-",
        "Queda": timeutils.full(incident.down_since, tz),
        "Validação": timeutils.full(incident.validated_at, tz),
        "Contato": timeutils.full(incident.contacted_at, tz),
        "Normalização": timeutils.full(incident.recovered_at, tz),
        "Indisponibilidade": timeutils.duration(end - incident.down_since),
        "Grupo": f"#{group.id} {group.cause_label} ({len(group.incidents)} hosts)"
        if group
        else "-",
        "Tag anterior": incident.previous_tag or "-",
    }
    text = "\n".join(f"{name}: {escape(str(value))}" for name, value in fields.items())
    console.print(Panel(text, title=f"Ocorrência #{incident.id} (SIMULAÇÃO)", expand=False))

    history = Table("Horário", "De", "Para", "Motivo", "Autor", title="Histórico de estados")
    for h in incident.history:
        history.add_row(
            timeutils.full(h.at, tz), h.from_state or "-", h.to_state, escape(h.reason), h.actor
        )
    console.print(history)

    if incident.validations:
        table = Table("Horário", "Validador", "Resultado", "Detalhe", title="Validações")
        for v in incident.validations:
            table.add_row(timeutils.full(v.at, tz), v.validator, v.status, escape(v.detail))
        console.print(table)

    if incident.actions:
        table = Table("Ação", "Situação", "Tentativas", "Conteúdo", title="Ações no IND")
        for a in incident.actions:
            table.add_row(a.type, a.status, str(a.attempts), escape(a.value or "(sem tag)"))
        console.print(table)

    interaction = session.scalar(select(Interaction).where(Interaction.incident_id == incident.id))
    if interaction is not None:
        console.print(f"Interação: {interaction.result} via {interaction.channel}")

    related = {n.id: n for n in incident.notifications}
    if incident.contact is not None:
        related[incident.contact.id] = incident.contact
    for _, n in sorted(related.items()):
        when = n.delivered_at or n.sent_at or n.scheduled_for or n.created_at
        title = f"{n.kind} | {n.status} | {timeutils.full(when, tz)} | {n.recipient}"
        body = n.body or "(o texto é gerado no vencimento do prazo)"
        if n.ticket_suggestion:
            body += f"\n\n--- Sugestão de descrição do chamado ---\n{n.ticket_suggestion}"
        console.print(Panel(escape(body), title=title, expand=False))


def _decide_manually(args: argparse.Namespace, session: Session, incident: Incident) -> None:
    if incident.state is not IncidentState.MANUAL_REVIEW:
        raise CliError(
            f"Somente ocorrências em MANUAL_REVIEW aceitam esta ação (atual: {incident.state})."
        )
    clock = SystemClock()
    journal = Journal(clock)
    actor = f"analista:{args.analyst}"
    if args.action == "close":
        journal.transition(incident, IncidentState.CLOSED, args.reason, actor)
        incident.closed_at = clock.now()
    else:
        journal.transition(incident, IncidentState.VALIDATING, args.reason, actor)
        incident.review_round += 1
        incident.validation_attempts = 0
        # O analista assume que uma entrega não confirmada não chegou ao cliente.
        for notification in incident.notifications:
            if notification.status is NotificationStatus.UNKNOWN:
                notification.status = NotificationStatus.FAILED
    decision = "MANUAL_CLOSE" if args.action == "close" else "MANUAL_RELEASE"
    incident.decision_code, incident.decision_reason = decision, args.reason
    journal.audit(session, decision, args.reason, incident, actor=actor)
    try:
        session.commit()
    except StaleDataError as exc:
        raise CliError("O serviço alterou a ocorrência neste instante. Tente novamente.") from exc


def _status(args: argparse.Namespace, settings: Settings, console: Console) -> int:
    database = _open_database(args, settings)
    try:
        with database.session() as session:
            lock = session.get(CycleLock, LOCK_NAME)
            active = session.scalars(select(Incident).where(Incident.closed_at.is_(None))).all()
            states = Counter(i.state for i in active)
            lines = [
                "Modo: SIMULAÇÃO (nenhuma operação real é possível nesta versão)",
                f"Banco: {escape(database.display_url)}",
                f"Último ciclo: {timeutils.full(lock and lock.last_finished_at, settings.tz)}",
                f"Resultado: {escape((lock and lock.last_result) or '-')}",
                f"Ciclo em execução: {'sim' if lock and lock.owner else 'não'}",
                f"Intervalo configurado: {settings.check_interval_seconds}s",
                f"Ocorrências ativas: {len(active)}",
                *(f"  {state}: {count}" for state, count in sorted(states.items())),
            ]
            console.print(Panel("\n".join(lines), title=escape(settings.app_name), expand=False))
        return 0
    finally:
        database.dispose()


def _report(args: argparse.Namespace, settings: Settings, console: Console) -> int:
    database = _open_database(args, settings)
    try:
        with database.session() as session:
            renderables = _report_content(session, settings)
        for item in renderables:
            console.print(item)
        if args.output:
            with args.output.open("w", encoding="utf-8") as file:
                writer = Console(file=file, width=120, highlight=False)
                for item in renderables:
                    writer.print(item)
            console.print(f"Relatório gravado em {escape(str(args.output))}")
        return 0
    finally:
        database.dispose()


def _report_content(session: Session, settings: Settings) -> list:
    incidents = session.scalars(select(Incident)).all()
    notifications = session.scalars(select(Notification)).all()
    sent = Counter(n.kind for n in notifications if n.status in CONFIRMED_STATUSES)
    closed = [i for i in incidents if i.duration_seconds is not None]
    average = (
        timeutils.duration(timedelta(seconds=sum(i.duration_seconds for i in closed) / len(closed)))
        if closed
        else "-"
    )
    contacted = sum(i.contacted_at is not None for i in incidents)
    lines = [
        f"Hosts cadastrados: {len(session.scalars(select(Host)).all())}",
        f"Ocorrências: {len(incidents)} ({len(incidents) - len(closed)} sem normalização)",
        f"Duração média das normalizadas: {average}",
        f"Ocorrências com cliente contatado: {contacted}",
        f"Mensagens simuladas ao cliente: {sent[NotificationKind.CLIENT_CONTACT]}",
        f"Alertas para abertura de ticket: {sent[NotificationKind.FOLLOWUP]}",
        f"Encaminhamentos para análise humana: {sent[NotificationKind.MANUAL_REVIEW]}",
        f"Alertas de site indisponível: {sent[NotificationKind.SITE_DOWN]}",
    ]
    content: list = [Panel("\n".join(lines), title="Relatório (SIMULAÇÃO)", expand=False)]
    by_client: dict[str, list[Incident]] = {}
    for incident in incidents:
        name = incident.client.name if incident.client else "não identificado"
        by_client.setdefault(name, []).append(incident)
    if by_client:
        table = Table("Cliente", "Ocorrências", "Ativas", "Contatadas", "Tempo total normalizado")
        for name, items in sorted(by_client.items()):
            total = timedelta(seconds=sum(i.duration_seconds or 0 for i in items))
            table.add_row(
                escape(name),
                str(len(items)),
                str(sum(i.closed_at is None for i in items)),
                str(sum(i.contacted_at is not None for i in items)),
                timeutils.duration(total),
            )
        content.append(table)
    return content


_COMMANDS = {
    "run": _run,
    "run-once": _run,
    "simulate": _simulate,
    "incidents": _incidents,
    "status": _status,
    "report": _report,
}
