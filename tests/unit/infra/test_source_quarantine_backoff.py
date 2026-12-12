"""0.115.0: a source quarantine backs off (10 minutes, doubling, at most a
day), a delivered build clears it, and the ``builds-fallback`` alarm says
what the fallback costs and which host is blocked.
"""

from __future__ import annotations

import json
from typing import Any

from typer.testing import CliRunner

from piceli.gitops.alarms import fallback_alarms, fallback_causes, observe
from piceli.gitops.state import build_claim_request, built_request
from piceli.infra import remote_builds
from piceli.k8s.cli import app as cli
from tests.unit.infra.test_engine_failure_backoff import (
    _engine_failure,
    _new_build,
    world,  # noqa: F401  (the fixture)
)
from tests.unit.infra.test_remote_builds import _images

FETCH_REASON = "commit abc of https://example.org/shop.git cannot be fetched"
ENTRY = {"id": "b1", "kind": "spec", "commits": {"shop": "a" * 40}}


def _fetch_failed(state: dict[str, Any], now: float, host: str = "builder-1") -> float:
    """One more early fetch failure of ``host`` for ``shop``; its wait."""
    state.setdefault(remote_builds.STATE_KEY, {})["b1"] = dict(ENTRY)
    body = {"id": "b1", "host": host, "early": True, "cause": "source",
            "source": "shop", "reason": FETCH_REASON}  # fmt: skip
    assert remote_builds.failed(state, body, now) is True
    record = state[remote_builds.SOURCE_QUARANTINE_KEY][host]["shop"]
    return float(record["until"]) - now


def test_a_source_quarantine_doubles_from_ten_minutes_up_to_a_day() -> None:
    state: dict[str, Any] = {}
    now, waits = 1_000_000.0, []
    for _ in range(10):
        waits.append(_fetch_failed(state, now))
        now += waits[-1] + 1  # a record that has ended still counts
    assert waits[:3] == [600.0, 1200.0, 2400.0]
    assert waits[-2:] == [remote_builds.SOURCE_QUARANTINE_SECONDS] * 2
    assert max(waits) == remote_builds.SOURCE_QUARANTINE_SECONDS
    record = state[remote_builds.SOURCE_QUARANTINE_KEY]["builder-1"]["shop"]
    assert record["failures"] == 10 and record["cause"] == "source"
    assert record["until_at"] == remote_builds._iso(record["until"])


def test_the_waits_of_source_wait() -> None:
    assert remote_builds.source_wait(1) == remote_builds.SOURCE_QUARANTINE_FIRST
    assert remote_builds.source_wait(2) == 2 * remote_builds.SOURCE_QUARANTINE_FIRST
    assert remote_builds.source_wait(9) == remote_builds.SOURCE_QUARANTINE_SECONDS
    assert remote_builds.source_wait(10_000) == remote_builds.SOURCE_QUARANTINE_SECONDS


def test_a_record_an_older_controller_wrote_counts_as_one_failure() -> None:
    state: dict[str, Any] = {
        remote_builds.SOURCE_QUARANTINE_KEY: {
            "builder-1": {"shop": {"reason": "x", "at": "2026-01-01T00:00:00Z"}}
        }
    }
    assert (
        remote_builds.source_failures(
            state[remote_builds.SOURCE_QUARANTINE_KEY]["builder-1"]["shop"]
        )
        == 1
    )
    assert remote_builds.source_failures(None) == 0
    # Its next failure is the second in a row: 20 minutes.
    assert _fetch_failed(state, 2_000_000_000.0) == 1200.0
    shown = remote_builds.public_source_quarantine(
        {remote_builds.SOURCE_QUARANTINE_KEY: {
            "builder-1": {"shop": {"reason": "x", "at": "2026-01-01T00:00:00Z"}}}}
    )  # fmt: skip
    assert shown["builder-1"]["shop"]["failures"] == 1


