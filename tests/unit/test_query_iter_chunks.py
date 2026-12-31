"""How much ``query_iter`` loads at a time: a chunk is limited in records and in bytes."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import islice
from typing import Annotated

import pytest

import datacrystal as dc
from datacrystal._storage.memory import MemoryBackend
from tests.fitness._counting_backend import CountingBackend

MIB = 1 << 20


@dc.entity
class Scan:
    """A scan of a specimen, kept in its record as text."""

    number: Annotated[int, dc.Unique]
    pixels: str = ""
    kept: bool = True




def _stock(store: dc.Store, sizes: list[int]) -> None:
    for number, size in enumerate(sizes):
        store.store(Scan(number, pixels="x" * size))
    store.commit()


def _reject(store: dc.Store, numbers: range) -> None:
    for scan in store.get_many(Scan, number=numbers):
        scan.kept = False
    store.commit()


def _numbers(scans: Iterable[Scan]) -> list[int]:
    return [scan.number for scan in scans]


@pytest.fixture
def counting() -> Iterator[tuple[dc.Store, CountingBackend]]:
    """Return an empty store and the backend that counts the records it loads."""
    backend = CountingBackend(MemoryBackend())
    store = dc.Store._from_backend(backend)
    yield store, backend
    store.close()


def test_first_pull_loads_a_few_large_records(
    counting: tuple[dc.Store, CountingBackend],
) -> None:
    """Given 40 scans of 1 MiB each
    When the first one is pulled
    Then the records loaded are the 8 that fill the 8 MiB of a chunk
    """
    store, backend = counting
    _stock(store, [MIB] * 40)

    first = next(store.query_iter(Scan))

    assert first.number == 0
    assert backend.records_loaded == 8


def test_first_pull_loads_a_full_chunk_of_small_records(
    counting: tuple[dc.Store, CountingBackend],
) -> None:
    """Given 9_000 scans without pixels
    When the first one is pulled
    Then 8_192 records are loaded, as before the limit in bytes
    """
    store, backend = counting
    _stock(store, [0] * 9_000)

    next(store.query_iter(Scan))

    assert backend.records_loaded == 8_192


@pytest.mark.parametrize(
    ("small", "large", "pixels", "most_loaded"), [(1, 100, 1_048_576, 20), (400, 2_000, 20_480, 1_000)]
)
def test_large_records_behind_small_ones_end_the_chunk(
    counting: tuple[dc.Store, CountingBackend],
    small: int,
    large: int,
    pixels: int,
    most_loaded: int,
) -> None:
    """The average seen so far cannot foretell them, so a batch grows step by step, up to 500.

    Given a few scans without pixels followed by many large ones
    When the first one is pulled
    Then only a part of the large ones is loaded
    """
    store, backend = counting
    _stock(store, [0] * small + [pixels] * large)

    next(store.query_iter(Scan))

    assert backend.records_loaded < most_loaded


def test_chunks_of_mixed_sizes_yield_every_entity_once_in_order(store: dc.Store) -> None:
    """Given scans of 3 MiB, 1 byte and 6 MiB in turn, more than two chunks of them
    When all are streamed
    Then each comes once, in the order they were stored
    """
    _stock(store, [3 * MIB, 1, 6 * MIB] * 3)

    streamed = _numbers(store.query_iter(Scan))

    assert streamed == [0, 1, 2, 3, 4, 5, 6, 7, 8]


def test_entity_deleted_before_its_chunk_is_left_out(store: dc.Store) -> None:
    """Small chunks meet a deletion sooner, so it must not break the stream.

    Given a stream over 12 scans of 1 MiB of which the first was pulled
    When the last one is deleted in a commit and the stream goes on
    Then the other ten come, without a DanglingRefError
    """
    _stock(store, [MIB] * 12)
    stream = store.query_iter(Scan)
    first = list(islice(stream, 1))
    store.delete(Scan, number=11)
    store.commit()

    rest = _numbers(stream)

    assert [scan.number for scan in first] == [0]
    assert rest == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]


def test_residual_condition_holds_across_chunks(store: dc.Store) -> None:
    """Given 12 scans of 1 MiB of which only 0 and 11 are still kept
    When the kept ones, a condition no index answers, are streamed
    Then both come
    """
    _stock(store, [MIB] * 12)
    _reject(store, range(1, 11))

    kept = _numbers(store.query_iter(dc.fields(Scan).kept == True))  # noqa: E712

    assert kept == [0, 11]
