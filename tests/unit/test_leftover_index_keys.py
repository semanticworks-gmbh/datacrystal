"""An index key goes when the last object that holds it does, as in an index built afresh.

A key nobody holds any more matches nothing, but a range or an ``order_by`` still compared with
it: the live store raised where a snapshot, whose index never held the key, answered.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

import pytest

import datacrystal as dc


@dc.entity
class Assay:
    """An assay whose lot is a number or a code, with a fee, a time and a weight."""

    number: Annotated[int, dc.Unique]
    lot: Annotated[int | str | None, dc.SortedIndex] = None
    fee: Annotated[Decimal | None, dc.Index] = None
    made: Annotated[datetime | None, dc.SortedIndex] = None
    weight: Annotated[Decimal | None, dc.SortedIndex] = None


A = dc.fields(Assay)
CommitAssays = Callable[..., list[Assay]]


def _delete_all(store: dc.Store, assays: list[Assay]) -> None:
    for assay in assays:
        store.delete(assay)


@pytest.fixture
def commit_assays(store: dc.Store) -> CommitAssays:
    """Return a function that commits one assay per value of a field, numbered from 0, and sorts."""

    def commit(field_name: str, *values: object) -> list[Assay]:
        assays = [Assay(number) for number in range(len(values))]
        for assay, value in zip(assays, values):
            setattr(assay, field_name, value)
            store.store(assay)
        store.commit()
        for sorted_field in ("lot", "made", "weight"):  # its keys are in order from the first use on
            store.query(Assay, order_by=sorted_field)
        return assays

    return commit


def test_range_of_codes_answers_once_the_last_number_was_changed(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """Given an assay whose lot was the number 7 and is None now
    When the assays with a lot from code "A" on are counted
    Then none counts, without a TypeError from the 7
    """
    (assay,) = commit_assays("lot", 7)
    assay.lot = None
    store.commit()

    assert store.count(A.lot >= "A") == 0


def test_range_from_a_nan_weight_answers_once_the_last_weight_was_removed(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """A Decimal NaN raises InvalidOperation, not TypeError, when it is compared.

    Given an assay whose weight was 1 and is None now
    When the assays from a weight of Decimal NaN on are counted, on the store and on a snapshot
    Then both count none
    """
    (assay,) = commit_assays("weight", Decimal(1))
    assay.weight = None
    store.commit()

    with store.snapshot() as snapshot:
        assert snapshot.count(A.weight >= Decimal("NaN")) == 0
    assert store.count(A.weight >= Decimal("NaN")) == 0


def test_range_of_codes_answers_once_the_last_number_was_deleted(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """Given a deleted assay that was the only one with a number as its lot
    When the assays with a lot from code "A" on are counted
    Then none counts
    """
    (assay,) = commit_assays("lot", 7)
    store.delete(assay)
    store.commit()

    assert store.count(A.lot >= "A") == 0


def test_the_only_lot_can_change_from_a_number_to_a_code(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """Given one assay whose lot is the number 7
    When its lot becomes the code "B"
    Then the range from code "A" on finds it
    """
    (assay,) = commit_assays("lot", 7)

    assay.lot = "B"
    store.commit()

    assert store.count(A.lot >= "A") == 1


def test_order_by_answers_once_the_last_nan_fee_was_changed(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """Given fees 2 and 1 and one that was a Decimal NaN, which has no order, and is None now
    When the assays are queried ordered by fee
    Then the fees come in order and the None last
    """
    *_, assay = commit_assays("fee", Decimal(2), Decimal(1), Decimal("NaN"))
    assay.fee = None
    store.commit()

    ordered = store.query(Assay, order_by="fee")

    assert [found.number for found in ordered] == [1, 0, 2]


def test_aware_time_is_accepted_once_the_last_naive_one_was_deleted(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """Given a deleted assay that was the only one, with a naive time
    When one with an aware time is committed
    Then the commit goes through and the range finds it
    """
    (assay,) = commit_assays("made", datetime(2021, 1, 1))
    store.delete(assay)
    store.commit()
    store.store(Assay(1, made=datetime(2021, 1, 1, tzinfo=UTC)))

    store.commit()

    assert store.count(A.made >= datetime(2020, 1, 1, tzinfo=UTC)) == 1


@pytest.mark.parametrize("first_removed", [5, 47])
def test_range_and_order_hold_after_a_commit_removes_many_keys(
    store: dc.Store, commit_assays: CommitAssays, first_removed: int
) -> None:
    """A few keys stay in the sorted run as leftovers, many are taken out.

    Given 50 assays with the lots 0 to 49
    When all but the first few and the last are deleted, and lot 48 comes back
    Then the ordered lots and a range hold exactly the lots left
    """
    assays = commit_assays("lot", *range(50))
    _delete_all(store, assays[first_removed:49])
    store.commit()
    store.store(Assay(100, lot=48))
    store.commit()

    ordered = store.pluck(Assay, "lot", order_by="lot")

    assert ordered == [*range(first_removed), 48, 49]
    assert store.count(A.lot >= 48) == 2


def test_key_stays_while_another_object_holds_it(
    store: dc.Store, commit_assays: CommitAssays
) -> None:
    """Given two assays of lot 7 and one of lot 8
    When one of lot 7 moves to lot 8
    Then a range up to 7 still finds the other
    """
    assay, *_ = commit_assays("lot", 7, 7, 8)

    assay.lot = 8
    store.commit()

    assert store.count(A.lot <= 7) == 1
    assert store.count(A.lot == 8) == 2
