# ADR-001: Concurrency contract — owner-thread/loop confinement (Option D)

Date: 2026-06-10
Status: **Accepted**

## Context

The stress test ([STRESS-TEST.md](STRESS-TEST.md)) identified five races any contract must answer:
(a) commit-time serialization racing mutator threads → persisted cross-object states that never
existed in memory; (b) the dirty-tracking hook-flip window → permanently lost updates; (c) the
LazyReferenceManager daemon demoting objects while app threads read → use-after-clear even in
"single-threaded" apps; (d) the single shared identity map forecloses ZODB-style session copies
(one-way door); (e) the async facade + concurrent requests against a shared graph.

Four options were developed in full and judged ([CONCURRENCY-OPTIONS.md](CONCURRENCY-OPTIONS.md)):
A — unsynchronized core + locking helpers (EclipseStore-literal); B — shared graph + commit write
barrier with `db.mutate()` scopes; C — session-scoped views with optimistic concurrency
(ZODB-style); D — owner-thread/loop confinement (Realm/sqlite3/JS model).

## Decision

**Option D.** The store binds to one owner thread (or event loop, via `aopen()`) at open. All
live-graph access — reads, writes, `Lazy.get()`, queries, `store()`, `commit()` — happens on the
owner. Foreign threads get `WrongThreadError` at API boundaries and interact via
`store.submit(fn)` (command → Future; returning a live entity raises `EntityEscapeError`) and
`store.snapshot()` (immutable watermark views, safe from any thread). Races (a), (b), (c), (e)
are closed by construction; D is also the only option with net-negative complexity (the
per-object demotion-lock protocol becomes unnecessary) and the only one that rescues class-swap
ghosts on both GIL and free-threaded builds.

Two riders (principled hybrid — the layers are orthogonal):

1. **From B:** the FastAPI/strawberry integration ships `async with store.transaction()`
   (an asyncio.Lock) by default — confinement gives memory safety, not request isolation;
   cross-await interleaving is answered by scopes.
2. **From C:** the snapshot/watermark read path is promoted into v0.1 (Realm's frozen-objects
   lesson: the pressure valve cannot be a retrofit).

### Bound sub-decisions (the "decide now" set)

1. **Binding semantics**: owner = the opening thread; `aopen()` binds the loop. Error taxonomy:
   `WrongThreadError`, `EntityEscapeError`. Production guards only at API boundaries (~35 ns);
   `debug=True` keeps hooks permanently armed and checks ghosts' `__getattribute__`.
2. **Three-phase commit**: P1 on-owner, await-free capture + msgspec encode; P2 off-loop I/O on
   bytes only; P3 on-owner flip-only-the-captured-set + hook re-arm + watermark bump. Writes
   racing P2 re-dirty and land in the next commit. The buffer-until-commit storer is built in
   this shape from its first version.
3. **Daemon principle**: the LazyReferenceManager NEVER touches the live graph from a foreign
   thread — loop task in async mode, sentinel-posts + owner-side piggyback in sync mode.
   (Required under every option; race (c) bites even single-threaded apps.)
4. **Snapshots in v0.1**: minimal immutable views (frozen-DTO record reads + frozen roaring
   bitmaps) at commit watermarks; full Arrow columnar mirrors remain v1.
5. **Identity-map door closed knowingly**: one shared WeakValueDictionary; writable per-session
   copies are foreclosed. Read-only/historical sessions (`session(before=watermark)`) remain
   additive on the commit-delta/watermark pipeline.
6. **asyncio doctrine, documented from day one**: a critical section is the code between awaits —
   mutate + commit-P1 with no `await` between, or use `store.transaction()`.

## Consequences

Closed forever: cross-thread access to live entities; mutate-from-any-thread shared graph;
transparent any-thread `Lazy.get()`; writable per-session copies.

Held open (all additive): Realm-style MVCC per-thread read views; actor mode (store spawns its
own owner thread); out-of-process server (command transport swap, ZEO/Redis shape); multi-store
per tenant/agent; read-only and historical sessions; chunked commit; a stop-the-world barrier
mode behind the same entry-point gates.

Distribution is unaffected by this choice: multi-process and multi-node are a replication layer
(exactly one writer + N watermark-fed readers + command fan-in), identical under every contract
option — see [SCALING.md](SCALING.md).

## Dissent recorded

The strongest counter-argument favored C on timing: pre-v0.1 is the only moment the shared
identity-map door reverses for free, and the secondary persona (FastAPI) knows the session model
from SQLAlchemy. Accepted anyway: a solo maintainer cannot afford C's concept count and
conflict/retry failure classes to serve a primary persona that is single-threaded by nature, and
C's ambient-session mode is operationally D with extra machinery underneath. If agent platforms
trend multi-tenant/server-ward, the actor→server door (command transport swap) is the escape
hatch, not a session rewrite.

## Implementation notes (added with #191)

