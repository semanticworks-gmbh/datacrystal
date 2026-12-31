# Contributing to datacrystal

datacrystal is maintained solo by **Sven Hodapp**. Issues, bug reports, and small focused pull
requests are welcome.

## Before you open something

- **Scope lives in [docs/design/ROADMAP.md](docs/design/ROADMAP.md)** — the scope authority,
  including the explicit **Punted** and **Never** lists (no Rust core, no CRDT core, no
  multi-writer, no homegrown SPARQL/Cypher, …). Check both lists before proposing a feature; a
  PR that crosses the Never list will be declined no matter how good the code is.
- The product **"why"** is [docs/design/VISION.md](docs/design/VISION.md); the engineering
  standards (fitness functions, perf gates) are [docs/design/KICKOFF.md](docs/design/KICKOFF.md).
- Editing the docs? The maintainer playbook is
  [docs/design/DOCS_AUDIT_GUIDE.md](docs/design/DOCS_AUDIT_GUIDE.md) (Diátaxis, the
  improve-without-regressing workflow).
- The public API **froze at the v0.1.0 tag** — everything since is purely additive. A change that
  touches the frozen surface needs a design decision first (open an issue).

## Dev setup

datacrystal targets **Python 3.14** (pinned via `.python-version`) and uses
[uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras          # environment, incl. the [fts]/[arrow]/[web] extras for their tests
uv run pytest -q              # full suite, incl. the fitness gates + the SIGKILL crash test
uvx ruff check .              # lint, config in ruff.toml (line length 100)
uv run pyrefly check          # types on src, examples, benchmarks, tests — 0 errors
```

Switch the git hooks on once per clone, so a fault shows before the push and not minutes later in CI:

```bash
git config core.hooksPath .githooks
```

- A commit runs the static checks on what is staged, about 2 seconds.
- A push runs CI's static gates and the full suite on half your cores, under a minute, in a temporary clone of the commit: you can keep editing meanwhile, and a file you forgot to add fails here.
- It skips the suite when only files change that no test reads, such as a workflow; `PYTEST_XDIST_AUTO_NUM_WORKERS=2 git push` takes fewer workers.
- The hooks are optional for you, CI runs the same gates on every PR that is not a draft; on macOS it runs on main only, so say in the PR if a change needs a check there.
- Opening the repo in Claude Code switches them on by itself (`.claude/settings.json`).

The README quickstart and `examples/minerals/demo.py` must each run **twice** from a clean
directory — the second run must find the first run's data.

## Pull requests

- **Small, logical commits**, one concern each.
- Keep the gates green: `ruff`, `pyrefly` and `pytest` must pass; the rules are in [STANDARDS.md](STANDARDS.md).
- **Before you push a change to `src/`, run `uv run scripts/mutation_check.py`:** it mutates the functions your branch changed and lists the survivors, the changes no test notices; write the test that fails on each, or mark the line `# pragma: no mutate` with the reason (a change to a `cast()` type string or to a message's wording needs neither), and put its first line in the PR's Status.
  The first run takes about 8 minutes, later ones about 3; it is advice, never a gate.
- Engine behavior is tested against **both backends** (memory and SQLite) via the
  `store_factory` fixture — they must behave identically.
- **Documentation honesty rule:** document only what exists. A feature that isn't built yet is
  marked `[planned — milestone]`, never described as if it were real.
- The test/demo domain is always the **mineral cabinet** — don't invent a second one.

## License

By contributing you agree your contributions are licensed under the project's
[MIT License](LICENSE).
