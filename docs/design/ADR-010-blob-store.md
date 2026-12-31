# ADR-010: Blob bytes outside the store file, behind a small `BlobStore` interface

Status: **Proposed (owner decision pending)**, 2026-12-31.
Number 009 is taken by the draft on index rows, which is on its own branch; the two do not depend on each other.
This ADR would amend [ADR-007](ADR-007-blob-fields.md) and invariant 4, and grow the storage layer, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).

## Context

Today the bytes of a `dc.Blob` field sit in the `blobs` table of `data.sqlite`.
A store with 4,000 documents of 1 MB is therefore one file of 4.2 GB, and every backup and every move of the store carries all of it.
The owner's wish: the store only refers to the blob; the first version is the plain file system, and S3 or similar comes later behind the same interface.
The deployment is decided: one store and one writer per organization, on replicated network disks, with a backup of every store in S3.

A throwaway prototype on commit b83b740 answered the open questions; a second round attacked it and corrected this text.
Results are marked **[M]** (measured), **[C]** (calculated or read from the code) and **[A]** (assumed).

## Decision in short

- `Store.open(path, blobs=dc.FileBlobStore("..."))` writes new blobs as files; without `blobs=` nothing changes.
- The record keeps the locked `BLOB_EXT` descriptor of ADR-007, byte for byte.
- Bytes are durable first, then the record commits; a crash can leave an unused file, never a record without its file.
- Only two calls delete a file: `sweep_blobs(keep_for=...)` and `erase_blobs([handle])`.
  Both first make the change in the store durable, and check before each file that the blob root is still theirs.
- One store has one place for its blobs, and one organization has one store; the engine knows no organizations.

## 1. The interface

```python
class BlobStore(Protocol):
    def put(self, blobs: Iterable[BlobUpload]) -> None: ...
    def read(self, key: str, start: int, length: int) -> bytes: ...
    def delete(self, keys: Iterable[str]) -> None: ...
    def list(self) -> Iterator[str]: ...
```

- **`put`** takes all blobs of one commit, because files can share one flush of the drive, and S3 can upload in parallel.
  When it returns, every blob is durable, and a key never shows a half-written blob.
  An upload is a key, a size and a function that yields the chunks; the engine checks length and SHA-256 while they pass.
- **`put` on an existing key** compares the bytes: equal ones are only synced again, because a crash may have come before the sync; different ones mean a damaged file, which is replaced as a whole.
- **`read`** is a range read without state, a range GET on S3; the engine builds the stream of `open_blob` on it.
- **`delete`** ignores keys that are gone.
- **`list`** returns everything in the root, unfinished uploads included.

`FileBlobStore` uses the standard library only and belongs in core, like the interface, the sweep and moving blobs out.
A conformance kit goes into `datacrystal.testing`, `S3BlobStore` later into the extra `datacrystal[s3]`, and encryption is a wrapper around any `BlobStore` outside core.

## 2. Keys and the owner mark

```text
<root of this store>/<OID div 4096, hex>/<blob OID, hex>-<sha256, hex>
<root of this store>/tmp/<random>
<root of this store>/owner          "<store id> <claim number> <random>"
```

- **The locked descriptor is enough to find a blob:** OID, size and hash are in it, and the root comes from `Store.open`, so a directory or bucket can be moved.
- **The OID alone is not safe:** a restored copy that went on writing beside the original overwrote 5 of its 6 blobs with OID keys, and none with OID and hash [M].
- **The hash alone is not used,** because equal documents would share a file, which needs reference counting (rejected in ADR-007 point 6).
- The hash is visible in the file name, so whoever sees the names can check whether a known document is there.

**The owner mark** protects the root against another store and against an older copy of the same store.

- Every open raises the claim number, first in the store file (flushed), then in the root.
  A kill in between leaves the store ahead, and it may open again.
- **At open:** another store id is refused.
  A store file with a lower number than the root is refused, because a newer copy has been opened since.
  A store that has blobs but finds no mark is refused too: the directory is wrong or not mounted.
- **Before each deletion of a file** the mark must be the one this session wrote.
  Without this check, an old pod deleted 5 of the new owner's 6 blobs after only the store file had been moved [M].
