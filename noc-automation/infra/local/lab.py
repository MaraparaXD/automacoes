"""Laboratório local com Checkmk 2.5 e hosts fictícios monitorados pelo agente.

python infra/local/lab.py subir              cria e configura tudo (pode ser repetido)
python infra/local/lab.py situacao           mostra o estado dos hosts no Checkmk
python infra/local/lab.py derrubar ALVO      para um host ou todos os de um cliente
python infra/local/lab.py recuperar ALVO     religa o host ou o cliente
python infra/local/lab.py parar              desliga o laboratório e preserva os dados
python infra/local/lab.py apagar             remove containers e dados do laboratório

ALVO é o nome de um host (cliente02-srv01) ou o prefixo de um cliente (cliente01).
"""

import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
SITE = "noc"
TYPE_LABEL = "noc/tipo"
WEB_URL = f"http://localhost:8080/{SITE}/"
API_URL = f"http://127.0.0.1:8080/{SITE}/check_mk/api/1.0"
STATES = {0: "UP", 1: "DOWN", 2: "UNREACHABLE"}


@dataclass(frozen=True)
class LabHost:
    ip: str
    client: str | None = None  # grupo de contato no Checkmk
    type: str = "servidor"
    parents: tuple[str, ...] = ()


# Nomes e IPs iguais aos do docker-compose.yml.
HOSTS = {
    "srv-demo-01": LabHost("172.30.77.10"),
    "cliente01-fw01": LabHost("172.30.77.11", "cliente01", "firewall"),
    "cliente01-srv01": LabHost("172.30.77.12", "cliente01", parents=("cliente01-fw01",)),
    "cliente01-srv02": LabHost("172.30.77.13", "cliente01", parents=("cliente01-fw01",)),
    "cliente02-srv01": LabHost("172.30.77.21", "cliente02"),
    "cliente03-srv01": LabHost("172.30.77.31", "cliente03"),
    "cliente04-srv01": LabHost("172.30.77.41", "cliente04"),
}


def admin_password() -> str:
    if not ENV_FILE.exists():
        ENV_FILE.write_text(f"CMK_PASSWORD={secrets.token_urlsafe(18)}\n", encoding="ascii")
    return ENV_FILE.read_text(encoding="ascii").split("=", 1)[1].strip()


def compose(*args: str, capture: bool = False, **kwargs) -> str:
    result = subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        check=True,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE if capture else None,
        **kwargs,
    )
    return result.stdout or ""


