# SPIKE: blobs as files, backup as a directory

## Summary

1. This page is the evidence for [ADR-010](ADR-010-blob-store.md); nothing here is built in the engine.
2. Blobs as files work: 100 rounds with killed writers lost 0 of 10,960 acknowledged changes.
3. They make backups and moves small, but no store faster, and small blobs get slower.
4. A backup needs one function in the library, `store.backup(directory)`; restic does the rest.
5. 352 backups made under attack were restored, and 512,025 documents compared: 0 differences.
6. The copy uses SQLite's backup API, not `VACUUM INTO`, and restic needs `--ignore-inode`.
7. Expiry counts from the newest backup, so an idle store still needs one backup a day.
8. The simple form replaces the earlier restore command, backup folder names and clean-up rules.
9. Not tested: real S3, Kubernetes, a replicated disk, a real power loss.
10. The prototype is throwaway code; a second check attacked its backup part and found two gaps in it (below).

**[M]** is measured, **[C]** calculated or read from code or documentation, **[A]** assumed.
The machine was shared and busy, so timings are rough.
Date: 2027-01-01.

## Backup

### The function

`tid = store.backup(directory)`, from any thread, also on `AsyncStore`.
It is about 25 lines in the prototype.

1. Open a read view.
   While it is open, a sweep that would take one of its files is refused.
2. Copy `data.sqlite` with the backup API into `<directory>.part`.
3. Hard-link the blob files its records name.
   On another disk, copy them instead.
4. Close the view, sync everything, rename `.part` to the real name.

- An existing target is refused.
  A killed backup leaves only `.part`, and the next call removes it [M].
- **Gap:** two calls for the same directory at the same time can break each other.
  In a forced order one returned success, and 240 of 300 documents in the directory had no blob file [M].
- **Gap:** on a full disk the call raises, but its `.part` keeps the space, and the store's next commit failed until `.part` was removed [M].
  No committed document was lost.
- A sweep in the store cannot damage the backup directory, nor the other way round [M].
- It works the same for stores with blobs inside SQLite [M].
- A missing blob file stops the backup, and no directory appears [M].
  The prototype raises `FileNotFoundError`; the engine should raise `BlobMissingError`.
- A hard link is not a second copy: a disk fault hits both.
  Only the upload is a backup.
- 15 tests pass on macOS and Linux.
  Five protections were removed one at a time; each was found by a test [M].

### Backup API or `VACUUM INTO`

Upload by restic for a 239 MB store file, whose first backup was 90 MB [M]:

| Change | Backup API | `VACUUM INTO` |
|---|---|---|
| nothing | 0.02 MB | 0.02 MB |
| 100 new documents | 1.1 MB | 0.7 MB |
| 1 changed | 0.75 MB | 71 MB |
| 20 changed | 5.9 MB | 48 MB |
| 200 changed | 37 MB | 89 MB |
| 20 deleted | 7.7 MB | 83 MB |

- `VACUUM INTO` repacks all pages, so one document of another size shifts most of the file.
- 100 new and 20 changed documents together gave 5 to 9 MB in 11 of 12 cases, and 43 MB once.
  The cause is not proven.
- The backup API also copies free pages, and deleted text was found there.
  `PRAGMA secure_delete=ON` stops this for new deletions.
  The commit median stayed the same on macOS; p99 rose from about 0.3 to 2.9 ms.
  Text deleted earlier needs one `VACUUM`.
  This is a separate fix for the engine, with or without ADR-010.
  Without it, deleted text can also be in new backups, so expiry alone does not remove it.

### Cost

Linux container, restic 0.20.0, S3 server on the same machine; real S3 adds network time [M]:

