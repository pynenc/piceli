"""The build host's side of a candidate step (0.99.0), against real Git: a
bare repository as the remote, a checkout of its head, a fake clock."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from piceli.gitops.candidate_steps import (
    FAILED,
    PUSH_REJECTED,
    TIMEOUT,
    UNRECORDED,
    Step,
)
from piceli.infra.candidate_step_runner import (
    IDENTITY_EMAIL,
    IDENTITY_NAME,
    StepRefused,
    changed_paths,
    mask,
    push_url,
    run_step,
    tail,
    unrecorded,
)
from tests.unit.infra.git_support import Repo, git

C = "c" * 40
SECRET = "s3cr3t-value-0123456789"
FILES = {"flake.nix": "{ }\n", "config/release-signatures/.keep": ""}


def python(code: str) -> list[str]:
    """A command that runs ``code`` with this interpreter (no shell)."""
    return [sys.executable, "-c", code]


def make_step(command: list[str], **fields: Any) -> Step:
    values: dict[str, Any] = {
        "builder": "builder-1",
        "records": ["config/release-signatures/**"],
        "push": "git-write",
    }
    values.update(fields)
    return Step("sign", command=command, **values)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        self.now += 0.5
        return self.now


def checkout_of(repo: Repo, root: Path) -> tuple[Path, str]:
    """A checkout of the remote's ``main`` (detached, as the builder makes
    one), and its head."""
    tree = root / "checkout"
    git(root, "clone", "-q", repo.url, str(tree))
    head = git(tree, "rev-parse", "HEAD")
    git(tree, "checkout", "-q", "--detach", head)
    return tree, head


def entry_for(repo: Repo, head: str) -> dict[str, Any]:
    return {
        "id": "f" * 20,
        "kind": "candidate-step",
        "candidate": C,
        "step": "sign",
        "builder": "builder-1",
        "source": "hosts",
        "branch": "main",
        "commits": {"hosts": head},
        "urls": {"hosts": repo.url},
        "candidate_record": {
            "schema": "piceli.candidate.v1",
            "commit": C,
            "environment": "staging",
            "copies": [
                {"component": "web", "target": "oci://ghcr.io/org/web", "digest": "d"}
            ],
        },
    }


def run(
    entry: dict[str, Any],
    step: Step,
    checkout: Path,
    *,
    secrets: dict[str, str] | None = None,
    source_records: tuple[str, ...] = (),
) -> tuple[dict[str, Any], list[str]]:
    said: list[str] = []
    answer = run_step(
        entry,
        step,
        checkout=checkout,
        git=subprocess.run,
        secrets=secrets or {},
        push_credential=None,
        clock=Clock(),
        say=said.append,
        branch="main",
        source_records=source_records,
    )
    return answer, said


def remote_head(repo: Repo) -> str:
    return git(repo.remote, "rev-parse", "refs/heads/main")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path, "hosts", FILES)


# ---------------------------------------------------------------- the runs


def test_allowed_records_are_committed_and_pushed(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    code = (
        "import json, os, pathlib\n"
        "record = json.loads(pathlib.Path(os.environ['PICELI_CANDIDATE_FILE'])"
        ".read_text())\n"
        "out = pathlib.Path('config/release-signatures/web.sig')\n"
        "out.write_text(record['commit'] + ' ' + record['copies'][0]['component'])\n"
        "pathlib.Path('config/release-signatures/where').write_text("
        "os.environ['PICELI_CANDIDATE_FILE'])\n"
        "assert os.environ['PICELI_CANDIDATE_COMMIT'] == record['commit']\n"
    )
    answer, said = run(entry_for(repo, head), make_step(python(code)), checkout)
    assert answer["outcome"] == "passed", answer
    assert answer["files"] == [
        "config/release-signatures/web.sig",
        "config/release-signatures/where",
    ]
    pushed = answer["commit"]
    assert pushed == remote_head(repo) and pushed != head
    assert git(repo.remote, "rev-parse", f"{pushed}^") == head
    assert git(repo.remote, "log", "-1", "--format=%an <%ae>|%s", pushed) == (
        f"{IDENTITY_NAME} <{IDENTITY_EMAIL}>|candidate {C[:12]}: sign"
    )
    signed = git(repo.remote, "show", f"{pushed}:config/release-signatures/web.sig")
    assert signed == f"{C} web"
    where = git(repo.remote, "show", f"{pushed}:config/release-signatures/where")
    assert not Path(where).exists()  # the candidate file went with the step
    assert answer["seconds"] > 0
    assert any("pushed" in line for line in said)


def test_another_path_fails_and_pushes_nothing(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    code = (
        "import pathlib\n"
        "pathlib.Path('config/release-signatures/web.sig').write_text('x')\n"
        "pathlib.Path('flake.nix').write_text('{ changed = true; }')\n"
    )
    answer, _ = run(entry_for(repo, head), make_step(python(code)), checkout)
    assert answer["outcome"] == "failed"
    assert answer["reason"] == UNRECORDED
    assert "flake.nix" in answer["message"]
    assert "web.sig" not in answer["message"]
    assert answer["commit"] is None
    assert remote_head(repo) == head


def test_the_sources_records_must_match_too(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    code = "import pathlib; pathlib.Path('config/release-signatures/a').write_text('x')"
    answer, _ = run(
        entry_for(repo, head),
        make_step(python(code)),
        checkout,
        source_records=("other/**",),
    )
    assert answer["reason"] == UNRECORDED
    assert remote_head(repo) == head


def test_no_change_passes_without_a_commit(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    answer, _ = run(entry_for(repo, head), make_step(python("pass")), checkout)
    assert answer == answer | {
        "outcome": "passed",
        "commit": None,
        "files": [],
        "reason": None,
    }
    assert remote_head(repo) == head


def test_a_secret_is_passed_and_scrubbed_from_the_tail(
    repo: Repo, tmp_path: Path
) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    code = (
        "import os, sys\n"
        "value = os.environ['PICELI_SECRET_SIGNING_KEY']\n"
        "print('signing with', value)\n"
        "print('stderr has', value, file=sys.stderr)\n"
        "assert 'GIT_DIR' not in os.environ\n"
        "sys.exit(3)\n"
    )
    answer, said = run(
        entry_for(repo, head),
        make_step(python(code), secrets=["signing-key"]),
        checkout,
        secrets={"signing-key": SECRET},
    )
    assert answer["outcome"] == "failed" and answer["reason"] == FAILED
    assert "exited 3" in answer["message"]
    assert SECRET not in answer["log_tail"]
    assert "signing with ***" in answer["log_tail"]
    assert "stderr has ***" in answer["log_tail"]
    assert all(SECRET not in line for line in said)


def test_a_missing_secret_fails_before_the_command(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    answer, _ = run(
        entry_for(repo, head),
        make_step(python("raise SystemExit(9)"), secrets=["signing-key"]),
        checkout,
    )
    assert answer["reason"] == FAILED and "signing-key" in answer["message"]


def test_a_command_past_its_timeout_is_stopped(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    code = "import time; print('started', flush=True); time.sleep(60)"
    answer, _ = run(
        entry_for(repo, head), make_step(python(code), timeout="1s"), checkout
    )
    assert answer["outcome"] == "failed" and answer["reason"] == TIMEOUT
    assert "started" in answer["log_tail"]
    assert remote_head(repo) == head


def test_a_moved_branch_is_rebased_onto_once(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    moved = repo.commit({"README.md": "someone else\n"}, "meanwhile")
    assert moved != head
    code = "import pathlib; pathlib.Path('config/release-signatures/b').write_text('y')"
    answer, _ = run(entry_for(repo, head), make_step(python(code)), checkout)
    assert answer["outcome"] == "passed", answer
    pushed = answer["commit"]
    assert pushed == remote_head(repo)
    assert git(repo.remote, "rev-parse", f"{pushed}^") == moved
    assert git(repo.remote, "show", f"{pushed}:README.md") == "someone else"
    assert git(repo.remote, "show", f"{pushed}:config/release-signatures/b") == "y"


def test_a_conflicting_move_is_refused(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    moved = repo.commit({"config/release-signatures/b": "theirs\n"}, "meanwhile")
    code = "import pathlib; pathlib.Path('config/release-signatures/b').write_text('o')"
    answer, _ = run(entry_for(repo, head), make_step(python(code)), checkout)
    assert answer["outcome"] == "failed" and answer["reason"] == PUSH_REJECTED
    assert remote_head(repo) == moved


def test_the_entry_must_name_this_step_and_branch(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    other = entry_for(repo, head) | {"step": "other"}
    answer, _ = run(other, make_step(python("pass")), checkout)
    assert answer["reason"] == FAILED
    branch = entry_for(repo, head) | {"branch": "production"}
    answer, _ = run(branch, make_step(python("pass")), checkout)
    assert answer["reason"] == FAILED and "production" in answer["message"]


def test_a_checkout_at_another_commit_is_refused(repo: Repo, tmp_path: Path) -> None:
    checkout, head = checkout_of(repo, tmp_path)
    entry = entry_for(repo, head) | {"commits": {"hosts": "0" * 40}}
    answer, _ = run(entry, make_step(python("pass")), checkout)
    assert answer["reason"] == FAILED and "not at" in answer["message"]


# ---------------------------------------------------------------- helpers


def test_push_url_uses_https_on_the_credentials_host() -> None:
    token = {"host": "git.example.org", "username": "bot", "token": "t"}
    assert push_url("git@git.example.org:org/hosts.git", token) == (
        "https://git.example.org/org/hosts.git"
    )
    assert push_url("ssh://git@git.example.org/org/hosts.git", token) == (
        "https://git.example.org/org/hosts.git"
    )
    assert push_url("https://git.example.org/org/hosts.git", token) == (
        "https://git.example.org/org/hosts.git"
    )
    assert push_url("/srv/git/hosts.git", token) == "/srv/git/hosts.git"
    assert push_url("git@other.example:org/hosts.git", None) == (
        "git@other.example:org/hosts.git"
    )
    with pytest.raises(StepRefused) as caught:
        push_url("https://other.example/org/hosts.git", token)
    assert caught.value.code == PUSH_REJECTED


def test_changed_paths_reads_renames_and_untracked() -> None:
    raw = b" M a.txt\0?? dir/new file\0R  new.txt\0old.txt\0"
    assert changed_paths(raw) == ["a.txt", "dir/new file", "new.txt", "old.txt"]
    assert changed_paths(b"") == []


def test_unrecorded_needs_both_pattern_lists() -> None:
    paths = ["config/release-signatures/a", "flake.lock", "README.md"]
    assert unrecorded(paths, ["config/**", "flake.lock"], ()) == ["README.md"]
    assert unrecorded(paths, ["config/**", "flake.lock"], ["config/**"]) == [
        "flake.lock",
        "README.md",
    ]


def test_mask_and_tail() -> None:
    assert mask("a secret and secretly", ["secret"]) == "a *** and ***ly"
    text = "\n".join(f"line {n} {SECRET}" for n in range(100)).encode()
    found = tail(text, [SECRET])
    assert SECRET not in found
    assert found.splitlines()[-1] == "line 99 ***"
    assert len(found.splitlines()) == 40


# ---------------------------------------------------------------- the host's own


def _cluster(*steps: Step, branch: str = "main") -> Any:
    from types import SimpleNamespace

    candidate = SimpleNamespace(
        steps=steps, releases=(), rehearse=(), release_branch=branch
    )
    return SimpleNamespace(controller=SimpleNamespace(candidate=candidate))


def test_host_steps_come_from_the_hosts_own_modules() -> None:
    from piceli.infra import Source
    from piceli.infra.candidate_step_runner import host_steps

    hosts = Source(
        "https://git.example.org/org/hosts.git", name="hosts", records=["config/**"]
    )
    own = make_step(python("pass"), source="hosts")
    found = host_steps(_cluster(own, branch="release"), [hosts, object()])
    assert set(found) == {"sign"}
    assert found["sign"].step == own
    assert found["sign"].branch == "release"
    assert found["sign"].url == "https://git.example.org/org/hosts.git"
    assert found["sign"].records == ("config/**",)
    assert host_steps(_cluster(), [hosts]) == {}


def test_refusal_needs_the_same_step_branch_and_url() -> None:
    from piceli.infra.candidate_step_runner import HostStep, refusal

    url = "https://git.example.org/org/hosts.git"
    own = HostStep(
        step=make_step(python("pass")), branch="main", source="hosts", url=url
    )
    entry = {
        "step": "sign",
        "builder": "builder-1",
        "branch": "main",
        "source": "hosts",
        "urls": {"hosts": url},
    }
    assert refusal(entry, own, "builder-1") is None
    assert "declares no" in str(refusal(entry, None, "builder-1"))
    assert "not on builder-2" in str(refusal(entry, own, "builder-2"))
    assert "pushes to main" in str(
        refusal(entry | {"branch": "prod"}, own, "builder-1")
    )
    other = entry | {"urls": {"hosts": "https://git.example.org/org/other.git"}}
    assert "another URL" in str(refusal(other, own, "builder-1"))
