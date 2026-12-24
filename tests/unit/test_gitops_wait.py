"""``piceli gitops wait`` and the status summary for coding agents (0.17.0)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.gitops.wait import outcome, retry_cause, summary
from piceli.k8s.cli import app as cli

OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
HASH = "sha256:" + "a" * 64


def _doc(**record: Any) -> dict[str, Any]:
    base = {
        "branch": "main",
        "state": "pending",
        "commit": NEW,
        "revision": {"infra": "9" * 40, "product": NEW},
        "deployed_commit": OLD,
        "deployed_revision": {"infra": "9" * 40, "product": OLD},
        "attempts": 0,
    }
    return {"schema": "piceli.gitops-status.v1", "envs": {"main": {**base, **record}}}


def test_the_wait_goes_on_until_the_commit_runs() -> None:
    assert outcome(_doc(), "main", NEW[:7], seen=False)[0] is None
    state, body = outcome(
        _doc(
            state="deployed",
            deployed_commit=NEW,
            deployed_revision={"infra": "9" * 40, "product": NEW},
        ),
        "main",
        NEW[:7],
        seen=True,
    )
    assert state == "deployed" and body["deployed_revision"]["product"] == NEW


def test_a_failed_deploy_ends_the_wait_with_its_stage_and_cause() -> None:
    state, body = outcome(
        _doc(
            state="failed",
            reason="restore-point-copy-failed",
            failed_stage="backup",
            failure={"writers_started": ["StatefulSet/db"]},
            attempts=4,
        ),
        "main",
        NEW[:12],
        seen=True,
    )
    assert state == "failed"
    assert body["stage"] == "backup" and body["cause"] == "restore-point-copy-failed"
    assert body["last_error"]["failure"] == {"writers_started": ["StatefulSet/db"]}


def test_retries_are_waited_through() -> None:
    state, body = outcome(
        _doc(
            state="retrying",
            reason="component-build-failed",
            failed_stage="build",
            attempts=1,
            next_attempt_at=1_790_000_060.0,
        ),
        "main",
        NEW[:7],
        seen=True,
    )
    assert state is None
    assert body["attempt"] == 1 and body["next_retry_at"] == "2026-09-21T14:14:20Z"
    assert body["last_error"]["stage"] == "build"


def test_a_newer_revision_supersedes_a_commit_seen_before() -> None:
    newer = _doc(commit=NEWER, revision={"infra": "9" * 40, "product": NEWER})
    assert outcome(newer, "main", NEW[:7], seen=True)[0] == "superseded"
    # Never seen yet (the controller has not polled since the push): wait.
    assert outcome(newer, "main", NEW[:7], seen=False)[0] is None


def test_approval_and_declared_stops_end_the_wait() -> None:
    state, body = outcome(
        _doc(state="approval-required", plan_hash="sha256:" + "d" * 64),
        "main",
        NEW[:7],
        seen=False,
    )
    assert state == "approval-required" and body["plan_hash"].startswith("sha256:")
    assert outcome(_doc(state="stopped"), "main", NEW[:7], seen=False)[0] == "stopped"


def test_the_summary_shows_the_running_stage() -> None:
    view = summary(
        _doc(
            in_progress={
                "action": "deploy",
                "since": "2026-10-07T08:46:00Z",
                "stage": "backup",
                "stage_since": "2026-10-07T08:50:00Z",
            }
        )
    )["main"]
    assert view["stage"] == "backup" and view["since"] == "2026-10-07T08:50:00Z"
    assert view["last_error"] is None


def _write_status(state_dir: Path, document: dict[str, Any]) -> None:
    from piceli.gitops.state import DirectoryChannel

    DirectoryChannel(state_dir).publish(document)


def test_the_wait_command_returns_deployed(tmp_path: Path) -> None:
    document = _doc(
        state="deployed",
        deployed_commit=NEW,
        deployed_revision={"infra": "9" * 40, "product": NEW},
    )
    document["controller"] = {"state": "running"}
    _write_status(tmp_path, document)
    result = CliRunner().invoke(
        cli,
        ["gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path), "--json"],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["schema"] == "piceli.gitops-wait.v1" and body["state"] == "deployed"


def test_the_wait_command_times_out(tmp_path: Path) -> None:
    _write_status(tmp_path, _doc())
    result = CliRunner().invoke(
        cli,
        [
            "gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path),
            "--timeout", "1", "--interval", "1", "--stall", "0", "--json",
        ],
    )  # fmt: skip
    assert result.exit_code == 1
    assert json.loads(result.stdout)["state"] == "timed-out"


@pytest.mark.parametrize("commit", ["abc", "not-a-commit", "A" * 40])
def test_the_wait_refuses_what_is_no_commit(tmp_path: Path, commit: str) -> None:
    result = CliRunner().invoke(
        cli, ["gitops", "wait", "main", commit, "--state-dir", str(tmp_path), "--json"]
    )
    assert result.exit_code == 2
    assert json.loads(result.stdout)["reason"] == "gitops-request-invalid"


def test_status_json_has_a_summary_per_environment(tmp_path: Path) -> None:
    document = _doc(state="retrying", reason="component-build-failed", attempts=2)
    document["controller"] = {"state": "running"}
    _write_status(tmp_path, document)
    result = CliRunner().invoke(
        cli, ["gitops", "status", "--state-dir", str(tmp_path), "--json"]
    )
    assert result.exit_code == 0, result.stderr
    view = json.loads(result.stdout)["summary"]["main"]
    assert (
        view["attempt"] == 2
        and view["last_error"]["reason"] == "component-build-failed"
    )


def test_status_and_wait_print_gits_error_and_the_check_details(tmp_path: Path) -> None:
    """0.19: the cause, not only its code."""
    detail = (
        "product: git ls-remote failed (exit 128): remote: Invalid username or token."
    )
    document = _doc(
        state="deployed",
        deployed_commit=OLD,
        health="degraded",
        verification={
            "failed": [
                {
                    "check": "dashboards",
                    "code": "check-failed",
                    "detail": "stale source",
                }
            ]
        },
    )
    document["controller"] = {
        "state": "degraded",
        "last_error": "gitops-git-failed",
        "last_error_detail": detail,
        "poll_failures": 3,
    }
    document["sources"] = {
        "product": {"error": "gitops-git-failed", "error_detail": detail[9:]}
    }
    _write_status(tmp_path, document)
    status = CliRunner().invoke(cli, ["gitops", "status", "--state-dir", str(tmp_path)])
    assert f"last error: gitops-git-failed: {detail}" in status.stderr
    assert "source product: git ls-remote failed (exit 128)" in status.stderr
    assert "failing checks: dashboards (stale source)" in status.stderr
    waited = CliRunner().invoke(
        cli,
        ["gitops", "wait", "main", NEWER[:7], "--state-dir", str(tmp_path), "--json"],
    )
    assert waited.exit_code == 1
    body = json.loads(waited.stdout)
    assert body["state"] == "failed" and body["cause"] == "gitops-git-failed"
    assert f"controller: {detail} (gitops-git-failed)" in waited.stderr
    assert "failing checks: dashboards: stale source" in waited.stderr


def test_gitops_cache_clear_records_a_request(tmp_path: Path) -> None:
    """0.19."""
    from piceli.gitops.state import DirectoryChannel

    result = CliRunner().invoke(
        cli,
        [
            "gitops",
            "cache",
            "clear",
            "--crate",
            "geometry",
            "--state-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["state"] == "requested" and body["crates"] == ["geometry"]
    pending = DirectoryChannel(tmp_path).requests()
    assert [item["kind"] for item in pending.values()] == ["cache-clear"]


def test_a_timed_out_status_read_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from urllib3.exceptions import ReadTimeoutError

    from piceli.gitops.state import DirectoryChannel

    document = _doc(
        state="deployed",
        deployed_commit=NEW,
        deployed_revision={"infra": "9" * 40, "product": NEW},
    )
    document["controller"] = {"state": "running"}
    _write_status(tmp_path, document)
    real = DirectoryChannel.read_status
    failures = [ReadTimeoutError(None, "/", "read timed out")]  # type: ignore[arg-type]

    def flaky(self: Any) -> Any:
        if failures:
            raise failures.pop()
        return real(self)

    monkeypatch.setattr(DirectoryChannel, "read_status", flaky)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    result = CliRunner().invoke(
        cli,
        [
            "gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path),
            "--interval", "1", "--json",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["state"] == "deployed"
    # 0.114.0: the error's own words too
    assert "status read failed (ReadTimeoutError: " in result.stderr
    assert "read timed out); retrying" in result.stderr


# ------------------------------------------------ progress, not total time (0.102.0)


def _building(
    beat: str, *, host_seen: str, progress: str, host: str = "builder-1"
) -> dict:
    """A status whose build for ``main`` is claimed by ``host``."""
    document = _doc(state="retrying", reason="build-waiting")
    document["controller"] = {
        "heartbeat_at": beat,
        "builds_wanted": [
            {
                "id": "b1",
                "owner": "main",
                "claimed": {"host": host, "at": "2026-12-03T16:16:00Z"},
                "progress": {"at": progress, "stage": "compile"},
            }
        ],
        "build_hosts": {host: {"seen_at": host_seen}},
    }
    return document


def test_a_long_build_that_keeps_reporting_never_stalls() -> None:
    from piceli.gitops.wait import Stall

    stall = Stall(600)
    for tick in range(40):  # 40 minutes, far over --stall, all alive
        stamp = f"2026-12-03T16:{tick:02d}:00Z"
        document = _building(stamp, host_seen=stamp, progress=stamp)
        assert stall.observe(document, "main", tick * 60.0) is None


def test_a_build_queued_for_a_host_is_not_stalled_while_the_controller_beats() -> None:
    from piceli.gitops.wait import Stall

    stall = Stall(600)
    for tick in range(30):
        document = _doc(state="retrying", reason="build-waiting")
        document["controller"] = {"heartbeat_at": f"2026-12-03T16:{tick:02d}:00Z"}
        assert stall.observe(document, "main", tick * 60.0) is None


def test_a_silent_controller_stalls_the_wait() -> None:
    from piceli.gitops.wait import Stall

    stall = Stall(600)
    document = _building("2026-12-03T16:00:00Z", host_seen="x", progress="x")
    assert stall.observe(document, "main", 0.0) is None
    assert stall.observe(document, "main", 599.0) is None
    found = stall.observe(document, "main", 601.0)
    assert found is not None and found["cause"] == "controller-not-live"


def test_a_silent_build_host_stalls_the_wait_while_the_controller_lives() -> None:
    from piceli.gitops.wait import Stall

    stall = Stall(600)
    found = None
    for tick in range(15):
        beat = f"2026-12-03T16:{tick:02d}:00Z"
        document = _building(beat, host_seen="T0", progress="T0")
        found = stall.observe(document, "main", tick * 60.0)
        if found:
            break
    assert found is not None
    assert found["cause"] == "build-host-silent" and found["host"] == "builder-1"


def test_a_new_claiming_host_restarts_the_host_clock() -> None:
    from piceli.gitops.wait import Stall

    stall = Stall(600)
    for tick in range(9):
        beat = f"2026-12-03T16:{tick:02d}:00Z"
        stall.observe(
            _building(beat, host_seen="T0", progress="T0"), "main", tick * 60.0
        )
    other = _building("2026-12-03T16:09:00Z", host_seen="T1", progress="T1", host="b2")
    assert stall.observe(other, "main", 11 * 60.0) is None


def test_the_wait_command_ends_stalled_and_says_why(tmp_path: Path) -> None:
    document = _building("2026-12-03T16:00:00Z", host_seen="T0", progress="T0")
    _write_status(tmp_path, document)
    result = CliRunner().invoke(
        cli,
        [
            "gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path),
            "--timeout", "0", "--stall", "1", "--interval", "1", "--json",
        ],
    )  # fmt: skip
    assert result.exit_code == 1, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["state"] == "stalled" and body["cause"] == "controller-not-live"
    assert body["stalled"]["silent_seconds"] >= 1
    assert "stalled: controller-not-live" in result.stderr


# ------------------------------- passed-over commits and sent approvals (0.102.0)


def _polled(poll: str, **record: Any) -> dict[str, Any]:
    document = _doc(**record)
    document["controller"] = {"last_poll": poll, "heartbeat_at": poll}
    return document


def test_a_commit_the_controller_never_names_is_superseded_after_two_polls() -> None:
    from piceli.gitops.wait import Unnamed

    watch = Unnamed()
    moved = {"revision": {"infra": "9" * 40, "product": NEWER}, "commit": NEWER}
    answers = [
        watch.observe(_polled(f"2026-12-03T16:0{n}:00Z", **moved), seen=False)
        for n in range(4)
    ]
    assert answers == [False, False, True, True]


def test_a_named_commit_is_never_passed_over() -> None:
    from piceli.gitops.wait import Unnamed

    watch = Unnamed()
    for n in range(5):
        assert not watch.observe(_polled(f"2026-12-03T16:0{n}:00Z"), seen=True)


def test_an_approval_already_sent_is_waited_for() -> None:
    from piceli.gitops.wait import approval_pending

    queued = {"k": {"kind": "approve", "env": "main", "plan_hash": "sha256:a"}}
    assert approval_pending(queued, "main", "sha256:a")
    assert not approval_pending(queued, "main", "sha256:b")
    assert not approval_pending(queued, "staging", "sha256:a")
    assert not approval_pending({}, "main", "sha256:a")


def test_the_wait_command_prints_the_approval_to_run(tmp_path: Path) -> None:
    """At once, exit 3, with the exact command (0.131.0)."""
    _write_status(tmp_path, _doc(state="approval-required", plan_hash=HASH))
    result = CliRunner().invoke(
        cli,
        ["gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path), "--json"],
    )
    assert result.exit_code == 3, result.output
    command = f"piceli gitops approve main {HASH} --state-dir {tmp_path}"
    assert json.loads(result.stdout)["approve_command"] == command
    assert f"approve with:\n  {command}\n" in result.stderr


def test_the_approve_command_names_the_controller_it_reads() -> None:
    from piceli.gitops.wait import approve_command

    assert approve_command("main", HASH) == f"piceli gitops approve main {HASH}"
    assert approve_command(
        "main",
        HASH,
        kubeconfig=Path("my dir/kc"),
        context="lab",
        namespace="ops",
        transport="http",
    ) == (
        f"piceli gitops approve main {HASH} --kubeconfig 'my dir/kc' --context lab "
        "--namespace ops --transport http"
    )


def test_the_wait_command_waits_for_a_sent_approval(tmp_path: Path) -> None:
    from piceli.gitops.state import DirectoryChannel, approve_request

    _write_status(tmp_path, _doc(state="approval-required", plan_hash=HASH))
    key, body = approve_request("main", HASH, via="cli")
    DirectoryChannel(tmp_path).add_request(key, body)
    result = CliRunner().invoke(
        cli,
        [
            "gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path),
            "--timeout", "1", "--interval", "1", "--stall", "0", "--json",
        ],
    )  # fmt: skip
    body = json.loads(result.stdout)
    assert body["state"] == "timed-out" and body["approval_pending"] is True
    assert result.exit_code == 1


# ------------------------------------------------ a retry says why (0.114.0)


def _retrying(**record: Any) -> dict[str, Any]:
    return _doc(
        state="retrying",
        reason="component-build-failed",
        failed_stage="build",
        attempts=2,
        next_attempt_at=1_790_000_060.0,
        **record,
    )


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (
            {"reason": "scanner: database download failed", "log_tail": "x\ny"},
            "cause component-build-failed (stage build): scanner: database "
            "download failed",
        ),
        (
            {"log_tail": "compiling web\nerror: linker `cc` not found\n"},
            "cause component-build-failed (stage build): error: linker `cc` not found",
        ),
        (None, "cause component-build-failed (stage build)"),
    ],
)
def test_a_retry_names_its_cause_and_detail(failure: Any, said: str) -> None:
    _, body = outcome(_retrying(failure=failure), "main", NEW[:7], seen=True)
    assert retry_cause(body) == said


def test_a_retry_cause_is_one_bounded_line() -> None:
    _, body = outcome(
        _retrying(failure={"log_tail": "error: " + "x " * 300}),
        "main",
        NEW[:7],
        seen=True,
    )
    text = retry_cause(body)
    assert text is not None and len(text) <= 200 and "\n" not in text
    assert text.endswith("...")


def test_no_cause_without_a_failed_attempt() -> None:
    _, body = outcome(_doc(state="pending"), "main", NEW[:7], seen=True)
    assert retry_cause(body) is None


def test_the_wait_prints_why_it_is_retrying(tmp_path: Path) -> None:
    _write_status(
        tmp_path,
        _retrying(failure={"stage": "build", "log_tail": "error: out of disk"}),
    )
    result = CliRunner().invoke(
        cli,
        [
            "gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path),
            "--timeout", "1", "--interval", "1", "--stall", "0", "--json",
        ],
    )  # fmt: skip
    assert result.exit_code == 1
    assert (
        "main: retrying, attempt 2, next retry 2026-09-21T14:14:20Z; "
        "cause component-build-failed (stage build): error: out of disk"
    ) in result.stderr


# ------------------------------------------------ the API goes away (0.118.0)


class _Api:
    """A client that drops ``drops`` calls, then serves the status ConfigMap."""

    def __init__(self, document: dict[str, Any], drops: int, status: int = 0):
        self.document, self.drops, self.status = document, drops, status

    def call_api(self, path: str, method: str, **kwargs: Any) -> Any:
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import ConnectTimeoutError

        if self.drops:
            self.drops -= 1
            if self.status:
                raise ApiException(status=self.status)
            raise ConnectTimeoutError("connect timed out")
        data = {"status.json": json.dumps(self.document)}
        return SimpleNamespace(data=json.dumps({"data": data}).encode())


def _wait_through(
    monkeypatch: pytest.MonkeyPatch, api: _Api, stall: str
) -> tuple[int, str]:
    from piceli.gitops.state import ConfigMapChannel

    @contextmanager
    def channel(*_args: Any) -> Any:
        yield ConfigMapChannel(api, "piceli-system")

    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr("piceli.k8s.cli.gitops.open_channel", channel)
    monkeypatch.setattr("time.sleep", sleep)
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    result = CliRunner().invoke(
        cli,
        ["gitops", "wait", "main", NEW[:7], "--stall", stall, "--json"],
    )
    return result.exit_code, result.stdout


def _done() -> dict[str, Any]:
    return _doc(
        state="deployed",
        deployed_commit=NEW,
        deployed_revision={"infra": "9" * 40, "product": NEW},
    )


@pytest.mark.parametrize("status", [0, 503])
def test_a_dropped_api_is_read_again(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    code, out = _wait_through(monkeypatch, _Api(_done(), 7, status), "600")
    assert code == 0, out
    assert json.loads(out)["state"] == "deployed"


def test_an_api_gone_for_the_stall_time_is_stalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out = _wait_through(monkeypatch, _Api(_done(), 10_000), "60")
    body = json.loads(out)
    assert code == 1
    assert body["state"] == "stalled" and body["cause"] == "api-unreachable"
    assert body["env"] == "main" and body["stalled"]["silent_seconds"] >= 60


def test_a_refusal_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Api(_done(), 10_000, 403)
    code, out = _wait_through(monkeypatch, api, "600")
    assert code != 0 and "gitops-cluster-failed" in out
    assert api.drops == 9_999


def test_an_approval_served_between_the_reads_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from piceli.gitops.state import DirectoryChannel

    waiting = _doc(state="approval-required", plan_hash=HASH)
    reads = [waiting, _done()]
    monkeypatch.setattr(DirectoryChannel, "read_status", lambda self: reads.pop(0))
    result = CliRunner().invoke(
        cli,
        ["gitops", "wait", "main", NEW[:7], "--state-dir", str(tmp_path), "--json"],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["state"] == "deployed"
