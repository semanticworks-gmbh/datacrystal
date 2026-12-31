"""One writer per store across processes (invariant 10): races, kills, pauses and forks."""

from __future__ import annotations

import os
import signal
import socket
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import datacrystal as dc
from tests.integration._writer_harness import (
    WriterProcess,
    is_running,
    leave_dead_holders,
    owners_per_store,
)

WriterStarter = Callable[[], WriterProcess]
RACED_STORES = 60


@pytest.fixture
def start_writer(tmp_path: Path) -> Iterator[WriterStarter]:
    """Yield a function that starts a process holding the store in ``tmp_path / "s"`` open."""
    started: list[WriterProcess] = []

    def start() -> WriterProcess:
        writer = WriterProcess(tmp_path / "s")
        started.append(writer)
        return writer

    yield start
    for writer in started:
        writer.end()


@pytest.fixture
def writer(start_writer: WriterStarter) -> WriterProcess:
    """Return a process that holds the store open."""
    return start_writer()


@pytest.fixture
def orphan_of_a_killed_writer(writer: WriterProcess) -> int:
    """Return the pid of a live child whose parent held the store and was SIGKILLed."""
    child = int(writer.ask("fork"))
    writer.process.kill()
    writer.process.wait()
    return child


@pytest.mark.guarantee("INV-10")
def test_exactly_one_of_eight_processes_takes_over_a_dead_writers_store(tmp_path: Path) -> None:
    """Given 60 store directories that dead writers left behind
    When eight processes open each of them at the same instant
    Then every store has exactly one owner
    """
    stores = leave_dead_holders(tmp_path, RACED_STORES)

    owners = owners_per_store(stores, racers=8)

    assert owners == [1] * RACED_STORES


def test_locked_store_names_the_process_and_host_that_hold_it(
    writer: WriterProcess, tmp_path: Path
) -> None:
    """Given a store that another process holds open
    When it is opened here
    Then StoreLockedError names the pid and the host of the holder
    """
    with pytest.raises(
        dc.StoreLockedError, match=f"pid {writer.pid} on host {socket.gethostname()}"
    ):
        dc.Store.open(tmp_path / "s")


@pytest.mark.guarantee("INV-10")
def test_store_of_a_killed_but_unreaped_writer_opens_at_once(
    writer: WriterProcess, tmp_path: Path
) -> None:
    """A parent that never reaps its children, as pid 1 in many containers, leaves the pid behind.

    Given a writer that committed TID 1, was SIGKILLed and is still a zombie
    When the store is opened
    Then it is at TID 1
    """
    writer.ask("commit")
    writer.process.kill()
    writer.wait_until_exited_unreaped()

    with dc.Store.open(tmp_path / "s") as reopened:
        assert reopened.last_tid == 1


@pytest.mark.guarantee("INV-10")
def test_paused_writer_keeps_the_store_and_commits_after_it_resumes(
    writer: WriterProcess, tmp_path: Path
) -> None:
    """A pause is not a death: nobody takes the store over, whatever ttl the opener passes.

    Given a writer at TID 1 that SIGSTOP paused
    When the store is opened here with a ttl of zero
    Then the open raises StoreLockedError
    And the resumed writer commits TID 2
    """
    writer.ask("commit")
    os.kill(writer.pid, signal.SIGSTOP)
    writer.wait_until_stopped()

    with pytest.raises(dc.StoreLockedError):
        dc.Store.open(tmp_path / "s", lock_ttl=0.0)

    os.kill(writer.pid, signal.SIGCONT)
    assert writer.ask("commit") == "2"


def test_forked_child_does_not_keep_the_store_of_its_dead_parent(
    orphan_of_a_killed_writer: int, tmp_path: Path
) -> None:
    """Given a writer that forked a child and was SIGKILLed while the child lives on
    When the store is opened
    Then a store is returned while the child still runs
    """
    with dc.Store.open(tmp_path / "s") as reopened:
        assert isinstance(reopened, dc.Store)
        assert is_running(orphan_of_a_killed_writer)


@pytest.mark.guarantee("INV-10")
def test_forked_child_cannot_commit_to_the_inherited_store(writer: WriterProcess) -> None:
    """Given a process that holds a store at TID 1
    When a child it forked commits to the inherited store and closes it
    Then the child's commit raises StoreClosedError
    And the parent commits TID 2
    """
    writer.ask("commit")

    outcome = writer.ask("commit-in-fork")

    assert outcome == "StoreClosedError"
    assert writer.ask("commit") == "2"


@pytest.mark.guarantee("INV-10")
def test_store_stays_locked_after_a_forked_child_closed_it(
    writer: WriterProcess, tmp_path: Path
) -> None:
    """Given a process that holds a store and whose forked child closed the inherited one
    When the store is opened here
    Then the open raises StoreLockedError
    """
    writer.ask("commit-in-fork")

    with pytest.raises(dc.StoreLockedError):
        dc.Store.open(tmp_path / "s")


@pytest.mark.guarantee("INV-10")
def test_orphaned_child_leaves_the_store_of_its_dead_parent_untouched(
    writer: WriterProcess, tmp_path: Path
) -> None:
    """SQLite checkpoints and removes the WAL on close, under the next owner if there is one.

    Given a writer that committed, forked a child and was SIGKILLed
    When the child tries a snapshot, closes the inherited store and exits
    Then the snapshot raises StoreClosedError
    And the WAL still holds the commit
    """
    writer.ask("commit")
    child = int(writer.ask("fork-and-exit-later"))
    writer.process.kill()
    wal = tmp_path / "s" / "data.sqlite-wal"
    committed = wal.read_bytes()

    os.kill(child, signal.SIGUSR1)

    assert writer.answers_until_exit() == ["StoreClosedError"]
    assert wal.read_bytes() == committed


def test_closed_store_opens_again_while_a_subprocess_is_still_starting(
    writer: WriterProcess, tmp_path: Path
) -> None:
    """Between fork and exec a subprocess has every file of its parent open, the lock file too.

    Given a process that closed its store after it forked a child that ran no fork hook
    When the store is opened here
    Then a store is returned while the child still runs
    """
    child = int(writer.ask("fork-in-c"))
    writer.ask("close")

    with dc.Store.open(tmp_path / "s") as reopened:
        assert isinstance(reopened, dc.Store)
        assert is_running(child)


def test_fork_while_other_threads_open_stores_never_hangs_the_child(
    writer: WriterProcess,
) -> None:
    """The fork hook touches lock files that another thread was using when the process forked.

    Given a process whose threads keep opening and closing stores
    When it forks a hundred children, each of which exits at once
    Then every child ends
    """
    assert writer.ask("fork-while-opening") == "every child ended"
