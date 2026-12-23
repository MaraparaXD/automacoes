import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from noc_automation import timeutils
from noc_automation.clock import VirtualClock
from noc_automation.config import Settings
from noc_automation.domain.enums import CauseType, HostType
from noc_automation.domain.models import Cause, HostKey
from noc_automation.inventory import Inventory, load_inventory
from noc_automation.logging_setup import mask_contact, redact, setup_logging
from noc_automation.services.contact import next_contact_window
from noc_automation.services.messages import (
    ClientIsolationError,
    MessageBuilder,
    MessageTemplates,
    TemplateError,
)

TZ = ZoneInfo("America/Sao_Paulo")


def local(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=TZ)


# --- Datas --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hour", "expected"),
    [(4, "Boa noite"), (5, "Bom dia"), (11, "Bom dia"), (12, "Boa tarde"),
     (17, "Boa tarde"), (18, "Boa noite"), (23, "Boa noite")],
)  # fmt: skip
def test_greeting_uses_local_time(hour, expected):
    moment = local(f"2026-03-10T{hour:02d}:00").astimezone(UTC)
    assert timeutils.greeting(moment, TZ) == expected


def test_time_includes_date_only_on_another_day():
    fall, now = local("2026-03-09T23:50"), local("2026-03-10T00:10")
    assert timeutils.hm(fall, TZ, now) == "23h50 de 09/03"
    assert timeutils.hm(fall, TZ, fall) == "23h50"


@pytest.mark.parametrize(
    ("minutes", "text"), [(0, "0min"), (59, "59min"), (300, "5h"), (315, "5h15min")]
)
def test_duration(minutes, text):
    assert timeutils.duration(timedelta(minutes=minutes)) == text