def test_a_delivery_forgets_the_hosts_records_for_the_builds_sources() -> None:
    state: dict[str, Any] = {}
    now = 1_000_000.0
    _fetch_failed(state, now)
    _fetch_failed(state, now + 700)
    _fetch_failed(state, now, host="builder-2")
    held = state[remote_builds.SOURCE_QUARANTINE_KEY]
    held["builder-1"]["catalog"] = {"reason": "y", "failures": 3, "until": now}
    assert held["builder-1"]["shop"]["failures"] == 2

    entry = {**ENTRY, "requested_epoch": now}
    remote_builds.host_delivered(state, "builder-1", "main", entry, now + 900)
    # Only that host's record for that build's sources goes.
    assert list(held["builder-1"]) == ["catalog"]
    assert list(held["builder-2"]) == ["shop"]
    shown = remote_builds.public_source_quarantine(state, now + 1)
    assert "shop" in shown["builder-2"] and "builder-1" not in shown
    # The count starts again: the next failure blocks 10 minutes.
    assert _fetch_failed(state, now + 1000) == remote_builds.SOURCE_QUARANTINE_FIRST
    # release-host still clears every record of the host.
    assert remote_builds.release_sources(state, "builder-1") is True
    assert "builder-1" not in held


def test_a_platform_built_early_forgets_the_sources_too() -> None:
    state: dict[str, Any] = {}
    _fetch_failed(state, 1_000_000.0)
    assert remote_builds.forget_sources(state, "builder-1", ENTRY) is True
    assert "builder-1" not in state[remote_builds.SOURCE_QUARANTINE_KEY]
    assert remote_builds.forget_sources(state, "builder-1", ENTRY) is False


def test_build_times_are_kept_per_environment_and_shown_with_its_fallbacks() -> None:
    state: dict[str, Any] = {}
    entry = {**ENTRY, "requested_epoch": 1000.0}
    remote_builds.build_took(state, "main", "cluster", entry, 1000.0 + 45 * 60)
    remote_builds.fell_back(state, "main", 1000.0 + 45 * 60)
    shown = remote_builds.public_fallbacks(state)["main"]
    assert shown["cluster_seconds"] == 45 * 60.0 and "host_seconds" not in shown
    remote_builds.host_delivered(state, "builder-1", "main", entry, 1000.0 + 900)
    assert state[remote_builds.BUILD_SECONDS_KEY]["main"]["host"] == 900.0
    assert "main" not in remote_builds.public_fallbacks(state)  # the run ended
    remote_builds.fell_back(state, "main", 9000.0)
    shown = remote_builds.public_fallbacks(state)["main"]
    assert (shown["host_seconds"], shown["cluster_seconds"]) == (900.0, 2700.0)
    # A build with no request time is not counted.
    remote_builds.build_took(state, "main", "host", {"id": "b2"}, 99_999.0)
    assert state[remote_builds.BUILD_SECONDS_KEY]["main"]["host"] == 900.0


# ------------------------------------------------------------------ alarm


def _fallback_status(**times: float) -> dict[str, Any]:
    since = remote_builds._iso(1000.0)
    return {
        "builds_fallback": {
            "main": {"builds": 3, "since": since, "last_at": since, **times}
        },
        "source_quarantine": {
            "builder-1": {
                "shop": {"reason": FETCH_REASON, "at": since, "cause": "source",
                         "failures": 1, "until": "2026-12-01T10:10:00Z"}
            }
        },
    }  # fmt: skip


def test_the_fallback_alarm_names_the_cost_and_the_blocked_host() -> None:
    controller = _fallback_status(cluster_seconds=45 * 60.0, host_seconds=15 * 60.0)
    (alarm,) = fallback_alarms(controller, 2000.0, (3, 6 * 3600.0))
    assert alarm.reason == "build-host-fallback-only"
    detail = alarm.detail or ""
    assert "builds take ~45 min in the cluster instead of ~15 on a host" in detail
    assert (
        "build host builder-1 is blocked for source shop until "
        "2026-12-01T10:10:00Z (" + FETCH_REASON + "); piceli gitops "
        "release-host builder-1 lets it try now"
    ) in detail
    assert "release-host builder-1" in alarm.text


