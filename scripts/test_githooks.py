#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Tests for the git hooks in .githooks/: what a commit and a push check, and when a push skips.

Run: `uv run scripts/test_githooks.py` — exits non-zero on failure.

Plain asserts, no pytest — no project dependency. Each test drives real git in a scratch repository
with a bare remote; stand-ins for `uv` and `uvx` on PATH log what the hook ran, so no gate runs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOOKS = Path(__file__).resolve().parent.parent / ".githooks"
SUITE = "uv run -q pytest"
# Parts of the commands that a commit and a push of a changed test module run, one per gate.
COMMIT_GATES = ("check_wrap.py", "ruff check", "check_suppressions.py", "testrules.py", "pyrefly check")
PUSH_GATES = (*COMMIT_GATES, "uv sync", "scripts/test_drawer.py")
# Logs the command, the `src/cabinet.py` it would check and any variable that must not reach it;
# fails when $RED is part of the command.
STAND_IN = """#!/bin/sh
command="$(basename "$0") $*"
leak=$(env | grep -E '^(GIT_DIR|UV_PROJECT_ENVIRONMENT|VIRTUAL_ENV)=' | tr '\\n' ' ')
echo "$command [$(cat src/cabinet.py)] $leak" >> "$LOG"
case "$command" in *"${RED:-nothing is red}"*) exit 1 ;; esac
"""
FILES = {
    "src/cabinet.py": "quartz",
    "README.md": "The cabinet.",
    "tests/unit/test_cabinet.py": "",
    ".github/workflows/ci.yml": "name: ci",
    "scripts/test_drawer.py": "",
}


class Repository:
    """A scratch repository whose first commit is on the remote's main."""

    def __init__(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="githooks-"))
        self.work = self.folder / "work"
        self.log = self.folder / "log"
        commands = self.folder / "bin"
        commands.mkdir()
        for name in ("uv", "uvx"):
            (commands / name).write_text(STAND_IN)
            (commands / name).chmod(0o755)
        self.environment = {
            "PATH": f"{commands}:{os.environ['PATH']}",
            "HOME": str(self.folder),
            "TMPDIR": str(self.folder),
            "LOG": str(self.log),
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{role}_NAME": "Sven" for role in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{role}_EMAIL": "sven@example.org" for role in ("AUTHOR", "COMMITTER")},
        }
        self.git("init", "-q", "--bare", "-b", "main", str(self.folder / "remote"), cwd=self.folder)
        self.git("clone", "-q", str(self.folder / "remote"), str(self.work), cwd=self.folder)
        self.git("checkout", "-q", "-B", "main")
        shutil.copytree(HOOKS, self.work / ".githooks")
        self.commit(**FILES)
        self.git("push", "-q", "origin", "main")

    def git(self, *args: str, cwd: Path | None = None, red: str = "") -> subprocess.CompletedProcess:
        """Run git without hooks unless the arguments switch them on."""
        environment = {**self.environment, **({"RED": red} if red else {})}
        return subprocess.run(
            ["git", *args], cwd=cwd or self.work, env=environment, capture_output=True, text=True, check=False
        )

    def write(self, **files: str) -> None:
        """Write files into the working tree."""
        for name, text in files.items():
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            (self.work / name).write_text(text)

    def commit(self, **files: str) -> None:
        """Commit these files without a hook."""
        self.write(**files)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a change")

    def push(self, *args: str, red: str = "") -> subprocess.CompletedProcess:
        """Push with the hooks on."""
        return self.git("-c", "core.hooksPath=.githooks", "push", *args, red=red)

    def commit_with_hooks(self, *args: str, red: str = "") -> subprocess.CompletedProcess:
        """Commit with the hooks on."""
        return self.git("-c", "core.hooksPath=.githooks", "commit", "-m", "a change", *args, red=red)

    def commands(self) -> str:
        """Return the log of the commands the hooks ran."""
        return self.log.read_text() if self.log.exists() else ""

    def remote_branches(self) -> str:
        """Return the names of the remote's branches."""
        return self.git("ls-remote", "--heads", "origin").stdout


