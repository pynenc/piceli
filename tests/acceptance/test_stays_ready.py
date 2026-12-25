"""Acceptance: a deploy is done only when its workloads stay ready.

A container without a readiness probe counts as ready from its start, also when
it crashes a moment later, so one look is not enough.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.k8s.cli import app as cli
from piceli.k8s.ops import executor
from tests.acceptance import test_release_cli

#: The release spec fixture of the release CLI tests (fake API, one Deployment).
release_env = test_release_cli.release_env


@pytest.fixture(autouse=True)
def _short_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor, "STEADY_SECONDS", 0.2)
    monkeypatch.setattr(executor, "_STEADY_LOOK_SECONDS", 0.05)


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(
        executor.PlanExecutor, "_note", lambda _, text, **__: said.append(text)
    )
    return said


def _apply(tmp_path: Any) -> tuple[int, dict[str, Any]]:
    spec = str(tmp_path / "release.toml")
    result = CliRunner().invoke(
        cli, ["release", "apply", "--auto-approve", "--spec", spec]
    )
    return result.exit_code, json.loads(result.stdout)


def _in_the_window(
    api: Any, notes: list[str], act: Callable[[int], None]
) -> Callable[[dict[str, Any], str], bool]:
    """Call ``act(n)`` before the n-th read of the workload in the window."""
    reads = 0

    def intercept(request: dict[str, Any], phase: str) -> bool:
        nonlocal reads
        if (
            phase == "received"
            and request["method"] == "GET"
            and request["path"].endswith("/deployments/worker")
            and any("stay ready" in note for note in notes)
        ):
            reads += 1
            act(reads)
        return False

    return intercept


def _set_ready(api: Any, ready: bool) -> None:
    api.ready = ready
    api._readiness(api.objects[("Deployment", "worker")])


def test_a_workload_that_crashes_after_it_was_ready_fails(
    release_env: Any, notes: list[str]
) -> None:
    api, tmp_path = release_env

    def crash(read: int) -> None:
        if read == 2:
            _set_ready(api, False)
            api.fail_pods("worker", logs="no settings file\n")

    api.intercept = _in_the_window(api, notes, crash)
    code, applied = _apply(tmp_path)
    assert code == 1
    assert applied["reason"] == "apply-crashloop"
    [workload] = applied["diagnosis"]["workloads"]
    assert (workload["name"], workload["fatal"]) == ("worker", True)


def test_a_workload_that_is_ready_again_is_watched_anew(
    release_env: Any, notes: list[str]
) -> None:
    api, tmp_path = release_env
    reads = []

    def dip(read: int) -> None:
        reads.append(read)
        if read in {2, 3}:
            _set_ready(api, read == 3)

    api.intercept = _in_the_window(api, notes, dip)
    code, applied = _apply(tmp_path)
    assert code == 0, applied
    # Read 3 finds it ready; the whole window follows, not the rest of one.
    assert len(reads) >= 3 + 4


def test_an_unchanged_workload_is_not_watched(
    release_env: Any, notes: list[str]
) -> None:
    _, tmp_path = release_env
    assert _apply(tmp_path)[0] == 0
    assert sum("stay ready" in note for note in notes) == 1
    assert _apply(tmp_path)[0] == 0
    assert sum("stay ready" in note for note in notes) == 1
