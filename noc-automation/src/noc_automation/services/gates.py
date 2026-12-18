"""Condições que impedem a automação de agir sobre uma queda."""

from __future__ import annotations

import re
from typing import NamedTuple

from noc_automation.config import Settings
from noc_automation.domain.models import HostSnapshot, IndHostInfo
from noc_automation.services.context import CycleContext
from noc_automation.timeutils import hm

_CONTACT_COMMENT = re.compile(r"contato\b.*\b(whatsapp|zap)\b", re.IGNORECASE | re.DOTALL)


class Gate(NamedTuple):
    code: str
    reason: str


def monitoring_gate(ctx: CycleContext, snap: HostSnapshot, settings: Settings) -> Gate | None:
    site = snap.key.site
    if not ctx.site_alive(site):
        return Gate("SITE_UNAVAILABLE", f"site {site} indisponível; dados não confiáveis")
    if ctx.is_stale(snap):
        last = hm(snap.last_check, settings.tz, ctx.now)
        return Gate("STALE_DATA", f"dados desatualizados (última verificação às {last})")
    if snap.downtime is not None:
        end = hm(snap.downtime.end, settings.tz, ctx.now)
        return Gate("SCHEDULED_DOWNTIME", f"manutenção programada até {end}")
    if snap.is_flapping:
        return Gate("FLAPPING", "host apresentando flapping")
    if snap.acknowledgement is not None:
        return Gate("MANUAL_ATTENDANCE", f"atendimento manual por {snap.acknowledgement.author}")
    return None


def ind_gate(
    ctx: CycleContext, snap: HostSnapshot, info: IndHostInfo, settings: Settings
) -> Gate | None:
    """Respeita o que um analista já fez no IND ou no Checkmk."""
    if info.manual_attendance:
        return Gate("MANUAL_ATTENDANCE", f"atendimento manual no IND: {info.manual_attendance}")
    for comment in (*info.comments, *snap.comments):
        if comment.created_at >= snap.down_since and _CONTACT_COMMENT.search(comment.text):
            at = hm(comment.created_at, settings.tz, ctx.now)
            return Gate("PREVIOUS_CONTACT", f"contato já registrado por {comment.author} às {at}")
    # Sem data de alteração não há como saber se a tag é de outra queda: não contatar.
    if info.tag == settings.contact_tag and (
        info.tag_changed_at is None or info.tag_changed_at >= snap.down_since
    ):
        return Gate("PREVIOUS_CONTACT", f"tag '{info.tag}' já aplicada ao host")
    return None
