"""Several report endpoints, and one report per release pointer (0.131.0).

The host, cache and commands are ``test_agent``'s fakes; the collectors here
answer by URL, and one of them hangs until the test lets go.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from piceli.dev import nix
from piceli.hosts import agent as host_agent
from piceli.hosts.model import HostError, HostReport, agent_config
from tests.unit.hosts.test_agent import (
    T0,
    FakeHost,
    _events,
    cache_dir,
    commit_of,
    fake,
    host,
    make_agent,
    publish,
    status,
    store_path,
)

__all__ = ["cache_dir", "fake"]

OWN = "http://127.0.0.1:4318"
FAR = "https://otel.example.net:4318"


class Collectors:
    """Both endpoints: ``down`` ones refuse, ``hangs`` ones wait for ``go``."""

    def __init__(self) -> None:
        self.down: set[str] = set()
        self.hangs: set[str] = set()
        self.go = threading.Event()
        self.posts: dict[str, list[dict[str, Any]]] = {OWN: [], FAR: []}
        self.headers: dict[str, dict[str, str]] = {}

    def __call__(self, request: Any, timeout: float = 0) -> Any:
        base = request.full_url.removesuffix("/v1/logs")
        assert timeout <= 2.0
        if base in self.hangs:
            self.go.wait(20)
        if base in self.down or base in self.hangs:
            raise urllib.error.URLError("connection refused")
        self.headers[base] = dict(request.header_items())
        self.posts[base].append(json.loads(request.data))

        class Response:
            status = 200

            def __enter__(self) -> Response:
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        return Response()

    def events(self, base: str) -> list[str]:
        return _events(self.posts[base])

    def pointers(self, base: str = FAR) -> list[dict[str, Any]]:
        """The attributes of each ``piceli.host.pointer`` record."""
        found = []
        for post in self.posts[base]:
            for record in post["resourceLogs"][0]["scopeLogs"][0]["logRecords"]:
                attrs = {
                    a["key"].removeprefix("piceli."): next(iter(a["value"].values()))
                    for a in record["attributes"]
                }
                if attrs["event.name"] == "piceli.host.pointer":
                    found.append({**attrs, "severity": record["severityText"]})
        return found


@pytest.fixture
def collectors() -> Iterator[Collectors]:
    found = Collectors()
    yield found
    found.go.set()


# ------------------------------------------------------------------ declaration


def test_one_report_renders_as_before_and_several_are_listed(cache_dir: Path) -> None:
    one = agent_config(host(cache_dir, report=HostReport(OWN)))
    assert one["report"] == {"endpoint": f"{OWN}/v1/logs", "headers_file": None}
    assert "reports" not in one and "second_key" not in one
    assert agent_config(host(cache_dir, report=[HostReport(OWN)])) == one
    assert agent_config(host(cache_dir))["report"] is None
    both = agent_config(
        host(
            cache_dir,
            report=[HostReport(OWN), HostReport(FAR, headers_file="/run/far")],
        )
    )
    assert both["report"] == one["report"]
    assert both["reports"] == [
        one["report"],
        {"endpoint": f"{FAR}/v1/logs", "headers_file": "/run/far"},
    ]


@pytest.mark.parametrize(
    "report",
    [[], "http://127.0.0.1:4318", [HostReport(OWN), FAR],
     [HostReport(OWN), HostReport(OWN + "/v1/logs")],
     [HostReport(f"http://127.0.0.1:{4000 + n}") for n in range(9)]],
    ids=["empty", "text", "mixed", "twice", "too-many"],
)  # fmt: skip
def test_bad_report_lists_are_refused(cache_dir: Path, report: Any) -> None:
    with pytest.raises(HostError) as raised:
        host(cache_dir, report=report)
    assert raised.value.code == "host-invalid"


# ------------------------------------------------------------------ sending


def both(cache_dir: Path, **overrides: Any) -> Any:
    return host(cache_dir, report=[HostReport(OWN), HostReport(FAR)], **overrides)


def test_both_endpoints_get_every_record_with_their_own_headers(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    for name in ("own", "far"):
        path = tmp_path / name
        path.write_text(f"Authorization: Bearer {name}\n")
        path.chmod(0o600)
    publish(cache_dir, commit_of(1), tag="v1.0.0")
    declared = host(
        cache_dir,
        report=[
            HostReport(OWN, headers_file=str(tmp_path / "own")),
            HostReport(FAR, headers_file=str(tmp_path / "far")),
        ],
    )
    poll = make_agent(tmp_path, declared, fake, opener=collectors).run_once()
    assert poll["state"] == "deployed"
    assert collectors.events(OWN) == collectors.events(FAR)
    assert "piceli.release" in collectors.events(FAR)
    assert collectors.headers[OWN]["Authorization"] == "Bearer own"
    assert collectors.headers[FAR]["Authorization"] == "Bearer far"
    report = status(tmp_path)["report"]
    assert report["endpoint"] == f"{OWN}/v1/logs" and report["state"] == "ok"
    assert [e["state"] for e in report["endpoints"]] == ["ok", "ok"]
    assert all(e["queued"] == 0 and e["sent"] > 0 for e in report["endpoints"])


def test_a_dead_endpoint_does_not_stop_the_other_and_catches_up_later(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    publish(cache_dir, commit_of(1), tag="v1.0.0")
    collectors.down = {OWN}
    agent = lambda: make_agent(tmp_path, both(cache_dir), fake, opener=collectors)  # noqa: E731
    assert agent().run_once()["state"] == "deployed"
    assert "piceli.host.deploy.result" in collectors.events(FAR)
    own, far = status(tmp_path)["report"]["endpoints"]
    assert own["state"] == "down" and own["reason"] == "host-report-failed"
    assert own["sent"] == 0 and own["queued"] == far["sent"] > 0
    assert far["state"] == "ok" and far["queued"] == 0
    # Back up, an idle run delivers what waited there, and nothing twice.
    sent = len(collectors.events(FAR))
    collectors.down = set()
    assert agent().run_once()["state"] == "current"
    assert sorted(collectors.events(OWN)) == sorted(collectors.events(FAR))
    assert len(collectors.events(FAR)) == sent
    assert [e["queued"] for e in status(tmp_path)["report"]["endpoints"]] == [0, 0]


def test_an_endpoint_that_hangs_delays_neither_the_deploy_nor_the_other(
    tmp_path: Path,
    cache_dir: Path,
    fake: FakeHost,
    collectors: Collectors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_agent, "REPORT_WAIT", 0.3)
    publish(cache_dir, commit_of(1), tag="v1.0.0")
    collectors.hangs = {OWN}
    agent = make_agent(tmp_path, both(cache_dir), fake, opener=collectors)
    started = time.monotonic()
    assert agent.run_once()["state"] == "deployed"
    assert time.monotonic() - started < 10  # it would hang for 20
    assert "piceli.host.deploy.result" in collectors.events(FAR)
    own, far = status(tmp_path)["report"]["endpoints"]
    assert own["last_error_detail"] == "TimeoutError" and own["queued"] == far["sent"]
    assert far["state"] == "ok"


def test_what_waited_for_a_single_report_goes_to_the_first_of_several(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    publish(cache_dir, commit_of(1), tag="v1.0.0")
    collectors.down = {OWN}
    declared = host(cache_dir, report=HostReport(OWN))
    make_agent(tmp_path, declared, fake, opener=collectors).run_once()
    assert "endpoints" not in status(tmp_path)["report"]
    collectors.down = set()
    make_agent(tmp_path, both(cache_dir), fake, opener=collectors).run_once()
    assert "piceli.host.deploy.result" in collectors.events(OWN)
    assert collectors.events(FAR) == []


# ------------------------------------------------------------------ pointers


def test_each_pointer_is_reported_once(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    declared = host(cache_dir, report=HostReport(FAR))
    agent = lambda: make_agent(tmp_path, declared, fake, opener=collectors)  # noqa: E731
    publish(cache_dir, commit_of(1), tag="v1.0.0")
    for _ in range(3):
        agent().run_once()
    (seen,) = collectors.pointers()
    assert seen["state"] == "accepted" and seen["tag"] == "v1.0.0"
    assert seen["commit"] == commit_of(1) and seen["severity"] == "INFO"
    assert seen["store_path"] == store_path(commit_of(1)) and "reason" not in seen
    # The next release, and the first published again, are new pointers.
    publish(cache_dir, commit_of(2), tag="v1.1.0")
    agent().run_once()
    agent().run_once()
    assert [p["tag"] for p in collectors.pointers()] == ["v1.0.0", "v1.1.0"]
    shown = status(tmp_path)["pointers"]
    assert [p["ref"] for p in shown] == ["refs/tags/v1.1.0", "refs/tags/v1.0.0"]
    assert all(p["state"] == "accepted" and p["at"] for p in shown)


def test_a_refused_pointer_is_reported_once_with_the_reason(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    declared = host(cache_dir, report=HostReport(FAR))
    agent = lambda: make_agent(tmp_path, declared, fake, opener=collectors)  # noqa: E731
    publish(cache_dir, commit_of(1), tag="v1.0.0", secret=nix.generate_key("cache-1"))
    path = cache_dir / "piceli/web-1/refs/tags/v1.0.0.json"
    body = json.loads(path.read_text())
    path.write_text(json.dumps({**body, "commit": "x\n" * 5000}))
    for _ in range(3):
        assert agent().run_once()["reason"] == "host-signature-invalid"
    (seen,) = collectors.pointers()
    assert seen["state"] == "rejected" and seen["severity"] == "ERROR"
    assert seen["reason"] == "host-signature-invalid" and seen["tag"] == "v1.0.0"
    assert "commit" not in seen  # not a commit: never repeated
    # The earlier event still comes at every poll, as before.
    assert collectors.events(FAR).count("piceli.host.rejected") == 3


def test_a_build_refused_after_its_pointer_names_the_reason_once(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    declared = host(cache_dir, report=HostReport(FAR))
    agent = lambda: make_agent(tmp_path, declared, fake, opener=collectors)  # noqa: E731
    publish(cache_dir, commit_of(1), tag="v1.0.0", system="aarch64-linux")
    assert agent().run_once()["state"] == "rejected"
    assert agent().run_once()["reason"] == "host-build-bad"
    (seen,) = collectors.pointers()
    assert (seen["state"], seen["reason"]) == ("rejected", "host-system-mismatch")


def test_a_cache_that_does_not_answer_is_no_verdict_and_an_older_tag_is(
    tmp_path: Path, cache_dir: Path, fake: FakeHost, collectors: Collectors
) -> None:
    declared = host(cache_dir, report=HostReport(FAR))
    agent = lambda: make_agent(tmp_path, declared, fake, opener=collectors)  # noqa: E731
    signed = publish(cache_dir, commit_of(2), tag="v1.1.0")
    manifest = cache_dir / nix.manifest_key("web-1", signed["commit"])
    kept = manifest.read_bytes()
    manifest.unlink()
    assert agent().run_once()["reason"] == "host-cache-unreachable"
    assert collectors.pointers() == []
    manifest.write_bytes(kept)
    assert agent().run_once()["state"] == "deployed"
    (cache_dir / "piceli/web-1/refs/tags/v1.1.0.json").unlink()
    publish(cache_dir, commit_of(1), tag="v1.0.0", when=T0)
    for _ in range(2):
        assert agent().run_once()["reason"] == "older"
    first, second = collectors.pointers()
    assert first["state"] == "accepted" and first["tag"] == "v1.1.0"
    assert (second["state"], second["reason"]) == ("rejected", "older")
    assert second["severity"] == "INFO"