def filtered(name_status: str) -> str:
    return subprocess.run([HOOKS / "relevant"], input=name_status, capture_output=True, text=True, check=True).stdout


def workers(cores: str) -> str:
    return subprocess.run([HOOKS / "workers", cores], capture_output=True, text=True, check=True).stdout.strip()


def test_files_no_test_opens_are_not_relevant() -> None:
    """Given a change to a workflow, a hook, an eval and the ignore list
    When the paths are filtered
    Then none is left
    """
    changes = "M\t.github/workflows/ci.yml\nA\t.githooks/x\nM\tevals/run.py\nM\t.gitignore\n"
    assert filtered(changes) == ""


def test_markdown_configuration_and_unknown_files_are_relevant() -> None:
    """Given a change to Markdown, the project file, a source file and a file nobody listed
    When the paths are filtered
    Then all are left
    """
    changes = "M\tCHANGELOG.md\nM\tpyproject.toml\nM\tsrc/a.py\nA\tnew.toml\n"
    assert filtered(changes) == "CHANGELOG.md\npyproject.toml\nsrc/a.py\nnew.toml\n"


def test_a_deleted_file_is_always_relevant() -> None:
    """Given the deletion of an image that a doc may link to
    When the paths are filtered
    Then it is left
    """
    assert filtered("D\tassets/hero.png\n") == "assets/hero.png\n"


def test_the_workers_are_half_the_cores_and_at_least_two() -> None:
    """Given machines with eight, two and one core
    When the workers are counted
    Then they are four, two and two
    """
    assert workers("8") == "4"
    assert workers("2") == "2"
    assert workers("1") == "2"


def test_a_new_branch_with_a_source_change_runs_the_gates_and_the_suite() -> None:
    """Given a new branch that changes a source file
    When it is pushed
    Then the static gates and the suite ran and the branch arrived
    """
    repo = Repository()
    repo.git("checkout", "-q", "-b", "garnet")
    repo.commit(**{"src/cabinet.py": "garnet"})
    result = repo.push("origin", "garnet")
    assert result.returncode == 0, result.stderr
    assert "uvx ruff check . [garnet]" in repo.commands()
    assert SUITE in repo.commands()
    assert "refs/heads/garnet" in repo.remote_branches()


def test_a_push_of_a_workflow_change_runs_the_gates_without_the_suite() -> None:
    """Given a commit on main that changes a workflow only
    When it is pushed
    Then the static gates ran and the suite did not
    """
    repo = Repository()
    repo.commit(**{".github/workflows/ci.yml": "name: gate"})
    assert repo.push("origin", "main").returncode == 0
    assert "uvx ruff check ." in repo.commands()
    assert SUITE not in repo.commands()


def test_a_follow_up_push_is_judged_by_what_it_adds_to_the_remote_branch() -> None:
    """Given a pushed branch that changed a source file and a new commit on a workflow only
    When the branch is pushed again
    Then the suite did not run
    """
    repo = Repository()
    repo.git("checkout", "-q", "-b", "garnet")
    repo.commit(**{"src/cabinet.py": "garnet"})
    repo.git("push", "-q", "origin", "garnet")
    repo.commit(**{".github/workflows/ci.yml": "name: gate"})
    assert repo.push("origin", "garnet").returncode == 0
    assert SUITE not in repo.commands()


def test_a_filter_that_cannot_run_does_not_skip_the_suite() -> None:
    """Given a source change and a filter that fails without output
    When the change is pushed
    Then the suite ran
    """
    repo = Repository()
    repo.commit(**{"src/cabinet.py": "garnet"})
    repo.write(**{".githooks/relevant": "#!/bin/sh\nexit 1\n"})
    assert repo.push("origin", "main").returncode == 0
    assert SUITE in repo.commands()


