# ADR-010: Blob bytes outside the store file, behind a small `BlobStore` interface

Status: **Proposed (owner decision pending)**, 2026-12-31.
Number 009 is taken by the draft on index rows, which is on its own branch; the two do not depend on each other.
This ADR would amend [ADR-007](ADR-007-blob-fields.md) and invariant 4, and grow the storage layer, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).

## Context

Today the bytes of a `dc.Blob` field sit in the `blobs` table of `data.sqlite`.
A store with 4,000 documents of 1 MB is therefore one file of 4.2 GB, and every backup and every move of the store carries all of it.
The owner's wish: the store only refers to the blob; the first version is the plain file system, and S3 or similar comes later behind the same interface.

A throwaway prototype on commit b83b740 answered the open questions.
Results are marked **[M]** (measured), **[C]** (calculated or read from the code) and **[A]** (assumed).

## Decision in short

- `Store.open(path, blobs=dc.FileBlobStore("..."))` writes new blobs as files; without `blobs=` nothing changes.
- The record keeps the locked `BLOB_EXT` descriptor of ADR-007, byte for byte.
- Bytes are durable first, then the record commits; a crash can leave an unused file, never a record without its file.
- Nothing deletes a file except an explicit `store.sweep_blobs(keep_for=...)`.
- One store has one place for its blobs, and one organization has one store; the engine knows no organizations.

## 1. The interface

Four methods, all in core:

```python
class BlobStore(Protocol):
    def put(self, blobs: Iterable[BlobUpload]) -> None: ...
    def read(self, key: str, start: int, length: int) -> bytes: ...
    def delete(self, keys: Iterable[str]) -> None: ...
    def list(self) -> Iterator[str]: ...
```

- **`put`** takes all blobs of one commit, because that decides the speed: files can share one flush of the drive, and S3 can upload in parallel.
  When it returns, every blob is durable, and a key never shows a half-written blob.
  An upload is a key, a size and a function that yields the chunks; the engine checks length and SHA-256 while the chunks pass, so a source that changed stops the `put` before the key appears.
- **`read`** is a range read without state, so it is a range GET on S3.
  The engine builds the stream of `open_blob` on it.
- **`delete`** ignores keys that are gone.
- **`list`** also returns unfinished uploads, so one rule removes all garbage.
- There is no `exists`, no `open` and no transaction; the prototype needed none for files, S3 and encryption [M].

`FileBlobStore` uses the standard library only.
Core dependencies stay `{msgspec, pyroaring}`.

| Part | Where |
|---|---|
| `BlobStore`, `FileBlobStore`, sweep, moving blobs out | core |
| a conformance kit for own implementations | `datacrystal.testing` |
| `S3BlobStore` | extra `datacrystal[s3]`, later |
| encryption | a wrapper around any `BlobStore`, in user code or a later extra |

## 2. The key

```text
<root or prefix of this store>/<OID div 4096, hex>/<blob OID, hex>-<sha256, hex>
```

- **The locked descriptor is enough to find a blob:** OID, size and hash are in it, and the root comes from `Store.open`.
  No path is stored, so a directory or bucket can be moved.
- **The organization is the root or prefix,** chosen by the application, and never part of a record.
- **There are no versions:** a changed blob gets a new OID, as in ADR-007.
- **The OID alone is not safe.**
  After a restore, the OIDs behind the backup are given out again.
  A restored copy that went on writing beside the original overwrote 5 of its 6 blobs with OID keys, and none with OID and hash [M].
- **The hash alone is not used:** equal documents would share a file, which needs reference counting (rejected in ADR-007 point 6).
- One directory per 4,096 OIDs means that a commit normally syncs one directory.
- The hash is visible in the file name, so whoever sees the names can check whether a known document is there.

**One root per store.**
Two stores start with the same OIDs, so the same letterhead as first document gives the same key.
With a shared prefix, a sweep in one store deleted 1 of 2 blobs of the other [M].
So the store gets a random id in `meta`, the root gets a small `store-id` object, and a mismatch is refused at open.
This is decided here but not built; two stores that claim an empty root at the same moment stay a small gap.

## 3. Writing

