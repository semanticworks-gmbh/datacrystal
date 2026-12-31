# SPIKE — Index rows in SQLite: evidence and details for ADR-009

**Status:** measured on a throwaway prototype; the decision is in [ADR-009](ADR-009-index-rows.md) and is pending.
**Date:** 2026-12-31, last run 2027-01-01.
**Method:** the prototype and unchanged main, both on commit b83b740, on one shared Mac (arm64), always run in turn.
Every timing names the load of the machine; compare only values of the same run.
The prototype was checked independently twice.
Each check found errors in it or in its description; what follows is the third form.

Marks: **[M]** measured on the final form, **[M-]** measured on an earlier form and not repeated, **[C]** calculated or read from the code.

## What the last check found, and what changed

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
| random conditions on every read surface, protected classes with three principals, snapshots, `incoming()`, added fields, files written in turn by both versions (25 seeds) | 46,344 conditions or lookups, 0 different; 11,256 have a range on a number field |
| five code versions on one file: fields added, defaults and factories changed, markers removed and put back (25 seeds) | 42,112, 0 different; 10,141 with such a range |
| the same tests on the form before the fix, as a control | 25 different in 3,708 and 6 in 1,688 |
| commits of about 1,300 to 1,400 rows, with numbers and text in one field (6 seeds) | 2,952, 0 different; the rows equal the records |
| histories over 17 key types (30 seeds) | 8,650 entries, 23 different, all of one kind: today's live index still holds a key that no object has any more, and its own snapshot answers like the prototype |
| ranges with stray `Decimal`s against brute force | 1,280 checks, 0 wrong; the old form had 88 |
| questions repeated after each commit, from the cache and with an empty one | 28,492 answers, 0 different |
| kept results against brute force, with commits of 600 objects | 12,000 checks, 0 wrong; the old form had 114 |
| a field that gets and loses numbers, text and stray `Decimal`s: cache, empty cache, snapshot, brute force | 24,000 answers, 0 different; the old form differed in 1,134 of 6,000 checks |
| pairs of keys compared in SQLite and in Python | 360,082, 0 wrong |
| the existing test suite | 4,862 passed, 17 failed, 18 errors, the same 35 names as before; they concern the old sidecar, the old in-memory layout, the pinned protocol and the count of prior reads |

The random conditions store and ask for `Decimal`s that no `float` equals in `SortedIndex` fields declared `float`, `int`, `int | float` and `Decimal`, and around ±2^63 and 2^53.

**Classes that cannot be built** [M]:

- 60 random stores with duplicates under a new `Unique`, from two older shapes of the class: the same `get()`, `==`, `in_()`, text searches and snapshots as today, at the first open and after each of 8 changes with a restart.
  Main ran the same changes on its own copy and rejected the same commits.
  Conditions on `None` were left out, because today's answer is wrong there (below).
- Old `dict` values, naive and aware `datetime`s, and a file that may not grow: the store opened, other classes, snapshots on two threads and commits worked, and the class itself raised as today.
  With the file limit it raised `OperationalError`, where today works because nothing is written; after the limit was gone it worked.
- Such a class is scanned again at each open, because the values may have changed [C].

**Crashes and threads** [M]:

- 160 SIGKILLs: 40 each before COMMIT, after COMMIT, in a build and at random moments.
  No acknowledged object of 11,880 was lost, and the rows equalled the records every time.
- 40 more at random moments, then compared with main on a copy: no difference, none of 14,870 acknowledged objects lost.
- 8 threads took 3,356 snapshots during 685 commits; none was torn.
- Reads during async commits, two of them failing, saw no uncommitted value.
- 0.10.0 and the prototype in turn on one store, 8 steps: the same answers at each change [M-].

## Defects in today's engine

Each can be fixed without the ADR.

