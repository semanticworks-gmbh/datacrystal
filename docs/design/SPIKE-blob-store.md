# SPIKE: blob bytes as files beside the store file

**Status:** evidence for [ADR-010](ADR-010-blob-store.md), which is proposed; nothing here is built in the engine.
**Date:** 2027-01-01.
**Method:** a throwaway prototype on commit b83b740, five rounds; after each of them somebody else attacked the prototype and the text with real stores.
S3 was always a directory.

**[M]** is measured, **[C]** calculated or read from the code or SQLite's documentation, **[A]** assumed.
The machine was shared and busy (load 13 to 20, in the containers up to 90), so timings are rough; the rest are correctness checks.

## What the rounds changed

| Round | Found | Answer |
|---|---|---|
| 1, 2 | with a blob directory anywhere, old copies of a store could delete blobs of the new one | the blobs belong to the store directory |
| 3 | after a killed sweep, the next one reported success although a power loss could bring a file back | the first sweep after an open syncs all blob directories |
| 4 | five false promises, listed below | this version |
| 5 | one way to an incomplete backup, and gaps in the steps to delete a document for good | corrected in the ADR only, see the next section |

### Round 5, found in this version

The prototype was not changed after this round; the ADR marks these rules with **[after the prototype]**.

| Found [M] | Consequence |
|---|---|
| A store closed while its backup thread still uploads handed its folder to the next pod. The clean-up of the old job deleted a blob the new job had uploaded but not yet published: 2 of 524 backups were incomplete, with restarts about once per second | `backup-folder` is not written while a backup runs. With this, 0 of 144 backups were incomplete, and the 120 tests pass |
| After a deletion for good, the newest backup could be restored only by adding the missing names one by one | a new backup before the deletion in S3, and an error that names all missing blobs |
| Replaced versions of a document, and backups from before `move_blobs_out()`, kept the bytes without a message | both are named in procedure 3 |
| With a leftover log but no store file, the store opened empty, and a sweep deleted 5 of 5 blobs | opening is refused whether a log is there or not; the 120 tests pass with this |

What held: 59 restores with 89 kills of the command, all complete; two runs of 80 s with 73 kills and 509 backups, none incomplete; no bytes of deleted small blobs in any file.
The step "close while a backup runs" is still missing in the model.

### Round 4

**The five points of round 4** [M], each now a test:

| Attack | Previous prototype | Now |
|---|---|---|
| delete one document for good, by the written steps | other deleted documents vanished from published backups; after an earlier or failed sweep the document stayed in S3 | the blob's own name, noted before; the sweep returns no names |
| an old copy runs its own backup job | it deleted blobs that the new pod had uploaded but not yet published | one backup folder per directory, by itself |
| a pod starts before or during a restore | its sweep deleted 5 of 5 restored blobs; or its old log blocked the restore, or showed 0 of 5 records | a command with a lock and a marker; opening checks before SQLite creates a file |
| small blobs are deleted and moved out | up to 4 whole documents of 60 to 500 bytes stayed in `data.sqlite` | `VACUUM` and an emptied log |
| a stream outlives its snapshot object | the sweep deleted the file under it | the stream keeps the view alive, so the sweep refuses |

**Found in this round, in the prototype itself** [M], both fixed and tested:

- A large commit that was killed leaves blob bytes in the log of a store without any blob row.
  The previous prototype took such a store as free of old blobs, and a sweep reported success with the bytes still there.
- A restore failed when every blob of a backup had been deleted for good; the random histories found it.

## Checks of this version

| Check [M] | Result |
|---|---|
| tests, macOS and Linux container | 120 pass |
| the same tests on the previous prototype | 33 of the 93 that can run there fail, 2 of them only because a call is missing or returns something else |
| protections taken out of the prototype, one at a time | 41 of 41 are found by a test |
| exhaustive model | 12 scopes, 1,782,237 states, no violation; without any one of 19 rules a violation |
| the model's steps on the prototype with real stores, Linux container | all 21,097 transitions of 9 smaller scopes, 121,584 compared steps, 0 differences; 9 removed protections are each found |
| 300 random histories of 70 steps | 0 failures; 7 removed protections are each found, the two rarest in only 2 of 120 histories |
| 100 rounds with SIGKILL of a writing process (40 macOS, 60 Linux) | 10,960 acknowledged changes, 0 lost |
| 60 rounds with SIGKILL of the restore command (30 and 30) | 75 kills; 59 starts in between were all refused; every restore was complete in the end |
| 25 kills while 200 old blobs were moved out | 0 lost, no deleted bytes left |
| existing test suite with every SQLite store on files | 4 tests fail; they pin the table list or format 2 |

**The model** contains: put, commit, delete, sweep, kill, power loss, snapshots and streams that outlive them, backups and clean-up of S3 by every copy, a restore in single steps with a pod that starts at any time, moves, old copies that open again, and the deletion of one document for good.

