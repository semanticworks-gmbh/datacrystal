"""Exhaustive search over the ADR-008 write gate in a small scope, for the guarantee ADR8-R8.

Drives the gate functions ``Store`` runs in P1 with plain label values, no store and no commit, so
every label pair fits in a second or two. Each search takes the gate as an argument and returns
the violations it found, so a test can also hand it a broken gate and expect findings.

The scope is one principal acting alone on one record, with fixed memberships:

- groups: every subset of WORLD and two teams
- floors: VIEWER, STAFF and ADMIN, read and write independently
- principals: no standing, VIEWER, STAFF or ADMIN per group; the teams are interchangeable, so
  the level in ``TEAM_A`` never exceeds the one in ``TEAM_B``. None of them is root.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import combinations, product
from types import SimpleNamespace
from typing import NamedTuple, cast

import datacrystal as dc
from datacrystal._entity import type_info
from datacrystal._store import Store, _gate_label_changes, _gate_persisted_record

TEAM_A, TEAM_B = 1, 2
ACTOR_UID, OTHER_UID = 1, 2
OID = 1
FLOORS = (dc.VIEWER, dc.STAFF, dc.ADMIN)
GROUP_SETS = tuple(
    groups for size in range(4) for groups in combinations((dc.WORLD, TEAM_A, TEAM_B), size)
)


class Label(NamedTuple):
    """The four label columns of one record."""

    owner: int
    groups: tuple[int, ...]
    read_floor: int
    write_floor: int


Gate = Callable[[dc.Principal, Label, Label], None]
"""Raise ``WriteDeniedError`` unless the principal may take a record from one label to another."""

Violation = tuple[dc.Principal, Label, Label]
"""Who, the label they started from and the label they must not have reached."""


@dc.entity(protected=True)
class Specimen:
    """The protected mineral specimen the gate messages name."""

    name: str = ""


@dataclass(slots=True)
class _StagedRecord:
    """The label columns the gate reads off a live entity."""

    _dc_owner: int
    _dc_groups: list[int]
    _dc_read_floor: int
    _dc_write_floor: int


SPECIMEN = type_info(Specimen)


def commit_gate(principal: dc.Principal, prior: Label, staged: Label) -> None:
    """Run the real gate for a write to a persisted record."""
    record = _staged_record(staged)
    base = _gate_persisted_record(principal, OID, record, SPECIMEN, _columns(prior))
    _gate_label_changes(principal, OID, record, SPECIMEN, base)


def birth_gate(principal: dc.Principal, birth: Label, staged: Label) -> None:
    """Run the real gate for a new record that got ``birth`` from its container."""
    record = _staged_record(staged)
    store = cast("Store", SimpleNamespace(_birth_labels={OID: _columns(birth)}))
    base = Store._gate_new_record(store, principal, OID, record, SPECIMEN)
    _gate_label_changes(principal, OID, record, SPECIMEN, base)


def changed_floors_only_gate(principal: dc.Principal, prior: Label, staged: Label) -> None:
    """Judge a floor only in the commit that changes it, as the gate did before 2026-12-30."""
    held = _authority(principal, staged)
    raised = staged.read_floor != prior.read_floor and staged.read_floor > held
    raised |= staged.write_floor != prior.write_floor and staged.write_floor > held
    if raised or _authority(principal, prior) < prior.write_floor:
        raise dc.WriteDeniedError("denied by the gate as it was")


def open_gate(principal: dc.Principal, prior: Label, staged: Label) -> None:
    """Refuse nothing."""


def all_principals() -> list[dc.Principal]:
    """Return every principal of the scope, all with the uid ``ACTOR_UID``."""
    levels = (dc.NO_STANDING, *FLOORS)
    return [
        dc.Principal(uid=ACTOR_UID, memberships={
            group: held
            for group, held in ((dc.WORLD, world), (TEAM_A, team_a), (TEAM_B, team_b))
            if held != dc.NO_STANDING
        })
        for world, team_a, team_b in product(levels, repeat=3)
        if team_a <= team_b
    ]


def labels_owned_by(owner: int) -> list[Label]:
    """Return every label of the scope with the given owner."""
    return [Label(owner, *rest) for rest in product(GROUP_SETS, FLOORS, FLOORS)]


def reachable_labels(gate: Gate, principal: dc.Principal, start: Label) -> set[Label]:
    """Return every label the principal's own commits can give a persisted record."""
    return _closure(_allowed_steps(gate, principal, start.owner), {start})


