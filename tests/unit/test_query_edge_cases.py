"""One answer on every read surface for the values an index or a residual sees differently.

``None`` in a field that is only ``dc.Unique``, NaN in a sorted index, and references: a live
entity holds a ``Lazy`` handle where a decoded record and a snapshot view hold tokens.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import field
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import pytest

import datacrystal as dc

NAN = math.nan


@dc.entity
class Mine:
    """A mine a sample was taken from."""

    name: Annotated[str, dc.Unique]


@dc.entity
class Sample:
    """A sample with an optional label, a graded mass and references to mines."""

    number: Annotated[int, dc.Unique]
    label: Annotated[str | None, dc.Unique] = None
    mass: Annotated[float | None, dc.SortedIndex] = None
    purity: Annotated[float | None, dc.Index] = None
    mine: dc.Lazy[Mine] | None = None
    visited: list[dc.Lazy[Mine]] = field(default_factory=list)
    size: Any = None  # Any on purpose: a tuple is stored as a list
    photo: Annotated[bytes | None, dc.Blob] = None


class Grade(Enum):
    """The grade of a sample, a plain Enum: a record holds the value of its member."""

    FINE = "fine"


# A value and the plain one its record holds.
STORED_FORMS: dict[str, tuple[object, object]] = {
    "enum": (Grade.FINE, "fine"),
    "uuid": (UUID(int=1), "00000000-0000-0000-0000-000000000001"),
    "timedelta": (timedelta(days=2), "P2D"),
    "list of enums": ([Grade.FINE], ["fine"]),
}
NAN_CONTAINERS: dict[str, object] = {"list": [NAN], "dict": {"depth": NAN}}

S = dc.fields(Sample)
Find = Callable[[dc.Store, dc.Condition], list[int]]


def _by_query(store: dc.Store, condition: dc.Condition) -> list[int]:
    return [sample.number for sample in store.query(condition)]


def _by_query_iter(store: dc.Store, condition: dc.Condition) -> list[int]:
    return [sample.number for sample in store.query_iter(condition)]


def _by_pluck(store: dc.Store, condition: dc.Condition) -> list[int]:
    return store.pluck(condition, "number")


def _by_snapshot(store: dc.Store, condition: dc.Condition) -> list[int]:
    with store.snapshot() as snapshot:
        return [view.number for view in snapshot.query(condition)]


@pytest.fixture(params=[_by_query, _by_query_iter, _by_pluck, _by_snapshot])
def find(request: pytest.FixtureRequest) -> Find:
    """Return one of the read surfaces, as a function to the numbers of the matching samples."""
    return request.param


@pytest.fixture
def tray(store: dc.Store) -> dc.Store:
    """Commit samples 1 (labelled, from Tsumeb), 2 (from Bou Azzer) and 3 (bare)."""
    tsumeb, bou_azzer = Mine(name="Tsumeb"), Mine(name="Bou Azzer")
    store.root = [
        Sample(1, label="holotype", mine=dc.Lazy.of(tsumeb), visited=[dc.Lazy.of(tsumeb)],
               size=(3, 4)),
        Sample(2, mine=dc.Lazy.of(bou_azzer)),
        Sample(3),
    ]
    store.commit()
    return store


@pytest.fixture
def nan_tray(store: dc.Store) -> dc.Store:
    """Commit samples 1 to 4 with mass, purity and size 5.0, NaN, 1.0 and None."""
    store.root = [
        Sample(1, mass=5.0, purity=5.0, size=5.0),
        Sample(2, mass=NAN, purity=NAN, size=NAN),
        Sample(3, mass=1.0, purity=1.0, size=1.0),
        Sample(4),
    ]
    store.commit()
    return store


def _tsumeb(store: dc.Store) -> Mine:
    (mine,) = store.query(dc.fields(Mine).name == "Tsumeb")
    return mine


def _photo_handle(store: dc.Store) -> Any:  # noqa: ANN401 - the field is declared as bytes
    (sample,) = store.query(S.number == 1)
    return sample.photo


# -- None in a field that is only Unique -------------------------------------------


def test_none_is_found_in_a_unique_field(tray: dc.Store, find: Find) -> None:
    """Given samples 2 and 3 without a label, a field that is only Unique
    When the samples whose label is None are read
    Then they are 2 and 3
    """
    assert find(tray, S.label == None) == [2, 3]  # noqa: E711


def test_none_among_the_values_of_in_is_found_in_a_unique_field(
    tray: dc.Store, find: Find
) -> None:
    """Given sample 1 labelled holotype and samples 2 and 3 without a label
    When the samples whose label is holotype or None are read
    Then they are all three
    """
    assert find(tray, S.label.in_(["holotype", None])) == [1, 2, 3]


def test_none_in_a_unique_field_is_answered_from_the_index(tray: dc.Store) -> None:
    """Given samples 2 and 3 without a label
    When the condition label == None is explained
    Then the index names exactly the two, with nothing left to evaluate
    """
    plan = tray.explain(S.label == None)  # noqa: E711

    assert plan.residual is None
    assert plan.candidates == 2


# -- references --------------------------------------------------------------------


def test_lazy_field_equals_the_entity_it_points_to(tray: dc.Store, find: Find) -> None:
    """Given sample 1 with a Lazy reference to Tsumeb
    When the samples whose mine is the entity Tsumeb are read
    Then sample 1 is found
    """
    assert find(tray, S.mine == _tsumeb(tray)) == [1]


def test_lazy_field_equals_another_handle_to_its_target(tray: dc.Store, find: Find) -> None:
    """Given sample 1 with a Lazy reference to Tsumeb
    When the samples whose mine is a new handle to Tsumeb are read
    Then sample 1 is found
    """
    assert find(tray, S.mine == dc.Lazy.of(_tsumeb(tray))) == [1]


def test_lazy_field_equals_the_ref_that_pluck_returned(tray: dc.Store, find: Find) -> None:
    """Given the Ref of Tsumeb as pluck returns it for sample 1
    When the samples whose mine is that Ref are read
    Then sample 1 is found
    """
    (ref,) = tray.pluck(S.number == 1, "mine")

    assert find(tray, S.mine == ref) == [1]


def test_lazy_field_differs_from_every_other_entity(tray: dc.Store, find: Find) -> None:
    """Given samples 2 and 3 that do not point to Tsumeb
    When the samples whose mine is not Tsumeb are read
    Then they are 2 and 3
    """
    assert find(tray, S.mine != _tsumeb(tray)) == [2, 3]


def test_in_finds_a_lazy_field_among_entities(tray: dc.Store, find: Find) -> None:
    """Given sample 1 from Tsumeb and sample 3 without a mine
    When the samples whose mine is Tsumeb or None are read
    Then they are 1 and 3
    """
    assert find(tray, S.mine.in_([_tsumeb(tray), None])) == [1, 3]


def test_list_of_references_equals_a_list_of_entities(tray: dc.Store, find: Find) -> None:
    """Given sample 1 that visited Tsumeb only
    When the samples whose visited mines are the list of the entity Tsumeb are read
    Then sample 1 is found
    """
    assert find(tray, S.visited == [_tsumeb(tray)]) == [1]


def test_entity_that_was_never_stored_matches_nothing(tray: dc.Store, find: Find) -> None:
    """Given a mine that was never stored
    When the samples of that mine are read
    Then there are none
    """
    assert find(tray, S.mine == Mine(name="Tsumeb")) == []


def test_buffered_reference_to_a_new_entity_does_not_stop_a_query(tray: dc.Store) -> None:
    """Given sample 1 moved to a mine that is not stored yet
    When the samples of Tsumeb are queried before the commit
    Then the query sees the buffered edit and finds none
    """
    (sample,) = tray.query(S.number == 1)
    sample.mine = dc.Lazy.of(Mine(name="Laurion"))

    assert tray.query(S.mine == _tsumeb(tray)) == []


def test_condition_on_a_reference_holds_for_an_ordered_query(tray: dc.Store) -> None:
    """Given samples 2 and 3 that do not point to Tsumeb
    When the samples whose mine is not Tsumeb are queried, highest number first
    Then they are 3 and 2
    """
    ordered = tray.query(S.mine != _tsumeb(tray), order_by=("number", "desc"))

    assert [sample.number for sample in ordered] == [3, 2]


def test_blob_field_equals_the_handle_it_hydrates_to(store: dc.Store, find: Find) -> None:
    """Given sample 1 with a photo, a field stored out of line
    When the samples whose photo is the handle of sample 1 are read
    Then sample 1 is found
    """
    store.root = [Sample(1, photo=b"a photo"), Sample(2, photo=b"another")]
    store.commit()

    assert find(store, S.photo == _photo_handle(store)) == [1]


# -- tuples ------------------------------------------------------------------------


@pytest.mark.parametrize("size", [(3, 4), [3, 4]])
def test_tuple_and_list_are_the_same_stored_value(
    tray: dc.Store, find: Find, size: object
) -> None:
    """Given sample 1 saved with the size (3, 4), which a record holds as a list
    When the samples of that size are read, given as a tuple or as a list
    Then sample 1 is found
    """
    assert find(tray, S.size == size) == [1]


# -- values a record holds in another type -----------------------------------------


@pytest.mark.parametrize("kind", ["enum", "uuid", "timedelta", "list of enums"])
def test_value_equals_the_form_it_is_stored_in(store: dc.Store, find: Find, kind: str) -> None:
    """Given a sample whose size is of a type a record holds as a plain string
    When the samples of that size are read, given as the value or as the string
    Then the sample is found both times, although the live entity still holds the value
    """
    value, stored = STORED_FORMS[kind]
    store.root = [sample := Sample(1, size=value)]
    store.commit()

    assert (find(store, S.size == value), find(store, S.size == stored)) == ([1], [1])
    assert sample.size == value


def test_range_of_durations_is_not_answered_by_their_strings(store: dc.Store) -> None:
    """Given a live sample of ten days, whose stored string P10D sorts before P2D
    When the samples of more than two days are queried
    Then the sample is found
    """
    store.root = [sample := Sample(1, size=timedelta(days=10))]
    store.commit()

    assert store.query(S.size > timedelta(days=2)) == [sample]


# -- NaN ---------------------------------------------------------------------------


def test_range_on_a_sorted_index_skips_nan(nan_tray: dc.Store, find: Find) -> None:
    """Given masses 5.0, NaN, 1.0 and None in a sorted index
    When the samples of at least 2.0 are read
    Then only the one of 5.0 is found
    """
    assert find(nan_tray, S.mass >= 2.0) == [1]


@pytest.mark.parametrize("name", ["mass", "purity"])
def test_nan_equals_nothing_in_an_index(nan_tray: dc.Store, find: Find, name: str) -> None:
    """Given a sample whose indexed mass and purity are NaN
    When the samples equal to that same NaN object are read
    Then there are none, as for a field without an index
    """
    assert find(nan_tray, getattr(S, name) == NAN) == []


@pytest.mark.parametrize("name", ["mass", "purity"])
def test_nan_among_the_values_of_in_finds_nothing(
    nan_tray: dc.Store, find: Find, name: str
) -> None:
    """Given a sample whose indexed mass and purity are NaN, and one of 1.0
    When the samples in [that same NaN object, 1.0] are read
    Then only the one of 1.0 is found
    """
    assert find(nan_tray, getattr(S, name).in_([NAN, 1.0])) == [3]


@pytest.mark.parametrize("container", ["list", "dict"])
def test_nan_inside_a_container_equals_nothing(
    store: dc.Store, find: Find, container: str
) -> None:
    """Given a sample whose size holds a NaN
    When the samples of that size, with that same NaN object, are read
    Then there are none
    """
    size = NAN_CONTAINERS[container]
    store.root = [Sample(1, size=size)]
    store.commit()

    assert find(store, S.size == size) == []


@pytest.mark.parametrize("name", ["mass", "purity", "size"])
def test_nan_sorts_last_with_none_ascending(nan_tray: dc.Store, name: str) -> None:
    """Given samples of 5.0, NaN, 1.0 and None
    When they are ordered by that field, indexed or not, lowest first
    Then NaN and None come last, by ascending oid
    """
    ordered = nan_tray.query(Sample, order_by=(name, "asc"))

    assert [sample.number for sample in ordered] == [3, 1, 2, 4]


@pytest.mark.parametrize("name", ["mass", "purity", "size"])
def test_nan_sorts_last_with_none_descending(nan_tray: dc.Store, name: str) -> None:
    """Given samples of 5.0, NaN, 1.0 and None
    When they are ordered by that field, indexed or not, highest first
    Then NaN and None come last, by ascending oid
    """
    ordered = nan_tray.query(Sample, order_by=(name, "desc"))

    assert [sample.number for sample in ordered] == [1, 3, 2, 4]


def test_nan_sorts_last_behind_a_residual(nan_tray: dc.Store) -> None:
    """Given samples of mass 5.0, NaN, 1.0 and None, none with a mine
    When those without a mine, a condition no index answers, are ordered by mass
    Then NaN and None come last, as on the indexed path
    """
    ordered = nan_tray.query(S.mine == None, order_by="mass")  # noqa: E711

    assert [sample.number for sample in ordered] == [3, 1, 2, 4]


@pytest.mark.parametrize("name", ["mass", "size"])
def test_nan_sorts_last_in_plucked_values(nan_tray: dc.Store, name: str) -> None:
    """Given samples of 5.0, NaN, 1.0 and None in an indexed and in an unindexed field
    When their numbers are plucked ordered by that field, lowest first
    Then NaN and None come last, by ascending oid
    """
    assert nan_tray.pluck(Sample, "number", order_by=name) == [3, 1, 2, 4]


def test_range_skips_nan_in_an_index_loaded_from_the_cache(tmp_path: Path) -> None:
    """Given a store with a NaN mass that wrote its sorted index to the cache at close
    When it is reopened and the samples of at least 2.0 are counted
    Then only the one of 5.0 counts
    """
    with dc.Store.open(tmp_path / "tray") as store:
        store.root = [Sample(1, mass=5.0), Sample(2, mass=NAN), Sample(3, mass=1.0)]
        store.commit()
        store.count(S.mass == 1.0)  # builds the index

    with dc.Store.open(tmp_path / "tray") as reopened:
        assert reopened.count(S.mass >= 2.0) == 1


def test_nan_in_the_values_of_in_does_not_match_itself() -> None:
    """Given a sample whose mass is NaN
    When a condition mass in [that same NaN object] is evaluated on it
    Then it is false, although Python's own "in" finds the object
    """
    assert not S.mass.in_([NAN]).evaluate(Sample(1, mass=NAN))
