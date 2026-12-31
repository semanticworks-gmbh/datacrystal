# ADR-009: Index rows in the store file, read through one memory limit per process

Status: **Proposed (owner decision pending)**, 2026-12-31.
It would amend invariant 11 and [ADR-005](ADR-005-index-cache.md), and grow the storage protocol, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).
It takes over the purpose for which number 006 was reserved (issue #69): loading only the index keys a query touches.

## Context

Today every index lives in Python memory, so memory grows with the number of objects and keys and has no limit: 1.5 GB for 1,000,000 objects with 8 indexed fields ([SPIKE-memory-and-deployment.md](SPIKE-memory-and-deployment.md)).
A throwaway prototype on commit b83b740 keeps the indexes as rows in SQLite.
An independent check of its first form found wrong answers, slow ranges and unbounded cases; the design below is the corrected form.
Results are marked **[M]** (measured on it), **[M1]** (measured on the first form, not repeated), **[C]** (calculated or read from the code) and **[A]** (assumed).

## Decision

### 1. The rows

On SQLite, every index is stored in `data.sqlite` and written in the transaction of the commit it belongs to.

| Table | Content |
|---|---|
| `ix_fields` | a number per class, field and kind, with a signature; a number is never used again |
| `ix_unique` | field number and key to OID |
| `ix_post` | field number, key and OID block to a bitmap, or to the plain OID if it is only one, with a CRC32 |

- The objects of a class (one bitmap per stored record shape), the holders of `None` and NaN, and the reverse references of `incoming()` are bitmaps too.
- A commit reads the stored record of each changed object, compares its indexed values with the new ones and writes only the difference.
  A class without indexed fields and with one shape skips that read, unless `incoming()` is in use.
- The **CRC is required**: with three flipped bits in a bitmap, 18 of 300 tries gave a different set without any error [M1].
- The memory backend keeps today's in-memory index and is the second implementation that the property tests compare with.

### 2. Keys

One SQL value stands for all Python values that are equal, and SQL order is Python order within one kind of value.

| Python value | SQL value |
|---|---|
| `bool`, `int` up to 64 bits signed, `float` | number (SQLite compares integers and reals exactly) |
| `int` and `float` from 2^63 up, infinity | tagged bytes that sort after all other numbers |
| `str` | text (UTF-8 order is code point order) |
| naive `datetime`, aware `datetime`, `date` | three different tags, then microseconds or days |
| every number in a `Decimal` field | tag, sign, exponent, digits; `1.5` and `1.50` are one key |
| a `Decimal` that no `float` equals, in a field not declared `Decimal` | a tag of its own, then the same bytes |
| NaN, `None` | two tags after everything else; both sort last together, and NaN equals nothing |

- A range reads only the interval of its own kind.
  A literal of the wrong type raises `TypeError` as today, because it is first compared with one stored key.
- **A literal without a key** (an integer below -2^63, a `Decimal` between two floats) moves the bound to the next number that has one.
- A literal of any other type is compared with each stored key in Python: slow, but right.
- **The `Decimal` in an undeclared field (recommended rule):** store it under its own tag.
  Equality is exact; a range or an ordering on a field that holds such a key compares in Python, which took 126 instead of 26 ms for 100,000 keys [M].
  Refusing it at the commit would break code that works today.

### 3. Schema evolution

- **No row holds a default.**
  An old record without a field stays out of that field's rows.
  A query adds the bitmap of that record shape if the default the code has now fits the condition.
- So a changed default, plain or `default_factory`, needs no rebuild and cannot leave an old answer behind, and a new indexed field needs no scan.
- The default is asked for once per open and once per snapshot, as today.
  A factory that gives another value each time, such as `now()`, still differs from what a loaded object shows; the value is stored nowhere, so no index can be right about it before the object is written again.
- Cost, 300,000 old objects: opening with a changed default 0.03 s instead of 2.5 s for a rebuild, and a count on such a field 14 instead of 4 µs until the objects are written again (load 29) [M].
- The signature of a field covers its markers, the key format and whether it is declared `Decimal`.
  Another signature rebuilds that field; a removed marker drops its rows.
- Protected classes use the fills of ADR-008 R7, and the read fence is compiled from the same bitmaps.
- `RenamedFrom` and `Glue` stay for fields without an index until `migrate()`.

### 4. Stamp, build, upgrade

- `meta.ix_tid` is written in every commit and must equal `next_tid`; otherwise all rows are dropped and built again.
- `FORMAT_VERSION` does not change: 0.10.0 ignores the tables, and its commits leave the stamp behind, so the next new version notices.
- **`Store.open` builds missing rows** of every class the code knows, so a snapshot finds them.
  A class whose build fails (a field without a default, mixed `datetime`) does not stop the open; its first use raises, as today.
- A build collects pairs in temporary tables and lets SQLite sort them, so the rows are appended in key order.
  It blocks the owner, needs 14 MB of memory [M] and, while it runs, about three times the disk space of the rows [C].

| First open after the upgrade [M] | Today, first use without sidecar | Index rows |
|---|---|---|
| cabinet, 1,000,000 objects | 1.2 s (one of its two big classes) | 4.3 s |
| 7 indexed fields, 300,000 objects | 2.3 s | 4.0 s (first form 7.6 s) |
| the same, 1,000,000 objects | 8.4 to 9.0 s | 14 to 43 s, 14 s of it CPU; the disk was shared with other work |

- The first `incoming()` took 3.4 s more for the cabinet [M1].
- A build is a write transaction of its own that touches only index tables and takes no TID.
  It must run the same checks as a commit (`_assert_lease_held` and the TID comparison), so a writer that lost the store cannot build [C].

### 5. Reads that cannot wait for a build

- `AsyncStore` opens a second connection at its first commit.
  It starts a read transaction before the write is handed to the IO thread and ends it when the commit is finalized or rolled back; until then every owner read uses it, records included.
- **A class imported after the open** can have no rows when a snapshot, or a query during an async commit, needs it.
  That reader builds the rows for itself in a private temporary SQLite file, once per snapshot or commit, and asks the owner to build them at its next commit or `snapshot()`.
  The same holds for `incoming()` on a snapshot before the store has reverse references.
- This bounds the memory, not the time: 5 s and 14 MB for a snapshot of the cabinet, against 1.3 s and 194 MB for today's index [M].
  With the build at open, the same snapshot took 0.01 s and 9 MB.
- The temporary file goes where SQLite puts such files; a container whose temporary directory is in memory pays for it there [C].

### 6. One limit for the process

- **Index cache:** one cache for all stores and snapshots, least recently used out first.
  It holds four things:
  - the bitmap of a key
  - the **result of a range, `contains()` or `startswith()`**, at most 8 per field; a commit adds and removes its own OIDs in them, or drops them if it changes more than 512 keys of the field
  - the distinct text keys of a field that `contains()` searches, up to a quarter of the limit
  - the OID of a unique key, once `get()` finds its entity already in memory
- Two bounds on one field in an `&` are read as one slice.
- **Charge:** 820 bytes per bitmap plus the size of its key as Python reports it, plus an upper bound from the number of OIDs and blocks, taken again whenever a commit changes the bitmap.
  12,000 keys of 3,000 non-ASCII characters then took 64 MB at a limit of 64 MB (first form 275 MB) [M].
- Closing a snapshot costs its own entries, not those of the cache: 0.03 ms with 28,000 entries (first form 0.9 ms) [M].
- **SQLite page cache:** 256 KB per connection instead of 2 MB.
  No read or commit got clearly slower on a 74 MB store [M1].
- **Snapshots:** the views a snapshot keeps must count towards the same limit.
  Today they are kept until it closes: a residual count over 20,000 objects kept about 11 MB per snapshot [M1].
- **`query_iter()`** reads until 1 MB of payload is reached, not 8,192 rows, and no longer lists all OIDs first.

### 7. Checking and rebuilding

- `Store.verify()` keeps its meaning and its return value.
- `Store.verify(indexes=True)` also compares the rows with the records in both directions and returns the affected `(typename, oid)` pairs.
  It compares one sum of hashes per field, so memory stays flat: 12 s and 3 MB for 1,000,000 objects, against 1.8 s for `verify()` today [M1].
- `Store.reindex()` drops the rows and builds them again.
- A CRC failure while reading drops the rows of that class, logs `index_rows_rebuilt` with the reason and builds them again; the records stay the truth.

## What a user can declare

```text
memory limit = base + cache + 1 MB x open stores + 0.5 MB x open snapshots + 20 MB + your own work
```

`base` is the process before a store is opened: 22 MB here, about 40 MB with a web app in the spike.
The 20 MB cover one build at a time.

| Checked | Formula | Peak |
|---|---|---|
| container: 101 stores, 100 snapshots, cache 32 MB, one store with 1,000,000 objects [M1] | 225 MB | 151 MB |
| container: 21 stores, 20 snapshots, cache 64 MB (half full), the same big store [M1] | 137 MB | 80 MB |
| 60 stores and snapshots, cache 16 MB, growth without `base` [M] | 126 MB | 34 MB (today 248 MB) |

**Your own work** is not limited by any setting:

- the entities and lists the application holds, and the result of `query()`
- one commit: about 1 KB per small object on top of the objects, plus its payload, plus blobs that are not a `BlobSource`
- `index_bitmaps()`, which returns a whole index
- the bitmaps and OID lists of running queries: up to 8 KB per 65,536 OIDs, or about 40 bytes per listed OID [C]
- each class that several snapshots build for themselves at the same time (section 5)
- `[fts]`, `[arrow]` and the delta log
- up to three times the byte limit of `query_iter()` per running iterator [M1]

So the library's share can be declared, but a process that holds a million entities still needs the memory for them.

## Evidence

**Same answers as today**, the prototype against unchanged main, which rebuilt its index from the records of a copy:

| Check [M] | Result |
|---|---|
| the independent check, repeated: random conditions on every read surface, protected classes with three principals, snapshots, `incoming()`, an added set of fields, files written in turn by both versions | 76,000 results, no difference; the first form had 31 in 66,735 |
| the same with literals and stored values around ±2^63, ±2^64 and beyond, and a stray `Decimal` | 82,000 results, no difference |
| five code versions on one file: fields added, defaults and factories changed, markers removed and put back | 50,000 results, no difference |
| 360,000 pairs of keys compared in SQLite and in Python | no difference |
| 53,000 answers asked again after each commit, from the cache and with an empty cache | no difference; it failed, as it must, with the update of kept results switched off |
| the existing test suite | 4,862 passed; the 35 others read the old sidecar, the old in-memory layout, the pinned protocol or the count of prior reads |
| 160 SIGKILLs: before and after COMMIT, in a build, at random moments | no acknowledged commit lost, rows equal the records every time |
| 0.10.0 and the prototype taking turns on one store, 8 steps | the same answers at each change |

**Defects in today's engine that this found**, each fixable without this ADR:

- **Changed default:** after the default of an added indexed field changed in the code, the sidecar still answered with the old one: `count(grade == "A")` gave 6 while the loaded objects said `"B"`.
- **Uncommitted reads:** while an `AsyncStore` commit runs, `pluck()` returns values that are not committed, and keeps doing so until a failed write is rolled back.
- **Leftover keys:** the live index keeps keys that no object has any more, so a range of the wrong type or an `order_by` over a removed `Decimal` NaN raises there and not on a snapshot.

**Indexed reads**, 1,000,000 objects with 7 indexed fields, two of them `SortedIndex`, medians at load 5 to 6 [M]:

| Query | Today | Index rows, new literal | Same literal again |
|---|---|---|---|
| range, half of a `float` field | 77 ms | **200 ms** | 0.02 ms |
| range, half of a date field, every value distinct | 178 ms | 154 ms | 0.02 ms |
| range, 1 % window of that field | 318 ms | 3.0 ms | 0.03 ms |
| `contains()`, 50,000 keys | 20 ms | 18 ms | 0.01 ms |
| `startswith()`, 50,000 keys | 8.6 ms | 0.10 ms | 0.01 ms |
| first 10 by date | 11 µs | **30 µs** | the same |
| 200 by date after offset 20,000 | 11 ms | **18 ms** | the same |
| one species, all ordered by mass | 157 ms | **440 ms** | the same |
| commit, new snapshot, one range and one `contains()` | 9.5 s | 0.27 s | the same |

- After a commit to that field, a kept result took 0.03 to 0.05 ms.
- At 300,000 objects a new half range took 2.0 times and a new `contains()` 1.5 times as long as today.
- Index order is not cached: it would need 8 bytes or more per object for each field and direction.
- Each kept result makes a commit to its field a few µs slower; with 8 per field on three fields, 275 instead of 219 µs in one run at load 8.

**The price**, 1,000,000 cabinet objects, one run each at load 5 to 7 [M]:

| Operation | Today | Index rows |
|---|---|---|
| `get`, loading the entity | 15 µs | 20 µs |
| `get` of an entity already in memory | 0.9 µs | 1.6 µs from the second time on (first form 3.9 µs) |
| `get` of a key that does not exist | 0.7 µs | 3.4 µs |
| indexed count, cached | 10 µs | 10 µs |
| load 1,000 rows | 12 ms | 12 ms |
| commit: plain update | 71 µs | 96 µs |
| commit: insert | 73 µs | 134 µs |
| commit: update of an indexed field | 63 µs | 149 µs |
| import, 5,000 inserts per commit | 12 µs per object | 18 µs per object |
| commit, new snapshot, one count | 1,430 ms | 0.8 ms |

- **File:** 1.3 times for the cabinet [M1], 1.6 times with 7 indexed fields (125 instead of 79 MB) [M].
- **Perf gates:** `unique_key_lookup` rises from 56 to 98 (limit 50, which today misses on this machine too), `hydrate_batch` from 31 to 42 (limit 4), and `commit_tput_small` from 14 to 20 (limit 3) [M1 for the last].
- **`query_iter()`** over 3,000 objects of 100 KB grew by 1 MB, today by 593 MB, at no loss of speed [M].

## Public behaviour and API

Additive, so the API freeze holds:

- `Store.open(cache=...)` and `aopen(cache=...)` take a `dc.Cache(max_bytes=...)`; stores that get the same object share it, and without one all stores share a default of 64 MB.
- `Store.verify(indexes=True)` and `Store.reindex()`.

Changed without a new name, for the changelog:

- `cache_index` is accepted and has no effect on SQLite, except that `index.cache` is deleted.
- Commits get slower and the file larger, as above, and the first open after the upgrade builds the rows.
- A commit that did not touch the index before can now raise `SchemaMismatchError` or `MixedTemporalIndexError`, because the rows of its class must exist.
- **`query_iter()` while the loop deletes:** objects that a commit deleted before their step are skipped.
  Today the same loop raises `DanglingRefError`, but only beyond 8,192 objects.
  An object of the step already loaded is still yielded, and an object that no longer matches is too, as today.
- The three defects above disappear.
- The log event `index_cache_discarded` ends, and `index_rows_rebuilt` is new.

`order_by` on an index with mixed types (numbers and text) keeps raising `TypeError`: the first form returned a result, the corrected one compares the kinds of the keys first.

Storage protocol, internal but pinned by `test_storage_shape_pinned.py`:

- `CommitBatch` gets the index changes.
- Backend and read view get the reads of rows, and `load_many` a byte limit.
- The backend gets the build, the private temporary rows, and the start and end of the owner's read transaction.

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

Not part of this ADR; it should get its own, for a public read-only open, rows that do not fit the reader's code, WAL growth and who sends writes to the owner.
The rows make it cheap: three other processes took 9,900 snapshots of a 1,000,000-object store while the writer made 4,900 commits; none was torn, and opening one plus five counts took 4.4 ms [M1].

## Tests and guarantees before a release

By [PROVING.md](PROVING.md), with the removal check for each place that enforces it:

| Guarantee | Critical | Checks |
|---|---|---|
| **INV-11** Index rows equal the records after every commit, crash, rebuild and version change | yes | property: random histories, then `verify(indexes=True)`; SIGKILL before and after COMMIT and in a build; a store file written by 0.10.0 |
| **INV-11b** Every read surface answers like the memory backend | yes | the query oracle, extended by all key types, literals beyond ±2^63, several code versions of one class, and the same question after each commit |
| **KEY-1** Equal keys give equal SQL values, and order is kept | yes | exhaustive over a list of edge values and literals without a key, property over the rest |
| **ISO-1** An owner read during a commit sees the last commit only, also when that commit fails | yes | a commit held before COMMIT, after COMMIT, and failed |
| **MEM-1** The cache never holds more than its limit | no | fitness by charged bytes, with long non-ASCII keys, growth by commits, and a snapshot of a class without rows; a nightly container run against the formula |

- INV-10 also needs a check that a writer that lost the store cannot build rows.
- The perf gates need new limits for `unique_key_lookup` and the commit gates, set by the owner.
- The test for the spec rule "an unwatched commit reads no prior payloads" changes on purpose.

## Order of work

1. Fix the changed default in the sidecar and the leftover keys, and give `query_iter()` its byte limit.
2. The owner's read transaction for `AsyncStore`, which fixes the uncommitted reads.
3. The key format as a pure module, with KEY-1.
4. Tables, build and commit write, with `verify(indexes=True)`; reads still use memory, so the whole suite checks the rows without depending on them.
5. The cache with bitmaps and unique keys; the live store reads the rows, and the sidecar goes (kept results and `contains()` keys in a PR of their own).
6. Snapshots read the rows, build missing ones in a private file, and count their views towards the limit.
7. Reverse references.
8. `dc.Cache`, `reindex()`, the formula and the upgrade in the user docs, the guarantees and the amendments.

Steps 4 to 8 belong in one release: step 4 alone costs commit time and saves nothing.
The index carry-forward of #105 is not needed for SQLite if this is accepted.

## Alternatives

- **Keep the sidecar and load single keys from it:** a commit would still need the last values of every object in memory, or the read this ADR adds, and the file is only current after a clean close.
- **Rows in a second SQLite file:** SQLite commits two attached files in WAL mode one by one, so a crash can separate them [C].
- **One cache per store:** 200 stores with 16 MB each could take 3.2 GB [C].
- **Store the defaults and rebuild when they change:** two factories cannot be compared reliably, and rebuilding such classes at every open costs a full scan each time.
- **Unique keys in SQLite, the rest in memory:** the last values per object stay, and with them the growth.

## Not tested

- Decided here but not built: snapshot views under the limit, the CRC in the rows, `reindex()`, and the ownership checks around a build.
- The container runs, `verify(indexes=True)` and the readers in other processes were not repeated with the corrected form.
- Commit times of the corrected and the first form: no clear difference, but the machine was too busy to exclude 10 %.
- Followers with a SQLite replica: their catch-up writes no rows, so every `sync()` rebuilds them [C].
- A build of many gigabytes, a full disk during a build, and power loss.
- x86, network volumes, Windows, and free-threaded Python.
- `durability="commit"` in this prototype.
- A store with `[fts]`, `[arrow]` or the delta log attached, beyond the existing tests.
