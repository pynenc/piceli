"""``piceli dev run`` end to end against a local stand-in for the cluster."""

from __future__ import annotations

from pathlib import Path

import pytest

from piceli.dev.client import RunRequest, run
from piceli.dev.model import DevBuilds, DevError, DevProfile
from piceli.dev.pack import SourceRequest
from tests.unit.dev.local_port import LocalPort
from tests.unit.dev.test_pack import commit, git, repo

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64
DEV = DevBuilds(
    node="builder-1",
    image=IMAGE,
    profiles=[DevProfile("sh", tools=["sh"], toolchain=None)],
)


def test_a_ref_runs_and_returns_the_result_with_every_phase(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", {"src/a.txt": "hello\n", "t.sh": "cat src/a.txt"})
    port = LocalPort(tmp_path / "cluster")
    lines: list[str] = []
    result = run(
        port,
        DEV,
        RunRequest(
            SourceRequest("shop", app, "HEAD"), ["sh", "t.sh"], requester="agent-1"
        ),
        log=lines.append,
    )
    assert result["schema"] == "piceli.dev-run.v1"
    assert result["state"] == "passed" and result["exit_code"] == 0
    assert "hello" in lines
    assert {"pack", "queue", "transfer", "sync", "command", "total"} <= set(
        result["durations"]
    )
    assert result["sources"]["shop"]["commit"] == git(app, "rev-parse", "HEAD")
    assert result["requester"] == "agent-1" and result["node"] == "builder-1"
    assert port.deleted == [result["run"]]  # the Job goes on every outcome


def test_a_failing_command_returns_its_code_and_tail(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", {"t.sh": "echo boom; exit 4"})
    result = run(
        LocalPort(tmp_path / "cluster"),
        DEV,
        RunRequest(SourceRequest("shop", app, "HEAD"), ["sh", "t.sh"]),
    )
    assert result["state"] == "failed" and result["exit_code"] == 4
    assert result["reason"] == "dev-command-failed" and "boom" in result["log_tail"]


def test_a_sibling_branch_reuses_the_warm_lineage(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", {"a.txt": "1", "b.txt": "2"})
    port = LocalPort(tmp_path / "cluster")
    first = run(port, DEV, RunRequest(SourceRequest("shop", app, "HEAD"), ["true"]))
    git(app, "checkout", "-q", "-b", "wp-b")
    commit(app, {"b.txt": "changed"})
    second = run(port, DEV, RunRequest(SourceRequest("shop", app, "wp-b"), ["true"]))
    assert second["cache"]["lineage"] == first["cache"]["lineage"]
    assert second["cache"]["warm"] is True
    assert second["sync"] == {"written": 1, "removed": 0, "kept": 1, "removed_dirs": 0}


def test_artifacts_come_back_to_the_client(tmp_path: Path) -> None:
    app = repo(
        tmp_path / "shop",
        {
            "t.sh": "mkdir -p $CARGO_TARGET_DIR/r && echo ok > $CARGO_TARGET_DIR/r/report.json"
        },
    )
    result = run(
        LocalPort(tmp_path / "cluster"),
        DEV,
        RunRequest(
            SourceRequest("shop", app, "HEAD"),
            ["sh", "t.sh"],
            artifacts=["target/r/report.json"],
            artifacts_dir=tmp_path / "artifacts",
        ),
    )
    (local,) = result["artifacts"]
    assert Path(local).read_text() == "ok\n"
    assert Path(local).is_relative_to(tmp_path / "artifacts" / result["run"])


def test_a_run_cancelled_while_queued_reports_it(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", {"a": "x"})
    port = LocalPort(tmp_path / "cluster")
    port.cancel_before_start.add("fixed-run")
    result = run(
        port,
        DEV,
        RunRequest(SourceRequest("shop", app, "HEAD"), ["true"]),
        run_id="fixed-run",
    )
    assert result["state"] == "cancelled" and result["reason"] == "dev-run-cancelled"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"profile": "python"}, "dev-profile-unknown"),
        ({"command": []}, "dev-run-invalid"),
        ({"priority": "urgent"}, "dev-run-invalid"),
        ({"cwd": "../elsewhere"}, "dev-run-invalid"),
    ],
)
def test_refusals_create_nothing(
    tmp_path: Path, change: dict[str, object], code: str
) -> None:
    app = repo(tmp_path / "shop", {"a": "x"})
    port = LocalPort(tmp_path / "cluster")
    request = RunRequest(SourceRequest("shop", app, "HEAD"), ["true"])
    for key, value in change.items():
        setattr(request, key, value)
    with pytest.raises(DevError) as raised:
        run(port, DEV, request)
    assert raised.value.code == code and port.jobs == {}


