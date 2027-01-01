# ADR-010: Blobs as files, backup as a directory

**Status:** Proposed, 2027-01-01; not built, only a throwaway prototype was tested ([evidence](SPIKE-blob-store.md)).

## Decision

1. `Store.open(path, blobs="files")` keeps the bytes of blob fields as files in `<path>/blobs`; everything else stays in `data.sqlite`.
2. `store.backup(directory)` writes a complete copy of the store, which opens like any other store.
3. Uploading, history, encryption and expiry happen outside the library, with [restic](https://restic.net) and S3.
4. `store.sweep_blobs()` deletes the files that no record uses any more.
5. Without `blobs="files"` nothing changes; with it, commits of small blobs get slower, and there is no way back yet.

## Why

With the bytes in SQLite, 4,000 documents of 1 MB make one file of 4.2 GB, and every backup copies all of it.
As files, a backup copies only the small store file and links the blobs, and restic uploads only what is new.

## What changes for a user

- **The class does not change:** a field is marked `Annotated[bytes, dc.Blob]`, as today.
- **Writing:** at commit the bytes become a file, then the record is written, and the field becomes a handle by itself.
- **Crash:** it can leave an unused file, never a record without its file.
- **Existing blobs** stay readable; `store.move_blobs_out()`, called once in a quiet hour, moves them to files and shrinks `data.sqlite`.
- **Unused files** stay until the app calls `sweep_blobs()`, for example once a night, after the move.
  It raises `BlobsInUseError` while an older snapshot, stream or backup is open; try again later.
- **Missing files:** reading one raises `BlobMissingError`, and a store file without its `blobs/`, or the reverse, does not open.

**Backup:** every few minutes if `store.last_tid` is not the number the last uploaded `backup()` returned, and once a day in any case, or old backups never expire.
Runs must never overlap: if files vanish while restic reads them, it can report success for an incomplete backup.

1. Delete an old `/data/staging` (same disk as the store), then call `store.backup("/data/staging")` in a thread; commits go on.
2. Run `restic backup --ignore-inode --host <store> /data/staging`, then delete `/data/staging`.
3. Once a day, in a separate job: `restic forget --group-by '' --keep-within 30d`, then `restic prune --max-unused 0`.

**Restore:** if a step fails, do not start the pod, because it could begin with an empty store.

1. Stop the pod, and choose a backup with `restic snapshots`.
2. `rm -rf /data/store.part && restic restore <id>:/data/staging --target /data/store.part && sync`
3. Move an old `/data/store` aside, then `mv -T /data/store.part /data/store`; it fails if a pod has started too early.
4. Start the pod, and delete again what was deleted after that backup.

**Deleting for good:** delete the record, commit, sweep; the document is gone when the backups from before have expired and were pruned.
A single blob file can be removed from all backups at once with `restic rewrite` ([steps](SPIKE-blob-store.md#remove-one-blob-from-all-backups-at-once)).

## Price

| | Bytes in SQLite | Files |
|---|---|---|
| store file, 4,000 documents of 1 MB | 4,200 MB | 0.6 MB, plus the blob files |
| backup of 1 GB of blobs, nothing new | copies all of it | under 1 s, 0.6 MB read by restic |
| commit with one 4 KB blob, Linux / macOS | 0.2 / 0.5 to 0.7 ms | 1.3 to 1.8 / 7 to 10 ms |
| read 1 MB, Linux / macOS | 1.1 / 0.3 ms | 0.9 / 0.7 to 0.9 ms |
| disk space for a backup | the whole store | one more `data.sqlite` |
| moving out 1,000 blobs of 1 MB, once | | 2 s, and the space for them twice |
| older datacrystal versions | open the store | refuse it |

## What stays the same

- The bytes of a record, queries, permissions, and the change log that followers read.
- One writer and one commit path; this only amends [ADR-007](ADR-007-blob-fields.md) point 2 and invariant 4.
- The search index, Parquet mirror and delta log are not in the backup; rebuild them.

## Rejected

- **Parquet as the backup format:** there is no way back from it into a store.
- **Backup and restore code for S3 in the library:** restic already does it.
- **Blobs in a directory elsewhere, or directly on S3:** copies of a store could delete each other's files; a later ADR.
- **Deleting a file together with its record:** open snapshots and backups may still need it.

## Open decisions

The recommendation is yes for all four.

1. Accept this form.
2. Ship `backup()` first, on its own, because it also works for today's stores.
3. Accept "gone when the backups expire, after 30 days" for deletion, unless a law or contract asks for less.
4. Switch on SQLite's `secure_delete` as a separate fix; without it, deleted text can stay in `data.sqlite` and in every new backup.
