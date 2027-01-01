# SPIKE — Index rows in SQLite: evidence and details for ADR-009

**Status:** measured on a throwaway prototype; the decision is in [ADR-009](ADR-009-index-rows.md) and is pending.
**Date:** 2026-12-31, last run 2027-01-01.

## Summary

- Indexes as rows in `data.sqlite` work: after four checks, the last prototype gave no wrong answer.
- Records and the format version stay the same; 0.10.0 opens the store, and the rows are rebuilt if it wrote.
- Memory for indexes gets a limit: 14 to 18 MB instead of 1.3 to 1.5 GB to build or first use 1,000,000 objects.
- A single insert with 7 indexed fields takes 3 times as long at the median and 4.2 times on average.
- An import takes 3.4 to 4.6 times as long, and the file is 1.6 times as big.
- A new range over half of a field is 3 times slower, a narrow one 100 times faster.
- The first open after the upgrade blocks for 4 to 49 s per 1,000,000 objects, once 88 s on a busy disk.
- The cache limit does not cover objects the application holds; a formula below gives the memory of the process.
- Not built: snapshot views under the limit, checksums in the rows, the cache argument, rows while a follower syncs.
- Not tested: power loss, `durability="commit"`, network volumes.

## Method

The prototype and unchanged main, both based on commit b83b740, ran in turn on one shared Mac (arm64).
Every timing names the load of the machine; compare only values of the same run.
The prototype was checked independently four times.
The first three checks found wrong answers or failures; the fourth found no wrong answer, and one false statement about memory.
What follows is the fourth form.

Marks: **[M]** measured on the fourth form, **[M3]** measured on the third, **[M-]** measured on an older form and not repeated, **[C]** calculated or read from the code.
The fourth form differs from the third only in the keys of very large numbers, of times with an offset and of signaling NaNs, in defaults without a key, and in how the cache counts and copies bitmaps.

## Design

### Rows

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

### Keys

One SQL value stands for all Python values that are equal, whatever their type, and SQL order is Python order within one kind of value; only the tag for numbers without a `float` is compared in Python.

| Python value | SQL value |
|---|---|
| a number that equals a signed 64-bit integer, or a `float` below 2^63 | number (SQLite compares integers and reals exactly) |
| a number from 2^63 up that equals an unsigned 64-bit integer or a `float`, infinity | tagged bytes after all other numbers |
| any other number: a `Decimal` such as 0.1, or a whole number such as 2^64 + 1 or -2^63 - 1 | a tag of its own, then sign, exponent, digits |
| `str` | text (UTF-8 order is code point order) |
| naive `datetime`, aware `datetime`, `date` | three tags, then microseconds or days |
| every number in a field declared `Decimal` | tag, sign, exponent, digits; `1.5` and `1.50` are one key |
| NaN, `None` | two tags after everything else; NaN equals nothing |