- **`Store.open(..., adopt=True)`** is for a restore or a forced takeover: it accepts a lower number, takes the next one, and clears all marks of unused files (section 4).
  It never accepts another store id.
- **The sweep only touches names of the two patterns above,** so `owner` and unknown files stay, on S3 as well.
- **Limits:** the check and the deletion are two steps.
  An old pod that is paused exactly between them while a new one opens can still delete one file, if the new one has just written the same document under the same OID; the model finds this case.
  Two stores that claim an empty root in the same moment are noticed only at the next sweep or open.
  So the mark is the second line; the first is that the old pod is closed before a move.

## 3. Writing

Phase P2 of the commit, on the IO thread as today:

1. write each blob to `tmp/<random>`, `fsync` it, and rename it to its key
2. `fsync` the directories, then one full flush of the drive (`F_FULLFSYNC` on macOS)
3. begin the SQLite transaction, check the TID, write the records and one row per blob in `blob_files(oid, tid, size, hash)`, commit

- **When a directory entry counts as durable:** only after this process has synced the parent directory successfully.
  That the directory exists proves nothing, because a failed or killed `put` may have created it.
  Creating the root syncs its parent too; the parent itself is the caller's.
- **Killed** before the SQLite commit: files without a record, swept later.
  The OIDs are given out again, and the hash in the key keeps the files apart.
- **A failed commit deletes nothing.**
  A writer that lost the store deleted a blob of the new owner when it cleaned up after its refused commit [M].
- **The syncs stay on with `durability="interval"`:** SQLite may lose the last commits there, but a commit that survives needs its files.
  `"never"` skips them, as for the store.
- **The TID stays gapless** (invariant 5), also after a full disk [M].
- One `F_FULLFSYNC` per commit instead of per file: 2,000 files of 1 MB, 20 per commit, took 4 to 11 s instead of 22 to 23 s [M].

## 4. Deleting

Replaced and deleted blobs, failed commits and killed processes leave files behind.
They cannot go at once: two records can share one blob, a snapshot may still read it, and a backup may need it.

**`store.sweep_blobs(keep_for=timedelta(days=30))`** does two steps in one call:

1. **Mark:** every file and every row that no record refers to gets a row in `blob_unused(key, since_tid, since_at)`; an existing mark keeps its time.
2. **Delete:** a marked file goes when it is still unused, its mark is older than `keep_for`, and no open snapshot or stream began before the mark or at the same TID.

**`store.erase_blobs([handle])`** deletes exactly these blobs, now, for a document that must go.
It raises and deletes nothing if a committed record still refers to one of them, or while a snapshot or stream is open.
Everything else keeps its waiting time; the earlier way, a sweep with `keep_for=0`, also deleted 9 replaced blobs that a backup still needed [M].
A version that was replaced before is a blob of its own: erase its old handle when replacing it.

**The order, for both:** the row in `blob_files` is deleted, that transaction is **flushed** (`synchronous=FULL`, on macOS also `fullfsync`), then the file goes, then the mark.
With `durability="interval"` a commit is not flushed; without this rule a power loss could bring back the record without its file [M, order of system calls].
A crash in between only leaves work for the next sweep.

| Who may still need the file | What protects it |
|---|---|
| a running commit | the sweep takes its turn after it; `AsyncStore.sweep_blobs` waits for the commit lock |
| a snapshot or stream | the engine keeps a list of open views; a view enters it before it starts reading |
| a handle kept in memory | the commit refuses a blob that was swept; a marked one loses its mark |
| a backup | `keep_for`, see section 6 |
| a restored store | `adopt=True` clears the marks, which belong to another history |
| the new owner after a move | the owner mark |

- **`AsyncStore`:** a sweep beside a running commit broke the first prototype at the 10th commit and lost 3 of 9 acknowledged blobs [M].
  Queued behind the commit lock, 60 of 60 commits and their blobs survived [M].
  This is a condition for a release, with its own test.
- File times are never used: a file written a year ago may have become unused a second ago.
- Finding all references means looking for the three fixed bytes of a descriptor in every record; 1,004,000 records with 4,000 blobs took 0.17 to 0.18 s [M].
- Both calls make the ownership checks of a commit, the TID included.
- **Limit:** a clock that jumps forward shortens `keep_for`.

