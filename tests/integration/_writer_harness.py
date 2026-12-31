"""What the writer-lock tests share: a writer process to command, and a race for dead stores."""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
import subprocess
import threading
from collections.abc import MutableSequence, Sequence
from contextlib import suppress
from multiprocessing.synchronize import Barrier
from pathlib import Path
from typing import IO, cast

import datacrystal as dc
from tests.integration._crash_harness import ROOT, app_command

ANSWER_DEADLINE_SECONDS = 20.0
RACE_STEP_DEADLINE_SECONDS = 20.0


class WriterProcess:
    """A process that holds a store open and answers commands (see ``_writer_app``).

    It leads a process group of its own, so its forked children end with it.
    """

    def __init__(self, directory: Path) -> None:
        self.process = subprocess.Popen(
            app_command("tests.integration._writer_app", str(directory)),
            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
        )
        self.pid = self.process.pid
        self._read_answer()

    def ask(self, command: str) -> str:
        """Send one command and return the answer."""
        stdin = cast("IO[str]", self.process.stdin)
        stdin.write(f"{command}\n")
        stdin.flush()
        return self._read_answer()

    def answers_until_exit(self) -> list[str]:
        """Return every further answer; the output ends once the process and its children did."""
        watchdog = threading.Timer(ANSWER_DEADLINE_SECONDS, self._kill_group)
        watchdog.start()
        answers = cast("IO[str]", self.process.stdout).read().split()
        watchdog.cancel()
        return answers

    def wait_until_stopped(self) -> None:
        """Block until SIGSTOP has taken effect."""
        os.waitpid(self.pid, os.WUNTRACED)

    def wait_until_exited_unreaped(self) -> None:
        """Block until the process is a zombie: dead, but its pid still exists."""
        os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)

    def end(self) -> None:
        """Kill the process and its children if they still run, and reap it."""
        self._kill_group()
        cast("IO[str]", self.process.stdin).close()
        cast("IO[str]", self.process.stdout).close()
        self.process.wait()

    def _kill_group(self) -> None:
        with suppress(ProcessLookupError, PermissionError):  # gone; macOS says EPERM for zombies
            os.killpg(self.pid, signal.SIGKILL)

    def _read_answer(self) -> str:
        watchdog = threading.Timer(ANSWER_DEADLINE_SECONDS, self._kill_group)
        watchdog.start()
        answer = cast("IO[str]", self.process.stdout).readline().strip()
        watchdog.cancel()
        return answer


def is_running(pid: int) -> bool:
    """Whether a process with this pid exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def leave_dead_holders(parent: Path, count: int) -> list[Path]:
    """Create store directories as a datacrystal up to 0.10.0 leaves them when its writer dies."""
    directories = [parent / f"s{number}" for number in range(count)]
    holder = json.dumps({"pid": 1, "token": "dead", "ts": 1000.0, "host": "gone"})
    for directory in directories:
        directory.mkdir()
        (directory / "used.lock").write_text(holder)
    return directories


def _race(directories: Sequence[Path], barrier: Barrier, wins: MutableSequence[int], me: int) -> None:
    """Try every store in step with the other racers; a winner holds it until all have tried."""
    for number, directory in enumerate(directories):
        barrier.wait(RACE_STEP_DEADLINE_SECONDS)
        try:
            store = dc.Store.open(directory, cache_index=False)
        except dc.StoreLockedError:
            store = None
        barrier.wait(RACE_STEP_DEADLINE_SECONDS)
        if store is not None:
            wins[me * len(directories) + number] = 1
            store.close()


def owners_per_store(directories: Sequence[Path], *, racers: int) -> list[int]:
    """Return how many of ``racers`` processes owned each store at the same time."""
    spawn = multiprocessing.get_context("spawn")
    barrier = spawn.Barrier(racers)
    wins = spawn.RawArray("i", racers * len(directories))
    processes = [
        spawn.Process(target=_race, args=(directories, barrier, wins, me)) for me in range(racers)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join()
    return [sum(wins[number::len(directories)]) for number in range(len(directories))]
