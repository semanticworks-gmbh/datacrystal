"""The commit fence (invariant 10): of two writers on one store, only one commits a TID.

Each test holds a stale writer whose lease expired and a taker that opened the store after it.
The lease refresh interval is 200 seconds, so no refresher notices the takeover during a test:
only the durable commit itself can refuse.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

import pytest

import datacrystal as dc
from datacrystal._storage.memory import MemoryBackend
from datacrystal._storage.protocol import CommitBatch, StorageBackend
from datacrystal._storage.sqlite import SqliteBackend
from datacrystal.testing import CountingConsumer
from tests.conftest import Mineral

WriterOpener = Callable[[], dc.Store]
LOCK_TTL_SECONDS = 600.0


class _RefusesTheFirstBatch(MemoryBackend):
    """Backend that refuses its first batch and would accept the same batch afterwards."""

    def __init__(self) -> None:
        super().__init__()
        self.refusals = 1

    def apply(self, batch: CommitBatch) -> None:
        if self.refusals > 0:
            self.refusals -= 1
            raise dc.LeaseLostError("injected refusal")
        super().apply(batch)


class _Takeover(NamedTuple):
    """A stale writer with an uncommitted rename of quartz, and the writer that took over."""

    stale: dc.Store
    quartz: Mineral
    taker: dc.Store


def _expire_lease(directory: Path) -> None:
    """Age the lock file past its ttl, as a holder paused for hours leaves it."""
    lock_file = directory / "used.lock"
    if lock_file.exists():
        holder = json.loads(lock_file.read_text())
        lock_file.write_text(json.dumps({**holder, "ts": holder["ts"] - 10 * LOCK_TTL_SECONDS}))


def _open_over_expired_lease(directory: Path) -> dc.Store:
    _expire_lease(directory)
    return dc.Store.open(directory, lock_ttl=LOCK_TTL_SECONDS)


def _take_over(open_writer: WriterOpener) -> _Takeover:
    """Commit quartz at TID 1, let a second writer open the store, then rename on the first."""
    stale = open_writer()
    quartz = Mineral(qid="Q1", name="quartz")
    stale.root = [quartz]
    stale.commit()
    taker = open_writer()
    quartz.name = "written by the stale writer"
    return _Takeover(stale, quartz, taker)


def _commit_rename(writer: dc.Store, name: str) -> None:
    writer.root[0].name = name
    writer.commit()


async def _as_async(store: dc.Store) -> dc.AsyncStore:
    return dc.AsyncStore(store)


@pytest.fixture(params=["memory", "sqlite"])
def open_writer(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[WriterOpener]:
    """Yield an opener of one more writer on the same store; the lease never stands in its way."""
    backend = MemoryBackend()
    opened: list[dc.Store] = []

    def open_one() -> dc.Store:
        store = (
            dc.Store._from_backend(backend)
            if request.param == "memory"
            else _open_over_expired_lease(tmp_path / "s")
        )
        opened.append(store)
        return store

    yield open_one
    for store in opened:
        store.close()


@pytest.fixture(params=["memory", "sqlite"])
def backend_at_tid_1(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[StorageBackend]:
    """Yield a bare backend that holds one commit."""
    with closing(
        MemoryBackend() if request.param == "memory" else SqliteBackend(tmp_path / "t.sqlite")
    ) as backend:
        backend.boot()
        backend.apply(CommitBatch(tid=1, meta={"next_tid": "2"}))
        yield backend


@pytest.fixture
def takeover(open_writer: WriterOpener) -> _Takeover:
    """Return a takeover in which neither writer has committed since."""
    return _take_over(open_writer)


@pytest.fixture
def superseded(takeover: _Takeover) -> _Takeover:
    """Return a takeover whose taker renamed quartz and committed TID 2."""
    _commit_rename(takeover.taker, "written by the taker")
    return takeover


@pytest.fixture
def runner() -> Iterator[asyncio.Runner]:
    """Give the test its own event loop, closed afterwards."""
    with asyncio.Runner() as runner:
        yield runner


@pytest.fixture
def disk_takeover(tmp_path: Path) -> Iterator[_Takeover]:
    """Yield a takeover on disk; both writers built an index, the taker committed TID 2."""
    writers = _take_over(lambda: _open_over_expired_lease(tmp_path / "s"))
    writers.stale.get(Mineral, qid="Q1")
    writers.taker.get(Mineral, qid="Q1")
    _commit_rename(writers.taker, "written by the taker")
    yield writers
    writers.stale.close()
    writers.taker.close()


@pytest.mark.guarantee("INV-10")
def test_commit_behind_a_new_writer_is_refused_before_the_lease_notices(
    superseded: _Takeover,
) -> None:
    """Given a stale writer at TID 1 and a taker that committed TID 2
    When the stale writer commits
    Then the commit raises LeaseLostError
    And the stale writer is still at TID 1
    """
    with pytest.raises(dc.LeaseLostError, match="the store is at TID 2, so another writer committed"):
        superseded.stale.commit()

    assert superseded.stale.last_tid == 1


@pytest.mark.guarantee("INV-10")
def test_records_of_the_new_writer_survive_a_stale_commit(
    superseded: _Takeover, open_writer: WriterOpener
) -> None:
    """Given a stale writer whose commit was refused behind the taker's TID 2
    When both close and the store is opened again
    Then it is at TID 2 with the taker's name for quartz
    """
    with pytest.raises(dc.LeaseLostError):
        superseded.stale.commit()

    superseded.stale.close()
    superseded.taker.close()
    reopened = open_writer()

    assert reopened.last_tid == 2
    assert reopened.root[0].name == "written by the taker"


@pytest.mark.guarantee("INV-10")
def test_async_commit_behind_a_new_writer_is_refused(
    superseded: _Takeover, runner: asyncio.Runner
) -> None:
    """Given a stale async writer at TID 1 and a taker that committed TID 2
    When the stale writer awaits a commit
    Then the commit raises LeaseLostError
    And the taker commits TID 3
    """
    stale = runner.run(_as_async(superseded.stale))

    with pytest.raises(dc.LeaseLostError, match="the store is at TID 2, so another writer committed"):
        runner.run(stale.commit())

    superseded.taker.root[0].name = "rock crystal"
    assert superseded.taker.commit() == 3


@pytest.mark.guarantee("INV-10")
def test_taker_is_refused_when_the_stale_writer_commits_first(takeover: _Takeover) -> None:
    """Exactly one of the two may win; the other must never write the same TID.

    Given a taker that opened the store and has not committed yet
    When the stale writer commits first and the taker commits after it
    Then the stale writer has TID 2
    And the taker's commit raises LeaseLostError
    """
    takeover.taker.root[0].name = "written by the taker"

    stale_tid = takeover.stale.commit()

    assert stale_tid == 2
    with pytest.raises(dc.LeaseLostError, match="refusing to write TID 2"):
        takeover.taker.commit()


@pytest.mark.guarantee("INV-10")
def test_only_one_of_two_writers_makes_the_first_commit(open_writer: WriterOpener) -> None:
    """A store without any commit has no persisted watermark; the fence must hold there too.

    Given two writers on an empty store
    When both commit a mineral
    Then the first has TID 1
    And the second commit raises LeaseLostError
    """
    first, second = open_writer(), open_writer()
    first.store(Mineral(qid="Q1", name="quartz"))
    second.store(Mineral(qid="Q2", name="beryl"))

    first_tid = first.commit()

    assert first_tid == 1
    with pytest.raises(dc.LeaseLostError, match="refusing to write TID 1"):
        second.commit()


@pytest.mark.guarantee("INV-10")
def test_refused_commit_stays_refused_on_retry(superseded: _Takeover) -> None:
    """Given a stale writer whose commit was refused
    When it commits again
    Then the retry raises LeaseLostError
    """
    with pytest.raises(dc.LeaseLostError):
        superseded.stale.commit()

    with pytest.raises(dc.LeaseLostError, match="refusing to write"):
        superseded.stale.commit()


@pytest.mark.guarantee("INV-10")
def test_refusal_is_final_even_if_the_store_would_accept_the_retry() -> None:
    """A writer that is TIDs ahead would pass once the new writer has caught up with it.

    Given a writer whose first commit was refused by a store that accepts the next one
    When it commits again
    Then the retry raises LeaseLostError
    """
    with dc.Store._from_backend(_RefusesTheFirstBatch()) as writer:
        writer.store(Mineral(qid="Q1", name="quartz"))
        with pytest.raises(dc.LeaseLostError, match="injected refusal"):
            writer.commit()

        with pytest.raises(dc.LeaseLostError, match="refusing to write"):
            writer.commit()


@pytest.mark.guarantee("INV-10")
def test_discard_does_not_make_a_refused_writer_a_writer_again(superseded: _Takeover) -> None:
    """discard() re-reads the TID sequence, which alone would let the next commit pass.

    Given a stale writer whose commit was refused and that discarded its buffers
    When it commits a new mineral
    Then the commit raises LeaseLostError
    """
    with pytest.raises(dc.LeaseLostError):
        superseded.stale.commit()
    superseded.stale.discard()
    superseded.stale.store(Mineral(qid="Q3", name="beryl"))

    with pytest.raises(dc.LeaseLostError, match="refusing to write"):
        superseded.stale.commit()


@pytest.mark.guarantee("INV-10")
def test_discard_before_the_first_refusal_does_not_adopt_the_tids_of_the_new_writer(
    superseded: _Takeover,
) -> None:
    """A rejected federation submit discards too, so a stale coordinator gets here on its own.

    Given a stale writer that discarded after the taker committed, before any refusal
    When it commits a new mineral
    Then the commit raises LeaseLostError
    And the taker, which holds the lease, commits TID 3
    """
    superseded.stale.discard()
    superseded.stale.store(Mineral(qid="Q3", name="beryl"))

    with pytest.raises(dc.LeaseLostError, match="refusing to write"):
        superseded.stale.commit()

    superseded.taker.root[0].name = "rock crystal"
    assert superseded.taker.commit() == 3


@pytest.mark.guarantee("INV-5")
def test_batch_past_the_next_tid_is_refused(backend_at_tid_1: StorageBackend) -> None:
    """A writer that lost count must not leave a gap in the sequence (invariant 5).

    Given a backend at TID 1
    When a batch with TID 3 is applied
    Then it raises LeaseLostError
    And the persisted next TID is still 2
    """
    with pytest.raises(dc.LeaseLostError, match="refusing to write TID 3"):
        backend_at_tid_1.apply(CommitBatch(tid=3, meta={"next_tid": "4"}))

    assert backend_at_tid_1.boot().meta["next_tid"] == "2"


def test_refused_commit_delivers_no_delta(open_writer: WriterOpener) -> None:
    """Given two writers on an empty store, the second one with a consumer attached
    When the second commits behind the first and is refused
    Then the consumer is still at watermark 0
    """
    first, second = open_writer(), open_writer()
    consumer = CountingConsumer()
    second.attach(consumer)
    first.store(Mineral(qid="Q1", name="quartz"))
    first.commit()
    second.store(Mineral(qid="Q2", name="beryl"))

    with pytest.raises(dc.LeaseLostError):
        second.commit()

    assert consumer.watermark == 0


def test_closing_a_stale_writer_keeps_the_index_cache_of_the_new_one(
    disk_takeover: _Takeover, tmp_path: Path
) -> None:
    """Given a taker that closed and left its index cache, and a stale writer with an index
    When the stale writer closes without having noticed the takeover
    Then the cache file is unchanged
    """
    disk_takeover.taker.close()
    cache_of_the_taker = (tmp_path / "s" / "index.cache").read_bytes()

    disk_takeover.stale.close()

    assert (tmp_path / "s" / "index.cache").read_bytes() == cache_of_the_taker


def test_closing_a_refused_writer_keeps_the_lock_file_of_the_new_one(
    disk_takeover: _Takeover, tmp_path: Path
) -> None:
    """Given a stale writer whose commit was refused while the taker is open
    When the stale writer closes
    Then the taker's lock file is unchanged
    """
    lock_of_the_taker = (tmp_path / "s" / "used.lock").read_text()
    with pytest.raises(dc.LeaseLostError):
        disk_takeover.stale.commit()

    disk_takeover.stale.close()

    assert (tmp_path / "s" / "used.lock").read_text() == lock_of_the_taker
