"""What a read on the owner loop answers while an async commit runs (ADR-001, ADR-002).

A commit leaves the loop free while its write (P2) runs on the IO thread, so reads can fall into
two moments: the rows are written but not committed, or they are durable but the engine has not
finished the commit. The first must answer as before the commit, the second as after it.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Annotated, NamedTuple, cast

import pytest

import datacrystal as dc
from datacrystal._storage.sqlite import SqliteBackend, SqliteReadView
from tests.conftest import Locality

StoreFactory = Callable[[], dc.Store]


@dc.entity
class Specimen:
    """A cabinet specimen that can name where it was found and the specimen it was split from."""

    label: Annotated[str, dc.Unique]
    name: str
    locality: dc.Lazy[Locality] | None = None
    split_from: dc.Lazy[Specimen] | None = None
    photo: Annotated[bytes | None, dc.Blob] = None


@dc.entity(frozen=True)
class CabinetNote:
    """A note without a natural key, so that no commit builds its index beforehand."""

    text: str
    kind: Annotated[str, dc.Index] = "misc"


class _ParkedPhoto:
    """A photo whose second read, the one inside the write, waits until the test lets it go on."""

    def __init__(self) -> None:
        self.reads = 0
        self.writing = threading.Event()
        self.release = threading.Event()
        self.fails = False

    def chunks(self) -> Iterable[bytes]:
        """Yield the photo; the write is the second reader."""
        self.reads += 1
        if self.reads == 2:
            self.writing.set()
            if not self.release.wait(timeout=10):
                raise TimeoutError("the test forgot to release the write")
            if self.fails:
                raise OSError("injected write fault")
        return [b"topaz"]


class _Cabinet(NamedTuple):
    """An async cabinet with one buffered commit: S2 renamed, S3 deleted, S4 and a note added."""

    store: dc.Store
    astore: dc.AsyncStore
    photo: _ParkedPhoto


def _labels(specimens: Iterable[Specimen | None]) -> str:
    return ", ".join(sorted("none" if s is None else s.label for s in specimens))


def _alps(store: dc.Store) -> Locality:
    return store.query(Locality)[0]


def _specimen(store: dc.Store, label: str) -> Specimen:
    found = store.get(Specimen, label=label)
    if found is None:
        raise LookupError(label)
    return found


def _origin_of_the_first(store: dc.Store) -> str:
    try:
        return cast("dc.Lazy[Specimen]", _specimen(store, "S1").split_from).get().label
    except dc.DanglingRefError:
        return "dangling"


def _photo_of_the_first(store: dc.Store) -> str:
    return cast("dc.BlobHandle", _specimen(store, "S1").photo).bytes().decode()


READS: dict[str, Callable[[dc.Store], object]] = {
    "count": lambda store: store.count(Specimen),
    "count residual": lambda store: store.count(dc.fields(Specimen).name == "malachite"),
    "count on a cold index": lambda store: store.count(dc.fields(CabinetNote).kind == "misc"),
    "explain": lambda store: store.explain(Specimen).extent,
    "pluck": lambda store: ", ".join(sorted(store.pluck(Specimen, "name"))),
    "query": lambda store: _labels(store.query(Specimen)),
    "query_iter": lambda store: _labels(store.query_iter(Specimen)),
    "get": lambda store: _labels([store.get(Specimen, label="S3")]),
    "get_many": lambda store: _labels(store.get_many(Specimen, label=["S3", "S4"])),
    "incoming": lambda store: _labels(store.incoming(_alps(store))),
    "Lazy": _origin_of_the_first,
    "blob": _photo_of_the_first,
    "verify": lambda store: len(store.verify()),
}

ANSWERS = pytest.mark.parametrize(
    ("surface", "before", "after"),
    [
        ("count", 3, 3),
        ("count residual", 0, 1),
        ("count on a cold index", 1, 2),
        ("explain", 3, 3),
        ("pluck", "azurite, beryl, quartz", "malachite, quartz, topaz"),
        ("query", "S1, S2, S3", "S1, S2, S4"),
        ("query_iter", "S1, S2, S3", "S1, S2, S4"),
        ("get", "S3", "none"),
        ("get_many", "S3, none", "S4, none"),
        ("incoming", "S1", "S1, S4"),
        ("Lazy", "S3", "dangling"),
        ("blob", "quartz", "quartz"),
        ("verify", 0, 0),
    ],
)


@pytest.fixture
def runner() -> Iterator[asyncio.Runner]:
    """Give the test its own event loop, closed afterwards."""
    with asyncio.Runner() as runner:
        yield runner


async def _wrap(store: dc.Store) -> dc.AsyncStore:
    return dc.AsyncStore(store)


@pytest.fixture
def cabinet(runner: asyncio.Runner, store_factory: StoreFactory) -> Iterator[_Cabinet]:
    """Return a reopened cabinet of S1, S2 and S3 with the changes of the next commit buffered."""
    with store_factory() as first:
        alps = Locality(qid="alps", name="Alps")
        beryl = Specimen(label="S3", name="beryl")
        first.store(Specimen(label="S1", name="quartz", locality=dc.Lazy.of(alps),
                             split_from=dc.Lazy.of(beryl), photo=b"quartz"))
        first.store(Specimen(label="S2", name="azurite"))
        first.store(CabinetNote(text="opened"))
        first.commit()
    store = store_factory()
    astore = runner.run(_wrap(store))
    photo = _ParkedPhoto()
    _specimen(store, "S2").name = "malachite"
    store.store(Specimen(label="S4", name="topaz", locality=dc.Lazy.of(_alps(store)),
                         photo=cast("bytes", dc.BlobSource(5, photo.chunks))))
    store.store(CabinetNote(text="topaz added"))
    store.delete(Specimen, label="S3")
    yield _Cabinet(store, astore, photo)
    astore.close()


async def _read_while_writing(cabinet: _Cabinet, surface: str) -> object:
    """Read once the commit's rows are written, then let the commit end."""
    commit = asyncio.create_task(cabinet.astore.commit())
    await asyncio.to_thread(cabinet.photo.writing.wait, 10)
    try:
        return READS[surface](cabinet.store)
    finally:
        cabinet.photo.release.set()
        await asyncio.wait({commit})
        commit.exception()


