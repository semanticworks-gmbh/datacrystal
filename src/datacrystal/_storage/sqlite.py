"""SQLite-as-blob-store: the durable v0.x backend (ROADMAP item 2).

Records are opaque msgpack blobs; SQLite's journal gives crash atomicity (KICKOFF risk 4).
``durability`` is the fsync triad (docs/design/DESIGN.md, "Durability policy"):
``"commit"`` is FULL plus fullfsync on macOS, so every acked commit survives power loss;
``"interval"`` (default) is WAL group-commit, losing at most the commits since the last checkpoint
on OS crash; ``"never"`` is for scratch stores, where OS crash can corrupt the file.
A checkpoint tears the file if its pages land before the WAL they come from, and on macOS a plain
fsync does not keep that order, so every connection sets ``checkpoint_fullfsync``.
"""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import sys
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, cast

from datacrystal._errors import (
    CorruptRecordError,
    DanglingRefError,
    NewerStoreError,
    StoreClosedError,
)
from datacrystal._ids import FORMAT_VERSION
from datacrystal._records import crc as _crc
from datacrystal._storage.fence import refuse_superseded_writer
from datacrystal._storage.protocol import BootInfo, CommitBatch, StoredBlob, StoredRecord

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

# The blobs table is a plain rowid table: blobopen needs the oid as a rowid alias (ADR-007 §2).
# It has no cid column, a deliberate deviation from ADR-007's listed schema (a blob has no class).
# crc is the torn-blob guard, as in the objects table.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS types (
    cid    INTEGER PRIMARY KEY,
    name   TEXT NOT NULL,
    fields TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS objects (
    oid     INTEGER PRIMARY KEY,
    cid     INTEGER NOT NULL,
    tid     INTEGER NOT NULL,
    payload BLOB NOT NULL,
    crc     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS objects_by_cid ON objects (cid);
CREATE TABLE IF NOT EXISTS blobs (
    oid  INTEGER PRIMARY KEY,
    tid  INTEGER NOT NULL,
    size INTEGER NOT NULL,
    hash BLOB NOT NULL,
    crc  INTEGER NOT NULL,
    data BLOB NOT NULL
);
"""

_LOAD_CHUNK = 500


def _check_crc(oid: int, payload: bytes, stored_crc: int) -> None:
    if _crc(payload) != stored_crc:
        raise CorruptRecordError(
            f"record oid={oid} failed its checksum — the store file is damaged"
        )


def _load_many(conn: sqlite3.Connection, oids: list[int]) -> dict[int, StoredRecord]:
    out: dict[int, StoredRecord] = {}
    for start in range(0, len(oids), _LOAD_CHUNK):
        chunk = oids[start:start + _LOAD_CHUNK]
        marks = ",".join("?" * len(chunk))
        for oid, cid, tid, payload, stored_crc in conn.execute(
            f"SELECT oid, cid, tid, payload, crc FROM objects WHERE oid IN ({marks})",
            chunk,
        ):
            _check_crc(oid, payload, stored_crc)
            out[oid] = StoredRecord(oid=oid, cid=cid, tid=tid, payload=payload)
    return out


def _scan_type(conn: sqlite3.Connection, cid: int) -> Iterator[StoredRecord]:
    for oid, tid, payload, stored_crc in conn.execute(
        "SELECT oid, tid, payload, crc FROM objects WHERE cid=? ORDER BY oid",
        (cid,),
    ):
        _check_crc(oid, payload, stored_crc)
        yield StoredRecord(oid=oid, cid=cid, tid=tid, payload=payload)


def _load_blob(conn: sqlite3.Connection, oid: int) -> StoredBlob | None:
    row = conn.execute(
        "SELECT tid, size, hash, crc, data FROM blobs WHERE oid=?", (oid,)
    ).fetchone()
    if row is None:
        return None
    tid, size, h, stored_crc, data = cast("tuple[int, int, bytes, int, bytes]", row)
    if _crc(data) != stored_crc:  # torn-blob guard (ADR-007), CRC checked here
        raise CorruptRecordError(
            f"blob oid={oid} failed its checksum — the store file is damaged"
        )
    return StoredBlob(oid=oid, tid=tid, size=size, hash=h, data=data)


def _read_meta_and_types(conn: sqlite3.Connection) -> BootInfo:
    meta = cast("dict[str, str]", dict(conn.execute("SELECT key, value FROM meta")))
    types: list[tuple[int, str, list[str]]] = []
    for row in conn.execute("SELECT cid, name, fields FROM types ORDER BY cid"):
        cid, name, fields = cast("tuple[int, str, str | None]", row)
        types.append((cid, name, fields.split("\x1f") if fields else []))
    return BootInfo(meta=meta, types=types)


def _closed_underneath() -> StoreClosedError:
    return StoreClosedError(
        "this blob stream's store/snapshot read view was closed underneath it — "
        "a blob stream must not outlive the snapshot or store it came from"
    )


class _SqliteBlobReader(io.RawIOBase):
    """A raw reader over a ``sqlite3.Blob`` (ADR-007 §3).

    Behind an ``io.BufferedReader`` a range read pulls only the spanned bytes (RSS = the buffer).
    ``seek`` past EOF parks the cursor at EOF like ``BytesIO``; reads return ``b""``.
    Closing runs ``on_close``, which releases the pinned WAL read transaction.
    Once its connection closes, every op raises :class:`StoreClosedError`, not ``ProgrammingError``.
    """

    def __init__(self, blob: sqlite3.Blob, on_close: Callable[[], None] | None) -> None:
        self._blob = blob
        self._on_close = on_close
        self._len = len(blob)
        self._overshoot = 0  # bytes the logical cursor sits PAST EOF (seek-past-end)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, b: WriteableBuffer) -> int:
        if self._overshoot:  # cursor parked past EOF → no bytes (file semantics)
            return 0
        window = memoryview(b)
        try:
            chunk = self._blob.read(len(window))
        except sqlite3.ProgrammingError as exc:
            raise _closed_underneath() from exc
        n = len(chunk)
        window[:n] = chunk
        return n

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self.tell() + offset
        elif whence == io.SEEK_END:
            target = self._len + offset
        else:
            raise ValueError(f"invalid whence {whence!r}")
        if target < 0:
            raise ValueError("negative seek position")
        try:
            if target > self._len:  # park at EOF, remember the overshoot
                self._blob.seek(self._len)
                self._overshoot = target - self._len
            else:
                self._blob.seek(target)
                self._overshoot = 0
        except sqlite3.ProgrammingError as exc:
            raise _closed_underneath() from exc
        return target

    def tell(self) -> int:
        try:
            return self._blob.tell() + self._overshoot
        except sqlite3.ProgrammingError as exc:
            raise _closed_underneath() from exc

    def close(self) -> None:
        if self.closed:
            return
        try:
            try:
                self._blob.close()
            except sqlite3.ProgrammingError:
                pass  # connection already torn down — nothing left to release here
        finally:
            try:
                if self._on_close is not None:
                    self._on_close()
            finally:
                super().close()


def _open_blob_stream(
    conn: sqlite3.Connection, oid: int, on_close: Callable[[], None] | None
) -> BinaryIO:
    try:
        blob = conn.blobopen("blobs", "data", oid, readonly=True)
    except sqlite3.OperationalError as exc:  # no row with that rowid in `blobs`
        if on_close is not None:
            on_close()
        raise DanglingRefError(
            f"no blob for oid {oid} in the store — deleted (v0.x deletes are "
            "unchecked, ADR-003) or never committed; the blob reference you "
            "followed is stale"
        ) from exc
    except BaseException:  # any other failure: still release the dedicated view
        if on_close is not None:
            on_close()
        raise
    try:
        return io.BufferedReader(_SqliteBlobReader(blob, on_close))
    except BaseException:  # reader construction failed: don't leak the blob/view
        blob.close()
        if on_close is not None:
            on_close()
        raise


class _Connection(sqlite3.Connection):
    """A connection that leaves the WAL alone unless the process that opened it closes it.

    SQLite checkpoints and removes the WAL when a connection ends; a forked child that closes or
    drops its copy would do so under the next owner of the store. ``check_same_thread=False``:
    commits run on the IO thread and snapshots on any; CPython's sqlite3 is serialized.
    """

    def __init__(self, path: Path) -> None:
        super().__init__(path, isolation_level=None, check_same_thread=False)
        self.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        self._opened_by = os.getpid()

    def close(self) -> None:
        if os.getpid() == self._opened_by:
            self.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
        super().close()


class SqliteReadView:
    """A pinned WAL read transaction over its own connection (ADR-002).

    WAL gives every connection snapshot isolation for the lifetime of a read
    transaction, so this view sees exactly one durable commit boundary no
    matter what commit P2 writes concurrently on the backend's connection.
    Close promptly: an open read transaction blocks WAL checkpoint truncation.
    """

    def __init__(self, path: Path) -> None:
        self._conn: sqlite3.Connection = _Connection(path)
        # This connection never writes: belt and braces over discipline.
        self._conn.execute("PRAGMA query_only=ON")
        # query_only does not stop a checkpoint: a view closed after its store runs the last one.
        self._conn.execute("PRAGMA checkpoint_fullfsync=ON")
        self._conn.execute("BEGIN")
        # The read transaction (and with it the snapshot boundary) starts at
        # the first read, not at BEGIN — pin it now.
        self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        self._closed = False

    def boot(self) -> BootInfo:
        return _read_meta_and_types(self._conn)

    def load_many(self, oids: list[int]) -> dict[int, StoredRecord]:
        return _load_many(self._conn, oids)

    def scan_type(self, cid: int) -> Iterator[StoredRecord]:
        return _scan_type(self._conn, cid)

    def load_blob(self, oid: int) -> StoredBlob | None:
        return _load_blob(self._conn, oid)

    def open_blob_stream(
        self, oid: int, on_close: Callable[[], None] | None = None
    ) -> BinaryIO:
        return _open_blob_stream(self._conn, oid, on_close)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._conn.execute("COMMIT")  # end the read transaction
        self._conn.close()


class SqliteBackend:
    def __init__(self, path: Path | str, *, durability: str = "interval") -> None:
        if durability not in ("commit", "interval", "never"):
            raise ValueError(
                f"durability must be 'commit', 'interval' or 'never', got {durability!r}"
            )
        self._path = Path(path)
        # Commit P2 applies batches from the store's single IO worker thread while the owner thread
        # keeps reading (ADR-001 three-phase commit): interleaved calls are safe, and the engine
        # never issues concurrent *writes* (single IO worker + owner confinement).
        self._conn: sqlite3.Connection = _Connection(self._path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA checkpoint_fullfsync=ON")  # the platforms without it ignore it
        if durability == "commit":
            self._conn.execute("PRAGMA synchronous=FULL")
            if sys.platform == "darwin":
                self._conn.execute("PRAGMA fullfsync=ON")
        elif durability == "interval":
            self._conn.execute("PRAGMA synchronous=NORMAL")
        else:
            self._conn.execute("PRAGMA synchronous=OFF")

    def boot(self) -> BootInfo:
        conn = self._conn
        # executescript() force-commits any open transaction, so the
        # (idempotent) DDL runs in autocommit mode, outside the version check.
        conn.executescript(_SCHEMA)
        self._drop_types_unique_constraint(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='format_version'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('format_version', ?)",
                    (str(FORMAT_VERSION),),
                )
                stored_version = FORMAT_VERSION
            else:
                stored_version = int(row[0])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        if stored_version > FORMAT_VERSION:
            raise NewerStoreError(
                f"store format v{stored_version} is newer than this library "
                f"supports (v{FORMAT_VERSION}); upgrade datacrystal to open it"
            )
        meta = cast("dict[str, str]", dict(conn.execute("SELECT key, value FROM meta")))
        types: list[tuple[int, str, list[str]]] = []
        for row in conn.execute("SELECT cid, name, fields FROM types ORDER BY cid"):
            cid, name, fields = cast("tuple[int, str, str | None]", row)
            types.append((cid, name, fields.split("\x1f") if fields else []))
        return BootInfo(meta=meta, types=types)

    @staticmethod
    def _drop_types_unique_constraint(conn: sqlite3.Connection) -> None:
        """Rebuild ``types`` without the legacy UNIQUE(name), which type lineage (several rows per
        name) forbids.

        Idempotent: a table without the constraint is left alone.
        """
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='types'"
        ).fetchone()
        if row is None or "UNIQUE" not in row[0]:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("ALTER TABLE types RENAME TO types_legacy")
            conn.execute(
                "CREATE TABLE types ("
                "cid INTEGER PRIMARY KEY, name TEXT NOT NULL, fields TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO types SELECT cid, name, fields FROM types_legacy")
            conn.execute("DROP TABLE types_legacy")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def load_many(self, oids: list[int]) -> dict[int, StoredRecord]:
        return _load_many(self._conn, oids)

    def scan_type(self, cid: int) -> Iterator[StoredRecord]:
        return _scan_type(self._conn, cid)

    def load_blob(self, oid: int) -> StoredBlob | None:
        return _load_blob(self._conn, oid)

    def read_view(self) -> SqliteReadView:
        """Return a snapshot-isolated read view on its own connection (ADR-002).

        Safe from any thread: it never touches the backend's shared connection.
        """
        return SqliteReadView(self._path)

    def apply(self, batch: CommitBatch) -> None:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='next_tid'").fetchone()
            refuse_superseded_writer(batch, None if row is None else row[0])
            if batch.new_types:
                conn.executemany(
                    "INSERT INTO types (cid, name, fields) VALUES (?, ?, ?)",
                    [(cid, name, "\x1f".join(fields)) for cid, name, fields in batch.new_types],
                )
            conn.executemany(
                "INSERT OR REPLACE INTO objects (oid, cid, tid, payload, crc) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (r.oid, r.cid, r.tid, r.payload, _crc(r.payload))
                    for r in batch.records
                ],
            )
            if batch.blobs:  # out-of-line bytes (ADR-007), same atomic txn
                conn.executemany(
                    "INSERT OR REPLACE INTO blobs (oid, tid, size, hash, crc, data) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        (b.oid, b.tid, b.size, b.hash, _crc(b.data), b.data)
                        for b in batch.blobs
                    ],
                )
            for sb in batch.blob_streams:  # streamed fill (ADR-007 §4), same txn
                # Allocate the cell, then fill it in place — the bytes are never
                # whole in RAM. crc is accumulated over the chunks and patched in
                # once the fill is verified complete (all inside this txn → still
                # atomic; a torn fill rolls back with the record).
                conn.execute(
                    "INSERT OR REPLACE INTO blobs (oid, tid, size, hash, crc, data) "
                    "VALUES (?, ?, ?, ?, 0, zeroblob(?))",
                    (sb.oid, sb.tid, sb.size, sb.hash, sb.size),
                )
                written = 0
                running_crc = 0
                hasher = hashlib.sha256()
                with conn.blobopen("blobs", "data", sb.oid) as cell:
                    for chunk in sb.open_chunks():
                        if written + len(chunk) > sb.size:
                            raise ValueError(
                                f"streamed blob oid={sb.oid} produced more than "
                                f"its declared size {sb.size} bytes"
                            )
                        cell.write(chunk)
                        running_crc = zlib.crc32(chunk, running_crc)
                        hasher.update(chunk)
                        written += len(chunk)
                if written != sb.size:
                    raise ValueError(
                        f"streamed blob oid={sb.oid} produced {written} bytes "
                        f"but declared size {sb.size} (a sized streamed write "
                        "must fill the whole cell)"
                    )
                if hasher.digest() != sb.hash:
                    # The fill pass disagreed with the pre-TID hashing pass: a
                    # non-deterministic source (or a file edited mid-commit). The
                    # descriptor hash would lie about the stored bytes — reject,
                    # rolling the whole commit back gaplessly (invariant 5).
                    raise ValueError(
                        f"streamed blob oid={sb.oid} bytes changed between the "
                        "hashing pass and the fill pass (the source is "
                        "non-deterministic) — refusing to store a descriptor "
                        "hash that would not match the bytes"
                    )
                conn.execute(
                    "UPDATE blobs SET crc=? WHERE oid=?",
                    (running_crc & 0xFFFFFFFF, sb.oid),
                )
            if batch.deletes:  # physical removal (ADR-003) — no tombstone rows
                conn.executemany(
                    "DELETE FROM objects WHERE oid=?",
                    [(oid,) for oid in batch.deletes],
                )
            conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                list(batch.meta.items()),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._conn.close()
