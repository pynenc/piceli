"""``piceli gitops release`` with a real controller and build host (0.133.0).

A real :class:`CompositionController` follows a local Git source, a real
``BuilderServe`` moves the pointer of a prebuild in a ``file://`` cache and
reads a fake host status; the commands talk to them through ``--state-dir``.
Nothing reaches a network or a cluster. The state machine itself is tested
in ``tests/unit/gitops/test_release_runs.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.dev import nix
from piceli.dev.nix_verify import manifest_digest
from piceli.gitops.candidates import STATE_KEY as CANDIDATES
from piceli.gitops.release_runs import Publish, Release, report_hosts
from piceli.gitops.state import read_json
from piceli.infra import CompositionError, NixHost, NixRelease
from piceli.infra.builder_serve import BuilderServe
from piceli.infra.composition import Composition, load_composition
from piceli.infra.nix_releases import release_plan
from piceli.k8s.cli import app
from tests.unit.infra.promotion_support import COMPOSITION
from tests.unit.infra.promotion_support import world as promotion_world
from tests.unit.infra.test_nix_releases import SECRET, STORE, _cache, _worker, _world

APP = "c" * 40
NAR = "sha256:" + nix.nix32(b"\x01" * 32)


class Shop:
    """The controller with a Release of one host and a ready candidate."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = _world(tmp_path, monkeypatch)
        self.tmp_path = tmp_path
        self.controller = self.world["controller"]
        self.clock = self.world["clock"]
        self.controller.poll_once()
        self.commit = self.world["repo"].commit({"hosts/web-1.nix": "{ }\n"})
        self.world["repo"].tag("web-v1.1.0")
        composition = self.controller.composition
        # The gate and the candidate's setting have their own tests.
        object.__setattr__(
            composition, "releases",
            (Release("shop", "staging", [Publish("web-1")], module="infra.py"),),
        )  # fmt: skip
        (self.target,) = composition.nix_releases
        self._prebuild()
        self.status: dict[str, Any] = {}
        self.poll()

    def _prebuild(self) -> None:
        """What the candidate's prebuild left in the cache and the state."""
        plan = release_plan(self.target, self.commit, None)
        body = nix.sign_manifest(
            nix.manifest(
                name="web-1", commit=self.commit, tag=None,
                target=self.target.attribute,
                published={"store_path": STORE, "nar_hash": NAR, "nar_size": 7,
                           "system": "x86_64-linux", "closure_size": 4096},
                host="mini", key="cache-1",
            ),
            SECRET,
        )  # fmt: skip
        path = self.world["cache"] / plan["manifest"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body, sort_keys=True))
        signed = nix.sign(SECRET, f"1;{STORE};{NAR};7;".encode())
        (self.world["cache"] / f"{'a' * 32}.narinfo").write_text(
            f"StorePath: {STORE}\nURL: nar/a.nar\nCompression: none\n"
            f"NarHash: {NAR}\nNarSize: 7\nReferences: \nSig: {signed}\n"
        )
        self.controller.state[CANDIDATES] = {
            APP: {"state": "ready", "passed_at": "2026-01-01T00:00:00Z", "releases": {
                "web-1": {"state": "built", "commit": self.commit, "plan": plan,
                          "store_path": STORE, "nar_hash": NAR,
                          "manifest_sha256": manifest_digest(body)},
            }},
        }  # fmt: skip

    def poll(self) -> dict[str, Any]:
        self.clock["now"] += 10
        found: dict[str, Any] = self.controller.poll_once()
        return found

    def host(self) -> NixHost:
        from piceli.infra import Tag

        return NixHost("web-1", server="ssh://root@web-1.example.org",
                       flake=".#web-1", follow=Tag("web-v*"),
                       cache=_cache(self.world))  # fmt: skip

    def worker(self, *, declared: bool = True) -> BuilderServe:
        found, self.seen = _worker(self.world, self.tmp_path)
        found.run_hosts = {"web-1": self.host()} if declared else {}
        found.host_status = lambda _host: self.status
        return found

    def deployed(self) -> None:
        """The host reports that it runs the release with its checks passed."""
        key = nix.pointer_key("web-1", "tag", "web-v1.1.0")
        published = json.loads((self.world["cache"] / key).read_text())["published_at"]
        entry = {"commit": self.commit, "tag": "web-v1.1.0", "store_path": STORE,
                 "published_at": published, "state": "deployed",
                 "checks": [{"name": "http", "passed": True}]}  # fmt: skip
        self.status = {"current": entry, "last_attempt": entry}

    def cli(self, *argv: str) -> tuple[int, dict[str, Any], str]:
        result = CliRunner().invoke(
            app, ["gitops", *argv, "--state-dir", str(self.world["state"])]
        )
        out = result.stdout.strip().splitlines()
        return result.exit_code, json.loads(out[-1]) if out else {}, result.stderr

    def start(self) -> dict[str, Any]:
        _, planned, _ = self.cli("release", "plan", "shop", "--json")
        code, body, text = self.cli("release", "start", "shop", "--approve",
                                    planned["hash"], "--by", "ana")  # fmt: skip
        assert code == 0, text
        return body

    def rewrite(self, change: Any) -> None:
        path = self.world["state"] / "status.json"
        status = json.loads(path.read_text())
        change(status)
        path.write_text(json.dumps(status))


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Shop:
    return Shop(tmp_path, monkeypatch)


