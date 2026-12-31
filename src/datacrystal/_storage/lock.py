"""The single-writer lock of a store directory (ROADMAP item 2, invariant 10).

The kernel holds the lock on the open file ``used.lock`` and frees it when the owner dies, however
it dies; a paused owner keeps it. Nobody unlinks the file: a lock on a removed file excludes no one.
Its content names the holder and speaks to datacrystal up to 0.10.0, whose lock is a timestamp in
the same file; ``ttl`` and ``clock`` only serve to judge that timestamp.
Reasons and limits: ADR-001, "Implementation notes"; the commit itself is guarded by ``fence.py``.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import time
from collections.abc import Callable
from io import FileIO
from pathlib import Path
from typing import cast
from weakref import WeakSet

from datacrystal._errors import StoreLockedError

logger = logging.getLogger(__name__)

_KERNEL_TOKEN = "kernel-lock"
# Up to 0.10.0 an opener takes over a lock whose timestamp is old: this one never is (year 9999).
_NEVER_EXPIRES = 253_402_300_799

if sys.platform == "win32":
    import msvcrt

    _LOCKED_BYTE = 1 << 30  # far behind the content, which a locked byte would make unreadable

    def _try_lock(file: FileIO) -> bool:
        file.seek(_LOCKED_BYTE)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return False
        return True

    def _unlock(file: FileIO) -> None:
        """Do nothing: closing the file is enough where no process forks."""
else:
    import fcntl

    def _try_lock(file: FileIO) -> bool:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(file: FileIO) -> None:
        fcntl.flock(file, fcntl.LOCK_UN)


class LeaseLock:
    def __init__(self, path: Path, *, ttl: float = 10.0,
                 clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._ttl = ttl
        self._clock = clock
        self._file: FileIO | None = None
        _LOCKS.add(self)

    @property
    def lost(self) -> bool:
        """Whether another process can own the store: the file is closed, removed or replaced."""
        if self._file is None:
            return True
        try:
            return not os.path.samestat(os.fstat(self._file.fileno()), self._path.stat())
        except OSError:
            return True

    def acquire(self) -> None:
        """Take the lock, or raise ``StoreLockedError`` while another owner is alive."""
        while self.lost:  # again if a datacrystal up to 0.10.0 replaced the file meanwhile
            self._free()
            # Unbuffered: the fork hook would wait forever for a buffer another thread was using.
            self._file = self._path.open("a+b", buffering=0)
            self._claim(self._file)

    def release(self) -> None:
        """Free the lock; the emptied file tells every version that the owner closed cleanly."""
        if self._file is not None:
            self._file.truncate(0)
            self._free()

    def _free(self) -> None:
        """Unlock, then close: a subprocess between fork and exec still has the file open."""
        if self._file is not None:
            _unlock(self._file)
            self.close()

    def close(self) -> None:
        """Close the file without unlocking it: in a forked child the lock is the parent's."""
        if self._file is not None:
            self._file.close()
            self._file = None

    def _claim(self, file: FileIO) -> None:
        locked = _try_lock(file)
        holder = _read_holder(file)
        if not locked or self._is_live_heartbeat(holder):
            self._free()
            raise StoreLockedError(
                f"store is in use by pid {holder.get('pid', '?')} on host "
                f"{holder.get('host', '?')} (lock file {self._path}); datacrystal is "
                "single-writer — run one process per store, or see SCALING.md for "
                "multi-process recipes"
            )
        if holder:
            logger.warning("stale_lease_reclaimed", extra={
                "reason": "holder_process_gone" if _is_kernel_locked(holder) else "ttl_expired"})
        file.truncate(0)
        file.write(json.dumps({"pid": os.getpid(), "host": socket.gethostname(),
                               "token": _KERNEL_TOKEN, "ts": _NEVER_EXPIRES}).encode())

    def _is_live_heartbeat(self, holder: dict[str, object]) -> bool:
        """Whether a datacrystal up to 0.10.0, which takes no kernel lock, still refreshes it."""
        ts = holder.get("ts")
        return (not _is_kernel_locked(holder) and isinstance(ts, (int, float))
                and self._clock() - ts <= 2 * self._ttl)


def _is_kernel_locked(holder: dict[str, object]) -> bool:
    return holder.get("token") == _KERNEL_TOKEN


def _read_holder(file: FileIO) -> dict[str, object]:
    """Return what the file says about its holder: nothing after a clean close."""
    file.seek(0)
    try:
        holder = json.loads(file.read())
    except ValueError:
        return {}
    return cast("dict[str, object]", holder) if isinstance(holder, dict) else {}


_LOCKS: WeakSet[LeaseLock] = WeakSet()


def _drop_inherited_locks() -> None:
    """In a forked child, close every lock file.

    An open copy would keep the store locked after the parent died, and a child that commits
    would be a second writer: without its file a lock counts as lost.
    """
    for lock in _LOCKS:
        lock.close()


if sys.platform != "win32":
    os.register_at_fork(after_in_child=_drop_inherited_locks)
