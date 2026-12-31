# ADR-009: Index rows in the store file, read through one memory limit per process

Status: **Proposed**, 2026-12-31, revised 2027-01-01.
It would amend invariant 11 and [ADR-005](ADR-005-index-cache.md), and grow the storage protocol, which needs an ADR ([ADR-002](ADR-002-storage-read-views.md)).
It takes over the purpose for which number 006 was reserved (issue #69): loading only the index keys a query touches.
Evidence, detailed tables, test plan and order of work are in [SPIKE-index-rows.md](SPIKE-index-rows.md).

Marks: **[M]** measured on the final prototype, **[M-]** measured on an earlier form and not repeated, **[C]** calculated or read from the code.

## Decisions for the owner

1. **Accept index rows inside the commit transaction?**
   Memory gets a limit; writes get slower, and more so with each indexed field.
   A single insert takes about 1.4 to 2.4 times as long with 2 indexed fields and 2 to 6 times with 7.
   Recommendation: yes, if bounded memory matters more than write speed.
2. **A field becomes `Unique` while old records hold the same value twice.**
   Proposed: open as today, `get()` returns the same object as today, and one log event names the field and the number of duplicates.
   Stricter alternative: open, but raise a clear error at the first use of that class.
   It would not hide the duplicates, but it breaks code that works today.
3. **Should `Store.open` build missing rows and block meanwhile?**
   Recommendation: yes.
   It happens once after the upgrade and after a change of index markers.
4. **A `Decimal` that no `float` equals, in a field not declared `Decimal`:** keep it under its own tag, or refuse it at the commit?
   Recommendation: keep it; refusing breaks code that works today.
5. **Numbers and text in one `SortedIndex` field:** accept the commit and raise where an order is needed (proposed), or refuse the commit?
6. **Fix the defects in today's engine first**, in their own PRs?
   Recommendation: yes.

## Why

Today every index lives in Python memory, so memory grows with the number of objects and keys and has no limit: 1.5 GB for 1,000,000 objects with 8 indexed fields ([SPIKE-memory-and-deployment.md](SPIKE-memory-and-deployment.md)).
A prototype on commit b83b740 keeps the indexes as rows in SQLite and reads them through a cache with a byte limit.
It gives the same answers as today, apart from the changes named below.

## Decision

### 1. Rows

On SQLite, every index is stored in `data.sqlite` and written in the transaction of the commit it belongs to.

| Table | Content |
|---|---|
| `ix_fields` | a number per class, field and kind, with a signature; a number is never used again |
| `ix_unique` | field number and key to OID |
| `ix_post` | field number, key and OID block to a bitmap, or to the plain OID if it is only one, with a CRC32 |

- The objects of a class, the holders of `None` and NaN, and the reverse references of `incoming()` are bitmaps too.
- For a changed object a commit reads the stored record, compares the indexed values and writes only the difference; a new object needs no such read.
- An added OID is merged into its row by one statement, without a read before it.
  A commit that changes more than 1,000 rows writes them in key order, so each page is written once.
- The memory backend keeps today's in-memory index; the property tests compare the two.

### 2. Keys

One SQL value stands for all Python values that are equal, and SQL order is Python order within one kind of value.

| Python value | SQL value |
|---|---|
| `bool`, `int` up to 64 bits signed, `float` | number (SQLite compares integers and reals exactly) |
| `int` and `float` from 2^63 up, infinity | tagged bytes after all other numbers |
| `str` | text (UTF-8 order is code point order) |
| naive `datetime`, aware `datetime`, `date` | three tags, then microseconds or days |
| every number in a `Decimal` field | tag, sign, exponent, digits; `1.5` and `1.50` are one key |
| a `Decimal` that no `float` equals, in another field | a tag of its own, then the same bytes |
| NaN, `None` | two tags after everything else; NaN equals nothing |

- A range reads only the interval of its own kind.
- A literal without a key (an integer below -2^63, a `Decimal` between two floats) moves the bound to the next number that has one.
- A range or an ordering on a field that holds a `Decimal` under its own tag compares in Python, with the literal and the operator as written: 197 instead of 30 ms for 100,000 keys [M].

### 3. Changed classes

- **No row holds a default.**
  An old record without a field stays out of that field's rows, and a query adds those records if today's default fits the condition.
  So a changed default needs no rebuild, and a new indexed field needs no scan.
- The signature of a field covers its markers, the key format and whether it is declared `Decimal`.
  Another signature rebuilds that field; a removed marker drops its rows.
- **Duplicates under a new `Unique`:** the object scanned last holds the key, as today.
  The others are kept as extra rows of the same field.
  If the holder is deleted or changes its value, the next one takes the key.

### 4. Build

- `meta.ix_tid` is written in every commit and must equal `next_tid`; otherwise all rows are dropped and built again.
  `FORMAT_VERSION` does not change: 0.10.0 ignores the tables, and its commits leave the stamp behind.
- `Store.open` builds missing rows of every class the code knows.
  The owner's `snapshot()` does the same for classes imported since.
- **A class that cannot be built stops nobody else.**
  Whatever goes wrong (values that cannot be indexed, a field without a default, mixed `datetime`, a full disk), its build is rolled back, `index_build_failed` is logged once per open, and the store opens.
  Other classes and all snapshots work; only the use of that class raises.
- A build is a write transaction of its own that touches only index tables and takes no TID.
  It must pass the same ownership checks as a commit [C].

### 5. Reads that cannot wait for a build

- During an async commit the owner reads through a second connection that still sees the last commit.
- A snapshot on another thread, or a query during an async commit, may need rows that are missing.
  It builds them in a private temporary file and asks the owner to build them at its next `snapshot()` or commit.
- **The simple way around all of this is to import the model classes before `Store.open`.**
  Then no reader ever builds.

### 6. One limit for the process

- One cache for all stores and snapshots, least recently used out first.
  It holds bitmaps, up to 8 results of ranges and text searches per field, small key lists, and unique keys.
  A commit updates what it changes in there.
- Each entry is charged an upper bound of its memory.
- The SQLite page cache is 256 KB per connection instead of 2 MB; the views a snapshot keeps count towards the limit; `query_iter()` reads until 1 MB of payload.

```text
memory limit = base + cache + 1 MB x open stores + 0.5 MB x open snapshots + 20 MB + your own work
```

`base` is the process before a store is opened.
Your own work is what no setting limits: entities you hold, results of `query()`, one large commit, `index_bitmaps()`, full-text search; the [spike](SPIKE-index-rows.md#memory) has the list.

### 7. Checking

- `Store.verify(indexes=True)` compares the rows with the records in both directions.
- `Store.reindex()` drops the rows and builds them again.
- A CRC failure drops the rows of that class, logs `index_rows_rebuilt` and builds them again; the records stay the truth.

## The price

Medians at 1,000,000 objects [M], unless marked.
The machine was shared, so compare only inside a row; a range spans several interleaved runs.
"7 fields" is a class with 7 indexed fields, "cabinet" one with 2.

| Operation | Today | Index rows | Factor |
|---|---|---|---|
| insert, one per commit, cabinet | 279 to 509 µs | 677 to 688 µs | 1.4 to 2.4 |
| **insert, one per commit, 7 fields** | 179 to 754 µs | 757 to 1,678 µs | **2.1 to 5.9**; CPU 3 |
| import, 5,000 per commit, cabinet, with creating the objects | 13 to 26 µs per object | 22 to 33 µs | 1.3 to 1.6 |
| **import, 5,000 per commit, 7 fields, the commit alone** | 23 to 34 µs per object | 79 to 125 µs | **3.4 to 4.6**; CPU 3.2 to 3.6 |
| update of one indexed field, 7 fields | 109 to 620 µs | 215 to 805 µs | 1.2 to 2.6 |
| update of a field without an index, 7 fields | 147 to 603 µs | 135 to 685 µs | 0.9 to 1.7 |
| `get`, loading the entity | 16 µs | 21 µs | 1.3 |
| **`get` of an entity in memory, first time** | 1.1 µs | 6.5 µs | **6** |
| the same, from the second time on | 1.0 µs | 1.8 µs | 1.8 |
| `get` of a missing key | 0.7 to 2.0 µs | 3.4 to 4.1 µs | 2 to 5 |
| new range over half of a field with 45,000 keys, 7 fields | 95 ms | 307 ms | 2.6 [M-] to 3.2 |
| new 1 % range of a field with only distinct values, 7 fields | 389 ms | 4 ms | 0.01 |
| commit, new snapshot, one count | 1.4 to 2.3 s | 2 ms | 0.001 |
| first use, or build after the upgrade, 7 fields | 9 to 17 s, 1.5 GB | 24 to 49 s, 14 MB | about 3 |
| file size | | | 1.3 cabinet [M-], 1.6 with 7 fields |

- **Why inserts cost this much:** a commit writes whole 4 KB pages, and each indexed value lies in another one.
  An insert with 7 indexed fields writes 15.7 pages, today 3.1 [M].
  The price therefore grows with the number of indexed fields.
- **What made it cheaper:** key order and one statement cut the CPU time of an import by about a quarter to a third.
  A single insert did not get clearly faster; a larger page cache, a later checkpoint and smaller OID blocks did not help enough to keep.
- **What could halve the price of single inserts:** a log of recent changes in the store file, merged into the rows every few hundred commits.
  In plain SQL that took 260 to 440 instead of 680 to 1,070 µs per insert on average, with pauses of 0.2 to 0.4 s for each merge [M].
  It is not part of this ADR, because every read would have to combine log and rows.

## Changes in behaviour

New API, so the freeze holds: `Store.open(cache=...)` and `aopen(cache=...)` with a `dc.Cache(max_bytes=...)` that stores can share (64 MB for the process without one), `Store.verify(indexes=True)`, `Store.reindex()`.

Changed without a new name, for the changelog:

- **Speed and size** as above.
  `cache_index` has no effect on SQLite any more, except that `index.cache` is deleted.
- **A late import blocks once.**
  If the rows of a class imported after the open are missing, the owner's next `snapshot()` or commit blocks until they are built: 36 to 49 s for 1,000,000 objects with 7 indexed fields.
  A snapshot on another thread needs 30 s each time until then, today 10 to 12 s and 1.2 to 1.5 GB [M].
- **Numbers and text in one `SortedIndex` field.**
  Today the commit that mixes them raises `TypeError` although it is durable; the live store then answers partly, and snapshots and the next start raise `MixedTemporalIndexError` for every query on that class.
  New: the commit succeeds, and every range or ordering on that field raises `MixedTemporalIndexError`, live and on snapshots, whatever is in the cache.
  Everything else on that class works, and the error goes away with the last value of one kind.
  An `order_by` on a mixed plain `Index` still raises `TypeError`.
- **A literal of the wrong type** raises `TypeError` as long as the field holds any value, never depending on the cache.
- **`query_iter()` while the loop deletes.**
  Today objects deleted before their step are still yielded up to 8,192 objects, and beyond that the loop raises `DanglingRefError`.
  New: they are skipped, unless their step of 1 MB is loaded already.
- **Duplicates under a new `Unique`.**
  Today the key finds nothing after its holder left, until the store is opened again, and a further duplicate can be stored meanwhile.
  New: the next holder is found at once, as on today's snapshots, and the further duplicate raises `UniqueViolationError`.
- **A commit can raise earlier:** `SchemaMismatchError` or `MixedTemporalIndexError`, because the rows of its class must exist.
- **Log events:** `unique_index_has_duplicates`, `index_build_failed` and `index_rows_rebuilt` are new, `index_cache_discarded` ends.
- **Five wrong behaviours of today's engine end**; they are listed in the [spike](SPIKE-index-rows.md#defects-in-todays-engine) and can be fixed without this ADR.

Storage protocol, internal but pinned by `test_storage_shape_pinned.py`: `CommitBatch` gets the index changes; backend and read view get the reads of rows; the backend gets the build and the owner's read transaction.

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

## Alternatives

- **Keep the sidecar and load single keys from it:** a commit would still need the last values of every object in memory, or the read this ADR adds, and the file is only current after a clean close.
- **Rows in a second SQLite file:** SQLite commits two attached files in WAL mode one by one, so a crash can separate them [C].
- **One cache per store:** 200 stores with 16 MB each could take 3.2 GB [C].
- **Store the defaults and rebuild when they change:** two factories cannot be compared reliably, and rebuilding costs a full scan.
- **Unique keys in SQLite, the rest in memory:** the last values per object stay in memory, and with them the growth.

## Not built or not tested

- Decided here but not built: snapshot views under the limit, the CRC in the rows, `reindex()`, and the ownership checks around a build.
- Not tested: power loss, a really full disk (a page limit stood in for it), `durability="commit"`, x86, network volumes, Windows, free-threaded Python, and a build of many gigabytes.
- Followers with a SQLite replica write no rows while they catch up, so every `sync()` rebuilds them [C].