- **Changed default:** after the default of an added indexed field changed in the code, the sidecar still answers with the old one: `count(grade == "A")` gave 6 while the loaded objects said `"B"`.
- **Uncommitted reads:** while an `AsyncStore` commit runs, `pluck()` returns values that are not committed, and keeps doing so until a failed write is rolled back.
- **Leftover keys:** the live index keeps keys that no object has any more, so a range of the wrong type or an `order_by` over a removed `Decimal` NaN raises there and not on a snapshot.
- **Mixed commit:** a commit that puts text beside numbers into a `SortedIndex` field raises `TypeError` after it is durable, so the caller believes it failed.
- **Duplicates as `None`:** if old records share a value of a field that is now `Unique`, `field == None` also returns the objects that do not hold the key.
  Objects `a`, `a`, `b`, `None` gave the first and the last one.

## Write price

Class with 7 indexed fields (one `Unique`, four `Index`, two `SortedIndex`), 1,000,000 objects, six rounds [M].
"Before" is the prototype of the last check.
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
- In round 2 another job used the disk; the ADR leaves out its import times, where the factor was 1.6.
- Pages written to the WAL per insert: today 3.1, before and now 15.7.
  Per imported object: 0.07 against 1.84.
  These counts do not depend on the load.

**Where the time goes** [M]: in a single insert COMMIT, which writes those pages, takes a third to more than half; merging the rows took about 180 of 1,930 µs and the preparation about 200 µs in a run with timers at load 22.
In an import, COMMIT and the inserts into `ix_post` take about half.

| Tried | Effect | Kept |
|---|---|---|
| one `INSERT ... ON CONFLICT` that merges bitmaps, instead of a `SELECT` per key | import CPU 98 to 104 down to 88 to 90 µs per object | yes |
| rows of a big commit in key order | import CPU to about 75 to 83 | yes |
| new objects go straight to rows; the check for mixed `datetime` asks once per commit | import CPU to 69 to 79 | yes |
| 8 MB page cache during big commits, or 2 MB always | import CPU 0 to 12 % less, single commits unchanged | no |
| checkpoint every 4,000 instead of 1,000 pages | no clear effect | no |
| OID blocks of 1,024 instead of 4,096 | 13.4 instead of 15.7 pages per insert, time 0.6 to 1.0 times, import unchanged; frequent keys need up to four times the rows | no |

The tables were already `WITHOUT ROWID`, and `sqlite3` already prepares and keeps the statements.

**A log of recent changes** [M]: plain SQL on a copy of the same file, 6,000 inserts, three rounds at load 12 to 13, without the engine and without reads that look into the log.

| Variant | Median | Mean with merges | Longest merge |
|---|---|---|---|
| rows in each commit | 149 to 160 µs | 683 to 1,069 µs | |
| log, merged every 500 commits | 39 to 41 µs | 421 to 444 µs | 0.2 to 0.3 s |
| log, merged every 2,000 commits | 35 to 43 µs | 259 to 281 µs | 0.3 to 0.4 s |

This is the most it could save; the engine's own work comes on top.
Range, text search, ordering, `get()` and snapshots would all have to combine log and rows.

**Cabinet**, 1,000,000 objects, median, two rounds at load 22 [M]:

| Operation | Today | Index rows |
|---|---|---|
| plain update | 509, 502 µs | 659, 449 µs |
| update of an indexed field | 466, 277 µs | 768, 754 µs |
| insert | 509, 279 µs | 688, 677 µs |
| import, 5,000 per commit, per object, with creating it | 13, 26 µs | 22, 33 µs |

At load 5 to 7 an earlier form gave 71 against 96, 63 against 149, 73 against 134 and 12 against 18 µs [M-].

**File size:** 251 against 398 MB with 7 indexed fields [M]; 1.3 times for the cabinet [M-].

## Read price

`get()`, two rounds at load 22 [M]:

| Case | Today | Index rows |
|---|---|---|
| loading the entity | 16 µs | 21 to 22 µs |
| entity in memory, first call for that key | 1.1 to 1.2 µs | 6.4 to 6.5 µs |
| entity in memory, later calls | 1.0 to 1.1 µs | 1.7 to 1.8 µs |
| missing key | 0.7 to 2.0 µs | 3.4 to 4.1 µs |

The first call reads the row from SQLite; the key is then kept in the cache, until it is pushed out.

Queries on the class with 7 indexed fields, 1,000,000 objects, load 11 to 15 [M]:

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
- After a commit to that field a kept result took 0.04 to 0.08 ms [M].
- One stray `Decimal` in a field with 100,000 keys: 197 instead of 30 ms per range [M].