## 5. Reading and permissions

- `handle.bytes()` reads the whole file and checks its SHA-256; a mismatch raises `CorruptRecordError`.
- A missing file raises a new `BlobMissingError`, a subclass of it; the record and all other blobs stay readable.
- `open_blob` reads ranges, and **a range is not checked**, as today; `verify(blobs=True)` reads every blob.
- The buffer of a stream belongs to the `BlobStore`: reading 1 MB in small steps took 128 GETs and 13.8 s with 8 KB, and 1 GET and 0.1 s with 1 MB, at 100 ms added per call [M].
- The gate of ADR-008 W4-3 runs before the bytes are fetched, so it holds for files unchanged [M], and the interface returns no path or URL.
- **Whoever can read the directory or bucket can read every blob.**
  Files have mode 0600 and directories 0700.

## 6. Backup, restore, legal deletion

**Backup to S3**, in this order:

1. copy the store file aside with SQLite's backup function; copying a live file alone loses the write-ahead log
2. upload the blobs that its `blob_files` names and the backup does not have yet
3. publish the store file under its final name, last

So a published backup is always complete; one killed half way is never published [M].
The first step flushes the store first: otherwise a power loss could undo a commit that only the backup still knows, and a later sweep would take its blob (found by the model).
The copy carries claim number 0, so it opens only with `adopt=True`.

**`keep_for` and backups are two different things:**

| The backup | `keep_for` must outlast |
|---|---|
| has its own copy of the blobs (decided here: S3) | one backup run, and a copy made for a move |
| relies on the live root | the oldest backup |

In the first case the backup needs a retention of its own: a blob may leave S3 only when no kept store file names it.
A mirror that repeats deletions, such as `sync --delete`, breaks older backups, unless the bucket keeps old versions at least as long as the backups.

**Continuous replication of the store file** (Litestream, ROADMAP item 6) can run ahead of the blob copy; its newest state then names blobs that S3 does not have [M, by a copy, not with Litestream].
Then either restore the newest state whose `blob_files` are all there, or use a `BlobStore` that writes to both places before the commit, which makes each commit with a blob wait for S3.
A replica of the raw file also carries the live claim number, so its restore must always use `adopt=True`.

**Restore:** first the files, then the store file, then open with `adopt=True`, then `verify(blobs=True)`.
Use a new root if the original may still be running.

**Deleting one document:** `delete`, `commit`, `erase_blobs([handle])`, and then its file in the blob backup, with old object versions.
Until they expire, older store backups still hold the record, and this one blob is missing in them on purpose.
The text of the deleted *record* can stay in free pages of `data.sqlite`, with or without this ADR; see the defects below.

**Deleting an organization:** close the store, delete its directory, its root and its backups, with old object versions.

**Encryption:** a wrapper with one key per organization works behind the four methods [M].
Throwing the key away does not delete the organization, because the records in `data.sqlite` stay in plain text; an encrypted volume and bucket are the simpler first step.

## 7. Several pods

The files live beside the store, on the same replicated disk.
Then a disk that is attached to another node brings both, in the same state.

- **Planned move, gracefully** [C, not built]: blobs never change, so the old pod copies them while it still serves.
  Then it closes the store, sends the last new blobs and the store file, and the new pod opens.
  The pause depends on the size of the store file, not on the blobs; no `adopt` is needed.
- **Sudden loss of a node:** the disk is attached elsewhere and the store opens as after a crash.
  Whether the disk really kept every flushed write is a property of its replication and **not tested**.
- **Forced takeover,** when nobody knows whether the old pod still runs: `adopt=True`.
  The old pod's sweeps are then refused, except for the gap in section 2; its writes go to its own store file and are lost.
- **A shared network drive or S3 as the root** would move only the store file.
  `rename` and `fsync` must be honest there, which is not tested.
  S3 costs an upload per commit: a stand-in server on the same machine took 116 blobs of 1 MB per second, and 8 with 100 ms added per call [M, first round, not repeated with the owner mark].
- One pod still owns a store (invariant 10).
- This is not ROADMAP item 16: records stay in SQLite, and S3 as the primary storage stays punted.

## 8. Stores with blobs inside and outside

