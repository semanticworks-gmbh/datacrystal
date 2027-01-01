# ADR-010: Blob bytes as files beside the store file

Status: **Proposed (owner decision pending)**, 2027-01-01.
Number 009 is taken by the draft on index rows, which is on its own branch; the two do not depend on each other.
This ADR would amend [ADR-007](ADR-007-blob-fields.md) and invariant 4, and grow the storage layer, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).

## Context

Today the bytes of a `dc.Blob` field sit in the `blobs` table of `data.sqlite`.
A store with 4,000 documents of 1 MB is one file of 4.2 GB, and every backup and every move carries all of it.
The plan is: one store and one writer per organization, on a replicated disk per pod; blobs on the file system first; S3 for the backup, and later also as a place for blobs.

Three rounds with a throwaway prototype on commit b83b740 led to this text.
The second design allowed a blob directory anywhere, shared by copies of a store.
That needed an owner mark, a forced open, marks with a waiting time and a second call for deletion, and a check still found ways to delete blobs that were needed.
**This version removes the cause instead: the blobs belong to the store directory.**

Results are marked **[M]** (measured), **[C]** (calculated or read from the code) and **[A]** (assumed).

## Decision in short

- `Store.open(path, blobs="files")` writes new blobs as files into `<path>/blobs`; without it nothing changes.
- The place is fixed: same directory, same disk, same lock as `data.sqlite`.
  Whoever copies, moves, restores or deletes the store directory does it with all blobs.
- Bytes are durable first, then the record commits; a crash can leave an unused file, never a record without its file.
- **One call deletes:** `store.sweep_blobs()` removes every blob that no committed record names, now.
  It deletes all of them or raises.
- `with store.backup(file) as blobs:` holds the blobs of a backup until it is uploaded.
- The record keeps the locked `BLOB_EXT` descriptor of ADR-007, byte for byte.

## 1. Files

```text
<store>/data.sqlite
<store>/blobs/<OID div 4096, hex>/<blob OID, hex>-<sha256, hex>
<store>/blobs/tmp/<16 hex digits>
```

- OID, size and hash are in the descriptor, so it is enough to find the file.
- The OID alone is not safe: after a failed commit or a restore it is given out again [M].
- The hash alone is not used: equal documents would share a file, which needs reference counting (ADR-007 point 6).
- The hash is visible in the name, so whoever sees the names can check whether a known document is there.
- **Opening is refused** when
  - `blobs/` is a link or on another disk than `data.sqlite`
  - the store names blob files but `blobs/` is missing: the store file was copied alone
  - `blobs/` holds blobs but the store file is new or empty: a restore is still running
- After the first `blobs="files"` the store remembers it, and a plain `open` is enough.
- **Format:** that first open stamps the store as format 3, and datacrystal 0.10.0 refuses it with `NewerStoreError`; other stores keep format 2 [M].
  There is no way back in the first version.

## 2. Writing

Phase P2 of the commit, on the IO thread as today:

1. write each blob to `tmp/`, `fsync` it, and rename it to its name
2. `fsync` the directories, then one full flush of the drive (`F_FULLFSYNC` on macOS)
3. begin the SQLite transaction, check the TID, write the records and one row per blob in `blob_files(oid, tid, size, hash)`, commit

- A directory entry counts as durable only after this process has synced the parent; a killed or failed write may have created it.
- A file that is already there is compared and synced again; a damaged one is replaced as a whole.
- A failed commit deletes nothing and takes no TID (invariant 5).
- With `durability="interval"` the syncs stay on, because a commit that survives needs its files; `"never"` skips them.

## 3. Deleting

`sweep_blobs()` does, in this order:

1. raise `BlobsInUseError` if a snapshot, stream or backup is open that is **older than the current TID**; a newer one needs none of these files
2. delete the unused rows of `blob_files` and **flush** that transaction; with `"interval"` a power loss could otherwise bring back a record without its file
3. delete the files, **sync their directories**, and only then return their names

- The first sweep after an open syncs all blob directories, because an earlier one may have been killed after its deletions [M, found by the replay of the model].
- After a crash or an error, call it again: there is nothing to remember, and no handle is needed.
- **In a web service:** the snapshot pool of `datacrystal[web]` keeps one snapshot between requests.
  A sweep makes it release that one; only a request that is still reading an older state makes the sweep raise, and then the caller tries again.
  A snapshot that nobody holds any more does not count.
- **`AsyncStore.sweep_blobs()`** waits for a running commit.
- A handle kept in memory to a swept blob is refused by the commit with `DanglingRefError`.
- It only touches names of the two patterns above, and makes the ownership checks of a commit, the TID included.
- It never runs by itself: until it is called, replaced and deleted blobs stay.

