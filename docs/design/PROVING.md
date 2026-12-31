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
   Write one sentence without "should", name the place that enforces it, and list who could break it: another thread, another process, a crash, a second commit, a retry.
2. **Remove the enforcement and run the suite.**
   If nothing fails, the guarantee has no check yet, whatever the coverage says.
   Undo the change afterwards.
3. **Look for a counterexample, with the cheapest check that could find one** (table below).
   Judge the result with a second, simpler statement of the rule, never with the code under test.
4. **Show that the check can fail.**
   Hand it a broken version of the code; a search that finds nothing there proves nothing.
5. **Reproduce a counterexample through the public API** before calling it a defect.
   If it is a security defect, tell the owner before it appears in an issue, a branch or a pull request.
6. **Record it.**
   Add the entry to GUARANTEES.md with its checks, the removal check and every limit you know, and mark the tests with `@pytest.mark.guarantee("<ID>")`.

## Which check

| Question | Check | Example here |
|---|---|---|
| Does this known case behave? | test | `tests/unit/test_lock.py` |
| Pure logic with few inputs | exhaustive: every case in a small scope | `tests/property/_label_gate_search.py` |
| Many shapes of input, or long histories | property (Hypothesis) | `tests/property/test_query_oracle.py` |
| Another process, a pause or a crash | fault injection on a real process (SIGKILL, SIGSTOP) | `tests/unit/test_commit_fence.py` states the cases found this way |
| Pure logic with too many inputs to try all | solver, on demand | none yet |

Start with the exhaustive check: most defects show up with two or three objects and two steps.
Drive the real function, not a copy of its logic.
Search histories, not single steps: the way around R8 needed two commits, and each one alone was allowed.
Keep the search under a few seconds, and write its scope into the entry as a limit.

## Solvers, on demand

A solver is not a dependency of this repository; run it for the one question and keep the finding as a test or an exhaustive check.

- **CrossHair** runs the real Python function on symbolic inputs and looks for a broken contract:
  `uv run --with crosshair-tool crosshair check <file.py>`.
  Read "no counterexample" together with its time limit; it is not a proof unless it says that every path was confirmed.
- **Z3** answers questions about a model you write by hand:
  `uv run --with z3-solver python <file.py>`.
  The model says nothing about the Python code, so it never stands alone.

In the pilot both only confirmed what the exhaustive search had already shown.
