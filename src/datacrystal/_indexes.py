"""In-memory secondary indexes: pyroaring bitmaps + the unique key map.

Indexes are rebuildable derived data (ROADMAP item 4): built lazily per class, then folded in at
P3 of each commit; they may be cached on disk (ADR-005) but never join the commit transaction.
Not a commit-delta consumer (decided at M4): each keeps its own ``oid → last-indexed-values``
memory (COMMIT-DELTA-v2.md, section 8). OIDs live above 2**32, hence ``BitMap64``.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import decimal as _decimal
from bisect import bisect_left, bisect_right, insort
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Any, cast

from pyroaring import BitMap64

from datacrystal._conditions import And, Condition, Or, Pred, is_nan, is_unordered
from datacrystal._entity import TypeInfo
from datacrystal._errors import (
    MixedTemporalIndexError,
    SchemaMismatchError,
    UniqueViolationError,
)
from datacrystal._permissions import PERM_LEGACY_FILLS, VIEWER, WORLD, is_root
from datacrystal._records import RefToken, decode_payload, encode_scalar_tree
from datacrystal._storage.protocol import StoredRecord

if TYPE_CHECKING:
    from _typeshed import SupportsRichComparison

    from datacrystal._actors import Principal


def _sorted_run(field: str, keys: Iterable[Any]) -> list[Any]:
    """Sort a sorted field's distinct non-None keys into its run (#106, ADR-004 §4).

    A naive-vs-aware datetime mix becomes a :class:`MixedTemporalIndexError`, not a bare
    ``TypeError``.
    """
    try:
        return sorted(keys)
    except TypeError as exc:
        raise MixedTemporalIndexError(
            f"SortedIndex field {field!r} mixes values that are not mutually orderable, "
            "such as numbers and strings, or timezone-naive and timezone-aware datetimes; "
            "store every value with the same type and convention (for datetimes aware, e.g. "
            "datetime.now(timezone.utc), is recommended)"
        ) from exc
    except _decimal.InvalidOperation as exc:
        raise ValueError(
            f"{field} is a SortedIndex field and cannot hold Decimal NaN: NaN is not "
            "orderable (use None for 'no value')"
        ) from exc


# Keys nobody holds stay in a sorted run until this many of them, or an eighth of the run, are
# there: taking one out moves half the run, so a commit would pay for the size of the class.
_MIN_DEAD_KEYS = 32
_DEAD_SHARE = 8


def _same_key(old: object, new: object) -> bool:
    """Report whether an update leaves an indexed value as it was, its type included."""
    return type(old) is type(new) and old == new


@dataclasses.dataclass(frozen=True, slots=True)
class QueryPlan:
    """The deterministic execution plan ``store.explain()`` reports.

    No optimizer sits behind it, only three rules: ``==``/``.in_()`` on an indexed field answer
    from bitmaps, ``>=``/``>``/``<=``/``<`` on a ``SortedIndex`` field from a sorted range slice
    (ADR-004), and everything else is a Python residual.
    The analytics-tier planner is DuckDB over the ``[arrow]`` mirror, never core.
    """

    typename: str
    condition: str | None   # the queried condition; None = bare class (full extent)
    indexed: bool           # True if any predicate answers from bitmaps
    residual: str | None    # the part evaluated in Python; None = fully indexed
    candidates: int         # rows considered: query() hydrates at most this many
    extent: int             # committed extent of the class

    def __str__(self) -> str:
        if self.condition is None:
            return (
                f"{self.typename}: full extent — query() hydrates all "
                f"{self.extent} entities (count()/pluck() decode instead)"
            )
        via = "bitmaps" if self.indexed else "NO index — full extent"
        out = (
            f"{self.typename}: {self.condition}\n"
            f"  candidates via {via}: {self.candidates} of {self.extent}"
        )
        if self.residual is not None:
            out += f"\n  Python residual over candidates: {self.residual}"
        return out


def explain_plan(typename: str, ci: ClassIndexes,
                 cond: Condition | None,
                 readable: BitMap64 | None = None) -> QueryPlan:
    """Build the :class:`QueryPlan` for one (class extent, condition) pair.

    The live store and snapshots share it.
    ``readable`` (ADR-008 R12/D8) post-filters only the reported ``candidates`` and ``extent``
    counts; ``None`` means no filter (root, an unprotected class, or a snapshot caller).
    The planner itself, ``condition``, ``residual`` and ``indexed`` are untouched.
    """
    extent_bm = ci.extent if readable is None else (ci.extent & readable)
    extent = len(extent_bm)
    if cond is None:
        return QueryPlan(typename, None, False, None, extent, extent)
    bitmap, residual = plan(cond, ci)
    cand_bm = bitmap if bitmap is not None else ci.extent
    candidates = len(cand_bm) if readable is None else len(cand_bm & readable)
    return QueryPlan(
        typename, repr(cond), bitmap is not None,
        repr(residual) if residual is not None else None,
        candidates, extent,
    )


class ClassIndexes:
    """All index structures for one entity class in one store."""

    __slots__ = (
        "_datetime_keys",
        "_dead_keys",
        "_last_values",
        "_needs_lv_rebuild",
        "_unique_fields",
        "eq",
        "extent",
        "fills",
        "list_fields",
        "sorted_fields",
        "sorted_keys",
        "unique",
    )

    def __init__(self, indexed_fields: list[str], unique_fields: list[str],
                 list_fields: list[str] | None = None,
                 sorted_fields: list[str] | None = None) -> None:
        self.extent = BitMap64()
        self.eq: dict[str, dict[Any, BitMap64]] = {f: {} for f in indexed_fields}
        self.unique: dict[str, dict[Any, int]] = {f: {} for f in unique_fields}
        # Multi-valued (inverted) index fields (#13): eq[field] keys are the
        # list's distinct ELEMENTS, not the whole (unhashable) list.
        self.list_fields: frozenset[str] = frozenset(list_fields or ())
        # Sorted index fields (ADR-004 / #18): the same eq[field] postings, plus
        # a per-field sorted list of its distinct non-None keys — bisected for
        # range queries (>=/</between). A sorted field is also an eq field, so
        # point lookups answer from eq[field] unchanged.
        self.sorted_fields: frozenset[str] = frozenset(sorted_fields or ())
        # None: not in order, sorted_run() sorts at the next use. A bulk build starts like that (an
        # insort per key would be O(K^2)), and a key of another type than the rest leads back to it.
        self.sorted_keys: dict[str, list[Any] | None] = dict.fromkeys(self.sorted_fields)
        # Keys in sorted_keys[field] that no object holds any more, so eq[field] lacks them.
        self._dead_keys: dict[str, set[Any]] = {f: set() for f in (sorted_fields or ())}
        # [naive, aware]: how many datetimes of each kind are keys of a sorted field. P1 asks at
        # each commit, and finding a rare or absent kind among the keys costs the size of the class.
        self._datetime_keys: dict[str, list[int]] = {f: [0, 0] for f in (sorted_fields or ())}
        self._unique_fields = frozenset(unique_fields)
        self._last_values: dict[int, dict[str, Any]] = {}
        # A cache load() defers the O(corpus) _last_values reconstruction to the
        # first write (#12 Design A): a read-only reopen never pays it. A from-
        # records build maintains the map incrementally, so this stays False.
        self._needs_lv_rebuild = False
        # The defaults the postings hold for records without the field; dump() keeps them so
        # that load() notices a default the code has replaced since.
        self.fills: dict[str, Any] = {}

    def sorted_run(self, field: str) -> list[Any]:
        """Return the keys of a ``SortedIndex`` field in order, sorted afresh if need be.

        Only a range and an ``order_by`` need the order, so a mix that has none raises
        :class:`MixedTemporalIndexError` here: a durable commit and every other read go through,
        the commit that repairs the mix included.
        """
        run = self.sorted_keys[field]
        if run is None:
            run = _sorted_run(field, (k for k in self.eq[field] if not is_unordered(k)))
            self.sorted_keys[field] = run
        return run

    def _rebuild_last_values(self) -> None:
        """Reconstruct the per-oid un-index memory from the already-loaded postings
        + unique map — deferred from a cache ``load()`` to the first write (#12), so
        a read-only reopen pays nothing. Rebuilds from the index (not the records),
        so additive schema evolution is already baked in and no fill logic is
        needed. From-records builds maintain the map incrementally and never call
        this.
        """
        last: dict[int, dict[str, Any]] = {}
        for field, col in self.eq.items():
            is_list = field in self.list_fields
            for key, bm in col.items():
                for oid in bm:
                    entry = last.setdefault(oid, {})
                    if is_list:
                        if key is not None:
                            entry.setdefault(field, []).append(key)
                    else:
                        entry[field] = key
        for field in self._unique_fields:
            if field not in self.eq:  # a pure-Unique field: its memory is the map
                for value, oid in self.unique[field].items():
                    last.setdefault(oid, {})[field] = value
        self._last_values = last
        self._needs_lv_rebuild = False

    def committed_labels(self, oid: int) -> tuple[int, list[int], int] | None:
        """Return the committed ``(owner, groups, read_floor)`` of ``oid``, or None if absent.

        Read O(1) from the index's last-indexed-values memory, no backend I/O.
        Committed labels, never staged ones, are the read-enforcement truth (ADR-008 W3 D1);
        callers treat None as absent (fail closed).
        It triggers the deferred (#12) rebuild after a cache load, like the first write.
        """
        if self._needs_lv_rebuild:
            self._rebuild_last_values()
        row = self._last_values.get(oid)
        if row is None:
            return None
        groups = row.get("_dc_groups")
        return row["_dc_owner"], (list(groups) if groups else []), row["_dc_read_floor"]

    def _unindex(self, oid: int, old: dict[str, Any]) -> None:
        for field, value in old.items():
            if field in self.list_fields:
                if value is None:
                    continue
                for elem in set(value):
                    self._discard_posting(oid, field, elem)
                continue
            if field in self.eq:  # not a pure-Unique field (#12: no eq postings)
                self._discard_posting(oid, field, value)
            if field in self._unique_fields and value is not None:
                holder = self.unique[field]
                if holder.get(value) == oid:
                    del holder[value]

    def _discard_posting(self, oid: int, field: str, key: SupportsRichComparison | None) -> None:
        """Take ``oid`` off ``key``, and drop a key that no object holds any more.

        A leftover key would still be compared: one of another type raises in a range or an
        ``order_by`` that a snapshot, whose index never held it, answers.
        """
        postings = self.eq[field].get(key)
        if postings is None:
            return
        postings.discard(oid)
        if not postings:
            del self.eq[field][key]
            self._count_datetime_key(field, key, -1)
            run = self.sorted_keys.get(field)
            if run is not None and not is_unordered(key):
                dead = self._dead_keys[field]
                dead.add(key)
                if len(dead) > max(_MIN_DEAD_KEYS, len(run) // _DEAD_SHARE):
                    self.drop_dead_keys(field)

    def drop_dead_keys(self, field: str) -> bool:
        """Take the keys nobody holds out of the sorted run; report whether there were any."""
        dead = self._dead_keys[field]
        if not dead:
            return False
        self.sorted_keys[field] = [key for key in self.sorted_run(field) if key not in dead]
        dead.clear()
        return True

    def _count_datetime_key(self, field: str, key: object, step: int) -> None:
        if isinstance(key, _dt.datetime) and field in self._datetime_keys:
            self._datetime_keys[field][key.tzinfo is not None] += step

    def datetime_conventions(self, field: str) -> set[bool]:
        """Return which datetimes a ``SortedIndex`` field holds: ``True`` aware, ``False`` naive."""
        return {aware for aware in (False, True) if self._datetime_keys[field][aware]}

    def holds_datetime_outside(self, field: str, aware: bool, leaving: BitMap64) -> bool:
        """Report whether an object that is not in ``leaving`` holds such a datetime.

        It ends at the first one, so it passes at most as many datetimes as ``leaving`` has objects.
        """
        return aware in self.datetime_conventions(field) and any(
            isinstance(key, _dt.datetime) and (key.tzinfo is not None) == aware
            and not holders.issubset(leaving)
            for key, holders in self.eq[field].items()
        )

    def insert(self, oid: int, values: dict[str, Any]) -> None:
        if self._needs_lv_rebuild:  # first write after a cache load (#12)
            self._rebuild_last_values()
        old = self._last_values.pop(oid, None)
        changed = values
        if old is not None:
            changed = {f: v for f, v in values.items() if f not in old or not _same_key(old[f], v)}
            self._unindex(oid, {f: old[f] for f in changed if f in old})
        self.extent.add(oid)
        # Snapshot the indexed values into the last_values memory. A list field
        # carries a mutable PersistentList shared with the live entity, so we
        # copy it: an in-place mutation must not corrupt the un-index that the
        # NEXT update/delete performs against these prior values (invariant 11).
        snapshot: dict[str, Any] = {}
        for field, value in values.items():
            if field in self.list_fields:
                snapshot[field] = None if value is None else list(value)
            else:
                snapshot[field] = value
        for field, value in changed.items():
            if field in self.list_fields:
                self._index_list_field(oid, field, value)
            else:
                self._index_scalar_field(oid, field, value)
        self._last_values[oid] = snapshot

    def _index_list_field(self, oid: int, field: str, value: list[Any] | None) -> None:
        if value is None:
            return
        postings_map = self.eq[field]
        for elem in set(value):
            postings_map.setdefault(elem, BitMap64()).add(oid)

    def _index_scalar_field(
        self, oid: int, field: str, value: SupportsRichComparison | None
    ) -> None:
        # A pure-Unique field (Unique, not also Index/SortedIndex) carries NO
        # eq postings (#12): its ==/in_ are answered from the unique map, so
        # the per-key single-element bitmaps were dead weight. Route it to the
        # unique map only; Index/SortedIndex (incl. Unique+Index) keep eq.
        eq_col = self.eq.get(field)
        if eq_col is not None:
            postings = eq_col.get(value)
            if postings is None:
                self._enter_sorted_run(field, value)
                self._count_datetime_key(field, value, 1)
                postings = BitMap64()
                eq_col[value] = postings
            postings.add(oid)
        if field in self._unique_fields and value is not None:
            self.unique[field][value] = oid

    def _enter_sorted_run(self, field: str, value: SupportsRichComparison | None) -> None:
        # a new key on a sorted field enters the sorted run (None and NaN never do: a NaN
        # compares False with every key, so one in the run would misplace the bisect)
        run = self.sorted_keys.get(field)
        if run is None or value is None or is_unordered(value):
            return
        dead = self._dead_keys[field]
        if value in dead:
            dead.remove(value)  # still in the run
            return
        try:
            insort(run, value)
        except TypeError:  # another type than a key that is there, perhaps one nobody holds any more
            self.sorted_keys[field] = None
            dead.clear()

    def remove(self, oid: int) -> None:
        """Un-index a committed delete (ADR-003) from the index's own
        ``last_values`` memory — never a store read (invariant 11).
        """
        if self._needs_lv_rebuild:  # first write after a cache load (#12)
            self._rebuild_last_values()
        old = self._last_values.pop(oid, None)
        if old is not None:
            self._unindex(oid, old)
        self.extent.discard(oid)

    def seal(self) -> None:
        """Drop the incremental-maintenance memory (oid → last-indexed
        values). For a consumer that will never fold in another commit —
        the frozen snapshot views — that map is pure O(extent) waste.
        """
        self._last_values.clear()
        self._needs_lv_rebuild = False  # a sealed view never folds a commit

    def dump(self) -> dict[str, Any]:
        """Serialize to a msgpack-able structure for the index cache (ADR-005 /
        #12): bitmaps as ``BitMap64`` bytes; keys live in lists (never as map
        keys) so any scalar key type round-trips. A pure-Unique field carries NO
        eq postings (#12) — only the flat ``unique`` value→oid map. ``sorted_keys``
        reconstruct from the postings on load; the ``_last_values`` memory is not
        stored and is rebuilt lazily on the first write after a load.
        """
        return {
            "extent": self.extent.serialize(),
            "eq": [[f, [[k, bm.serialize()] for k, bm in posts.items()]]
                   for f, posts in self.eq.items()],
            "unique": [[f, list(holders.items())] for f, holders in self.unique.items()],
            "list_fields": sorted(self.list_fields),
            "sorted_fields": sorted(self.sorted_fields),
            "fills": _fingerprint_of_fills(self.fills),
        }

    @classmethod
    def load(cls, blob: dict[str, Any], ti: TypeInfo,
             lineage: list[tuple[int, list[str]]]) -> ClassIndexes | None:
        """Rebuild from a cached ``dump()`` — but ONLY if the cached index
        surface still matches the live class's markers and the defaults it
        fills into old records (else ``None`` → the
        caller rebuilds from records; the cache is never authoritative). The
        sorted runs reconstruct from the postings here; the ``_last_values``
        un-index memory is deferred to the first write (a read-only reopen never
        pays for it), so a loaded index still supports further commits.
        """
        eq_names = [f for f, _ in blob["eq"]]
        unique = [f for f, _ in blob["unique"]]
        list_fields = list(blob["list_fields"])
        sorted_fields = list(blob["sorted_fields"])
        # eq-membership is Index/SortedIndex only (#12); a pure-Unique field is in
        # `unique`, never `eq` — so the marker-check compares the two separately.
        if (sorted(eq_names) != sorted(_eq_index_fields(ti))
                or sorted(unique) != sorted(s.name for s in ti.specs if s.unique)
                or sorted(list_fields) != sorted(s.name for s in ti.specs if s.multivalued)
                or sorted(sorted_fields) != sorted(s.name for s in ti.specs if s.sorted)):
            return None  # the code's index markers changed → rebuild
        fills = _lineage_fills(ti, lineage)
        fingerprint = _fingerprint_of_fills(fills)
        if fingerprint is None or fingerprint != blob["fills"]:
            return None  # the code's defaults changed → rebuild
        ci = cls(eq_names, unique, list_fields, sorted_fields)
        ci.fills = fills
        ci.extent = BitMap64.deserialize(blob["extent"])
        for field, posts in blob["eq"]:
            col = ci.eq[field]
            for key, bm_bytes in posts:
                col[key] = BitMap64.deserialize(bm_bytes)
                ci._count_datetime_key(field, key, 1)
        for field, items in blob["unique"]:
            ci.unique[field] = dict(items)
        # Defer the O(corpus) _last_values reconstruction to the first write (#12
        # Design A): a read-only reopen never pays it; the first insert()/remove()
        # rebuilds it from these postings + the unique map.
        ci._needs_lv_rebuild = True
        return ci


def _eq_index_fields(ti: TypeInfo) -> list[str]:
    """Fields that carry eq (bitmap) postings: Index and SortedIndex — NOT a
    pure-Unique field, whose ``==``/``in_`` answer from the value→oid unique map
    (#12). The SINGLE source of eq-membership; build, the cache marker-check, and
    plan()'s unique fallback all agree on it so a Unique-only field can't be in
    ``eq`` on one path and absent on another.
    """
    return [s.name for s in ti.specs if s.indexed or s.sorted]


def _maintained_fields(ti: TypeInfo) -> list[str]:
    """Every field the index touches — eq fields ∪ unique fields (#12). A pure-
    Unique field is maintained (it has a unique map and an un-index memory) but
    carries no eq postings.
    """
    return [s.name for s in ti.specs if s.indexed or s.sorted or s.unique]


def _schema_evolution_fill(
    ti: TypeInfo, persisted: list[str], maintained: list[str], unique: frozenset[str]
) -> tuple[dict[str, Any], str | None]:
    """Fill the maintained fields an old record shape lacks; also name a colliding Unique one.

    The colliding field is a Unique one that defaults to non-None: an error only if old
    records exist, so the caller raises it on the first scanned record.
    """
    fill: dict[str, Any] = {}
    colliding: str | None = None
    for name in maintained:
        if name in persisted:
            continue
        if ti.protected and name in PERM_LEGACY_FILLS:
            # R7 legacy fill (ADR-008): index maintained _dc_ columns of
            # pre-protection records with the legacy values (the sorted
            # _dc_read_floor run would otherwise be poisoned for legacy
            # rows). Same shared constant as the two decode sites.
            fill[name] = PERM_LEGACY_FILLS[name]()
            continue
        factory = ti.defaults.get(name)
        if factory is None:
            raise SchemaMismatchError(
                f"{ti.typename}.{name} does not exist in records "
                f"persisted with fields {persisted} and has no default "
                "— give the new field a default value to enable "
                "additive schema evolution"
            )
        fill[name] = factory()
        if name in unique and fill[name] is not None:
            colliding = name  # only an error if old records exist
    return fill, colliding


def _lineage_fills(ti: TypeInfo, lineage: list[tuple[int, list[str]]]) -> dict[str, Any]:
    """Return every default the code would fill now into records of the lineage's old shapes."""
    maintained = _maintained_fields(ti)
    fills: dict[str, Any] = {}
    for _cid, persisted in lineage:
        fills.update(_schema_evolution_fill(ti, persisted, maintained, frozenset())[0])
    return fills


def _fingerprint_of_fills(fills: dict[str, Any]) -> bytes | None:
    """Return the encoded fills, or ``None`` (never trust the cache) if one cannot be stored.

    Comparing values, not code, also covers a ``default_factory``; one that gives another value
    at each call, such as ``datetime.now``, therefore rebuilds at each open.
    """
    try:
        return encode_scalar_tree(sorted(fills.items()))
    except (TypeError, ValueError, OverflowError):
        return None


def build_class_indexes(
    ti: TypeInfo,
    lineage: list[tuple[int, list[str]]],
    scan_type: Callable[[int], Iterable[StoredRecord]],
) -> ClassIndexes:
    """Build one class's indexes by scanning its whole lineage (additive schema evolution).

    Per cid, indexed fields map to that shape's positions; fields the old shape lacked take
    the class defaults. ``scan_type`` is the seam: the live store scans its backend, a snapshot
    its pinned read view (ADR-002).
    """
    specs = ti.specs
    eq_fields = _eq_index_fields(ti)
    unique = frozenset(s.name for s in specs if s.unique)
    maintained = _maintained_fields(ti)  # eq fields + the pure-Unique fields
    list_fields = [s.name for s in specs if s.multivalued]
    sorted_fields = [s.name for s in specs if s.sorted]
    ci = ClassIndexes(eq_fields, list(unique), list_fields, sorted_fields)
    for cid, persisted in lineage:
        if not maintained:
            for rec in scan_type(cid):
                ci.extent.add(rec.oid)
            continue
        position = {n: persisted.index(n) for n in maintained if n in persisted}
        fill, colliding = _schema_evolution_fill(ti, persisted, maintained, unique)
        ci.fills.update(fill)
        for rec in scan_type(cid):
            if colliding is not None:
                raise SchemaMismatchError(
                    f"{ti.typename}.{colliding}: a Unique field added by "
                    "schema evolution must default to None — a shared "
                    "non-None default would make every old record collide"
                )
            values = decode_payload(rec.payload)
            entry = {name: values[pos] for name, pos in position.items()}
            entry.update(fill)
            ci.insert(rec.oid, entry)
    return ci


def harvest_ref_oids(values: list[Any]) -> set[int]:
    """Every entity-OID a decoded record references — direct refs and Lazy refs
    alike decode to ``RefToken``, in scalar fields and inside list/dict
    containers. The reverse-reference index's harvest (#20). Iterative (no
    recursion) so a deeply-nested within-record structure can't blow the stack.
    """
    out: set[int] = set()
    stack: list[Any] = list(values)
    while stack:
        v = stack.pop()
        if isinstance(v, RefToken):
            out.add(v.oid)
        elif isinstance(v, list):
            stack.extend(cast("list[Any]", v))
        elif isinstance(v, dict):
            stack.extend(cast("dict[Any, Any]", v).values())
    return out


class IndexManager:
    """Lazily builds and incrementally maintains per-class indexes (and the
    global reverse-reference index, #20).
    """

    def __init__(self, scan_type: Callable[[int], Iterable[StoredRecord]],
                 lineage_for: Callable[[TypeInfo], list[tuple[int, list[str]]]],
                 all_cids: Callable[[], Iterable[int]],
                 cache_blobs: dict[str, Any] | None = None,
                 reverse_blob: dict[str, Any] | None = None) -> None:
        self._scan_type = scan_type
        self._lineage_for = lineage_for
        self._all_cids = all_cids
        self._by_cls: dict[type, ClassIndexes] = {}
        # Index cache (ADR-005 / #12): per-typename blobs loaded from the sidecar
        # at boot IF its watermark matched the store's; consumed (lazily, per
        # class) by ensure(). None = no usable cache → build from records.
        self._cache_blobs = cache_blobs
        # Reverse-reference index (#20): target OID → referrer OIDs, plus each
        # referrer's own outgoing set for incremental diffing. Global (cross
        # class), rebuildable; cached on the same sidecar (#63). None = not built.
        self._reverse: dict[int, BitMap64] | None = None
        self._reverse_refs: dict[int, BitMap64] = {}
        # The cached reverse postings, loaded at boot at the doc watermark and
        # materialized lazily by ensure_reverse(). Invalidated (→ None) by any
        # commit that lands before it materializes (the #71 contract, for the
        # reverse index): ensure_reverse() then rebuilds from current records.
        self._reverse_blob = reverse_blob
        # Only `_reverse` (target→referrers, what incoming() reads) is cached; the
        # `_reverse_refs` diff memory (referrer→targets, needed only to fold a
        # commit) would be N single-element bitmaps — the same cardinality
        # pathology #12 fixed — so it is rebuilt from `_reverse` on the first fold
        # after a cache load. A read-only reopen never pays it.
        self._reverse_refs_dirty = False

    def ensure(self, ti: TypeInfo) -> ClassIndexes:
        ci = self._by_cls.get(ti.cls)
        if ci is None:
            lineage = self._lineage_for(ti)
            if self._cache_blobs is not None:
                blob = self._cache_blobs.get(ti.typename)
                if blob is not None:
                    # None if the markers or the filled defaults changed
                    ci = ClassIndexes.load(blob, ti, lineage)
            if ci is None:
                ci = build_class_indexes(ti, lineage, self._scan_type)
            self._by_cls[ti.cls] = ci
        return ci

    def dump_for_cache(self) -> dict[str, Any]:
        """Return the built per-class indexes as ``{typename: blob}`` for the sidecar.

        Only the forward indexes; the reverse index travels through :meth:`dump_reverse`.
        """
        from datacrystal._entity import type_info  # lazy: _entity imports us

        return {type_info(cls).typename: ci.dump() for cls, ci in self._by_cls.items()}

    def check_unique(self, entries: list[tuple[int, TypeInfo, dict[str, Any]]],
                     deleted: frozenset[int] | set[int] = frozenset()) -> None:
        """P1 validation: no commit may create a duplicate unique-key value.

        ``None`` values are exempt (SQL-style: NULL never collides). A value
        currently held by an OID in ``deleted`` (buffered deletions in the
        same commit) is free to claim — ADR-003 unique-key reuse.
        """
        seen: dict[tuple[type, str, Any], int] = {}
        for oid, ti, values in entries:
            unique_fields = [s.name for s in ti.specs if s.unique]
            if not unique_fields:
                continue
            ci = self.ensure(ti)
            for field in unique_fields:
                value = values.get(field)
                if value is None:
                    continue
                existing = ci.unique[field].get(value)
                if existing is not None and existing in deleted:
                    existing = None
                if existing is not None and existing != oid:
                    raise UniqueViolationError(
                        f"{ti.cls.__name__}.{field}={value!r} already belongs to "
                        f"another entity (oid {existing})"
                    )
                key = (ti.cls, field, value)
                prior = seen.get(key)
                if prior is not None and prior != oid:
                    raise UniqueViolationError(
                        f"two entities in this commit both set "
                        f"{ti.cls.__name__}.{field}={value!r}"
                    )
                seen[key] = oid

    def check_hashable(self, entries: list[tuple[int, TypeInfo, dict[str, Any]]]) -> None:
        """P1 validation: an indexed field holds only what can be a key again after a reload.

        A value that cannot would make every later build of the class's index raise, and with it
        each query and, if the class has a ``Unique`` field, each commit, the repairing one too.
        """
        for _oid, ti, values in entries:
            multivalued = {s.name for s in ti.specs if s.multivalued}
            for field, value in values.items():
                try:
                    keys = value if field in multivalued and value is not None else (value,)
                    for key in keys:
                        hash(list(key) if isinstance(key, tuple) else key)  # a tuple loads as a list
                except TypeError as exc:
                    raise TypeError(
                        f"{ti.cls.__name__}.{field} is an indexed field and cannot hold "
                        f"{value!r}: an index key has to be a hashable scalar"
                    ) from exc

    def check_sorted_temporal(
        self, entries: list[tuple[int, TypeInfo, dict[str, Any]]], deleted: Iterable[int] = ()
    ) -> None:
        """P1 validation: no commit starts a naive/aware datetime mix in a SortedIndex field (#106).

        Raising before the TID is allocated keeps the sequence gapless (invariant 5).
        A mix can already be stored, by a commit before the class was read or from before the field
        was a ``SortedIndex``; its objects stay editable, or nobody could repair it.
        An index is built here only if the commit itself has both, to tell such a stored mix.
        """
        written: dict[tuple[type, str], tuple[TypeInfo, set[bool]]] = {}
        for _oid, ti, values in entries:
            for field in (s.name for s in ti.specs if s.sorted):
                value = values.get(field)
                if isinstance(value, _decimal.Decimal) and value.is_nan():
                    raise ValueError(
                        f"{ti.cls.__name__}.{field} is a SortedIndex field and cannot "
                        "hold Decimal NaN: NaN is not orderable (use None for 'no value')"
                    )
                if isinstance(value, _dt.datetime):
                    written.setdefault((ti.cls, field), (ti, set()))[1].add(
                        value.tzinfo is not None)
        for (cls, field), (ti, conventions) in written.items():
            both = len(conventions) > 1
            ci = self.ensure(ti) if both else self._by_cls.get(cls)
            if ci is None or conventions <= ci.datetime_conventions(field):
                continue
            leaving = BitMap64([*(oid for oid, _, _ in entries), *deleted])
            if both or ci.holds_datetime_outside(field, True not in conventions, leaving):
                raise MixedTemporalIndexError(
                    f"SortedIndex field '{cls.__name__}.{field}' mixes timezone-naive and "
                    "timezone-aware datetimes — they are not mutually orderable; store every value "
                    "with the same convention (aware, e.g. datetime.now(timezone.utc), is "
                    "recommended)"
                )

    def forget(self) -> None:
        """Drop every index, cached ones included: the next use builds it from the records."""
        self._by_cls.clear()
        self._cache_blobs = None
        self._reverse = None
        self._reverse_refs = {}
        self._reverse_blob = None
        self._reverse_refs_dirty = False

    def _invalidate_stale_blob(self, ti: TypeInfo) -> None:
        """Drop the boot-loaded cache blob for a class whose records changed before its build (#71).

        A later ``ensure()`` then rebuilds from current records; a stale blob would resurrect a
        deleted OID or miss a new one.
        """
        if self._cache_blobs is not None:
            self._cache_blobs.pop(ti.typename, None)

    def apply(self, entries: list[tuple[int, TypeInfo, dict[str, Any]]]) -> None:
        """P3: fold a committed batch into every already-built index."""
        if entries and self._reverse is None and self._reverse_blob is not None:
            self._reverse_blob = None  # #63/#71: a write before the reverse index
            #                            materializes makes the cached blob stale
        for oid, ti, values in entries:
            ci = self._by_cls.get(ti.cls)
            if ci is None:
                self._invalidate_stale_blob(ti)  # #71: don't let ensure() load a pre-commit blob
                continue  # not built yet; a later build scans these records
            if values:
                ci.insert(oid, values)
            else:
                ci.extent.add(oid)  # no indexed field, but count() and query() use the extent

    def apply_deletes(self, deletes: list[tuple[int, TypeInfo]]) -> None:
        """P3: drop committed deletions from every already-built index
        (unbuilt indexes scan the post-delete records and never see them).
        """
        for oid, ti in deletes:
            ci = self._by_cls.get(ti.cls)
            if ci is None:
                self._invalidate_stale_blob(ti)  # #71: a stale blob would resurrect the OID
            else:
                ci.remove(oid)

    @property
    def reverse_built(self) -> bool:
        return self._reverse is not None

    def ensure_reverse(self) -> dict[int, BitMap64]:
        """Build the global reverse-reference postings lazily from one scan of all records (#20).

        Same derived-data contract as the forward indexes (invariant 11, ADR-005).
        Unlike ``build_class_indexes`` it is global and decodes every field of every record.
        """
        if self._reverse is not None:
            return self._reverse
        if self._reverse_blob is not None:
            # Served from the cache (#63): no O(corpus) re-harvest of every field
            # of every record. The blob was watermark-validated at boot and would
            # have been invalidated by any commit since (apply/remove_reverse).
            blob = self._reverse_blob
            self._reverse_blob = None
            self._reverse = {t: BitMap64.deserialize(b) for t, b in blob["rev"]}
            self._reverse_refs = {}
            self._reverse_refs_dirty = True  # rebuilt from _reverse on the first fold
            return self._reverse
        rev: dict[int, BitMap64] = {}
        refs: dict[int, BitMap64] = {}
        for cid in self._all_cids():
            for rec in self._scan_type(cid):
                targets = harvest_ref_oids(decode_payload(rec.payload))
                if targets:
                    refs[rec.oid] = BitMap64(targets)
                    for t in targets:
                        rev.setdefault(t, BitMap64()).add(rec.oid)
        self._reverse = rev
        self._reverse_refs = refs
        return rev

    def dump_reverse(self) -> dict[str, Any] | None:
        """Return the built reverse postings (target → referrers) for the sidecar (#63).

        Return None if they were never built this session.
        Only this direction is cached; the referrer → targets memory is rebuilt on the first fold.
        """
        if self._reverse is None:
            return None
        return {"rev": [[t, bm.serialize()] for t, bm in self._reverse.items()]}

    def _rebuild_reverse_refs(self) -> None:
        """Reconstruct the referrer → targets diff memory by inverting the loaded
        ``_reverse`` (target → referrers) — deferred from a cache load to the
        first fold (#63), so a read-only reopen never pays it. No record decode.
        """
        refs: dict[int, BitMap64] = {}
        for target, referrers in (self._reverse or {}).items():
            for referrer in referrers:
                refs.setdefault(referrer, BitMap64()).add(target)
        self._reverse_refs = refs
        self._reverse_refs_dirty = False

    def apply_reverse(self, ref_entries: list[tuple[int, set[int]]]) -> None:
        """P3: fold a committed batch's outgoing refs into the reverse postings,
        diffing old-vs-new per referrer (like the multi-valued index). Skips when
        the reverse index isn't built — a later ``ensure_reverse`` scans these
        now-committed records (spec §5: an unwatched store pays nothing).
        """
        rev = self._reverse
        if rev is None:
            return
        if self._reverse_refs_dirty:  # first fold after a cache load (#63)
            self._rebuild_reverse_refs()
        for referrer, targets in ref_entries:
            old = self._reverse_refs.get(referrer)
            if old is not None:
                for t in old:
                    posting = rev.get(t)
                    if posting is not None:
                        posting.discard(referrer)
            if targets:
                self._reverse_refs[referrer] = BitMap64(targets)
                for t in targets:
                    rev.setdefault(t, BitMap64()).add(referrer)
            else:
                self._reverse_refs.pop(referrer, None)

    def remove_reverse(self, deleted_oids: list[int]) -> None:
        """P3: a committed delete (ADR-003) drops the OID as a *referrer* — its
        outgoing edges vanish from the postings — but KEEPS it as a *target*:
        entities still pointing at the dead OID are now dangling, and
        ``incoming(dead)`` names exactly them (the checked-delete enumeration
        ADR-003 waited for). Skips when the reverse index isn't built.
        """
        if deleted_oids and self._reverse is None and self._reverse_blob is not None:
            self._reverse_blob = None  # #63/#71: a delete before the reverse index
            #                            materializes makes the cached blob stale
        rev = self._reverse
        if rev is None:
            return
        if self._reverse_refs_dirty:  # first fold after a cache load (#63)
            self._rebuild_reverse_refs()
        for d in deleted_oids:
            old = self._reverse_refs.pop(d, None)
            if old is not None:
                for t in old:
                    posting = rev.get(t)
                    if posting is not None:
                        posting.discard(d)


def _range_slice(
    ci: ClassIndexes, field: str, op: str, value: SupportsRichComparison | None
) -> BitMap64:
    """Return the OIDs whose SortedIndex ``field`` key satisfies ``op value`` (ADR-004, #18).

    Bisect the sorted run and union the matching eq postings.
    None and NaN are never in the run, and as a bound they match nothing, as in
    :meth:`Pred.evaluate`.
    """
    acc = BitMap64()
    if value is None or is_unordered(value):
        return acc
    try:
        keys = _keys_in_range(ci.sorted_run(field), op, value)
    except (TypeError, _decimal.InvalidOperation):  # a Decimal NaN bound compares with no key
        if not ci.drop_dead_keys(field):
            raise  # a key that an object holds has another type
        keys = _keys_in_range(ci.sorted_run(field), op, value)
    postings = ci.eq[field]
    for key in keys:
        holders = postings.get(key)
        if holders is not None:
            acc |= holders
    return acc


def _keys_in_range(run: list[Any], op: str, value: SupportsRichComparison) -> list[Any]:
    if op == ">=":
        return run[bisect_left(run, value):]
    if op == ">":
        return run[bisect_right(run, value):]
    if op == "<=":
        return run[:bisect_right(run, value)]
    return run[:bisect_left(run, value)]  # "<"


def readable_bitmap(p: Principal, ci: ClassIndexes) -> BitMap64 | None:
    """Return the OIDs of ``ci``'s extent readable by ``p`` (ADR-008 W3-1), None for root (R9).

    The bitmap twin of :func:`datacrystal._permissions.can_read_row`: owner postings, union
    per held membership the group postings whose read floor is at most that level.
    Only call it for a protected class (zero-cost invariant, #21).
    Iterating just ``p``'s memberships plus the implicit ``WORLD`` one is exact (proof:
    docs/design/ADR-008-permissions-contract.md, "Read surfaces").
    """
    if is_root(p):
        return None
    acc = BitMap64()
    if p.uid != 0:  # R7a: uid 0 is the anonymous principal and owns nothing
        owned = ci.eq["_dc_owner"].get(p.uid)
        if owned is not None:
            acc |= owned
    memberships = dict(p.memberships)
    if WORLD not in memberships:  # the normative implicit world membership
        memberships[WORLD] = VIEWER
    group_postings = ci.eq["_dc_groups"]
    for g, lvl in memberships.items():
        in_group = group_postings.get(g)
        if not in_group:
            continue
        acc |= in_group & _range_slice(ci, "_dc_read_floor", "<=", lvl)
    return acc


_ORDERING_OPS = (">=", ">", "<=", "<")
_STRING_MATCHERS: dict[str, Callable[[str, str], bool]] = {
    "contains": lambda needle, key: needle in key,
    "startswith": lambda needle, key: key.startswith(needle),
}
_STRING_MATCH_OPS = tuple(_STRING_MATCHERS)

_Planned = tuple[BitMap64 | None, Condition | None]


def _matches_string_key(op: str, needle: str, key: object) -> bool:
    """Report whether an index key is a string that contains / starts with ``needle``."""
    if not isinstance(key, str):
        return False
    return _STRING_MATCHERS[op](needle, key)


def _plan_list_field(cond: Pred, ci: ClassIndexes) -> _Planned:
    # Multi-valued (inverted) index (#13): eq[field] keys are the
    # list's elements, so `.contains(x)` is exact element membership
    # — an O(1) posting lookup, no record reads, no residual. ==/in/
    # startswith over a whole list can't be answered from an element
    # index → residual (evaluate() compares the actual list).
    if cond.op == "contains":
        postings = ci.eq[cond.field].get(cond.value)
        return (postings.copy() if postings is not None else BitMap64()), None
    return None, cond


def _holders(postings: dict[Any, BitMap64], value: object) -> BitMap64:
    """Return a fresh bitmap of the OIDs that hold ``value``.

    A NaN key is found by object identity, yet NaN equals nothing.
    """
    found = None if is_nan(value) else postings.get(value)
    return BitMap64() if found is None else found.copy()


def _unique_holders(cond_field: str, value: object, ci: ClassIndexes) -> BitMap64:
    """Return the OIDs that hold ``value`` in a pure-Unique field.

    The map leaves ``None`` out, because it never collides, so its holders are the rest of the
    extent.
    """
    holder = ci.unique[cond_field]
    if value is None:
        return ci.extent - BitMap64(holder.values())
    oid = None if is_nan(value) else holder.get(value)
    return BitMap64() if oid is None else BitMap64([oid])


def _plan_eq_indexed(cond: Pred, ci: ClassIndexes) -> _Planned | None:
    """Answer ``cond`` from the eq postings of an Index / SortedIndex field, or ``None``."""
    if cond.op in _ORDERING_OPS and cond.field in ci.sorted_fields:
        # ADR-004 (#18): the THIRD rule — an ordering comparison on a
        # SortedIndex field answers from the sorted run as a range slice
        # (a `between` is an And of two of these, composed below). Still
        # deterministic and rule-based: no cost model, no plan search.
        return _range_slice(ci, cond.field, cond.op, cond.value), None
    if cond.field in ci.list_fields:
        return _plan_list_field(cond, ci)
    if cond.op == "==":
        return _holders(ci.eq[cond.field], cond.value), None
    if cond.op == "in":
        acc = BitMap64()
        for value in cond.value:
            acc |= _holders(ci.eq[cond.field], value)
        return acc, None
    if cond.op in _STRING_MATCH_OPS:
        # KICKOFF M4: string matching on an indexed field iterates
        # the index's DISTINCT keys and ORs the matching postings —
        # O(distinct values), never a record load.
        acc = BitMap64()
        for key, postings in ci.eq[cond.field].items():
            if _matches_string_key(cond.op, cond.value, key):
                acc |= postings
        return acc, None
    return None


def _plan_unique_only(cond: Pred, ci: ClassIndexes) -> _Planned | None:
    """Answer ``cond`` from the value→oid map of a pure-Unique field, or ``None``.

    A pure-Unique field has no eq postings (#12); ``contains`` / ``startswith`` iterate the
    distinct keys (O(distinct), no record load).
    A Unique+Index or Unique+SortedIndex field is in ``ci.eq`` and takes the other path.
    """
    if cond.op == "==":
        return _unique_holders(cond.field, cond.value, ci), None
    if cond.op == "in":
        acc = BitMap64()
        for value in cond.value:
            acc |= _unique_holders(cond.field, value, ci)
        return acc, None
    if cond.op in _STRING_MATCH_OPS:
        acc = BitMap64()
        for key, oid in ci.unique[cond.field].items():
            if _matches_string_key(cond.op, cond.value, key):
                acc.add(oid)
        return acc, None
    return None


def _plan_pred(cond: Pred, ci: ClassIndexes) -> _Planned:
    if cond.field in ci.eq:
        planned = _plan_eq_indexed(cond, ci)
        if planned is not None:
            return planned
    if cond.field in ci.unique:
        planned = _plan_unique_only(cond, ci)
        if planned is not None:
            return planned
    return None, cond


def _plan_and(cond: And, ci: ClassIndexes) -> _Planned:
    bitmap: BitMap64 | None = None
    residuals: list[Condition] = []
    for part in cond.parts:
        sub_bm, sub_resid = plan(part, ci)
        if sub_bm is not None:
            bitmap = sub_bm if bitmap is None else bitmap & sub_bm
        if sub_resid is not None:
            residuals.append(sub_resid)
    residual: Condition | None
    if not residuals:
        residual = None
    elif len(residuals) == 1:
        residual = residuals[0]
    else:
        residual = And(tuple(residuals))
    return bitmap, residual


def _plan_or(cond: Or, ci: ClassIndexes) -> _Planned:
    branch_bitmaps: list[BitMap64] = []
    for part in cond.parts:
        sub_bm, sub_resid = plan(part, ci)
        if sub_bm is None or sub_resid is not None:
            return None, cond
        branch_bitmaps.append(sub_bm)
    acc = BitMap64()
    for bm in branch_bitmaps:
        acc |= bm
    return acc, None


def plan(cond: Condition, ci: ClassIndexes) -> tuple[BitMap64 | None, Condition | None]:
    """Split a condition into (bitmap candidates, residual predicate).

    ``==`` and ``in_`` on indexed fields resolve to bitmaps; AND combines
    bitmaps and residuals independently; OR uses bitmaps only when every
    branch is fully indexed; everything else stays a residual evaluated on
    hydrated candidates.
    """
    if isinstance(cond, Pred):
        return _plan_pred(cond, ci)
    if isinstance(cond, And):
        return _plan_and(cond, ci)
    if isinstance(cond, Or):
        return _plan_or(cond, ci)
    return None, cond


def _unordered_tail(postings: dict[Any, BitMap64], matched: BitMap64) -> BitMap64:
    """Return the ``matched`` OIDs whose key is None or NaN: last in both directions."""
    tail = BitMap64()
    for key, posting in postings.items():
        if is_unordered(key):
            tail |= posting
    return tail & matched


_NOBODY = BitMap64()  # the holders of a key that is still in a sorted run but in no object


def order_via_index(ci: ClassIndexes, matched: BitMap64, field: str,
                    descending: bool) -> list[int]:
    """Order ``matched`` OIDs by an **indexed** ``field`` straight from its postings (#25).

    No record decode: a ``SortedIndex`` field's keys are already sorted (ADR-004), any other
    indexed field sorts its distinct keys once.
    NULLs and NaN sort last, and OIDs ascend within a key, the tiebreak offset paging requires.
    """
    postings = ci.eq[field]
    if field in ci.sorted_fields:
        keys = list(ci.sorted_run(field))
        if descending:
            keys.reverse()
    else:
        keys = sorted((k for k in postings if not is_unordered(k)), reverse=descending)
    out: list[int] = []
    for key in keys:
        out.extend(postings.get(key, _NOBODY) & matched)
    out.extend(_unordered_tail(postings, matched))
    return out


def windowed_index_order(ci: ClassIndexes, matched: BitMap64, field: str,
                         descending: bool, limit: int | None, offset: int) -> list[int]:
    """Take the ``(offset, limit)`` window of ``matched`` ordered by an **indexed** ``field`` (#66).

    With a ``limit`` it stops after ``offset + limit`` OIDs, O(offset + limit + keys_touched).
    The order equals :func:`order_via_index` sliced, without touching keys past the window.
    NULLs and NaN come last, reached only if ordered keys leave the window unfilled.
    """
    if limit is None:  # no window to stop at → the full order, offset-sliced
        ordered = order_via_index(ci, matched, field, descending)
        return ordered[offset:] if offset else ordered
    stop = offset + limit
    postings = ci.eq[field]
    if field in ci.sorted_fields:
        keys: Iterator[Any] = (reversed(ci.sorted_run(field)) if descending
                               else iter(ci.sorted_run(field)))
    else:
        keys = iter(sorted((k for k in postings if not is_unordered(k)), reverse=descending))
    out: list[int] = []
    for key in keys:
        out.extend(postings.get(key, _NOBODY) & matched)
        if len(out) >= stop:
            return out[offset:stop]
    out.extend(_unordered_tail(postings, matched))  # reached only if the window needs them
    return out[offset:stop]


def iter_oids(bm: BitMap64) -> Iterator[int]:
    return iter(bm)
