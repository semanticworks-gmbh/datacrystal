"""Helper app for the writer-lock tests: open a store, then obey one command per stdin line.

    python -m tests.integration._writer_app <store-dir>

``commit`` commits one mineral and ``close`` closes the store. ``fork`` leaves a child behind that
only waits, ``fork-in-c`` one that never ran Python's fork hooks, and ``fork-and-exit-later`` one
that uses and closes the inherited store on SIGUSR1 and exits. ``commit-in-fork`` commits and closes
in a forked child, and ``fork-while-opening`` forks while threads open other stores. Each answers
with one stdout line.
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading

import datacrystal as dc

OPENING_THREADS = 4
FORKS_WHILE_OPENING = 100


@dc.entity
class Specimen:
    """A specimen with nothing but its name."""

    name: str


def _answer(text: str) -> None:
    sys.stdout.write(f"{text}\n")
    sys.stdout.flush()


def _commit(store: dc.Store) -> None:
    """Answer with the TID of a new commit, or with the name of the error that refused it."""
    try:
        store.store(Specimen(name="quartz"))
        _answer(str(store.commit()))
    except dc.DataCrystalError as refusal:
        _answer(type(refusal).__name__)


def _fork_a_waiting_child() -> None:
    if os.fork() == 0:
        _answer(str(os.getpid()))  # from the child: only then has it run its after-fork hooks
        signal.pause()


def _commit_in_a_forked_child(store: dc.Store) -> None:
    child = os.fork()
    if child == 0:
        _commit(store)
        store.close()
        os._exit(0)
    os.waitpid(child, 0)


def _fork_a_child_that_exits_later(store: dc.Store) -> None:
    if os.fork() == 0:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        _answer(str(os.getpid()))
        signal.sigwait({signal.SIGUSR1})
        try:
            store.snapshot().close()
        except dc.DataCrystalError as refusal:
            _answer(type(refusal).__name__)
        store.close()
        sys.exit()  # unlike os._exit, this drops the inherited connections


def _fork_in_c() -> None:
    """Leave a child as every subprocess is between its fork and its exec: it holds all files."""
    libc = ctypes.PyDLL(None)
    child = libc.fork()
    if child == 0:
        libc.pause()
    _answer(str(child))


def _fork_while_threads_open_stores(path: str) -> None:
    done = threading.Event()

    def open_and_close(directory: str) -> None:
        while not done.is_set():
            dc.Store.open(directory).close()

    threads = [
        threading.Thread(target=open_and_close, args=(f"{path}-{number}",))
        for number in range(OPENING_THREADS)
    ]
    for thread in threads:
        thread.start()
    for _ in range(FORKS_WHILE_OPENING):
        child = os.fork()
        if child == 0:
            os._exit(0)
        os.waitpid(child, 0)
    done.set()
    for thread in threads:
        thread.join()
    _answer("every child ended")


def main(path: str) -> None:
    """Hold the store at ``path`` until stdin ends."""
    with dc.Store.open(path) as store:
        _answer("open")
        for line in sys.stdin:
            match line.strip():
                case "commit":
                    _commit(store)
                case "close":
                    store.close()
                    _answer("closed")
                case "fork":
                    _fork_a_waiting_child()
                case "fork-and-exit-later":
                    _fork_a_child_that_exits_later(store)
                case "commit-in-fork":
                    _commit_in_a_forked_child(store)
                case "fork-in-c":
                    _fork_in_c()
                case "fork-while-opening":
                    _fork_while_threads_open_stores(path)


if __name__ == "__main__":
    main(sys.argv[1])