async def _read_once_durable(cabinet: _Cabinet, surface: str) -> object:
    """Read after the write is durable, in a loop turn before the commit could finish."""
    cabinet.photo.release.set()
    commit = asyncio.create_task(cabinet.astore.commit())
    await asyncio.wait({commit}, timeout=0)  # one loop turn starts the write
    _block_until_durable(cabinet.store)
    try:
        return READS[surface](cabinet.store)
    finally:
        await commit


def _block_until_durable(store: dc.Store) -> None:
    deadline = time.monotonic() + 10
    while True:
        with store.snapshot() as snapshot:
            if snapshot.tid > store.last_tid:
                return
        if time.monotonic() > deadline:
            raise TimeoutError("the write never became durable")


async def _commit_overtaken_by_a_sync_one(cabinet: _Cabinet) -> tuple[int | None, int | None]:
    """Commit a second change synchronously while the async commit still runs."""
    cabinet.photo.release.set()
    overtaken = asyncio.create_task(cabinet.astore.commit())
    await asyncio.wait({overtaken}, timeout=0)
    cabinet.store.store(CabinetNote(text="overtaking"))
    second = cabinet.store.commit()
    return await overtaken, second


@ANSWERS
def test_read_during_the_write_answers_as_before_the_commit(
    runner: asyncio.Runner, cabinet: _Cabinet, surface: str, before: object, after: object
) -> None:
    """Given an async commit whose rows are written but not committed
    When a task on the loop reads
    Then the answer is the one from before the commit
    """
    answer = runner.run(_read_while_writing(cabinet, surface))

    assert answer == before


@ANSWERS
def test_read_during_the_write_leaves_the_next_read_right(
    runner: asyncio.Runner, cabinet: _Cabinet, surface: str, before: object, after: object
) -> None:
    """An index first built during the write must still take in the commit.

    Given an async commit during whose write a task read, and that then succeeded
    When the same read runs again
    Then the answer is the one from after the commit
    """
    runner.run(_read_while_writing(cabinet, surface))

    answer = READS[surface](cabinet.store)

    assert answer == after