def api(method: str, path: str, body: dict | None = None, ok: tuple[int, ...] = (200, 204)):
    """Chama a API REST e devolve (status, corpo). Status fora de `ok` é erro."""
    request = urllib.request.Request(
        API_URL + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer cmkadmin {admin_password()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "If-Match": "*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:  # nosec B310 (http em loopback fixo)
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    if status not in ok:
        raise SystemExit(f"API do Checkmk: {method} {path} -> {status}: {raw[:500].decode()}")
    return status, json.loads(raw) if raw[:1] == b"{" else {}


def wait_for_site() -> None:
    print("Aguardando o Checkmk iniciar (a primeira vez demora mais)...")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        try:
            if api("GET", "/version", ok=(200, 401, 404, 500, 502, 503))[0] == 200:
                return
        except OSError:
            pass
        time.sleep(3)
    raise SystemExit("O Checkmk não respondeu em 5 minutos. Veja: docker compose logs checkmk")


def start_hosts() -> None:
    (ROOT / ".build").mkdir(exist_ok=True)
    agents = f"/omd/sites/{SITE}/share/check_mk/agents"
    package = compose(
        "exec", "-T", "checkmk", "sh", "-c", f"ls {agents}/check-mk-agent_*_all.deb", capture=True
    ).strip()
    compose("cp", "-L", f"checkmk:{package}", ".build/agent.deb")
    compose("build", "--quiet", next(iter(HOSTS)))  # a imagem é a mesma para todos
    compose("up", "-d", "--no-build", *HOSTS)


def contact_groups() -> dict[str, str]:
    """Grupos já existentes, pelo nome em minúsculas."""
    _, found = api("GET", "/domain-types/contact_group_config/collections/all")
    return {group["id"].lower(): group["id"] for group in found["value"]}


USERS_FILE = ROOT.parents[1] / "secrets" / "checkmk-usuarios.env"


def client_phone(index: int) -> str:
    """Telefone fictício (DDD 00) do cliente de número ``index`` (1, 2, ...), nunca discável."""
    return f"+55009{index:08d}"


def tester_phone() -> str | None:
    """Número de teste do dono do laboratório (``WHATSAPP_TEST_NUMBER``), se já preenchido.

    Ele vale como "Pager address" dos usuários dos clientes: assim quem valida o laboratório
    recebe as mensagens de todos os clientes no próprio WhatsApp. O número fica só em ``secrets/``.
    """
    file = ROOT.parents[1] / "secrets" / "whatsapp.env"
    if not file.exists():
        return None
    for line in file.read_text(encoding="utf-8").splitlines():
        if line.startswith("WHATSAPP_TEST_NUMBER="):
            digits = "".join(ch for ch in line.split("=", 1)[1] if ch.isdigit())
            return f"+{digits}" if digits else None
    return None


def create_client_users() -> None:
    """Um usuário do Checkmk por cliente: vê só os hosts do seu grupo e guarda o telefone
    (``Pager address``) que a automação usa para diferenciar os clientes.

    As senhas são geradas na primeira criação e guardadas em ``secrets/`` (fora do Git).
    Um usuário que já existe não é alterado.
    """
    groups = sorted(g for g in contact_groups().values() if g.startswith("cliente"))
    kept = {}
    if USERS_FILE.exists():
        for line in USERS_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                kept[key.strip()] = value.strip()
    for number, group in enumerate(groups, start=1):
        phone = tester_phone() or client_phone(number)
        status, current = api("GET", f"/objects/user_config/{group}", ok=(200, 404))
        if status == 200:
            if current["extensions"].get("pager_address") != phone:
                api("PUT", f"/objects/user_config/{group}", {"pager_address": phone})
                print(f"Usuário {group}: Pager address atualizado.")
            continue
        password = secrets.token_urlsafe(18)
        api(
            "POST",
            "/domain-types/user_config/collections/all",
            {
                "username": group,
                "fullname": f"Cliente Teste {group[-2:]}",
                "auth_option": {"auth_type": "password", "password": password},
                "disable_login": False,
                "contact_options": {"email": f"{group}@example.invalid"},
                "pager_address": phone,
                "roles": ["user"],
                "contactgroups": [group],
            },
        )
        kept[group.upper()] = password
        print(f"Usuário {group} criado (grupo de contato {group}).")
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.write_text(
        "# Senhas dos usuários dos clientes no Checkmk. NAO versionar.\n"
        + "".join(f"{key}={value}\n" for key, value in sorted(kept.items())),
        encoding="utf-8",
    )


def client_phones() -> dict[str, str]:
    """Telefone (``Pager address``) de cada usuário de cliente, pelo nome do grupo."""
    _, found = api("GET", "/domain-types/user_config/collections/all")
    phones = {}
    for user in found["value"]:
        extension = user["extensions"]
        if extension.get("pager_address"):
            phones[user["id"]] = extension["pager_address"]
    return phones


def create_missing_hosts() -> None:
    groups = contact_groups()
    for client in sorted({h.client for h in HOSTS.values() if h.client} - groups.keys()):
        api(
            "POST",
            "/domain-types/contact_group_config/collections/all",
            {"name": client, "alias": f"Cliente Teste {client[-2:]}"},
        )
        groups[client] = client
    for name, host in HOSTS.items():
        if api("GET", f"/objects/host_config/{name}", ok=(200, 404))[0] == 200:
            continue
        attributes: dict = {
            "ipaddress": host.ip,
            "alias": f"{name} (fictício)",
            "labels": {TYPE_LABEL: host.type},
        }
        if host.parents:
            attributes["parents"] = list(host.parents)
        if host.client:
            attributes["contactgroups"] = {"groups": [groups[host.client]], "use": True}
        api(
            "POST",
            "/domain-types/host_config/collections/all",
            {"folder": "/", "host_name": name, "attributes": attributes},
        )
        print(f"Host {name} cadastrado.")


def activate() -> None:
    api(
        "POST",
        "/domain-types/activation_run/actions/activate-changes/invoke",
        {"redirect": False, "sites": [SITE], "force_foreign_changes": False},
        ok=(200, 422),  # 422: nada a ativar
    )
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        _, runs = api("GET", "/domain-types/activation_run/collections/running")
        if not any(run["extensions"]["is_running"] for run in runs["value"]):
            return
        time.sleep(1)
    raise SystemExit("A ativação das mudanças não terminou em 90 segundos.")


def register_agent(name: str) -> None:
    status = compose("exec", "-T", name, "cmk-agent-ctl", "status", capture=True)
    if f"/{SITE}" in status:
        return
    # A senha entra pela variável de ambiente, para não aparecer na lista de processos do PC.
    compose(
        "exec", "-T", "-e", "CMK_PASSWORD", name, "sh", "-c",
        f"cmk-agent-ctl register --trust-cert --hostname {name} --server checkmk:8000 "
        f'--site {SITE} --user cmkadmin --password "$CMK_PASSWORD"',
        capture=True,
        env={**os.environ, "CMK_PASSWORD": admin_password()},
    )  # fmt: skip
    print(f"Agente de {name} registrado.")


def discover_services(name: str) -> None:
    # "fix_all" é síncrono, mas o agente leva alguns segundos para assumir o registro TLS
    # e, até lá, a descoberta volta vazia.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        _, result = api(
            "POST",
            "/domain-types/service_discovery_run/actions/start/invoke",
            {"host_name": name, "mode": "fix_all"},
        )
        if result["extensions"]["check_table"]:
            return
        time.sleep(3)
    raise SystemExit(f"O agente não respondeu em 90 segundos. Veja: docker compose logs {name}")


def up() -> None:
    admin_password()
    compose("up", "-d", "checkmk")
    wait_for_site()
    start_hosts()
    create_missing_hosts()
    create_client_users()
    activate()
    for name in HOSTS:
        register_agent(name)
    for name in HOSTS:
        discover_services(name)
    activate()
    time.sleep(5)
    show_status()
    print(f"\nInterface: {WEB_URL}  usuário cmkadmin, senha em {ENV_FILE}")


def host_states(*columns: str) -> dict[str, dict]:
    """Estado atual de todos os hosts do Checkmk. Somente leitura."""
    query = "&".join(f"columns={c}" for c in ("name", "state", "has_been_checked", *columns))
    _, found = api("GET", f"/domain-types/host/collections/all?{query}")
    return {host["extensions"]["name"]: host["extensions"] for host in found["value"]}


def show_status() -> None:
    states = host_states("plugin_output", "num_services", "num_services_ok")
    for name, host in sorted(states.items()):
        state = STATES.get(host["state"], "?") if host["has_been_checked"] else "PENDENTE"
        services = f"{host['num_services_ok']}/{host['num_services']}"
        print(f"{name:<16} {state:<12} serviços OK {services:<5} {host['plugin_output']}")


def targets(target: str) -> list[str]:
    found = [name for name in HOSTS if name == target or name.startswith(f"{target}-")]
    if not found:
        raise SystemExit(f"Alvo desconhecido: {target}. Hosts: {', '.join(HOSTS)}")
    return found


def wait_until(names: list[str], *, up: bool) -> None:
    print("Aguardando o Checkmk perceber a mudança...")
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        states = host_states()
        if all((states[name]["state"] == 0) is up for name in names):
            break
        time.sleep(3)
    show_status()


def bring_down(target: str) -> None:
    names = targets(target)
    compose("stop", *names)
    wait_until(names, up=False)


def recover(target: str) -> None:
    names = targets(target)
    compose("start", *names)
    wait_until(names, up=True)


COMMANDS = {
    "subir": up,
    "situacao": show_status,
    "usuarios": lambda: (create_client_users(), activate()),
    "parar": lambda: compose("stop"),
    "apagar": lambda: compose("down", "--volumes", "--rmi", "local"),
}
TARGET_COMMANDS = {"derrubar": bring_down, "recuperar": recover}


def main(args: list[str]) -> None:
    try:
        match args:
            case [command] if command in COMMANDS:
                COMMANDS[command]()
            case [command, target] if command in TARGET_COMMANDS:
                TARGET_COMMANDS[command](target)
            case _:
                raise SystemExit(__doc__)
    except subprocess.CalledProcessError as error:
        command = " ".join(error.cmd[1:4])
        raise SystemExit(f"Falhou: docker {command} (código {error.returncode})") from None


if __name__ == "__main__":
    main(sys.argv[1:])
