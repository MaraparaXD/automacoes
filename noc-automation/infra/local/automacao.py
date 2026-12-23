"""NOC Automation observando o Checkmk do laboratório.

    python infra/local/automacao.py [--minutos 2] [--ticket-minutos 5] [--ciclos N]
                                    [--whatsapp] [--comentar]

Lê os hosts, quedas, manutenções, reconhecimentos e comentários do Checkmk local. Sem opções,
nada é enviado nem gravado fora daqui.

--whatsapp   envia as mensagens ao cliente E os alertas do NOC N1 pela API da Meta, TODOS para o
             seu número de teste (rótulos [TESTE - NOC-ATENDIMENTO] e [TESTE - NOC N1])
--comentar   grava os comentários e a tag do IND no host, no Checkmk do laboratório

Estado e razão de envios pertencem ao AMBIENTE (offline ou lab-real), não à combinação de opções:
ligar ou desligar --comentar nunca reenvia uma mensagem de uma ocorrência já atendida.

Cada host pertence ao cliente cujo grupo de contato está associado a ele no Checkmk. Hosts
sem cliente, ou com mais de um, são ignorados.
"""

import argparse
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import lab
from integracoes import (
    ALERT_LABEL,
    CLIENT_LABEL,
    CheckmkIndProvider,
    MetaMessenger,
    SendLedger,
    WhatsAppConfig,
    network_allowed,
)
from sondas import LabProbeProvider
from sqlalchemy import select

from noc_automation.app import build_engine, run_service
from noc_automation.clock import Clock, SystemClock
from noc_automation.config import Settings
from noc_automation.db.database import Database
from noc_automation.db.models import Notification
from noc_automation.domain.enums import HostState, HostType, NotificationKind, StateType
from noc_automation.domain.models import Acknowledgement, Comment, Downtime, HostKey
from noc_automation.inventory import ClientEntry, HostEntry, Inventory, SiteEntry
from noc_automation.logging_setup import make_console, setup_logging
from noc_automation.safety import SafetyError, authorize_lab_provider
from noc_automation.services.delivery import conversation_window_open
from noc_automation.simulation.world import SimulatedWorld

LAB_DATA = lab.ROOT.parents[1] / "data" / "laboratorio"
LAB_LOGS = lab.ROOT.parents[1] / "logs" / "laboratorio"
INTERNAL_GROUPS = {"all", "check-mk-notify"}
# entry_type dos comentários no Livestatus
USER_COMMENT = 1
ACK_COMMENT = 4
STATES = {0: HostState.UP, 1: HostState.DOWN, 2: HostState.UNREACHABLE}
COLUMNS = (
    "hard_state", "last_check", "last_state_change", "last_time_up", "is_flapping",
    "acknowledged", "comments_with_extra_info", "downtimes_with_extra_info",
    "scheduled_downtime_depth", "parents", "labels", "contact_groups",
)  # fmt: skip


def guard_network(event: str, args: tuple) -> None:
    """Recusa conexões, salvo com este computador ou com a Meta durante um envio."""
    if not network_allowed(event, args):
        raise SafetyError(f"Conexão bloqueada no laboratório ({event}: {args[-1]})")


def moment(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, UTC)


def environment_for(*, whatsapp: bool) -> str:
    """O ambiente depende do PROVEDOR de mensagens, nunca do conjunto de opções.

    ``offline``: mensagens simuladas, nada sai. ``lab-real``: WhatsApp real de teste. Todas as
    execuções do mesmo ambiente compartilham banco, trava de ciclo e razão de envios; assim
    nenhuma combinação de opções (``--comentar``, prazos) repete uma mensagem já enviada.
    """
    return "lab-real" if whatsapp else "offline"


def runtime_paths(*, whatsapp: bool, comentar: bool = False) -> tuple[Path, Path]:
    """Pastas de dados e de logs do ambiente. ``comentar`` não muda o ambiente."""
    environment = environment_for(whatsapp=whatsapp)
    return LAB_DATA / environment, LAB_LOGS / environment