def test_virtual_clock_rejects_naive_and_backwards():
    with pytest.raises(ValueError):
        VirtualClock(datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        VirtualClock(datetime(2026, 1, 1, tzinfo=UTC)).advance(timedelta(seconds=-1))


# --- Janela de contato --------------------------------------------------------------------


def window(now: str, start="08:00", end="18:00", days=(0, 1, 2, 3, 4)) -> datetime | None:
    client = SimpleNamespace(contact_start=start, contact_end=end, contact_days=list(days))
    result = next_contact_window(client, local(now), TZ)
    return result and result.astimezone(TZ)


def test_contact_window():
    assert window("2026-03-10T14:30") == local("2026-03-10T14:30")  # terça, aberto
    assert window("2026-03-10T07:59") == local("2026-03-10T08:00")  # antes de abrir
    assert window("2026-03-10T18:00") == local("2026-03-11T08:00")  # fim exclusivo
    assert window("2026-03-13T19:00") == local("2026-03-16T08:00")  # sexta para segunda
    assert window("2026-03-10T14:30", days=()) is None


def test_contact_window_across_midnight():
    assert window("2026-03-11T02:00", "22:00", "06:00", [1]) == local("2026-03-11T02:00")
    assert window("2026-03-11T22:30", "22:00", "06:00", [1]) == local("2026-03-17T22:00")
    assert window("2026-03-15T23:59", "00:00", "24:00", range(7)) == local("2026-03-15T23:59")


# --- Mensagens ----------------------------------------------------------------------------


def incident(name: str, client_id: int = 1, host_type=HostType.GENERIC, down="2026-03-10T14:30"):
    host = SimpleNamespace(name=name, key=HostKey("s", name), host_type=host_type)
    return SimpleNamespace(host=host, client_id=client_id, down_since=local(down))


CLIENT = SimpleNamespace(id=1, code="X", name="Empresa Fictícia")
NOW = local("2026-03-10T14:45")


@pytest.fixture
def builder():
    return MessageBuilder(MessageTemplates(), Settings())


def test_generic_message_matches_the_specification(builder):
    cause = Cause(CauseType.HOST, "host srv", HostKey("s", "srv"))
    assert builder.client_message(CLIENT, cause, [incident("srv")], NOW) == (
        "Boa tarde, tudo bem?\n\n"
        "Aqui é a equipe de monitoramento da Empresa Fictícia.\n\n"
        "Identificamos que o monitoramento perdeu comunicação com o servidor srv desde as "
        "14h30.\n\n"
        "Poderiam verificar, por gentileza, se o equipamento está ligado e se houve alguma "
        "queda de energia, oscilação de internet ou manutenção nesse período?"
    )


def test_each_host_type_has_its_own_message(builder):
    cause = Cause(CauseType.HOST, "host srv", HostKey("s", "srv"))
    texts = {
        builder.client_message(CLIENT, cause, [incident("srv", host_type=t)], NOW) for t in HostType
    }
    assert len(texts) == len(HostType)


def test_external_message_never_mixes_clients(builder):
    cause = Cause(CauseType.VPN, "VPN")
    mixed = [incident("a", client_id=1), incident("b", client_id=2)]
    with pytest.raises(ClientIsolationError):
        builder.client_message(CLIENT, cause, mixed, NOW)


def test_long_host_list_is_truncated(builder):
    hosts = [incident(f"h{i:02d}") for i in range(35)]
    text = builder.client_message(CLIENT, Cause(CauseType.VPN, "VPN"), hosts, NOW)
    assert "35 equipamentos" in text and "- e mais 5" in text


def test_host_name_with_braces_is_not_interpreted(builder):
    cause = Cause(CauseType.HOST, "h", HostKey("s", "{empresa}"))
    assert "{empresa}" in builder.client_message(CLIENT, cause, [incident("{empresa}")], NOW)


def test_custom_template_overrides_only_given_keys(tmp_path):
    path = tmp_path / "t.toml"
    path.write_text('[host]\nGENERIC = "Olá {cliente}: {hostname}"', encoding="utf-8")
    templates = MessageTemplates(path)
    assert templates.host["GENERIC"] == "Olá {cliente}: {hostname}"
    assert templates.host["FIREWALL"] == MessageTemplates().host["FIREWALL"]


@pytest.mark.parametrize(
    "text",
    ['[host]\nGENERIC = "{inexistente}"', '[host]\nGENERIC = "{}"', '[host]\nGENERIC = "{"',
     '[host]\nOUTRO = "x"', '[outra]\nx = "y"'],
)  # fmt: skip
def test_invalid_template_is_rejected_at_startup(tmp_path, text):
    path = tmp_path / "t.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(TemplateError):
        MessageTemplates(path)


# --- Configuração e cadastro --------------------------------------------------------------


def test_env_example_is_valid_and_matches_defaults():
    from pathlib import Path

    example = Path(__file__).parents[1] / ".env.example"
    assert Settings(_env_file=example) == Settings()
    names = {
        line.split("=")[0]
        for line in example.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    }
    assert names == {name.upper() for name in Settings.model_fields}


@pytest.mark.parametrize(
    "values", [{"timezone": "Marte/Base"}, {"check_interval_seconds": 0}, {"log_level": "X"}]
)
def test_invalid_settings_are_rejected(values):
    with pytest.raises(ValidationError):
        Settings(**values)


def test_demo_inventory_is_fictitious():
    inventory = load_inventory()
    assert len([h for h in inventory.hosts if h.client == "AURORA"]) == 20
    assert all(c.phone is None or c.phone.startswith("+55009") for c in inventory.clients)
    assert all(c.group_ref is None or "ficticio" in c.group_ref for c in inventory.clients)


def test_inventory_rejects_broken_references():
    base = {"sites": [{"name": "s"}], "clients": [{"code": "c", "name": "C"}]}
    for host in (
        {"name": "h", "site": "x", "client": "c"},
        {"name": "h", "site": "s", "client": "x"},
        {"name": "h", "site": "s", "client": "c", "parents": ["p"]},
    ):
        with pytest.raises(ValidationError):
            Inventory.model_validate({**base, "hosts": [host]})


# --- Logs ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["password=abc123", "token: abc123", '{"api_key": "abc123"}',
     "Authorization: Bearer automation abc123", "postgresql://user:abc123@host/db"],
)  # fmt: skip
def test_secrets_are_redacted(text):
    assert "abc123" not in redact(text)


def test_phone_is_masked_and_times_are_kept():
    assert redact("para +5500900000003") == "para ***0003"
    assert mask_contact("grupo-ficticio-0001") == "***0001"
    text = "10/03/2026 14:30:00 ciclo 20260310T173000-ab12cd"
    assert redact(text) == text


def test_json_log_is_structured_and_rotates(tmp_path):
    settings = Settings(log_dir=tmp_path, log_max_bytes=10_000, log_backup_count=2)
    setup_logging(settings, VirtualClock(NOW), console=None, filename="t.log")
    logger = logging.getLogger("noc_automation.test")
    for _ in range(300):
        logger.info("ligar para +5500900000003", extra={"event": "x", "incident_id": 7})
    files = sorted(p.name for p in tmp_path.glob("t.log*"))
    setup_logging(settings, VirtualClock(NOW), console=None, filename=None)
    assert files == ["t.log", "t.log.1", "t.log.2"]
    entry = json.loads((tmp_path / "t.log.1").read_text(encoding="utf-8").splitlines()[0])
    assert entry == {
        "ts": "2026-03-10T17:45:00+00:00",
        "level": "INFO",
        "message": "ligar para ***0003",
        "simulated": True,
        "event": "x",
        "incident_id": 7,
    }