def test_a_release_from_the_plan_to_the_history(shop: Shop) -> None:
    before = read_json(shop.world["state"] / "requests.json")
    code, planned, text = shop.cli("release", "plan", "shop", "--json")
    assert code == 0 and planned["state"] == "planned", text
    assert planned["commit"] == APP and STORE in text and "web-v1.1.0" in text
    assert planned["approve_command"] in text
    assert read_json(shop.world["state"] / "requests.json") == before
    code, asked, _ = shop.cli("release", "start", "shop")
    assert (code, asked["state"], asked["hash"]) == (3, "approval-required",
                                                     planned["hash"])  # fmt: skip
    code, wrong, _ = shop.cli("release", "start", "shop", "--approve",
                              "sha256:" + "0" * 64)  # fmt: skip
    assert (code, wrong["reason"]) == (2, "gitops-release-plan-changed")

    started = shop.start()
    assert started["run"].startswith("shop-") and started["run"] in started[
        "wait_command"
    ]  # fmt: skip
    # From here on nobody but the controller and its build host acts.
    run = shop.poll()["release_runs"]["shop"]["run"]
    assert run["id"] == started["run"] and run["phases"][0]["state"] == "publishing"
    assert run["approval"]["by"] == "ana"
    worker = shop.worker()
    assert worker.once()  # the publish: a prebuild's pointer moves
    assert not any("checkout" in item for item in shop.seen)  # nothing was built
    run = shop.poll()["release_runs"]["shop"]["run"]
    assert run["phases"][0]["state"] == "waiting-host"
    shop.deployed()
    assert worker.once()  # the host's report
    run = shop.poll()["release_runs"]["shop"]["run"]
    assert run["state"] == "done", run
    assert run["phases"][0]["report"]["read_by"] == "mini"

    code, waited, text = shop.cli("release", "wait", "shop", "--run", started["run"],
                                  "--json")  # fmt: skip
    assert (code, waited["state"]) == (0, "done"), text
    code, status, text = shop.cli("release", "status", "shop", "--json")
    assert code == 0 and status["run"]["id"] == started["run"]
    assert "publish web-1 web-v1.1.0" in text
    code, history, text = shop.cli("history", "shop", "--json")
    assert code == 0 and history["environments"] == [], text
    (item,) = history["releases"]
    assert item["name"] == "shop" and item["runs"][0]["id"] == started["run"]
    code, shown, text = shop.cli("show", started["run"], "--json")
    assert code == 0 and shown["run"]["kind"] == "release-run", text
    assert "publish web-1" in text


