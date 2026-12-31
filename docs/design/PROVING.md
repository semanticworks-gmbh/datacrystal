# How to prove a guarantee

The method behind the rule `verified-guarantees` in [STANDARDS.md](../../STANDARDS.md): how to find out whether something that must always hold really does, and how to keep it that way.
The results are recorded in [GUARANTEES.md](GUARANTEES.md).
In the pilot it found two defects that a green suite of 4,486 tests had missed: a paused writer that overwrote newer data, and a way around ADR-008 R8 that took two commits.

## When to use it

Use it when all three hold:

- a mistake loses data, leaks data or gives a silent wrong answer
- the rule fits in one sentence
- the code that enforces it is small, or has one place where every path must pass

A plain test is enough for everything else.

## Steps

1. **State it.**
   Write one sentence without "should", name the place that enforces it, and list who could break it: another thread, another process, a crash, a second commit, a retry, or caller code that runs inside the operation (an iterable, a sort key, `__eq__`).
   Name the kinds of store it covers (sync, async, follower); one you do not check becomes a limit.
2. **Remove each place that enforces it, one at a time, and run the suite.**
   If nothing fails, that place has no check yet, whatever the coverage says; removing all of them at once hides such gaps.
   Work in a worktree of its own, where no other check is running.
3. **Look for a counterexample, with the cheapest check that could find one** (table below).
   Judge the result with a second, simpler statement of the rule, never with the code under test: a builtin `list` for our list, or memory compared with the reopened store.
4. **Show that the check can fail.**
   Break each enforcing place again, now against the new check, and make sure that every edit really changed the code; a search that finds nothing there proves nothing.
5. **Reproduce a counterexample through the public API** before calling it a defect.
   Then look for every other place with the same cause.
   Fix it in a commit of its own, with a test that failed before; if it cannot be fixed, write a limit and tell the owner.
   If it is a security defect, tell the owner before it appears in an issue, a branch or a pull request.
6. **Record it.**
   Add the entry to GUARANTEES.md in the form of the existing ones, with its checks, the removal check and every limit you know, and mark the tests with `@pytest.mark.guarantee("<ID>")`.
   A new ID also changes the scope named in STANDARDS.md, in AGENTS.md and at the top of GUARANTEES.md.

## Which check

| Question | Check | Example here |
|---|---|---|
| Does this known case behave? | test | `tests/unit/test_lock.py` |
| Few inputs; a real store is fine when many cases share it | exhaustive: every case in a small scope | `tests/property/_label_gate_search.py` |
| Many shapes of input, or long histories | property (Hypothesis) | `tests/property/test_query_oracle.py` |
| Another process, a pause or a crash | fault injection on a real process (SIGKILL, SIGSTOP) | `tests/unit/test_commit_fence.py` states the cases found this way |
| Pure logic with too many inputs to try all | solver, on demand | none yet |

Start with the exhaustive check: most defects show up with two or three objects and two steps.
Drive the real function, not a copy of its logic.
Search histories, not single steps: the way around R8 needed two commits, and each one alone was allowed.
Keep the search under a few seconds, and write its scope into the entry as a limit.

## Solvers, on demand

In the pilot they only confirmed what the exhaustive search had shown, so none is a dependency; keep a finding as a test.

- **CrossHair** tries the real Python function on symbolic inputs: `uv run --with crosshair-tool crosshair check --report_all <file.py>`.
  Only "Confirmed over all paths" is a proof.
- **Z3** answers questions about a model written by hand: `uv run --with z3-solver python <file.py>`.
  The model says nothing about the Python code, so it never stands alone.
