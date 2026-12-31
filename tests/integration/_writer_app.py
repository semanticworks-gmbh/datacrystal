"""Helper app for the writer-lock tests: open a store, then obey one command per stdin line.

    python -m tests.integration._writer_app <store-dir>

``commit`` commits one mineral, ``fork`` leaves a child behind that only waits, and
``commit-in-fork`` commits and closes in a forked child; each answers with one stdout line.
"""

from __future__ import annotations

import os
import signal
import sys

import datacrystal as dc


@dc.entity
class Specimen:
    """A specimen with nothing but its name."""

    name: str


def _answer(text: str) -> None:
    sys.stdout.write(f"{text}\n")
    sys.stdout.flush()


def _commit(store: dc.Store) -> None:
    """Answer with the TID of a new commit, or with the name of the error that refused it."""
    store.store(Specimen(name="quartz"))
    try:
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


def main(path: str) -> None:
    """Hold the store at ``path`` until stdin ends."""
    with dc.Store.open(path) as store:
        _answer("open")
        for line in sys.stdin:
            match line.strip():
                case "commit":
                    _commit(store)
                case "fork":
                    _fork_a_waiting_child()
                case "commit-in-fork":
                    _commit_in_a_forked_child(store)


if __name__ == "__main__":
    main(sys.argv[1])