Its limits:

- at most three copies, five writes, three backups and two crashes
- a power loss is the loss of all commits after some earlier flush, the return of any file whose deletion was not synced, and the loss of restored files that were not synced
- small blobs inside SQLite and the bytes of pages are not in it; only tests cover them
- it allows deleting a document for good only when no other copy has it, as the procedure demands
- it does not restore a backup that lacks a document on purpose; tests and random histories do

## What `move_blobs_out()` needs

macOS, load 15 to 17 [M]; "beside it" is the most extra disk space in the store directory:

| Store | Store file before and after | Time, of it the rebuild | Beside it |
|---|---|---|---|
| 1,000 blobs of 1 MB, little text | 1,002 to 0.7 MB | 2.0 s, 0.1 s | 1,002 MB |
| 20,000 blobs of 20 KB, little text | 422 to 13 MB | 18 s, 0.2 s | 404 MB |
| 20,000 blobs of 500 bytes, little text | 24 to 13 MB | 16 s, 0.2 s | 14 MB |
| 2,000 blobs of 10 KB, 400 MB of text | 422 to 402 MB | 5.6 s, 3.4 s | 426 MB |

- So the free space must hold all used blobs, or the remaining store file, whichever is larger, plus a reserve.
- `VACUUM` also writes a temporary file as large as the remaining store file, in the system's temp directory [C].
  It is not in these numbers.

## Backup, restore and retries

macOS [M]:

- **Backup beside the owner thread:** store file of 205 MB, load 18.
  The copy took 0.9 to 1.1 s in another thread.
  Commits took 0.4 ms in the median, 0.3 ms without a backup; the longest took 117 ms, 30 ms without.
- **Restore command**, load 13 to 14, from a directory on the same disk: 1,000 blobs of 1 MB in 1.6 s, 5,000 of 20 KB in 2.0 s.
  With all blobs there already, as after a copy in advance: 0.7 and 0.4 s.
  From S3 the download decides.
- **Refused sweeps** (measured by the checker of round 4): with four readers that never pause, 579 of 581 sweeps right after a commit were refused.
  With a new try every 10 ms and no other commit, each of 20 sweeps worked after 2 to 5 tries.

## Size and speed

4,000 blobs of 1 MB, one per commit, `"interval"`, on a busy machine where equal runs differ by up to three times.
From rounds 1 and 3, which wrote files the same way; not repeated [M]:

| | Bytes in SQLite | Files |
|---|---|---|
| store file | 4,200 MB | 0.6 MB, and 4,194 MB of blobs |
| import, macOS / Linux container | 26 to 36 s / 20, 44 s | 27 to 33 s, once 79 s / 11, 33 s |
| one 4 KB blob per commit, Linux / macOS | 0.2 / 0.5 to 0.7 ms | 1.3 to 1.8 / 7 to 10 ms |
| whole read of 1 MB, macOS / Linux | 0.3 / 1.1 ms | 0.7 to 0.9 / 0.9 ms |
| sweep of one file / of 2,000 files of 4 KB, macOS | not possible | 12 ms / 0.3 to 0.6 s |

So this is for documents, and for backups and moves, not for making a store faster; **small blobs get clearly slower.**

## The owner mark, for a place outside the store directory

Only needed if blobs later live on S3 or in any other place that copies of a store share.
A number that only rises is not enough: after a failed open an old copy came back without force and deleted 5 of 5 new blobs [M].
The rule that holds: the root names its owner with a random mark; the store file keeps **two marks, the one last found in the root and the one about to be written**, and opens without force only if the root holds exactly one of them.

- A root that holds blobs but no mark is refused without force.
- To release a root that the wrong store has claimed: close that store, delete the file `owner`, open the right store with force.
- Force must not be a permanent setting, because it switches the protection off.
- One gap stays: a pod paused between the check and the deletion can delete one file that the new owner needs, if the new owner's copy is older than the deletion, or if it has just written the same document.

Checked in round 3 [M]: a model with eleven scopes and 5,763,262 states, no violation; without any one of 15 rules a violation.
Its steps on a prototype: all 78,430 transitions of four smaller scopes, 0 differences, and samples of two larger ones.

## Not tested

- A real power loss, a replicated disk, real S3, Litestream, a Kubernetes cluster, x86 and Windows.
- The backup folder's check by inode and file system number on XFS, and across two real disks: it passed on APFS, ext4, overlayfs and tmpfs, each time within one file system.
- More than 4,000 files of 1 MB or 4.2 GB in one store.
- `verify(blobs=True)` is only decided, not built.

## A defect of today's engine, for its own issue

A pod is killed on an empty store directory, and then a good `data.sqlite` is renamed into place.
The store opens without an error and shows 0 of 5 records, because SQLite uses the old `-wal` file [M, by the checker of round 4].
The marker in fresh backups and the restore command close this for stores of this ADR; a file copied by hand from a closed store is still not recognized.
