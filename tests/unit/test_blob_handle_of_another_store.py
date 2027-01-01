"""A BlobHandle names a blob of its own store only (ADR-007).

Only the descriptor of a handle is committed, and every store counts its OIDs from the same start.
So a handle of another store used to name whatever blob had the same OID here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, cast

import pytest

import datacrystal as dc

StoreFactory = Callable[[], dc.Store]

LENT_IMAGE = b"azurite, lent by the museum"
OWN_IMAGE = b"quartz, from our own cabinet"[: len(LENT_IMAGE)]


@dc.entity
class LoanLabel:
    """The scanned label of one specimen, on loan or our own."""

    qid: Annotated[str, dc.Unique]
    image: Annotated[bytes | None, dc.Blob] = None


def _handle(blob_field: object) -> dc.BlobHandle:
    """Return a blob field as the handle it holds after a commit (the field is typed bytes)."""
    return cast("dc.BlobHandle", blob_field)


def _with_label(store: dc.Store, qid: str, image: bytes) -> LoanLabel:
    """Commit one label and return it."""
    label = LoanLabel(qid=qid, image=image)
    store.store(label)
    store.commit()
    return label


@pytest.fixture
def lent(tmp_path: Path) -> Iterator[LoanLabel]:
    """Yield the first label of the museum's store, whose blob has the first blob OID there."""
    with dc.Store.open(tmp_path / "museum") as museum:
        yield _with_label(museum, "azurite", LENT_IMAGE)


def _name_the_blob_with_this_content(store_dir: Path, image: bytes) -> None:
    """Put the first blob's row under the content of ``image``'s row, as a foreign handle did."""
    connection = sqlite3.connect(store_dir / "data.sqlite")
    connection.execute(
        "UPDATE blobs SET (size, hash, crc, data) ="
        " (SELECT size, hash, crc, data FROM blobs WHERE data = ?)"
        " WHERE oid = (SELECT min(oid) FROM blobs)",
        (image,),
    )
    connection.commit()
    connection.close()


def test_commit_refuses_a_handle_whose_oid_names_another_blob_here(
    store_factory: StoreFactory, lent: LoanLabel
) -> None:
    """Given a cabinet whose own first blob has the OID of the museum's blob
    When the museum's handle is assigned to a cabinet label and committed
    Then the commit is refused
    """
    cabinet = store_factory()
    label = _with_label(cabinet, "quartz", OWN_IMAGE)

    label.image = lent.image

    with pytest.raises(ValueError, match="belongs to another store"):
        cabinet.commit()


def test_commit_refuses_a_handle_whose_oid_is_unknown_here(
    store_factory: StoreFactory, lent: LoanLabel
) -> None:
    """Given a cabinet without any blob
    When a label holding the museum's handle is committed
    Then the commit is refused
    """
    cabinet = store_factory()

    cabinet.store(LoanLabel(qid="azurite", image=lent.image))

    with pytest.raises(ValueError, match="belongs to another store"):
        cabinet.commit()


def test_refused_handle_takes_no_tid(store_factory: StoreFactory, lent: LoanLabel) -> None:
    """Given a commit that was refused for the museum's handle
    When the bytes are assigned instead and committed
    Then the commit takes the next TID
    """
    cabinet = store_factory()
    label = _with_label(cabinet, "quartz", OWN_IMAGE)
    before = cabinet.last_tid
    label.image = lent.image
    with pytest.raises(ValueError, match="belongs to another store"):
        cabinet.commit()

    label.image = _handle(lent.image).bytes()
    cabinet.commit()

    assert cabinet.last_tid == before + 1


def test_copied_bytes_of_another_store_survive_a_reopen(
    store_factory: StoreFactory, lent: LoanLabel
) -> None:
    """Given a cabinet label holding the bytes of the museum's handle
    When the cabinet is reopened
    Then the label returns the museum's bytes
    """
    cabinet = store_factory()
    _with_label(cabinet, "quartz", OWN_IMAGE)
    _with_label(cabinet, "azurite", _handle(lent.image).bytes())
    cabinet.close()

    reopened = store_factory()

    fetched = reopened.get(LoanLabel, qid="azurite")
    assert fetched is not None
    assert _handle(fetched.image).bytes() == LENT_IMAGE


def test_handle_kept_across_a_reopen_of_its_store_is_accepted(store_factory: StoreFactory) -> None:
    """Given a handle kept from before the cabinet was closed
    When it is committed to a second label after the reopen
    Then the second label returns its bytes
    """
    cabinet = store_factory()
    kept = _with_label(cabinet, "quartz", OWN_IMAGE).image
    cabinet.close()
    reopened = store_factory()

    duplicate = LoanLabel(qid="quartz-duplicate", image=kept)
    reopened.store(duplicate)
    reopened.commit()
    reopened.close()

    fetched = store_factory().get(LoanLabel, qid="quartz-duplicate")
    assert fetched is not None
    assert _handle(fetched.image).bytes() == OWN_IMAGE


def test_open_blob_refuses_an_uncommitted_handle_of_another_store(
    store_factory: StoreFactory, lent: LoanLabel
) -> None:
    """Given a cabinet label that was just assigned the museum's handle
    When it is opened as a stream
    Then the call is refused instead of streaming our own blob
    """
    cabinet = store_factory()
    label = _with_label(cabinet, "quartz", OWN_IMAGE)
    label.image = lent.image

    with pytest.raises(ValueError, match="belongs to another store"):
        cabinet.open_blob(label, "image")


def test_record_that_already_names_a_wrong_blob_raises_on_read(tmp_path: Path) -> None:
    """Given a store whose first label names an OID that holds the second label's blob
    When the first label's bytes are read
    Then the read raises instead of returning the wrong bytes
    """
    cabinet = dc.Store.open(tmp_path / "cabinet")
    _with_label(cabinet, "azurite", LENT_IMAGE)
    _with_label(cabinet, "quartz", OWN_IMAGE)
    cabinet.close()
    _name_the_blob_with_this_content(tmp_path / "cabinet", OWN_IMAGE)

    with dc.Store.open(tmp_path / "cabinet") as reopened:
        azurite = reopened.get(LoanLabel, qid="azurite")
        assert azurite is not None
        with pytest.raises(dc.CorruptRecordError, match="not the one stored under oid"):
            _handle(azurite.image).bytes()