def stable_reference(database: Database) -> Callable[[str], str]:
    """Identifica o FATO (tipo, cliente, hosts e início da queda), não a linha do banco.

    O razão de envios usa isso, e não o número da notificação, para que recriar o banco da
    aplicação ou trocar parâmetros não faça a mesma queda ser comunicada outra vez.
    """

    def resolve(reference: str) -> str:
        with database.session() as session:
            notification = session.scalar(select(Notification).where(Notification.key == reference))
            if notification is None or not notification.incidents:
                return reference
            facts = sorted(
                f"{i.host.name}@{i.down_since:%Y%m%dT%H%M%SZ}" for i in notification.incidents
            )
            client = notification.client.code if notification.client else "-"
            ref = f"{notification.kind}|{client}|{'+'.join(facts)}"
            if notification.kind in (NotificationKind.MANUAL_REVIEW, NotificationKind.FOLLOWUP):
                # Revisões e acompanhamentos podem se repetir para os mesmos hosts, com
                # numeração própria (rodada, sequência).
                ref += f"|{notification.key.rsplit(':', 1)[-1]}"
            return ref

    return resolve


def read_inventory() -> Inventory:
    """Monta clientes e hosts a partir do Checkmk.

    O telefone (fictício, DDD 00) vem do usuário de cada cliente.
    """
    _, found = lab.api("GET", "/domain-types/contact_group_config/collections/all")
    groups = {g["id"]: g["title"] for g in found["value"] if g["id"] not in INTERNAL_GROUPS}
    by_name = sorted(groups.items(), key=lambda item: item[0].lower())
    phones = lab.client_phones()  # "Pager address" do usuário de cada cliente no Checkmk
    clients = [
        ClientEntry(
            code=group.upper(),
            name=title,
            phone=phones.get(group) or lab.client_phone(number),
            auto_contact_allowed=True,
        )
        for number, (group, title) in enumerate(by_name, start=1)
    ]
    hosts, known = [], lab.host_states(*COLUMNS)
    for name, host in sorted(known.items()):
        owners = [g for g in host["contact_groups"] if g in groups]
        if len(owners) != 1:
            print(f"Ignorado: {name} ({'sem cliente' if not owners else 'mais de um cliente'})")
            continue
        firewall = host["labels"].get(lab.TYPE_LABEL) == "firewall"
        hosts.append(
            HostEntry(
                name=name,
                site=lab.SITE,
                client=owners[0].upper(),
                type=HostType.FIREWALL if firewall else HostType.GENERIC,
                parents=host["parents"],
                services=["cmk-agent-ctl"],  # processo que as sondas conferem em cada host
            )
        )
    return Inventory(
        sites=[SiteEntry(name=lab.SITE, alias="Checkmk do laboratório")],
        clients=clients,
        hosts=hosts,
    )


class CheckmkWorld(SimulatedWorld):
    """Mundo simulado cujo estado dos hosts é copiado do Checkmk do laboratório."""

    def __init__(self, inventory: Inventory, clock: Clock, state_file: Path) -> None:
        super().__init__(inventory, clock, state_file=state_file)
        self._refreshed_at = float("-inf")
        # Comentários existentes no Checkmk, sem os de reconhecimento e manutenção.
        self.live_comments: dict[HostKey, tuple[Comment, ...]] = {}

    def advance(self) -> None:
        # Chamado para os sites e para os hosts no mesmo ciclo: basta uma leitura.
        if time.monotonic() - self._refreshed_at < 2:
            return
        try:
            current = lab.host_states(*COLUMNS)
        except (OSError, SystemExit):
            self.sites_down.add(lab.SITE)
            return
        self.sites_down.discard(lab.SITE)
        for key, host in self.hosts.items():
            if (live := current.get(key.name)) is not None and live["has_been_checked"]:
                self._copy(host, live)
                self.live_comments[key] = tuple(
                    Comment(author, text, moment(created))
                    for _, author, text, kind, created in live["comments_with_extra_info"]
                    if kind == USER_COMMENT
                )
        self._refreshed_at = time.monotonic()

    @staticmethod
    def _copy(host, live: dict) -> None:
        host.state = STATES[live["state"]]
        # Enquanto o Checkmk ainda repete a verificação, a mudança não é definitiva.
        host.state_type = StateType.HARD if live["state"] == live["hard_state"] else StateType.SOFT
        host.state_since = moment(live["last_state_change"])
        # Último instante em que esteve UP: não muda durante a queda, mesmo que o host alterne
        # entre DOWN e UNREACHABLE, e por isso identifica a ocorrência.
        host.down_since = (
            None
            if host.state is HostState.UP
            else moment(live["last_time_up"] or live["last_state_change"])
        )
        host.frozen_at = moment(live["last_check"])
        host.flapping = bool(live["is_flapping"])
        host.acknowledgement = None
        if live["acknowledged"]:
            notes = [c for c in live["comments_with_extra_info"] if c[3] == ACK_COMMENT]
            author, text = (notes[-1][1], notes[-1][2]) if notes else ("desconhecido", "")
            host.acknowledgement = Acknowledgement(author, text)
        host.downtime = None
        if live["scheduled_downtime_depth"]:
            active = max(live["downtimes_with_extra_info"], key=lambda d: d[6])
            host.downtime = Downtime(active[1], active[2], moment(active[5]), moment(active[6]))