def test_a_start_is_on_the_volume_before_its_request_goes(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = shop.start()
    channel = shop.world["channel"]
    seen: list[Any] = []

    def crash(keys: list[str]) -> None:
        seen.append(read_json(shop.world["state"] / "state.json"))
        raise SystemExit("killed")

    monkeypatch.setattr(channel, "remove_requests", crash)
    with pytest.raises(SystemExit):
        shop.poll()
    queued = [item["key"] for item in seen[0]["release_run_requests"]]
    assert queued == [started["request"]]


def test_wait_ends_on_a_rejection_a_failure_and_a_stop(shop: Shop) -> None:
    started = shop.start()
    shop.world["repo"].commit({"x": "y"})
    shop.world["repo"].tag("web-v1.2.0")  # before the controller took the request
    shop.poll()
    code, body, _ = shop.cli("release", "wait", "shop", "--run", started["run"])
    assert (code, body["reason"]) == (2, "gitops-release-not-ready")

    def set_run(**values: Any) -> None:
        run = {"id": "shop-1", "state": "failed", "candidate": APP, "phases": []}

        def change(status: dict[str, Any]) -> None:
            status["release_runs"]["shop"]["run"] = run | values

        shop.rewrite(change)

    set_run(reason="gitops-release-timed-out")
    code, body, text = shop.cli("release", "wait", "shop", "--json")
    assert (code, body["state"]) == (1, "failed") and "timed-out" in text
    set_run(state="waiting", waiting_for="approval", reason="gitops-release-superseded")
    code, body, _ = shop.cli("release", "wait", "shop", "--json")
    assert (code, body["state"]) == (3, "needs-approval")
    command = "piceli host countersign web-1 web-v1.1.0 --infra infra.py"
    set_run(state="waiting", waiting_for="signature", next=command)
    code, body, text = shop.cli("release", "wait", "shop", "--timeout", "1", "--json")
    assert (code, body["state"]) == (1, "timed-out") and command in text


def test_resume_asks_for_an_approval_only_when_the_plan_changed(shop: Shop) -> None:
    def stopped(**resume: Any) -> None:
        def change(status: dict[str, Any]) -> None:
            left = {"possible": True, "reason": None, "detail": None,
                    "hash": "sha256:" + "2" * 64, "approval_required": False,
                    "plan": {"release": "shop", "candidate": APP, "phases": []}}  # fmt: skip
            status["release_runs"]["shop"]["run"] = {
                "id": "shop-1", "state": "failed", "candidate": APP, "phases": [],
                "resume": left | resume,
            }  # fmt: skip

        shop.rewrite(change)

    code, body, _ = shop.cli("release", "resume", "shop")
    assert (code, body["reason"]) == (2, "gitops-release-not-resumable")
    stopped()
    code, body, _ = shop.cli("release", "resume", "shop")
    assert (code, body["state"], body["run"]) == (0, "requested", "shop-1")
    stopped(approval_required=True)
    code, body, text = shop.cli("release", "resume", "shop")
    assert (code, body["state"]) == (3, "approval-required")
    assert body["approve_command"] in text
    code, body, _ = shop.cli("release", "resume", "shop", "--approve",
                             "sha256:" + "3" * 64)  # fmt: skip
    assert (code, body["reason"]) == (2, "gitops-release-plan-changed")
    code, body, _ = shop.cli("release", "resume", "shop", "--approve",
                             "sha256:" + "2" * 64)  # fmt: skip
    assert (code, body["state"]) == (0, "requested")
    stopped(possible=False, reason="gitops-release-not-resumable", detail="other")
    code, body, _ = shop.cli("release", "resume", "shop")
    assert (code, body["reason"]) == (2, "gitops-release-not-resumable")


@pytest.mark.parametrize("command", ["plan", "start", "status", "wait", "resume"])
def test_an_older_controller_is_named_and_nothing_is_sent(
    shop: Shop, command: str
) -> None:
    def older(status: dict[str, Any]) -> None:
        del status["release_runs"]
        status["controller"]["version"] = "0.131.0"

    shop.rewrite(older)
    code, body, _ = shop.cli("release", command, "shop")
    assert (code, body["reason"]) == (2, "gitops-release-unsupported")
    assert "0.131.0" in body["message"] and "0.133.0" in body["message"]
    assert not read_json(shop.world["state"] / "requests.json")


def test_an_unknown_release_is_named(shop: Shop) -> None:
    code, body, _ = shop.cli("release", "plan", "other")
    assert (code, body["reason"]) == (2, "gitops-release-unknown")
    assert "shop" in body["message"]


def test_a_controller_without_releases_says_nothing_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, monkeypatch)
    status = world["controller"].poll_once()
    assert "release_runs" not in status
    assert "releases" not in world["composition"].to_dict()
    history = world["channel"].read_history() or {}
    assert "release_runs" not in history


