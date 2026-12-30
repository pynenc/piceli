"""``builder serve`` fetches private sources and checks them out with their Git
identity (0.21.1)."""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from piceli.infra.builder_serve import (
    BuildFailed,
    UnreadableCheckout,
    _clear_checkout,
    _drop_broken,
    checkout_problem,
    corrupt_git,
    export_source,
    export_verified,
    fetch_env,
    fetch_urls,
    make_readable,
)

URL = "https://git.example.invalid/org/product.git"
SSH = "git@git.example.invalid:org/product.git"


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
    (path / "kept.rs").write_text("fn kept() {}\n")
    (path / "changed.rs").write_text("fn v1() {}\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "one")
    return path


def _ssh_only(repo: Path, calls: list[list[str]]) -> Any:
    """``git`` where HTTPS has no credential and SSH reaches ``repo``."""

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        if "fetch" in argv and URL in argv:
            return subprocess.CompletedProcess(
                argv, 128, b"", b"fatal: could not read Username"
            )
        return subprocess.run([str(repo) if a == SSH else a for a in argv], **kwargs)

    return run


def test_an_https_url_falls_back_to_the_same_repository_over_ssh() -> None:
    assert fetch_urls(URL) == [URL, SSH]
    assert fetch_urls("https://token@github.com/org/x") == [
        "https://token@github.com/org/x",
        "git@github.com:org/x",
    ]
    assert fetch_urls("git@github.com:org/x.git") == ["git@github.com:org/x.git"]
    assert fetch_urls("/srv/git/x.git") == ["/srv/git/x.git"]


def test_fetches_never_prompt_and_keep_the_users_ssh_command() -> None:
    env = fetch_env({"HOME": "/h"})
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"
    assert fetch_env({"GIT_SSH_COMMAND": "ssh -i k"})["GIT_SSH_COMMAND"] == "ssh -i k"


def test_a_private_source_is_checked_out_over_ssh_with_its_identity(
    repo: Path, tmp_path: Path
) -> None:
    commit = _git(repo, "rev-parse", "HEAD")
    calls: list[list[str]] = []
    into = tmp_path / "builder" / "checkouts" / "product"
    export_source(
        URL, commit, into, tmp_path / "builder" / "git", _ssh_only(repo, calls)
    )
    assert any(SSH in argv for argv in calls)
    assert _git(into, "rev-parse", "HEAD") == commit
    assert _git(into, "status", "--porcelain") == ""
    assert _git(into, "config", "--get", "remote.origin.url") == URL
    assert (into / "kept.rs").read_text() == "fn kept() {}\n"
    assert all(os.stat(p).st_mode & 0o004 for p in into.rglob("*"))  # others read


def test_the_next_commit_keeps_unchanged_files_times(
    repo: Path, tmp_path: Path
) -> None:
    """Incremental builds (cargo) compare file times: only what changed moves."""
    mirrors, into = tmp_path / "git", tmp_path / "checkout"
    run = _ssh_only(repo, [])
    export_source(URL, _git(repo, "rev-parse", "HEAD"), into, mirrors, run)
    old = 1_000_000_000
    for name in ("kept.rs", "changed.rs"):
        os.utime(into / name, (old, old))
    (repo / "changed.rs").write_text("fn v2() {}\n")
    _git(repo, "commit", "-qam", "two")
    second = _git(repo, "rev-parse", "HEAD")
    export_source(URL, second, into, mirrors, run)
    assert _git(into, "rev-parse", "HEAD") == second
    assert (into / "changed.rs").read_text() == "fn v2() {}\n"
    assert os.stat(into / "kept.rs").st_mtime == old
    assert os.stat(into / "changed.rs").st_mtime > old
    # One commit in the checkout: earlier objects are gone.
    assert _git(into, "rev-list", "--count", "HEAD") == "1"


def test_an_unreachable_source_names_both_transports(
    repo: Path, tmp_path: Path
) -> None:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "fetch" in argv:
            return subprocess.CompletedProcess(argv, 128, b"", b"Permission denied")
        return subprocess.run(argv, **kwargs)

    with pytest.raises(BuildFailed, match=r"over HTTPS or SSH.*Permission denied"):
        export_source(URL, "a" * 40, tmp_path / "c", tmp_path / "git", run)


# ------------------------------------------ a corrupt mirror (0.71.0)


def _corrupt_packs(mirror: Path) -> None:
    """Pack the mirror, then flip bytes inside every pack's object data."""
    subprocess.run(
        ["git", "--git-dir", str(mirror), "repack", "-q", "-a", "-d"], check=True
    )
    for pack in (mirror / "objects" / "pack").glob("*.pack"):
        os.chmod(pack, 0o644)
        data = bytearray(pack.read_bytes())
        for at in range(16, len(data) - 24, 7):
            data[at] ^= 0xFF
        pack.write_bytes(bytes(data))


@pytest.fixture
def bigger(repo: Path) -> Path:
    """A commit with incompressible files, so the mirror's pack has real data."""
    for n in range(3):
        (repo / f"blob{n}.txt").write_text(os.urandom(6000).hex())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "data")
    return repo