def test_the_fallback_alarm_without_both_times_says_cluster_builds_are_slower() -> None:
    controller = _fallback_status(cluster_seconds=45 * 60.0)
    (alarm,) = fallback_alarms(controller, 2000.0, (3, 6 * 3600.0))
    assert "slower than on a build host" in (alarm.detail or "")
    assert "instead of" not in (alarm.detail or "")


def test_the_fallback_alarm_names_a_backed_off_engine_and_stays_bounded() -> None:
    controller = _fallback_status()
    controller["engine_backoff"] = {
        "builder-9": {"state": "backoff", "reason": "exit 125",
                      "until": "2026-12-01T10:05:00Z", "failures": 1}
    }  # fmt: skip
    controller["source_quarantine"].update(
        {f"web-{n}": {"shop": {"reason": "r" * 500, "until": "t"}} for n in range(5)}
    )
    causes = fallback_causes(controller)
    assert len(causes) == 4 and causes[-1] == "4 more (piceli gitops hosts)"
    assert all(len(cause) < 300 for cause in causes)
    alone = fallback_causes({"engine_backoff": controller["engine_backoff"]})
    assert alone == [
        "build host builder-9's container engine is backed off until "
        "2026-12-01T10:05:00Z (exit 125); piceli gitops release-host builder-9 "
        "lets it try now"
    ]


# ------------------------------------------------------- the controller


def test_a_host_that_delivers_after_its_block_ends_clears_it(
    world: dict[str, Any],  # noqa: F811
) -> None:
    controller, channel, clock = world["controller"], world["channel"], world["clock"]
    controller.poll_once()
    wanted = _new_build(world, 2)
    assert wanted is not None
    _engine_failure(world, wanted, source="shop", cause="source")
    status = controller.status()
    held = status["controller"]["source_quarantine"]["builder-1"]["shop"]
    assert held["failures"] == 1
    assert held["until"] == remote_builds._iso(
        clock["now"] + remote_builds.SOURCE_QUARANTINE_FIRST
    )
    # The fallback built it: its time is kept for the alarm.
    times = controller.state[remote_builds.BUILD_SECONDS_KEY]["main"]
    assert "cluster" in times

    result = CliRunner().invoke(
        cli, ["gitops", "hosts", "--state-dir", str(world["state"])]
    )
    assert result.exit_code == 0, result.output
    assert f"tries again at {held['until']}" in result.stderr
    assert "piceli gitops release-host builder-1 now" in result.stderr
    assert "(1 failure(s) in a row)" in result.stderr

    clock["now"] += remote_builds.SOURCE_QUARANTINE_FIRST + 1
    wanted = _new_build(world, 3)
    assert wanted is not None
    channel.add_request(*build_claim_request(wanted["id"], "builder-1"))
    controller.poll_once()
    channel.add_request(*built_request(wanted["id"], "builder-1", _images(wanted), {}))
    status = controller.poll_once()
    assert "source_quarantine" not in status["controller"]
    assert "builder-1" not in (
        controller.state.get(remote_builds.SOURCE_QUARANTINE_KEY) or {}
    )
    assert "host" in controller.state[remote_builds.BUILD_SECONDS_KEY]["main"]
    assert "builds-fallback:main" not in observe(status, clock["now"], 600)


def test_hosts_json_carries_the_failures(
    world: dict[str, Any],  # noqa: F811
) -> None:
    controller = world["controller"]
    controller.poll_once()
    wanted = _new_build(world, 2)
    assert wanted is not None
    _engine_failure(world, wanted, source="shop", cause="source")
    result = CliRunner().invoke(
        cli, ["gitops", "hosts", "--state-dir", str(world["state"]), "--json"]
    )
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)["source_quarantine"]["builder-1"]["shop"]
    assert shown["failures"] == 1 and shown["cause"] == "source"
