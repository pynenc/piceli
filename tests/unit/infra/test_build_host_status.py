"""0.28.0: ``piceli builder status``: what each build host last did.

Read from the controller's status only: ``build_hosts`` (version, last seen,
last build), ``builds_wanted`` (live and expired claims) and
``build_health`` (quarantine). Declared hosts that never showed up are
listed too.
"""

from __future__ import annotations

from typing import Any

from piceli.infra import build_host_status


def _status() -> dict[str, Any]:
    return {
        "controller": {
            "build_hosts": {
                "builder-1": {
                    "version": "0.28.0",
                    "seen_at": "2027-01-15T07:58:00Z",
                    "seen": "build-progress",
                    "last_build": {
                        "id": "a" * 20,
                        "kind": "components",
                        "outcome": "claimed",
                        "at": "2027-01-15T07:50:00Z",
                    },
                },
                "builder-2": {
                    "version": "0.27.1",
                    "seen_at": "2027-01-15T06:00:00Z",
                    "seen": "build-claim",
                    "last_build": {
                        "id": "b" * 20,
                        "kind": "components",
                        "outcome": "claimed",
                        "at": "2027-01-15T06:00:00Z",
                    },
                },
                "builder-3": {
                    "version": "0.28.0",
                    "seen_at": "2027-01-14T20:00:00Z",
                    "seen": "built",
                    "last_build": {
                        "id": "c" * 20,
                        "kind": "components",
                        "outcome": "built",
                        "at": "2027-01-14T20:00:00Z",
                    },
                },
            },
            "builds_wanted": [
                {
                    "id": "a" * 20,
                    "kind": "components",
                    "images": ["web"],
                    "claimed": {"host": "builder-1", "at": "2027-01-15T07:50:00Z"},
                    "progress": {"stage": "build", "at": "2027-01-15T07:58:00Z"},
                },
                {
                    "id": "b" * 20,
                    "kind": "components",
                    "images": ["api"],
                    "claimed": None,
                    "claim_expired": {
                        "host": "builder-2",
                        "at": "2027-01-15T06:00:00Z",
                    },
                },
            ],
            "build_health": {
                "builder-3": {
                    "kind": "host",
                    "quarantined": True,
                    "since": "2027-01-14T21:00:00Z",
                    "reason": "3 segfaults in 24h",
                    "recent": 3,
                    "events": [{"at": "2027-01-14T21:00:00Z", "kind": "segfault"}],
                },
                "cluster": {"kind": "node", "quarantined": False, "events": []},
            },
        }
    }


def _rows(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["host"]: row for row in document["hosts"]}


def test_each_host_says_its_version_last_seen_claim_and_quarantine() -> None:
    document = build_host_status.view(
        _status(), ["builder-1", "builder-2", "builder-3", "builder-4"]
    )
    assert document["schema"] == "piceli.builder-status.v1"
    rows = _rows(document)
    assert list(rows) == ["builder-1", "builder-2", "builder-3", "builder-4"]

    live = rows["builder-1"]
    assert live["version"] == "0.28.0" and live["declared"] is True
    assert live["last_seen"] == "2027-01-15T07:58:00Z"
    assert live["claim"] == {
        "build": "a" * 20,
        "state": "live",
        "at": "2027-01-15T07:50:00Z",
        "stage": "build",
    }
    assert live["last_build"]["outcome"] == "claimed"
    assert live["quarantined"] is False and live["state"] == "building"

    expired = rows["builder-2"]
    assert expired["claim"]["state"] == "expired"
    assert expired["state"] == "claim-expired"

    sick = rows["builder-3"]
    assert sick["quarantined"] is True
    assert sick["quarantine"] == {
        "since": "2027-01-14T21:00:00Z",
        "reason": "3 segfaults in 24h",
    }
    assert sick["last_seen"] == "2027-01-14T21:00:00Z"  # its health record
    assert sick["last_build"]["outcome"] == "built"
    assert sick["state"] == "quarantined"

    never = rows["builder-4"]
    assert never["state"] == "never-seen" and never["last_seen"] is None
    assert never["version"] is None and never["claim"] is None
    assert document["never_seen"] == ["builder-4"]
    assert "cluster" not in rows  # the builder node is not a build host


def test_a_host_seen_only_through_a_claim_of_an_older_controller() -> None:
    status = _status()
    del status["controller"]["build_hosts"]
    rows = _rows(build_host_status.view(status, []))
    assert rows["builder-1"]["version"] is None
    assert rows["builder-1"]["last_seen"] == "2027-01-15T07:58:00Z"  # progress
    assert rows["builder-1"]["declared"] is False
    assert rows["builder-2"]["last_seen"] == "2027-01-15T06:00:00Z"


def test_an_idle_host_is_idle() -> None:
    status = {
        "controller": {
            "build_hosts": {
                "builder-1": {
                    "version": "0.28.0",
                    "seen_at": "2027-01-15T07:00:00Z",
                    "seen": "built",
                    "last_build": {"id": "a" * 20, "outcome": "built"},
                }
            }
        }
    }
    (row,) = build_host_status.view(status, ["builder-1"])["hosts"]
    assert row["state"] == "idle" and row["claim"] is None


def test_no_status_lists_the_declared_hosts_as_never_seen() -> None:
    document = build_host_status.view(None, ["builder-1"])
    assert document["never_seen"] == ["builder-1"]


def test_a_held_host_is_held_until_its_hold_ends() -> None:
    """0.103.0: a lease's hold (piceli dev hold) is kept per host; liveness
    says ``held`` (the fallback does not wait) with the hold, and the host is
    itself again once the hold's time passed or a lease without it came."""
    from piceli.infra import remote_builds
    from piceli.infra.build_host_status import liveness
    from piceli.infra.remote_builds import _iso

    now = 1_000_000.0
    hold = {
        "by": "agent-1",
        "reason": "benchmark",
        "at": _iso(now),
        "until": _iso(now + 300),
    }
    state: dict[str, Any] = {}
    lease = {"host": "builder-1", "version": "0.2.0", "hold": hold}
    remote_builds.seen(state, "build-host-lease", lease, now, ok=True)
    assert state[remote_builds.HOSTS_KEY]["builder-1"]["hold"] == hold
    controller = {
        "build_hosts": remote_builds.public_hosts(state),
        "last_poll": _iso(now + 60),
    }
    (item,) = liveness(controller).values()
    assert (item["state"], item["waits"], item["hold"]) == ("held", False, hold)
    # Past its until: no hold, the host is live again.
    later = liveness(controller, now + 301)["builder-1"]
    assert later["state"] == "live" and "hold" not in later
    # A lease without the hold ends the record.
    plain = {"host": "builder-1", "version": "0.2.0"}
    remote_builds.seen(state, "build-host-lease", plain, now + 120, ok=True)
    assert "hold" not in state[remote_builds.HOSTS_KEY]["builder-1"]
