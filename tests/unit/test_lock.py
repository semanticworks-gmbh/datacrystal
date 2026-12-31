"""The single-writer lock within one process; across processes: test_writer_lock.py."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

import datacrystal as dc
from datacrystal._storage.lock import LeaseLock
from tests.conftest import Mineral

LockBuilder = Callable[..., LeaseLock]
NOW = 1000.0
YEAR_3000 = 32_503_680_000.0


class _ReplacingClock:
    """A clock that lets an older datacrystal refresh its lock file each time it is read."""

    def __init__(self, path: Path, holder: Mapping[str, object]) -> None:
        self._path = path
        self._holder = holder

    def __call__(self) -> float:
        refreshed = self._path.with_suffix(".lock.tmp")
        _write_holder_file(refreshed, self._holder)
        refreshed.replace(self._path)
        return NOW


def _write_holder_file(path: Path, holder: Mapping[str, object]) -> None:
    path.write_text(json.dumps(holder))


def _heartbeat(ts: float) -> dict[str, object]:
    """Return what a datacrystal up to 0.10.0 writes: a timestamp it refreshes, no kernel lock."""
    return {"pid": 4711, "token": "0.10.0", "ts": ts, "host": "older-version"}


@pytest.fixture
def lock_path(tmp_path: Path) -> Path:
    """Return where the lock file of the tests lives."""
    return tmp_path / "used.lock"


@pytest.fixture
def new_lock(lock_path: Path) -> Iterator[LockBuilder]:
    """Yield a builder for locks on lock_path, at time NOW, and release every lock it built."""
    built: list[LeaseLock] = []

    def build(ttl: float = 10.0, clock: Callable[[], float] = lambda: NOW) -> LeaseLock:
        lock = LeaseLock(lock_path, ttl=ttl, clock=clock)
        built.append(lock)
        return lock

    yield build
    for lock in built:
        lock.release()


@pytest.fixture
def store_at_tid_1(tmp_path: Path) -> Iterator[dc.Store]:
    """Yield a store on disk with one commit."""
    with dc.Store.open(tmp_path / "s") as store:
        store.store(Mineral(qid="Q1", name="quartz"))
        store.commit()
        yield store


@pytest.mark.guarantee("INV-10")
def test_second_open_fails_loudly_while_the_first_is_open(tmp_path: Path) -> None:
    """Given a store open in this process
    When the same directory is opened a second time
    Then the open raises StoreLockedError naming the single-writer rule
    """
    with dc.Store.open(tmp_path / "s"), pytest.raises(dc.StoreLockedError, match="single-writer"):
        dc.Store.open(tmp_path / "s")


def test_store_opens_again_after_a_clean_close(tmp_path: Path) -> None:
    """Given a store that was opened and closed cleanly
    When the same directory is opened again
    Then a store is returned
    """
    dc.Store.open(tmp_path / "s").close()
    with dc.Store.open(tmp_path / "s") as reopened:
        assert isinstance(reopened, dc.Store)


@pytest.mark.guarantee("INV-10")
def test_release_empties_the_lock_file_and_never_removes_it(
    lock_path: Path, new_lock: LockBuilder
) -> None:
    """A lock on a removed file excludes no one, so the file must stay the same one.

    Given an acquired lock
    When it is released
    Then the same file is still there and holds nothing
    """
    lock = new_lock()
    lock.acquire()
    inode = lock_path.stat().st_ino

    lock.release()

    assert lock_path.stat().st_ino == inode
    assert lock_path.read_text() == ""


@pytest.mark.guarantee("INV-10")
def test_lock_file_never_looks_expired_to_an_older_version(
    lock_path: Path, new_lock: LockBuilder
) -> None:
    """An older datacrystal takes a lock over once its timestamp is 2 * ttl old or its pid is gone.

    Given a lock file path without a file
    When a lock is acquired on it
    Then the file names this process and host with a timestamp beyond the year 3000
    """
    new_lock().acquire()

    holder = json.loads(lock_path.read_text())
    assert holder["pid"] == os.getpid()
    assert holder["host"] == socket.gethostname()
    assert holder["ts"] > YEAR_3000


@pytest.mark.guarantee("INV-10")
def test_fresh_heartbeat_of_an_older_version_is_refused(
    lock_path: Path, new_lock: LockBuilder
) -> None:
    """Given a lock file that an older datacrystal refreshed exactly two ttls ago
    When a lock is acquired on it
    Then acquiring raises StoreLockedError naming the pid and the host in the file
    """
    _write_holder_file(lock_path, _heartbeat(NOW - 2.0))

    with pytest.raises(dc.StoreLockedError, match="pid 4711 on host older-version"):
        new_lock(ttl=1.0).acquire()


def test_expired_heartbeat_of_an_older_version_is_taken_over(
    lock_path: Path, new_lock: LockBuilder
) -> None:
    """Given a lock file that an older datacrystal refreshed more than two ttls ago
    When a lock is acquired on it
    Then the lock file names this process
    """
    _write_holder_file(lock_path, _heartbeat(NOW - 2.1))

    new_lock(ttl=1.0).acquire()

    assert json.loads(lock_path.read_text())["pid"] == os.getpid()


@pytest.mark.guarantee("INV-10")
def test_lock_file_replaced_during_the_takeover_is_judged_again(
    lock_path: Path, new_lock: LockBuilder
) -> None:
    """A paused older version can resume and refresh its file while an opener judges it expired.

    Given an expired lock file that its holder replaces with a fresh one while it is read
    When a lock is acquired on it
    Then acquiring raises StoreLockedError
    """
    _write_holder_file(lock_path, _heartbeat(0.0))
    lock = new_lock(clock=_ReplacingClock(lock_path, _heartbeat(NOW)))

    with pytest.raises(dc.StoreLockedError):
        lock.acquire()


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"ts": "yesterday"}'])
def test_lock_file_without_a_readable_holder_is_free(
    lock_path: Path, new_lock: LockBuilder, content: str
) -> None:
    """Given a lock file that nobody holds and that names no holder
    When a lock is acquired on it
    Then the lock is not lost
    """
    lock_path.write_text(content)
    lock = new_lock()

    lock.acquire()

    assert not lock.lost


@pytest.mark.guarantee("INV-10")
def test_commit_after_the_lock_file_was_removed_is_refused(
    store_at_tid_1: dc.Store, tmp_path: Path
) -> None:
    """Whoever removes the file lets a second writer in, so the first one must stop.

    Given a store at TID 1 whose lock file was removed
    When it commits a new mineral
    Then the commit raises LeaseLostError
    And the store is still at TID 1
    """
    (tmp_path / "s" / "used.lock").unlink()
    store_at_tid_1.store(Mineral(qid="Q2", name="beryl"))

    with pytest.raises(dc.LeaseLostError, match="refusing to write"):
        store_at_tid_1.commit()

    assert store_at_tid_1.last_tid == 1


@pytest.mark.guarantee("INV-10")
def test_commit_after_the_lock_file_was_replaced_is_refused(
    store_at_tid_1: dc.Store, tmp_path: Path
) -> None:
    """Given a store at TID 1 whose lock file was removed and that a second store then opened
    When the first store commits a new mineral
    Then the commit raises LeaseLostError
    And the second store commits TID 2
    """
    (tmp_path / "s" / "used.lock").unlink()
    with dc.Store.open(tmp_path / "s") as second:
        store_at_tid_1.store(Mineral(qid="Q2", name="beryl"))
        second.store(Mineral(qid="Q3", name="topaz"))

        with pytest.raises(dc.LeaseLostError, match="refusing to write"):
            store_at_tid_1.commit()

        assert second.commit() == 2


def test_store_opened_by_a_relative_path_commits_after_a_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a store opened by a relative path in a process that then changed its directory
    When it commits a mineral
    Then the commit has TID 1
    """
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path)
    with dc.Store.open("s") as store:
        monkeypatch.chdir(tmp_path / "elsewhere")
        store.store(Mineral(qid="Q1", name="quartz"))

        assert store.commit() == 1
