"""Power-loss-safe file commits for the files the engine writes itself (SQLite syncs its own).

A segmented sidecar commits by naming its new files in a manifest, so the files must be on the
platter before the manifest is.
On macOS ``fsync`` does not give that order: it hands the bytes to the drive, which may write them
in any order (``man 2 fsync``), and only ``F_FULLFSYNC`` empties the drive's cache.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if sys.platform == "darwin":
    import fcntl


def sync_path(path: Path) -> None:
    """Hand a file's bytes, or a directory's entries, to the drive.

    The next :func:`write_manifest` makes them survive a power loss.
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def flush_drive(fd: int) -> None:
    """Put ``fd``, and all bytes synced before it, on the platter.

    A file system without ``F_FULLFSYNC`` (a network mount) gets the plain ``fsync``, as in SQLite.
    """
    if sys.platform == "darwin":
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except OSError:
            pass
        else:
            return
    os.fsync(fd)


def write_manifest(path: Path, manifest: dict[str, object]) -> None:
    """Replace the manifest at ``path``: the commit point of everything synced before this call.

    The first flush puts the named files on the platter before the rename can get there, the
    second makes the rename itself durable, so an acknowledged commit survives a power loss.
    """
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
        f.flush()
        flush_drive(f.fileno())
    os.replace(tmp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        flush_drive(directory)
    finally:
        os.close(directory)
