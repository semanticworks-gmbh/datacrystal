"""The ADR-008 write gate, checked exhaustively in a small scope (guarantee ADR8-R8).

``_label_gate_search.py`` holds the scope and the searches; it drives the real gate functions.
Each search is also run on a gate known to be broken, so an empty result means something.
"""

from __future__ import annotations

import pytest

import datacrystal as dc
from tests.property._label_gate_search import (
    ACTOR_UID,
    TEAM_A,
    TEAM_B,
    Label,
    all_principals,
    birth_gate,
    changed_floors_only_gate,
    commit_gate,
    open_gate,
    owner_changes,
    reachable_labels,
    stranded_floors,
    uncurated_writes,
)

VIEWER_A_ADMIN_B = dc.Principal(uid=ACTOR_UID, memberships={TEAM_A: dc.VIEWER, TEAM_B: dc.ADMIN})


@pytest.mark.guarantee("ADR8-R8")
def test_no_history_puts_a_floor_out_of_its_setters_reach() -> None:
    """Given every principal and every start or birth label of the scope
    When all sequences of commits the real gate allows are followed
    Then none reaches a floor above the principal's authority that the principal put there
    """
    assert stranded_floors(commit_gate, birth_gate, all_principals()) == []


@pytest.mark.guarantee("ADR8-R8")
def test_no_commit_passes_below_the_write_floor() -> None:
    """Given every principal and every persisted label of the scope
    When the real gate judges every relabelling by a principal below the write floor
    Then it allows none
    """
    assert uncurated_writes(commit_gate, all_principals()) == []


@pytest.mark.guarantee("ADR8-R8")
def test_no_commit_changes_the_owner() -> None:
    """Given every principal and every persisted or birth label of the scope
    When the real gate judges handing the record to another owner or to nobody
    Then it allows none, for a persisted record or for a new one
    """
    assert owner_changes(commit_gate, all_principals()) == []
    assert owner_changes(birth_gate, all_principals()) == []


def test_search_finds_the_two_commit_way_around_the_ceiling() -> None:
    """Given a gate that judges a floor only in the commit that changes it
    When the histories of a viewer in one team and admin in the other are searched
    Then the floor left behind by an unshare is among the findings
    """
    found = stranded_floors(changed_floors_only_gate, open_gate, [VIEWER_A_ADMIN_B])

    assert (
        VIEWER_A_ADMIN_B,
        Label(owner=2, groups=(TEAM_A,), read_floor=dc.VIEWER, write_floor=dc.VIEWER),
        Label(owner=2, groups=(TEAM_A,), read_floor=dc.VIEWER, write_floor=dc.ADMIN),
    ) in found


def test_search_finds_a_stranded_floor_at_birth() -> None:
    """Given the real commit gate and a gate that allows every birth label
    When the histories of a viewer in one team and admin in the other are searched
    Then it reports a floor above the author's authority
    """
    assert stranded_floors(commit_gate, open_gate, [VIEWER_A_ADMIN_B]) != []


def test_single_commit_searches_find_an_open_gate() -> None:
    """Given a gate that refuses nothing
    When the write floor and the owner pin are searched
    Then both searches report violations
    """
    assert uncurated_writes(open_gate, [VIEWER_A_ADMIN_B]) != []
    assert owner_changes(open_gate, [VIEWER_A_ADMIN_B]) != []


def test_real_gate_still_lets_labels_move() -> None:
    """Given the real gate and the owner of an unshared record, viewer in A and admin in B
    When the labels the owner can reach are collected
    Then sharing with B at an admin floor is one, and an admin floor in A alone is not
    """
    unshared = Label(owner=ACTOR_UID, groups=(), read_floor=dc.VIEWER, write_floor=dc.VIEWER)

    reachable = reachable_labels(commit_gate, VIEWER_A_ADMIN_B, unshared)

    assert unshared._replace(groups=(TEAM_B,), write_floor=dc.ADMIN) in reachable
    assert unshared._replace(groups=(TEAM_A,), write_floor=dc.ADMIN) not in reachable