| Case | Result |
|---|---|
| 1,000 blobs, 1 GB, nothing new: copy and links | 0.03 to 0.05 s |
| the same, restic with `--ignore-inode` | 0.75 s, 0.6 MB read, 144 MB memory |
| the same, restic without it | 1.6 s, 1,000 MB read |
| first upload of this 1 GB | 8.4 s, 263 MB memory |
| 20,000 blobs of 20 KB, nothing new | links 0.5 s, restic 0.95 s |
| commits during a backup, store file of 246 MB | median 0.16 to 0.18 ms, alone 0.14 to 0.15 ms |
| 20 stores, 1 changed, the others skipped | 0.7 s |

- On the owner thread the copy of 246 MB blocks for 0.7 s, so use another thread.
- Without `--ignore-inode`, restic reads every blob again, because a new link changes the file's ctime.
  It uploads nothing twice.
- A 240 MB store that always changes, saved every 5 minutes, writes about 69 GB a day to its disk [C].
- A store that keeps gigabytes of blobs in SQLite is copied as a whole each time.

### Attack

- Five rounds, two pods writing into one repository, the last round with blobs still in SQLite [M].
- 137 pods killed, 38 uploads killed, 27 prunes started and 8 of them killed, over 43,000 acknowledged commits.
- All 352 remaining backups were restored and compared: 0 wrong.
  `restic check --read-data` found no error in five repositories.
- With the S3 server away for 20 s, the upload went on by itself.
- A restore was killed 25 times: every directory with the real name was complete.
- A second check used its own scripts: 77 pods killed, 28 disks lost and restored, 8 pods started too early, an old copy writing into the same repository.
  All 256 uploads that reported success were restored, and 315,930 documents compared: 0 differences [M].
- 445 backups made while `move_blobs_out()` ran were all complete [M].

### Format and tool

- **SQLite, not Parquet.**
  The store file holds identity, types and references exactly, and a restore only opens it.
  There is no way back from the Parquet mirror [C].
  Size is no reason: 78,000 documents were 90 MB in restic and 100 MB as Parquet with three plain columns [M].
- **restic** has history, encryption, deduplication, expiry and S3 in one program.
- **Kopia** was faster with nothing new, and with 128 KB chunks uploaded 3 to 5 times less for the store file [M].
  That size is fixed when the repository is created, and it needs a connection file.
  An option if uploads become a cost.
- **rclone or `aws s3 sync`** has no history, uploads the whole store file, and a killed run can mix old and new files [C].

## Rules for operations

**Backup job**

- Use one repository per store, a fixed `--host`, always the same staging path, and `--retry-lock 5m`.
- **Never let two runs overlap**, also not after a restart of the app while restic still runs.
  With the staging directory deleted during the upload, restic ended with exit code 0 in 19 of 40 runs, and none of these 19 backups could be restored and opened [M].
- Compare `store.last_tid` with the TID that the last uploaded `backup()` returned.
  Reading `last_tid` after the upload skips commits made in between.
- Keep by time, in one separate job, for example once a day: `restic forget --group-by '' --keep-within 30d`, then `restic prune --max-unused 0`.
  Without `--group-by ''`, backups under an old host name never expire [M].
  Without `--max-unused 0`, prune left the bytes of deleted documents readable in the repository [M].
  `forget --prune` is not enough, because it does not prune when no backup expires [M].
- **Make one backup a day even when nothing has changed.**
  restic counts the 30 days from the newest backup.
  A store idle since a deletion 60 days ago kept the deleted blob after `forget`; after one more backup, `forget` removed it [M].
- A killed prune leaves a lock that stops backups with exit code 11 [M].
  `restic unlock` removes locks older than 30 minutes [C].
  `unlock --remove-all` is safe only when no other restic runs.
- Raise an alarm when backups fail.
- Delete the staging directory after the upload, because its links keep swept files on the disk.

**Restore on an empty disk, before the pod starts** (`set -e`, then):

```sh
[ -e /data/store/data.sqlite ] && exit 0
rm -rf /data/store.part
restic restore "$ID:/data/staging" --target /data/store.part
sync
mv -T /data/store.part /data/store
```

