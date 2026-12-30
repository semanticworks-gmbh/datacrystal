# Guarantees

What must always hold, where the code enforces it, and which check would notice if it stopped holding.
The rule behind this file is `verified-guarantees` in [STANDARDS.md](../../STANDARDS.md); `tests/fitness/test_guarantees.py` keeps the checks named here and the `@pytest.mark.guarantee` markers in the tests identical.

This is a pilot on three of the invariants in [AGENTS.md](../../AGENTS.md#load-bearing-invariants-violating-one--an-architectural-regression-not-a-style-issue), which stays their authority; the numbers are the same.
The other invariants and the testable rulings of [ADR-008](ADR-008-permissions-contract.md) follow only if the pilot proves useful.

## Kinds of check

Each check names its kind, so a stronger kind can join or replace a weaker one without changing the format.

| Kind | Shows | Used here |
|---|---|---|
| test | the stated case behaves | yes |
| property | generated inputs find no counterexample (Hypothesis) | in the suite, no pilot entry needs it |
| fitness | the architecture or a deterministic shape still holds | yes |
| exhaustive | no counterexample in a stated small scope, every case run on the real code | `[planned — no milestone]` |
| proof | no counterexample exists, within the stated model and bounds | `[planned — no milestone]` |

A proof is worth its cost when a mistake is expensive and the logic is pure, small and stable.
Try the exhaustive check first: it needs no solver and covers the Python code itself.
The first candidates are the ADR-008 permission predicates in `_permissions.py`.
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
- **Enforced in:** `Store._p1_capture` (validates and encodes before it allocates), `Store._p2_rollback` (gives the TID back) and `_outcome_of` (an interrupted commit waits for its write before it settles)
- **Check (test):** `test_rejected_commit_consumes_no_tid_and_keeps_the_buffers`
- **Check (test):** `test_failed_commit_burns_no_tid`
- **Check (test):** `test_retry_after_failed_p2_reuses_the_first_tid`
- **Check (test):** `test_commit_after_an_interrupted_durable_commit_takes_the_next_tid`
- **Check (test):** `test_commit_after_an_interrupted_failed_commit_reuses_the_tid`
- **Check (fitness):** `test_same_process_replay_is_byte_identical`
- **Check (fitness):** `test_delta_stream_is_identical_across_hash_seeds`
- **Removal check:** 2026-12-30, a TID burned on every rejected commit, then the rollback of the TID removed; the checks failed both times
- **Removal check:** 2026-12-30, `_outcome_of` replaced by a wait that a second Ctrl-C ends; both `test_commit_after_an_interrupted_*` checks failed for two interrupts
- **Limit:** only an interrupt during the write (P2) is covered; one that lands in the owner's own steps right before or after it can still lose the buffered changes or leave the store a TID ahead

### INV-10 · One writer per store

A second process cannot open the store, and of two processes that hold it open after a takeover only one can commit a TID: the other is refused before anything is written and stays refused.

- **Critical:** yes
- **Enforced in:** `LeaseLock` and `Store._assert_lease_held` (the lease), and `refuse_superseded_writer`, which both backends run inside their atomic apply (the durable commit itself)
- **Check (test):** `test_second_open_fails_loudly_while_the_first_is_open`
- **Check (test):** `test_lost_lease_is_detected`
- **Check (test):** `test_commit_after_a_lost_lease_is_refused`
- **Check (test):** `test_commit_behind_a_new_writer_is_refused_before_the_lease_notices`
- **Check (test):** `test_records_of_the_new_writer_survive_a_stale_commit`
- **Check (test):** `test_async_commit_behind_a_new_writer_is_refused`
- **Check (test):** `test_taker_is_refused_when_the_stale_writer_commits_first`
- **Check (test):** `test_only_one_of_two_writers_makes_the_first_commit`
- **Check (test):** `test_refused_commit_stays_refused_on_retry`
- **Check (test):** `test_discard_does_not_make_a_refused_writer_a_writer_again`
- **Removal check:** 2026-12-30, `Store._assert_lease_held` made a no-op; before `test_commit_after_a_lost_lease_is_refused` existed the whole suite still passed, now that test fails
- **Removal check:** 2026-12-30, the TID comparison in `refuse_superseded_writer` removed; the seven checks below `test_commit_after_a_lost_lease_is_refused` failed on both backends
- **Removal check:** 2026-12-30, the flag that makes a refusal final (`Store._superseded`) removed; `test_discard_does_not_make_a_refused_writer_a_writer_again` failed on both backends
- **Removal check:** 2026-12-30, a writer paused by SIGSTOP and resumed after the takeover, 12 trials without the comparison and 24 with it; 11 of the 12 resumed writers reused the new writer's TID, then none of the 24
- **Limit:** the lease notices its loss at the next refresh, every third of `lock_ttl` (about 3.3 s by default); until then a stale writer that commits before the new one does wins, and the new writer is refused although it holds the lease, so it must open the store again
- **Limit:** only commits are refused; a stale writer can still read, and until it is opened again its reads can mix its own live entities and indexes with the new writer's records
- **Limit:** the memory backend takes no lease, only the TID comparison protects it
- **Limit:** a sidecar outside the store (delta log, FTS, Parquet mirror) is not covered; it relies on the watermark it keeps itself