def test_after_the_first_run_only_a_delta_travels(tmp_path: Path) -> None:
    import base64
    import os

    noise = base64.b64encode(os.urandom(300_000)).decode()  # does not compress away
    app = repo(tmp_path / "shop", {"big.bin": noise, "t.sh": "cat note.txt"})
    (app / "note.txt").write_text("first\n")
    port = LocalPort(tmp_path / "cluster")
    first = run(port, DEV, RunRequest(SourceRequest("shop", app, None), ["sh", "t.sh"]))
    assert first["state"] == "passed" and first["upload"]["mode"] == "delta"
    seeded = first["upload_bytes"]
    (app / "note.txt").write_text("second\n")  # an uncommitted change
    lines: list[str] = []
    second = run(
        port,
        DEV,
        RunRequest(SourceRequest("shop", app, None), ["sh", "t.sh"]),
        log=lines.append,
    )
    assert second["state"] == "passed" and "second" in lines
    assert second["upload_bytes"] < 4_000 < seeded
    assert second["sources"]["shop"]["base"] == second["sources"]["shop"]["commit"]


def test_a_source_that_is_the_tree_being_run_is_skipped_with_a_note(
    tmp_path: Path,
) -> None:
    from piceli.dev.pack import parse_source

    app = repo(tmp_path / "sdk", {"t.sh": "true"})
    result = run(
        LocalPort(tmp_path / "cluster"),
        DEV,
        RunRequest(
            SourceRequest("sdk", app, None),
            ["sh", "t.sh"],
            extras=[parse_source(f"sdk-again={app}")],
        ),
    )
    assert result["state"] == "passed"
    assert result["notes"] == ["--source sdk-again: it is the tree being run; skipped"]


def test_a_client_that_leaves_while_queued_takes_its_job(tmp_path: Path) -> None:
    """0.54.0: any exit before the run starts (a signal's SystemExit) deletes
    the queued Job, so it holds no place in the queue."""

    class Leaving(LocalPort):
        def wait_started(self, run: str, *_args: object, **_kw: object) -> str:
            raise SystemExit(143)

    app = repo(tmp_path / "shop", {"a": "x"})
    port = Leaving(tmp_path / "cluster")
    with pytest.raises(SystemExit):
        run(
            port,
            DEV,
            RunRequest(SourceRequest("shop", app, "HEAD"), ["true"]),
            run_id="left-run",
            suspend=True,
        )
    assert port.deleted == ["left-run"]
    notes = port.jobs["left-run"]["metadata"]["annotations"]
    assert notes["piceli.io/dev-queue-timeout"] == "3600"
    assert notes["piceli.io/dev-client-at"].endswith("Z")


def test_run_env_reaches_the_command_over_the_profiles(tmp_path: Path) -> None:
    """0.64.0: ``--env`` sets a variable for one run (``CARGO_INCREMENTAL=0``)."""
    app = repo(tmp_path / "shop", {"t.sh": 'echo "incremental=$CARGO_INCREMENTAL"'})
    lines: list[str] = []
    result = run(
        LocalPort(tmp_path / "cluster"),
        DEV,
        RunRequest(
            SourceRequest("shop", app, "HEAD"),
            ["sh", "t.sh"],
            env={"CARGO_INCREMENTAL": "0"},
        ),
        log=lines.append,
    )
    assert result["state"] == "passed", result
    assert "incremental=0" in lines


@pytest.mark.parametrize("name", ["CARGO_TARGET_DIR", "HOME", "1BAD"])
def test_run_env_refuses_what_piceli_sets(tmp_path: Path, name: str) -> None:
    app = repo(tmp_path / "shop", {"t.sh": "true"})
    request = RunRequest(SourceRequest("shop", app, "HEAD"), ["true"], env={name: "x"})
    with pytest.raises(DevError) as error:
        run(LocalPort(tmp_path / "cluster"), DEV, request)
    assert error.value.code == "dev-run-invalid"


def test_env_flag_takes_a_value_or_the_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    from piceli.k8s.cli.dev import _run_env

    monkeypatch.setenv("CARGO_INCREMENTAL", "0")
    monkeypatch.delenv("NOT_SET_HERE", raising=False)
    assert _run_env(["CARGO_INCREMENTAL", "RUSTFLAGS=-Dwarnings"]) == {
        "CARGO_INCREMENTAL": "0",
        "RUSTFLAGS": "-Dwarnings",
    }
    with pytest.raises(DevError, match="not set here"):
        _run_env(["NOT_SET_HERE"])


