"""What the delta log and the Parquet mirror put on the platter before a manifest names it.

A manifest is the commit point of both, so a power loss must never leave one that names bytes
which did not land.
The recorder follows the sync calls instead of cutting the power: on macOS ``fsync`` only reaches
the drive's cache and ``F_FULLFSYNC`` empties it, elsewhere ``fsync`` is enough.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import pytest

pytest.importorskip("pyarrow", reason="datacrystal[arrow] extra not installed")

import datacrystal as dc
from datacrystal.arrow import ArrowMirror
from datacrystal.deltalog import DeltaLog


@dc.entity
class Drawer:
    """A numbered drawer of the cabinet."""

    number: Annotated[int, dc.Unique]


class Platter:
    """The inodes a power loss would leave intact, now and when the last manifest was renamed."""

    def __init__(self) -> None:
        """Start with nothing synced."""
        self._in_drive_cache: set[int] = set()
        self.now: set[int] = set()
        self.at_the_last_commit: set[int] = set()

    def fsync(self, fd: int) -> None:
        """Record a plain fsync: on macOS it reaches the drive's cache only."""
        self._in_drive_cache.add(os.fstat(fd).st_ino)
        if sys.platform != "darwin":
            self.now |= self._in_drive_cache

    def fcntl(self, fd: int, command: int, arg: object = 0) -> int:
        """Record an F_FULLFSYNC, which empties the drive's cache; ignore other commands."""
        if sys.platform == "darwin":
            import fcntl

            if command == fcntl.F_FULLFSYNC:
                self.now |= self._in_drive_cache | {os.fstat(fd).st_ino}
        return 0


@pytest.fixture
def platter(monkeypatch: pytest.MonkeyPatch) -> Platter:
    """Return a record of what has reached the platter, in place of the real sync calls."""
    record = Platter()
    rename = os.replace

    def recording_rename(source: Path, target: Path) -> None:
        record.at_the_last_commit = set(record.now)
        rename(source, target)

    monkeypatch.setattr("os.fsync", record.fsync)
    monkeypatch.setattr("os.replace", recording_rename)
    if sys.platform == "darwin":
        monkeypatch.setattr("fcntl.fcntl", record.fcntl)
    return record


@pytest.fixture
def cabinet(tmp_path: Path) -> Iterator[dc.Store]:
    """Yield an open store without records."""
    with dc.Store.open(tmp_path / "store") as store:
        yield store


@pytest.fixture
def log_of_one_commit(tmp_path: Path, platter: Platter, cabinet: dc.Store) -> Path:
    """Return the directory of a delta log that recorded one commit."""
    cabinet.attach(DeltaLog(tmp_path / "log"))
    cabinet.store(Drawer(number=1))
    cabinet.commit()
    return tmp_path / "log"


@pytest.fixture
def mirror_of_two_commits(tmp_path: Path, platter: Platter, cabinet: dc.Store) -> ArrowMirror:
    """Return a mirror that wrote one segment per commit, for two commits."""
    mirror = ArrowMirror(tmp_path / "mirror")
    cabinet.attach(mirror)
    cabinet.store(Drawer(number=1))
    cabinet.commit()
    cabinet.store(Drawer(number=2))
    cabinet.commit()
    return mirror


def _inodes(directory: Path, pattern: str) -> set[int]:
    return {path.stat().st_ino for path in directory.glob(pattern)}


def test_delta_log_segment_is_on_the_platter_before_the_manifest_names_it(
    log_of_one_commit: Path, platter: Platter
) -> None:
    """Given a delta log that recorded one commit
    When the platter at the rename of its manifest is examined
    Then the segment, its directory and the manifest are on it
    """
    segments = _inodes(log_of_one_commit, "data/*.dlog")

    assert len(segments) == 1
    assert segments <= platter.at_the_last_commit
    assert _inodes(log_of_one_commit, "data") <= platter.at_the_last_commit
    assert _inodes(log_of_one_commit, "manifest.json") <= platter.at_the_last_commit


def test_delta_log_commit_is_on_the_platter_once_acknowledged(
    log_of_one_commit: Path, platter: Platter
) -> None:
    """Given a store commit that a delta log recorded
    When the commit has returned
    Then the renamed manifest is on the platter: its directory was synced to it
    """
    assert log_of_one_commit.stat().st_ino in platter.now


def test_mirror_segments_are_on_the_platter_before_the_manifest_names_them(
    mirror_of_two_commits: ArrowMirror, platter: Platter
) -> None:
    """Given a mirror that wrote a segment in each of two commits
    When the platter at the rename of its manifest is examined
    Then both segments and their directory are on it
    """
    directory = mirror_of_two_commits.parquet_dir(Drawer)
    segments = _inodes(directory, "*.parquet")

    assert len(segments) == 2
    assert segments | {directory.stat().st_ino} <= platter.at_the_last_commit


def test_compacted_segment_is_on_the_platter_before_the_old_ones_go(
    mirror_of_two_commits: ArrowMirror, platter: Platter
) -> None:
    """Given a mirror of two segments
    When it is compacted, which deletes them once the manifest names their replacement
    Then the replacement was on the platter at the rename of the manifest
    """
    mirror_of_two_commits.compact()

    segments = _inodes(mirror_of_two_commits.parquet_dir(Drawer), "*.parquet")
    assert len(segments) == 1
    assert segments <= platter.at_the_last_commit