- **Commit pipeline.** P1 captures, encodes, flips the captured set back to CLEAN and re-arms the hooks, all await-free on the owner, so a write racing P2 re-dirties and lands in the next commit. P2 applies the batch (bytes only) on the store's single IO worker thread. P3 finalizes indexes and the watermark on the owner. A failed P2 compensates: captured entities return to their buffers unless a racing write already re-buffered them, and the TID is reused, so a rejected commit leaves the sequence gapless. The sync `commit()` blocks until P3; the `aopen()` commit awaits P2 so the loop stays free.
- **Write model.** `store.store(obj)` registers an object graph; mutating a CLEAN entity buffers it through the one-shot hook; in-place mutation of a list or dict field buffers its owner through the owner-bound persistent containers; nothing touches storage until `commit()`.
- **Commit fence**: The lock file keeps a second writer out only where it does its work: not after someone removed it, not on a file system without shared locks.
  Both backends therefore compare the batch's TID with the persisted `next_tid` inside the atomic apply and refuse any other than the next one with `LeaseLostError` (`_storage/fence.py`); the storage protocol is unchanged.
  A refusal is final for that `Store`.
  `discard()` re-reads the TID sequence, which would let a stale writer pass the comparison, so it applies the same rule: if the store holds a TID this `Store` never allocated, another writer committed and every later commit is refused.
- **Interrupted P2**: Ctrl-C or a cancelled task ends the owner's wait, not the apply on the IO thread.
  The commit waits for the outcome through any number of interrupts, finalizes a durable batch or rolls a failed one back, and then raises the interrupt: rolling a durable batch back would reuse its TID, and the fence would refuse every retry.
- **Reads beside an async P2**: Until P3, the indexes and `last_tid` describe the state before the commit, so a read has to see the records of that state too.
  The owner's connection does not give it that: during the write it sees the uncommitted rows, and after it the rows of a commit the indexes do not know yet.
  The first read in a turn of the loop therefore pins a storage read view ([ADR-002](ADR-002-storage-read-views.md)) and every read of that turn uses it; a commit that nobody reads beside pays nothing.
  If the view already shows the commit, only P3 is missing: the read runs it first, delta delivery included, and the awaiting `commit()` then just returns its TID.
  An error of P3 belongs to that commit: `commit()` raises it, also when a read ran the P3, and the read answers.
  The view is closed at the end of the turn, because one held at every COMMIT keeps SQLite from resetting its WAL, which then grows without bound.
  A synchronous `commit()` or `discard()` on the same store first waits for the async commit it overtakes and finishes it.
- **Submit pump**: The owner runs pending `submit` closures whenever it next calls into the store, or explicitly via `run_pending`; under `aopen()` the loop is woken instead.
  The pump piggybacks on owner API calls that may sit inside an `acting_as` scope, so queued work always runs as the ambient principal and never inherits a scoped identity (epic #168 W1); a closure that should act as someone opens its own `acting_as`.
- **Lock file**: The directory lock is a port of EclipseStore's `StorageLockFileManager` idea: `uvicorn --workers 4` silently corrupting a store is the most foreseeable user error, and docs alone do not prevent it.
  Since 2026-12-31 it is a kernel lock (`flock`; `msvcrt.locking` on Windows, never tested there) on `used.lock` instead of a heartbeat that others judged by its age.
  With the heartbeat, several processes that found the same dead lock could all take it over, a dead but unreaped writer looked alive, and a container restarted with the same hostname and pid waited 20 s for its own old timestamp.
  - **The promise that changed:** a paused owner is no longer replaced after `2 * lock_ttl`; it keeps the store until it resumes or is killed, so whoever supervises the process has to kill a hung one.
    In return no writer ever resumes into a store that another one took over.
  - **The file is never removed:** a lock on a removed file excludes no one, so a clean close empties `used.lock` and leaves it.
    If somebody removes or replaces it, the commit notices that the path no longer names the locked file and raises `LeaseLostError`; that check is one `stat` per commit.
  - **Fork:** a child inherits the lock with the open file, which would keep the store locked after the parent died and let two processes commit.
    An `os.register_at_fork` hook therefore closes the file in the child and marks the inherited store closed: the parent keeps the lock, and every use in the child raises `StoreClosedError`.
    Refusing in the child was chosen over releasing in the parent, because the parent is the one with the live IO thread, and SQLite forbids using its connection across a fork.
    Reads are refused too: a child that outlived its parent and read, closed or merely dropped the connection made SQLite remove the WAL under the next owner, and commits that owner had acknowledged were lost.
    For the same reason a connection checkpoints on its end only when the process that opened it closes it (`SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`).
  - **Mixed versions:** datacrystal up to 0.10.0 takes no kernel lock, so a new version refuses a lock file whose timestamp is younger than `2 * lock_ttl` (the only use left for that parameter), and writes a timestamp in the year 9999 that an old version never sees expire.
    A clean close empties the file, which every version reads as free.
    After a new version was killed, an old one on the same host opens the store once the pid is gone; on another host it refuses until someone deletes `used.lock`, because staying locked is the safe side of that doubt.
