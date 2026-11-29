"""Records-only pushes start no run (0.99.0, ``Source(records=)``).

The composition controller against local bare Git sources (no cluster),
as in ``test_controller``: the ``shop`` source declares
``config/release-signatures/**`` and ``config/build-record.json`` as
records.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.gitops import GitOpsError
from piceli.gitops.state import DirectoryChannel
from piceli.infra.composition import load_composition
from piceli.infra.controller import CompositionConfig, CompositionController
from piceli.infra.sources import SourceSet
from tests.unit.infra.git_support import Repo, example_files, git
from tests.unit.infra.test_controller import FakePorts

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "composition"
RECORDS = ["config/release-signatures/**", "config/build-record.json"]
SIGNATURE = "config/release-signatures/web.sig"


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    shop = Repo(tmp_path / "remotes", "shop", example_files(EXAMPLE / "shop"))
    catalog = Repo(tmp_path / "remotes", "catalog", example_files(EXAMPLE / "catalog"))
    catalog.tag("v0.1.0")
    monkeypatch.setenv("COMPOSITION_SHOP_URL", shop.url)
    monkeypatch.setenv("COMPOSITION_CATALOG_URL", catalog.url)
    data = load_composition(EXAMPLE / "infra.py").to_dict()
    for item in data["sources"]:
        if item["name"] == "shop":
            item["records"] = list(RECORDS)
    config = CompositionConfig(composition=data, poll_seconds=10)
    state = tmp_path / "state"
    sources = SourceSet(config.model.sources, state / "sources")
    ports = FakePorts()
    logs: list[str] = []
    controller = CompositionController(
        config,
        state_dir=state,
        sources=sources,
        ports=ports,
        channel=DirectoryChannel(state),
        clock=lambda: 1_000_000.0,
        log=logs.append,
    )
    return {
        "shop": shop,
        "catalog": catalog,
        "controller": controller,
        "ports": ports,
        "logs": logs,
    }


def _head(repo: Repo) -> str:
    return git(repo.work, "rev-parse", "HEAD")


def test_a_records_only_push_starts_no_run_and_remembers_its_base(
    rig: dict[str, Any],
) -> None:
    controller, ports, shop = rig["controller"], rig["ports"], rig["shop"]
    status = controller.poll_once()
    base = status["envs"]["main"]["revision"]["shop"]
    runs = len(ports.deployed)
    assert status["sources"]["shop"]["records"] == RECORDS
    assert "records" not in status["sources"]["catalog"]

    first = shop.commit({SIGNATURE: "signature 1\n"})
    status = controller.poll_once()
    assert len(ports.deployed) == runs  # no run
    assert status["envs"]["main"]["revision"]["shop"] == base
    assert "main: push shop/main touches records only (1 files); no run" in rig["logs"]
    assert status["envs"]["main"]["records_only_last"] == {
        "source": "shop",
        "commit": first,
        "base": base,
        "files": 1,
    }
    # A second records-only push resolves to the same base (a chain).
    second = shop.commit({SIGNATURE: "signature 2\n", RECORDS[1]: "{}\n"})
    controller.poll_once()
    assert len(ports.deployed) == runs
    assert controller.state["records_only"]["shop"] == {first: base, second: base}
    assert controller.state["env_seen"]["main"]["shop"]["heads"]["main"] == second

    # A real change after them runs, diffed against the last head.
    code = shop.commit({"web/index.html": "<h1>shop v2</h1>\n"})
    status = controller.poll_once()
    assert len(ports.deployed) == runs + 1
    assert status["envs"]["main"]["revision"]["shop"] == code


def test_a_push_that_also_changes_another_path_runs(rig: dict[str, Any]) -> None:
    controller, ports, shop = rig["controller"], rig["ports"], rig["shop"]
    controller.poll_once()
    runs = len(ports.deployed)
    mixed = shop.commit({SIGNATURE: "s\n", "web/index.html": "<h1>v2</h1>\n"})
    status = controller.poll_once()
    assert len(ports.deployed) == runs + 1
    assert status["envs"]["main"]["revision"]["shop"] == mixed
    assert "records_only_last" not in status["envs"]["main"]
    assert controller.state.get("records_only", {}).get("shop", {}) == {}


def test_a_forced_push_runs(rig: dict[str, Any]) -> None:
    controller, ports, shop = rig["controller"], rig["ports"], rig["shop"]
    controller.poll_once()
    shop.commit({SIGNATURE: "signature 1\n"})
    controller.poll_once()  # records only: no run
    runs = len(ports.deployed)
    # Rewrite that commit: the old head is not in the new one's history.
    (shop.work / SIGNATURE).write_text("signature 1, again\n")
    git(shop.work, "commit", "-q", "-a", "--amend", "-m", "rewritten")
    git(shop.work, "push", "-q", "--force", "origin", "main")
    rewritten = _head(shop)
    status = controller.poll_once()
    assert len(ports.deployed) == runs + 1
    assert status["envs"]["main"]["revision"]["shop"] == rewritten


def test_the_first_sight_of_a_branch_runs(rig: dict[str, Any]) -> None:
    controller, ports, shop = rig["controller"], rig["ports"], rig["shop"]
    controller.poll_once()
    shop.commit({SIGNATURE: "signature\n"}, branch="wp-sig")
    status = controller.poll_once()
    assert status["envs"]["wp-sig"]["state"] == "deployed"
    assert "wp-sig" in [name for name, _ in ports.deployed]


def test_a_git_error_while_comparing_runs(
    rig: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, ports, shop = rig["controller"], rig["ports"], rig["shop"]
    controller.poll_once()
    runs = len(ports.deployed)

    def broken(key: str, old: str, new: str) -> list[str] | None:
        raise GitOpsError("gitops-git-failed", "git diff failed (exit 128)")

    monkeypatch.setattr(controller.sources, "changed_paths", broken)
    signed = shop.commit({SIGNATURE: "signature\n"})
    status = controller.poll_once()
    assert len(ports.deployed) == runs + 1
    assert status["envs"]["main"]["revision"]["shop"] == signed
    assert status["controller"]["last_error"] is None  # the poll did not fail


def test_the_mirror_is_asked_only_when_a_head_moved(
    rig: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, shop = rig["controller"], rig["shop"]
    controller.poll_once()
    asked: list[tuple[str, str, str]] = []
    real = controller.sources.changed_paths

    def counted(key: str, old: str, new: str) -> list[str] | None:
        asked.append((key, old, new))
        return real(key, old, new)

    monkeypatch.setattr(controller.sources, "changed_paths", counted)
    shop.commit({SIGNATURE: "signature\n"})
    controller.poll_once()
    assert len(asked) == 1
    controller.poll_once()  # nothing moved: nothing asked
    assert len(asked) == 1
    rig["catalog"].commit({"README.md": "docs\n"})  # no records: never asked
    controller.poll_once()
    assert len(asked) == 1


def test_environments_on_the_same_move_share_one_answer_per_poll(
    rig: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, shop = rig["controller"], rig["shop"]
    controller.poll_once()
    old = _head(shop)
    new = shop.commit({SIGNATURE: "signature\n"})
    asked: list[tuple[str, str, str]] = []
    real = controller.sources.changed_paths

    def counted(key: str, old: str, new: str) -> list[str] | None:
        asked.append((key, old, new))
        return real(key, old, new)

    monkeypatch.setattr(controller.sources, "changed_paths", counted)
    controller._records_moves = {}  # a new poll
    controller.sources.new_poll()
    for name in ("main", "edge"):
        instance: Any = SimpleNamespace(name=name)
        assert controller._records_move(instance, "shop", "main", old, new)
    assert asked == [("shop", old, new)]
    assert controller.state["records_only"]["shop"] == {new: old}
