"""Formatação de datas e durações para exibição no fuso local."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def hm(moment: datetime, tz: ZoneInfo, reference: datetime | None = None) -> str:
    """``14h30``; inclui a data quando ``reference`` cai em outro dia local."""
    local = moment.astimezone(tz)
    text = f"{local:%H}h{local:%M}"
    if reference is not None and reference.astimezone(tz).date() != local.date():
        return f"{text} de {local:%d/%m}"
    return text


def full(moment: datetime | None, tz: ZoneInfo) -> str:
    return "-" if moment is None else f"{moment.astimezone(tz):%d/%m/%Y %H:%M:%S}"


def duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest}min"
    return f"{hours}h{rest:02d}min" if rest else f"{hours}h"


def greeting(moment: datetime, tz: ZoneInfo) -> str:
    hour = moment.astimezone(tz).hour
    if 5 <= hour < 12:
        return "Bom dia"
    if 12 <= hour < 18:
        return "Boa tarde"
    return "Boa noite"
