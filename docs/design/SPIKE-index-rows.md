# SPIKE — Index rows in SQLite: evidence and details for ADR-009

**Status:** measured on a throwaway prototype; the decision is in [ADR-009](ADR-009-index-rows.md) and is pending.
**Date:** 2026-12-31, last run 2027-01-01.
**Method:** the prototype and unchanged main, both on commit b83b740, on one shared Mac (arm64), always run in turn.
Every timing names the load of the machine; compare only values of the same run.
The prototype was checked independently four times.
The first three checks found wrong answers or failures; the fourth found no wrong answer, and one false statement about memory.
What follows is the fourth form.

Marks: **[M]** measured on the fourth form, **[M3]** measured on the third, **[M-]** measured on an older form and not repeated, **[C]** calculated or read from the code.
The fourth form differs from the third only in the keys of very large numbers, of times with an offset and of signaling NaNs, in defaults without a key, and in how the cache counts and copies bitmaps.

## What the fourth check found

The prototype was not changed after this check; the ADR was.

| Found [M] | Consequence |
|---|---|
| A new random test that shares no code with the earlier ones: 356,598 answers against main in 116 seeds | 0 different, apart from the NaN case below |
| A cached bitmap that commits shrink keeps its room while its charge drops: 130 KB needed for a charge of 3.7 KB. Through real commits on 300,000 objects, 4.7 MB stayed uncharged | The ADR asks for one copy when the charge drops by more than half; in a trial nothing stayed uncharged. The memory test needs this case |
| `math.nan` stored twice in a `Unique` field raises today and is accepted by the prototype | Listed under "Changes in behaviour" |
| The decimal trap `FloatOperation` makes a range with a `Decimal` bound raise on a field of whole numbers | To fix in the implementation |
| Insert, 7 fields: median factor 3.0, mean factor 4.9 (2.7 to 7.7), with the later checkpoint 3.4 (2.3 to 5.1) | The ADR now says 4 to 5, and 3 to 3.5 |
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
- In round 2 another job used the disk; the ADR leaves out its import times, where the factor was 1.6.
- The ADR gives the insert prices of the calm rounds and the widest range of both tables for the import.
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
Range, text search, ordering, `get()` and snapshots would all have to combine log and rows.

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
- `verify(indexes=True)` compares one sum of hashes per field: 12 s and 3 MB for 1,000,000 objects, against 1.8 s for `verify()` today [M-].
- `RenamedFrom` and `Glue` stay for fields without an index until `migrate()`.
- **Reading from other processes** is not part of the ADR and should get its own.
  Three processes took 9,900 snapshots of a 1,000,000-object store during 4,900 commits; none was torn [M-].

## Tests and guarantees before a release

By [PROVING.md](PROVING.md), with the removal check for each place that enforces it:

| Guarantee | Critical | Checks |
|---|---|---|
| **INV-11** Index rows equal the records after every commit, crash, rebuild and version change | yes | property: random histories, then `verify(indexes=True)`; SIGKILL before and after COMMIT and in a build; commits above and below 1,000 rows; a store file written by 0.10.0 |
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
4. Tables, build and commit write, with `verify(indexes=True)`; reads still use memory.
5. The cache; the live store reads the rows, and the sidecar goes.
6. Snapshots read the rows, build missing ones in a private file, and count their views towards the limit.
7. Reverse references.
8. `dc.Cache`, `reindex()`, the formula and the upgrade in the user docs, the guarantees and the amendments.

Steps 4 to 8 belong in one release: step 4 alone costs commit time and saves nothing.
The index carry-forward of #105 is not needed for SQLite if this is accepted.
