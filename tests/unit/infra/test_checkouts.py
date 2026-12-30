"""0.151.1: jobs of several services on one build host never share a checkout.

An image build and a release of the same source used one directory: the second
found Git's ``index.lock`` and failed, or could have switched the commit under
the first. Real Git repositories and real processes.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from piceli.gitops.state import approve_request
from piceli.infra import checkouts as turns
from piceli.infra.builder_serve import BuilderServe, export_source
from piceli.infra.checkouts import mirror_turn, own_checkout, settle_git
from tests.unit.infra.test_nix_releases import (  # noqa: F401 - the fixture
    STORE,
    _release,
    _worker,
    world,
)

#: One job of a service: its own checkout of a commit, read again at the end.
JOB = """
import subprocess, sys, time
from pathlib import Path
from piceli.infra.builder_serve import export_source
from piceli.infra.checkouts import own_checkout

root, url, commit = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
with own_checkout(root / "checkouts", "product-1") as into:
    export_source(url, commit, into, root / "git")
    print("ready", flush=True)
    sys.stdin.readline()
    head = subprocess.run(["git", "-C", str(into), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True)
    print(into, head.stdout.strip(), flush=True)
"""


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.email=t@x", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "product"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    for number in range(2):
        (path / "file").write_text(f"{number}\n")
        _git(path, "add", "-A")
        _git(path, "commit", "-qm", str(number))
    return path


def _job(root: Path, url: str, commit: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", JOB, str(root), url, commit],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    )  # fmt: skip


def test_jobs_of_several_processes_each_keep_their_commit(
    tmp_path: Path, repo: Path
) -> None:
    commits = [_git(repo, "rev-parse", ref) for ref in ("HEAD", "HEAD~1", "HEAD")]
    root = tmp_path / "builder"
    jobs = [_job(root, str(repo), commit) for commit in commits]
    try:
        for job in jobs:  # every job has its checkout before one goes on
            assert job.stdout is not None
            assert job.stdout.readline() == "ready\n", job.communicate()[1]
        ends = [job.communicate("\n", timeout=60) for job in jobs]
    finally:
        for job in jobs:
            job.kill()
            job.wait()
    found = [out.split() for out, _error in ends]
    assert [head for _path, head in found] == commits
    assert len({path for path, _head in found}) == 3
    assert {Path(path).name for path, _head in found} == {"product-1"}


def test_a_killed_job_leaves_its_checkout_to_the_next(
    tmp_path: Path, repo: Path
) -> None:
    root = tmp_path / "builder"
    job = _job(root, str(repo), _git(repo, "rev-parse", "HEAD"))
    try:
        assert job.stdout is not None and job.stdout.readline() == "ready\n"
        with own_checkout(root / "checkouts", "product-1") as second:
            assert second == root / "checkouts" / "2" / "product-1"
    finally:
        os.kill(job.pid, signal.SIGKILL)
        job.communicate()
    with own_checkout(root / "checkouts", "product-1") as again:
        assert again == root / "checkouts" / "product-1"


def test_a_source_has_one_writer_of_its_mirror(tmp_path: Path, repo: Path) -> None:
    root, commit = tmp_path / "builder", _git(repo, "rev-parse", "HEAD")
    from piceli.infra.builder_serve import _slug

    done = threading.Event()

    def fetch() -> None:
        export_source(str(repo), commit, root / "c", root / "git")
        done.set()

    thread = threading.Thread(target=fetch, daemon=True)
    with mirror_turn(root / "git" / f"{_slug(str(repo))}.git"):
        thread.start()
        assert not done.wait(0.5)
    assert done.wait(60)
    thread.join()


def test_a_lock_file_that_is_only_busy_is_waited_for(
    tmp_path: Path, repo: Path
) -> None:
    root, commit = tmp_path / "builder", _git(repo, "rev-parse", "HEAD")
    into = root / "checkouts" / "product-1"
    export_source(str(repo), commit, into, root / "git")
    held = into / ".git" / "index.lock"
    held.touch()
    timer = threading.Timer(1.0, held.unlink)
    timer.start()
    began = time.monotonic()
    export_source(str(repo), commit, into, root / "git")
    assert time.monotonic() - began >= 0.9
    timer.join()


def test_a_lock_file_a_dead_git_left_is_removed(tmp_path: Path) -> None:
    held = tmp_path / ".git" / "index.lock"
    held.parent.mkdir()
    held.touch()
    now = {"at": held.stat().st_mtime}
    waited: list[float] = []

    def sleep(seconds: float) -> None:
        waited.append(seconds)
        now["at"] += 10

    settle_git(tmp_path, clock=lambda: now["at"], sleep=sleep)
    assert not held.exists()
    assert len(waited) == turns.STALE_GIT_SECONDS / 10


def test_a_release_builds_in_a_checkout_of_its_own(
    world: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    root = tmp_path / "builder" / "checkouts"
    found: dict[str, Any] = {}

    def build(checkout: Path, _attribute: str, _say: Any) -> str:
        found["checkout"] = checkout
        # An image build of the same source starts meanwhile, then another
        # release: neither gets this directory.
        with own_checkout(root, checkout.name) as image:
            found["image"] = image
        with own_checkout(root, checkout.name, "release") as other:
            found["other"] = other
        return STORE

    controller = world["controller"]
    controller.poll_once()
    world["repo"].tag("web-v1.1.0")
    digest = _release(controller.poll_once())["plan_digest"]
    world["channel"].add_request(*approve_request("web-1", digest, via="cli"))
    controller.poll_once()
    worker, _seen = _worker(world, tmp_path, build=build)
    assert worker.once()
    name = found["checkout"].name
    assert found == {
        "checkout": root / "release" / name,
        "image": root / name,
        "other": root / "release" / "2" / name,
    }
    with own_checkout(root, name, "release") as again:  # given back
        assert again == found["checkout"]


def test_an_image_build_keeps_its_checkout_until_it_ends(
    tmp_path: Path, repo: Path
) -> None:
    from collections import deque

    root = tmp_path / "builder"
    found: dict[str, Path] = {}

    def container(
        _argv: list[str], sources: dict[str, Path], _out: Path, _line: Any
    ) -> int:
        found["build"] = sources["shop"]
        with own_checkout(root / "checkouts", sources["shop"].name) as other:
            found["other"] = other
        return 1

    worker = BuilderServe(
        host="mini", image="", channel=None, container=container, push=None,
        index=None, root=root, say=lambda _line: None,
    )  # fmt: skip
    commit = _git(repo, "rev-parse", "HEAD")
    entry = {"id": "b1", "kind": "components", "urls": {"shop": str(repo)},
             "components": [{"component": "web", "source": "shop",
                             "commit": commit, "digest": "d", "repository": "r"}]}  # fmt: skip
    with pytest.raises(Exception, match="the build exited 1"):
        worker.build(entry, deque())
    name = found["build"].name
    assert found["build"] == root / "checkouts" / name
    assert found["other"] == root / "checkouts" / "2" / name
