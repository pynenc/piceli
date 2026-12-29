"""``scripts/tree_tested.py`` and the CI jobs its answer can skip."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "tree_tested.py"
SHA, HEAD = "a" * 40, "b" * 40


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tree_tested", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["tree_tested"] = module
    spec.loader.exec_module(module)
    return module


tt = _load()


def _run(status: str, conclusion: str | None = None) -> dict[str, Any]:
    return {"status": status, "conclusion": conclusion}


class FakeGitHub:
    """The requests the script makes; ``runs`` is one answer per poll."""

    def __init__(
        self,
        *runs: list[dict[str, Any]],
        head_tree: str = "tree",
        listed: bool = True,
        merged_as: str = SHA,
    ) -> None:
        self.runs = list(runs)
        self.head_tree = head_tree
        self.listed = listed
        self.pull = {
            "merged_at": "2026-01-01T00:00:00Z",
            "merge_commit_sha": merged_as,
            "head": {"sha": HEAD},
        }
        self.slept: list[float] = []

    def __call__(self, path: str) -> Any:
        if path == f"repos/o/n/commits/{SHA}":
            message = "feat: a thing (#7)\n\nBody (#8)"
            return {"commit": {"message": message, "tree": {"sha": "tree"}}}
        if path == f"repos/o/n/commits/{HEAD}":
            return {"commit": {"message": "x", "tree": {"sha": self.head_tree}}}
        if path == f"repos/o/n/commits/{SHA}/pulls":
            return [self.pull] if self.listed else []
        if path == "repos/o/n/pulls/7":
            return self.pull
        assert path == (
            f"repos/o/n/actions/workflows/ci.yml/runs?head_sha={HEAD}&event=pull_request"
        )
        answer = self.runs.pop(0) if len(self.runs) > 1 else self.runs[0]
        return {"workflow_runs": answer}

    def ask(self, **options: Any) -> bool:
        ok, _ = tt.tested("o/n", SHA, fetch=self, sleep=self.slept.append, **options)
        return bool(ok)


PASSED = _run("completed", "success")


def test_a_passing_run_on_the_same_files_counts() -> None:
    github = FakeGitHub([_run("completed", "cancelled"), PASSED])
    assert github.ask()
    assert github.slept == []


def test_a_run_that_has_not_ended_yet_is_waited_for() -> None:
    # Automatic merging merges before the jobs that are not required end.
    github = FakeGitHub([_run("in_progress")], [_run("in_progress")], [PASSED])
    assert github.ask()
    assert len(github.slept) == 2


def test_the_wait_ends() -> None:
    github = FakeGitHub([_run("queued")])
    assert not github.ask(wait=60)
    assert sum(github.slept) == 60


@pytest.mark.parametrize(
    "github",
    [
        pytest.param(FakeGitHub([_run("completed", "failure")]), id="failed"),
        pytest.param(
            FakeGitHub([_run("in_progress")], [_run("completed", "failure")]),
            id="failed-later",
        ),
        pytest.param(FakeGitHub([]), id="no-run"),
        pytest.param(FakeGitHub([PASSED], head_tree="other"), id="other-files"),
        pytest.param(
            FakeGitHub([PASSED], listed=False, merged_as="c" * 40), id="not-its-merge"
        ),
    ],
)
def test_anything_else_is_not_tested(github: FakeGitHub) -> None:
    assert not github.ask()


def test_an_empty_list_of_pulls_falls_back_to_the_subject() -> None:
    assert FakeGitHub([PASSED], listed=False).ask()


def test_an_unreachable_api_means_not_tested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def down(path: str) -> Any:
        raise OSError("down")

    assert tt.main(["--repo", "o/n", "--sha", SHA], fetch=down) == 0
    assert output.read_text() == "ok=false\n"
    assert "cannot tell: OSError: down" in capsys.readouterr().out

    assert tt.main(["--repo", "o/n", "--sha", SHA], fetch=FakeGitHub([PASSED])) == 0
    assert output.read_text() == "ok=false\nok=true\n"


# --------------------------------------------------------------- the workflow


def test_ci_jobs_run_unless_the_answer_is_exactly_true() -> None:
    # GitHub counts a skipped required check as passed, so a pull request must
    # never skip one: `tested` answers only on pushes, and a missing answer runs.
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    assert jobs["tested"]["if"] == "github.event_name == 'push'"
    assert jobs["tested"]["continue-on-error"] is True
    gated = {name for name, job in jobs.items() if job.get("needs") == "tested"}
    assert gated == {
        "lint",
        "test",
        "evals",
        "comparisons",
        "kind-nodes",
        "package",
        "build-spec-arm64",
        "docs",
    }
    for name in gated:
        assert jobs[name]["if"] == (
            "${{ !cancelled() && needs.tested.outputs.ok != 'true' }}"
        )
    # A job behind them starts with a status function: without one, GitHub
    # skips it because `tested`, further up, was skipped.
    for name in ("integration", "coverage", "publish-testpypi"):
        assert "!cancelled()" in jobs[name]["if"]
