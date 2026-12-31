"""After a durable commit the indexes answer for it, whatever values and classes it held.

Indexes are derived data (invariant 11), so they may not make a durable commit fail, answer for
fewer rows than are stored, or stand in the way of the commit that repairs a value.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

import datacrystal as dc
from tests.conftest import Locality

StoreFactory = Callable[[], dc.Store]


@dc.entity
class LooseNote:
    """A note without any indexed field, on the locality it was written at."""

    text: str
    locality: dc.Lazy[Locality] | None = None


def _commit(store: dc.Store, *entities: object) -> int | None:
    for entity in entities:
        store.store(entity)
    return store.commit()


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
