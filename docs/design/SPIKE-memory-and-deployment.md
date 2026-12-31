# SPIKE — A memory ceiling per store, and many tenants on Kubernetes

**Status:** measured, verdict below · **decisions pending (Sven)** · nothing here is built or scheduled.
**Date:** 2026-12-31.
**Method:** two throwaway spikes in Linux containers with hard memory limits (arm64, Docker on one Mac), then an independent checker who reran the deciding parts; the corrected numbers are the ones below.
"Memory" means anonymous memory, the part that gets a container killed; the page cache is reclaimed.
It follows [SPIKE-scale-out.md](SPIKE-scale-out.md).

## The question

Does a full store run out of memory, and what is the simplest deployment in which many tenants run correctly and capacity grows by one number?

## Verdict

- **Yes, memory grows without a limit today**, with the number of objects and distinct index keys, not with the bytes on disk.
- **Index rows in the store's own SQLite file fix it.**
  They are written in the commit transaction and read through a bitmap cache with a byte limit.
  A store then stays at about 20 to 60 MB.
- **One writer process per pod, n pods, every tenant store owned by one pod through an explicit list.**
  This avoids several writers per store instead of solving them.
  Workers inside a pod and forwarding between them do not pay.

## Memory

| Store | Today | Index rows in SQLite |
|---|---|---|
| 1,000,000 objects, cabinet schema | 382 MB, 883 MB peak at close | 19 to 25 MB |
| 1,000,000 objects, 8 indexed fields | about 1.5 GB | about 25 MB, 91 MB in the process that first built the rows |
| the same with 3.9 GB of payload | about 1.5 GB | 40 to 46 MB, 81 MB peak |
| 6,200,000 objects, cabinet schema | 2.5 GB | 22 to 57 MB, 69 MB peak |
| web pod with 203 stores, three of them big | 1.7 GB | 111 MB |
| import of 4,000 documents of 3 MB as blobs with 2,000,000 records of 8 indexed fields | 2.9 GB, killed at a 4 GB limit by the first snapshot or the close after it | 43 MB peak, in a 256 MB container |

- Most of today's memory is a copy of the last indexed values per object, the reference maps, and one bitmap per distinct key; the bitmaps that make queries fast are only 1 to 8 MB.
- A pod whose limit is too small is killed again and again until the limit is raised; no acknowledged commit was lost.

The price, at 1,000,000 objects:

| Operation | Factor against today |
|---|---|
| single get | 1.3 |
| indexed count, posting in the cache | 1.0 |
| load 1,000 rows | 1.07 |
| range count over half of 45,000 distinct values | 2.9 |
| commit: plain update | 1.35 |
| commit: insert, or update of an indexed field | 1.8, less than 0.1 ms more |
| that import, one commit per document with 500 records | 2.1 (603 s against 283 s) |
| file size | 1.2 to 1.6 |

It also makes the first count on a new snapshot take 1 ms instead of 1.7 s, so it would replace most of the index carry-forward built for #105.

### Open before it can ship

- An ADR: index rows inside the commit transaction change invariant 11 and [ADR-005](ADR-005-index-cache.md), and a commit reads the previous record of each changed object.
- With `AsyncStore` the prototype showed uncommitted objects to `count()` while a commit was running; it needs a read connection of its own.
- `Decimal` keys, schema evolution, protected classes and followers.
- Building the rows of an existing store took seconds to a minute and blocked it.

### Not bounded by any setting

Results the application holds, one very large commit, long-lived snapshots, full-text search.
`query_iter()` reads 8,192 rows at a time whatever their size, which alone killed a 256 MB container; a limit in bytes fixes that and needs no ADR.

## Deployment

- **StatefulSet** with `replicas: shards`, one volume per pod (`ReadWriteOncePod`), one uvicorn worker, memory request equal to limit.
- **Tenant list** (`tenant: shard`) in the values file; the chart makes one route per tenant and one service per shard.
- **Growing:** raise `shards`; new tenants go to the new pod, existing ones stay until an operator moves them.
- **Big tenants** can get the same chart with one shard of their own.
- **Health:** readiness means the process is up, and a liveness probe kills a hung process, because a hung writer keeps its stores.

| Measured | Result |
|---|---|
| Killed with SIGKILL, writes back | 0.5 to 7 s with the kernel lock, 18 s with the heartbeat lease |
| Acknowledged writes lost in 27 kills | 0 |
| Update of a pod | about 1.3 s without writes, plus scheduling and volume time |
| Moving a store to another pod | 6 to 7 s per GB, writes of that tenant blocked |
| Tenants moved from 2 to 3 shards | none with a list, 38 % with rendezvous hashing |
| Forwarding between workers in a pod | 13 to 19 % fewer requests, no memory saved |

### Rejected

- **A pod per tenant for everyone:** about 48 MB per idle tenant, and one volume each meets the limit of volumes per node.
- **A memory budget by a fixed number of bytes per object with today's engine:** it held for the cabinet schema, but index-heavy stores got the pod killed at 512 MB and at 1 GB.
- **Object storage instead of a volume:** asynchronous replication can lose acknowledged writes; it stays useful as a backup.
- **Cheaper in-memory structures:** 35 to 60 % less memory, still growing with the store.
- **Full SQL side tables without bitmaps:** the same memory, but counts about 84 times slower.

## Decisions for the owner

1. May index rows be written inside the commit transaction?
2. Is about 1.8 times the cost of an indexed update or insert acceptable?
3. Is a short write outage per pod acceptable, on an update and when a node fails?
4. Is the index carry-forward for #105 still wanted, if the index rows replace it?

## Limits

- No real cluster, no network volumes, no x86, no power loss; the longest pod run was 120 s.
- The two designs were tested together, but the prototype was not tested with the kernel lock branch.
