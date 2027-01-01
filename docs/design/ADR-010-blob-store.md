# ADR-010: Blob bytes as files beside the store file

Status: **Proposed (owner decision pending)**, 2027-01-01.
Number 009 is taken by the draft on index rows, which is on its own branch; the two do not depend on each other.
This ADR would amend [ADR-007](ADR-007-blob-fields.md) and invariant 4, and grow the storage layer, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).
Nothing is built in the engine; a throwaway prototype was attacked in five rounds.
The last one found the points marked **[after the prototype]**: they are decided here, and the prototype does not have them.
**Evidence, measurements and what was not tested: [SPIKE-blob-store.md](SPIKE-blob-store.md).**

## Context

Today the bytes of a `dc.Blob` field sit in the `blobs` table of `data.sqlite`.
A store with 4,000 documents of 1 MB is one file of 4.2 GB, and every backup and every move carries all of it.
The plan is: one store and one writer per organization, on a replicated disk per pod; blobs on the file system first; S3 for the backup, and later also as a place for blobs.

## Decision

1. `Store.open(path, blobs="files")` writes new blobs as files into `<path>/blobs`.
   Without it nothing changes.
2. The place is fixed: same directory, same disk, same lock as `data.sqlite`.
   Who copies, moves or deletes the directory does it with all blobs.
3. Bytes are durable first, then the record commits.
   A crash can leave an unused file, never a record without its file.
4. **One call deletes:** `store.sweep_blobs()` removes every blob that no committed record names, now.
   It deletes all of them or raises.
5. `store.backup(file)` gives a copy of the store file, the names of its blobs, and **a backup folder that belongs to this directory alone**.
   No copy of a store ever cleans up in the folder of another one.
6. `dc.restore_store(...)` builds a store directory, for a restore and for a move.
   Until it has finished, nobody can open that directory.
7. The record keeps the locked `BLOB_EXT` descriptor of ADR-007, byte for byte.

## Procedure 1: restore a backup

1. Stop the pod.
   If it still has the store open, step 3 raises `StoreLockedError`.
2. Download the chosen store file from S3.
3. Run the command.
   After an error or a kill, run it again; it goes on where it stopped.

   ```python
   lacking = dc.restore_store(path, store_file, read_blob, replace=True, without=erased_names)
   ```

   `read_blob(name)` returns the bytes of one blob from the same backup folder, or `None`.
   If blobs are missing, the error names all of them, not only the first **[after the prototype]**.
   `without` holds the names that procedure 3 has deleted since; any other missing blob is an error.
4. Open the store in a script and delete again what was deleted since that backup.
   This includes the records of the blobs in `lacking`; the next backup fails until they are gone.
5. Start the pod.
   Its first backup starts a new backup folder by itself.

What was in the directory before is in `<path>/replaced-<random>`; delete it when you no longer need it.

## Procedure 2: move a store to another disk

1. Optional, to shorten the pause: copy `blobs/` to the new directory while the pod runs.
2. Stop the pod, so that the store is closed cleanly.
3. Run `dc.restore_store(new, old / "data.sqlite", read_from_old)`.
   It reads only the blobs that are not there yet, and refuses a store that was not closed cleanly.
4. Start the pod on the new directory, and check it.
5. Delete the old directory.
   If it opens again before that, it damages nothing of the new one, but both then drift apart, as today.

If the *same* disk is attached to another node, none of this is needed.

## Procedure 3: delete one document for good

Before: no old copy of the store is left, because it would still have the document.
That means the old directory of a move (procedure 2, step 5) and `<path>/replaced-<random>` of a restore.

1. Note the name of this one blob, `name = doc.scan.file_name`, in a record of your own.
   Delete the document and commit both together, so a crash cannot lose the name.
   Do the same each time a file is *replaced* and the old version must go: every version has a name of its own, and only noted names are deleted.
2. Call `sweep_blobs()`.
   If it raises `BlobsInUseError`, wait a moment and try again.
3. If `store.uses_blob(name)` is true, another record has the same blob: stop here.
4. **Make a new backup now.**
   Otherwise the newest backup still has the record but lacks its blob, and the note of step 1 is only on this disk.
