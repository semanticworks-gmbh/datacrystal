# ADR-009: Index rows in the store file, read through one memory limit per process

Status: **Proposed (owner decision pending)**, 2026-12-31.
It would amend invariant 11 and [ADR-005](ADR-005-index-cache.md), and grow the storage protocol, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).
It takes over the purpose for which number 006 was reserved (issue #69): loading only the index keys a query touches.

## Context

Today every index lives in Python memory, so memory grows with the number of objects and keys and has no limit: 1.5 GB for 1,000,000 objects with 8 indexed fields ([SPIKE-memory-and-deployment.md](SPIKE-memory-and-deployment.md)).
The spike showed that index rows in SQLite fix this, and left open whether the answers stay correct.
A second throwaway prototype on commit b83b740 answered that; its results are marked **[M]** (measured), **[C]** (calculated or read from the code) and **[A]** (assumed).

## Decision

### 1. The rows

On SQLite, every index is stored in `data.sqlite` and written in the transaction of the commit it belongs to.

| Table | Content |
|---|---|
| `ix_types` | class name, signature, the default values that were filled in for old records |
| `ix_fields` | a number per class, field and kind; a number is never used again |
| `ix_unique` | field number and key to OID |
| `ix_post` | field number, key and OID block to a bitmap, or to the plain OID if it is only one, with a CRC32 |

- The extent of a class, the holders of `None` and NaN, and the reverse references of `incoming()` are bitmaps too.
- A commit reads the stored record of each changed object, compares its indexed values with the new ones and writes only the difference.
  A class without indexed fields skips that read, unless `incoming()` is in use.
- The **CRC is required**: with three flipped bits in a bitmap, 18 of 300 tries gave a different set without any error [M].
- The memory backend keeps today's in-memory index.
  It is the second implementation that the property tests compare with, and the fallback where no rows can be read.

### 2. Keys

One SQL value stands for all Python values that are equal, and SQL order is Python order.

| Python value | SQL value |
|---|---|
| `bool`, `int` up to 64 bits signed, `float` | number (SQLite compares integers and reals exactly) |
| `int` and `float` from 2^63 up, infinity | tagged bytes that sort after all other numbers |
| `str` | text (UTF-8 order is code point order) |
| naive `datetime`, aware `datetime`, `date` | three different tags, then microseconds or days |
| every number in a `Decimal` field | tag, sign, exponent, digits; `1.5` and `1.50` are one key |
| NaN, `None` | two tags after everything else; both sort last together, and NaN equals nothing |

A range reads only the interval of its own type, so an integer never matches a date.
A range against a value of the wrong type raises `TypeError` as today, because the literal is first compared with one stored key.

**Limit:** a `Decimal` that no `float` represents, in an indexed field that is not declared `Decimal`, needs a rule (refuse it at the commit, or give it an own tag); the prototype stops the commit.

### 3. Schema evolution

- The signature covers the markers, the version of the key format, and the plain default of every field that an old record shape lacks.
  Another signature drops the rows of that class and builds them again.
- The filled default values are stored, because a `default_factory` such as `now()` gives another value each time and a later commit could not find the row it has to remove.
- Protected classes use the fills of ADR-008 R7, and the read fence is compiled from the same bitmaps.
  The committed labels of one record come from its stored record instead of a map.
- `RenamedFrom` and `Glue` stay for fields without an index until `migrate()`.

### 4. Stamp, upgrade, downgrade

- `meta.ix_tid` is written in every commit and must equal `next_tid`; otherwise all rows are dropped and built again.
- `FORMAT_VERSION` does not change: 0.10.0 ignores the tables, and its commits leave the stamp behind, so the next new version notices.
- The first open of an old store builds the rows of a class at its first use and deletes `index.cache`.
  This blocks the owner: 4.5 s for 1,000,000 objects, and 3.4 s more for the first `incoming()`, with 5 MB more memory until then [M].
  The spike saw up to a minute for an index-heavy store.
- A build is a write transaction of its own that touches only index tables and takes no TID.
  It must run the same checks as a commit (`_assert_lease_held` and the TID comparison), so a writer that lost the store cannot build [C].
- A restored file brings its rows along, so the limit of ADR-005 about a lost timeline is gone [C].

### 5. Reads during a commit

- `AsyncStore` opens a second connection at its first commit.
  It starts a read transaction before the write is handed to the IO thread and ends it when the commit is finalized or rolled back; until then every owner read uses it, records included.
- If a class has no rows yet at that moment, the answer comes from an in-memory index over that read view, which is not kept.
- The synchronous `commit()` blocks the owner and needs no second connection.

### 6. One limit for the process

- **Index cache:** one cache for all stores and snapshots, least recently used out first.
  An entry is charged 750 bytes, 110 per block of 65,536 OIDs, and its stored size; the real cost was below the charge at limits of 4, 16 and 64 MB (2.5, 9.5 and 25.6 MB) [M].
- **SQLite page cache:** 256 KB per connection instead of 2 MB.
  100 used stores then took 56 MB instead of 198 MB, and no read or commit got clearly slower on a 74 MB store [M].
- `PRAGMA soft_heap_limit` also bounds the page caches (50 connections: 15 instead of 124 MB [M]), but it is global and would change the SQLite of the application, so the library leaves it alone.
- **Snapshots:** the views a snapshot keeps must count towards the same limit.
  Today they are kept until it closes: a residual count over 20,000 objects kept about 11 MB per snapshot [M].
- **`query_iter()`** reads until a number of payload bytes is reached, not 8,192 rows, and no longer lists all OIDs first.

### 7. Checking and rebuilding

- `Store.verify()` keeps its meaning and its return value.
- `Store.verify(indexes=True)` also compares the rows with the records in both directions and returns the affected `(typename, oid)` pairs.
  It adds up one hash per index entry on each side, so memory stays flat, and looks for the OIDs only where the sums differ.
  In pure Python this took 12 s and 3 MB for 1,000,000 objects, against 1.8 s for `verify()` today; it found a single removed OID [M].
- `Store.reindex()` drops the rows and builds them again.
- A CRC failure while reading drops the rows of that class, logs `index_rows_rebuilt` with the reason and builds them again; the records stay the truth.

## What a user can declare

```text
memory limit = base + cache + 1 MB x open stores + 0.5 MB x open snapshots + 10 MB + your own work
```

`base` is the process before a store is opened: 22 MB here, about 40 MB with a web app in the spike.

| Checked in a container [M] | Formula | Peak |
|---|---|---|
| 101 stores, 100 snapshots, cache 32 MB, one store with 1,000,000 objects | 215 MB | 151 MB |
| 21 stores, 20 snapshots, cache 64 MB (half full), the same big store | 127 MB | 80 MB |

**Your own work** is not limited by any setting:

- the entities and lists the application holds, and the result of `query()`
- one commit: about 1 KB per small object on top of the objects, plus its payload, plus blobs that are not a `BlobSource`
- `index_bitmaps()`, which returns a whole index
- the bitmaps and OID lists of running queries: up to 8 KB per 65,536 OIDs, or about 40 bytes per listed OID [C]
- `[fts]`, `[arrow]` and the delta log
- about three times the byte limit of `query_iter()` per running iterator: 4 MB at 1 MB, 23 MB at 8 MB [M]

So the library's share can be declared, but a process that holds a million entities still needs the memory for them.

## Evidence

**Same answers as today**, all on SQLite, the prototype against unchanged main:

| Check [M] | Result |
|---|---|
| 360,000 pairs of keys compared in SQLite and in Python | no difference |
| 195,000 random conditions of every index kind and key type, on `query`, `count`, `pluck`, `query_iter`, `explain`, `order_by` and snapshots, with `incoming()` beside them | no difference, once the two cases below were left out |
| the existing test suite | 4,862 passed; the 35 others read the old sidecar, the old in-memory layout, the pinned protocol or the count of prior reads (the byte limit of `query_iter()` was off, since the prototype lacks it for the memory backend) |
| 100 SIGKILLs: before and after COMMIT, in a build, at random moments | no acknowledged commit lost, rows equal the records every time |
| 0.10.0 and the prototype taking turns on one store, 8 steps | the same answers at each change |
| rows written outside the transaction on purpose | the crash check failed, as it must |

**Defects in today's engine that this found**, each fixable without this ADR:

- **Changed default:** after the default of an added indexed field changed in the code, the sidecar still answered with the old one: `count(grade == "A")` gave 6 while the loaded objects said `"B"`.
- **Uncommitted reads:** while an `AsyncStore` commit runs, `pluck()` returns values that are not committed, and keeps doing so until a failed write is rolled back.
- **Leftover keys:** the live index keeps keys that no object has any more, so a range of the wrong type or an `order_by` over a removed `Decimal` NaN raises there and not on a snapshot.
  These are the two cases left out above.

**The price**, 1,000,000 objects, medians of alternating runs at load 2.4 to 2.8, the row of small gets and imports in a separate run at 3.6 to 3.8 [M]:

| Operation | Today | Index rows |
|---|---|---|
| `get`, loading the entity | 14 µs | 20 µs |
| `get` of an entity already in memory | 1.0 µs | 3.9 µs |
| indexed count, cached | 8 µs | 9 µs |
| indexed count, bitmap read from the file | 8 µs | 0.28 ms |
| load 1,000 rows | 10.8 ms | 9.8 ms |
| commit: plain update | 75 µs | 93 µs |
| commit: insert | 77 µs | 137 µs |
| commit: update of an indexed field | 75 µs | 146 µs |
| import, 5,000 inserts per commit | 9 µs per object | 14 µs per object |
| file | 75 MB and an 18 MB sidecar | 105 MB |

**Bad for the design:** the perf gate `unique_key_lookup` rises from 56 to 241 (its limit is 50, and today already misses it on this machine), and `commit_tput_small` from 14.7 to 19.4 (limit 3).
Range counts over many distinct values were 2.9 times slower in the spike.
No operation gets faster except those that build or load an index today: the first query after an open, and the first on each new snapshot.

**`query_iter()`** over 3,000 objects of 100 KB: 547 MB at 8,192 rows per step, 4 MB at 1 MB per step, at no loss of speed [M].

## Public behaviour and API

Additive, so the API freeze holds:

- `Store.open(cache=...)` and `aopen(cache=...)` take a `dc.Cache(max_bytes=...)`; stores that get the same object share it, and without one all stores share a default of 64 MB.
- `Store.verify(indexes=True)` and `Store.reindex()`.

Changed without a new name, for the changelog:

- `cache_index` is accepted and has no effect on SQLite, except that `index.cache` is deleted.
- Commits get slower and the file larger, as above.
- A commit that did not touch the index before can now raise `SchemaMismatchError` or `MixedTemporalIndexError`, because the rows of its class must exist.
- The three defects above disappear.
- The log event `index_cache_discarded` ends, and `index_rows_rebuilt` is new.

Storage protocol, internal but pinned by `test_storage_shape_pinned.py`:

- `CommitBatch` gets the index changes.
- Backend and read view get the reads of rows, and `load_many` a byte limit.
- The backend gets the build, and the start and end of the owner's read transaction.

## Amendments

Nothing below is applied yet; the text replaces what stands there when this ADR is accepted.

**Invariant 11 in AGENTS.md:**

> Indexes are rebuildable derived data and never the source of truth.
> On SQLite their rows live in the store file and are written inside the commit transaction, stamped with the TID and with a signature of the index configuration; on any mismatch or checksum failure they are dropped and rebuilt from the records (ADR-009).
> Everything else derived (sidecars, mirrors) stays outside the commit transaction.

**Invariant 4 in AGENTS.md**, added at its end:

> Building index rows is not a commit: it takes no TID, touches only index tables, and passes the same ownership checks (ADR-009).

**ADR-005**, status line:

> Superseded by ADR-009 for the SQLite backend (date): the sidecar `index.cache` is no longer written, and an existing one is deleted. The rule that the records are the only source of truth stays.

**ADR-002**, last sentence of the first consequence:

> The commit path writes the index rows in the same transaction (ADR-009), so a view sees records and rows of one commit boundary; other sidecars stay outside.

**COMMIT-DELTA-v2, section 8**, "Indexes are not a delta consumer", last sentence:

> On SQLite the index reads the prior records of a commit itself (ADR-009); an unwatched store still builds no deltas.

ADR-004 point 3 ("In-memory first") then describes the memory backend only.

## Reading from other processes

Not part of this ADR; it should get its own.
The rows make it cheap: three other processes took 9,900 snapshots of a 1,000,000-object store while the writer made 4,900 commits; none was torn, and opening one plus five counts took 4.4 ms [M].
It still needs:

- a public read-only open that takes no writer lock and refuses every write
- an answer when the rows do not fit the reader's code, because a reader cannot build them
- a limit on how long a view stays open, because it stops the WAL from being reset
- write access to the directory for the `-shm` file, the same host, and rules for `fork`
- a decision on when a reader moves to the next commit, and who sends writes to the owner

This ADR only keeps the way open: the stamp and the signature are in the file, and a reader can check both.

## Tests and guarantees before a release

By [PROVING.md](PROVING.md), with the removal check for each place that enforces it:

| Guarantee | Critical | Checks |
|---|---|---|
| **INV-11** Index rows equal the records after every commit, crash, rebuild and version change | yes | property: random histories, then `verify(indexes=True)`; SIGKILL before and after COMMIT and in a build; a store file written by 0.10.0 |
| **INV-11b** Every read surface answers like the memory backend | yes | the query oracle, extended by `Decimal`, `date`, both kinds of `datetime`, `bool`, large integers and text with NUL |
| **KEY-1** Equal keys give equal SQL values, and order is kept | yes | exhaustive over a list of edge values, property over the rest |
| **ISO-1** An owner read during a commit sees the last commit only, also when that commit fails | yes | a commit held before COMMIT, after COMMIT, and failed |
| **MEM-1** The cache never holds more than its limit | no | fitness by charged bytes; a nightly container run against the formula |

- INV-10 also needs a check that a writer that lost the store cannot build rows.
- The perf gates need new limits for `unique_key_lookup` and the commit gates, set by the owner.
- The test for the spec rule "an unwatched commit reads no prior payloads" changes on purpose.

## Order of work

1. Fix the changed default in the sidecar and the leftover keys, and give `query_iter()` its byte limit.
2. The owner's read transaction for `AsyncStore`, which fixes the uncommitted reads.
3. The key format as a pure module, with KEY-1.
4. Tables, build and commit write, with `verify(indexes=True)`; reads still use memory, so the whole suite checks the rows without depending on them.
5. The process-wide cache and the smaller page cache; the live store reads the rows, and the sidecar goes.
6. Snapshots read the rows, and their views count towards the limit.
7. Reverse references.
8. `dc.Cache`, `reindex()`, the formula and the upgrade in the user docs, the guarantees and the amendments.

Steps 4 to 8 belong in one release: step 4 alone costs commit time and saves nothing.
The index carry-forward of #105 is not needed for SQLite if this is accepted.

## Alternatives

- **Keep the sidecar and load single keys from it:** a commit would still need the last values of every object in memory, or the read this ADR adds, and the file is only current after a clean close.
- **Rows in a second SQLite file:** SQLite commits two attached files in WAL mode one by one, so a crash can separate them [C].
- **One cache per store:** 200 stores with 16 MB each could take 3.2 GB [C].
- **Unique keys in SQLite, the rest in memory:** the last values per object stay, and with them the growth.

## Not tested

- Followers with a SQLite replica: their catch-up writes no rows, so every `sync()` rebuilds them [C].
- Snapshot views under the limit, the CRC in the rows, `reindex()`, and the checks around a build.
- A build of many gigabytes, a full disk during a build, and power loss.
- x86, network volumes, Windows, and free-threaded Python.
- `durability="commit"` in this prototype.
- A store with `[fts]`, `[arrow]` or the delta log attached, beyond the existing tests.
