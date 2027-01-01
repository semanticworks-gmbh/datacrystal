# ADR-009: Indexes live as rows in the store file

Status: **Proposed**, 2027-01-01, tested on a prototype; evidence and details are in [SPIKE-index-rows.md](SPIKE-index-rows.md).
Recommendation: accept, if a memory limit is worth slower writes: with 7 indexed fields an insert takes 4 to 5 times as long on average.

## Decision

- Index entries become rows in the same SQLite file, `data.sqlite`, written in the same transaction as the objects.
- Records do not change: no new record format, no wide records, no migration of data.
- The index rows are throw-away: if their stamp does not match the last commit, they are rebuilt from the records.
- A query loads only the index keys it needs into a cache, and the least recently used leave first.
- One number limits that cache for the whole process, 64 MB by default; it does not limit the objects your application holds.
- Version 0.10.0 still opens the store and answers as before, with one exception below.

## Why

Today all indexes live in Python memory and have no limit: about 1.5 GB for 1,000,000 objects with 8 indexed fields.

## What changes for a user

- **First open after the upgrade** builds the rows once and blocks meanwhile: 4 to 50 seconds for 1,000,000 objects, once 88 on a busy disk; later opens take about 20 ms.
- **The cache** will be set with `Store.open(cache=dc.Cache(max_bytes=...))`; nothing else is new in the API.
- **Going back to 0.10.0:** it ignores the index rows and builds its own index in memory, as today.
  If it only reads, the rows stay valid.
  If it writes, the next open with the new version notices that and rebuilds them, which takes as long as the first build: 12 seconds for 1,000,000 objects with 7 indexed fields.
  One exception: if a `SortedIndex` field holds values that have no common order, such as numbers and text, 0.10.0 raises on every read of that class, even `get()`.
  The new version accepts such a commit; 0.10.0 stores it too, but raises `TypeError`.
- **Faster:** narrow ranges, `startswith()`, the first query on a new snapshot, and the start after a crash.
- **Slower:** all writes, a new range that matches much of a field, sorting a large result (up to 5 times), `get()` (22 instead of 17 µs), and `==` on a frequent value that is not in the cache (8 ms instead of 0.02).
- Small changes in edge cases are [listed in the spike](SPIKE-index-rows.md#changes-in-behaviour).

## Price

Measured with 1,000,000 objects and 7 indexed fields; fewer indexed fields cost less.

| Operation | Today | Index rows |
|---|---|---|
| process memory after the first query | 1,350 MB | 40 MB |
| insert, one per commit, mean | 0.14 ms | 0.59 ms |
| the slowest 1 % of inserts take at least | 0.4 ms | 22 ms |
| update of one indexed field, mean | 0.20 ms | 0.33 ms |
| import, 5,000 per commit, per object | 0.02 ms | 0.06 ms |
| new range that matches half of a field | 95 ms | 307 ms |
| new range that matches 1 % | 389 ms | 4 ms |
| first count on a new snapshot after a commit | 9 s | 2 ms |
| open and first `get()` after a crash | 8 to 12 s | 0.03 s |
| file size | 251 MB | 398 MB |

## What stays the same

- Query answers: random comparisons of the last prototype with today's engine found no wrong answer.
- Blobs, full-text search, parquet mirrors, the delta log, the memory backend, and one writer per store.

## Rejected

- **Load single keys from today's `index.cache`:** the file is only current after a clean close.
- **A second SQLite file for the indexes:** a crash can leave the two files at different commits.
- **One cache per store:** the memory then grows with the number of stores.
- **A log of recent changes, merged later:** faster inserts, but every read has to combine two places.

## Decided here

- A field becomes `Unique` while old records share a value: the store opens as today and logs a warning.
- Unusual `Decimal` values and mixed types in one field are stored, not refused.
- No public `reindex()` or index check: a single lost row is not noticed, and a release that fixes such a bug rebuilds all rows once.

## Before a release

- A follower with its own SQLite file would rebuild all rows at every `sync()`; this must be solved first.
- Not built yet: the `cache` argument, checksums in the rows, and the limit for what snapshots keep; power loss is not tested.

## Open decisions (recommendation for both: yes)

1. **Do we accept slower writes for a memory limit?**
2. **Does SQLite copy its write-ahead log into the file every 4,000 pages instead of 1,000?**
   An insert gets 12 % (Linux) to 30 % (macOS) faster on average, and the slowest 1 % take at least 2 instead of 22 ms, for 17 instead of 4 MB of log per open store.
   With the default `durability="interval"`, a power loss can then take up to 4 times as many of the last commits if a class has no index; with 7 indexed fields about as many as today.

If accepted, invariants 4 and 11, ADR-002 and ADR-005 change as [worded in the spike](SPIKE-index-rows.md#amendments).