- Reads look into `blob_files` first, then into `blobs`, so one store can hold both.
- `store.move_blobs_out()` moves the old ones in small batches: write the files, then one transaction adds the rows and deletes the bytes.
  OID and descriptor stay, so no record changes and no consumer sees anything.
- The file shrinks only after `VACUUM`: 1,053 MB before, 0.2 MB after [M].
- **Format:** the first blob outside stamps the store as format 3, and datacrystal 0.10.0 refuses it with `NewerStoreError` [M].
  A store without outside blobs keeps format 2.
- Opening such a store without `blobs=` is refused, and there is no way back in the first version.

## Evidence

**Correctness, corrected prototype** [M]:

| Check | Result |
|---|---|
| the attacks of the second round as tests, macOS and Linux | 17 of them fail on the first prototype, all 26 tests pass on the corrected one |
| system calls of a sweep and an erase on Linux, `"interval"` | the write-ahead log is synced before the file goes; in the first prototype it was not |
| exhaustive model of put, commit, delete, sweep, erase, crash, power loss, backup, restore and move | nine scopes, 1.5 million states, no violation; without any one of 13 rules a violation |
| the model's steps run on the prototype with real stores | all 235,689 transitions of seven smaller scopes, 0 differences after 1.8 million compared steps (Linux container); with one of six protections removed from the prototype, a difference each time |
| 1,300 random histories of 60 steps with restore, move and a second pod | no needed file deleted, no garbage left; each of seven protections removed is found |
| 240 rounds with SIGKILL at nine points of commit, sweep, erase and claim, or at a random moment (160 macOS, 80 Linux); some ended before the kill | 20,606 acknowledged changes, 0 lost |
| 29 kills while 200 old blobs were moved out (macOS) | 0 lost |
| existing test suite with every SQLite store writing its blobs to files | 4,891 passed; 4 fail because they pin the table list or format 2, and 2 cannot set up because they put an old store file back without `adopt` |

- The model covers at most three pods, four writes, two backups and two crashes; the scopes with two backups or four writes were not run on the prototype.
  It takes a power loss as the loss of all commits after some earlier flush, and treats the check and the deletion as one step (the gap in section 2).
  It assumes that a pod marks the root within `keep_for` after its store file was copied.
- The model missed one fault that the kill test found: a kill during the very first open locked the store out.
  The model now starts before that open.
- Running the steps on the prototype found a difference too: a snapshot opened at the same TID as the mark also keeps the file, longer than needed but never shorter.

**Size and speed** [M]: 4,000 blobs of 1 MB, one per commit, `durability="interval"`, on a shared and busy machine where equal runs differ by up to three times.

| | Bytes in SQLite | Files |
|---|---|---|
| store file | 4,200 MB | 0.6 MB, and 4,194 MB of blobs |
| import, macOS, load 5 to 15 | 26 to 36 s | 27 to 33 s, once 79 s |
| import, Linux container | 20, 44 s | 11, 33 s |
| one 4 KB blob per commit, Linux / macOS | 0.2 / 0.5 to 0.7 ms | 1.3 to 1.8 / 7 to 10 ms |
| one 100 KB blob per commit, Linux / macOS | 0.8 to 2.9 / 2.2 to 2.5 ms | 9 to 11 / 6 to 8 ms |
| whole read of 1 MB, macOS / Linux | 0.3 / 1.1 ms | 0.7 to 0.9 / 0.9 ms |
| opening a store, macOS, load 16 to 18 | 1 ms | 14 ms, because of the claim |
| erasing one blob, macOS, load 16 to 18 | not possible | 5 ms |

So this is for documents, and for backups and moves, not for making a store faster; **small blobs get clearly slower.**

## Defects in today's engine that this found

- **Wrong bytes without an error:** a `BlobHandle` of one store, assigned to a record of another, named a different blob after a reopen.
  Fixed separately, without this ADR.
- **Bytes are never deleted** [M]: replaced and deleted blobs stay in `data.sqlite` as rows that nothing refers to, and `VACUUM` alone does not remove them.
  The text of a deleted record was still in the file too, in a free page, because SQLite does not overwrite by default.
  Open; it needs a decision of its own.

## Public behaviour and API