Phase P2 of the commit, on the IO thread as today:

1. write each blob to `tmp/<random>`, `fsync` it, and rename it to its key
2. `fsync` the directories, then one full flush of the drive (`F_FULLFSYNC` on macOS)
3. begin the SQLite transaction, check the TID, write the records and one row per blob, commit

| Killed | Left behind | Next open |
|---|---|---|
| while writing files | a file in `tmp/` | unused, swept |
| after the files, before COMMIT | whole files without a record | unused, swept; the OIDs are given out again, and the hash in the key keeps the files apart |
| after COMMIT | nothing | the commit stands |

- **The rows** are in a new table `blob_files(oid, tid, size, hash)`.
  They say that a blob is outside, which blobs a backup needs, and which references are still valid.
- **An existing key** is compared, not overwritten.
  If the bytes are the same, only the sync is repeated, because the crash may have come before it.
- **A failed commit deletes nothing.**
  A writer that lost the store can hold the same document under the same OID as the new owner: when it cleaned up after its refused commit, it deleted a blob the new owner had committed [M].
  Only its own file in `tmp/` may be removed at once.
- **The syncs stay on with `durability="interval"`.**
  SQLite may lose the last commits there, but a commit that survives needs its files.
  `"never"` skips them, as for the store.
- **The TID stays gapless**, because a failed `put` is a failed P2 (invariant 5).
- **A full disk** fails the commit, and after freeing space the next commit takes the next TID [M].
- `F_FULLFSYNC` once per commit instead of once per file: 2,000 files of 1 MB, 20 per commit, took 4 to 11 s instead of 22 to 23 s [M].

## 4. Unused files

Replaced and deleted blobs, failed commits and killed processes leave files behind.
They cannot be deleted at once: two records can share one blob (`b.scan = a.scan` stores the same descriptor), a snapshot may still read it, and a backup may need it.

`store.sweep_blobs(keep_for=timedelta(days=30))` does both steps in one call:

1. **Mark:** every listed file and every row that no record refers to gets a row in `blob_unused(key, since_tid, since_at)`.
   An existing mark keeps its time.
2. **Delete:** a marked file goes when it is still unused, its mark is older than `keep_for`, and no open snapshot or stream began before the mark or at the same TID.
   Its row in `blob_files` is deleted and committed first, then the file, then the mark, so a crash in between only repeats the deletion.

| Who may still need the file | What protects it |
|---|---|
| a running commit | the sweep takes its turn after it, like a commit |
| a snapshot or stream | the engine keeps a list of open views; a view enters it before it starts reading |
| a handle kept in memory | the commit checks each descriptor against `blob_files` and refuses a blob that was swept; a marked one loses its mark |
| a backup or a retained delta log | `keep_for`, which must be longer than backups are kept |
| a restored older store | files it does not know are only marked at first, so they stay for `keep_for` as well |

- File times are never used: a file written a year ago may have become unused a second ago.
- Finding all references means looking for the three fixed bytes of a descriptor in every record; 1,004,000 records with 4,000 blobs took 0.17 to 0.18 s [M].
  It also works for classes that are not imported.
- `keep_for=0` is for a legal deletion: the bytes go at once, and older backups then lack them.
- A sweep refuses to run with uncommitted changes, and makes the same ownership checks as a commit.
- It returns how many files were marked, deleted, kept back by an open view, or **missing**.
- **Limits:** a clock that jumps forward shortens `keep_for`.
  A copy of a store must not sweep the root of the original, because it does not know the newer files of the original.

## 5. Reading

- `handle.bytes()` reads the whole file and checks its SHA-256; a mismatch raises `CorruptRecordError`.
- A missing file raises a new `BlobMissingError`, a subclass of `CorruptRecordError`: it is damage, not a stale reference.
  The record and all other blobs stay readable.
- `open_blob` reads ranges.
  **A range is not checked**, as today; only a whole read or `verify(blobs=True)` finds a flipped bit.
- A stream reads through a buffer of its own, set by the `BlobStore`: for S3 it must be large.
  Reading 1 MB in small steps took 128 GETs and 13.8 s with 8 KB, and 1 GET and 0.1 s with 1 MB, at 100 ms added per call [M].