def test_publish_stores_a_passing_runs_output_under_its_key(tmp_path: Path) -> None:
    """0.103.0: the client computes the key over the tracked files under
    --reads before anything ships; the wrapper stores the output."""
    from piceli.dev import outputs
    from piceli.dev.model import BuildHost

    app = repo(
        tmp_path / "shop",
        {
            "web/lib.rs": "pub fn web() {}\n",
            "t.sh": "mkdir -p dist && cp web/lib.rs dist/",
        },
    )
    port = LocalPort(tmp_path / "cluster")
    request = RunRequest(
        SourceRequest("shop", app, None),
        ["sh", "t.sh"],
        publish={"site": "dist"},
        reads=["web/"],
    )
    lines: list[str] = []
    host = BuildHost("builder-1", "docker")
    result = run(port, DEV, request, say=lines.append, host=host)
    assert result["state"] == "passed"
    entries, why = outputs.tree_entries(app, ["web"])
    digest = outputs.reads_digest(entries)
    key = outputs.key("site", digest, ["sh", "t.sh"], "sh")
    assert why is None and len(entries) == 1
    assert result["publish"] == [{"name": "site", "key": key, "reads_digest": digest}]
    assert result["published"][0]["state"] == "published"
    entry = outputs.lookup(tmp_path / "cluster" / "cache" / "outputs", "site", key)
    assert entry is not None
    assert (entry / "out" / "lib.rs").read_text() == "pub fn web() {}\n"
    assert any("publishes site if it passes" in line for line in lines)
    # An untracked file under the reads paths: the run runs, nothing is kept.
    (app / "web" / "new.rs").write_text("// new\n")
    lines.clear()
    again = run(port, DEV, request, say=lines.append, host=host)
    assert again["state"] == "passed"
    assert "untracked" in again["publish"][0]["refused"]
    assert again["published"][0]["state"] == "skipped"
    assert any("will publish nothing (site)" in line for line in lines)


@pytest.mark.parametrize(
    ("change", "docker"),
    [
        ({"publish": {"site": "dist"}}, True),  # no --reads
        ({"reads": ["web"]}, True),  # no --publish
        ({"publish": {"site": "dist"}, "reads": ["web"]}, False),  # the node
        ({"publish": {"Site!": "dist"}, "reads": ["web"]}, True),
        ({"publish": {"site": "../dist"}, "reads": ["web"]}, True),
        ({"publish": {"site": "dist"}, "reads": ["/etc"]}, True),
    ],
)
def test_publish_refusals_create_nothing(
    tmp_path: Path, change: dict[str, object], docker: bool
) -> None:
    from piceli.dev.model import BuildHost

    app = repo(tmp_path / "shop", {"web/lib.rs": "x"})
    port = LocalPort(tmp_path / "cluster")
    request = RunRequest(SourceRequest("shop", app, "HEAD"), ["true"])
    for key, value in change.items():
        setattr(request, key, value)
    host = BuildHost("builder-1", "docker") if docker else None
    with pytest.raises(DevError) as raised:
        run(port, DEV, request, host=host)
    assert raised.value.code == "dev-run-invalid" and port.jobs == {}


def _published_key(app: Path, tmp_path: Path, **request: object) -> tuple[str, dict]:  # type: ignore[type-arg]
    from piceli.dev.model import BuildHost

    port = LocalPort(tmp_path / "cluster")
    result = run(
        port,
        request.pop("dev", DEV),  # type: ignore[arg-type]
        RunRequest(
            SourceRequest("shop", app, None),
            ["sh", "t.sh"],
            publish={"site": "dist"},
            **request,  # type: ignore[arg-type]
        ),
        host=BuildHost("builder-1", "docker"),
    )
    assert result["state"] == "passed", result
    (item,) = result["published"]
    assert item["state"] == "published", item
    return item["key"], result