def test_a_file_moved_from_the_evals_into_the_source_runs_the_suite() -> None:
    """Given an eval on the remote's main that a commit moves into src/
    When the commit is pushed to a new branch and to main
    Then the suite ran both times
    """
    repo = Repository()
    repo.commit(**{"evals/drawer.py": "a drawer of garnets"})
    repo.git("push", "-q", "origin", "main")
    repo.git("mv", "evals/drawer.py", "src/drawer.py")
    repo.commit()
    assert repo.push("origin", "main:garnet").returncode == 0
    assert repo.push("origin", "main").returncode == 0
    assert repo.commands().count(SUITE) == 2


def test_deleting_a_branch_checks_nothing() -> None:
    """Given a branch on the remote
    When it is deleted by a push
    Then nothing ran and the branch is gone
    """
    repo = Repository()
    repo.git("push", "-q", "origin", "main:garnet")
    assert repo.push("origin", "--delete", "garnet").returncode == 0
    assert repo.commands() == ""
    assert "garnet" not in repo.remote_branches()


def test_a_tag_on_a_pushed_commit_checks_nothing() -> None:
    """Given an annotated tag on a commit the remote's main holds
    When the tag is pushed
    Then nothing ran
    """
    repo = Repository()
    repo.git("tag", "-a", "v1", "-m", "v1")
    assert repo.push("origin", "v1").returncode == 0
    assert repo.commands() == ""


def test_a_branch_and_a_tag_on_one_commit_are_checked_once() -> None:
    """Given a new commit on main with a tag
    When both are pushed together
    Then the suite ran once
    """
    repo = Repository()
    repo.commit(**{"src/cabinet.py": "garnet"})
    repo.git("tag", "v1")
    assert repo.push("origin", "main", "v1").returncode == 0
    assert repo.commands().count(SUITE) == 1


def test_a_branch_that_is_not_checked_out_is_checked_at_its_own_commit() -> None:
    """Given a branch with garnet while main with quartz is checked out
    When the branch is pushed
    Then the suite saw garnet
    """
    repo = Repository()
    repo.git("checkout", "-q", "-b", "garnet")
    repo.commit(**{"src/cabinet.py": "garnet"})
    repo.git("checkout", "-q", "main")
    assert repo.push("origin", "garnet").returncode == 0
    assert f"{SUITE} -q -n auto --dist loadfile" in repo.commands()
    assert "[garnet]" in repo.commands()
    assert "[quartz]" not in repo.commands()


def test_an_uncommitted_edit_is_not_what_a_push_checks() -> None:
    """Given a commit with garnet and an uncommitted edit to topaz
    When the commit is pushed
    Then the gates saw garnet and the edit is still there
    """
    repo = Repository()
    repo.commit(**{"src/cabinet.py": "garnet"})
    repo.write(**{"src/cabinet.py": "topaz"})
    assert repo.push("origin", "main").returncode == 0
    assert "[garnet]" in repo.commands()
    assert "[topaz]" not in repo.commands()
    assert (repo.work / "src/cabinet.py").read_text() == "topaz"


def test_a_red_suite_stops_the_push() -> None:
    """Given a source change whose suite fails
    When it is pushed
    Then the push fails, says why and the remote lacks the branch
    """
    repo = Repository()
    repo.commit(**{"src/cabinet.py": "garnet"})
    result = repo.push("origin", "main:garnet", red="pytest")
    assert result.returncode != 0
    assert "the suite is red" in result.stderr
    assert "garnet" not in repo.remote_branches()


def test_a_red_static_gate_stops_the_push_before_the_suite() -> None:
    """Given a source change that ruff rejects
    When it is pushed
    Then the push fails, the other gates still ran and the suite did not
    """
    repo = Repository()
    repo.commit(**{"src/cabinet.py": "garnet"})
    result = repo.push("origin", "main", red="ruff")
    assert result.returncode != 0
    assert "pyrefly check" in repo.commands()
    assert SUITE not in repo.commands()


