"""The M4 exit gate: query vs a brute-force oracle (KICKOFF M4).

Hypothesis builds a random cabinet history (upserts, field updates, deletions, interleaved
commits), then a random dc.Condition tree over a field of every index kind, unindexed fields,
lists and references, with every operator, and demands that each read surface answer as a
brute-force ``cond.evaluate`` sweep over plain rows.
The surfaces: ``query``, ``query_iter``, ``count``, ``pluck``, ``explain``, ``get``, ``incoming``
and the snapshot's ``query``, ``count``, ``explain`` and ``incoming``.

Both backends run, each history as the session that wrote it and as a new one: the first reads
live entities and indexes folded commit by commit, the second what the records hold.

A script may delete every row; the loud-empty warning is correct there and pinned by its own
unit tests, so these tests filter it.
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import datacrystal as dc
from tests.property._cabinet_history import (
    LOCALITIES,
    SIDS,
    OracleSpecimen,
    Question,
    labelled,
    matching_sids,
    questions,
    referrers,
    replayed,
    scripts,
)

pytestmark = [
    pytest.mark.filterwarnings("ignore::datacrystal.UnseenTypeWarning"),
    pytest.mark.parametrize("backend", ["memory", "sqlite"]),
]
Script = list[tuple[Any, ...]]


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_query_returns_the_rows_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When the store queries the condition
    Then it returns the sids a brute-force sweep over plain rows matches
    """
    with replayed(ops, backend, reopened=reopened) as history:
        found = history.store.query(history.asks(question))

        assert {e.sid for e in found} == matching_sids(history.rows, question)


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_query_iter_yields_the_rows_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When the store iterates over the condition
    Then it yields the sids a brute-force sweep matches
    """
    with replayed(ops, backend, reopened=reopened) as history:
        found = list(history.store.query_iter(history.asks(question)))

        assert {e.sid for e in found} == matching_sids(history.rows, question)


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_count_equals_the_number_of_rows_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When the store counts the condition
    Then the count equals the number of sids a brute-force sweep matches
    """
    with replayed(ops, backend, reopened=reopened) as history:
        counted = history.store.count(history.asks(question))

        assert counted == len(matching_sids(history.rows, question))


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_pluck_returns_the_sids_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When the store plucks the sids of the condition
    Then it returns the sids a brute-force sweep matches
    """
    with replayed(ops, backend, reopened=reopened) as history:
        plucked = history.store.pluck(history.asks(question), "sid")

        assert sorted(plucked) == sorted(matching_sids(history.rows, question))


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_explain_names_at_least_the_rows_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When the store and a snapshot explain the condition
    Then both plans cover the matches, exactly unless a residual is left
    """
    with replayed(ops, backend, reopened=reopened) as history, history.store.snapshot() as snapshot:
        condition = history.asks(question)
        matches = len(matching_sids(history.rows, question))
        plans = [history.store.explain(condition), snapshot.explain(condition)]

        assert all(plan.candidates >= matches for plan in plans)
        assert all(plan.residual or plan.candidates == matches for plan in plans)


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_snapshot_query_returns_the_rows_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When a snapshot queries the condition
    Then it returns the sids a brute-force sweep matches
    """
    with replayed(ops, backend, reopened=reopened) as history, history.store.snapshot() as snapshot:
        found = snapshot.query(history.asks(question))

        assert {v.sid for v in found} == matching_sids(history.rows, question)


@settings(deadline=None)
@given(ops=scripts(), question=questions, reopened=st.booleans())
def test_snapshot_count_equals_the_number_of_rows_the_oracle_matches(
    ops: Script, question: Question, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a random condition tree
    When a snapshot counts the condition
    Then the count equals the number of sids a brute-force sweep matches
    """
    with replayed(ops, backend, reopened=reopened) as history, history.store.snapshot() as snapshot:
        counted = snapshot.count(history.asks(question))

        assert counted == len(matching_sids(history.rows, question))


@settings(deadline=None)
@given(ops=scripts(), sid=st.sampled_from(SIDS), reopened=st.booleans())
def test_get_returns_the_row_with_that_label(
    ops: Script, sid: str, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a sid
    When the store gets the specimen with a label, a field that is only Unique
    Then it is the one row with that label, or None
    """
    with replayed(ops, backend, reopened=reopened) as history:
        found = history.store.get(OracleSpecimen, label=f"label {sid}")

        assert (found and found.sid) == labelled(history.rows, f"label {sid}")


@settings(deadline=None)
@given(ops=scripts(), name=st.sampled_from(LOCALITIES), reopened=st.booleans())
def test_incoming_returns_the_rows_that_name_the_locality(
    ops: Script, name: str, backend: str, *, reopened: bool
) -> None:
    """Given a random committed cabinet history and a locality
    When the store and a snapshot are asked what refers to the locality
    Then both return the sids of the rows that name it
    """
    with replayed(ops, backend, reopened=reopened) as history, history.store.snapshot() as snapshot:
        locality = history.localities[name]
        found = history.store.incoming(locality)
        frozen = snapshot.incoming(dc.Ref(history.store.store(locality)))

        assert {e.sid for e in found} == referrers(history.rows, name)
        assert {v.sid for v in frozen} == referrers(history.rows, name)
