# Guarantees

What must always hold, where the code enforces it, and which check would notice if it stopped holding.
The rule behind this file is `verified-guarantees` in [STANDARDS.md](../../STANDARDS.md); `tests/fitness/test_guarantees.py` keeps the checks named here and the `@pytest.mark.guarantee` markers in the tests identical.
How to find and prove one is in [PROVING.md](PROVING.md).

This is a pilot on one ruling of [ADR-008](ADR-008-permissions-contract.md) and four of the invariants in [AGENTS.md](../../AGENTS.md#load-bearing-invariants-violating-one--an-architectural-regression-not-a-style-issue), which stays their authority; the numbers are the same.
The other invariants and the other testable rulings of ADR-008 follow only if the pilot proves useful.

## Kinds of check

Each check names its kind, so a stronger kind can join or replace a weaker one without changing the format.

| Kind | Shows | Used here |
|---|---|---|
| test | the stated case behaves | yes |
| property | generated inputs find no counterexample (Hypothesis) | in the suite, no pilot entry needs it |
| fitness | the architecture or a deterministic shape still holds | yes |
| exhaustive | no counterexample in a stated small scope, every case run on the real code | yes |
| proof | no counterexample exists, within the stated model and bounds | `[planned — no milestone]` |

A proof is worth its cost when a mistake is expensive and the logic is pure, small and stable.
Try the exhaustive check first: it needs no solver and covers the Python code itself.
A proof about a hand-written model says nothing about the Python code, so it never stands alone: the guarantee keeps a test or property on the real code.
An assumption or bound that a proof needs goes under **Limit**.

## Entries

### INV-3 · Owner confinement

A foreign thread that touches the store or a live entity gets `WrongThreadError` before any mutation lands ([ADR-001](ADR-001-concurrency-contract.md)).

- **Critical:** yes
- **Enforced in:** `Store._guard` (every public method, through `_enter`) and `Store._on_first_write` (writes to an entity)
- **Check (test):** `test_foreign_thread_query_raises_wrong_thread`
- **Check (test):** `test_foreign_thread_write_raises_before_mutating`
- **Check (test):** `test_foreign_thread_write_buffers_nothing`
- **Check (test):** `test_foreign_thread_delete_buffers_nothing`
- **Check (test):** `test_foreign_thread_root_assignment_keeps_the_root`
- **Check (test):** `test_foreign_thread_upsert_buffers_nothing`
- **Check (test):** `test_foreign_thread_mark_dirty_buffers_nothing`
- **Check (test):** `test_foreign_thread_discard_keeps_the_buffer`
- **Check (test):** `test_foreign_thread_migrate_commits_nothing`
- **Removal check:** 2026-12-30, the thread comparison removed from each of the two places in turn; the checks failed both times
- **Limit:** `Store.close()` does not check the thread
- **Limit:** each public method calls `_enter` itself, so a new write method needs its own check here

### INV-5 · Gapless transaction ids

TIDs come from a sequence, never from the clock, and a rejected or failed commit leaves no gap.

- **Critical:** yes
- **Enforced in:** `Store._p1_capture` (validates and encodes before it allocates), `Store._p2_rollback` (gives the TID back), `_outcome_of` (an interrupted commit waits for its write before it settles) and `refuse_superseded_writer` (refuses a TID past the next one)
- **Check (test):** `test_rejected_commit_consumes_no_tid_and_keeps_the_buffers`
- **Check (test):** `test_failed_commit_burns_no_tid`
- **Check (test):** `test_retry_after_failed_p2_reuses_the_first_tid`
- **Check (test):** `test_commit_after_an_interrupted_durable_commit_takes_the_next_tid`
- **Check (test):** `test_commit_after_an_interrupted_failed_commit_reuses_the_tid`
- **Check (test):** `test_batch_past_the_next_tid_is_refused`
- **Check (fitness):** `test_same_process_replay_is_byte_identical`
- **Check (fitness):** `test_delta_stream_is_identical_across_hash_seeds`
- **Removal check:** 2026-12-30, a TID burned on every rejected commit, then the rollback of the TID removed; the checks failed both times
- **Removal check:** 2026-12-30, `_outcome_of` replaced by a wait that a second Ctrl-C ends; both `test_commit_after_an_interrupted_*` checks failed for two interrupts
- **Removal check:** 2026-12-30, the comparison weakened to refuse only a lower TID; `test_batch_past_the_next_tid_is_refused` failed on both backends
- **Limit:** only an interrupt during the write (P2) is covered; one that lands in the owner's own steps right before or after it can still lose the buffered changes or leave the store a TID ahead

### INV-7 · No in-place change is lost

Every in-place change of a list or dict held by an entity field, made through its own methods and operators, is in the store after the next commit, and a committed frozen owner's container raises `FrozenEntityError` and stays unchanged.

- **Critical:** yes
- **Enforced in:** `PersistentList` and `PersistentDict` (each mutator reads and wraps its argument, then calls `_touch`, then changes itself), `wrap_value` (wraps at every depth, inside a `NamedTuple` too), `_bind_frozen_containers` (at commit) and `Store._resolve` (on load)
- **Check (exhaustive):** `test_no_two_list_changes_are_lost`
- **Check (exhaustive):** `test_no_two_dict_changes_are_lost`
- **Check (exhaustive):** `test_no_change_after_a_move_is_lost`
- **Check (exhaustive):** `test_no_operation_changes_a_frozen_owners_container`
- **Check (fitness):** `test_every_changing_method_of_a_builtin_is_overridden`
- **Check (test):** `test_list_extended_by_a_committing_iterable_survives_reopen`
- **Check (test):** `test_list_inside_a_named_tuple_survives_reopen`
- **Check (test):** `test_list_in_a_filled_tuple_default_is_tracked`
- **Check (test):** `test_container_mutation_without_the_entity_reference_survives_reopen`
- **Removal check:** 2026-12-31, before these checks existed the whole suite passed without the tracking of `*=`, `+=`, `|=` or `popitem`
- **Removal check:** 2026-12-31, each call of `_touch` removed in turn, then `+=` and `|=`, the wrapping of new items per method, the frozen refusal, the binding of frozen containers at commit, the copy for another owner, the wrapping inside a `NamedTuple` and inside a default; the checks failed every time
- **Removal check:** 2026-12-31, `extend`, a slice assignment, `sort` and `update` changed back to mark the owner before they read their argument; the checks failed all four times
- **Removal check:** 2026-12-31, `append`, `insert`, item assignment, `setdefault` and `update` changed back to wrap a value after marking the owner; the checks failed every time
- **Limit:** the exhaustive scope is every pair of 35 list or 23 dict operations, with and without a commit between, on one small container that is the field itself or sits in a list, a dict, a tuple or a `NamedTuple`; six ways to move a container are followed by one operation each
- **Limit:** C code that writes into a list without calling its methods is not seen: `heapq` on a field's list, or `list.append(tags, x)`, loses the change and gets past a frozen owner; call `store.mark_dirty()` on the owner, or assign the list again
- **Limit:** calling `__init__` on a live container is not tracked
- **Limit:** a list inside a `msgspec.Struct`, or inside a tuple subclass that is no `NamedTuple`, is stored but not wrapped, so a change to it is lost
- **Limit:** a commit from the `__eq__`, `__hash__` or `__index__` of an item, key or index, run by the change itself, can still lose that change
- **Limit:** a frozen entity's containers can be changed until its first commit
- **Limit:** a change to an entity read before `store.discard()` is not promised to be committed
- **Limit:** on a follower, a change to an entity that an accepted `commit()` already sent is silently not sent, whether made in place or by assignment, and the next `commit()` returns `None`; read the entity again after each commit
- **Limit:** a `bytearray` is no list or dict: a change inside one is not tracked, assign it again

### INV-10 · One writer per store

A second process cannot open the store while its owner lives, a paused owner included; a dead owner's store has exactly one next owner.
Should two processes hold it open all the same, because the lock file was removed or does not work there, only one can commit a TID: the other is refused before anything is written and stays refused.

- **Critical:** yes
- **Enforced in:** `LeaseLock` (a kernel lock on `used.lock`, closed in a forked child), `Store._leave_to_the_parent` and `_Connection` in `_storage/sqlite.py` (a forked child leaves SQLite alone) and `Store._assert_lease_held` (the lock file is still the locked one), `refuse_superseded_writer`, which both backends run inside their atomic apply (the durable commit itself), and `Store.discard` (does not adopt TIDs that another writer committed)
- **Check (test):** `test_second_open_fails_loudly_while_the_first_is_open`
- **Check (test):** `test_exactly_one_of_eight_processes_takes_over_a_dead_writers_store`
- **Check (test):** `test_store_of_a_killed_but_unreaped_writer_opens_at_once`
- **Check (test):** `test_paused_writer_keeps_the_store_and_commits_after_it_resumes`
- **Check (test):** `test_forked_child_cannot_commit_to_the_inherited_store`
- **Check (test):** `test_store_stays_locked_after_a_forked_child_closed_it`
- **Check (test):** `test_orphaned_child_leaves_the_store_of_its_dead_parent_untouched`
- **Check (test):** `test_release_empties_the_lock_file_and_never_removes_it`
- **Check (test):** `test_commit_after_the_lock_file_was_removed_is_refused`
- **Check (test):** `test_commit_after_the_lock_file_was_replaced_is_refused`
- **Check (test):** `test_lock_file_never_looks_expired_to_an_older_version`
- **Check (test):** `test_fresh_heartbeat_of_an_older_version_is_refused`
- **Check (test):** `test_lock_file_replaced_during_the_takeover_is_judged_again`
- **Check (test):** `test_commit_behind_a_new_writer_is_refused_without_the_lock`
- **Check (test):** `test_records_of_the_new_writer_survive_a_stale_commit`
- **Check (test):** `test_async_commit_behind_a_new_writer_is_refused`
- **Check (test):** `test_taker_is_refused_when_the_stale_writer_commits_first`
- **Check (test):** `test_only_one_of_two_writers_makes_the_first_commit`
- **Check (test):** `test_refused_commit_stays_refused_on_retry`
- **Check (test):** `test_refusal_is_final_even_if_the_store_would_accept_the_retry`
- **Check (test):** `test_discard_does_not_make_a_refused_writer_a_writer_again`
- **Check (test):** `test_discard_before_the_first_refusal_does_not_adopt_the_tids_of_the_new_writer`
- **Removal check:** 2026-12-31, in turn: the kernel lock not taken, the lock file no longer compared with its path, the fork hook removed, the inherited store not marked closed, the connections left to checkpoint on close, an older version's timestamp ignored, this version's timestamp set to now, the file unlinked on release, `Store._assert_lease_held` made a no-op; at least one check failed each time
- **Removal check:** 2026-12-31, the TID comparison in `refuse_superseded_writer` removed; the checks from `test_commit_behind_a_new_writer_is_refused_without_the_lock` on failed on both backends, except the two that cover `Store._superseded` alone (next two lines)
- **Removal check:** 2026-12-31, a refused write no longer sets `Store._superseded`; `test_refusal_is_final_even_if_the_store_would_accept_the_retry` failed
- **Removal check:** 2026-12-31, `Store.discard` no longer sets `Store._superseded`; `test_discard_before_the_first_refusal_does_not_adopt_the_tids_of_the_new_writer` failed on both backends
- **Limit:** the lock holds between processes under one kernel; a network file system, or a directory shared between a host and a virtual machine, may not carry it to the other side, and there only the TID comparison is left
- **Limit:** a process on datacrystal up to 0.10.0 takes no kernel lock; if one opens a dead writer's store in the same instant as a current version, both can get in, and only the TID comparison and the comparison of the lock file decide who commits
- **Limit:** a process forked in C code, without `os.fork`, does not run the hook: until it ends or calls `exec`, it keeps the store of a killed owner locked, and it must not use the store
- **Limit:** a process forked in the instant in which another thread opens a store can keep that store locked after its parent was killed, for as long as it lives
- **Limit:** on Windows the lock is `msvcrt.locking`, which no test has run
- **Limit:** the comparison sees TIDs, not writers: a stale writer whose own sequence is ahead (see the limit of INV-5) passes once the new writer has committed exactly up to it
- **Limit:** only commits are refused; a stale writer can still read, and its reads can mix its own live entities and indexes with the new writer's records
- **Limit:** the memory backend takes no lock, only the TID comparison protects it
- **Limit:** a sidecar outside the store (delta log, FTS, Parquet mirror) is not covered; it relies on the watermark it keeps itself

### ADR8-R8 · No floor above the setter's authority

No principal except root can bring a record's read or write floor above their own authority towards it, in one commit or over several ([ADR-008](ADR-008-permissions-contract.md) R8).
The checks also cover the two rules this rests on: a commit below the current write floor is refused, and the owner never changes, from birth on.

- **Critical:** yes
- **Enforced in:** `_gate_label_changes`, after `_gate_persisted_record` or `_gate_new_record`, called from `Store._check_write_gate`; `Store._birth_baseline` says what a new record is judged against
- **Check (exhaustive):** `test_no_history_puts_a_floor_out_of_its_setters_reach`
- **Check (exhaustive):** `test_no_commit_passes_below_the_write_floor`
- **Check (exhaustive):** `test_no_commit_changes_the_owner`
- **Check (test):** `test_unshare_that_strands_the_floor_is_denied`
- **Check (test):** `test_share_that_strands_a_personal_best_floor_is_denied`
- **Check (test):** `test_changed_floor_above_own_authority_denied`
- **Check (test):** `test_child_of_a_staged_share_on_a_new_container_is_denied`
- **Check (test):** `test_child_of_a_staged_floor_on_a_committed_container_is_denied`
- **Check (test):** `test_grandchild_of_a_staged_floor_is_denied`
- **Check (test):** `test_cannot_forge_a_victim_owner_at_birth`
- **Removal check:** 2026-12-30, the refusal of a group change, the refusal of a changed floor, the write floor, the owner pin of a persisted record and the one of a new record removed in turn, then a new record judged against its staged labels; the checks failed all six times
- **Limit:** the exhaustive scope is one record and one principal at a time, with fixed memberships: WORLD and two teams, floors VIEWER, STAFF and ADMIN, and per group no standing or one of these levels; the two teams are treated as interchangeable
- **Limit:** the exhaustive checks call the gate functions with plain values; that a commit runs them, and with the right baseline for a new record, is shown by the tests only
- **Limit:** a floor that was already above the principal's authority and stays unchanged is allowed, such as one a child inherits from its container's committed labels
- **Limit:** a floor within the setter's reach can still lock out the owner: whoever may write a record can share it into a group where they rank higher and set the floor there
