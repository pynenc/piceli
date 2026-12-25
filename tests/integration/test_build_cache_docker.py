"""0.137.0: a build host's cache volume removed while it serves, on a real engine.

Runs in the integration job (it has an engine) or on this machine's engine::

    PICELI_DOCKER_TESTS=1 uv run pytest tests/integration/test_build_cache_docker.py

Every volume and container is removed at the end."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator

import pytest

from piceli.dev.hosts import ContainerCli
from piceli.dev.model import BuildHost
from piceli.infra.builder_serve import (
    SOURCES,
    BuildFailed,
    CacheBusy,
    clear_build_cache,
    prepare_cache,
    ready_cache,
    scratch_check,
)

IMAGE = "busybox:1.36"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(300),
    pytest.mark.skipif(
        not (
            shutil.which("docker")
            and (
                os.environ.get("PICELI_KIND_NODE")
                or os.environ.get("PICELI_DOCKER_TESTS") == "1"
            )
        ),
        reason="set PICELI_DOCKER_TESTS=1 (needs a container engine)",
    ),
]


@pytest.fixture
def cli() -> ContainerCli:
    return ContainerCli(BuildHost.docker("laptop"))


@pytest.fixture
def volume(cli: ContainerCli) -> Iterator[str]:
    name = f"piceli-build-cache-test-{uuid.uuid4().hex[:8]}"
    try:
        yield name
    finally:
        cli.run("volume", "rm", "-f", name)


def _as_build(
    cli: ContainerCli, volume: str, script: str
) -> subprocess.CompletedProcess[bytes]:
    """``script`` as a build container runs: its user, no capabilities."""
    return cli.run(
        "run", "--rm", "--user", "65532:65532", "--cap-drop", "ALL",
        "-v", f"{volume}:/cache", IMAGE, "sh", "-c", script,
    )  # fmt: skip


def test_removing_the_volume_does_not_fail_the_next_build(
    cli: ContainerCli, volume: str
) -> None:
    copy = f"mkdir -p {SOURCES} && rmdir {SOURCES}"  # a build's first command
    prepare_cache(cli, IMAGE, volume)  # builder serve starts
    assert _as_build(cli, volume, copy).returncode == 0
    lines: list[str] = []
    ready_cache(cli, IMAGE, lines.append, volume)
    assert not lines

    # Someone removes it, and another container brings it back as root's.
    assert cli.run("volume", "rm", volume).returncode == 0
    broken = _as_build(cli, volume, copy)
    assert broken.returncode != 0 and b"Permission denied" in broken.stderr
    assert scratch_check(cli, IMAGE, volume)["state"] == "not-writable"

    ready_cache(cli, IMAGE, lines.append, volume)
    assert len(lines) == 1 and "Permission denied" in lines[0]
    assert _as_build(cli, volume, copy).returncode == 0

    # Removed, and not back yet.
    assert cli.run("volume", "rm", volume).returncode == 0
    ready_cache(cli, IMAGE, lines.append, volume)
    assert len(lines) == 2 and "missing" in lines[1]
    assert _as_build(cli, volume, copy).returncode == 0


def test_a_cache_nobody_can_write_is_handed_over(volume: str) -> None:
    class ReadOnly(ContainerCli):
        """An engine whose cache volume is read-only."""

        def argv(self, *args: str) -> list[str]:
            return super().argv(
                *(f"{a}:ro" if a == f"{volume}:/cache" else a for a in args)
            )

    cli = ReadOnly(BuildHost.docker("laptop"))
    lines: list[str] = []
    with pytest.raises(BuildFailed, match="cannot write the cache") as caught:
        ready_cache(cli, IMAGE, lines.append, volume)
    assert caught.value.early and caught.value.cause == "engine"
    assert lines[-1].startswith("[piceli] cache-not-writable: ")
    assert "Read-only file system" in lines[-1]


def test_clearing_empties_the_cache_and_leaves_it_to_the_builds(
    cli: ContainerCli, volume: str
) -> None:
    assert clear_build_cache(cli, IMAGE, volume)["state"] == "missing"
    prepare_cache(cli, IMAGE, volume)
    fill = (
        "cd /cache && mkdir -p target/a cargo-home builder-src "
        "&& dd if=/dev/zero of=target/a/big bs=1M count=40 2>/dev/null "
        "&& touch .state './-odd name' && ln -s /nowhere broken"
    )
    assert _as_build(cli, volume, fill).returncode == 0

    name = f"{volume}-user"
    assert (
        cli.run(
            "run", "-d", "--rm", "--name", name, "-v", f"{volume}:/cache", IMAGE,
            "sleep", "120",
        ).returncode
        == 0
    )  # fmt: skip
    try:
        with pytest.raises(CacheBusy, match=name):
            clear_build_cache(cli, IMAGE, volume)
    finally:
        cli.run("rm", "-f", name)
    kept = _as_build(cli, volume, "ls -A /cache | wc -l")
    assert int(kept.stdout) == 6  # nothing was removed while it was in use

    found = clear_build_cache(cli, IMAGE, volume)
    assert found["state"] == "cleared" and found["free_bytes"] > 0
    left = _as_build(cli, volume, "ls -A /cache")
    assert left.stdout.split() == [b"builder-src"]  # a build's own sources
    assert scratch_check(cli, IMAGE, volume)["state"] == "writable"