@ANSWERS
def test_read_during_a_failing_write_leaves_no_trace_of_it(
    runner: asyncio.Runner, cabinet: _Cabinet, surface: str, before: object, after: object
) -> None:
    """Given an async commit during whose write a task read, and whose write then failed
    When the same read runs again
    Then the answer is still the one from before the commit
    """
    cabinet.photo.fails = True
    runner.run(_read_while_writing(cabinet, surface))

    answer = READS[surface](cabinet.store)

    assert answer == before


@ANSWERS
def test_read_of_a_durable_unfinished_commit_answers_as_after_it(
    runner: asyncio.Runner, cabinet: _Cabinet, surface: str, before: object, after: object
) -> None:
    """Given an async commit that is durable while the loop has not finished it yet
    When a task on the loop reads
    Then the answer is the one from after the commit
    """
    answer = runner.run(_read_once_durable(cabinet, surface))

    assert answer == after


class _ViewCountingBackend(SqliteBackend):
    """A SQLite backend that counts the read views it opened and those still open."""

    opened = 0
    still_open = 0

    def read_view(self) -> SqliteReadView:
        """Open a view that counts itself out when it is closed."""
        self.opened += 1
        self.still_open += 1
        return _CountedView(self)


class _CountedView(SqliteReadView):
    def __init__(self, backend: _ViewCountingBackend) -> None:
        super().__init__(backend._path)
        self._backend = backend

    def close(self) -> None:
        self._backend.still_open -= not self._closed
        super().close()


async def _views_after_a_read_beside_a_write(backend: _ViewCountingBackend) -> tuple[int, int]:
    """Read twice in one loop turn while a write is parked; return the views a turn later."""
    photo = _ParkedPhoto()
    astore = dc.AsyncStore(dc.Store._from_backend(backend))
    astore.store(Specimen(label="S1", name="quartz",
                          photo=cast("bytes", dc.BlobSource(5, photo.chunks))))
    commit = asyncio.create_task(astore.commit())
    await asyncio.to_thread(photo.writing.wait, 10)
    astore.pluck(Specimen, "name")
    astore.pluck(Specimen, "label")
    await asyncio.wait({commit}, timeout=0)
    views = backend.opened, backend.still_open
    photo.release.set()
    await commit
    astore.close()
    return views


def test_view_of_a_read_during_the_write_is_closed_in_the_same_turn(
    runner: asyncio.Runner, tmp_path: Path
) -> None:
    """A view held at every COMMIT would let the WAL grow without bound.

    Given an async commit whose rows are written but not committed
    When a task reads twice in one turn of the loop
    Then both reads share one view, and it is closed once the turn is over
    """
    backend = _ViewCountingBackend(tmp_path / "data.sqlite")

    opened, still_open = runner.run(_views_after_a_read_beside_a_write(backend))

    assert opened == 1
    assert still_open == 0


def test_sync_commit_during_an_async_one_takes_the_next_tid(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given an async commit that still runs
    When the same store commits synchronously
    Then the async commit returns TID 2 and the sync one TID 3
    And the watermark is 3
    """
    tids = runner.run(_commit_overtaken_by_a_sync_one(cabinet))

    assert tids == (2, 3)
    assert cabinet.store.last_tid == 3


async def _commit_overtaken_by_a_discard(cabinet: _Cabinet) -> int | None:
    """Discard the buffer synchronously while the async commit still runs."""
    cabinet.photo.release.set()
    overtaken = asyncio.create_task(cabinet.astore.commit())
    await asyncio.wait({overtaken}, timeout=0)
    cabinet.store.discard()
    return await overtaken


def test_discard_during_an_async_commit_keeps_that_commit(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given an async commit that still runs
    When the same store discards its buffer
    Then the commit returns TID 2
    And its new specimen is there
    """
    tid = runner.run(_commit_overtaken_by_a_discard(cabinet))

    assert tid == 2
    assert cabinet.store.count(dc.fields(Specimen).label == "S4") == 1
