"""Exhaustive search over the in-place changes of lists and dicts, for the guarantee INV-7.

Every pair of operations runs on a container of an entity that the store holds as CLEAN, on a real
store, once with a commit between the two and once without. Two things are then compared:

- the result in memory with what a builtin ``list`` or ``dict`` does
- the reopened store with the memory of the process that wrote it

Each case has an entity of its own, so one store runs thousands of cases with few commits.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import product
from typing import Any, NamedTuple

import datacrystal as dc

StoreFactory = Callable[[], dc.Store]
Commit = Callable[[], object]
Operation = Callable[[Any, Commit], object]
"""Change a container; ``commit`` lets an argument commit the store half way."""


class Compartment(NamedTuple):
    """A named place inside a drawer."""

    label: str
    contents: object


@dc.entity
class Drawer:
    """A drawer of the mineral cabinet."""

    contents: Any = None
    spare: Any = None


@dc.entity(frozen=True)
class SealedDrawer:
    """A drawer nobody may change."""

    contents: Any = None


def _committing(items: list[Any], commit: Commit) -> Iterator[Any]:
    """Yield the items and commit after each one, as an import that commits while it reads."""
    for item in items:
        yield item
        commit()


class _CommittingList(list[Any]):
    """A list that commits after each item of its first read, as one that loads its items."""

    def __init__(self, items: list[Any], commit: Commit) -> None:
        super().__init__(items)
        self._commit: Commit | None = commit

    def __iter__(self) -> Iterator[Any]:
        items = super().__iter__()
        commit, self._commit = self._commit, None
        return items if commit is None else _committing(list(items), commit)


def _failing(items: list[Any]) -> Iterator[Any]:
    yield from items
    raise LookupError("the source broke off")


def _committing_key(commit: Commit) -> Callable[[Any], Any]:
    def key(item: object) -> str:
        commit()
        return repr(item)

    return key


def _failing_key(item: object) -> str:
    if item == 1:
        raise LookupError("no key for 1")
    return repr(item)


def _change_inner(container: Any, position: int) -> None:  # noqa: ANN401 - a list or a dict
    """Append to one of the lists directly inside the container, however it got there.

    Only one: a second, tracked list would mark the owner and hide that this one does not.
    """
    items = container.values() if isinstance(container, dict) else container
    [item for item in items if isinstance(item, list)][position].append(6)


def _set(container: Any, key: object, value: object) -> None:  # noqa: ANN401 - a list or a dict
    container[key] = value


def _delete(container: Any, key: object) -> None:  # noqa: ANN401 - a list or a dict
    del container[key]


def _add(container: Any, other: object) -> None:  # noqa: ANN401 - a list
    container += other


def _multiply(container: Any, count: int) -> None:  # noqa: ANN401 - a list
    container *= count


def _merge(container: Any, other: object) -> None:  # noqa: ANN401 - a dict
    container |= other


LIST_OPERATIONS: dict[str, Operation] = {
    "append": lambda c, _: c.append(4),
    "append a list": lambda c, _: c.append([4]),
    "append a list that commits": lambda c, commit: c.append(_CommittingList([4], commit)),
    "extend": lambda c, _: c.extend((4, [5])),
    "extend with itself": lambda c, _: c.extend(c),
    "extend, argument commits": lambda c, commit: c.extend(_committing([4, [5]], commit)),
    "extend, argument fails": lambda c, _: c.extend(_failing([4, 5])),
    "+=": lambda c, _: _add(c, [4, [5]]),
    "+= itself": lambda c, _: _add(c, c),
    "*= 2": lambda c, _: _multiply(c, 2),
    "*= 0": lambda c, _: _multiply(c, 0),
    "insert": lambda c, _: c.insert(0, [4]),
    "insert a list that commits": lambda c, commit: c.insert(0, _CommittingList([4], commit)),
    "remove": lambda c, _: c.remove(1),
    "pop": lambda c, _: c.pop(),
    "pop(0)": lambda c, _: c.pop(0),
    "pop past the end": lambda c, _: c.pop(99),
    "clear": lambda c, _: c.clear(),
    "sort": lambda c, _: c.sort(),
    "sort, reversed by key": lambda c, _: c.sort(key=repr, reverse=True),
    "sort, key commits": lambda c, commit: c.sort(key=_committing_key(commit)),
    "sort, key fails": lambda c, _: c.sort(key=_failing_key),
    "reverse": lambda c, _: c.reverse(),
    "set an item": lambda c, _: _set(c, 0, [4]),
    "set an item to a list that commits": lambda c, commit: _set(
        c, 0, _CommittingList([4], commit)
    ),
    "set past the end": lambda c, _: _set(c, 99, 4),
    "set a slice": lambda c, _: _set(c, slice(0, 1), (4, [5])),
    "set a slice, argument commits": lambda c, commit: _set(
        c, slice(0, 1), _committing([4, [5]], commit)
    ),
    "set a slice, argument fails": lambda c, _: _set(c, slice(0, 1), _failing([4])),
    "set a stepped slice": lambda c, _: _set(c, slice(None, None, 2), (7, [8])),
    "delete an item": lambda c, _: _delete(c, 0),
    "delete past the end": lambda c, _: _delete(c, 99),
    "delete a slice": lambda c, _: _delete(c, slice(0, 2)),
    "change the first inner list": lambda c, _: _change_inner(c, 0),
    "change the last inner list": lambda c, _: _change_inner(c, -1),
}

DICT_OPERATIONS: dict[str, Operation] = {
    "set a key": lambda c, _: _set(c, "a", 4),
    "set a new key to a list": lambda c, _: _set(c, "c", [4]),
    "set a key to a list that commits": lambda c, commit: _set(
        c, "a", _CommittingList([4], commit)
    ),
    "set an unhashable key": lambda c, _: _set(c, [], 4),
    "delete a key": lambda c, _: _delete(c, "a"),
    "delete a missing key": lambda c, _: _delete(c, "missing"),
    "pop": lambda c, _: c.pop("a"),
    "pop a missing key": lambda c, _: c.pop("missing", None),
    "popitem": lambda c, _: c.popitem(),
    "clear": lambda c, _: c.clear(),
    "update": lambda c, _: c.update({"a": 4, "c": [5]}),
    "update by keyword": lambda c, _: c.update(c=[4]),
    "update with itself": lambda c, _: c.update(c),
    "update, argument commits": lambda c, commit: c.update(
        _committing([("a", 4), ("c", [5])], commit)
    ),
    "update to a list that commits": lambda c, commit: c.update(a=_CommittingList([4], commit)),
    "update, argument fails": lambda c, _: c.update(_failing([("a", 4)])),
    "|=": lambda c, _: _merge(c, {"a": 4, "c": [5]}),
    "|=, argument commits": lambda c, commit: _merge(
        c, _committing([("a", 4), ("c", [5])], commit)
    ),
    "setdefault": lambda c, _: c.setdefault("c", [4]),
    "setdefault to a list that commits": lambda c, commit: c.setdefault(
        "c", _CommittingList([4], commit)
    ),
    "setdefault of a known key": lambda c, _: c.setdefault("a", 4),
    "change the first inner list": lambda c, _: _change_inner(c, 0),
    "change the last inner list": lambda c, _: _change_inner(c, -1),
}


READ_ONLY_METHODS = {
    "list": {
        "__new__", "__repr__", "__hash__", "__getattribute__", "__lt__", "__le__", "__eq__",
        "__ne__", "__gt__", "__ge__", "__iter__", "__len__", "__getitem__", "__contains__",
        "__reversed__", "__sizeof__", "__class_getitem__", "__doc__", "copy", "__add__",
        "__mul__", "__rmul__", "index", "count",
    },
    "dict": {
        "__new__", "__repr__", "__hash__", "__getattribute__", "__lt__", "__le__", "__eq__",
        "__ne__", "__gt__", "__ge__", "__iter__", "__len__", "__getitem__", "__contains__",
        "__reversed__", "__sizeof__", "__class_getitem__", "__doc__", "copy", "__or__",
        "__ror__", "fromkeys", "get", "keys", "items", "values",
    },
}
"""What a builtin offers that changes nothing; the persistent class must override the rest."""


class Kind(NamedTuple):
    """One container type: a start value, as a builtin, and what is done to it."""

    start: Any
    operations: dict[str, Operation]


LISTS = Kind([3, 1, [2]], LIST_OPERATIONS)
DICTS = Kind({"a": 1, "b": [2]}, DICT_OPERATIONS)


class Place(NamedTuple):
    """Where in a field the container sits."""

    fill: Callable[[Any], object]
    find: Callable[[Any], Any]


PLACES: dict[str, Place] = {
    "field": Place(lambda c: c, lambda field: field),
    "in a list": Place(lambda c: [0, c], lambda field: field[1]),
    "in a dict in a list": Place(lambda c: [{"in": c}], lambda field: field[0]["in"]),
    "in a tuple": Place(lambda c: (0, c), lambda field: field[1]),
    "in a named tuple": Place(lambda c: Compartment("top", c), lambda field: field[1]),
}


Move = Callable[[Drawer, Drawer], Any]
"""Take the container out of its field or into a second one; return the container to change."""


def _replaced(drawer: Drawer, _: Drawer) -> object:
    container, drawer.contents = drawer.contents, None
    return container


def _moved_to_another_field(drawer: Drawer, _: Drawer) -> object:
    drawer.spare, drawer.contents = drawer.contents, None
    return drawer.spare


def _held_by_two_fields(drawer: Drawer, _: Drawer) -> object:
    drawer.spare = drawer.contents
    return drawer.contents


def _taken_out_and_put_back(drawer: Drawer, _: Drawer) -> object:
    drawer.contents = [drawer.contents]
    container = drawer.contents.pop()
    drawer.contents.append(container)
    return container


def _given_to_another_owner(drawer: Drawer, other: Drawer) -> object:
    other.contents = drawer.contents
    return other.contents


def _kept_after_giving_it_away(drawer: Drawer, other: Drawer) -> object:
    other.contents = [drawer.contents]
    return drawer.contents


MOVES: dict[str, Move] = {
    "replaced in its field": _replaced,
    "moved to another field": _moved_to_another_field,
    "held by two fields": _held_by_two_fields,
    "taken out and put back": _taken_out_and_put_back,
    "given to another owner": _given_to_another_owner,
    "kept after giving it away": _kept_after_giving_it_away,
}


@dataclass(slots=True)
class _Case:
    """A container and the operations to run on it."""

    name: str
    container: Any
    steps: list[Operation]


def lost_changes(open_store: StoreFactory, kind: Kind, *, reopen_first: bool) -> list[str]:
    """Return every pair of operations, in every place, after which memory or disk is wrong."""
    histories = list(product(PLACES, product(kind.operations, repeat=2)))
    findings: list[str] = []
    for commit_between in (True, False):
        store = open_store()
        store.root = [_drawer(place, kind) for place, _ in histories]
        store.commit()
        if reopen_first:
            store.close()
            store = open_store()
        cases = [
            _Case(f"{place}: {first}, then {second} (commit between: {commit_between})",
                  PLACES[place].find(drawer.contents),
                  [kind.operations[first], kind.operations[second]])
            for drawer, (place, (first, second)) in zip(store.root, histories, strict=True)
        ]
        findings += _wrong_results(cases, store.commit, commit_between=commit_between)
        findings += _wrong_on_disk(open_store, store, [case.name for case in cases])
    return findings


def lost_single_changes(open_store: StoreFactory, kind: Kind) -> list[str]:
    """Return every single operation on a container of a field after which something is wrong."""
    return lost_changes_after_a_move(open_store, kind, {"stays": lambda drawer, _: drawer.contents})


def lost_changes_after_a_move(
    open_store: StoreFactory, kind: Kind, moves: dict[str, Move] = MOVES
) -> list[str]:
    """Return every move and operation after which memory or disk is wrong for either owner."""
    names = list(product(moves, kind.operations))
    store = open_store()
    store.root = [_drawer("field", kind) for _ in names] + [Drawer() for _ in names]
    store.commit()
    cases = [
        _Case(f"{move}: {name}", moves[move](drawer, other), [kind.operations[name]])
        for drawer, other, (move, name) in zip(
            store.root[:len(names)], store.root[len(names):], names, strict=True
        )
    ]
    store.commit()
    findings = _wrong_results(cases, store.commit, commit_between=True)
    return findings + _wrong_on_disk(open_store, store, [case.name for case in cases] * 2)


def _drawer(place: str, kind: Kind) -> Drawer:
    return Drawer(contents=PLACES[place].fill(copy.deepcopy(kind.start)))


def _wrong_results(cases: list[_Case], commit: Commit, *, commit_between: bool) -> list[str]:
    """Run every step of the cases; return where a builtin list or dict does something else."""
    if not commit_between:
        return [finding for case in cases for step in case.steps
                for finding in _wrong_result(case, step, commit)]
    findings: list[str] = []
    for steps in zip(*(case.steps for case in cases), strict=True):
        for case, step in zip(cases, steps, strict=True):
            findings += _wrong_result(case, step, commit)
        commit()
    return findings


def _wrong_result(case: _Case, step: Operation, commit: Commit) -> list[str]:
    model = plain(case.container)
    expected = error_of(step, model, lambda: None)
    raised = error_of(step, case.container, commit)
    if raised is not expected:
        return [f"{case.name}: raised {raised}, a builtin {expected}"]
    if expected is None and plain(case.container) != model:
        return [f"{case.name}: {plain(case.container)}, a builtin {model}"]
    return []


def _wrong_on_disk(open_store: StoreFactory, store: dc.Store, names: list[str]) -> list[str]:
    """Commit and reopen; return the drawers whose record is not what the writer had in memory."""
    store.commit()
    in_memory = [plain((drawer.contents, drawer.spare)) for drawer in store.root]
    store.close()
    reopened = open_store()
    on_disk = [plain((drawer.contents, drawer.spare)) for drawer in reopened.root]
    reopened.close()
    return [
        f"{name}: {there} on disk, {here} in memory"
        for name, here, there in zip(names, in_memory, on_disk, strict=True)
        if here != there
    ]


def unsealed_changes(open_store: StoreFactory, kind: Kind, *, reopen_first: bool) -> list[str]:
    """Return every operation that changes a frozen owner's container or fails to be refused."""
    names = list(product(PLACES, kind.operations))
    store = open_store()
    store.root = [SealedDrawer(contents=_drawer(place, kind).contents) for place, _ in names]
    store.commit()
    if reopen_first:
        store.close()
        store = open_store()
    findings: list[str] = []
    for drawer, (place, name) in zip(store.root, names, strict=True):
        container = PLACES[place].find(drawer.contents)
        model = copy.deepcopy(kind.start)
        by_itself = error_of(kind.operations[name], model, lambda: None)
        raised = error_of(kind.operations[name], container, store.commit)
        if plain(container) != kind.start:
            findings.append(f"{place}: {name}: changed to {plain(container)}")
        if model != kind.start and raised not in (dc.FrozenEntityError, by_itself):
            findings.append(f"{place}: {name}: raised {raised}")
    store.close()
    return findings


