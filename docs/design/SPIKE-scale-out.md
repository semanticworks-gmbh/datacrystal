# SPIKE — More than one uvicorn worker, faster reads, another storage engine

**Status:** measured, verdict below · **decision pending (Sven)** · nothing here is built or scheduled.
**Date:** 2026-12-30.
**Method:** six throwaway spikes on one Mac (6 fast cores, Python 3.14, mostly 100,000 specimens), then two independent checkers who tried to refute the results; the corrected numbers are the ones below.
The spike code is not kept; this page is the record.

## The question

One process owns a store, so `uvicorn --workers N` does not work.
Can that limit be lifted, does it make reads or writes faster, and does it make datacrystal simpler?

## Verdict

- **Keep one writer and SQLite.**
  No design made one store write faster by adding processes, and none made datacrystal simpler.
- **The first bottleneck is not the worker count.**
  Every commit makes the next snapshot query rebuild its whole index: about 240 ms at 100,000 specimens and 2.8 s at 1,000,000.
  With 5 commits per second the documented `read_snapshot` web pattern falls from about 3,300 to about 30 indexed queries per second.
- **Fix that first (#105), with one worker.**
  Carrying the index forward by the commit delta took 0.7 to 2.5 ms and brought the same routes back to about 2,400 queries per second.
  Read workers would need it anyway.
- **Read workers are feasible later:** one writer process plus N readers gave about 3 times the reads with 4 workers.
  They fit [SCALING.md](SCALING.md) Tier 1 and need an ADR, not a change to the *Never* list.

## Ideas compared

| Idea | Result | Verdict |
|---|---|---|
| Read workers: N reader processes that follow one writer process | Reads 2.9 to 3.4x with 4 workers, 2.0 to 2.7x for loading 1,000 rows; about 200 MB per worker | Feasible, on the shelf until a service is limited by read CPU |
| Optimistic transactions: several writers, the loser retries | Correct (0 anomalies), but 4 writers reach 0.75x of one writer; faster only when a transaction itself burns CPU (about 3x at 1 ms) | No |
| SQL side tables instead of in-memory indexes | 32 MB instead of 521 MB at 1,000,000 objects; several writers work, at 0.46x of today's write speed; pure counts about 100 times slower | Only if memory is the real limit; several writers are on the *Never* list |
| Free-threaded Python (#169) | Today's engine does not scale; a patched one reached 3.6 to 4.1x on 3.15t with 6 threads; over HTTP the event loop limits small queries | Later, on 3.15t with `pyroaring>=1.2.0` |
| One store per actor or tenant | 2.3 to 2.4x the writes with 4 workers, 1.17x for one hot store; no transactions, references or unique keys across stores | A recipe for tenant data, not an engine feature |
| Dapr | Same model, plus a sidecar per app, a placement service and its own state store | No |
| LMDB (mmap) or an own append-only log | Free storage would give 1.4 to 1.5x on most reads and 2.3x on single gets; at equal safety LMDB commits are about 40 times slower by default; it does not lift the worker limit | No |
| Rattle as the backend | Research preview, x86-64 Linux only; code that Python calls is built without proofs, and its contracts do not cover what reaches the disk | No |

## Defects found in today's code

- **Durability on macOS:** `durability="interval"` promises that a power loss never corrupts the file, but SQLite then uses plain `fsync` at checkpoints, and Apple documents that the drive may reorder those writes.
  In a simulation 8 % of the power-loss states were damaged at the default checkpoint size, and none with `PRAGMA checkpoint_fullfsync=ON`; the mean small commit went from 0.055 to 0.090 ms.
  This is a harsh model, not a failure rate, and no real power cut was tested.
- **Lease takeover race:** when several processes find the same dead lock at once, two can both win, because `LeaseLock.acquire` reads the file and then removes it by path.
  Eight processes started in step did so in about half of 300 rounds; a kernel lock (`flock`) never did.
  The commit check on the persisted TID stops lost writes, but not two live owners.
- **`== None` on a field that is only `Unique`** finds nothing, although a record matches.
- **A condition that compares a `Lazy` field with an entity** gives 0 results from `query()` and 1 from `count()`.

## Proposed order

1. Carry the snapshot index forward (#105).
   Open work: a cheaper copy of the key map (an insert cost 13 ms and a delete 60 ms at 1,000,000 specimens), pruning of old deltas, and tests for protected classes, `incoming()` and schema changes.
2. Fix the defects above; replacing the heartbeat lease with `flock` would also remove code.
   Its price: a paused owner blocks the store until it resumes or is killed, and a forked child keeps the lock.
3. Group commit, where waiting requests share one commit, if services have many concurrent writers.
   At `durability="commit"` it gave 1.8x with 4 waiting clients and about 30x with 64, but one client got slower.
   Open work: one rejected request must not take its batch down, which the prototype did.
4. Then choose by the real limit: read workers for CPU, SQL side tables for memory.
   Repeat the key numbers on the Linux server that would run it.

## Limits

- One shared Mac, no Linux; factors above about 4x are capped by its cores.
- The kill tests used SIGKILL, not power loss, except for the simulation above.
- Compare factors within one row only; the spikes used different loads.