- `/data` is the mounted disk.
  If a pod has already created `/data/store`, `mv -T` fails.
  Without `-T`, `mv` puts the restored directory inside it, reports success, and the store opens empty [M].
- Any error must stop the pod.
  Creating a store for a new organization is its own explicit step; "no backup found" must never lead to an empty store.
- With S3 away, restic was still trying after 25 s, and the pod waits [M].
- `latest` is the newest by time, not the right one.
  In a test it was an old copy with 1 document of 7 [M].
  After an accident a person chooses; a tag such as `--tag tid123` helps.
- Never copy a store file into a directory that holds another store's files: SQLite can apply the old `-wal` file.
- To move a store to another disk, stop the pod, copy the directory under a temporary name, `sync`, rename it, and start.

### Remove one blob from all backups at once

1. Note the file name: `f"{handle.blob_oid:x}-{handle.hash.hex()}"`.
   Every replaced version has its own name.
2. Delete the record, commit, sweep.
   Wait until no backup is running, and delete the staging directory.
3. `restic rewrite --forget --exclude '*<file name>'`, then `restic prune --max-unused 0`.

- The file is then in no backup, and the old backups still open.
  Only that document raises `BlobMissingError` [M].
- After a restore of such a backup, `store.backup` fails until this record is deleted [M].
- Record text, and blobs that were still in SQLite, stay until the backup expires.
  S3 object versions can keep bytes longer.

## Rules for the implementation

These came out of five earlier rounds of attack on the files themselves.

**Names and opening**

- A file is `blobs/<OID div 4096, hex>/<OID, hex>-<sha256, hex>`.
  The OID alone is not safe, because it is given out again after a failed commit or a restore.
- The hash in the name shows whoever can list the files whether a known document is there.
  Files have mode 0600, directories 0700.
- Opening is refused when `blobs/` holds blobs and there is no store file, whether a log lies there or not; when the store names files and `blobs/` is missing; and when `blobs/` is a link or on another disk.
- The first open with `blobs="files"` stamps format 3.
  The store remembers the setting, so later opens do not need the option.

**Backup**

- One `backup()` at a time per store; a second call waits or raises.
- Remove `.part` when the call fails.

**Commit**

- Write to `blobs/tmp/`, `fsync`, rename, `fsync` the directories, flush the drive once, and only then run the SQLite transaction.
- A directory counts as durable only after this process has synced its parent.
- A file that is already there is compared and synced again.
  A failed commit deletes nothing and takes no TID.
- The syncs stay on with `durability="interval"`; `"never"` skips them.

**Sweep**

- Refuse while a snapshot, stream or backup older than the current TID is open.
  A stream keeps its view alive by itself.
  The pool of `datacrystal[web]` gives up its idle snapshot first.
- Delete the rows and flush them, then delete the files, then sync the directories.
  The first sweep after an open syncs all directories, because an earlier one may have been killed.
- Touch only names of the two patterns this module writes, and make the ownership checks of a commit.
- A commit that names a swept blob raises `DanglingRefError`.

**Move out of SQLite**

- Copy the used blobs, drop the rows, `VACUUM`, and empty the log.
  Without `VACUUM`, small blobs stayed readable in `data.sqlite` [M].
- If an open snapshot prevents the last step, it raises and can be repeated.

**Reading:** a whole read checks the SHA-256; a range read through `open_blob` does not, as today.

## Evidence for the files

The earlier prototype had the same file, commit, sweep and move code, and another backup [M]:

| Check | Result |
|---|---|
| its 120 tests, macOS and Linux | pass |
| protections removed one at a time | 41 of 41 found by a test |
| exhaustive model, 12 scopes | 1,782,237 states, no violation |
| the model's steps on real stores | 21,097 transitions, 0 differences |
| 300 random histories of 70 steps | 0 failures |
| 100 rounds with a killed writer | 10,960 acknowledged changes, 0 lost |
| 25 kills during a move out of SQLite | 0 lost, no deleted bytes left |
| the engine's own suite with every store on files | 4 tests fail, which pin the table list or format 2 |