def stranded_floors(commit: Gate, birth: Gate, principals: list[dc.Principal]) -> list[Violation]:
    """Return the reachable labels with a floor the principal put out of their own reach.

    A floor above the principal's authority is no violation when it was above it from the start
    and never changed: somebody else set it.
    """
    return [
        (principal, start, reached)
        for principal in principals
        for start, reached in _histories(commit, birth, principal)
        if _strands_a_floor(principal, start, reached)
    ]


def uncurated_writes(gate: Gate, principals: list[dc.Principal]) -> list[Violation]:
    """Return the allowed commits by a principal below the current write floor."""
    return [
        (principal, prior, staged)
        for principal in principals
        for owner in (ACTOR_UID, OTHER_UID)
        for prior in labels_owned_by(owner)
        if _authority(principal, prior) < prior.write_floor
        for staged in labels_owned_by(owner)
        if _allows(gate, principal, prior, staged)
    ]


def owner_changes(gate: Gate, principals: list[dc.Principal]) -> list[Violation]:
    """Return the allowed commits that hand a record to another owner, its other labels kept."""
    return [
        (principal, prior, staged)
        for principal in principals
        for owner, new_owner in ((ACTOR_UID, OTHER_UID), (OTHER_UID, ACTOR_UID), (ACTOR_UID, 0))
        for prior in labels_owned_by(owner)
        if _allows(gate, principal, prior, staged := prior._replace(owner=new_owner))
    ]


def _histories(
    commit: Gate, birth: Gate, principal: dc.Principal
) -> Iterator[tuple[Label, Label]]:
    """Yield each start label with every label the principal can take the record to."""
    for owner in (ACTOR_UID, OTHER_UID):
        steps = _allowed_steps(commit, principal, owner)
        for start in steps:
            for reached in _closure(steps, {start}):
                yield start, reached
        if owner == ACTOR_UID:
            for start, born in _allowed_steps(birth, principal, owner).items():
                for reached in _closure(steps, born):
                    yield start, reached


def _allowed_steps(gate: Gate, principal: dc.Principal, owner: int) -> dict[Label, set[Label]]:
    labels = labels_owned_by(owner)
    return {
        prior: {staged for staged in labels if _allows(gate, principal, prior, staged)}
        for prior in labels
    }


def _closure(steps: dict[Label, set[Label]], start: set[Label]) -> set[Label]:
    seen = set(start)
    todo = list(start)
    while todo:
        new = steps[todo.pop()] - seen
        seen |= new
        todo.extend(new)
    return seen


def _strands_a_floor(principal: dc.Principal, start: Label, reached: Label) -> bool:
    held = _authority(principal, reached)
    held_at_start = _authority(principal, start)
    return any(
        floor > held and (floor != floor_at_start or held_at_start >= floor_at_start)
        for floor, floor_at_start in (
            (reached.read_floor, start.read_floor),
            (reached.write_floor, start.write_floor),
        )
    )


def _allows(gate: Gate, principal: dc.Principal, prior: Label, staged: Label) -> bool:
    try:
        gate(principal, prior, staged)
    except dc.WriteDeniedError:
        return False
    return True


def _authority(principal: dc.Principal, label: Label) -> int:
    """Return the authority by ADR-008 as amended (F3), written apart from the library's code."""
    if label.owner == principal.uid and not label.groups:
        return max(principal.memberships.values(), default=dc.VIEWER)
    held = {dc.WORLD: dc.VIEWER, **principal.memberships}
    return max((held.get(g, dc.NO_STANDING) for g in label.groups), default=dc.NO_STANDING)


def _staged_record(label: Label) -> _StagedRecord:
    return _StagedRecord(label.owner, list(label.groups), label.read_floor, label.write_floor)


def _columns(label: Label) -> tuple[int, list[int], int, int]:
    return label.owner, list(label.groups), label.read_floor, label.write_floor
