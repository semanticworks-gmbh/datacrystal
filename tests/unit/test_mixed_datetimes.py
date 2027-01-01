"""A SortedIndex refuses a new mix of naive and aware datetimes, and lets a stored one be repaired.

Python cannot order the two, so no commit may start a mix (ADR-004 section 4). A store can hold one
all the same: from commits before the class was read, or from before the field was a SortedIndex.
Its objects have to stay editable, or nobody could repair it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, cast

import pytest

import datacrystal as dc

StoreFactory = Callable[[], dc.Store]

NAIVE = datetime(2021, 6, 1, 12, 0)
AWARE = datetime(2021, 6, 2, 12, 0, tzinfo=UTC)


@dc.entity
class Find:
    """A mineral find without a unique field, so its commits do not need its index."""

    place: str
    found: Annotated[datetime | None, dc.SortedIndex] = None


F = dc.fields(Find)

_REPAIRS = {
    "the first aware": {"Alps": AWARE},
    "the second naive": {"Eifel": NAIVE},
    "all aware": {"Alps": AWARE, "Eifel": AWARE},
    "all naive": {"Alps": NAIVE, "Eifel": NAIVE},
}
_MOVES = {
    "the naive find": {"Alps": "Jura"},
    "the aware find": {"Eifel": "Jura"},
    "both": {"Alps": "Jura", "Eifel": "Harz"},
}
# What two stored finds have, and what the first one gets.
_NEW_MIXES: dict[str, tuple[tuple[datetime | None, datetime], datetime]] = {
    "naive to aware": ((NAIVE, NAIVE), AWARE),
    "aware to naive": ((AWARE, AWARE), NAIVE),
    "none to aware": ((None, NAIVE), AWARE),
}


def _labelled_find(found_annotation: object) -> type[Find]:
    """Redefine 'LabelledFind' with the given `found` annotation, as code changed between runs."""
    namespace: dict[str, object] = {
        "__module__": __name__,
        "__qualname__": "LabelledFind",
        "__annotations__": {"place": Annotated[str, dc.Unique], "found": found_annotation},
        "found": None,
    }
    return cast("type[Find]", dc.entity(type("LabelledFind", (), namespace)))


def _stored_before_the_first_read(open_store: StoreFactory) -> tuple[dc.Store, type[Find]]:
    with open_store() as first:
        for find in (Find("Alps", NAIVE), Find("Eifel", AWARE)):
            first.store(find)
            first.commit()
    return open_store(), Find


def _stored_before_the_index(open_store: StoreFactory) -> tuple[dc.Store, type[Find]]:
    plain = _labelled_find(datetime | None)
    with open_store() as first:
        first.root = [plain("Alps", NAIVE), plain("Eifel", AWARE)]
        first.commit()
    return open_store(), _labelled_find(Annotated[datetime | None, dc.SortedIndex])


_ORIGINS = {"no unique field": _stored_before_the_first_read, "unique field": _stored_before_the_index}


@pytest.fixture(params=list(_ORIGINS))
def mixed(request: pytest.FixtureRequest, store_factory: StoreFactory) -> tuple[dc.Store, type[Find]]:
    """Return a reopened store of a naive find (Alps) and an aware one (Eifel), and their class."""
    return _ORIGINS[request.param](store_factory)


def _set_times(finds: list[Find], times: dict[str, datetime]) -> None:
    for find in finds:
        find.found = times.get(find.place, find.found)


def _move(finds: list[Find], places: dict[str, str]) -> None:
    for find in finds:
        find.place = places.get(find.place, find.place)


def _commit_finds(store: dc.Store, *times: datetime | None) -> list[Find]:
    """Commit one find per time, and read the class so that its index is built."""
    finds = [Find(f"place {number}", time) for number, time in enumerate(times)]
    for find in finds:
        store.store(find)
    store.commit()
    store.count(Find)
    return finds


# -- a mix that is stored -----------------------------------------------------------


@pytest.mark.parametrize(
    "repair", ["the first aware", "the second naive", "all aware", "all naive"]
)
def test_stored_mix_can_be_repaired_in_one_commit(mixed: tuple[dc.Store, type[Find]], repair: str) -> None:
    """Given a stored naive and a stored aware find
    When the times of one or both are set so that one convention is left
    Then the commit goes through, and an order over the times answers
    """
    store, finds = mixed

    _set_times(store.query(finds), _REPAIRS[repair])
    store.commit()

    assert len(store.query(finds, order_by="found")) == 2
    store.close()


@pytest.mark.parametrize("edited", ["the naive find", "the aware find", "both"])
def test_find_of_a_stored_mix_can_be_edited(mixed: tuple[dc.Store, type[Find]], edited: str) -> None:
    """Given a stored naive and a stored aware find that were counted
    When the place of one or both is changed
    Then the commit goes through, and the new places are stored
    """
    store, finds = mixed
    store.count(finds)

    _move(store.query(finds), _MOVES[edited])
    store.commit()

    assert set(_MOVES[edited].values()) <= set(store.pluck(finds, "place"))
    store.close()


def test_both_finds_of_a_stored_mix_can_be_edited_before_any_index_is_built(
    store_factory: StoreFactory,
) -> None:
    """The commit itself has both conventions, which alone does not make the mix a new one.

    Given a reopened store of a naive and an aware find, reached through the root
    When both are edited before anything is queried
    Then the commit goes through
    """
    with store_factory() as first:
        first.root = [Find("Alps", NAIVE)]
        first.commit()
        first.root.append(Find("Eifel", AWARE))
        first.commit()
    with store_factory() as reopened:
        _move(reopened.root, {"Alps": "Jura", "Eifel": "Harz"})

        assert reopened.commit() == 3


def test_repaired_mix_does_not_come_back(mixed: tuple[dc.Store, type[Find]]) -> None:
    """Given a stored mix that was repaired by making every time aware
    When one find gets a naive time again
    Then the commit is refused
    """
    store, finds = mixed
    _set_times(store.query(finds), {"Alps": AWARE})
    store.commit()
    store.count(finds)

    _set_times(store.query(finds), {"Eifel": NAIVE})

    with pytest.raises(dc.MixedTemporalIndexError):
        store.commit()
    store.close()


# -- a field of one convention ------------------------------------------------------


def test_all_times_can_change_from_naive_to_aware_in_one_commit(store: dc.Store) -> None:
    """Given three naive finds, two of them at the same time, in a built index
    When all get an aware time in one commit
    Then a range from that time on finds all three
    """
    finds = _commit_finds(store, NAIVE, NAIVE, NAIVE.replace(day=3))
    _set_times(finds, dict.fromkeys(("place 0", "place 1", "place 2"), AWARE))

    store.commit()

    assert store.count(F.found >= AWARE) == 3


def test_aware_find_may_replace_the_only_naive_one_in_one_commit(store: dc.Store) -> None:
    """Given one naive find in a built index
    When it is deleted in the same commit that adds an aware find
    Then the commit goes through, and a range finds the aware one
    """
    (naive,) = _commit_finds(store, NAIVE)
    store.delete(naive)
    store.store(Find("Eifel", AWARE))

    store.commit()

    assert store.count(F.found >= AWARE) == 1


@pytest.mark.parametrize("change", ["naive to aware", "aware to naive", "none to aware"])
def test_new_mix_is_refused_while_another_find_keeps_the_old_convention(
    store: dc.Store, change: str
) -> None:
    """Two finds at one time share a key, so the key alone does not tell who keeps it.

    Given two finds in a built index, whose times have one convention
    When one of them gets a time of the other convention
    Then the commit is refused, and takes the next TID once the time is None
    """
    stored, new_time = _NEW_MIXES[change]
    finds = _commit_finds(store, *stored)
    _set_times(finds, {"place 0": new_time})

    with pytest.raises(dc.MixedTemporalIndexError, match=r"'Find\.found' mixes timezone-naive"):
        store.commit()

    finds[0].found = None
    assert store.commit() == 2


def test_new_mix_within_one_commit_is_refused_beside_stored_finds(store: dc.Store) -> None:
    """Given two naive finds in a built index
    When both are changed in one commit, and only one of them to an aware time
    Then the commit is refused
    """
    finds = _commit_finds(store, NAIVE, NAIVE)
    _set_times(finds, {"place 0": AWARE, "place 1": NAIVE.replace(day=3)})

    with pytest.raises(dc.MixedTemporalIndexError):
        store.commit()


def test_new_mix_within_one_commit_is_refused_before_any_index_is_built(store: dc.Store) -> None:
    """Given a class that was never read, so that it has no index
    When a naive and an aware find are stored in one commit
    Then the commit is refused
    """
    store.store(Find("Alps", NAIVE))
    store.store(Find("Eifel", AWARE))

    with pytest.raises(dc.MixedTemporalIndexError):
        store.commit()


def test_new_mix_is_refused_after_a_reopen_over_the_index_cache(
    store_factory: StoreFactory,
) -> None:
    """Given a reopened store whose index of naive finds came from the cache
    When an aware find is committed
    Then the commit is refused
    """
    with store_factory() as first:
        _commit_finds(first, NAIVE)
    with store_factory() as reopened:
        reopened.count(Find)
        reopened.store(Find("Eifel", AWARE))

        with pytest.raises(dc.MixedTemporalIndexError):
            reopened.commit()
