"""What tasks on the owner loop change while an async commit is written (ADR-001, ADR-003).

A commit leaves the loop free while its write (P2) runs on the IO thread. A change made in that
time belongs to the next commit, and the running commit alone reports how it ended.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from contextvars import copy_context
from functools import partial
from typing import Annotated, Any, NamedTuple, cast

import pytest

import datacrystal as dc
from datacrystal.testing import CountingConsumer
from tests.conftest import DevStoreOpener
from tests.unit._parked_photo import ParkedPhoto

StoreFactory = Callable[[], dc.Store]


@dc.entity
class Drawer:
    """A drawer with a natural key, a remark and tags."""

    label: Annotated[str, dc.Unique]
    remark: str = ""
    tags: Annotated[list[str] | None, dc.Index] = None


@dc.entity
class Picture:
    """What parks the commit it is part of."""

    photo: Annotated[bytes | None, dc.Blob] = None
    year: int = 0


D = dc.fields(Drawer)


class _Cabinet(NamedTuple):
    """An async store of the committed drawers A and B, and a buffered picture that parks."""

    store: dc.Store
    astore: dc.AsyncStore
    photo: ParkedPhoto


class _FullDisk(CountingConsumer):
    """A consumer whose sidecar disk is full."""

    def apply(self, delta: dict[str, Any]) -> bool:
        """Fail on every delta."""
        raise OSError("sidecar disk full")


@pytest.fixture
def runner() -> Iterator[asyncio.Runner]:
    """Give the test its own event loop, closed afterwards."""
    with asyncio.Runner() as runner:
        yield runner


async def _wrap(store: dc.Store) -> dc.AsyncStore:
    return dc.AsyncStore(store)


@pytest.fixture
def cabinet(runner: asyncio.Runner, store_factory: StoreFactory) -> Iterator[_Cabinet]:
    """Return a reopened cabinet of the drawers A and B, with a parking picture buffered."""
    with store_factory() as first:
        first.store(Drawer("A", tags=["deep"]))
        first.store(Drawer("B"))
        first.commit()
    store = store_factory()
    astore = runner.run(_wrap(store))
    photo = ParkedPhoto()
    store.store(Picture(photo.source()))
    yield _Cabinet(store, astore, photo)
    astore.close()


def _drawer(store: dc.Store, label: str) -> Drawer:
    found = store.get(Drawer, label=label)
    if found is None:
        raise LookupError(label)
    return found


def _bootstrap[T](store: dc.Store, bootstrap: Callable[[dc.Snapshot], T]) -> T:
    with store.snapshot() as snapshot:
        return bootstrap(snapshot)


async def _while_writing[T](cabinet: _Cabinet, change: Callable[[dc.Store], T]) -> T:
    """Make a change once the commit is being written, then let the commit end."""
    commit = asyncio.create_task(cabinet.astore.commit())
    await asyncio.to_thread(cabinet.photo.writing.wait, 10)
    try:
        return change(cabinet.store)
    finally:
        cabinet.photo.release.set()
        await asyncio.wait({commit})
        commit.exception()


# -- what the running commit reports ------------------------------------------------


async def _overtaken[T](cabinet: _Cabinet, call: Callable[[dc.Store], T]) -> tuple[T, object]:
    """Call once the write is durable but unfinished; return the answer and the commit's outcome."""
    cabinet.photo.release.set()
    commit = asyncio.create_task(cabinet.astore.commit())
    await asyncio.wait({commit}, timeout=0)  # one loop turn starts the write
    deadline = time.monotonic() + 10
    while _bootstrap(cabinet.store, lambda snapshot: snapshot.tid) == cabinet.store.last_tid:
        if time.monotonic() > deadline:
            raise TimeoutError("the write never became durable")
    answer = call(cabinet.store)
    (outcome,) = await asyncio.gather(commit, return_exceptions=True)
    return answer, outcome


def _count(store: dc.Store) -> int | None:
    return store.count(Drawer)


def _sync_commit(store: dc.Store) -> int | None:
    store.store(Drawer("C"))
    return store.commit()


_CALLERS: dict[str, Callable[[dc.Store], int | None]] = {
    "count": _count,
    "sync commit": _sync_commit,
    "discard": dc.Store.discard,
}


@pytest.mark.filterwarnings("error::datacrystal.ConsumerDetachedWarning")
@pytest.mark.parametrize(
    ("caller", "answer"), [("count", 2), ("sync commit", 3), ("discard", 2)]
)
def test_failure_after_the_write_reaches_the_commit_and_no_other_caller(
    runner: asyncio.Runner, cabinet: _Cabinet, caller: str, answer: int
) -> None:
    """Under ``-W error`` a detached consumer makes the commit raise after it is durable.

    Given a durable async commit that its task has not finished, and a consumer that will fail
    When another task finishes it by a count, a synchronous commit or a discard
    Then that call answers as if nothing had failed
    And the awaited commit raises the warning, while the watermark counts the commit
    """
    store = cabinet.store
    store.attach(_bootstrap(store, _FullDisk.bootstrap))

    answered, outcome = runner.run(_overtaken(cabinet, _CALLERS[caller]))

    assert answered == answer
    assert isinstance(outcome, dc.ConsumerDetachedWarning)
    assert store.last_tid == max(answer, 2)