def test_a_corrupt_mirror_is_cloned_again_once_and_the_repair_returned(
    bigger: Path, tmp_path: Path
) -> None:
    url, mirrors = str(bigger), tmp_path / "git"
    commit = _git(bigger, "rev-parse", "HEAD")
    assert export_source(url, commit, tmp_path / "first", mirrors) is None
    (mirror,) = mirrors.glob("*.git")
    _corrupt_packs(mirror)

    into = tmp_path / "second"
    repaired = export_source(url, commit, into, mirrors)
    assert repaired is not None and repaired["mirror"] == mirror.name
    assert corrupt_git(repaired["error"]) == repaired["error"]
    assert _git(into, "rev-parse", "HEAD") == commit
    assert _git(into, "status", "--porcelain") == ""
    subprocess.run(
        ["git", "--git-dir", str(mirror), "fsck", "--no-progress"],
        check=True,
        capture_output=True,
    )


def test_a_corrupt_mirror_that_fails_again_fails_the_build(
    bigger: Path, tmp_path: Path
) -> None:
    url, mirrors = str(bigger), tmp_path / "git"
    commit = _git(bigger, "rev-parse", "HEAD")
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        if "fetch" in argv:
            return subprocess.CompletedProcess(
                argv, 128, b"", b"fatal: pack has bad object at offset 40412195"
            )
        return subprocess.run(argv, **kwargs)

    with pytest.raises(BuildFailed, match="bad object"):
        export_source(url, commit, tmp_path / "c", mirrors, run)
    assert sum(argv[:1] == ["git"] and "init" in argv for argv in calls) == 2


def test_a_network_failure_keeps_the_mirror(repo: Path, tmp_path: Path) -> None:
    mirrors = tmp_path / "git"
    commit = _git(repo, "rev-parse", "HEAD")
    export_source(str(repo), commit, tmp_path / "c", mirrors)
    (mirror,) = mirrors.glob("*.git")
    objects = sorted(p.name for p in (mirror / "objects").rglob("*") if p.is_file())

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "fetch" in argv:
            return subprocess.CompletedProcess(
                argv, 128, b"",
                b"fatal: unable to access 'https://git.example.invalid/': "
                b"Could not resolve host: git.example.invalid",
            )  # fmt: skip
        return subprocess.run(argv, **kwargs)

    with pytest.raises(BuildFailed, match="Could not resolve host"):
        export_source(str(repo), "b" * 40, tmp_path / "c", mirrors, run)
    assert (
        sorted(p.name for p in (mirror / "objects").rglob("*") if p.is_file())
        == objects
    )


@pytest.mark.parametrize(
    ("text", "corrupt"),
    [
        ("fatal: pack has bad object at offset 40412195: inflate returned -3", True),
        ("fatal: fetch-pack: invalid index-pack output", True),
        ("error: inflate: data stream error (incorrect data check)", True),
        ("fatal: packed object 0ccb7e5a (stored in x.pack) is corrupt", True),
        ("error: loose object 0ccb7e5a (stored in objects/0c/cb) is corrupt", True),
        ("error: did not receive expected object 0ccb7e5a", True),
        ("fatal: could not read Username for 'https://example.org'", False),
        ("Could not resolve host: example.org", False),
        ("git@example.org: Permission denied (publickey).", False),
        ("fatal: remote error: upload-pack: not our ref 0ccb7e5a", False),
    ],
)
def test_only_corruption_wipes_the_mirror(text: str, corrupt: bool) -> None:
    assert (corrupt_git(f"remote: x\n{text}\n") is not None) is corrupt