**Blobs still inside SQLite:** `sweep_blobs()` raises until `store.move_blobs_out()` has finished.
That call writes the used blobs to files, drops the unused ones, overwrites the freed pages (`secure_delete`) and empties the write-ahead log; if an open snapshot prevents that, it raises and can be repeated.
Afterwards the bytes are in no file of the store [M]; the file itself shrinks only with `VACUUM`.

## 4. Reading

- `handle.bytes()` reads the whole file and checks its SHA-256; a mismatch raises `CorruptRecordError`, a missing file its new subclass `BlobMissingError`.
- `open_blob` reads ranges, and **a range is not checked**, as today; `verify(blobs=True)` reads every blob.
- The gate of ADR-008 W4-3 runs before the bytes are fetched [M].
- Whoever can read the directory or the bucket can read every blob; files have mode 0600, directories 0700.

## 5. Backup to S3

One job, inside the process that has the store open:

```python
with store.backup(aside) as blobs:     # a consistent copy of data.sqlite, and the names it needs
    upload the blobs that S3 does not have yet
    publish `aside` under its final name
    delete from S3 the blobs that no kept store file names
```

- The copy comes from one snapshot; the store goes on writing.
  The block holds the blobs, not the write-ahead log.
- **While it is open,** a sweep that would need older blobs raises, so no blob vanishes during a run and no deleted document is uploaded again afterwards.
- **A second `backup` is refused while one is open.**
  So the clean-up of S3, as the last step inside the block, never runs beside an upload.
  A separate clean-up job, or `sync --delete`, would break published backups [M].
- The store file is published last, so a published backup is complete, also after a kill [M, with directories instead of S3].
- S3 has its own copy of the blobs, so the live store need not keep old ones for its backups.
- **Limit:** the lock does not reach into S3.
  After a forced takeover the new pod starts a new backup folder, because the old one may still be cleaning up; old object versions in the bucket are a second net.

**Restore:** fill a new directory, blobs first and `data.sqlite` last, then rename it into place, open it and run `verify(blobs=True)`.
A pod that starts too early is refused and deletes nothing, and the restore can go on [M].
A backup from before `blobs="files"` needs nothing special [M].

**Deleting one document for good:** delete the record, commit, `sweep_blobs()`, then delete the returned names in S3, with old object versions.
Older backups then lack this one blob on purpose, and still hold the record until they expire.
If a crash comes before the last step, the blob leaves S3 with the last kept backup that names it.
The text of the deleted *record* can stay in free pages of `data.sqlite`, with or without this ADR; that is a separate defect.

## 6. Moving between pods

- **The disk is attached to another node:** store file and blobs arrive together, in the same state.
  Whether the disk kept every flushed write is a property of its replication and **not tested**.
- **Planned move to another disk:** copy `blobs/` while the store runs, close it, copy the rest and `data.sqlite`, open the copy.
  The pause depends on the size of the store file and of the last new blobs [C].
- **An old copy that opens again** works in its own directory, so it cannot delete a blob of the new one [M].
  Two copies that both write still drift apart, as today; this ADR does not prevent it.
- One pod owns a store (invariant 10).
  A drive shared by several pods without working locks is not supported.

## Left for later

| Later | What it needs first |
|---|---|
| **S3 as the place for blobs,** or any root outside the store directory | a public `BlobStore` interface (`put`, `read`, `delete`, `list`) with a conformance kit, and the owner mark below; its own ADR |
| encryption per organization | the same interface; until then an encrypted disk and bucket |
| deleting one blob while others wait, or a waiting time | a user who needs it |
| continuous replication of the store file (ROADMAP item 6) | a rule for blobs that S3 does not have yet |

**The owner mark, checked for that later ADR.**
A number that only rises is not enough: after a failed open an old copy came back without force and deleted 5 of 5 new blobs [M].
The rule that holds: the root names its owner with a random mark; the store file keeps **two marks, the one last found in the root and the one about to be written**, and opens without force only if the root holds exactly one of them.

- A root that holds blobs but no mark is refused without force.
- To release a root that the wrong store has claimed: close that store, delete the file `owner`, open the right store with force.
- Force must not be a permanent setting, because it switches the protection off.
- One gap stays: a pod paused between the check and the deletion can delete one file that the new owner needs, if the new owner's copy is older than the deletion, or if it has just written the same document.

## Evidence

**This version** [M]; 51 tests, passed on macOS and Linux:

