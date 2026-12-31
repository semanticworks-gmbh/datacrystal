"""Strategies and replay for the M4 query oracle: a random cabinet history and a random condition.

Small domains, so collisions, misses and None all actually happen.
A reference to a locality is drawn as its name: the oracle compares names, and the store gets the
entity, a new ``Lazy`` handle or a ``Ref`` in its place.
"""

from __future__ import annotations

import math
import operator
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

from hypothesis import strategies as st

import datacrystal as dc
from datacrystal._storage.memory import MemoryBackend


@dc.entity
class OracleLocality:
    """A locality a specimen refers to."""

    name: Annotated[str, dc.Unique]


@dc.entity
class OracleSpecimen:
    """A specimen with a field of every index kind, unindexed ones and references."""

    sid: Annotated[str, dc.Unique]
    quality: Annotated[str | None, dc.Index] = None
    system: Annotated[str | None, dc.Index] = None
    mass: float | None = None
    note: str = ""
    label: Annotated[str | None, dc.Unique] = None
    weight: Annotated[float | None, dc.SortedIndex] = None
    tags: Annotated[list[str], dc.Index] = field(default_factory=list)
    size: Any = None  # Any on purpose: a tuple is stored as a list
    origin: dc.Lazy[OracleLocality] | None = None
    visited: list[dc.Lazy[OracleLocality]] = field(default_factory=list)


S = dc.fields(OracleSpecimen)

SIDS = [f"S{i}" for i in range(12)]
QUALITY = st.sampled_from([None, "A", "B", "C"])
SYSTEM = st.sampled_from([None, "cubic", "trigonal", "monoclinic"])
MASS = st.sampled_from([None, 0.0, 1.5, 7.0, 10.0])
NOTE = st.sampled_from(["", "twin", "twinned cluster", "phantom"])
WEIGHT = st.sampled_from([None, 0.0, 1.5, 7.0, math.nan])
TAGS = st.sampled_from([[], ["cut"], ["cut", "raw"], ["raw", "cut"]])
SIZE = st.sampled_from([None, (1, 2), [1, 2], [2, 1]])
LOCALITIES = ["Tsumeb", "Laurion", "Franklin"]


class Place(str):
    """A locality's name in a condition, and the form in which the store gets it."""

    __slots__ = ("form",)

    form: str


def _place(name: str, form: str) -> Place:
    place = Place(name)
    place.form = form
    return place


FORM = st.sampled_from(["entity", "lazy", "ref"])
ORIGIN = st.one_of(st.none(), st.builds(_place, st.sampled_from(LOCALITIES), FORM))
VISITED = st.lists(st.builds(_place, st.sampled_from(LOCALITIES), FORM), max_size=2)
DOMAIN = {
    "quality": QUALITY,
    "system": SYSTEM,
    "mass": MASS,
    "note": NOTE,
    "weight": WEIGHT,
    "tags": TAGS,
    "size": SIZE,
    "origin": ORIGIN,
    "visited": VISITED,
}

_ORDERING: dict[str, Callable[[Any, Any], Any]] = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


@st.composite
def _rows(draw: st.DrawFn, sid: str) -> dict[str, Any]:
    label = f"label {sid}" if draw(st.booleans()) else None
    return {"sid": sid, "label": label} | {name: draw(values) for name, values in DOMAIN.items()}


@st.composite
def scripts(draw: st.DrawFn) -> list[tuple[Any, ...]]:
    """Draw a cabinet history: upserts, field updates, deletions and interleaved commits."""
    ops: list[tuple[Any, ...]] = []
    for _ in range(draw(st.integers(4, 25))):
        kind = draw(st.sampled_from(["upsert", "upsert", "upsert", "update", "delete", "commit"]))
        sid = draw(st.sampled_from(SIDS))
        if kind == "upsert":
            ops.append(("upsert", draw(_rows(sid))))
        elif kind == "update":
            name = draw(st.sampled_from(sorted(DOMAIN)))
            ops.append(("update", sid, name, draw(DOMAIN[name])))
        elif kind == "delete":
            ops.append(("delete", sid))
        else:
            ops.append(("commit",))
    return ops


@dataclass
class Question:
    """A condition in two readings: over plain rows, and over a store's own localities."""

    build: Callable[[Callable[[Any], Any]], dc.Condition]

    @property
    def over_rows(self) -> dc.Condition:
        """Return the condition with every locality as its name."""
        return self.build(_recorded)

    def __repr__(self) -> str:
        """Show the condition, for the report of a counterexample."""
        return f"<Question {self.over_rows!r}>"


def _recorded(value: Any) -> Any:  # noqa: ANN401 - any field value or literal
    """Return the value as a record holds it: a tuple is a list there."""
    return list(value) if isinstance(value, tuple) else value


NUMBERS = ("mass", "weight")
STRINGS = ("sid", "label", "quality", "system", "note", "tags")
NEEDLES = {
    "contains": st.sampled_from(["", "A", "cu", "cut", "tri", "win", "S1", "x", "twin"]),
    "startswith": st.sampled_from(["", "A", "cu", "tri", "twin", "S", "S1", "x", "label"]),
}


def _literals(name: str) -> st.SearchStrategy[Any]:
    if name == "sid":
        return st.sampled_from(SIDS)
    if name == "label":
        return st.sampled_from([None, None, "label S1", "label S2"])
    if name in NUMBERS:
        return DOMAIN[name] | st.just(3.3)
    return DOMAIN[name]


