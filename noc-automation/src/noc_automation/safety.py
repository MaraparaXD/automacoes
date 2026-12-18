"""Travas que impedem qualquer operação real nesta versão.

São independentes entre si:

1. ``SIMULATION_ONLY`` é uma constante de código. Nenhuma variável de ambiente a altera.
2. ``assert_simulation_only`` recusa a inicialização se a configuração pedir algo real.
3. ``require_simulated`` é chamada antes de cada escrita e só aceita provedores simulados ou
   autorizados por código com ``authorize_lab_provider``. O pacote nunca a chama: quem usa é
   o laboratório (``infra/local``), que só envia para um número de teste.
4. ``install_network_guard`` bloqueia conexões de rede no processo inteiro.
"""

from __future__ import annotations

import sys
from typing import Final
from weakref import WeakSet

from noc_automation.config import Settings

SIMULATION_ONLY: Final = True

_BLOCKED_EVENTS = frozenset(
    {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}
)
_guard_installed = False
_lab_providers: WeakSet[object] = WeakSet()


class SafetyError(RuntimeError):
    """A operação violaria o modo de simulação."""


def assert_simulation_only(settings: Settings) -> None:
    problems: list[str] = []
    if settings.app_env != "simulation":
        problems.append(f"APP_ENV={settings.app_env} (esperado: simulation)")
    if not settings.dry_run:
        problems.append("DRY_RUN=false")
    for name in ("enable_real_notifications", "enable_checkmk_writes", "enable_ind_writes"):
        if getattr(settings, name):
            problems.append(f"{name.upper()}=true")
    for name in (
        "checkmk_provider",
        "ind_provider",
        "whatsapp_provider",
        "probe_provider",
        "alert_provider",
    ):
        value = getattr(settings, name)
        if value != "mock":
            problems.append(f"{name.upper()}={value} (somente 'mock' existe)")
    if problems:
        raise SafetyError(
            "Esta versão opera exclusivamente em simulação. Configuração recusada: "
            + "; ".join(problems)
        )


def authorize_lab_provider(provider: object) -> None:
    """Libera UM objeto para operações reais de teste. Nenhuma configuração chega até aqui."""
    _lab_providers.add(provider)


def require_simulated(provider: object) -> None:
    if provider in _lab_providers:
        return
    if SIMULATION_ONLY and getattr(provider, "simulated", False) is not True:
        raise SafetyError(f"Provedor não simulado recusado: {type(provider).__name__}")


def _network_hook(event: str, _args: tuple) -> None:
    if event in _BLOCKED_EVENTS:
        raise SafetyError(f"Acesso à rede bloqueado no modo simulação ({event})")


def install_network_guard() -> None:
    """Bloqueia a rede no processo. Audit hooks não podem ser removidos."""
    global _guard_installed
    if not _guard_installed:
        sys.addaudithook(_network_hook)
        _guard_installed = True