- A range reads only the interval of its own kind.
- A literal of the third row moves the bound of a range to the next number of the first two.
- A range or an ordering on a field that holds such a number compares in Python, with the literal and the operator as written (the price is under [Read price](#read-price)).

### Changed classes

- **No row holds a default.**
  An old record without a field stays out of that field's rows, and a query adds those records if today's default fits the condition.
  So a changed default needs no rebuild, and a new indexed field needs no scan.
- The signature of a field covers its markers, the key format and whether it is declared `Decimal`.
  Another signature rebuilds that field; a removed marker drops its rows.
- **Duplicates under a new `Unique`:** the object scanned last holds the key, as today.
  The others are kept as extra rows of the same field.
  If the holder is deleted or changes its value, the next one takes the key.

### Build

- `meta.ix_tid` is written in every commit and must equal `next_tid`; otherwise all rows are dropped and built again.
  `FORMAT_VERSION` does not change: 0.10.0 ignores the tables, and its commits leave the stamp behind ([measured](#an-older-version-on-the-same-store)).
- `Store.open` builds missing rows of every class the code knows.
  The owner's `snapshot()` does the same for classes imported since.
- **A class that cannot be built stops nobody else.**
  Whatever goes wrong (values that cannot be indexed, a field without a default, mixed `datetime`, a full disk), its build is rolled back, `index_build_failed` is logged once per open, and the store opens.
  Other classes and all snapshots work; only the use of that class raises.
- A build is a write transaction of its own that touches only index tables and takes no TID.
  It must pass the same ownership checks as a commit [C].

### Reads that cannot wait for a build

- During an async commit the owner reads through a second connection that still sees the last commit.
- A snapshot on another thread, or a query during an async commit, may need rows that are missing.
  It builds them in a private temporary file and asks the owner to build them at its next `snapshot()` or commit.
- **The simple way around all of this is to import the model classes before `Store.open`.**
  Then no reader ever builds.

### One limit for the process

- One cache for all stores and snapshots, least recently used out first.
  It holds bitmaps, up to 8 results of ranges and text searches per field, small key lists, and unique keys.
  A commit updates what it changes in there.
- Each entry is charged an upper bound of the memory its bitmap needs: for loaded, merged and grown bitmaps the need was at most 0.99 of the charge in 104 cases on macOS and Linux [M].
  A bitmap merged from several rows is copied once, which removes the spare room; lists of OIDs that commits grow in place count twice.
- A bitmap that a commit shrinks to less than half its charge must be copied once as well.
  The prototype does not do this yet; the fourth check below has the numbers.
- What the charge cannot know is memory that the allocator keeps after entries were pushed out.
  The fixed 60 MB below cover it.
- The SQLite page cache is 256 KB per connection instead of 2 MB; the views a snapshot keeps count towards the limit; `query_iter()` reads until 1 MB of payload (main uses 8 MiB since #244).

```text
memory limit = base + cache + 1 MB x open stores + 0.5 MB x open snapshots + 60 MB + your own work
```

`base` is the process before a store is opened.
With a cache full of dense bitmaps the process stayed 10 MB or more below this formula, and in a container whose limit was 10 MB tighter than the formula nothing was killed [M].
[Memory](#memory) lists what belongs to your own work.

### Checking

- An internal check compares the rows with the records in both directions; the tests use it.
  The prototype's form compares one sum of hashes per field: 12 s and 3 MB for 1,000,000 objects, against 1.8 s for `verify()` today [M-].
  Earlier drafts made it public as `verify(indexes=True)`, beside a `Store.reindex()`; both are dropped.
- A release that has to repair rows raises the version of the key format, which is part of every signature.
- A CRC failure drops the rows of that class, logs `index_rows_rebuilt` and builds them again; the records stay the truth.

## Changes in behaviour

New API, so the freeze holds: `Store.open(cache=...)` and `aopen(cache=...)` with a `dc.Cache(max_bytes=...)` that stores can share (64 MB for the process without one).
The prototype takes the size from an environment variable; the argument is not built.

Changed without a new name, for the changelog:

- **Speed and file size**, and the checkpoint if it is accepted, as measured below.
  `cache_index` has no effect on SQLite any more, except that `index.cache` is deleted.
- **A class that becomes `Unique` over old duplicates** opens as today, and one log event names the field and the number of duplicates.
  The stricter way, an error at the first use of the class, would break code that works today.
- **A `Decimal` that equals no `float` and no 64-bit integer**, in a field not declared `Decimal`, is stored as today; refusing it would break code that works today.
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
- **A default that no index key can hold**, such as a tuple, raises `TypeError` at the first use of the class, if old records need it.
- **Duplicates under a new `Unique`.**
  Today the key finds nothing after its holder left, until the store is opened again, and a further duplicate can be stored meanwhile.
  New: the next holder is found at once, as on today's snapshots, and the further duplicate raises `UniqueViolationError`.
- **NaN in a `Unique` field.**
  Today a second object with the same NaN object, such as `math.nan`, raises `UniqueViolationError` in the same session, while `float("nan")` is accepted.
  New: both are accepted, because NaN equals nothing.
- **A commit can raise earlier:** `SchemaMismatchError` or `MixedTemporalIndexError`, because the rows of its class must exist.
- **Log events:** `unique_index_has_duplicates`, `index_build_failed` and `index_rows_rebuilt` are new, `index_cache_discarded` ends.
- **Five wrong behaviours of today's engine end**; they are listed under [Defects in today's engine](#defects-in-todays-engine).

Storage protocol, internal but pinned by `test_storage_shape_pinned.py`: `CommitBatch` gets the index changes; backend and read view get the reads of rows; the backend gets the build and the owner's read transaction.

## What the fourth check found

The prototype was not changed after this check; the design was.

| Found [M] | Consequence |
|---|---|
| A new random test that shares no code with the earlier ones: 356,598 answers against main in 116 seeds | 0 different, apart from the NaN case below |
| A cached bitmap that commits shrink keeps its room while its charge drops: 130 KB needed for a charge of 3.7 KB. Through real commits on 300,000 objects, 4.7 MB stayed uncharged | The design asks for one copy when the charge drops by more than half; in a trial nothing stayed uncharged. The memory test needs this case |
| `math.nan` stored twice in a `Unique` field raises today and is accepted by the prototype | Listed under "Changes in behaviour" |
| The decimal trap `FloatOperation` makes a range with a `Decimal` bound raise on a field of whole numbers | To fix in the implementation |
| Insert, 7 fields: median factor 3.0, mean factor 4.9 (2.7 to 7.7), with the later checkpoint 3.4 (2.3 to 5.1) | The ADR says 4 to 5: 4.2 in the six calm rounds below, 4.9 here, 5.4 in a later run |
| 60 SIGKILLs, 12,785 acknowledged objects | none lost |
| No logs were kept for the 32 and 64 MB rows of the memory table, nor for 40 of the 160 kills below | Two of these rows were measured again by the check: 89 MB on macOS and 65 MB on Linux, both with a 32 MB cache |

## What the third check found, and what changed

| Found | Now |
|---|---|
| A whole number that fits neither 64 bits nor a `float`, stored as `Decimal` in a field not declared `Decimal`: below -2^63 the commit failed with an internal error, above 2^64 `== int` found nothing | The key depends only on the value: a 64-bit integer, else the equal `float`, else the bytes of the equal `Decimal` |
| Not found by the check, found while fixing it: a `Decimal` from 2^64 up that **does** equal a `float`, such as `Decimal(10**22)`, had another key than `10**22` and `1e22`, and ranges missed it | The same rule fixes it. The trial fix of the check did not: 467 of 20,520 answers were wrong with it, 0 now |
| The price table had medians only | Means, throughput and the slowest 1 % are below |
| Dense bitmaps seemed to need up to 38 % more than charged | The bitmaps did not, see [Memory](#memory); but two other errors were found there, and the formula was 20 MB too low |
| A signaling NaN was stored, two equal times with different offsets had different keys | A signaling NaN raises `TypeError`, where a range raises `decimal.InvalidOperation` today; such times have one key |
| Found while fixing it: a default that is text UTF-8 cannot hold, or a whole number below -2^63, raised the internal error at the first use of the class | Works as today. A default no key can hold, such as a tuple, raises `TypeError`; today the class works until such an object is stored, and raises `TypeError` after the next open [M] |

## What the second check found, and what changed

| Found | Now |
|---|---|
| Ranges were wrong if a number field held a `Decimal` that no `float` equals and the literal was such a `Decimal` | Fixed: the comparison in Python uses the operator as written. The tests did not store such values in a `SortedIndex` field; now they do, and they fail on the old form |
| A field that became `Unique` over old duplicates made `Store.open` fail | The store opens and answers as today; `unique_index_has_duplicates` is logged |
| Old values that cannot be indexed made `Store.open` fail | The build of that class is rolled back and logged; everything else works |
| The write price was given for the light schema only | Measured for 7 indexed fields, made cheaper for imports, see below |
| "50,000 results" for five code versions counted each result three times | It was about 17,000, and the old total 174,000 instead of 208,000. All these runs were repeated; the table below counts each result once |
| Whether a mixed field raised depended on the cache | It never does now |
| A late class was built twice, once by the snapshot and once by the owner | The owner's `snapshot()` builds it once |

## Same answers as today

Unchanged main answers the same questions on a copy of the same file, with its index rebuilt from the records.

| Check [M] | Result |
|---|---|
| random conditions on every read surface, protected classes with three principals, snapshots, `incoming()`, added fields, files written in turn by both versions (30 seeds) | 55,614 conditions or lookups, 0 different; 13,647 have a range on a number field |
| five code versions on one file: fields added, defaults and factories changed, markers removed and put back (30 seeds) | 50,483, 0 different; 12,165 with such a range |
| the same five versions on the third form, as a control (4 seeds) | 66 different in 4,370, and in two seeds commits failed with the internal error |
| the same history on both engines, five code versions, late classes, discards, held snapshots; the script of the third check with more large numbers (12 seeds) | 19,191 entries, 0 different; the rows equal the records |
| every pair of 135 edge numbers around ±2^53, 2^63, 2^64, 2^70, 2^1024 and 10^22: same key exactly for equal numbers, right order | 18,225 pairs, 0 wrong |
| those numbers stored in fields of every number type and asked with `==`, `in_()`, `get()` and every range, live and on a snapshot, against brute force | 20,520 answers, 0 wrong, like today; the third form had 85 wrong in 5,130, and two of its four commits failed |
| pairs of random keys compared in SQLite and in Python, now with these numbers and with times | 720,246, 0 wrong |
| commits of about 1,300 to 1,400 rows, with numbers and text in one field (6 seeds) [M3] | 2,952, 0 different; the rows equal the records |
| histories over 17 key types (30 seeds) | 27,269 entries, 32 different, all of one kind: today's live index still holds a key that no object has any more, and its own snapshot answers like the prototype |
| questions repeated after each commit, from the cache and with an empty one | 11,398 answers, 0 different |
| kept results against brute force, with commits of 600 objects [M3] | 12,000 checks, 0 wrong; the second form had 114 |
| a field that gets and loses numbers, text and stray `Decimal`s: cache, empty cache, snapshot, brute force | 18,000 answers, 0 different; the second form differed in 1,134 of 6,000 checks [M3] |
| the existing test suite | 4,862 passed, 17 failed, 18 errors, the same 35 names as before; they concern the old sidecar, the old in-memory layout, the pinned protocol and the count of prior reads |

The random conditions store and ask for `Decimal`s that no `float` equals, and for whole numbers beyond 64 bits with and without an equal `float`, in `SortedIndex` fields declared `float`, `int`, `int | float` and `Decimal`.
`index_bitmaps()` names such a key as `int` where today it is the `Decimal`; the two are equal.

**Classes that cannot be built** [M3], the first point repeated with 15 stores and the second in full on the fourth form:

- 60 random stores with duplicates under a new `Unique`, from two older shapes of the class: the same `get()`, `==`, `in_()`, text searches and snapshots as today, at the first open and after each of 8 changes with a restart.
  Main ran the same changes on its own copy and rejected the same commits.
  Conditions on `None` were left out, because today's answer is wrong there (below).
- Old `dict` values, naive and aware `datetime`s, and a file that may not grow: the store opened, other classes, snapshots on two threads and commits worked, and the class itself raised as today.
  With the file limit it raised `OperationalError`, where today works because nothing is written; after the limit was gone it worked.
- Such a class is scanned again at each open, because the values may have changed [C].

**Crashes and threads** [M]:

- 160 SIGKILLs: 40 each before COMMIT, after COMMIT, in a build and at random moments; 40 of the 160 with a checkpoint every 4,000 pages, another 40 with the large numbers.
  No acknowledged object of 28,088 was lost, and the rows equalled the records every time.
- 30 more at random moments, 5 of them during the open or its build, then compared with main on a copy: no difference, none of 151 acknowledged commits lost.
- 8 threads took 3,356 snapshots during 685 commits; none was torn [M3].
- Reads during async commits, two of them failing, saw no uncommitted value [M3].

## An older version on the same store

The released 0.10.0, main (b83b740) and the prototype opened one store in turn; a control store went through the same steps with main only [M], load 4 to 9.
The store had 4 indexed fields.

| Step | 100,000 objects | 1,000,000 objects |
|---|---|---|
| first open with the prototype, builds the rows | 0.72 s | 6.2 s |
| open with the prototype after its own commits | 15 ms | not run |
| 0.10.0 opens and only reads, then the prototype opens | 16 ms, rows still valid | 17 ms, rows still valid |
| 0.10.0 or main commits, then the prototype opens | 0.63 and 0.64 s, rows rebuilt | not run |
| index tables dropped by hand, then the prototype opens | 0.62 s, rows rebuilt | not run |
| first range in 0.10.0 or main after commits of the prototype | 0.34 to 0.35 s, its own index in memory | not run |

- With 100,000 objects, at each of the 11 steps the queries agreed with a scan over the objects and with the control store.
  With 1,000,000 objects (4 steps, nothing written after the first) the answers and the records stayed the same at each step.
- With 100,000 objects, after each step all tables except the index tables, and all meta values except `ix_tid`, were equal to those of the control store, and the format version stayed 2.
  So the prototype writes the same records as main.
- After each step of the prototype the rows equalled the records.
- **The exception:** the prototype stored a number and a text in one `SortedIndex` field.
  0.10.0 and main then raised `MixedTemporalIndexError` for every read of that class, also for `get()`.
  They do the same after main itself stored such a mix, as soon as they have to build the index again; until then 0.10.0 answers from `index.cache`, and only its snapshots raise.
  The prototype opened that store and worked, and so does main since #244.
  Dates beside text, and `date` beside `datetime`, behave the same.
- Two versions cannot hold a store at the same time: 0.10.0, main and the prototype refused each other with `StoreLockedError` in all six orders.

**A second, independent run** [M], load 3 to 6, also with main after #244:

- 24 random histories of 9 steps, over 8 indexed fields with `None`, NaN, `Decimal`, numbers beyond 64 bits and times with offsets.
  Each step ran on a control store with a released or main version only.
  In all 216 steps the records, and in 215 the answers, were equal.
  The one difference is a fault of 0.10.0 with NaN in its own `index.cache`; it also happens without the prototype.
- 1,000,000 objects, 7 indexed fields: first build 11.6 s, open with valid rows 16 to 17 ms, rebuild after one commit by 0.10.0 12.1 s.
  First `get()` after a kill: 7.3 s and a process of 1,350 MB on main, below 1 ms and 40 MB on the prototype.
- Three rounds of 3,000 inserts: mean 128 µs on main (one round 1,068) against 676 to 717 µs; with 4,000 pages 441 to 548 µs.
  The slowest 1 % started at 0.2 to 0.3, 15 and 1.1 to 1.5 ms.
- `==` on a value that 143,000 objects share took 0.02 ms on main and 8 ms at the first use on the prototype, then 0.03 ms; with 2,000 objects 0.006 and 0.5 ms.
- **Damage by hand:** without all index tables, without `ix_fields` or with a wrong stamp, the rows were rebuilt.
  Without only `ix_post` or only `ix_unique`, the prototype did not open the store (`OperationalError`); to fix in the implementation.
  Rows deleted while the stamp stayed gave wrong answers without an error, and a checksum per row would not notice that either.

## Defects in today's engine

Each can be fixed without the ADR; four are fixed on main by #244, after the prototype was built.
The fifth, duplicates found as `None`, still happens there [M].
Since #244 a field that mixes numbers and text behaves as the design wants: the commit succeeds, and only a range or an ordering on that field raises [M].

- **Changed default:** after the default of an added indexed field changed in the code, the sidecar still answers with the old one: `count(grade == "A")` gave 6 while the loaded objects said `"B"`.
- **Uncommitted reads:** while an `AsyncStore` commit runs, `pluck()` returns values that are not committed, and keeps doing so until a failed write is rolled back.
- **Leftover keys:** the live index keeps keys that no object has any more, so a range of the wrong type or an `order_by` over a removed `Decimal` NaN raises there and not on a snapshot.
- **Mixed commit:** a commit that puts text beside numbers into a `SortedIndex` field raises `TypeError` after it is durable, so the caller believes it failed.
- **Duplicates as `None`:** if old records share a value of a field that is now `Unique`, `field == None` also returns the objects that do not hold the key.
  Objects `a`, `a`, `b`, `None` gave the first and the last one.

## Write price

Class with 7 indexed fields (one `Unique`, four `Index`, two `SortedIndex`), 1,000,000 objects, file in the operating system's cache.

**Six rounds on a calm machine**, load 6 to 13, each run on its own copy of the file [M].
Each kind of commit ran in a block of 2,500 that pays for its own checkpoints.
Each cell: median time over the rounds (smallest to largest).

| | Today | Index rows | Index rows, checkpoint every 4,000 pages |
|---|---|---|---|
| insert, median | 88 µs (87 to 118) | 259 µs (243 to 318) | 258 µs (245 to 318) |
| **insert, mean** | 138 µs (134 to 249) | **593 µs (554 to 847)** | **420 µs (398 to 574)** |
| insert, CPU | 99 µs (97 to 129) | 341 µs (320 to 446) | 314 µs (299 to 388) |
| update of one indexed field, median | 110 µs (102 to 177) | 160 µs (156 to 201) | 161 µs (152 to 270) |
| the same, mean | 196 µs (184 to 399) | 325 µs (312 to 456) | 255 µs (243 to 465) |
| update of a field without an index, median | 101 µs (97 to 148) | 128 µs (121 to 165) | 130 µs (126 to 170) |
| the same, mean | 187 µs (174 to 338) | 218 µs (205 to 309) | 188 µs (179 to 245) |
| import, the commit alone, per object | 17 µs (17 to 19) | 60 µs (57 to 69) | 59 µs (57 to 76) |
| commit, new snapshot, one count | 9.2 s (9.1 to 10.7) | 2.1 ms (2.0 to 2.3) | 2.1 ms (1.8 to 3.4) |

- Per round, an insert took 2.1 to 3.7 times as long at the median (middle 3.0) and 2.3 to 6.1 times at the mean (middle 4.2); with 4,000 pages the mean took 2.3 to 3.5 times (middle 3.0).
- An update of an indexed field took 0.9 to 1.9 times, one without an index 0.8 to 1.7 times.
  The third check measured 1.7 to 1.9 and 1.4 to 1.9, and 3.2 to 4.1 for an indexed field when the file was not cached; an insert then took 5.3 to 5.9 times.

**Sustained single inserts** [M]: 6,000 per run, each run on its own copy, six rounds at load 14 to 20.
Two more rounds at load 24 are left out; there today's own mean jumped between 450 and 1,200 µs.
Each cell: median (smallest to largest).

| | Today | Index rows | 4,000 pages | 16,000 pages |
|---|---|---|---|---|
| inserts per second | 6,030 (3,550 to 6,880) | 1,330 (810 to 1,570) | 1,700 (840 to 2,270) | 2,100 (1,070 to 2,720) |
| slowest 1 % start at | 0.4 ms (0.3 to 2.2) | 22 ms (18 to 27) | 2.1 ms (1.2 to 5.4) | 1.4 ms (1.0 to 3.3) |
| mean of the slowest 1 % | 4.4 ms | 25 ms | 20 ms | 10 ms |
| slowest insert | 13 ms (11 to 20) | 33 ms (26 to 70) | 58 ms (47 to 297) | 89 ms (76 to 214) |
| one checkpoint per | 316 inserts | 66 | 261 | 1,000 |
| WAL file | 4 MB | 4 MB | 17 MB | 66 MB |
| `get` with that WAL in place | 16 µs | 22 µs | 23 µs | 23 µs |
| range over half of a field | 82 ms | 196 ms | 203 ms | 198 ms |
| open after a kill with that WAL | 7 to 14 ms, then 8 to 12 s for the first `get` | 17 to 26 ms | 19 to 37 ms | 20 to 26 ms |

In three Linux container runs, load 3 to 8 as seen there, today made 5,600 and index rows 1,400 to 1,700 inserts per second; the slowest 1 % started at 0.5 to 1.0 and 17 to 20 ms.
Today's third container run is not counted: another job slowed it to a quarter of the other two.

**Is a later checkpoint worth it [M]?**
On one open store the three settings took turns, ten rounds of 3,000 inserts, each block paying for its last checkpoint:

| Mean time of an insert against 1,000 pages | 4,000 pages | 16,000 pages |
|---|---|---|
| macOS, load about 14 | 0.70 (0.37 to 0.98) | 0.55 (0.29 to 0.81) |
| Linux container, load about 7 | 0.88 (0.68 to 1.33), faster in 8 of 10 | 0.78 (0.59 to 1.40), faster in 7 of 10 |

- A bulk import did not change: 92 to 97 µs per object on macOS, 75 to 78 in the container.
- 4,000 pages is the proposal: with index rows a checkpoint then comes after about as many inserts as today, and the WAL stays at 17 MB per open store.
- With `durability="interval"` a power loss can take the commits since the last checkpoint: about 260 inserts with 7 indexed fields, today about 315, but up to four times today's number for a class without indexes [C].
  With `durability="commit"` no finished commit may be lost, whatever this number is; the prototype was not tested with it.
  16,000 pages is faster, but 200 open stores could then hold 13 GB of WAL files [C].
- A long-open snapshot still lets the WAL grow beyond any of these numbers, as today [C].

**Busy machine, third form** [M3], six rounds.
"Before" is the second form.
Each cell: median time / CPU time.

| Round, load | Insert, µs: today | before | now | Import, µs per object: today | before | now |
|---|---|---|---|---|---|---|
| 1, load 11 to 13 | 260 / 241 | 1,080 / 957 | 802 / 705 | 23 / 21 | 112 / 100 | 79 / 69 |
| 2, load 10 to 11 | 224 / 284 | 865 / 1,011 | 1,315 / 1,019 | 100 / 23 | 195 / 108 | 164 / 78 |
| 3, load 11 to 14 | 179 / 230 | 781 / 726 | 757 / 722 | 27 / 22 | 154 / 104 | 125 / 79 |
| 4, load 22 to 24 | 754 / 343 | 1,363 / 939 | 1,581 / 973 | 34 / 23 | 157 / 114 | 124 / 78 |
| 5, load 24 to 25 | 529 / 262 | 1,628 / 994 | 1,678 / 921 | 28 / 22 | 152 / 105 | 110 / 73 |
| 6, load 23 to 24 | 697 / 297 | 1,726 / 1,014 | 1,593 / 924 | 28 / 22 | 142 / 103 | 101 / 71 |

- The import is the commit alone, 5,000 objects each; creating the objects adds about 13 µs.
- In round 2 another job used the disk, so its import times, with a factor of 1.6, do not count.
- The ADR gives the prices of the calm rounds.
  Over both tables an import took 3.4 to 4.6 times as long.
- Pages written to the WAL per insert: today 3.1, before and now 15.7.
  Per imported object: 0.07 against 1.84.
  These counts do not depend on the load.

**Where the time goes** [M3]: in a single insert COMMIT, which writes those pages, takes a third to more than half; merging the rows took about 180 of 1,930 µs and the preparation about 200 µs in a run with timers at load 22.
In an import, COMMIT and the inserts into `ix_post` take about half.

| Tried | Effect | Kept |
|---|---|---|
| one `INSERT ... ON CONFLICT` that merges bitmaps, instead of a `SELECT` per key | import CPU 98 to 104 down to 88 to 90 µs per object | yes |
| rows of a big commit in key order | import CPU to about 75 to 83 | yes |
| new objects go straight to rows; the check for mixed `datetime` asks once per commit | import CPU to 69 to 79 | yes |
| 8 MB page cache during big commits, or 2 MB always | import CPU 0 to 12 % less, single commits unchanged | no |
| checkpoint every 4,000 instead of 1,000 pages | median unchanged, which is why the third form dropped it; the mean is better, see above | proposed |
| OID blocks of 1,024 instead of 4,096 | 13.4 instead of 15.7 pages per insert, time 0.6 to 1.0 times, import unchanged; frequent keys need up to four times the rows | no |

The tables were already `WITHOUT ROWID`, and `sqlite3` already prepares and keeps the statements.

**A log of recent changes** [M3]: plain SQL on a copy of the same file, 6,000 inserts, three rounds at load 12 to 13, without the engine and without reads that look into the log.

| Variant | Median | Mean with merges | Longest merge |
|---|---|---|---|
| rows in each commit | 149 to 160 µs | 683 to 1,069 µs | |
| log, merged every 500 commits | 39 to 41 µs | 421 to 444 µs | 0.2 to 0.3 s |
| log, merged every 2,000 commits | 35 to 43 µs | 259 to 281 µs | 0.3 to 0.4 s |

This is the most it could save; the engine's own work comes on top.
Range, text search, ordering, `get()` and snapshots would all have to combine log and rows, so it is not part of the design.

**Cabinet**, 1,000,000 objects, median, two rounds at load 22 [M3]; the import factor is 1.3 to 1.7:

| Operation | Today | Index rows |
|---|---|---|
| plain update | 509, 502 µs | 659, 449 µs |
| update of an indexed field | 466, 277 µs | 768, 754 µs |
| insert | 509, 279 µs | 688, 677 µs |
| import, 5,000 per commit, per object, with creating it | 13, 26 µs | 22, 33 µs |

At load 5 to 7 an earlier form gave 71 against 96, 63 against 149, 73 against 134 and 12 against 18 µs [M-].

**File size:** 251 against 398 MB [M3] and, with another generator, 224 against 366 MB [M], both 1.6 times, with 7 indexed fields; 1.3 times for the cabinet [M-].

## Read price

`get()` with the file in the operating system's cache, two rounds at load 22 [M3]:

| Case | Today | Index rows |
|---|---|---|
| loading the entity | 16 µs | 21 to 22 µs |
| entity in memory, first call for that key | 1.1 to 1.2 µs | 6.4 to 6.5 µs |
| entity in memory, later calls | 1.0 to 1.1 µs | 1.7 to 1.8 µs |
| missing key | 0.7 to 2.0 µs | 3.4 to 4.1 µs |

At load 6 to 13 six rounds gave 16 to 18 against 21 to 22 µs for loading the entity [M].
**On a file that is not cached** a random `get()` took 241 to 273 µs in eight runs [M], and the third check saw 270 to 330 µs and once 2.6 ms.
Today's first use reads the whole file, so its later reads are always cached, at the price of 8 to 17 s.

The first call reads the row from SQLite; the key is then kept in the cache, until it is pushed out.

Queries on the class with 7 indexed fields, 1,000,000 objects, load 11 to 15 [M3]:

| Query | Today | Index rows, new literal | Same literal again |
|---|---|---|---|
| range, half of a `float` field | 95 ms | **307 ms** | 0.02 ms |
| range, half of a date field, every value distinct | 239 ms | 355 ms | 0.02 ms |
| range, 1 % window of that field | 389 ms | 3.9 ms | 0.01 ms |
| `contains()`, 50,000 keys | 23 ms | 27 ms | 0.01 ms |
| `startswith()`, 50,000 keys | 9.7 ms | 0.11 ms | 0.01 ms |
| `==` | 12 µs | 13 µs | 11 µs |
| first 10 by date | 11 µs | **29 µs** | the same |
| 200 by date after offset 20,000 | 12 ms | **30 ms** | the same |
| one species, all ordered by mass | 168 ms | **793 ms** | the same |
| commit, new snapshot, one range and one `contains()` | 15.6 s | 0.45 s | the same |

- At load 5 to 6 an earlier form took 200 ms for the first and 440 ms for the ordered query, against 77 and 157 ms today [M-].
- After a commit to that field a kept result took 0.04 to 0.08 ms [M3].
- One stray `Decimal` in a field with 100,000 keys: 197 instead of 30 ms per range [M3], 126 instead of 24 on a calmer machine [M].

**Perf gates**, three rounds at load 16 to 19 [M3]: `unique_key_lookup` 53 to 72 today and 87 to 99 now (limit 50); `hydrate_batch` 29 to 32 and 41 to 45 (limit 4).
`commit_tput_small` jumped between 8 and 16 today and between 7 and 89 now (limit 3), so it says nothing here.
Today's engine misses these limits on this machine too.

## Build and late imports

| First use, or open, after the upgrade | Today | Index rows |
|---|---|---|
| 7 indexed fields, 1,000,000 objects | 9 to 17 s, 1.2 to 1.5 GB | 24 to 49 s, 16 s of it CPU, 14 MB [M3] |
| the same, calm machine, load 13 | 8 to 10 s, 1.3 to 1.4 GB | 14 s in two runs, 18 MB [M]; 88 s beside memory tests at load 18 to 37 |
| the same, 300,000 objects | 2.3 s | 4.0 s [M-] |
| cabinet, 1,000,000 objects | 1.2 s (one of its two big classes) | 4.3 s [M-] |

- While it runs, a build needs about three times the disk space of the rows [C].
- The first `incoming()` took 3.4 s more for the cabinet [M-].

**A class with 7 indexed fields and 1,000,000 objects, imported after the open, without rows** [M3], load 7 to 12:

| Step | Today | Before | Now |
|---|---|---|---|
| owner, first snapshot with one count | 11 s, +1.5 GB | 38 s | 49 s and 36 s in two runs, the build |
| owner, next snapshot | 11 s, +1.3 GB | 88 s, the build | below 10 ms |
| another thread, each snapshot before that | 10 to 12 s | not measured | 30 s, +11 MB |
| another thread, afterwards | 11 s | not measured | below 10 ms |

- The disk was shared, so the build times vary; the order of steps does not.
- Rows are missing only at the first open after the upgrade and after a change of markers.
  A class imported late on any other day finds the rows that earlier runs wrote.
- **Importing the classes before `Store.open` avoids the case.**
  A snapshot on another thread cannot write to the store file, so it cannot build for all.

## Memory

| Checked | Formula | Peak |
|---|---|---|
| container: 101 stores, 100 snapshots, cache 32 MB, one store with 1,000,000 objects | 225 MB | 151 MB [M-] |
| container: 21 stores, 20 snapshots, cache 64 MB (half full), the same big store | 137 MB | 80 MB [M-] |
| 60 stores and snapshots, cache 16 MB, growth without `base` | 126 MB | 34 MB, today 248 MB [M-] |

- `base` was 22 MB here and about 40 MB with a web app.
- These three runs used the formula with 20 MB; it now has 60 MB.

**What the cache loads** [M]: 200,000 objects, 2,000 keys in one field, limit 1 MB.

- After the open the cache was emptied; one `==` then loaded exactly one key.
- After all 2,000 keys had been asked for, 570 were left, the last ones used, and the charge had never passed the limit.
- Holding all 200,000 objects in a list took 151 MB more, and the charge of the cache stayed below 1 MB: the limit does not cover them.

**The charge of one bitmap** [M]: 820 bytes, its key, 150 bytes per block of 65,536 OIDs, and per block the smaller of 9,000 bytes and 4 bytes per OID.

- The last check measured 179 KB for bitmaps charged 130 KB.
  The missing 50 KB were the page cache of the 60 snapshot connections, 256 KB each, which the formula counts elsewhere; with those caches filled before, such a bitmap needed 131 KB for a charge of 131 KB.
- Two real errors were found instead.
  A bitmap merged from several rows kept spare room and needed up to 1.36 times its charge; it is now copied once without it, which costs 1 to 36 µs.
  Lists of OIDs that grow with commits needed up to about twice their charge, in a test where all entries grow side by side; they now count twice.
- After that, 104 cases (1 to 500,000 OIDs, dense and scattered, loaded, merged and grown, macOS and Linux) needed at most 0.99 times their charge.
- Shrunk bitmaps were not among them; see the fourth check.

**The whole process with a full cache** [M], 1,000,000 objects with 7 indexed fields, 20 snapshots, peak sampled every 5 ms, growth without `base`.
The load kept the cache full of dense bitmaps, pushed them out with key lists and small entries, and committed 1,500 changed objects per round.

| Machine | Cache | Peak | Formula with 20 MB | with 60 MB |
|---|---|---|---|---|
| macOS, 22 rounds | 32 MB | 87 MB | 63 | 103 |
| macOS, 4 reader threads | 32 MB | 93 MB | 63 | 103 |
| macOS, 14 and 22 rounds | 64 MB | 115 and 116 MB | 95 | 135 |
| macOS, the script of the third check | 64 MB | 119 MB | 95 | 135 |
| Linux container, 11 rounds | 32 MB | 66 MB | 63 | 103 |
| Linux container, limit 112 MB, 4 rounds | 32 MB | 62 MB, not killed | 63 | 103 |
| Linux container, limit 144 MB, 4 reader threads | 64 MB | 99 MB, not killed | 95 | 135 |
| Linux container, 60 snapshots | 256 MB | 278 MB | 307 | 347 |

- So 20 MB was too little on both systems; 60 MB leaves at least 10 MB.
- Most of the excess is memory the allocator keeps after entries were pushed out: the growth rose and fell over the rounds and did not add up, and it did not grow with the cache.
  Linux needed about half of what macOS needed.
- The two limits are `base` (19 MB) plus the formula with 50 MB, so 10 MB tighter than the formula proposed now.
- The two 22-round runs and the 11-round run used the charge before OID lists counted twice; the change only makes the cache hold less.

- Closing a snapshot costs its own entries, not those of the cache: 0.03 ms with 28,000 entries [M-].

**Your own work** is limited by no setting:

- the entities and lists the application holds, and the result of `query()`
- one commit: about 1 KB per small object on top of the objects, plus its payload, plus blobs that are not a `BlobSource`
- `index_bitmaps()`, which returns a whole index
- the bitmaps and OID lists of running queries: up to 8 KB per 65,536 OIDs, or about 40 bytes per listed OID [C]
- each class that several snapshots build for themselves at the same time
- `[fts]`, `[arrow]` and the delta log
- up to three times the byte limit of `query_iter()` per running iterator [M-]

`query_iter()` over 3,000 objects of 100 KB grew by 1 MB, today by 593 MB, at no loss of speed [M-].

## Smaller findings

- **CRC in the rows is needed:** with three flipped bits in a bitmap, 18 of 300 tries gave a different set without any error [M-].
- A `default_factory` that gives another value each time, such as `now()`, still differs from what a loaded object shows; the value is stored nowhere.
- Opening 300,000 old objects with a changed default took 0.03 s instead of 2.5 s for a rebuild [M-].
- `RenamedFrom` and `Glue` stay for fields without an index until `migrate()`.
- **Reading from other processes** is not part of the ADR and should get its own.
  Three processes took 9,900 snapshots of a 1,000,000-object store during 4,900 commits; none was torn [M-].

## Not built or not tested

- Part of the design but not built: snapshot views under the limit, the CRC in the rows, the argument for the cache size, the deletion of `index.cache`, the copy of a shrunk bitmap, and the ownership checks around a build.
- To fix in the implementation: with the decimal trap `FloatOperation` switched on, a range with a `Decimal` bound on a field of whole numbers raises; today it works [M].
- Not tested: power loss, a really full disk (a page limit stood in for it), `durability="commit"`, x86, network volumes, Windows, free-threaded Python, and a build of many gigabytes.
- Followers with a SQLite replica write no rows while they catch up, so every `sync()` rebuilds them [C].
  This must be solved before a release.

## Rejected alternatives in detail

- **Keep the sidecar and load single keys from it:** a commit would still need the last values of every object in memory, or the read that index rows add, and the file is only current after a clean close.
- **Rows in a second SQLite file:** SQLite commits two attached files in WAL mode one by one, so a crash can separate them [C].
- **One cache per store:** 200 stores with 16 MB each could take 3.2 GB [C].
- **Store the defaults and rebuild when they change:** two factories cannot be compared reliably, and rebuilding costs a full scan.
- **A switch between both engines:** two index engines for SQLite to keep and to test [C].
- **Unique keys in SQLite, the rest in memory:** the last values per object stay in memory, and with them the growth.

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

## Tests and guarantees before a release

By [PROVING.md](PROVING.md), with the removal check for each place that enforces it:

| Guarantee | Critical | Checks |
|---|---|---|
| **INV-11** Index rows equal the records after every commit, crash, rebuild and version change | yes | property: random histories, then the internal check of the rows; SIGKILL before and after COMMIT and in a build; commits above and below 1,000 rows; a store file written by 0.10.0 |
| **INV-11b** Every read surface answers like the memory backend | yes | the query oracle, extended by all key types, literals and stored numbers beyond ±2^63, `Decimal`s that no `float` equals in `SortedIndex` fields of every number type, several code versions of one class, and the same question after each commit |
| **INV-11c** A class that cannot be built stops neither the open nor a snapshot nor another class | yes | duplicates, values that cannot be indexed, mixed `datetime`, a full disk; on the live store and on a snapshot |
| **KEY-1** Equal values give equal SQL values whatever their type, order is kept, no internal error leaves the module, and every answer equals brute force | yes | exhaustive over pairs of edge numbers (±2^53, 2^63, 2^64, 2^70, 2^1024, 10^22, each ±1, as `int`, `float` and `Decimal`), stored in fields of every number type and as defaults; property over the rest |
| **ISO-1** An owner read during a commit sees the last commit only, also when that commit fails | yes | a commit held before COMMIT, after COMMIT, and failed |
| **MEM-1** The cache never holds more than its limit, and the charge covers the bitmap | no | fitness by charged bytes; a nightly container run with a full cache of dense bitmaps against the formula |

- INV-10 also needs a check that a writer that lost the store cannot build rows.
- A fitness gate on WAL pages per insert would guard the write price; it is a count, not a time.
- The perf gates need new limits for `unique_key_lookup` and the commit gates, set by the owner.
- The test for the rule "an unwatched commit reads no prior payloads" changes on purpose.

## Order of work

1. Fix the defects in today's engine, and give `query_iter()` its byte limit.
2. The owner's read transaction for `AsyncStore`, which fixes the uncommitted reads.
3. The key format as a pure module, with KEY-1.
4. Tables, build and commit write, with the internal check of the rows; reads still use memory.
5. The cache; the live store reads the rows, and the sidecar goes.
6. Snapshots read the rows, build missing ones in a private file, and count their views towards the limit.
7. Reverse references.
8. `dc.Cache`, the formula and the upgrade in the user docs, the guarantees and the amendments.

Steps 4 to 8 belong in one release: step 4 alone costs commit time and saves nothing.
The index carry-forward of #105 is not needed for SQLite if this is accepted.