5. Delete `<folder>/blobs/<name>` in **every** backup folder in S3, with its old object versions.
   A backup from before `move_blobs_out()` has the bytes inside its store file: delete that backup as a whole.
6. Keep the name for `without` in procedure 1 until the last backup from before today is gone; then delete the note.

**Never delete in S3 what a sweep has removed in general.**
A sweep removes all unused blobs, also of documents that were deleted by mistake and that only the backup still has.
For this reason `sweep_blobs()` returns a number and no names.
Older backups lack this one blob on purpose, and still hold the text of the record until they expire.

## Files and opening

```text
<store>/data.sqlite
<store>/blobs/<OID div 4096, hex>/<blob OID, hex>-<sha256, hex>
<store>/blobs/tmp/<16 hex digits>
<store>/backup-folder          only while the store is closed
<store>/restore.unfinished     only during a restore
```

- The OID alone is no safe name: after a failed commit or a restore it is given out again.
- The hash alone is not used: equal documents would share a file, which needs reference counting (ADR-007 point 6).
  It is visible in the name, so whoever sees the names can check whether a known document is there.
- **Opening is refused, before SQLite creates any file,** when
  - `restore.unfinished` is there
  - `blobs/` holds blobs, but there is no store file, whether a log lies there or not **[after the prototype]**
  - the store file is a fresh backup, and a log (`-wal`) of another store file lies beside it
- It is also refused when `blobs/` is a link or on another disk, or when the store names blob files and `blobs/` is missing.
- After the first `blobs="files"` the store remembers it, and a plain `open` is enough.
- **Format:** that first open stamps the store as format 3, and datacrystal 0.10.0 refuses it with `NewerStoreError`; other stores keep format 2.
  There is no way back in the first version.

## Writing

Phase P2 of the commit, on the IO thread as today:

1. write each blob to `tmp/`, `fsync` it, and rename it to its name
2. `fsync` the directories, then one full flush of the drive (`F_FULLFSYNC` on macOS)
3. begin the SQLite transaction, check the TID, write the records and one row per blob in `blob_files(oid, tid, size, hash)`, commit

- A directory entry counts as durable only after this process has synced the parent; a killed or failed write may have created it.
- A file that is already there is compared and synced again; a damaged one is replaced as a whole.
- A failed commit deletes nothing and takes no TID (invariant 5).
- With `durability="interval"` the syncs stay on, because a commit that survives needs its files; `"never"` skips them.

## Reading

- `handle.bytes()` reads the whole file and checks its SHA-256; a mismatch raises `CorruptRecordError`, a missing file its new subclass `BlobMissingError`.
- `open_blob` reads ranges, and **a range is not checked**, as today; `verify(blobs=True)` reads every blob.
- The gate of ADR-008 W4-3 runs before the bytes are fetched.
- Who can read the directory or the bucket can read every blob; files have mode 0600, directories 0700.

## Deleting

`sweep_blobs()` does, in this order:

1. raise `BlobsInUseError` if a snapshot, stream or backup is open that is **older than the current TID**; a newer one needs none of these files
2. delete the unused rows of `blob_files` and **flush** that transaction; with `"interval"` a power loss could otherwise bring back a record without its file
3. delete the files, **sync their directories**, and only then return

- **A refusal is normal in a busy service: the caller waits and tries again.**
  The snapshot pool of `datacrystal[web]` gives up its kept snapshot first, so only a request that is still reading makes the sweep raise.
- **A stream keeps its snapshot view alive,** also when nobody holds the snapshot object any more.
  So its file stays until the stream is closed or forgotten.
- The first sweep after an open syncs all blob directories, because an earlier one may have been killed after its deletions.
- A handle kept in memory to a swept blob is refused by the commit with `DanglingRefError`.
- It only touches names of the two patterns above, and makes the ownership checks of a commit, the TID included.
- It never runs by itself: until it is called, replaced and deleted blobs stay.

**Blobs still inside SQLite:** `sweep_blobs()` raises until `store.move_blobs_out()` has finished.