| Check | Result |
|---|---|
| every attack of both checks as a test, run on the second prototype and on this one | 20 of the 38 that can run on the second prototype fail there, none on this one |
| 17 protections taken out of the prototype, one at a time | each is found by a test |
| exhaustive model: put, commit, delete, sweep, kill, power loss, snapshot, backup, clean-up of S3, restore, move, old copies that open again | ten scopes, 1,125,982 states, no violation; without any one of 12 rules a violation |
| the model's steps on the prototype with real stores, Linux container | all 41,193 transitions of 14 smaller scopes, 221,374 compared steps, 0 differences at the end; 6 removed protections are each found |
| 360 random histories of 70 steps with restore, move and old copies that go on | 0 failures; 6 removed protections are each found |
| 100 rounds with SIGKILL (40 macOS, 60 Linux), some ended before the kill | 8,941 acknowledged changes, 0 lost |
| 25 kills while 200 old blobs were moved out | 0 lost, no deleted bytes left |
| system calls of a sweep on Linux, `"interval"` | log synced, file deleted, directory synced |
| existing test suite with every SQLite store on files | 4,893 passed; 4 fail because they pin the table list or format 2 |

The replay found one fault that the tests had missed, in this version too: the sync after a killed sweep (section 3).

**The owner mark for later** [M]: an exhaustive model with old copies that open again at any time, overlapping copies and failed opens: eleven scopes, 5,763,262 states, no violation; without any one of 15 rules a violation, among them the exact comparison and the second mark.
Its steps on a prototype: all 78,430 transitions of four smaller scopes, 0 differences, and samples of two larger ones.

Limits of the models: at most three or four copies, five writes, three backups and two crashes.
A power loss is the loss of all commits after some earlier flush and the return of any file whose deletion was not synced.

**Size and speed** [M], 4,000 blobs of 1 MB, one per commit, `"interval"`, on a shared and busy machine where equal runs differ by up to three times; from the first round, which wrote files the same way:

| | Bytes in SQLite | Files |
|---|---|---|
| store file | 4,200 MB | 0.6 MB, and 4,194 MB of blobs |
| import, macOS / Linux container | 26 to 36 s / 20, 44 s | 27 to 33 s, once 79 s / 11, 33 s |
| one 4 KB blob per commit, Linux / macOS | 0.2 / 0.5 to 0.7 ms | 1.3 to 1.8 / 7 to 10 ms |
| whole read of 1 MB, macOS / Linux | 0.3 / 1.1 ms | 0.7 to 0.9 / 0.9 ms |
| opening a store (this version, macOS, load about 100) | 0.6 ms | 0.6 ms |
| sweep of one file / of 2,000 files of 4 KB (this version, macOS, load about 100) | not possible | 12 ms / 0.3 to 0.6 s |

So this is for documents, and for backups and moves, not for making a store faster; **small blobs get clearly slower.**

## Public behaviour and API

Additive, so the API freeze holds:

- `Store.open(blobs="files")`, the same on `aopen` and in `StoreOpenOptions`
- `Store.sweep_blobs()`, also on `AsyncStore`; `Store.move_blobs_out()`; `Store.backup(file)`; `Store.verify(blobs=True)`
- `dc.BlobsInUseError`, `dc.BlobMissingError`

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
| **BLOB-2** No sweep takes a file that a record, an open view or a running backup needs | yes | the model and its replay on the engine; random histories; a sweep during an async commit; the web pool |
| **BLOB-3** A whole read returns the bytes of the descriptor or raises | yes | flipped, shortened, missing and swapped files |
| **BLOB-4** What a sweep or `move_blobs_out` reports as deleted is in no file of the store, and stays gone | yes | a search for the bytes in all files; the order of system calls; a kill in the middle |

The query, permission and blob tests also run on a store with files.

## Order of work

1. Files, format 3 and the refusals at open; BLOB-1 and BLOB-3.
2. `sweep_blobs()`, sync, async and in the web pool, and `move_blobs_out()`; BLOB-2 and BLOB-4.
3. `backup()`, `verify(blobs=True)`, how-to pages for backup, restore and deletion, and the amendments.

All three belong in one release.

## Alternatives

- **A blob directory anywhere, with an owner mark, a claim on every open, marks with a waiting time and a targeted erase:** the second design; three blockers were found, and its rules are only needed for a root outside the store directory.
- **Count references and delete at once:** a count per blob in every commit, and snapshots and backups would still need protection.
- **Files only above a size:** ADR-007 already rejects such a threshold.
- **The bytes in a second SQLite file:** the same size for backups, and two files in WAL mode do not commit together [C].

## Not tested

- A real power loss, a replicated disk, real S3, Litestream, a Kubernetes cluster, x86 and Windows.
- More than 4,000 files of 1 MB or 4.2 GB in one store.
- `verify(blobs=True)` is only decided here, not built, and the backup job ran with directories instead of S3.
- Deleting a file does not overwrite it on the disk, and disk snapshots keep it.