# ------------------------------------------------------------- the build host


def test_a_build_host_reads_only_the_hosts_its_own_composition_releases(
    shop: Shop,
) -> None:
    shop.start()
    shop.poll()
    shop.worker().once()
    shop.poll()
    said: list[str] = []
    undeclared = shop.worker(declared=False)
    undeclared.say = said.append
    assert undeclared.pick() is None
    assert any("no Release(...)" in line for line in said)
    assert shop.worker().pick() is not None


def test_a_host_that_waits_for_its_signature_is_reported_as_unsigned(
    shop: Shop,
) -> None:
    shop.start()
    shop.poll()
    worker = shop.worker()
    worker.once()
    shop.poll()
    shop.status = {
        "poll": {"reason": "host-second-signature-missing", "commit": shop.commit,
                 "tag": "web-v1.1.0"},
        "current": {"commit": "0" * 40},
    }  # fmt: skip
    worker.once()
    run = shop.poll()["release_runs"]["shop"]["run"]
    assert (run["state"], run["waiting_for"]) == ("waiting", "signature")
    assert run["next"] == "piceli host countersign web-1 web-v1.1.0 --infra infra.py"


def test_only_released_hosts_are_reported() -> None:
    from piceli.infra import Branch, Source

    hosts = Source("https://git.example.org/hosts.git", name="hosts")
    cache = nix.NixCache(nix.public_key(SECRET), url="file:///var/cache/nix")
    items = [
        NixRelease(
            NixHost(name, server=f"ssh://root@{name}.example.org", flake=f".#{name}",
                    follow=Branch("main"), cache=cache),
            source=hosts, builder="builder-1",
        )
        for name in ("web-1", "worker-1")
    ]  # fmt: skip
    found = report_hosts([*items, Release("shop", "staging", [Publish(items[0])])])
    assert found == {"web-1": items[0].host}


# ------------------------------------------------------------- declaration

RELEASE = """
from piceli import Registry
from piceli.infra import Candidate, Cluster, Controller, Node, Publish, Release

cluster = Cluster(
    "my-cluster", api="https://10.0.0.1:6443", credentials="my-cluster",
    nodes=[Node("node-a", arch="amd64", roles=["builder", "registry"])],
    registry=Registry.in_cluster(on="node-a"),
    controller=Controller(
        on="node-a", candidate=Candidate("main", releases=[web_release])),
)
shop = Release("shop", candidate="main", phases=[Publish(web_release)])
"""


def test_a_module_declares_a_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    promotion_world(tmp_path, monkeypatch)
    module = tmp_path / "hosts_infra.py"
    text = COMPOSITION.replace("auto_approve=True", "auto_approve=False")
    keyed = text.replace("cache=cache)", 'cache=cache, second_key="KEY")', 1).replace(
        "KEY", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43
    )
    for source, second in ((text, False), (keyed, True)):
        module.write_text(source + RELEASE)
        found = load_composition(module)
        (release,) = found.releases
        assert release.module == "hosts_infra.py"
        assert release.phases[0].second_key is second
        body = json.loads(json.dumps(found.to_dict()))
        assert Composition.from_dict(body).releases == (release,)
    module.write_text(COMPOSITION + RELEASE)
    with pytest.raises(CompositionError, match="auto_approve"):
        load_composition(module)