def test_a_checkout_the_build_would_refuse_is_cloned_again(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, mirrors = str(repo), tmp_path / "git"
    commit = _git(repo, "rev-parse", "HEAD")
    into = tmp_path / "checkouts" / "product"
    assert export_verified(url, commit, into, mirrors, "product") == (None, None)
    # A state export_source does not repair: it is only in this checkout.
    (into / ".git" / "stale-state").write_text("x")
    answers = iter(["source 'product' has 1 changed path(s)", None])
    monkeypatch.setattr(
        "piceli.infra.builder_serve.checkout_problem",
        lambda *_: next(answers),
    )
    repaired, problem = export_verified(url, commit, into, mirrors, "product")
    assert problem is None
    assert repaired is not None and repaired["check"] == "identity"
    assert "changed path" in repaired["error"]
    assert not (into / ".git" / "stale-state").exists()
    assert _git(into, "rev-parse", "HEAD") == commit


def test_a_checkout_that_still_fails_after_both_clones_reports_the_reason(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, mirrors = str(repo), tmp_path / "git"
    commit = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(
        "piceli.infra.builder_serve.checkout_problem",
        lambda *_: "git status failed in /w: fatal: unsafe",
    )
    repaired, problem = export_verified(
        url, commit, tmp_path / "checkouts" / "product", mirrors, "product"
    )
    assert problem == "git status failed in /w: fatal: unsafe"
    assert repaired is not None and repaired["error"] == problem


def test_checkout_problem_names_the_source_and_the_check(
    repo: Path, tmp_path: Path
) -> None:
    commit = _git(repo, "rev-parse", "HEAD")
    assert checkout_problem(repo, commit, "product") is None
    assert "not " + "0" * 12 in (checkout_problem(repo, "0" * 40, "product") or "")
    (repo / "new.rs").write_text("fn new() {}\n")
    assert checkout_problem(repo, commit, "product") == (
        "source 'product' has 1 changed path(s)"
    )
    assert "not a directory" in (
        checkout_problem(tmp_path / "missing", commit, "product") or ""
    )


def test_a_tracked_file_missing_under_a_skip_worktree_flag_is_a_problem(
    repo: Path,
) -> None:
    """``git status`` calls this tree clean; the file is not there."""
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-index", "--skip-worktree", "changed.rs")
    (repo / "changed.rs").unlink()
    assert _git(repo, "status", "--porcelain") == ""  # what hid it
    assert checkout_problem(repo, commit, "product") == (
        "source 'product' lacks 1 tracked file(s) (changed.rs)"
    )


# ------------------------------------- a checkout made readable (0.115.0)

_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
_CHMOD = os.chmod  # the real one, while a test replaces it


def _others_read(path: Path) -> bool:
    return bool(os.lstat(path).st_mode & 0o004)


def test_make_readable_gives_others_read_and_drops_git_temporary_entries(
    tmp_path: Path,
) -> None:
    root = tmp_path / "c"
    pack = root / ".git" / "objects" / "pack"
    loose = root / ".git" / "objects" / "ab"
    incoming = root / ".git" / "objects" / "tmp_objdir-incoming-x"
    for folder in (pack, loose, incoming, root / "sub"):
        folder.mkdir(parents=True)
    # What git's index-pack leaves behind when it is cut short: here a name
    # whose target is gone.
    (pack / ".tmp-1-pack-abc").symlink_to(tmp_path / "gone")
    (loose / "tmp_obj_x").write_text("x")
    (incoming / "tmp_obj_y").write_text("y")
    (root / "a.txt").write_text("a")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "sub" / "b.txt").write_text("b")
    (root / "link").symlink_to(tmp_path / "missing")
    os.chmod(root / "a.txt", 0o600)
    os.chmod(root / "run.sh", 0o700)
    os.chmod(root / "sub" / "b.txt", 0o600)
    os.chmod(root / "sub", 0o700)
    if not _ROOT:  # root reads a mode-000 file anyway
        os.chmod(loose / "tmp_obj_x", 0)
        os.chmod(incoming / "tmp_obj_y", 0)
        os.chmod(incoming, 0)

    assert make_readable(root) == []
    assert not os.path.lexists(pack / ".tmp-1-pack-abc")
    assert not os.path.lexists(loose / "tmp_obj_x")
    assert not os.path.lexists(incoming)
    assert os.path.islink(root / "link")  # skipped, never followed
    assert os.stat(root / "a.txt").st_mode & 0o777 == 0o644
    assert os.stat(root / "run.sh").st_mode & 0o777 == 0o755
    assert os.stat(root / "sub").st_mode & 0o777 == 0o755
    assert os.stat(root / "sub" / "b.txt").st_mode & 0o777 == 0o644


def _refuse_chmod(
    monkeypatch: pytest.MonkeyPatch, names: dict[str, int], times: int = -1
) -> None:
    """``os.chmod`` fails with ``names[<file name>]`` (an errno) for those
    files, the first ``times`` calls (always when negative)."""
    real, left = os.chmod, [times]

    def chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        code = names.get(os.path.basename(path))
        if code is not None and left[0] != 0:
            left[0] -= 1
            raise OSError(code, os.strerror(code), str(path))
        real(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)


def test_make_readable_collects_what_it_cannot_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "c"
    root.mkdir()
    for name in ("denied.txt", "vanished.txt", "fine.txt"):
        (root / name).write_text(name)
        os.chmod(root / name, 0o600)
    _refuse_chmod(
        monkeypatch, {"denied.txt": errno.EPERM, "vanished.txt": errno.ENOENT}
    )
    assert make_readable(root) == [f"{root / 'denied.txt'}: {os.strerror(errno.EPERM)}"]
    assert _others_read(root / "fine.txt")


def _narrowing(run_dir: Path) -> Any:
    """``git``, then ``kept.rs`` of the checkout made private after its ``gc``,
    so making it readable has a change to make."""

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        done = subprocess.run(argv, **kwargs)
        if "gc" in argv:
            _CHMOD(run_dir / "kept.rs", 0o600)
        return done

    return run


def test_leftover_git_entries_do_not_fail_the_export(
    repo: Path, tmp_path: Path
) -> None:
    url, mirrors = str(repo), tmp_path / "git"
    commit = _git(repo, "rev-parse", "HEAD")
    into = tmp_path / "checkouts" / "product"
    assert export_source(url, commit, into, mirrors) is None
    pack = into / ".git" / "objects" / "pack"
    pack.mkdir(exist_ok=True)
    (pack / ".tmp-1-pack-abc").symlink_to(tmp_path / "gone")
    (into / ".git" / "dangling").symlink_to(tmp_path / "missing")
    loose = into / ".git" / "objects" / "ab"
    loose.mkdir(exist_ok=True)
    (loose / "tmp_obj_x").write_text("x")
    if not _ROOT:
        os.chmod(loose / "tmp_obj_x", 0)

    assert export_source(url, commit, into, mirrors, _narrowing(into)) is None
    assert not os.path.lexists(pack / ".tmp-1-pack-abc")
    assert not os.path.lexists(loose / "tmp_obj_x")
    assert _git(into, "rev-parse", "HEAD") == commit
    assert all(_others_read(p) for p in into.rglob("*") if not p.is_symlink())


def test_an_unreadable_checkout_is_cloned_again_once(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, mirrors = str(repo), tmp_path / "git"
    commit = _git(repo, "rev-parse", "HEAD")
    into = tmp_path / "checkouts" / "product"
    into.parent.mkdir()
    (into.parent / "product.broken-old").mkdir()  # moved aside earlier
    _refuse_chmod(monkeypatch, {"kept.rs": errno.EPERM}, times=1)

    repaired = export_source(url, commit, into, mirrors, _narrowing(into))
    (mirror,) = mirrors.glob("*.git")
    assert repaired == {
        "mirror": mirror.name,
        "error": f"{into / 'kept.rs'}: {os.strerror(errno.EPERM)}",
        "check": "readable",
    }
    assert _git(into, "rev-parse", "HEAD") == commit
    assert _others_read(into / "kept.rs")
    assert not (into.parent / "product.broken-old").exists()


def test_a_checkout_unreadable_twice_fails_naming_the_path(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url, mirrors = str(repo), tmp_path / "git"
    commit = _git(repo, "rev-parse", "HEAD")
    into = tmp_path / "c"
    calls: list[list[str]] = []
    narrowing = _narrowing(into)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(argv))
        return narrowing(argv, **kwargs)

    _refuse_chmod(monkeypatch, {"kept.rs": errno.EPERM})
    with pytest.raises(BuildFailed, match=r"made readable \(.*kept\.rs: ") as raised:
        export_source(url, commit, into, mirrors, run)
    assert isinstance(raised.value, UnreadableCheckout)
    assert str(into / "kept.rs") in raised.value.tail
    assert sum(argv[:4] == ["git", "-C", str(into), "init"] for argv in calls) == 2


def test_a_checkout_that_cannot_be_removed_is_moved_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    into = tmp_path / "checkouts" / "product"
    (into / ".git").mkdir(parents=True)
    monkeypatch.setattr("piceli.infra.builder_serve._remove", lambda _path: None)
    _clear_checkout(into)
    assert not into.exists()
    (aside,) = into.parent.iterdir()
    assert aside.name.startswith("product.broken-")
    monkeypatch.undo()
    _drop_broken(into)
    assert list(into.parent.iterdir()) == []