- It writes the used blobs to files, drops all blob rows, rebuilds the store file with `VACUUM`, and empties the log.
  Only the rebuild removes small blobs, because SQLite leaves old bytes inside pages that are in use.
  Afterwards no blob bytes are in `data.sqlite` or its log.
- If an open snapshot prevents the last step, it raises and can be repeated.
- **Disk:** all used blobs exist twice until the rebuild.
  After it, the log is as large as the remaining store file, and SQLite's temporary file as well; that one is in the system's temp directory (`SQLITE_TMPDIR`).
- **Time:** mostly the writing of the files: 2 s for 1,000 blobs of 1 MB, 16 to 18 s for 20,000 small ones.
  The rebuild took 3.4 s for 400 MB of remaining records.
- The owner thread is busy during this time, so do it once, in a quiet hour.

## Backup to S3

```python
with store.backup(aside) as b:     # b.folder, b.blobs
    # 1. upload the blobs of b.blobs that <b.folder>/blobs does not have yet
    # 2. publish `aside` in <b.folder> under its final name
    # 3. drop old store files of this folder, then the blobs that no store file left in it names
```

- **Run it in a thread of its own.**
  It reads through its own snapshot, so the owner thread goes on committing; on the owner thread it would stop the service for the whole upload.
- While it is open, a sweep that would need older blobs raises.
- A second `backup` of the same store is refused while one is open.
  If the store is closed during an upload, the next open starts a new folder (below), so the clean-up never runs beside an upload in the same folder.
- Step 3 needs the blob names of every store file that is kept: save `b.blobs` beside each store file.
  A separate clean-up job, or `sync --delete`, would break published backups.
- The store file is published last, so a published backup is complete, also after a kill.

**The backup folder** has a random name.
An open store keeps the name in memory only; a clean close, **with no backup running [after the prototype]**, writes it to `backup-folder`, together with the inode of `data.sqlite` and the number of the file system.

| What happened | Folder |
|---|---|
| clean close, then open, also on another node with the same disk | the same |
| file copy (`cp`, `rsync`), `restore_store`, copy of a running store | a new one |
| kill, crash, forced takeover of the disk | a new one |
| close while a backup still uploads | a new one; the old upload must not publish into a folder that another pod uses |

- A new folder costs one full upload.
  So a pod should close its store when it is told to stop; the lifespan of `datacrystal[web]` does.
- Older folders stay valid and change no more.
  Delete one as a whole when you want none of its backups any more.
- **Not recognized:** a block-level clone or disk snapshot of a store that was *closed*, when clone and original both run.
  Delete `backup-folder` in the clone before its first start.
  The same can happen with a file copy on a file system that gives two disks the same number (XFS can [assumed]); `restore_store` does not copy the file and is safe there.

## What the restore command does

1. It takes the lock of the directory, and of the source directory if that is a store.
2. It writes `restore.unfinished`, and moves an old store with its log, cache and blobs aside.
   So no old `-wal` or `-shm` is ever replayed over the restored file.
3. It copies the store file under a temporary name and checks it.
4. It fetches each blob that is not there yet, and checks its hash.
5. It syncs everything, gives the store file its name, and removes the marker last.

- Copying files by hand is not supported.
  If a pod starts on the empty directory first, its sweep can delete blobs that arrive later; the lock and the marker prevent this only for the command.
- A datacrystal before this ADR does not know the marker.
- Sidecars (search index, parquet mirror, delta log) are not part of a restore; rebuild them.

## `AsyncStore`

It gets every call: `aopen(blobs="files")`, `await sweep_blobs()`, `await move_blobs_out()`, `uses_blob(name)`, and `async with store.backup(file) as b`.

- A sweep and a move out wait for a running commit, and commits wait for them.
- The move out runs in the IO thread, and the copy of a backup in a thread of its own; the upload is the caller's `await`.
- A cancelled task leaves no hold behind.

## Limits

- One pod owns a store (invariant 10).
  A drive shared by several pods without working locks is not supported.
- The text of a deleted *record* can stay in free pages of `data.sqlite`, with or without this ADR; that is a separate defect.
- Deleting a file does not overwrite it on the disk, and disk snapshots keep it.
- Whether a replicated disk kept every flushed write after a failover is a property of that disk, and was not tested.