- The model treats a power loss as the loss of unsynced steps.
  It does not know small blobs inside SQLite pages.
- After the change to the simple backup, 73 of the old prototype's tests pass, 27 are skipped and 20 fail.
  From the short failure lines, the 20 use the removed calls or expect the removed refusals; they were not examined one by one.

### Size and speed

4,000 blobs of 1 MB, one per commit, `"interval"`; equal runs differ by up to three times [M]:

| | Bytes in SQLite | Files |
|---|---|---|
| store file | 4,200 MB | 0.6 MB, and 4,194 MB of blobs |
| import, macOS / Linux | 26 to 36 s / 20, 44 s | 27 to 33 s, once 79 s / 11, 33 s |
| one 4 KB blob per commit, Linux / macOS | 0.2 / 0.5 to 0.7 ms | 1.3 to 1.8 / 7 to 10 ms |
| whole read of 1 MB, macOS / Linux | 0.3 / 1.1 ms | 0.7 to 0.9 / 0.9 ms |
| sweep of one file / of 2,000 files of 4 KB, macOS | not possible | 12 ms / 0.3 to 0.6 s |

With four readers that never pause, 579 of 581 sweeps right after a commit were refused.
Trying again every 10 ms, each of 20 sweeps worked after 2 to 5 tries [M].

### Moving blobs out of SQLite

macOS [M]; "extra space" is the most that was needed in the store directory:

| Store | Store file before and after | Time | Extra space |
|---|---|---|---|
| 1,000 blobs of 1 MB, little text | 1,002 to 0.7 MB | 2.0 s | 1,002 MB |
| 20,000 blobs of 20 KB, little text | 422 to 13 MB | 18 s | 404 MB |
| 20,000 blobs of 500 bytes, little text | 24 to 13 MB | 16 s | 14 MB |
| 2,000 blobs of 10 KB, 400 MB of text | 422 to 402 MB | 5.6 s | 426 MB |

`VACUUM` also writes a temporary file as large as the remaining store file, in the system's temp directory [C].

## What the simple backup replaced

| Removed from the ADR | Why it is not needed | What remains |
|---|---|---|
| a restore command with lock and marker | "beside, then rename" gives a whole directory or none | files copied by hand are not protected |
| a backup folder name per directory | restic never overwrites a backup | `latest` can be an old copy's |
| own clean-up rules for S3 | `forget` and `prune` | a killed prune can stop backups for a while |
| lists of blob names, and restoring without some of them | a backup that lacks a removed blob still opens | its record must be deleted after a restore |
| a property for the file name | OID and hash are on the handle | |
| a check of all blobs in the store | a whole read checks its hash, `restic check --read-data` the backups | a damaged file is found when it is read |

## Blobs outside the store directory, for later

Needed only if blobs live on S3 or in another place that copies of a store share.

- A number that only rises is not enough: an old copy came back without force and deleted 5 of 5 new blobs [M].
- What held: the place names its owner with a random mark.
  The store file keeps two marks, the one last found and the one about to be written, and opens only if the place holds one of them.
- A model of this with 5,763,262 states found no violation [M].
- One gap stays: a pod paused between the check and the deletion can delete one file the new owner needs.

## Not tested

- Real S3, Kubernetes, a replicated disk, a real power loss, XFS, x86, Windows.
- restic over months with thousands of backups, and several GB of blobs in the backup rounds.
- `secure_delete` with large blobs inside SQLite; it will write more.

## A defect of today's engine, for its own issue

A pod is killed on an empty store directory, and then a good `data.sqlite` is renamed into place.
The store opens without an error and shows 0 of 5 records, because SQLite uses the old `-wal` file [M].
"Beside, then rename" of the whole directory avoids it; a store file copied by hand does not.
