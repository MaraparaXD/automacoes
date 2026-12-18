from itertools import product

import pytest

from noc_automation.domain.enums import IncidentState as S
from noc_automation.domain.state_machine import (
    TRANSITIONS,
    InvalidTransition,
    can_transition,
    ensure_transition,
)


def test_every_state_is_covered():
    assert set(TRANSITIONS) == {None, *S}


def test_closed_is_terminal_and_only_final_state():
    assert [s for s in S if not TRANSITIONS[s]] == [S.CLOSED]


def test_every_active_state_can_recover():
    active = set(S) - {S.RECOVERED, S.CLOSED}
    assert all(can_transition(s, S.RECOVERED) for s in active)


def test_contact_requires_pending_state():
    """Só há um caminho para CONTACTED; nenhum atalho pula a validação."""
    assert [s for s in S if can_transition(s, S.CONTACTED)] == [S.CONTACT_PENDING]
    assert [s for s in S if can_transition(s, S.CONTACT_PENDING)] == [S.VALIDATING]


@pytest.mark.parametrize(("source", "target"), list(product([None, *S], S)))
def test_invalid_transitions_are_rejected(source, target):
    if can_transition(source, target):
        ensure_transition(source, target)
    else:
        with pytest.raises(InvalidTransition):
            ensure_transition(source, target)