- Snapshots and other threads read the same immutable files; no lock is needed.
- `verify(blobs=True)` reads every blob and returns the affected `(typename, oid)` pairs; plain `verify()` stays as it is.
- With `AsyncStore`, `handle.bytes()` blocks the event loop as today; for S3 use a snapshot in a worker thread.

## 6. Permissions

- The gate of ADR-008 W4-3 runs in the engine before the bytes are fetched, so it holds for files unchanged; the existing permission tests passed with files [M].
- The interface returns no path or URL, so the library never hands out a way around the gate.
- **Whoever can read the directory or bucket can read every blob.**
  This is no change (ADR-008: an embedded store cannot defend against file access), but separate files are easier to share by mistake.
  `FileBlobStore` creates files with mode 0600 and directories with 0700 (not built).

## 7. Stores with blobs inside and outside

- Reads look into `blob_files` first, then into `blobs`, so old blobs stay readable, and one store can hold both.
- `store.move_blobs_out()` moves the old ones in small batches: write the files, then one transaction adds the rows and deletes the bytes.
  The OID and the descriptor stay, so no record changes and no consumer sees anything.
  1,000 blobs of 1 MB took 2.0 s, and 40 kills in between lost nothing [M].
- The file shrinks only after `VACUUM`: 1,053 MB before, 0.2 MB after [M].
- Moving takes no TID, because no record changes, but it passes the ownership checks of a commit.
- **Format:** the first blob outside stamps the store as format 3.
  datacrystal 0.10.0 then refuses it with `NewerStoreError` [M], instead of calling the blobs deleted.
  A store without outside blobs keeps format 2.
- Opening such a store without `blobs=` is refused.
- There is no way back in the first version.

## 8. Backup, restore, deletion

**Backup:** first the store file, then the blob files.
Blobs never change, so the second step copies only new files.

| Order, while the store is written to [M] | Blobs missing in the backup |
|---|---|
| store file first, no sweep that deletes | 0 of 51 |
| store file first, `keep_for=0` in between | 20 of 51 |
| blob files first | 23 of 54 |

The store file needs SQLite's backup function or a closed store; copying a live file alone loses the write-ahead log.

**Restore:** first the files, then the store file, then `verify(blobs=True)`.
Restore into a new root if the original may still be running.

**Deleting one document:** `delete`, `commit`, `sweep_blobs(keep_for=0)`, and then the backups.

**Deleting an organization:** close the store, delete its directory and everything under its root, and also its backups and, on S3, old object versions.

**Encryption:** a wrapper with one key per organization works behind the four methods [M].
It encrypts in chunks of 64 KB, so ranges still work; writing 1 MB took about 8 ms instead of 4 to 5, and a whole read about 2 ms instead of 0.6 to 0.8.
Throwing the key away makes all copies of the blobs unreadable, **but not the records in `data.sqlite`**, which stay in plain text.
So it does not replace the deletion above; an encrypted volume or bucket is the simpler first step.
The file names, and the size and hash in the record, are not encrypted.

## 9. Several pods

| Blobs on | Works | Price |
|---|---|---|
| the pod's own volume | as on one machine | moving a store still moves all bytes (6 to 7 s per GB in [SPIKE-memory-and-deployment.md](SPIKE-memory-and-deployment.md)), and a dead node takes them along |
| a shared network drive | only the small store file moves | `rename` and `fsync` must be honest there; **not tested** |
| S3 or similar | only the small store file moves | each commit with a blob waits for the upload |

- One pod still owns a store (invariant 10); shared blobs do not make a second writer possible.
- A pod that lost the store can still add files, never change or delete one: keys do not collide, and its sweep is refused.
- **S3**, a stand-in server (RustFS) on the same machine, 100 blobs of 1 MB [M]:

| Added per call | 1 blob per commit | 20 blobs per commit, 8 uploads at once |
|---|---|---|
| 0 ms | 116 per second | 272 per second |
| 100 ms | 8 per second | 52 per second |

