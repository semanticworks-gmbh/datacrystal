"""After a durable commit the indexes answer for it, whatever values and classes it held.

Indexes are derived data (invariant 11), so they may not make a durable commit fail, answer for
fewer rows than are stored, or stand in the way of the commit that repairs a value.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Annotated

import pytest

import datacrystal as dc
from datacrystal._indexes import ClassIndexes
from datacrystal.testing import CountingConsumer
from tests.conftest import Locality

StoreFactory = Callable[[], dc.Store]


@dc.entity
class LooseNote:
    """A note without any indexed field, on the locality it was written at."""

    text: str
    locality: dc.Lazy[Locality] | None = None


@dc.entity
class Tray:
    """A tray whose slot is a number or a code, with tags."""

    label: Annotated[str, dc.Unique]
    slot: Annotated[int | str | None, dc.SortedIndex] = None
    kind: Annotated[str | None, dc.Index] = None
    tags: Annotated[list[str] | None, dc.Index] = None


@dc.entity
class Shelf:
    """A shelf of a cabinet: a class of its own, that shares a commit with trays."""

    kind: Annotated[str, dc.Index] = "oak"


T = dc.fields(Tray)
S = dc.fields(Shelf)


def _commit(store: dc.Store, *entities: object) -> int | None:
    for entity in entities:
        store.store(entity)
    return store.commit()


def _tray(store: dc.Store, label: str) -> Tray:
    found = store.get(Tray, label=label)
    if found is None:
        raise LookupError(label)
    return found


# -- a class without an indexed field ----------------------------------------------


def test_note_committed_after_the_first_count_is_counted(store: dc.Store) -> None:
    """Given one committed note that was counted
    When a second note is committed
    Then the store counts and finds both
    """
    _commit(store, LooseNote("first"))
    store.count(LooseNote)

    _commit(store, LooseNote("second"))

    assert store.count(LooseNote) == 2
    assert sorted(store.pluck(LooseNote, "text")) == ["first", "second"]


def test_note_committed_after_the_first_count_is_counted_after_a_reopen(
    store_factory: StoreFactory,
) -> None:
    """Given a note committed after the first count
    When the store is closed, which writes the index cache, and opened again
    Then both notes are counted
    """
    with store_factory() as first:
        _commit(first, LooseNote("first"))
        first.count(LooseNote)
        _commit(first, LooseNote("second"))

    with store_factory() as reopened:
        assert reopened.count(LooseNote) == 2


@pytest.fixture
def reopened_with_a_cache(store_factory: StoreFactory) -> dc.Store:
    """Return a reopened store of a note at the Alps, whose indexes were all cached at the close."""
    with store_factory() as first:
        alps = Locality(qid="alps", name="Alps")
        _commit(first, LooseNote("first", dc.Lazy.of(alps)))
        first.count(LooseNote)
        first.incoming(alps)
    return store_factory()


def test_reopened_store_counts_a_note_committed_before_its_first_count(
    reopened_with_a_cache: dc.Store,
) -> None:
    """Given a reopened store whose index cache holds one note
    When a second note is committed before anything is counted
    Then both are counted
    """
    with reopened_with_a_cache as store:
        _commit(store, LooseNote("second"))

        assert store.count(LooseNote) == 2


def test_reopened_store_finds_a_referrer_committed_before_the_first_backlink_read(
    reopened_with_a_cache: dc.Store,
) -> None:
    """Given a reopened store whose cached backlinks name one note at the Alps
    When a second note at the Alps is committed before any backlink is read
    Then both are incoming at the Alps
    """
    with reopened_with_a_cache as store:
        alps = store.query(Locality)[0]
        _commit(store, LooseNote("second", dc.Lazy.of(alps)))

        assert len(store.incoming(alps)) == 2


# -- values that have no order among each other -------------------------------------


@pytest.fixture
def trays_in_slots(store: dc.Store) -> dc.Store:
    """Return a store of trays A and B in slots 1 and 2 and a shelf, with every index built."""
    _commit(store, Tray("A", 1, kind="deep"), Tray("B", 2, kind="deep"), Shelf())
    store.count(T.slot >= 0)
    store.count(S.kind == "oak")
    return store


def test_commit_that_mixes_slot_types_succeeds(trays_in_slots: dc.Store) -> None:
    """Given trays in slots 1 and 2
    When tray B moves to slot "x" in the same commit as a new shelf
    Then the commit returns its TID
    And the shelf and both trays are found
    """
    _tray(trays_in_slots, "B").slot = "x"

    tid = _commit(trays_in_slots, Shelf())

    assert tid == trays_in_slots.last_tid == 2
    assert trays_in_slots.count(S.kind == "oak") == 2
    assert trays_in_slots.count(T.kind == "deep") == 2
    assert trays_in_slots.count(T.slot == "x") == 1


def test_shelf_beside_mixed_slots_is_counted_after_a_reopen(store_factory: StoreFactory) -> None:
    """Given a commit that mixed slot types and added a shelf, and one more commit
    When the store is opened again, over the index cache
    Then both shelves are counted
    """
    with store_factory() as first:
        _commit(first, Tray("A", 1), Shelf())
        first.count(T.slot >= 0)
        first.count(S.kind == "oak")
        _commit(first, Tray("B", "x"), Shelf())
        _commit(first, Tray("C"))

    with store_factory() as reopened:
        assert reopened.count(S.kind == "oak") == 2


@pytest.mark.parametrize("surface", ["store", "snapshot"])
def test_range_over_mixed_slots_names_the_mix(trays_in_slots: dc.Store, surface: str) -> None:
    """Given trays in slots 1 and "x"
    When a range of slots is counted, on the store or on a snapshot
    Then MixedTemporalIndexError says that the values cannot be ordered
    """
    _tray(trays_in_slots, "B").slot = "x"
    trays_in_slots.commit()

    with trays_in_slots.snapshot() as snapshot:
        reader = {"store": trays_in_slots, "snapshot": snapshot}[surface]
        with pytest.raises(dc.MixedTemporalIndexError, match="'slot' mixes values"):
            reader.count(T.slot >= 0)


def test_mixed_slots_can_be_repaired_after_a_reopen(store_factory: StoreFactory) -> None:
    """The class has a unique field, so each of its commits needs the index of the mixed rows.

    Given a reopened store with trays in slots 1 and "x"
    When the tray in "x" moves to slot 2
    Then a range of slots finds both
    """
    with store_factory() as first:
        _commit(first, Tray("A", 1), Tray("B", "x"))
    with store_factory() as reopened:
        _tray(reopened, "B").slot = 2
        reopened.commit()

        assert reopened.count(T.slot >= 0) == 2


def test_all_slots_can_change_their_type_in_one_commit(trays_in_slots: dc.Store) -> None:
    """Given trays in slots 1 and 2
    When both move to the slots "x" and "w" in one commit
    Then a range and an order over the codes answer
    """
    _tray(trays_in_slots, "A").slot = "x"
    _tray(trays_in_slots, "B").slot = "w"

    trays_in_slots.commit()

    assert trays_in_slots.count(T.slot >= "x") == 1
    assert trays_in_slots.pluck(Tray, "label", order_by="slot") == ["B", "A"]


def _refuse_to_sort(field: str, _keys: object) -> list[object]:
    raise AssertionError(f"the keys of {field} were sorted again")


def test_slots_are_sorted_once_and_kept_in_order(
    trays_in_slots: dc.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a store that answered a range of slots, so its slots are in order
    When tray C is committed to the free slot 0 and slots are ordered again
    Then C comes first, without another sort of all slots
    """
    monkeypatch.setattr("datacrystal._indexes._sorted_run", _refuse_to_sort)

    _commit(trays_in_slots, Tray("C", 0))
    ordered = trays_in_slots.pluck(Tray, "label", order_by="slot")

    assert ordered == ["C", "A", "B"]