Additive, so the API freeze holds:

- `Store.open(blobs=..., adopt=...)` and the same on `aopen`
- `dc.BlobStore`, `dc.BlobUpload`, `dc.FileBlobStore`, `dc.BlobMissingError`
- `Store.sweep_blobs(keep_for=...)`, `Store.erase_blobs(handles)`, both also on `AsyncStore`
- `Store.move_blobs_out()`, `Store.verify(blobs=True)`, and a backup call for the store file
- `datacrystal.testing.check_blob_store`

The memory backend keeps its blobs in memory.
COMMIT-DELTA-v2 does not change: deltas carry descriptors, never bytes, so a follower still cannot read a blob.

## Amendments

Nothing below is applied yet; the text goes in when this ADR is accepted.

**ADR-007**, added to point 2:

> With a `BlobStore` the bytes are made durable outside the store before the transaction, and the transaction writes the record and a row in `blob_files` (ADR-010). A crash can leave an unused file, never a record without its bytes.

**ADR-007**, point 7, last sentence:

> The mapping is defined in ADR-010; it does not wait for an object-store backend for records.

**Invariant 4 in AGENTS.md**, added at its end:

> Sweeping, erasing and moving blob bytes and claiming a blob root are not commits: they change no record, take no TID, and pass the same ownership checks (ADR-010).

**ROADMAP item 16**, added:

> Blob bytes on S3 are not part of this item (ADR-010).

## Guarantees before a release

By [PROVING.md](PROVING.md), each with its removal check:

| Guarantee | Critical | Checks |
|---|---|---|
| **BLOB-1** Every committed record finds its blob, after any crash or power loss | yes | SIGKILL at each step; the order of system calls against the power-loss model, for a new root, a failed and a killed `put`, a sweep and an erase, removing each sync in turn |
| **BLOB-2** No deletion takes a file that a record, an open view, a backup younger than `keep_for` or the present owner of the root needs | yes | the exhaustive model and its replay on the engine; random histories with restore, move and a second pod; a sweep during an async commit; removing each protection |
| **BLOB-3** A whole read returns the bytes of the descriptor or raises | yes | flipped, shortened, missing and swapped files; a handle of another store |
| **BLOB-4** After `keep_for`, a sweep leaves no unused file | no | the histories of BLOB-2 |

The query, permission and blob tests run on a third store kind with files, and every `BlobStore` must pass the conformance kit and the kill test.

## Order of work

1. The two defects above, each on its own.
2. `BlobStore`, `FileBlobStore` and the conformance kit, not yet used by the engine; BLOB-1 for `put`.
3. `Store.open(blobs=, adopt=)`: write and read path, tables, format 3, owner mark; BLOB-1 and BLOB-3.
4. Sweep and erase, sync and async; BLOB-2 and BLOB-4.
5. `move_blobs_out()`, `verify(blobs=True)`, the backup call, how-to pages for backup, restore and deletion, and the amendments.
6. Later, on its own: `datacrystal[s3]`, tested in CI against a local server and once against real S3.

Steps 2 to 5 belong in one release.

## Alternatives

- **No table, only the descriptor:** enough for reading, but then a commit cannot tell that a kept handle points to a swept file.
- **Count references and delete at once:** a count per blob in every commit, and snapshots and backups would still need the delay.
- **A store id without a claim number:** both copies of a moved store carry the same id, so it does not stop the old pod.
- **The epoch of the external ownership layer as the mark:** it would work, but then a store without such a layer has no protection.
- **Files only above a size:** the place of a blob would depend on its size; ADR-007 already rejects such a threshold.
- **The bytes in a second SQLite file:** the same size for backups, and two files in WAL mode do not commit together [C].

## Not tested

- A real power loss, a replicated network disk, a shared drive, real S3, Litestream, a Kubernetes cluster, x86 and Windows.
- More than 4,000 files of 1 MB or 4.2 GB in one store, and listing a very large bucket.
- The S3 stand-in and the encryption wrapper together with the owner mark; the first-round results stand, without it.
- An S3 upload of a large blob in parts: the prototype holds the whole blob in memory, and so does its encryption wrapper.
- `verify(blobs=True)` and the graceful move are only decided here, not built.