- When the storage is away, commits with blobs fail and keep their changes, records stay readable, and the repeated commit takes the next TID [M].
- Uploading before the commit would keep the store free during slow uploads; it can be added later without changing the interface.
- This is not ROADMAP item 16: records stay in SQLite, and S3 as the primary storage stays punted.

## Evidence

**Correctness** [M]:

| Check | Result |
|---|---|
| existing test suite with every SQLite store writing its blobs to files | 4,893 passed, 4 failed: 2 pin the table list, 2 expect format 2 |
| 280 rounds with SIGKILL at six points of commit and sweep, or at a random moment (160 macOS, 60 Linux, 60 Linux with the S3 stand-in); some rounds ended before the kill | 27,531 acknowledged changes, 0 lost, 0 wrong blobs, no garbage after a sweep |
| the same with the record written first, on purpose | 5 of 60 rounds with a missing blob, so the check can fail |
| 1,000 random histories of 60 steps: shared and stale handles, snapshots, backups, reopen, sweep | no needed file deleted, no garbage left |
| the same with one of the four protections removed (300 histories each) | needed files deleted in 52, 145, 98 and 127 histories |
| 6 threads streaming from snapshots during 688 commits with sweeps, 40 s | 77,180 reads, no error |
| order of the real system calls of one commit, checked against a model of a power loss | nothing uncertain when the record is written; without the `fsync` of a file, or without the full flush on macOS, the model finds the hole |

An earlier series of the kill test (160 rounds, no loss) is left out, because its process sometimes ran on for a moment after the kill.

**Size and speed**, 4,000 blobs of 1 MB, one per commit, `durability="interval"`, all runs [M]:

| | Bytes in SQLite | Files |
|---|---|---|
| store file | 4,200 MB | 0.6 MB, and 4,194 MB of blobs |
| macOS, load 5 to 15 | 26, 26, 28, 33, 36 s | 27, 32, 33, 33 and 79 s |
| Linux container | 20, 44 s | 11, 33 s |
| Linux container, before a doubled directory sync was removed | 53, 58 s | 81, 150 s |
| whole read of 1 MB, macOS / Linux | 0.3 / 1.1 ms | 0.7 to 0.9 / 0.9 ms |
| 64 KB from the middle, macOS / Linux | 0.2 to 0.3 / 0.5 to 0.6 ms | 0.2 / 0.1 ms |

- The machine was shared and busy, and equal runs differ by up to three times.
  The safe reading: **import speed is about the same, not better.**
- Files pay a flush in every commit; SQLite with `"interval"` does not and may lose the last commits on a power loss.
- A blob of 200 MB: the longest commit took 1.0 s with files and 12.6 s in SQLite (one run each).
- **Small blobs get clearly slower:**

| One blob per commit | Bytes in SQLite | Files |
|---|---|---|
| 4 KB, Linux / macOS | 0.2 / 0.5 to 0.7 ms | 1.3 to 1.8 / 7 to 10 ms |
| 100 KB, Linux / macOS | 0.8 to 2.9 / 2.2 to 2.5 ms | 9 to 11 / 6 to 8 ms |

So this is for documents, and for backups and moves, not for making a store faster.

## Defects in today's engine that this found

Both are on main and can be fixed without this ADR [M]:

- **Bytes are never deleted:** after replacing a blob and deleting its record, both blobs are still in `data.sqlite`.
  Disk space is not reused, and a deleted document stays readable in the file.
- **Wrong bytes without an error:** a `BlobHandle` of one store, assigned to a record of another, stores only its descriptor.
  After a reopen the second store returned the bytes of a different blob that has the same OID there; the hash in the descriptor did not match and was not compared.

## Public behaviour and API

Additive, so the API freeze holds:

- `Store.open(blobs=...)` and `aopen(blobs=...)`
- `dc.BlobStore`, `dc.BlobUpload`, `dc.FileBlobStore`, `dc.BlobMissingError`
- `Store.sweep_blobs(keep_for=...)`, `Store.move_blobs_out()`, `Store.verify(blobs=True)`
- `datacrystal.testing.check_blob_store`

