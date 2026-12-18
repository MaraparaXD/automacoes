"""Transições permitidas para uma ocorrência."""

from __future__ import annotations

from typing import Final

from noc_automation.domain.enums import IncidentState as S


class InvalidTransition(ValueError):
    pass


TRANSITIONS: Final[dict[S | None, frozenset[S]]] = {
    None: frozenset({S.DOWN_DETECTED}),
    S.DOWN_DETECTED: frozenset({S.WAITING_THRESHOLD, S.VALIDATING, S.SUPPRESSED, S.RECOVERED}),
    S.WAITING_THRESHOLD: frozenset({S.VALIDATING, S.SUPPRESSED, S.RECOVERED}),
    S.VALIDATING: frozenset(
        {
            S.WAITING_THRESHOLD,
            S.VALIDATION_FAILED,
            S.MANUAL_REVIEW,
            S.SUPPRESSED,
            S.CONTACT_PENDING,
            S.RECOVERED,
        }
    ),
    S.VALIDATION_FAILED: frozenset(
        {S.WAITING_THRESHOLD, S.VALIDATING, S.MANUAL_REVIEW, S.SUPPRESSED, S.RECOVERED}
    ),
    S.SUPPRESSED: frozenset({S.WAITING_THRESHOLD, S.VALIDATING, S.RECOVERED}),
    S.CONTACT_PENDING: frozenset(
        {
            S.WAITING_THRESHOLD,
            S.VALIDATING,
            S.CONTACTED,
            S.CONTACT_FAILED,
            S.MANUAL_REVIEW,
            S.SUPPRESSED,
            S.RECOVERED,
        }
    ),
    S.CONTACT_FAILED: frozenset(
        {S.WAITING_THRESHOLD, S.VALIDATING, S.MANUAL_REVIEW, S.SUPPRESSED, S.RECOVERED}
    ),
    # A saída manual só ocorre por decisão do analista (CLI) ou pela normalização.
    S.MANUAL_REVIEW: frozenset({S.VALIDATING, S.RECOVERED, S.CLOSED}),
    S.CONTACTED: frozenset({S.MONITORING, S.RECOVERED}),
    S.MONITORING: frozenset({S.FOLLOWUP_REQUIRED, S.RECOVERED}),
    S.FOLLOWUP_REQUIRED: frozenset({S.FOLLOWUP_NOTIFIED, S.RECOVERED}),
    S.FOLLOWUP_NOTIFIED: frozenset({S.RECOVERED}),
    S.RECOVERED: frozenset({S.CLOSED}),
    S.CLOSED: frozenset(),
}

# Estados em que a automação ainda pode decidir contatar o cliente.
PRE_CONTACT: Final = frozenset(
    {
        S.DOWN_DETECTED,
        S.WAITING_THRESHOLD,
        S.VALIDATING,
        S.VALIDATION_FAILED,
        S.SUPPRESSED,
        S.CONTACT_PENDING,
        S.CONTACT_FAILED,
    }
)
WAITING: Final = frozenset({S.DOWN_DETECTED, S.WAITING_THRESHOLD})


def can_transition(current: S | None, target: S) -> bool:
    return target in TRANSITIONS[current]


def ensure_transition(current: S | None, target: S) -> None:
    if not can_transition(current, target):
        raise InvalidTransition(f"transição inválida: {current or 'início'} -> {target}")