# -- values that cannot be a key ----------------------------------------------------


_NOT_KEYS: dict[str, object] = {
    "a dict": {"deep": True},
    "a tuple": ("deep", "wide"),
    "a signaling NaN": Decimal("sNaN"),
    "a nested list": ["deep", ["wide"]],
    "no list": 7,
}


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("kind", "a dict"),
        ("kind", "a tuple"),
        ("kind", "a signaling NaN"),
        ("tags", "a nested list"),
        ("tags", "no list"),
    ],
)
def test_value_that_cannot_be_a_key_is_refused_before_the_tid(
    trays_in_slots: dc.Store, field_name: str, value: str
) -> None:
    """Once durable, it would make each later index build of the class raise.

    Given a tray whose indexed field got a value that is no scalar
    When the commit is refused, and runs again once the field is None
    Then it takes the next TID, so the refused one left no gap
    """
    tray = _tray(trays_in_slots, "B")
    setattr(tray, field_name, _NOT_KEYS[value])

    with pytest.raises(TypeError, match=rf"Tray\.{field_name} is an indexed field"):
        trays_in_slots.commit()

    setattr(tray, field_name, None)
    assert trays_in_slots.commit() == 2


# -- an index that fails for any other reason ---------------------------------------


def _fail_the_next_insert(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    def fail(self: ClassIndexes, oid: int, values: dict[str, object]) -> None:
        monkeypatch.undo()
        raise error

    monkeypatch.setattr(ClassIndexes, "insert", fail)


@pytest.fixture
def failing_index(trays_in_slots: dc.Store, monkeypatch: pytest.MonkeyPatch) -> dc.Store:
    """Return the store of trays, whose built indexes fail to take in the next tray."""
    trays_in_slots.incoming(_tray(trays_in_slots, "A"))
    _fail_the_next_insert(monkeypatch, MemoryError())
    return trays_in_slots


def test_failing_index_does_not_fail_the_durable_commit(
    failing_index: dc.Store, caplog: pytest.LogCaptureFixture
) -> None:
    """Given an index that raises while it takes in a commit
    When a tray and a shelf are committed
    Then the commit returns its TID, and both are found by a rebuilt index
    And backlinks answer, and a warning record names the error
    """
    tid = _commit(failing_index, Tray("C", 3), Shelf())

    assert tid == failing_index.last_tid == 2
    assert failing_index.count(T.slot >= 0) == 3
    assert failing_index.count(S.kind == "oak") == 2
    assert failing_index.incoming(_tray(failing_index, "A")) == []
    assert [(record.getMessage(), vars(record)["error"]) for record in caplog.records] == [
        ("indexes_dropped", "MemoryError")
    ]


def test_failing_index_does_not_keep_the_delta_from_consumers(failing_index: dc.Store) -> None:
    """Given an attached consumer and an index that raises while it takes in a commit
    When a tray is committed
    Then the consumer is at the TID of that commit
    """
    with failing_index.snapshot() as snapshot:
        consumer = CountingConsumer.bootstrap(snapshot)
    failing_index.attach(consumer)

    _commit(failing_index, Tray("C", 3))

    assert consumer.watermark == 2


def test_interrupt_while_the_index_takes_in_a_commit_leaves_right_answers(
    trays_in_slots: dc.Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a Ctrl-C while the index takes in a durable commit
    When the commit has raised it
    Then the watermark counts the commit, and its tray and shelf are found
    """
    _fail_the_next_insert(monkeypatch, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        _commit(trays_in_slots, Tray("C", 3), Shelf())

    assert trays_in_slots.last_tid == 2
    assert trays_in_slots.count(T.slot >= 0) == 3
    assert trays_in_slots.count(S.kind == "oak") == 2