The `StorageBackend` protocol keeps its present methods; the SQLite backend holds the `BlobStore`, and sweep and move are new methods of the backend.
The memory backend keeps its blobs in memory.
COMMIT-DELTA-v2 does not change: deltas carry descriptors, never bytes.
A follower therefore still cannot read a blob; a shared `BlobStore` would allow it later, since the descriptor is enough to find the key.

## Amendments

Nothing below is applied yet; the text goes in when this ADR is accepted.

**ADR-007**, added to point 2:

> With a `BlobStore` the bytes are made durable outside the store before the transaction, and the transaction writes the record and a row in `blob_files` (ADR-010). A crash can leave an unused file, never a record without its bytes.

**ADR-007**, point 7, last sentence:

> The mapping is defined in ADR-010; it does not wait for an object-store backend for records.

**Invariant 4 in AGENTS.md**, added at its end:

> Sweeping and moving blob bytes is not a commit: it changes no record, takes no TID, and passes the same ownership checks (ADR-010).

**ROADMAP item 16**, added:

> Blob bytes on S3 are not part of this item (ADR-010).

## Tests and guarantees before a release

By [PROVING.md](PROVING.md), each with its removal check:

| Guarantee | Critical | Checks |
|---|---|---|
| **BLOB-1** Every committed record finds its blob, after any crash | yes | SIGKILL at each step of commit, sweep and move, for bytes and `BlobSource`; the order of system calls against the power-loss model, removing each sync in turn |
| **BLOB-2** A sweep never deletes a file that a record, an open view or a backup younger than `keep_for` needs | yes | property: random histories against a plain set of needed keys, removing each of the four protections; exhaustive over all histories of a few steps with two records; threads that open views during a sweep |
| **BLOB-3** A whole read returns the bytes of the descriptor or raises | yes | flipped, shortened, missing and swapped files; a handle of another store |
| **BLOB-4** After `keep_for`, a sweep leaves no unused file | no | the same histories as BLOB-2 |

- INV-5 gets a check with a failing `put`, and INV-10 one that a writer that lost the store cannot sweep or move.
- The query, permission and blob tests run on a third store kind with files.
- A fitness gate counts calls: one `put` per commit, one `read` per whole read.
- Every `BlobStore`, S3 included, must pass the conformance kit and the kill test.

## Order of work

1. Refuse a handle of another store, and compare the hash of the descriptor on read (defect).
2. `sweep_blobs()` for blobs inside SQLite (defect).
3. `BlobStore`, `FileBlobStore` and the conformance kit, not yet used by the engine; the syscall model test.
4. `Store.open(blobs=)`: write and read path, tables, format 3, `store-id`; BLOB-1 and BLOB-3.
5. Sweep for files: marks, `keep_for`, open views; BLOB-2 and BLOB-4.
6. `move_blobs_out()`.
7. `verify(blobs=True)`, how-to pages for backup, restore and deletion, and the amendments.
8. Later, on its own: `datacrystal[s3]`, tested in CI against a local server and once against real S3.

Steps 4 to 7 belong in one release; steps 1 and 2 can ship at once.

## Alternatives

- **No table, only the descriptor:** enough for reading, but then a commit cannot tell that a kept handle points to a swept file without asking the file system or S3.
- **Count references and delete at once:** a count per blob in every commit, and snapshots and backups would still need the delay.
- **Move to a trash folder instead of marking:** a read of a snapshot would have to look in two places, and S3 has no rename.
- **Files only above a size:** saves the small blobs, but the place of a blob would depend on its size; ADR-007 already rejects such a threshold.
- **The bytes in a second SQLite file:** the same size for backups, and two files in WAL mode do not commit together [C].

## Not tested

- A real power loss, a network drive, real S3, a Kubernetes cluster, x86, Windows, and volumes with other sync behaviour.
- More than 4,000 files or 4.2 GB in one store, and listing a very large bucket.
- `AsyncStore` with a sweep during a commit; the prototype does not queue the sweep.
- Followers, the delta log, full-text search and Arrow together with files, beyond the existing tests.
- An S3 upload of a large blob in parts: the prototype holds the whole blob in memory, and its encryption wrapper does too.
- The parts that are only decided here: `store-id`, file modes, `verify(blobs=True)`, the refusal to sweep with uncommitted changes, and the ownership checks of sweep and move.
