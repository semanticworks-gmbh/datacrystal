"""In-place changes of lists and dicts, checked exhaustively in a small scope (guarantee INV-7).

``_container_search.py`` holds the scope and the searches; they run on real stores.
Each search is also run on containers known to be broken, so an empty result means something.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

import datacrystal as dc
from tests.property._container_search import (
    DICTS,
    LISTS,
    append_unwrapped,
    extend_marked_too_early,
    lost_changes,
    lost_changes_after_a_move,
    lost_single_changes,
    unguarded_methods,
    unsealed_changes,
)

StoreFactory = Callable[[], dc.Store]


@pytest.mark.guarantee("INV-7")
@pytest.mark.parametrize("reopen_first", [False, True])
def test_no_two_list_changes_are_lost(store_factory: StoreFactory, *, reopen_first: bool) -> None:
    """Given committed lists in every place of a field, as written or reopened
    When every pair of list operations runs on one, with or without a commit between
    Then memory is what a builtin list gives and the reopened store is the same as memory
    """
    assert lost_changes(store_factory, LISTS, reopen_first=reopen_first) == []


@pytest.mark.guarantee("INV-7")
@pytest.mark.parametrize("reopen_first", [False, True])
def test_no_two_dict_changes_are_lost(store_factory: StoreFactory, *, reopen_first: bool) -> None:
    """Given committed dicts in every place of a field, as written or reopened
    When every pair of dict operations runs on one, with or without a commit between
    Then memory is what a builtin dict gives and the reopened store is the same as memory
    """
    assert lost_changes(store_factory, DICTS, reopen_first=reopen_first) == []


@pytest.mark.guarantee("INV-7")
def test_no_change_after_a_move_is_lost(store_factory: StoreFactory) -> None:
    """Given containers replaced in their field, moved, shared by two fields or given away
    When every operation runs on one after a commit
    Then the reopened drawers of both owners are the same as in memory
    """
    assert lost_changes_after_a_move(store_factory, LISTS) == []
    assert lost_changes_after_a_move(store_factory, DICTS) == []


@pytest.mark.guarantee("INV-7")
@pytest.mark.parametrize("reopen_first", [False, True])
def test_no_operation_changes_a_frozen_owners_container(
    store_factory: StoreFactory, *, reopen_first: bool
) -> None:
    """Given committed frozen drawers with a container in every place, as written or reopened
    When every operation runs on one
    Then each one that would change it raises and the container stays as it was
    """
    assert unsealed_changes(store_factory, LISTS, reopen_first=reopen_first) == []
    assert unsealed_changes(store_factory, DICTS, reopen_first=reopen_first) == []


@pytest.mark.guarantee("INV-7")
def test_every_changing_method_of_a_builtin_is_overridden() -> None:
    """Given the methods of list and dict that are not known to be read-only
    When each is looked up in the persistent classes
    Then none is inherited, so a method a new Python adds is noticed
    """
    assert unguarded_methods(list, dc.PersistentList) == set()
    assert unguarded_methods(dict, dc.PersistentDict) == set()


@pytest.mark.parametrize(
    "method",
    ["append", "extend", "insert", "remove", "pop", "clear", "sort", "reverse",
     "__setitem__", "__delitem__", "__iadd__", "__imul__"],
)
def test_search_finds_an_untracked_list_method(
    store_factory: StoreFactory, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Given a PersistentList with one method of the builtin list
    When the single operations are searched
    Then a lost change is found
    """
    monkeypatch.setattr(dc.PersistentList, method, getattr(list, method))

    assert lost_single_changes(store_factory, LISTS) != []


@pytest.mark.parametrize(
    "method",
    ["__setitem__", "__delitem__", "pop", "popitem", "clear", "update", "setdefault", "__ior__"],
)
def test_search_finds_an_untracked_dict_method(
    store_factory: StoreFactory, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Given a PersistentDict with one method of the builtin dict
    When the single operations are searched
    Then a lost change is found
    """
    monkeypatch.setattr(dc.PersistentDict, method, getattr(dict, method))

    assert lost_single_changes(store_factory, DICTS) != []


def test_search_finds_an_unsealed_method(
    store_factory: StoreFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a PersistentList with the append of the builtin list
    When the containers of frozen drawers are searched
    Then a changed one is found
    """
    monkeypatch.setattr(dc.PersistentList, "append", list.append)

    assert unsealed_changes(store_factory, LISTS, reopen_first=False) != []


def test_search_finds_an_owner_marked_too_early(
    store_factory: StoreFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given an extend that marks the owner before it reads its argument
    When the single operations are searched
    Then the extend whose argument commits is the one that lost a change
    """
    monkeypatch.setattr(dc.PersistentList, "extend", extend_marked_too_early)

    [finding] = lost_single_changes(store_factory, LISTS)

    assert finding.startswith("stays: extend, argument commits: ")


def test_search_finds_an_item_left_unwrapped(
    store_factory: StoreFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given an append that marks the owner but leaves a list among the items untracked
    When the pairs of list operations are searched
    Then a later change of that inner list is found lost
    """
    monkeypatch.setattr(dc.PersistentList, "append", append_unwrapped)

    assert lost_changes(store_factory, LISTS, reopen_first=False) != []