## Public API

Additive, so the API freeze holds:

- `Store.open(blobs="files")`, the same on `aopen` and in `StoreOpenOptions`
- `sweep_blobs()`, `move_blobs_out()`, `uses_blob(name)`, `backup(file)` on `Store` and `AsyncStore`; `Store.verify(blobs=True)`
- `BlobHandle.file_name`, `dc.restore_store(path, store_file, read_blob, replace=False, without=())`
- `dc.BlobsInUseError`, `dc.BlobMissingError`, `dc.RestoreUnfinishedError`

`blobs=` can take an object later, so S3 fits without a second parameter.
The memory backend keeps its blobs in memory.
COMMIT-DELTA-v2 does not change: deltas carry descriptors, never bytes, so a follower still cannot read a blob.

## Amendments

Nothing below is applied yet; the text goes in when this ADR is accepted.

**ADR-007**, added to point 2:

> With `blobs="files"` the bytes are made durable as files in the store directory before the transaction, and the transaction writes the record and a row in `blob_files` (ADR-010). A crash can leave an unused file, never a record without its bytes.

**Invariant 4 in AGENTS.md**, added at its end:

> Sweeping blobs and moving them out of SQLite are not commits: they change no record, take no TID, and pass the same ownership checks (ADR-010).

## Guarantees before a release

By [PROVING.md](PROVING.md), each with its removal check:

| Guarantee | Critical | Checks |
|---|---|---|
| **BLOB-1** Every committed record finds its blob, after any crash or power loss | yes | SIGKILL at each step; the order of system calls for a new directory, a failed and a killed write, and a sweep |
| **BLOB-2** No sweep takes a file that a record, an open view, a stream or a running backup needs | yes | the model and its replay on the engine; random histories; a sweep during an async commit; the web pool |
| **BLOB-3** A whole read returns the bytes of the descriptor or raises | yes | flipped, shortened, missing and swapped files |
| **BLOB-4** What a sweep or `move_blobs_out` reports as deleted is in no file of the store, and stays gone | yes | a search for the bytes in all files, with blobs from 60 bytes on; the order of system calls; a kill in the middle |
| **BLOB-5** A published backup lacks nothing but the names deleted for good, whatever old copies do | yes | the model with old copies that run backups, and with a close during a backup; the table of backup folders above, on ext4 and XFS |
| **BLOB-6** A directory opens either with the whole restored store or not at all | yes | SIGKILL at each step of the command, with a start after each; early starts before it |

The query, permission and blob tests also run on a store with files.

## Order of work

1. Files, format 3 and the refusals at open; BLOB-1 and BLOB-3.
2. `sweep_blobs()`, sync, async and in the web pool, and `move_blobs_out()`; BLOB-2 and BLOB-4.
3. `backup()`, `restore_store()`, `verify(blobs=True)`, the three procedures as how-to pages, and the amendments; BLOB-5 and BLOB-6.

All three belong in one release.

## Left for later

| Later | What it needs first |
|---|---|
| **S3 as the place for blobs,** or any root outside the store directory | a public `BlobStore` interface (`put`, `read`, `delete`, `list`) with a conformance kit, and the owner mark described in [the spike](SPIKE-blob-store.md#the-owner-mark-for-a-place-outside-the-store-directory); its own ADR |
| encryption per organization | the same interface; until then an encrypted disk and bucket |
| sweeping one blob while others wait, or a waiting time | a user who needs it |
| continuous replication of the store file (ROADMAP item 6) | a rule for blobs that S3 does not have yet |

## Alternatives

- **A blob directory anywhere, with an owner mark, a claim on every open, marks with a waiting time and a targeted erase:** the second design; three blockers were found, and its rules are only needed for a root outside the store directory.
- **A new backup folder for every start of a process:** simpler, and also safe for disk clones, but every restart uploads everything.
- **Count references and delete at once:** a count per blob in every commit, and snapshots and backups would still need protection.
- **Files only above a size:** ADR-007 already rejects such a threshold.
- **The bytes in a second SQLite file:** the same size for backups, and two files in WAL mode do not commit together.