def test_a_push_runs_every_static_gate_of_ci() -> None:
    """Given a commit that changes a Markdown file and a test module
    When it is pushed
    Then each static gate ran, those on changed lines and modules against main
    """
    repo = Repository()
    base = repo.git("rev-parse", "main").stdout.strip()
    repo.commit(**{"README.md": "The drawer.", "tests/unit/test_cabinet.py": "# garnet"})
    assert repo.push("origin", "main").returncode == 0
    assert "uv sync -q --locked --all-extras [" in repo.commands()
    assert "uvx ruff check . [" in repo.commands()
    assert "uv run -q scripts/check_suppressions.py [" in repo.commands()
    assert "uv run -q pyrefly check [" in repo.commands()
    assert "uv run -q scripts/test_drawer.py [" in repo.commands()
    assert f"uv run -q scripts/check_wrap.py --since {base} [" in repo.commands()
    assert "uv run -q scripts/testrules.py tests/unit/test_cabinet.py [" in repo.commands()


def test_each_red_static_gate_stops_the_push() -> None:
    """Given a commit that changes a test module
    When it is pushed once per static gate, with that gate red
    Then no push succeeded and the remote's main did not move
    """
    repo = Repository()
    base = repo.git("rev-parse", "main").stdout.strip()
    repo.commit(**{"tests/unit/test_cabinet.py": "# garnet"})
    assert [gate for gate in PUSH_GATES if repo.push("origin", "main", red=gate).returncode == 0] == []
    assert base in repo.remote_branches()


def test_the_environment_of_the_developer_does_not_reach_the_gates_of_a_push() -> None:
    """Given a shell with an active virtual environment and a project environment for uv
    When a source change is pushed
    Then the suite ran and no command saw either
    """
    repo = Repository()
    repo.environment |= {"VIRTUAL_ENV": "/cabinet", "UV_PROJECT_ENVIRONMENT": "/cabinet"}
    repo.commit(**{"src/cabinet.py": "garnet"})
    assert repo.push("origin", "main").returncode == 0
    assert SUITE in repo.commands()
    assert "/cabinet" not in repo.commands()


def test_without_a_known_base_the_suite_runs() -> None:
    """Given a clone that knows no remote main and a commit on a workflow only
    When it is pushed to a new branch
    Then the suite ran and the hook names the gates it left out
    """
    repo = Repository()
    repo.commit(**{".github/workflows/ci.yml": "name: gate"})
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    result = repo.push("origin", "main:garnet")
    assert result.returncode == 0
    assert SUITE in repo.commands()
    assert "no common history with main" in result.stdout + result.stderr


def test_a_commit_older_than_the_hooks_is_pushed_with_a_notice() -> None:
    """Given a branch whose commit has no hooks while main has them
    When the branch is pushed from main
    Then the push succeeds and says that nothing was checked
    """
    repo = Repository()
    repo.git("checkout", "-q", "-b", "garnet")
    shutil.rmtree(repo.work / ".githooks")
    repo.commit()
    repo.git("checkout", "-q", "main")
    result = repo.push("origin", "garnet")
    assert result.returncode == 0
    assert "NOTHING was checked" in result.stdout + result.stderr
    assert repo.commands() == ""


def test_a_push_from_a_linked_worktree_leaks_no_git_variable_into_the_gates() -> None:
    """Given a linked worktree, for which git exports GIT_DIR to a hook
    When its branch is pushed
    Then the suite ran without GIT_DIR and no temporary clone is left
    """
    repo = Repository()
    linked = repo.folder / "linked"
    repo.git("worktree", "add", "-q", "-b", "garnet", str(linked))
    (linked / "src/cabinet.py").write_text("garnet")
    repo.git("commit", "-q", "-a", "-m", "a change", cwd=linked)
    result = repo.git("-c", "core.hooksPath=.githooks", "push", "origin", "garnet", cwd=linked)
    assert result.returncode == 0, result.stderr
    assert SUITE in repo.commands()
    assert "GIT_DIR=" not in repo.commands()
    assert list(repo.folder.glob("datacrystal-push.*")) == []


