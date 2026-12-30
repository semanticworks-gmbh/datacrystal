"""Three-phase commit scheduling (ADR-001 bound decision 2).

P2 runs off the owner thread and touches bytes only; a failed P2
compensates — captured entities return to their buffers, the TID is reused
(gapless sequence, invariant 5), and a retry leaves the store
indistinguishable from one whose first commit succeeded, *including* the
type-lineage rows (a failed first commit of a type must not orphan its
records on retry).
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Callable, Iterator

import pytest

import datacrystal as dc
from datacrystal._storage.memory import MemoryBackend
from datacrystal._storage.protocol import (
    BootInfo,
    CommitBatch,
    StorageBackend,
    StorageReadView,
    StoredBlob,
    StoredRecord,
)
from tests.conftest import Mineral

StoreFactory = Callable[[], dc.Store]
_NEVER = threading.Event()  # waiting on it is a bounded pause, so the owner is inside its wait


class _Recording:
    """Backend wrapper recording which thread runs each apply()."""

    def __init__(self, inner: StorageBackend) -> None:
        self._inner = inner
        self.apply_threads: list[int] = []

    def boot(self) -> BootInfo:
        return self._inner.boot()

    def load_many(self, oids: list[int]) -> dict[int, StoredRecord]:
        return self._inner.load_many(oids)

    def scan_type(self, cid: int) -> Iterator[StoredRecord]:
        return self._inner.scan_type(cid)

    def load_blob(self, oid: int) -> StoredBlob | None:
        return self._inner.load_blob(oid)

    def apply(self, batch: CommitBatch) -> None:
        self.apply_threads.append(threading.get_ident())
        self._inner.apply(batch)

    def read_view(self) -> StorageReadView:
        return self._inner.read_view()

    def close(self) -> None:
        self._inner.close()


class _FailNTimes(_Recording):
    """Recording backend whose next `failures` apply() calls raise OSError."""

    def __init__(self, inner: StorageBackend, failures: int) -> None:
        super().__init__(inner)
        self.failures = failures

    def apply(self, batch: CommitBatch) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise OSError("injected P2 fault")
        super().apply(batch)


class _InterruptsTheOwner(_FailNTimes):
    """Backend that sends the owner Ctrl-C while its first apply() runs."""

    def __init__(self, inner: StorageBackend, failures: int, interrupts: int) -> None:
        super().__init__(inner, failures)
        self.owner = threading.get_ident()
        self.interrupts = interrupts

    def apply(self, batch: CommitBatch) -> None:
        while self.interrupts > 0:
            self.interrupts -= 1
            _NEVER.wait(0.05)
            signal.pthread_kill(self.owner, signal.SIGINT)
            _NEVER.wait(0.05)
        super().apply(batch)


@pytest.fixture
def ctrl_c_raises() -> Iterator[None]:
    """Raise KeyboardInterrupt on SIGINT, which a job started in the background ignores."""
    inherited = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, inherited)


def test_first_commit_applies_off_the_owner_thread() -> None:
    """Given a store on a recording backend with one stored mineral
    When the store commits
    Then exactly one apply ran
    And it ran on a thread other than the owner's
    """
    backend = _Recording(MemoryBackend())
    owner = threading.get_ident()
    with dc.Store._from_backend(backend) as store:
        store.store(Mineral(qid="Q1", name="quartz"))

        store.commit()

    assert len(backend.apply_threads) == 1
    assert backend.apply_threads[0] != owner


def test_update_commit_applies_off_the_owner_thread() -> None:
    """Given a store on a recording backend with a committed mineral renamed
    When the store commits again
    Then a second apply ran
    And it ran on a thread other than the owner's
    """
    backend = _Recording(MemoryBackend())
    owner = threading.get_ident()
    with dc.Store._from_backend(backend) as store:
        store.store(Mineral(qid="Q1", name="quartz"))
        store.commit()
        found = store.get(Mineral, qid="Q1")
        assert found is not None
        found.name = "rock crystal"

        store.commit()

    assert len(backend.apply_threads) == 2
    assert backend.apply_threads[1] != owner


def test_failed_p2_consumes_no_tid() -> None:
    """Given a stored mineral and a backend failing its first apply
    When the store commits
    Then OSError is raised
    And no TID was consumed
    """
    backend = _FailNTimes(MemoryBackend(), failures=1)
    with dc.Store._from_backend(backend) as store:
        quartz = Mineral(qid="Q1", name="quartz")
        store.store(quartz)

        with pytest.raises(OSError, match="injected P2 fault"):
            store.commit()

        assert store.last_tid == 0


@pytest.mark.guarantee("INV-5")
def test_retry_after_failed_p2_reuses_the_first_tid() -> None:
    """Given a stored mineral whose first commit failed in P2
    When the store commits again
    Then the commit returns the very first TID
    And the mineral is the store's live instance
    """
    backend = _FailNTimes(MemoryBackend(), failures=1)
    with dc.Store._from_backend(backend) as store:
        quartz = Mineral(qid="Q1", name="quartz")
        store.store(quartz)
        with pytest.raises(OSError, match="injected P2 fault"):
            store.commit()

        tid = store.commit()

        assert tid == 1
        assert store.get(Mineral, qid="Q1") is quartz


def test_retry_after_failed_dirty_p2_persists_the_rename() -> None:
    """Given a committed mineral renamed whose commit failed in P2
    When the store commits again and is reopened
    Then the mineral is named "rock crystal"
    """
    backend = _FailNTimes(MemoryBackend(), failures=0)
    with dc.Store._from_backend(backend) as store:
        quartz = Mineral(qid="Q1", name="quartz")
        store.store(quartz)
        store.commit()
        backend.failures = 1
        quartz.name = "rock crystal"
        with pytest.raises(OSError, match="injected P2 fault"):
            store.commit()

        store.commit()

    reopened = dc.Store._from_backend(backend)
    found = reopened.get(Mineral, qid="Q1")
    assert found is not None
    assert found.name == "rock crystal"
    reopened.close()


@pytest.mark.guarantee("INV-5")
@pytest.mark.parametrize("interrupts", [1, 2])
@pytest.mark.usefixtures("ctrl_c_raises")
def test_commit_after_an_interrupted_durable_commit_takes_the_next_tid(interrupts: int) -> None:
    """Rolling a durable batch back would reuse its TID, which the backend refuses for good.

    Given a commit interrupted by one or two Ctrl-C whose batch still became durable at TID 1
    When the mineral is renamed and the store commits again
    Then the store was at TID 1 after the interrupt
    And the commit returns TID 2
    """
    backend = _InterruptsTheOwner(MemoryBackend(), failures=0, interrupts=interrupts)
    with dc.Store._from_backend(backend) as store:
        quartz = Mineral(qid="Q1", name="quartz")
        store.store(quartz)
        with pytest.raises(KeyboardInterrupt):
            store.commit()
        tid_after_the_interrupt = store.last_tid
        quartz.name = "rock crystal"

        tid = store.commit()

        assert tid_after_the_interrupt == 1
        assert tid == 2


@pytest.mark.guarantee("INV-5")
@pytest.mark.parametrize("interrupts", [1, 2])
@pytest.mark.usefixtures("ctrl_c_raises")
def test_commit_after_an_interrupted_failed_commit_reuses_the_tid(interrupts: int) -> None:
    """Leaving on the second Ctrl-C would skip the rollback and lose the mineral.

    Given a commit interrupted by one or two Ctrl-C whose apply then failed
    When the store commits again
    Then the commit returns TID 1
    And the mineral is found
    """
    quartz = Mineral(qid="Q1", name="quartz")
    backend = _InterruptsTheOwner(MemoryBackend(), failures=1, interrupts=interrupts)
    with dc.Store._from_backend(backend) as store:
        store.store(quartz)
        with pytest.raises(KeyboardInterrupt):
            store.commit()

        tid = store.commit()

        assert tid == 1
        assert store.get(Mineral, qid="Q1") is quartz


def test_failed_inline_p2_is_raised_and_retried_at_the_same_tid() -> None:
    """The fallback for a non-serialized sqlite3 build runs P2 on the owner thread.

    Given a store with inline P2 whose first commit failed
    When the store commits again
    Then the commit returns TID 1
    And the apply ran on the owner thread
    """
    backend = _FailNTimes(MemoryBackend(), failures=1)
    with dc.Store(backend, None, p2_inline=True) as store:
        store.store(Mineral(qid="Q1", name="quartz"))
        with pytest.raises(OSError, match="injected P2 fault"):
            store.commit()

        tid = store.commit()

    assert tid == 1
    assert backend.apply_threads == [threading.get_ident()]


def test_types_row_survives_a_failed_first_commit_of_a_type() -> None:
    """Regression: the cid stays cached after a failed P2, so the retry batch must still carry
    the types row, or reopening hits an unknown cid.

    Given a first commit of the Mineral type that failed in P2
    When the store commits again and is reopened
    Then the mineral is readable and named "quartz"
    """
    inner = MemoryBackend()
    backend = _FailNTimes(inner, failures=1)
    with dc.Store._from_backend(backend) as store:
        store.store(Mineral(qid="Q1", name="quartz"))
        with pytest.raises(OSError, match="injected P2 fault"):
            store.commit()

        store.commit()

    reopened = dc.Store._from_backend(inner)
    found = reopened.get(Mineral, qid="Q1")
    assert found is not None
    assert found.name == "quartz"
    reopened.close()


def test_unencodable_value_rejects_the_commit(store: dc.Store) -> None:
    """Found by the stateful machine: an int beyond msgpack's 64-bit range fails P1 encoding.

    Given a stored mineral with the tag 2**64
    When the store commits
    Then OverflowError is raised
    """
    store.store(Mineral(qid="Q1", name="quartz", tags=[2**64]))

    with pytest.raises(OverflowError):
        store.commit()


@pytest.mark.guarantee("INV-5")
def test_rejected_commit_consumes_no_tid_and_keeps_the_buffers(store: dc.Store) -> None:
    """The rejection must burn no TID (gapless, invariant 5) and leave a fixed-up retry possible.

    Given a stored mineral whose tag 2**64 made the commit raise OverflowError
    And the tag is replaced by 2**64 - 1, the largest honest msgpack int
    When the store commits again
    Then the commit returns the very first TID
    And the mineral is stored with the tag 2**64 - 1
    """
    scan = Mineral(qid="Q1", name="quartz", tags=[2**64])
    store.store(scan)
    with pytest.raises(OverflowError):
        store.commit()
    scan.tags[0] = 2**64 - 1

    tid = store.commit()

    assert tid == 1
    found = store.get(Mineral, qid="Q1")
    assert found is not None
    assert found.tags == [2**64 - 1]


def test_first_commit_returns_a_tid(store_factory: StoreFactory) -> None:
    """Given two stored minerals
    When the store commits
    Then a TID is returned
    """
    store = store_factory()
    store.store(Mineral(qid="QA", name="azurite", crystal_system="monoclinic"))
    store.store(Mineral(qid="QB", name="beryl", crystal_system="hexagonal"))

    tid = store.commit()

    assert tid is not None
    store.close()


def test_second_commit_returns_the_next_tid(store_factory: StoreFactory) -> None:
    """Given a committed mineral whose mohs was then set
    When the store commits again
    Then the TID is the first TID plus one
    """
    store = store_factory()
    azurite = Mineral(qid="QA", name="azurite", crystal_system="monoclinic")
    store.store(azurite)
    first_tid = store.commit()
    assert first_tid is not None
    azurite.mohs = 3.7

    second_tid = store.commit()

    assert second_tid == first_tid + 1
    store.close()


def test_commit_with_nothing_pending_returns_none(store_factory: StoreFactory) -> None:
    """Given a store whose pending changes were all committed
    When the store commits
    Then None is returned
    """
    store = store_factory()
    store.store(Mineral(qid="QA", name="azurite"))
    store.commit()

    tid = store.commit()

    assert tid is None
    store.close()


def test_committed_update_survives_reopen(store_factory: StoreFactory) -> None:
    """Given two minerals committed and azurite's mohs set to 3.7 and committed
    When the store is reopened
    Then azurite has mohs 3.7
    """
    store = store_factory()
    azurite = Mineral(qid="QA", name="azurite", crystal_system="monoclinic")
    store.store(azurite)
    store.store(Mineral(qid="QB", name="beryl", crystal_system="hexagonal"))
    store.commit()
    azurite.mohs = 3.7
    store.commit()
    store.close()

    reopened = store_factory()
    survivor = reopened.get(Mineral, qid="QA")

    assert survivor is not None
    assert survivor.mohs == 3.7
    reopened.close()


def test_hexagonal_query_after_reopen_finds_beryl_only(store_factory: StoreFactory) -> None:
    """Given azurite (monoclinic) and beryl (hexagonal) committed and the store reopened
    When crystal_system == "hexagonal" is queried
    Then only beryl is returned
    """
    store = store_factory()
    store.store(Mineral(qid="QA", name="azurite", crystal_system="monoclinic"))
    store.store(Mineral(qid="QB", name="beryl", crystal_system="hexagonal"))
    store.commit()
    store.close()
    reopened = store_factory()

    hits = reopened.query(dc.fields(Mineral).crystal_system == "hexagonal")

    assert [m.qid for m in hits] == ["QB"]
    reopened.close()
