"""Dados trocados com os provedores externos. Não dependem do banco."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple

from noc_automation.domain.enums import CauseType, CheckStatus, HostState, StateType, Verdict


class HostKey(NamedTuple):
    """Um host só é único dentro do seu site de monitoramento."""

    site: str
    name: str

    def __str__(self) -> str:
        return f"{self.site}/{self.name}"


@dataclass(frozen=True)
class Comment:
    author: str
    text: str
    created_at: datetime


@dataclass(frozen=True)
class Downtime:
    author: str
    comment: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Acknowledgement:
    author: str
    comment: str


@dataclass(frozen=True)
class SiteStatus:
    name: str
    alive: bool
    detail: str = ""


@dataclass(frozen=True)
class HostSnapshot:
    """Estado de um host no instante da consulta.

    ``down_since`` é o início da perda contínua de comunicação (o host não voltou a UP
    desde então); difere de ``state_since`` quando ele alterna entre DOWN e UNREACHABLE.
    """

    key: HostKey
    state: HostState
    state_type: StateType
    state_since: datetime
    last_check: datetime
    down_since: datetime | None = None
    is_flapping: bool = False
    downtime: Downtime | None = None
    acknowledgement: Acknowledgement | None = None
    parents: tuple[str, ...] = ()
    comments: tuple[Comment, ...] = ()
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.is_out and self.down_since is None:
            raise ValueError(f"{self.key}: host indisponível sem horário de início da queda")

    @property
    def is_out(self) -> bool:
        return self.state is not HostState.UP and self.state_type is StateType.HARD


@dataclass(frozen=True)
class IndHostInfo:
    tag: str | None
    tag_changed_at: datetime | None = None
    comments: tuple[Comment, ...] = ()
    manual_attendance: str | None = None


@dataclass(frozen=True)
class ProbeResult:
    status: CheckStatus
    detail: str = ""


@dataclass(frozen=True)
class ValidatorResult:
    validator: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True)
class Cause:
    """Causa provável de uma queda. ``certain=False`` exige análise humana."""

    type: CauseType
    label: str
    root: HostKey | None = None
    certain: bool = True

    @property
    def is_shared(self) -> bool:
        return self.type is not CauseType.HOST


@dataclass(frozen=True)
class Assessment:
    verdict: Verdict
    reason: str
    cause: Cause | None = None
    results: tuple[ValidatorResult, ...] = ()