def test_reads_may_name_a_source_the_run_ships(tmp_path: Path) -> None:
    """0.105.0: ``--reads SOURCE:PATH``; every path is in the key, a bare
    PATH is the root's and the root's own name is the same as bare."""
    from piceli.dev import outputs

    app = repo(
        tmp_path / "shop", {"web/lib.rs": "a", "t.sh": "mkdir -p dist; echo x > dist/i"}
    )
    lib = repo(tmp_path / "lib", {"src/lib.rs": "pub fn lib() {}\n"})
    extras = [SourceRequest("lib", lib, None)]
    key, result = _published_key(app, tmp_path, reads=["web", "lib:src"], extras=extras)
    root_entries, _ = outputs.tree_entries(app, ["web"])
    lib_entries, _ = outputs.tree_entries(lib, ["src"])
    digest = outputs.reads_digest(root_entries + outputs.prefixed(lib_entries, "lib"))
    assert key == outputs.key("site", digest, ["sh", "t.sh"], "sh")
    assert result["publish"][0]["reads_digest"] == digest
    # The root's name in front is the bare path.
    same, _ = _published_key(
        app, tmp_path, reads=["shop:web", "lib:src"], extras=extras
    )
    assert same == key
    # Another file of the other source: another key.
    (lib / "src" / "lib.rs").write_text("changed\n")
    commit(lib, {})
    again, _ = _published_key(app, tmp_path, reads=["web", "lib:src"], extras=extras)
    assert again != key


def test_reads_of_an_unknown_source_are_refused_before_anything_runs(
    tmp_path: Path,
) -> None:
    from piceli.dev.model import BuildHost

    app = repo(tmp_path / "shop", {"web/lib.rs": "a"})
    port = LocalPort(tmp_path / "cluster")
    request = RunRequest(
        SourceRequest("shop", app, None),
        ["true"],
        publish={"site": "dist"},
        reads=["web", "lib:src"],
    )
    with pytest.raises(DevError, match="no source named 'lib'") as raised:
        run(port, DEV, request, host=BuildHost("builder-1", "docker"))
    assert raised.value.code == "dev-reads-source-unknown" and port.jobs == {}


def test_the_runs_env_and_toolchain_version_are_in_the_key(tmp_path: Path) -> None:
    from piceli.dev import outputs

    app = repo(
        tmp_path / "shop",
        {"web/lib.rs": "a", "t.sh": "mkdir -p dist; echo x > dist/i"},
    )
    plain, result = _published_key(app, tmp_path, reads=["web"])
    entries, _ = outputs.tree_entries(app, ["web"])
    digest = outputs.reads_digest(entries)
    # No env, no toolchain: the key of 0.104.0.
    assert plain == outputs.key("site", digest, ["sh", "t.sh"], "sh")
    with_env, _ = _published_key(
        app, tmp_path, reads=["web"], env={"CARGO_INCREMENTAL": "0"}
    )
    assert with_env == outputs.key(
        "site", digest, ["sh", "t.sh"], "sh", {"CARGO_INCREMENTAL": "0"}
    )
    assert with_env != plain
    # The toolchain version, read on the host, when asked for.
    dev = DevBuilds(
        node="builder-1",
        image=IMAGE,
        profiles=[
            DevProfile("sh", tools=["sh"], toolchain=["sh", "-c", "echo rustc-1.91"])
        ],
    )
    asked, result = _published_key(
        app, tmp_path, reads=["web"], key_toolchain=True, dev=dev
    )
    version = outputs.toolchain_digest(b"rustc-1.91\n")
    assert asked == outputs.key("site", digest, ["sh", "t.sh"], "sh", None, version)
    # Not asked for: the key does not move with the toolchain.
    quiet, _ = _published_key(app, tmp_path, reads=["web"], dev=dev)
    assert quiet == plain


def test_an_unreadable_toolchain_is_said_and_left_out_of_the_key(
    tmp_path: Path,
) -> None:
    from piceli.dev import outputs

    app = repo(
        tmp_path / "shop",
        {"web/lib.rs": "a", "t.sh": "mkdir -p dist; echo x > dist/i"},
    )
    lines: list[str] = []
    from piceli.dev.model import BuildHost

    result = run(
        LocalPort(tmp_path / "cluster"),
        DEV,  # its profile declares no toolchain probe
        RunRequest(
            SourceRequest("shop", app, None),
            ["sh", "t.sh"],
            publish={"site": "dist"},
            reads=["web"],
            key_toolchain=True,
        ),
        log=lines.append,
        host=BuildHost("builder-1", "docker"),
    )
    assert any("toolchain version not read" in line for line in lines)
    entries, _ = outputs.tree_entries(app, ["web"])
    expected = outputs.key("site", outputs.reads_digest(entries), ["sh", "t.sh"], "sh")
    assert result["published"][0]["key"] == expected
