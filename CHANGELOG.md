# Changelog

All notable changes to datacrystal are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The public API froze at the **v0.1.0** baseline (2026-06-13). Everything from v0.2.0 onward is a
purely **additive** surface — the v0.1.0 freeze is never broken. PyPI publication is deferred
(the name is reserved); install from a git tag (see the [README](README.md)).

## [Unreleased]

### Added

- `dc.Condition`, the query AST that every read takes in place of an entity class, and `datacrystal.web.Writer`, the `typing.Protocol` of the awaitable `submit_write` returns (#199).
  Both are annotation names: `Pred`, `And`, `Or`, `Not` and the owner-thread writer class stay private, and a route types its writer as `Annotated[Writer, Depends(submit_write)]`.
- Operational events through stdlib logging (#195): the `datacrystal` logger carries a `NullHandler` and the library configures nothing else.
  Six events log, each with its fields in `extra=`: `index_cache_discarded`, `indexes_dropped`, `records_migrated`, `stale_lease_reclaimed`, `fts_sidecar_rebuilt` and `follower_resynced`; only `indexes_dropped` comes from the commit path.
  A new how-to shows a structlog app rendering the fields, and the reference lists every event.

### Changed

- After a commit a `dc.Blob` field on the caller's instance is a `dc.BlobHandle` whether `bytes`, a `bytearray` or a `dc.BlobSource` was assigned, as `store.get` returns it (#197): `.size`, `.hash` and `.bytes()` work without a reopen.
  The handle of a `protected=True` owner re-gates `.bytes()` under the current principal, streamed sources included.
- `UnseenTypeWarning` fires once per type per `Store` (#201): the store and every snapshot it opens share one thread-safe record of the types already warned about, so a web route that reads an unseen type warns on its first request only.
  The message is unchanged, a second `Store` over the same files warns again, and the reference now also states that a `bytearray` field hydrates as `bytes` and that a multivalued field such as `_dc_groups` keeps its append order after an index-cache reopen (only the index's internal list is rebuilt in postings-key order).
- The reference and the `Store.committing()` docstring name the `for txn in store.committing(...)` loop as the only supported form: the final `ConflictError` surfaces when the loop resumes, never from `with txn:` (#200, documentation only).
- The vector generator moved from the private `datacrystal.contract.vectors._generate` module to `scripts/generate_vectors.py`, so it no longer ships in the wheel (#191).
  The vectors themselves are byte-identical.
- Public annotations narrowed from `Any` to `object`, a Protocol or a concrete type (#192): for example `Store.store`, `delete`, `upsert`, `get_many`, `AsyncStore`, `open_follower(client: HttpClient | None)`, the `Snapshot.bootstrap` of the consumers, the `**open_kwargs` of `create_app` and the return of `from_pydantic`, now `T` for a `cls: type[T]`; runtime behaviour is unchanged.
- `HttpClient` (the protocol of the follower's `client=`) is exported from `datacrystal` and `StoreOpenOptions` (the `**open_kwargs` of `create_app` and `store_lifespan`) from `datacrystal.web`, so a caller can name both without importing a private module (#192).

- **The store is owned through a kernel lock on `used.lock` (`flock`) instead of a heartbeat file**, so ownership no longer depends on time and no refresh thread runs.
  A paused owner now keeps the store until it resumes or is killed; before, another process took it over after `2 * lock_ttl` (20 s by default).
  `used.lock` stays in the directory after a close, emptied, and a commit raises `LeaseLostError` when the file was removed or replaced under the open store.
  `StoreLockedError` names the holder's host beside its pid, and `stale_lease_reclaimed` carries only a `reason`.
  `lock_ttl` is still accepted and only judges the timestamp of a process on datacrystal up to 0.10.0, so a rolling deploy from there refuses whichever version opens second; for the way back see the [reference](docs/reference.md#concurrency-primitives).

### Fixed

- `query_iter()` limits a chunk in bytes as well: up to 8,192 entities as before, but no more records once they pass 8 MiB.
  Before, 3,000 records of 100 KB were all loaded for the first pull.
- `query_iter()` leaves out an entity whose deletion was committed before its chunk loads.
  Before, a stream over more than 8,192 entities raised `DanglingRefError` for it.
- An index key goes when the last object that holds it does.
  Before, the live index kept it: a range with a value of another type and an `order_by` after the last `Decimal("NaN")` was removed raised on the store but not on a snapshot, and an aware `datetime` was refused after the last naive one was gone.
- `count()`, `query()`, `pluck()` and `query_iter()` see every committed object of a class without an indexed field.
  Before, objects committed after the first read of the class were missing, also after a reopen, because `index.cache` kept the wrong extent; the same commits were missing from a cached `incoming()`.
  The first open with this version rebuilds every index once, which repairs existing stores.
- A commit that mixes types in one `SortedIndex` field, or changes the type of all its values, succeeds, and the indexes of the other classes take it in.
  Before, it raised `TypeError` after it was durable, and rows of other classes were missing from their indexes, also after a reopen.
  While a mix is stored, only a range or an `order_by` on that field raises `MixedTemporalIndexError`; before, every read of the class raised after a reopen, and with a `Unique` field also the commit that repairs it.
  The same holds for a `Decimal("NaN")` stored before its field became a `SortedIndex` (`ValueError`).
- Objects of a stored mix of naive and aware datetimes in a `SortedIndex` field can be edited, and the mix repaired in one commit or in steps; one commit may also change all values of a field from naive to aware.
  Before, a commit was compared with one arbitrary stored value, or could not build the index of the mix, and was refused with `MixedTemporalIndexError`.
  A commit that starts a new mix is still refused.
- A value that cannot be an index key (a dict, a tuple, a nested list, `Decimal("sNaN")`) in an indexed field is refused with a `TypeError` before the TID is allocated.
  Before, the commit raised after it was durable or, with no index built yet, went through; from the next open on every read of the class raised.
- Any other error while the indexes take in a durable commit drops them for a rebuild and logs `indexes_dropped`; the commit succeeds and consumers get its delta.
- An error raised after an async commit became durable, such as a `ConsumerDetachedWarning` under `-W error`, always reaches the task that awaits the commit, and no other caller.
- Changes made on the loop while an async commit is written:
  - An object whose delete is being written is treated like one with a buffered delete: a second `delete()` returns `False`, an edit raises `DeletedEntityError`, or is dropped if the instance was loaded after the delete, and `upsert()` of its key inserts a new object.
    Before, the second delete made every later commit raise an internal error while a consumer was attached, and an edit or an upsert made the next commit raise `DeletedEntityError`.
  - Deleting a new object during a write that then fails cancels its insert; before, later commits raised the same internal error.
  - A list element added to an indexed field is found once its own commit is done; before, the index, and `index.cache`, could hold it without a commit.
  - A value assigned to a `dc.Blob` field whose earlier value is being written stays, and the next commit stores it.
    Before, the end of the running commit put the earlier value back and the new one was lost without an error.
  - A consumer attached during the write gets the delta of that commit; before, it was detached at the next one.
- A read beside a running async commit answers from the last finished commit, on every surface.
  Before, `pluck`, a residual `count` and the first index build of a class could see rows that were not committed, and `query`, `get`, `get_many`, `query_iter` and `Lazy.get()` could raise for an entity the commit was deleting.
  An index or `incoming()` first built in that moment kept the rows of a commit that then failed, or missed those of one that succeeded, until the store was reopened.
- A synchronous `commit()` or `discard()` on a store whose async commit is still running waits for that commit first.
  Before, `last_tid` could go back by one, and a `discard()` could end the running SQLite transaction half way.
- A changed default, or `default_factory`, of an indexed field that old records lack is noticed at the next open.
  Before, `index.cache` kept answering with the default of the earlier code: a query found objects under a value no loaded object had.
  A factory that gives another value on each call, such as `datetime.now`, makes its class rebuild at every open.
- A `dc.BlobHandle` of another store can no longer be committed as if its blob were here.
  Before, only its descriptor was written, and after a reopen the field returned the bytes of a different blob that has the same OID in this store, without an error.
  `commit()` and `open_blob()` now raise `ValueError` unless the store holds exactly that blob, and take no TID; to copy the blob, assign `handle.bytes()`.
  A handle kept across a reopen of the same store still works.
  In a store that already has such a record, `handle.bytes()` raises `CorruptRecordError` instead of returning the wrong bytes; `open_blob()` cannot tell there, because it does not check a stream.
- An in-place change of a list or dict is no longer lost when its argument commits the store half way: `extend`, `+=`, a slice assignment, `update` and `|=` with an iterable that commits, and `sort` with a key that commits.
  The same holds for a single value, set in a container or assigned to a field, that is a list whose iteration commits.
  Before, the rest of the change stayed in memory only, and the `sort` left an empty list in the store.
  These methods now read their argument first, so an iterable that raises leaves the container unchanged.
- A list or dict inside a `NamedTuple` field, or inside a tuple that fills a field added to the class, is tracked like any other; before, a change to it was silently not committed, and a frozen owner did not refuse it.
- `tags.extend(tags)` and `tags += tags` double the list as a builtin one does; before, the list grew without end.
- A damaged `index.cache` is rebuilt from the records, as documented: the file now starts with a checksum.
  Before, a damaged file that still decoded gave wrong answers or a `ValueError` on every open, and a power loss can leave one because the cache is never synced.
  A cache written by an earlier version is ignored once and rebuilt.
- An `index.cache` at another watermark than its store is deleted at open, and `cache_index=False` deletes any.
  Before, a store that went back (a power loss, a restored backup) and then reached the watermark of the old cache with other commits could answer queries for the lost ones.
- The delta log, the Parquet mirror and the full-text index keep their promises through a power loss on macOS too: the manifests of the first two are written with `F_FULLFSYNC`, and the index file sets `PRAGMA fullfsync=ON`.
  Before, a manifest could name bytes that never landed, and the full-text file could be damaged.
  Each flush or applied commit costs one to three `F_FULLFSYNC` there (about 4 ms each); a larger `flush_every` on the log and the mirror spreads the cost.
- `ArrowMirror` syncs a compacted segment before its manifest names it and the segments it replaced are deleted, on every platform.
  Before, a power loss right after a compaction could lose the mirrored rows.
- On macOS a power loss can no longer damage a store opened with `durability="interval"`, the default.
  SQLite synced WAL checkpoints with a plain `fsync` there, which the drive may reorder; every connection now sets `PRAGMA checkpoint_fullfsync=ON`, the one of a snapshot or blob stream that outlives its store included.
  A checkpoint costs a few milliseconds more on macOS, a commit between checkpoints costs nothing, and other platforms are unchanged.
- `== None` and `.in_([..., None])` on a field that is only `dc.Unique` find the entities without a value.
  Before, every read surface returned none of them, because the unique map leaves `None` out.
- A float NaN in an indexed field no longer spoils its answers: a range on a `SortedIndex` leaves it out, `== NaN` matches nothing, and `order_by` puts it last with the NULLs.
  Before, one NaN misplaced the sorted run, so a range could return wrong entities.
- A condition on a reference gives one answer on every read surface.
  Before, `query()` and `query_iter()` compared a `dc.Lazy` handle by object identity, so `F.locality == mine` found nothing where `count()`, `pluck()` and a snapshot found the match, and `!=` found everything; a list of references did not match in `count()` and `pluck()` either.
  A `dc.Ref`, as `pluck()` returns it, a snapshot view and a `dc.Redacted` twin now name their record in a condition too, and `store.incoming()` takes a twin.
- A value in a condition compares by the form it is stored in on every read surface: a tuple as the list, an `Enum` member, a `UUID` or a `timedelta` as the plain value, and a NaN inside a list or dict equals nothing.
  Before, `query()` found the live entity that was given such a value and `count()` did not.
- An entity that was never stored matches nothing in a condition; before, `query()` returned nothing and `count()`, `pluck()` and a snapshot raised `QueryError`.
- Two processes that find the store of a dead writer at the same instant can no longer both open it.
- A store opens again at once after its writer was killed, also while the dead process is not reaped yet and after a container restart with the same hostname and pid, which waited up to 20 s before.
- A child made with `os.fork()` can no longer commit to the store it inherited, where the commit hung or could write beside its parent; the inherited store now counts as closed there, reads included, and raises `StoreClosedError`.
  Before, a child that outlived its parent could also remove SQLite's WAL under the next owner by reading, closing or exiting, and commits that owner had acknowledged were lost.
- A store opened by a relative path keeps working after the process changes its directory; before, `snapshot()` and sometimes `close()` failed.
- Of two processes that hold one store open, for example after a pause of the first on 0.10.0, the late one can no longer overwrite the records of the other.
  Before, its commit reused the other writer's TID and replaced its records, and `verify()` reported nothing; now the commit checks the persisted TID in its own transaction and raises `LeaseLostError`, with nothing written and no delta delivered.
  A refused store stays refused until it is closed and opened again, and `discard()` does not make a stale store a writer again, whether it runs before or after the first refusal (a rejected federation submit discards on its own).
  Closing a stale store leaves the new writer's `index.cache` alone.
- A commit interrupted while it writes (Ctrl-C, or a cancelled `await store.commit()`) now waits for the write to end, however often it is interrupted, and then keeps or rolls back according to its outcome.
  Before, it always rolled back, so a batch that became durable was written a second time under the same TID.
- **Security:** a principal can no longer get a floor above their own authority in two commits (ADR-008 R8, amendment 2026-12-30).
  Sharing a protected record into a group where you hold ADMIN with an ADMIN floor and then unsharing that group left the floor behind and locked out the owner; an owner could do the same to themselves by sharing a draft into a group where they hold less.
  Such a group change now raises `WriteDeniedError`; lower the floor in the same commit, or keep the group.
  A non-owner can therefore no longer unshare a record from the last group that gives them standing.
  Records already in this state are not repaired: root, or a principal who reaches the floor, lowers it.
- **Security:** a new record can no longer carry labels its author was not allowed to set by way of its container (ADR-008 R8, amendment 2026-12-30).
  Labels staged on a protected container, copied to a new child by `store()` and then taken back from the container were committed on the child unchecked, a floor above the author's authority or a group they hold no standing in included.
  Such a commit now raises `WriteDeniedError`; labels inherited from a committed container pass as before.
- Retrying a commit after a failed backend write judges new protected records as the first attempt did (ADR-008 R6, R8).
  Before, the retry accepted an owner set by hand, and refused a child that had inherited a group its author holds no standing in.
- `store.discard()` returns a new, never-committed entity to the untracked state (#213): it loses its OID, so a later `store()` allocates a fresh one and the next commit writes it.
  Before, the entity kept its OID while the allocator rewound, the next new entity took the same OID, and re-storing the discarded entity returned that OID and wrote nothing.
  The same holds for a new entity stored, deleted and then discarded, and a protected one gets back the labels it held before `store()` stamped or inherited them.
  An edit to a discarded entity that is not stored again is untracked like any never-stored entity; a committed entity keeps its OID on discard.

## [0.10.0] — 2026-10-20

### Added

- **`decimal.Decimal` fields** (#184): persisted as their exact text (a new record extension code,
  additive on format v2), comparable with `Decimal` and `int` literals, and valid
  `Index`/`Unique`/`SortedIndex` key types (the ADR-005 index cache round-trips them). A `float`
  literal against a `Decimal` field raises `TypeError`; `Decimal("NaN")` is rejected in a
  `SortedIndex`. `[arrow]` mirrors a `Decimal` as an Arrow decimal column; `[web]` passes it through.

## [0.9.0] — 2026-07-16

### Added

- **Native permissions** (epic #168, ADR-008): `@entity(protected=True)` records carry
  owner/groups/floors; `dc.Principal` / `dc.Actor` + the group/level ladder (`VIEWER`…`EXECUTIVE`);
  fail-closed birth labels; the `dc.share` / `dc.unshare` / `dc.protect` verbs.
- The **write gate**: the write floor binds everyone including the owner (the curation guarantee);
  the R8 ceiling caps every grant — including authority-bearing `dc.Actor` mints — at the setter's
  own level, so only root can mint root.
- The **read fence** on every per-record surface: the redacted-twin deref (`dc.Redacted` —
  traversal graceful, using denied data raises), filter-on-discovery, and enforcement across
  snapshots, the `[web]` REST/GraphQL tier, `[fts]`, and blobs.
- The **audited root** (`dc.root_principal`, EXECUTIVE-in-WORLD break-glass, no new API surface);
  `WriteDeniedError` / `ReadDeniedError`.

## [0.8.0] — 2026-06-23

### Added

- **Fractal followers** (`datacrystal[follower]`): the `datacrystal[web]` `web.federation_router`
  over FEDERATION-WIRE-v1, and the core client half — `Store.follower` / `open_follower` +
  `sync()` / `discard()` / `committing()`. OCC via the prior-payload digest (no new ADR).

## [0.7.0] — 2026-06-18

### Added

- `datacrystal[web]` one-to-many edges (reflect a `list[Lazy]` adjacency into REST/GraphQL).
- `datetime` `Index` / `Unique` keys.
- The nightly 1M-record scaling lane.

## [0.6.0] — 2026-06-15

### Added

- `datacrystal[web]` extra — reflect an `@entity` into a web API:
  - **REST** via a Pydantic boundary (`entity_model` / `to_pydantic` / `from_pydantic`) over
    FastAPI.
  - **GraphQL** via Strawberry, served over snapshots (no Pydantic on this path).
  - A per-request **DataLoader** so graph resolution stays no-N+1 (O(depth), not O(nodes)).
  - A per-watermark **snapshot pool** so reads cost O(n)/commit, not O(n)/request.
- Public, miss-tolerant `Snapshot.get_many`.

## [0.5.0] — 2026-06-15

### Added

- `dc.Blob` — out-of-line binary fields (`Annotated[bytes, dc.Blob]`), stored raw in a sibling
  `blobs` table (ADR-007).
  - **Lazy whole read** via the hydrated `BlobHandle` (`.bytes()`).
  - **Streamed read** via `store.open_blob()` / `snapshot.open_blob()` returning a `BinaryIO`.
  - **Streamed write** by assigning a `dc.BlobSource(size, open_chunks)` or
    `dc.blob_from_path` — filled inside the commit transaction.

## [0.4.0] — 2026-06-14

### Added

- `order_by` top-K — sort the whole match set and window it lazily (NULLs last,
  ascending-OID tiebreak), without hydrating the extent.
- Reverse-index caching, completing the persisted index-cache work.

## [0.3.0] — 2026-06-14

### Added

- Persisted **index cache** (ADR-005, **on by default**): built indexes are written to a
  watermark-stamped sidecar and loaded at boot instead of rescanning. Never authoritative — any
  mismatch silently rebuilds from the records (invariant 11).
- Sorted/range indexes (`dc.SortedIndex`) feeding the `>=` / `<` / `between` planning rule.

## [0.2.0] — 2026-06-13

### Added

- Query ergonomics: multi-valued (`list`) index, `limit` / `offset`, and `query_iter` for
  bounded-memory streaming.
- `dc.RenamedFrom` for additive field renames.
- Iterative graph read-path and `list[Lazy]` adjacency.
- `store.incoming()` — the reverse-reference (backlinks) read path.
- Streaming `ArrowMirror.bootstrap`.

## [0.1.0] — 2026-06-13

The **API-freeze baseline**. Everything after this is additive.

### Added

- Typed live objects as the database: `@dc.entity` slots-dataclasses, transparent dirty
  tracking (including in-place `list` / `dict` mutation), `commit()` — no session, no `save()`.
- Identity preserved across restarts (one live instance per OID; `a.friend is b` survives a
  reopen).
- Pickle-free msgpack records (decoding is structurally incapable of running code).
- Bitmap queries over a composable condition AST, with a two-rule `explain()`; decode-level
  `count()` / `pluck()` that build no entities.
- Unique keys + `get()`; upsert by natural key.
- Explicit `Lazy[T]` references — the only deferred-loading mechanism.
- SQLite-blob durability with a configurable fsync triad (`commit` / `interval` / `never`); a
  single-writer lease lock; crash-safe atomic commits (a real `kill -9` test gates the exact
  committed prefix).
- Snapshot isolation (`store.snapshot()`) readable from any thread.
- The COMMIT-DELTA-v1 watermark pipeline (locked contract + public conformance kit) and the
  retained delta log (`datacrystal.deltalog`).
- Extras: `datacrystal[fts]` (FTS5 + Snowball stemming + BM25) and `datacrystal[arrow]`
  (persistent Parquet mirrors).

[Unreleased]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/semanticworks-gmbh/datacrystal/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/semanticworks-gmbh/datacrystal/releases/tag/v0.1.0