async def _discard_beside_a_failing_write(cabinet: _Cabinet) -> object:
    """Discard while a write runs that will fail; return the outcome of its commit."""
    cabinet.photo.fails = True
    cabinet.photo.release.set()
    commit = asyncio.create_task(cabinet.astore.commit())
    await asyncio.wait({commit}, timeout=0)  # one loop turn starts the write
    cabinet.store.discard()
    (outcome,) = await asyncio.gather(commit, return_exceptions=True)
    return outcome


def test_failed_write_reaches_the_commit_when_a_discard_overtakes_it(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given an async commit whose write will fail
    When the same store discards its buffer during the write
    Then the awaited commit raises the fault, and the watermark stays
    And nothing is left to commit
    """
    outcome = runner.run(_discard_beside_a_failing_write(cabinet))

    assert isinstance(outcome, OSError)
    assert cabinet.store.last_tid == 1
    assert cabinet.store.commit() is None


# -- an object whose delete is being written ----------------------------------------


def _delete(drawer: Drawer, store: dc.Store) -> bool:
    return store.delete(drawer)


def _delete_by_key(store: dc.Store) -> bool:
    return store.delete(Drawer, label="A")


def _delete_instance(store: dc.Store) -> bool:
    return store.delete(_drawer(store, "A"))


def _edit(store: dc.Store) -> Drawer:
    drawer = _drawer(store, "A")
    drawer.remark = "edited"
    return drawer


def _upsert(store: dc.Store) -> None:
    store.upsert(Drawer("A", "first"))


_DELETES = {"by key": _delete_by_key, "by instance": _delete_instance}


@pytest.mark.parametrize("again", ["by key", "by instance"])
def test_deleting_again_during_the_write_buffers_nothing(
    runner: asyncio.Runner, cabinet: _Cabinet, again: str
) -> None:
    """A second delete would name a record that is gone, and no later commit could go through.

    Given an attached consumer and drawer A, whose delete by key is being written
    When a task deletes A once more
    Then nothing is buffered: the call returns False, and the next commit has nothing to do
    """
    cabinet.store.attach(_bootstrap(cabinet.store, CountingConsumer.bootstrap))
    cabinet.store.delete(Drawer, label="A")

    deleted = runner.run(_while_writing(cabinet, _DELETES[again]))

    assert deleted is False
    assert cabinet.store.commit() is None


def test_edit_during_the_write_of_the_delete_is_dropped(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """The delete wins, as over an edit made before the commit (ADR-003).

    Given drawer A, whose delete by key is being written
    When a task reads A and edits it
    Then the next commit has nothing to do, and A is gone
    And a further edit of it is refused
    """
    cabinet.store.delete(Drawer, label="A")

    drawer = runner.run(_while_writing(cabinet, _edit))

    with pytest.raises(dc.DeletedEntityError):
        drawer.remark = "edited again"
    assert cabinet.store.commit() is None
    assert cabinet.store.get(Drawer, label="A") is None


@pytest.mark.parametrize("write", ["succeeds", "fails"])
def test_upsert_during_the_write_of_the_delete_inserts_a_new_drawer(
    runner: asyncio.Runner, cabinet: _Cabinet, write: str
) -> None:
    """The key is free again, as after a buffered delete (ADR-003).

    Given drawer A, whose delete by key is being written
    When a task upserts a drawer A, and once more after the write went through or failed
    Then the next commit leaves one drawer A, with the remark of the last upsert
    """
    cabinet.photo.fails = write == "fails"
    cabinet.store.delete(Drawer, label="A")

    runner.run(_while_writing(cabinet, _upsert))
    cabinet.store.upsert(Drawer("A", "second"))
    cabinet.store.commit()

    assert cabinet.store.pluck(D.label == "A", "remark") == ["second"]


def test_new_drawer_deleted_during_a_failing_write_is_never_inserted(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given an attached consumer and a new drawer C in a commit whose write will fail
    When a task deletes C during the write
    Then the retried commit goes through without C
    """
    cabinet.store.attach(_bootstrap(cabinet.store, CountingConsumer.bootstrap))
    drawer = Drawer("C")
    cabinet.store.store(drawer)
    cabinet.photo.fails = True

    runner.run(_while_writing(cabinet, partial(_delete, drawer)))

    assert cabinet.store.commit() == 2
    assert cabinet.store.get(Drawer, label="C") is None


def test_new_drawer_deleted_during_a_failing_write_can_be_stored_after_a_discard(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given a new drawer C that was deleted during a write that failed
    When the buffer is discarded and C is stored again
    Then C is in the store after the commit
    """
    drawer = Drawer("C")
    cabinet.store.store(drawer)
    cabinet.photo.fails = True
    runner.run(_while_writing(cabinet, partial(_delete, drawer)))

    cabinet.store.discard()
    cabinet.store.store(drawer)
    cabinet.store.commit()

    assert cabinet.store.get(Drawer, label="C") is drawer


# -- other changes during the write -------------------------------------------------


def _add_tag(tags: list[str], _store: dc.Store) -> None:
    tags.append("tall")


def test_tag_added_during_the_write_is_not_found_before_its_own_commit(
    runner: asyncio.Runner, cabinet: _Cabinet, store_factory: StoreFactory
) -> None:
    """The index takes in what was written, not what the list holds by then.

    Given drawer A tagged "wide", whose commit is being written
    When a task adds the tag "tall", and the store is closed without a second commit
    Then the reopened store finds A by "wide" and not by "tall"
    """
    drawer = _drawer(cabinet.store, "A")
    drawer.tags = ["wide"]

    runner.run(_while_writing(cabinet, partial(_add_tag, drawer.tags)))
    cabinet.store.close()

    with store_factory() as reopened:
        assert reopened.count(D.tags.contains("wide")) == 1
        assert reopened.count(D.tags.contains("tall")) == 0


class _Recorder(CountingConsumer):
    """A consumer that keeps the deltas it applied."""

    def __init__(self) -> None:
        super().__init__()
        self.deltas: list[dict[str, Any]] = []

    def apply(self, delta: dict[str, Any]) -> bool:
        """Keep the delta and apply it."""
        self.deltas.append(delta)
        return super().apply(delta)


def _attach_recorder(store: dc.Store) -> _Recorder:
    recorder = cast("_Recorder", _bootstrap(store, _Recorder.bootstrap))
    store.attach(recorder)
    return recorder


def _recorded_during_the_write(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> _Recorder:
    """Commit an edit of A, the delete of B and a picture as uid 7; attach meanwhile."""
    store = cabinet.store
    _drawer(store, "A").remark = "edited"
    store.delete(Drawer, label="B")
    with store.acting_as(dc.Principal(uid=7)):
        return runner.run(_while_writing(cabinet, _attach_recorder), context=copy_context())


def test_consumer_attached_during_the_write_follows_that_commit_and_the_next(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given a commit that began without a consumer and edits A, deletes B, adds a picture
    When a consumer bootstrapped at the watermark is attached during the write
    Then it follows that commit and the next one, and ends up with the state of a fresh one
    """
    store = cabinet.store
    late = _recorded_during_the_write(runner, cabinet)

    store.store(Drawer("C"))
    store.commit()

    assert late.watermark == store.last_tid == 3
    assert late.content() == _bootstrap(store, CountingConsumer.bootstrap).content()


def test_delta_for_a_late_consumer_is_complete(runner: asyncio.Runner, cabinet: _Cabinet) -> None:
    """Given a commit by uid 7 that began without a consumer, edits A, deletes B, sets a root
    When a consumer is attached during the write
    Then its delta names uid 7, the edit and the delete with the payload before, and the root
    """
    cabinet.store.root = [_drawer(cabinet.store, "A")]

    late = _recorded_during_the_write(runner, cabinet)

    (delta,) = late.deltas
    assert (delta["tid"], delta["actor"]) == (2, 7)
    assert delta["at"] > 0
    assert delta["root"] in [op["oid"] for op in delta["ops"] if op["prior"] is None]
    assert sorted((op["op"], op["prior"] is not None) for op in delta["ops"]) == [
        ("delete", True), ("upsert", False), ("upsert", False), ("upsert", True),
    ]
    assert all(op["prior"] != op["payload"] for op in delta["ops"])


async def _commit_result(astore: dc.AsyncStore) -> int | None:
    return await astore.commit()


@pytest.fixture
def debug_cabinet(runner: asyncio.Runner, dev_store_factory: DevStoreOpener) -> Iterator[_Cabinet]:
    """Return a cabinet opened with ``debug=True`` that holds nothing but the buffered picture."""
    store = dev_store_factory(debug=True)
    astore = runner.run(_wrap(store))
    photo = ParkedPhoto()
    store.root = Picture(photo.source())
    yield _Cabinet(store, astore, photo)
    astore.close()


def _set_a_year_too_large_to_store(store: dc.Store) -> None:
    store.root.year = 2**70


def test_value_too_large_set_during_the_write_does_not_fail_that_commit(
    runner: asyncio.Runner, debug_cabinet: _Cabinet
) -> None:
    """The debug fingerprint is taken from the live picture, after the commit is durable.

    Given a picture whose commit is being written
    When a task sets a year that no record can hold, and corrects it afterwards
    Then the watermark counts the first commit, and the next commit is TID 2
    """
    store = debug_cabinet.store

    runner.run(_while_writing(debug_cabinet, _set_a_year_too_large_to_store))

    assert store.last_tid == 1
    store.root.year = 1999
    assert runner.run(_commit_result(debug_cabinet.astore)) == 2


# -- a blob assigned during the write -----------------------------------------------


def _label_chunks() -> list[bytes]:
    return [b"az", b"urite"]


def _new_photo(kind: str) -> bytes | None:
    """Return the azurite photo in one of the forms a blob field accepts, or None for no photo."""
    photos: dict[str, object] = {
        "bytes": b"azurite",
        "source": dc.BlobSource(7, _label_chunks),
        "nothing": None,
    }
    return cast("bytes | None", photos[kind])


def _replace_photo(photo: bytes | None, store: dc.Store) -> None:
    store.root.photo = photo


def _stored_photo(store_factory: StoreFactory) -> bytes | None:
    """Open the store again and read the photo of its root picture."""
    with store_factory() as reopened:
        handle = cast("dc.BlobHandle | None", reopened.root.photo)
        return None if handle is None else handle.bytes()


@pytest.mark.parametrize(
    ("kind", "stored"), [("bytes", b"azurite"), ("source", b"azurite"), ("nothing", None)]
)
def test_photo_assigned_during_the_write_is_stored_by_the_next_commit(
    runner: asyncio.Runner, debug_cabinet: _Cabinet, store_factory: StoreFactory,
    kind: str, stored: bytes | None,
) -> None:
    """Given a picture whose photo is being written
    When a task assigns another photo, or None, during the write
    Then the picture keeps it, the next commit is TID 2, and a reopened store reads it
    """
    store = debug_cabinet.store
    photo = _new_photo(kind)

    runner.run(_while_writing(debug_cabinet, partial(_replace_photo, photo)))

    assert store.root.photo is photo
    assert store.commit() == 2
    store.close()
    assert _stored_photo(store_factory) == stored


def test_photo_assigned_during_a_failing_write_is_stored_by_the_retry(
    runner: asyncio.Runner, debug_cabinet: _Cabinet, store_factory: StoreFactory
) -> None:
    """Given a picture whose photo is being written, by a write that will fail
    When a task assigns another photo during the write, and the commit runs again
    Then a reopened store reads the other photo
    """
    debug_cabinet.photo.fails = True

    runner.run(_while_writing(debug_cabinet, partial(_replace_photo, b"azurite")))
    debug_cabinet.store.commit()
    debug_cabinet.store.close()

    assert _stored_photo(store_factory) == b"azurite"


def _set_year(store: dc.Store) -> None:
    store.root.year = 1999


def test_photo_becomes_a_handle_although_another_field_changes_during_the_write(
    runner: asyncio.Runner, debug_cabinet: _Cabinet
) -> None:
    """Given a picture whose photo is being written
    When a task sets only its year during the write
    Then the photo is a handle that reads the written bytes
    """
    runner.run(_while_writing(debug_cabinet, _set_year))

    assert debug_cabinet.store.root.photo.bytes() == b"topaz"


def _retouch(store: dc.Store) -> None:
    photo = store.root.photo
    photo[:] = b"azurite"
    store.root.photo = photo


def test_bytearray_retouched_and_assigned_again_during_the_write_is_stored(
    runner: asyncio.Runner, cabinet: _Cabinet, store_factory: StoreFactory
) -> None:
    """The field holds the same object as before, with other bytes.

    Given a picture whose photo, a bytearray, is being written
    When a task changes that bytearray and assigns it again, and the store commits
    Then a reopened store reads the changed bytes
    """
    cabinet.store.root = Picture(cast("bytes", bytearray(b"topaz")))

    runner.run(_while_writing(cabinet, _retouch))
    cabinet.store.commit()
    cabinet.store.close()

    assert _stored_photo(store_factory) == b"azurite"


def test_untouched_bytearray_becomes_a_handle_although_another_field_changes(
    runner: asyncio.Runner, cabinet: _Cabinet
) -> None:
    """Given a picture whose photo, a bytearray, is being written
    When a task sets only its year during the write
    Then the photo is a handle that reads the written bytes
    """
    cabinet.store.root = Picture(cast("bytes", bytearray(b"topaz")))

    runner.run(_while_writing(cabinet, _set_year))

    assert cabinet.store.root.photo.bytes() == b"topaz"