def test_a_commit_checks_what_is_staged_and_runs_no_test() -> None:
    """Given garnet staged and topaz in the working tree
    When it is committed
    Then the static checks saw garnet and the suite did not run
    """
    repo = Repository()
    repo.write(**{"src/cabinet.py": "garnet"})
    repo.git("add", "-A")
    repo.write(**{"src/cabinet.py": "topaz"})
    assert repo.commit_with_hooks().returncode == 0
    assert "uvx ruff check . [garnet]" in repo.commands()
    assert "pyrefly check [garnet]" in repo.commands()
    assert SUITE not in repo.commands()


def test_a_commit_of_all_changes_checks_the_index_it_builds() -> None:
    """Given an unstaged edit to garnet
    When it is committed with -a
    Then the static checks saw garnet
    """
    repo = Repository()
    repo.write(**{"src/cabinet.py": "garnet"})
    assert repo.commit_with_hooks("-a").returncode == 0
    assert "uvx ruff check . [garnet]" in repo.commands()


def test_a_commit_runs_the_test_rules_on_the_staged_test_modules_only() -> None:
    """Given one staged test module beside one that did not change
    When it is committed
    Then the test rules ran on the staged one
    """
    repo = Repository()
    repo.write(**{"tests/unit/test_drawer.py": ""})
    repo.git("add", "-A")
    assert repo.commit_with_hooks().returncode == 0
    assert "testrules.py tests/unit/test_drawer.py [" in repo.commands()


def test_a_commit_runs_every_static_check() -> None:
    """Given a staged change
    When it is committed
    Then the staged lines, the suppressions and the types with every extra were checked
    """
    repo = Repository()
    repo.write(**{"README.md": "The drawer."})
    assert repo.commit_with_hooks("-a").returncode == 0
    assert "/scripts/check_wrap.py --staged [" in repo.commands()
    assert "uv run -q scripts/check_suppressions.py [" in repo.commands()
    assert "uv run -q --frozen --all-extras --project " in repo.commands()


def test_each_red_static_check_stops_the_commit() -> None:
    """Given a changed test module
    When it is committed once per static check, with that check red
    Then no commit succeeded and the branch did not move
    """
    repo = Repository()
    base = repo.git("rev-parse", "main").stdout
    repo.write(**{"tests/unit/test_cabinet.py": "# garnet"})
    assert [gate for gate in COMMIT_GATES if repo.commit_with_hooks("-a", red=gate).returncode == 0] == []
    assert repo.git("rev-parse", "main").stdout == base


def test_a_finding_stops_the_commit() -> None:
    """Given a staged change that ruff rejects
    When it is committed
    Then the commit fails and the hook says what to do
    """
    repo = Repository()
    result = repo.commit_with_hooks("--allow-empty", red="ruff")
    assert result.returncode != 0
    assert "fix the findings above" in result.stderr


def failure(test: Callable[[], None]) -> str | None:
    """Run the test and return its assertion message, or None when it passed."""
    try:
        test()
    except AssertionError as problem:
        return str(problem)
    return None


def main() -> int:
    tests: list[tuple[str, Callable[[], None]]] = [
        (n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)
    ]
    with tempfile.TemporaryDirectory(prefix="githooks-tests-") as folder:
        tempfile.tempdir = folder  # every scratch repository goes with this folder
        with ThreadPoolExecutor(max_workers=4) as pool:  # a test only waits for git: 8 s, 28 s in turn
            problems = list(pool.map(failure, [test for _, test in tests]))
    failed = [(name, problem) for (name, _), problem in zip(tests, problems, strict=True) if problem is not None]
    for name, problem in failed:
        print(f"FAIL {name}: {problem}")
    print(f"{len(tests) - len(failed)}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
