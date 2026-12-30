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
- **Enforced in:** `Store._p1_capture` (validates and encodes before it allocates) and `Store._p2_rollback` (gives the TID back)
- **Check (test):** `test_rejected_commit_consumes_no_tid_and_keeps_the_buffers`
- **Check (test):** `test_failed_commit_burns_no_tid`
- **Check (test):** `test_retry_after_failed_p2_reuses_the_first_tid`
- **Check (fitness):** `test_same_process_replay_is_byte_identical`
- **Check (fitness):** `test_delta_stream_is_identical_across_hash_seeds`
- **Removal check:** 2026-12-30, a TID burned on every rejected commit, then the rollback of the TID removed; the checks failed both times

### INV-10 · One writer per store

A second process cannot open the store, and a process that lost the lease refuses to write.
The second half does not hold yet in one window, see **Known violation**.

- **Critical:** yes
- **Enforced in:** `LeaseLock` and `Store._assert_lease_held`
- **Check (test):** `test_second_open_fails_loudly_while_the_first_is_open`
- **Check (test):** `test_lost_lease_is_detected`
- **Check (test):** `test_commit_after_a_lost_lease_is_refused`
- **Removal check:** 2026-12-30, `Store._assert_lease_held` made a no-op; before `test_commit_after_a_lost_lease_is_refused` existed the whole suite still passed, now that test fails
- **Limit:** the loss is noticed when the lease is next refreshed, every third of `lock_ttl` (about 3.3 s by default); a commit between the takeover and that refresh still succeeds
- **Known violation:** such a commit reuses the TID of the new writer's commit and can overwrite its records, and `verify()` reports nothing; reproduced on 2026-12-30 with a writer paused by SIGSTOP and resumed after the takeover, open until the commit itself detects the takeover
- **Limit:** the memory backend takes no lease