@st.composite
def _predicates(draw: st.DrawFn) -> Question:
    name = draw(st.sampled_from(["sid", "label", *sorted(DOMAIN)]))
    expr = getattr(S, name)
    ops = ["==", "!=", "in"]
    if name in NUMBERS:
        ops += ["<", "<=", ">", ">="]
    if name in STRINGS:
        ops += ["contains", "startswith"]
    op = draw(st.sampled_from(ops))
    if op in NEEDLES:
        needle = draw(NEEDLES[op])
        return Question(lambda _resolve: getattr(expr, op)(needle))
    if op == "in":
        values = draw(st.lists(_literals(name), min_size=0, max_size=3))
        return Question(lambda resolve: expr.in_([resolve(value) for value in values]))
    literal = draw(_literals(name))
    return Question(lambda resolve: _ORDERING[op](expr, resolve(literal)))


def _both(pair: tuple[Question, Question]) -> Question:
    return Question(lambda resolve: pair[0].build(resolve) & pair[1].build(resolve))


def _either(pair: tuple[Question, Question]) -> Question:
    return Question(lambda resolve: pair[0].build(resolve) | pair[1].build(resolve))


def _negated(question: Question) -> Question:
    return Question(lambda resolve: ~question.build(resolve))


def _combined(kids: st.SearchStrategy[Question]) -> st.SearchStrategy[Question]:
    pairs = st.tuples(kids, kids)
    return st.one_of(pairs.map(_both), pairs.map(_either), kids.map(_negated))


questions = st.recursive(_predicates(), _combined, max_leaves=5)

@dataclass
class CabinetHistory:
    """A committed store and the plain rows a brute-force sweep expects in it."""

    store: dc.Store
    rows: dict[str, dict[str, Any]]
    localities: dict[str, OracleLocality]

    def asks(self, question: Question) -> dc.Condition:
        """Return the condition over this store's own localities."""
        return question.build(self._own)

    def _own(self, literal: Any) -> Any:  # noqa: ANN401 - any literal of a condition
        if isinstance(literal, list):
            return [self._own(item) for item in literal]
        if not isinstance(literal, Place):
            return literal
        locality = self.localities[literal]
        if literal.form == "entity":
            return locality
        if literal.form == "lazy":
            return dc.Lazy.of(locality)
        return dc.Ref(self.store.store(locality))


@contextmanager
def replayed(
    ops: list[tuple[Any, ...]], backend: str, *, reopened: bool
) -> Generator[CabinetHistory]:
    """Replay a script on a scratch store, commit, yield it with its oracle rows.

    ``reopened`` yields the store of a new session, whose entities come from the records.
    """
    with tempfile.TemporaryDirectory() as directory:
        open_store = _opener(Path(directory), backend)
        history = _replay(open_store(), ops)
        if reopened:
            history.store.close()
            store = open_store()
            history = CabinetHistory(store, history.rows, _localities_of(store))
        try:
            yield history
        finally:
            history.store.close()


def _opener(directory: Path, backend: str) -> Callable[[], dc.Store]:
    if backend == "sqlite":
        return lambda: dc.Store.open(directory / "store", durability="never")
    memory = MemoryBackend()
    return lambda: dc.Store._from_backend(memory)


def _localities_of(store: dc.Store) -> dict[str, OracleLocality]:
    return {locality.name: locality for locality in store.query(OracleLocality)}


def _stored(name: str, value: Any, localities: dict[str, OracleLocality]) -> Any:  # noqa: ANN401 - any field value
    """Return the value an entity gets for an oracle row's value."""
    if name == "origin" and value is not None:
        return dc.Lazy.of(localities[value])
    if name == "visited" and value is not None:
        return [dc.Lazy.of(localities[item]) for item in value]
    return value


def _replay(store: dc.Store, ops: list[tuple[Any, ...]]) -> CabinetHistory:
    localities = {name: OracleLocality(name=name) for name in LOCALITIES}
    for locality in localities.values():
        store.store(locality)
    live: dict[str, Any] = {}  # sid -> canonical live entity
    rows: dict[str, dict[str, Any]] = {}  # sid -> expected field values (the oracle)
    for op in ops:
        if op[0] == "upsert":
            row = op[1]
            values = {name: _stored(name, value, localities) for name, value in row.items()}
            live[row["sid"]] = store.upsert(OracleSpecimen(**values), key="sid")
            rows[row["sid"]] = {name: _recorded(value) for name, value in row.items()}
        elif op[0] == "update":
            _, sid, name, value = op
            if sid in live:
                setattr(live[sid], name, _stored(name, value, localities))
                rows[sid][name] = _recorded(value)
        elif op[0] == "delete":
            if op[1] in live:
                store.delete(live.pop(op[1]))
                del rows[op[1]]
        else:
            store.commit()
    store.commit()  # normalize: committed state == oracle state
    return CabinetHistory(store, rows, localities)


def matching_sids(rows: dict[str, dict[str, Any]], question: Question) -> set[str]:
    """Return the sids whose plain row satisfies the condition, by brute-force sweep."""
    condition = question.over_rows
    return {sid for sid, row in rows.items() if condition.evaluate(_plain(row))}


def _plain(row: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(**row)


def referrers(rows: dict[str, dict[str, Any]], name: str) -> set[str]:
    """Return the sids whose row names the locality, as origin or among the visited ones."""
    return {sid for sid, row in rows.items() if name == row["origin"] or name in row["visited"]}


def labelled(rows: dict[str, dict[str, Any]], label: str) -> str | None:
    """Return the sid of the row with this label, or None."""
    return next((sid for sid, row in rows.items() if row["label"] == label), None)