def main() -> int:
    parser = argparse.ArgumentParser(description="NOC Automation no laboratório Checkmk")
    parser.add_argument(
        "--minutos", type=int, default=15, help="queda mínima para o noc-atendimento contatar"
    )
    parser.add_argument(
        "--ticket-minutos",
        type=int,
        default=15,
        help="espera, após o contato, pelo aviso ao NOC N1 (15 + 15 = 30 min de queda)",
    )
    parser.add_argument("--ciclos", type=int, help="encerra após N ciclos")
    parser.add_argument(
        "--whatsapp", action="store_true", help="envia de verdade, só para o número de teste"
    )
    parser.add_argument(
        "--sondas-simuladas",
        action="store_true",
        help="não testa ping/agente/serviços por conta própria; usa o estado do Checkmk",
    )
    parser.add_argument(
        "--comentar", action="store_true", help="grava os comentários no Checkmk do laboratório"
    )
    args = parser.parse_args()
    config = WhatsAppConfig.load() if args.whatsapp else None
    data_dir, log_dir = runtime_paths(whatsapp=args.whatsapp, comentar=args.comentar)

    sys.addaudithook(guard_network)
    settings = Settings(
        down_threshold_minutes=args.minutos,
        followup_threshold_hours=args.ticket_minutos / 60,
        recovery_stable_minutes=1,
        validation_retry_minutes=1,
        contact_retry_minutes=1,
        check_interval_seconds=10,
        log_dir=log_dir,
        database_url=f"sqlite:///{(data_dir / 'noc.db').as_posix()}",
    )
    clock = SystemClock()
    setup_logging(
        settings,
        clock,
        console=make_console(),
        filename="laboratorio.log",
        simulated=not (args.whatsapp or args.comentar),
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    inventory = read_inventory()
    for client in inventory.clients:
        names = [h.name for h in inventory.hosts if h.client == client.code]
        print(f"{client.code} ({client.name}): {', '.join(names) or 'nenhum host'}")
    world = CheckmkWorld(inventory, clock, data_dir / "mundo.json")
    world.restore()
    database = Database(settings.database_url)
    replacements: dict = {"ind": CheckmkIndProvider(world, write=args.comentar)}
    if not args.sondas_simuladas:
        # Ping, agente e serviços testados de verdade, a partir da rede do laboratório.
        replacements["probes"] = LabProbeProvider()
    if config is not None:
        names = {c.phone: c.name for c in inventory.clients}
        ledger = SendLedger(data_dir / "ledger.db", environment_for(whatsapp=True))
        resolve = stable_reference(database)

        def window_open() -> bool:
            with database.session() as session:
                return conversation_window_open(session, config.test_number, clock.now())

        # Clientes e NOC N1 usam o mesmo razão e o mesmo destino, com rótulos diferentes. Uma
        # falha do canal do NOC N1 NÃO gera novo alerta: segue o limite de tentativas e,
        # esgotado, vai para a revisão humana (log e auditoria).
        replacements |= {
            "whatsapp": MetaMessenger(
                config, names, ledger, label=CLIENT_LABEL, kind="client",
                resolve_ref=resolve, window_open=window_open,
            ),
            "alerts": MetaMessenger(
                config, names, ledger, label=ALERT_LABEL, kind="noc-n1",
                resolve_ref=resolve, window_open=window_open,
            ),
        }  # fmt: skip
        print(
            "WhatsApp REAL ligado: clientes e NOC N1 recebem apenas no número "
            f"{config.masked_number}."
        )
    else:
        print("WhatsApp simulado: nada será enviado.")
    if args.comentar:
        print("Comentários e tag serão gravados no Checkmk do laboratório.")
    for provider in replacements.values():
        authorize_lab_provider(provider)
    try:
        engine = build_engine(settings, clock, database, world, **replacements)
        run_service(engine, settings.check_interval_seconds, args.ciclos)
    finally:
        database.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main())
