"""Early platform, the build host side (0.114.0).

``build job-run --early-platforms`` prints a ``PICELI-PLATFORM-BUILT`` line
once each platform is built and delivered, the first platform first (with
platforms at once, as soon as it is built). ``builder serve`` pushes the
early platform on its line, sends ``build-platform``, and its final
delivery skips the archives already pushed, still pushing the index.

Every wait gives up after 30 s, so a broken ordering fails instead of
hanging.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from piceli.artifacts.host_build import HostBuildSpec
from piceli.infra.builder_serve import BuilderServe, BuildFailed, job_argv
from piceli.infra.pipelines import (
    PLATFORM_MARKER,
    SpecBuildRequest,
    platform_marker,
    read_platform_marker,
    run_spec_build,
)
from tests.unit.host_build_support import publish_base, write_project
from tests.unit.test_registry_delivery import FakeRegistry

WAIT = 30.0
#: The node platform builds first.
FIRST, SECOND = "linux/arm64", "linux/amd64"
KEY = "sha256:" + "2" * 64
TIMING = {"commands_seconds", "assemble_seconds", "push_seconds"}


def timeless(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: timeless(v) for k, v in value.items() if k not in TIMING}
    if isinstance(value, list):
        return [timeless(item) for item in value]
    return value


def markers(text: str) -> list[tuple[str, dict[str, dict[str, Any]]]]:
    found = [read_platform_marker(line) for line in text.splitlines()]
    return [item for item in found if item is not None]


# ---------------------------------------------------------------- job_argv
def wanted(**extra: Any) -> dict[str, Any]:
    return {
        "id": "b-1",
        "kind": "spec",
        "repo": "infra",
        "spec": "host-build.toml",
        "platforms": [FIRST, SECOND],
        "keys": {"web": {"repository": "example/web", "key": KEY}},
        "commits": {},
        "urls": {},
        **extra,
    }


def test_job_argv_asks_for_early_platforms_only_when_the_entry_does() -> None:
    assert "--early-platforms" not in job_argv(wanted())
    assert "--early-platforms" in job_argv(wanted(early_platform=FIRST))
    assert "--early-platforms" in job_argv(wanted(early_platform=FIRST), 2)
    # A platform the build does not make, a node delivery, a components
    # build: no early platform.
    assert "--early-platforms" not in job_argv(wanted(early_platform="linux/s390x"))
    nodes = {"mode": "nodes", "nodes": {"web-1": FIRST}}
    assert "--early-platforms" not in job_argv(
        wanted(early_platform=FIRST, deliver=nodes)
    )
    components = {
        "kind": "components",
        "platforms": [FIRST, SECOND],
        "early_platform": FIRST,
    }
    assert "--early-platforms" not in job_argv(components)


def test_a_platform_marker_reads_back() -> None:
    images = {"web": {"archive": "linux-arm64/shop/web.oci.tar", "digest": "x"}}
    text = platform_marker(FIRST, images)
    assert text.startswith(PLATFORM_MARKER) and "\n" not in text
    assert read_platform_marker(text) == (FIRST, images)
    assert read_platform_marker("[build] web for linux/arm64") is None
    assert read_platform_marker(PLATFORM_MARKER + "{not json") is None
    assert read_platform_marker(PLATFORM_MARKER + '{"images": {}}') is None


# ---------------------------------------------------------- run_spec_build
@pytest.fixture
def registry() -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    yield fake
    fake.close()


@pytest.fixture
def project(tmp_path: Path, registry: FakeRegistry) -> Path:
    base = publish_base(registry, architectures=("amd64", "arm64"))
    path = write_project(tmp_path / "project", registry.port, base)
    path.write_text(
        path.read_text().replace(
            'tools = ["sh"]',
            f'tools = ["sh"]\nplatforms = ["{FIRST}", "{SECOND}"]',
        )
    )
    return path


class Deliveries:
    """A ``deliver`` that records each image's platform, answering as the
    archive recorder does (with its ``archived`` record)."""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.first = threading.Event()

    def __call__(
        self, image: str, archive: Path, image_id: str, repository: str
    ) -> dict[str, Any]:
        slug = archive.parent.parent.parent.name  # linux-arm64
        self.order.append(slug)
        if slug == "linux-arm64":
            self.first.set()
        digest = "sha256:" + ("b" if "arm64" in slug else "a") * 64
        return {
            "state": "succeeded",
            "pull_ref": f"archive.local/{repository}@{digest}",
            "archived": {
                "archive": f"{slug}/{archive.name}",
                "platform": slug.replace("-", "/", 1),
                "repository": repository,
                "image_id": image_id,
                "digest": digest,
            },
        }


def build_spec(
    project: Path,
    tmp_path: Path,
    name: str,
    *,
    parallel: int = 1,
    early: bool = False,
    deliver: Any = None,
) -> dict[str, Any]:
    request = SpecBuildRequest(
        "host-build.toml",
        "infra",
        {"infra": "1" * 40},
        {"web": {"repository": "example/web", "key": KEY}},
    )
    return run_spec_build(
        request,
        {"infra": project.parent},
        platforms=(FIRST, SECOND),
        cache=tmp_path / f"cache-{name}",
        out=tmp_path / f"out-{name}",
        deliver=deliver or Deliveries(),
        parallel=parallel,
        early_platforms=early,
    )


def test_run_spec_build_prints_a_marker_per_platform_only_when_asked(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = build_spec(project, tmp_path, "plain")
    assert markers(capsys.readouterr().out) == []
    deliveries = Deliveries()
    early = build_spec(project, tmp_path, "early", early=True, deliver=deliveries)
    found = markers(capsys.readouterr().out)
    # One per platform, the first platform first, after its delivery.
    assert [platform for platform, _ in found] == [FIRST, SECOND]
    assert deliveries.order == ["linux-arm64", "linux-amd64"]
    (_, images), (_, others) = found
    assert set(images) == set(others) == {"web"}
    assert images["web"]["platform"] == FIRST
    assert images["web"]["archive"].startswith("linux-arm64/")
    assert others["web"]["digest"] == "sha256:" + "a" * 64
    # The result does not change.
    assert timeless(early["images"]) == timeless(plain["images"])


def test_a_pushing_build_marks_each_platforms_pull_reference(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def deliver(image: str, archive: Path, image_id: str, repository: str) -> Any:
        digest = "sha256:" + ("b" if "arm64" in str(archive) else "a") * 64
        return {"state": "succeeded", "pull_ref": f"reg/{repository}@{digest}"}

    build_spec(project, tmp_path, "push", early=True, deliver=deliver)
    (_, images), _ = markers(capsys.readouterr().out)
    assert images["web"] == {
        "pull_ref": "reg/example/web@sha256:" + "b" * 64,
        "manifest_digest": "sha256:" + "b" * 64,
    }


def test_with_platforms_at_once_the_first_is_delivered_while_the_other_builds(
    project: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = build_spec(project, tmp_path, "plain")
    capsys.readouterr()
    deliveries = Deliveries()
    original = HostBuildSpec.run

    def run(self: HostBuildSpec, *args: Any, **options: Any) -> Any:
        assert self.facts is not None
        if self.facts.platform == SECOND:
            # Opens only once the first platform is delivered: without the
            # early delivery it would wait for this build, and time out.
            assert deliveries.first.wait(WAIT)
        return original(self, *args, **options)

    monkeypatch.setattr(HostBuildSpec, "run", run)
    together = build_spec(
        project, tmp_path, "two", parallel=2, early=True, deliver=deliveries
    )
    assert [platform for platform, _ in markers(capsys.readouterr().out)] == [
        FIRST,
        SECOND,
    ]
    assert deliveries.order == ["linux-arm64", "linux-amd64"]
    assert timeless(together["images"]) == timeless(plain["images"])


def test_job_run_spec_marks_each_platform_with_its_receipt_archive(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from piceli.infra.builders import job_run_spec

    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "infra").symlink_to(project.parent, target_is_directory=True)
    receipt = job_run_spec(
        sources=sources,
        spec="infra/host-build.toml",
        images=[{"image": "web", "repository": "example/web", "key": KEY}],
        platforms=(FIRST, SECOND),
        cache=tmp_path / "cache",
        out=tmp_path / "out",
        registry_url="oci://archive.local:5000",
        node_registry=None,
        archives_only=True,
        early_platforms=True,
    )
    found = markers(capsys.readouterr().out)
    assert [platform for platform, _ in found] == [FIRST, SECOND]
    # Each marker names the archive exactly as the final receipt does.
    by_platform = {item["platform"]: item for item in receipt["archives"]}
    for platform, images in found:
        assert images == {"web": by_platform[platform]}
    assert "archived" not in str(receipt["images"])


# ------------------------------------------------------------ builder serve
class Channel:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def add_request(self, key: str, body: dict[str, Any]) -> None:
        self.sent.append(body)


ARCHIVES = [
    {
        "archive": f"{platform.replace('/', '-')}/shop/web.oci.tar",
        "platform": platform,
        "repository": "example/web",
        "image_id": "sha256:" + "1" * 64,
        "digest": "sha256:" + ("b" if "arm64" in platform else "a") * 64,
    }
    for platform in (FIRST, SECOND)
]
INDEX = "sha256:" + "9" * 64


class Host:
    """A build host whose container prints the first platform's marker,
    waits (at most 30 s) until that platform is pushed, then ends with the
    receipt; its pushes, indexes and requests are recorded."""

    def __init__(self, tmp_path: Path, fail_push: bool = False) -> None:
        self.argv: list[str] = []
        self.pushed: list[str] = []
        self.indexes: list[dict[str, str]] = []
        self.pushed_early = threading.Event()
        self.early_before_end = False
        self.fail_push = fail_push
        self.channel = Channel()
        self.worker = BuilderServe(
            host="builder-1",
            image="example.org/builder@sha256:" + "e" * 64,
            channel=self.channel,
            container=self.container,
            push=self.push,
            index=self.index,
            root=tmp_path / "builder",
        )

    def container(
        self, argv: list[str], sources: dict[str, Path], out: Path, line: Any
    ) -> int:
        from piceli.artifacts.cluster_build import encode_receipt

        self.argv = list(argv)
        line(f"[build] web for {FIRST}")
        if "--early-platforms" in argv:
            line(platform_marker(FIRST, {"web": ARCHIVES[0]}))
            self.early_before_end = self.pushed_early.wait(WAIT)
        line(f"[build] web for {SECOND}")
        line(platform_marker(SECOND, {"web": ARCHIVES[1]}))
        line(encode_receipt({"archives": ARCHIVES}))
        return 0

    def push(self, image_id: str, repository: str, archive: Path) -> str:
        self.pushed.append(f"{archive.parent.parent.name}/{archive.name}")
        if "arm64" in str(archive):
            self.pushed_early.set()
            if self.fail_push:
                raise BuildFailed(f"push of {repository} ended refused")
        digest = "sha256:" + ("b" if "arm64" in str(archive) else "a") * 64
        return f"registry.example:5000/{repository}@{digest}"

    def index(self, repository: str, digests: dict[str, str]) -> str:
        self.indexes.append(dict(digests))
        return INDEX


@pytest.fixture
def platform_requests(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """``build_platform_request`` (the controller's side), recorded."""
    import piceli.gitops.state as state

    calls: list[dict[str, Any]] = []

    def build_platform_request(**fields: Any) -> tuple[str, dict[str, Any]]:
        calls.append(fields)
        return "build-platform-key", {"kind": "build-platform", **fields}

    monkeypatch.setattr(state, "build_platform_request", build_platform_request)
    return calls


def test_the_host_pushes_the_early_platform_on_its_marker(
    tmp_path: Path, platform_requests: list[dict[str, Any]]
) -> None:
    host = Host(tmp_path)
    images = host.worker.build(wanted(early_platform=FIRST), deque())
    assert "--early-platforms" in host.argv
    # Pushed while the build still ran, then told to the controller.
    assert host.early_before_end
    (sent,) = platform_requests
    assert sent["build"] == "b-1" and sent["host"] == "builder-1"
    assert sent["platform"] == FIRST
    assert sent["images"] == {
        "web": "registry.example:5000/example/web@sha256:" + "b" * 64
    }
    assert isinstance(sent["at"], float)
    assert [body["kind"] for body in host.channel.sent] == ["build-platform"]
    # The final delivery pushed only the other platform, then the index.
    assert host.pushed == ["linux-arm64/web.oci.tar", "linux-amd64/web.oci.tar"]
    assert host.indexes == [{FIRST: "sha256:" + "b" * 64, SECOND: "sha256:" + "a" * 64}]
    assert images["web"]["pull_ref"] == f"registry.example:5000/example/web@{INDEX}"
    assert images["web"]["platforms"] == {
        SECOND: "sha256:" + "a" * 64,
        FIRST: "sha256:" + "b" * 64,
    }


def test_without_an_early_platform_the_host_pushes_at_the_end_as_before(
    tmp_path: Path, platform_requests: list[dict[str, Any]]
) -> None:
    host = Host(tmp_path)
    images = host.worker.build(wanted(), deque())
    assert "--early-platforms" not in host.argv
    assert platform_requests == [] and host.channel.sent == []
    assert host.pushed == ["linux-arm64/web.oci.tar", "linux-amd64/web.oci.tar"]
    assert images["web"]["manifest_digest"] == INDEX


def test_deliver_skips_archives_already_pushed_and_still_pushes_the_index(
    tmp_path: Path,
) -> None:
    host = Host(tmp_path)
    early = "registry.example:5000/example/web@sha256:" + "b" * 64
    images = host.worker.deliver(
        wanted(early_platform=FIRST),
        {"archives": ARCHIVES},
        tmp_path / "out",
        pushed={ARCHIVES[0]["archive"]: early},
    )
    assert host.pushed == ["linux-amd64/web.oci.tar"]
    assert host.indexes == [{FIRST: "sha256:" + "b" * 64, SECOND: "sha256:" + "a" * 64}]
    assert images["web"]["manifest_digest"] == INDEX


def test_a_failed_early_push_fails_the_build(
    tmp_path: Path, platform_requests: list[dict[str, Any]]
) -> None:
    host = Host(tmp_path, fail_push=True)
    with pytest.raises(BuildFailed, match="push of example/web ended refused"):
        host.worker.build(wanted(early_platform=FIRST), deque())
    # Nothing told to the controller, nothing pushed at the end.
    assert platform_requests == []
    assert host.pushed == ["linux-arm64/web.oci.tar"]
    assert host.indexes == []
