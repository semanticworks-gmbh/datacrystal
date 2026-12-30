"""ADR-001 owner confinement: foreign threads fail loudly, mutations never land."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

import datacrystal as dc
from tests.conftest import Mineral

StoreFactory = Callable[[], dc.Store]


@pytest.fixture
def foreign_thread() -> Iterator[ThreadPoolExecutor]:
    """Yield an executor whose one thread is never the store's owner."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        yield pool


def test_foreign_thread_store_access_raises_wrong_thread(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a store owned by the test thread
    When another thread reads its root
    Then the read raises WrongThreadError
    And the message carries the snapshot recipe
    """
    read_root = foreign_thread.submit(getattr, store, "root")
    with pytest.raises(dc.WrongThreadError, match="snapshot"):
        read_root.result(timeout=10)


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_query_raises_wrong_thread(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a store holding a committed cubic mineral
    When another thread queries it
    Then the query raises WrongThreadError
    """
    store.root = [Mineral(qid="Q1", name="quartz", crystal_system="cubic")]
    store.commit()
    query = foreign_thread.submit(store.query, Mineral)
    with pytest.raises(dc.WrongThreadError):
        query.result(timeout=10)


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_write_raises_before_mutating(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a committed quartz named "quartz"
    When another thread renames it
    Then the rename raises WrongThreadError
    And the quartz is still named "quartz"
    """
    quartz = Mineral(qid="Q1", name="quartz")
    store.root = [quartz]
    store.commit()
    rename = foreign_thread.submit(setattr, quartz, "name", "changed")
    with pytest.raises(dc.WrongThreadError):
        rename.result(timeout=10)
    assert quartz.name == "quartz"


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_write_buffers_nothing(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a committed quartz and a rename refused on another thread
    When the owner commits
    Then there is nothing to commit
    """
    quartz = Mineral(qid="Q1", name="quartz")
    store.root = [quartz]
    store.commit()
    foreign_thread.submit(setattr, quartz, "name", "changed").exception()
    committed = store.commit()
    assert committed is None


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_root_assignment_keeps_the_root(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a store whose committed root is ["quartz"]
    When another thread assigns a new root
    Then the assignment raises WrongThreadError
    And the root is still ["quartz"], with nothing to commit
    """
    store.root = ["quartz"]
    store.commit()
    assignment = foreign_thread.submit(setattr, store, "root", ["beryl"])
    with pytest.raises(dc.WrongThreadError):
        assignment.result(timeout=10)
    assert store.root == ["quartz"]
    assert store.commit() is None


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_upsert_buffers_nothing(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given an empty store
    When another thread upserts a mineral
    Then the upsert raises WrongThreadError
    And there is nothing to commit
    """
    upsert = foreign_thread.submit(store.upsert, Mineral(qid="Q1", name="quartz"))
    with pytest.raises(dc.WrongThreadError):
        upsert.result(timeout=10)
    assert store.commit() is None


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_mark_dirty_buffers_nothing(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a committed quartz
    When another thread marks it dirty
    Then the call raises WrongThreadError
    And there is nothing to commit
    """
    quartz = Mineral(qid="Q1", name="quartz")
    store.store(quartz)
    store.commit()
    marking = foreign_thread.submit(store.mark_dirty, quartz)
    with pytest.raises(dc.WrongThreadError):
        marking.result(timeout=10)
    assert store.commit() is None


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_discard_keeps_the_buffer(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a stored quartz that is not committed yet
    When another thread discards the buffer
    Then the discard raises WrongThreadError
    And the owner's next commit writes the quartz
    """
    quartz = Mineral(qid="Q1", name="quartz")
    store.store(quartz)
    discard = foreign_thread.submit(store.discard)
    with pytest.raises(dc.WrongThreadError):
        discard.result(timeout=10)
    assert store.commit() == 1
    assert store.get(Mineral, qid="Q1") is quartz


@pytest.mark.guarantee("INV-3")
def test_foreign_thread_migrate_commits_nothing(
    store: dc.Store, foreign_thread: ThreadPoolExecutor
) -> None:
    """Given a stored quartz that is not committed yet
    When another thread migrates the store
    Then the migration raises WrongThreadError
    And the store has committed nothing
    """
    store.store(Mineral(qid="Q1", name="quartz"))
    migration = foreign_thread.submit(store.migrate)
    with pytest.raises(dc.WrongThreadError):
        migration.result(timeout=10)
    assert store.last_tid == 0


def test_closed_store_raises_store_closed(store_factory: StoreFactory) -> None:
    """Given a store that has been closed
    When its root is read
    Then the read raises StoreClosedError
    """
    store = store_factory()
    store.close()
    with pytest.raises(dc.StoreClosedError):
        _ = store.root