**Perf gates**, three rounds at load 16 to 19 [M]: `unique_key_lookup` 53 to 72 today and 87 to 99 now (limit 50); `hydrate_batch` 29 to 32 and 41 to 45 (limit 4).
`commit_tput_small` jumped between 8 and 16 today and between 7 and 89 now (limit 3), so it says nothing here.
Today's engine misses these limits on this machine too.

## Build and late imports

| First use, or open, after the upgrade | Today | Index rows |
|---|---|---|
| 7 indexed fields, 1,000,000 objects | 9 to 17 s, 1.2 to 1.5 GB | 24 to 49 s, 16 s of it CPU, 14 MB [M] |
| the same, 300,000 objects | 2.3 s | 4.0 s [M-] |
| cabinet, 1,000,000 objects | 1.2 s (one of its two big classes) | 4.3 s [M-] |

- While it runs, a build needs about three times the disk space of the rows [C].
- The first `incoming()` took 3.4 s more for the cabinet [M-].

**A class with 7 indexed fields and 1,000,000 objects, imported after the open, without rows** [M], load 7 to 12:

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
- **Charge:** 820 bytes per bitmap plus its key plus an upper bound from the number of OIDs and blocks, taken again when a commit changes it.
  A bitmap of 100,000 OIDs was charged 134 and needed 129 KB [M].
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
- `verify(indexes=True)` compares one sum of hashes per field: 12 s and 3 MB for 1,000,000 objects, against 1.8 s for `verify()` today [M-].
- `RenamedFrom` and `Glue` stay for fields without an index until `migrate()`.
- **Reading from other processes** is not part of the ADR and should get its own.
  Three processes took 9,900 snapshots of a 1,000,000-object store during 4,900 commits; none was torn [M-].

## Tests and guarantees before a release

By [PROVING.md](PROVING.md), with the removal check for each place that enforces it:

| Guarantee | Critical | Checks |
|---|---|---|
| **INV-11** Index rows equal the records after every commit, crash, rebuild and version change | yes | property: random histories, then `verify(indexes=True)`; SIGKILL before and after COMMIT and in a build; commits above and below 1,000 rows; a store file written by 0.10.0 |
| **INV-11b** Every read surface answers like the memory backend | yes | the query oracle, extended by all key types, literals beyond ±2^63, `Decimal`s that no `float` equals in `SortedIndex` fields of every number type, several code versions of one class, and the same question after each commit |
| **INV-11c** A class that cannot be built stops neither the open nor a snapshot nor another class | yes | duplicates, values that cannot be indexed, mixed `datetime`, a full disk; on the live store and on a snapshot |
| **KEY-1** Equal keys give equal SQL values, order is kept, and a range with a literal that has no key equals brute force | yes | exhaustive over a list of edge values, property over the rest |
| **ISO-1** An owner read during a commit sees the last commit only, also when that commit fails | yes | a commit held before COMMIT, after COMMIT, and failed |
| **MEM-1** The cache never holds more than its limit | no | fitness by charged bytes; a nightly container run against the formula |

- INV-10 also needs a check that a writer that lost the store cannot build rows.
- A fitness gate on WAL pages per insert would guard the write price; it is a count, not a time.
- The perf gates need new limits for `unique_key_lookup` and the commit gates, set by the owner.
- The test for the rule "an unwatched commit reads no prior payloads" changes on purpose.

## Order of work

1. Fix the defects in today's engine, and give `query_iter()` its byte limit.
2. The owner's read transaction for `AsyncStore`, which fixes the uncommitted reads.
3. The key format as a pure module, with KEY-1.
4. Tables, build and commit write, with `verify(indexes=True)`; reads still use memory.
5. The cache; the live store reads the rows, and the sidecar goes.
6. Snapshots read the rows, build missing ones in a private file, and count their views towards the limit.
7. Reverse references.
8. `dc.Cache`, `reindex()`, the formula and the upgrade in the user docs, the guarantees and the amendments.

Steps 4 to 8 belong in one release: step 4 alone costs commit time and saves nothing.
The index carry-forward of #105 is not needed for SQLite if this is accepted.