def extend_marked_too_early(self: list[Any], items: Iterator[Any]) -> None:
    """Extend as before 2026-12-31: mark the owner dirty, then read the argument."""
    self.append(None)
    list.pop(self)
    list.extend(self, items)


def unguarded_methods(builtin: type, persistent: type) -> set[str]:
    """Return the methods of the builtin that may change it and that the subclass inherits."""
    return set(vars(builtin)) - READ_ONLY_METHODS[builtin.__name__] - set(vars(persistent))


def append_unwrapped(self: list[Any], item: object) -> None:
    """Append and mark the owner, but leave a list among the items a builtin one."""
    self.reverse()
    self.reverse()
    list.append(self, item)


def error_of(operation: Operation, container: object, commit: Commit) -> type[Exception] | None:
    """Run the operation; return the type of what it raised."""
    try:
        operation(container, commit)
    except Exception as error:  # noqa: BLE001 - which one it raises is the result
        return type(error)
    return None


def plain(value: object, seen: dict[int, object] | None = None) -> Any:  # noqa: ANN401 - as nested as the value
    """Return the value as builtin lists and dicts; a tuple is stored as a list.

    A container that occurs twice stays one object, as after ``*= 2``.
    """
    seen = {} if seen is None else seen
    if id(value) in seen:
        return seen[id(value)]
    if isinstance(value, dict):
        copied: dict[Any, object] = {}
        seen[id(value)] = copied
        copied.update({key: plain(item, seen) for key, item in value.items()})
        return copied
    if isinstance(value, (list, tuple)):
        items: list[object] = []
        seen[id(value)] = items
        items.extend(plain(item, seen) for item in value)
        return items
    return value
