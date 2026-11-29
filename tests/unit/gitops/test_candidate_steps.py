"""Candidate steps (0.99.0): the declaration, the wanted build, the answers,
the order. Pure functions over a state dict; no Git, no network."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.gitops import GitOpsError
from piceli.gitops.candidate_steps import (
    FAILED,
    KIND,
    PUSH_REJECTED,
    TIMEOUT,
    UNRECORDED,
    Step,
    advance,
    apply_answer,
    apply_failure,
    check_claim,
    check_declared,
    check_steps,
    describe,
    drop,
    failed_step,
    next_step,
    retry,
    secret_variable,
    status,
    steps_done,
    wanted_step,
)
from piceli.gitops.state import REQUEST_KINDS, candidate_step_done_request
from piceli.infra.cluster import ClusterError
from piceli.infra.remote_builds import STATE_KEY as WANTED

NOW = 2_000_000_000.0
C = "c" * 40
H = "1" * 40
P = "2" * 40
Q = "3" * 40
URL = "https://git.example.org/org/hosts.git"
PLAN = [
    {
        "component": "web",
        "source": "oci://registry/web@sha256:" + "a" * 64,
        "target": "oci://ghcr.io/org/web:cccccccccccc",
        "digest": "sha256:" + "a" * 64,
    }
]


def step(name: str = "sign", **fields: Any) -> Step:
    values: dict[str, Any] = {
        "command": ["./sign.sh", "--all"],
        "builder": "builder-1",
        "records": ["config/release-signatures/**"],
        "push": "git-write",
    }
    values.update(fields)
    return Step(name, **values)


def source(records: tuple[str, ...] = ("config/**",)) -> Any:
    return SimpleNamespace(key="hosts", url=URL, records=records)


def refs(head: str = H) -> dict[str, Any]:
    return {"hosts": SimpleNamespace(branches={"main": head})}


def record() -> dict[str, Any]:
    return {"state": "building", "plan": [dict(item) for item in PLAN], "copies": {}}


def poll(
    state: dict[str, Any],
    candidate: dict[str, Any],
    steps: tuple[Step, ...],
    *,
    head: str = H,
    now: float = NOW,
) -> tuple[str, str | None, str | None]:
    return advance(
        state,
        C,
        candidate,
        steps,
        environment="staging",
        sources={"hosts": source()},
        refs=refs(head),
        release_sources=["hosts"],
        release_branch="main",
        now=now,
    )


def claim(entry: dict[str, Any], host: str = "builder-1", at: float = NOW) -> None:
    entry["claimed"] = {"host": host, "at": "2033-05-18T03:33:20Z", "epoch": at}


# ---------------------------------------------------------------- declaration


def test_step_keeps_its_fields_as_tuples() -> None:
    found = step(secrets=["signing-key"], timeout="10m")
    assert found.command == ("./sign.sh", "--all")
    assert found.secrets == ("signing-key",)
    assert found.records == ("config/release-signatures/**",)
    assert found.timeout_seconds == 600
    assert found.source is None and found.branch is None


def test_step_takes_a_source_object_by_its_name() -> None:
    assert step(source=source()).source == "hosts"


@pytest.mark.parametrize(
    "fields",
    [
        {"command": "./sign.sh"},
        {"command": []},
        {"command": [""]},
        {"records": []},
        {"records": ["/abs/**"]},
        {"push": ""},
        {"builder": "Builder 1"},
        {"timeout": "soon"},
        {"timeout": "0s"},
        {"secrets": "signing-key"},
        {"secrets": ["a-b", "a.b"]},
        {"branch": "bad..branch"},
    ],
    ids=[
        "command-text",
        "command-empty",
        "command-blank",
        "records-empty",
        "records-absolute",
        "push-missing",
        "builder-label",
        "timeout-text",
        "timeout-zero",
        "secrets-text",
        "secrets-same-variable",
        "branch-invalid",
    ],
)
def test_step_refuses_a_bad_declaration(fields: dict[str, Any]) -> None:
    with pytest.raises(ClusterError) as caught:
        step(**fields)
    assert caught.value.code == "cluster-invalid"


def test_step_name_is_a_dns_label() -> None:
    with pytest.raises(ClusterError):
        step("Sign Step")


def test_to_dict_writes_optional_fields_only_when_set() -> None:
    plain = step().to_dict()
    assert set(plain) == {"name", "command", "builder", "records", "timeout", "push"}
    full = step(secrets=["signing-key"], source="hosts", branch="release").to_dict()
    assert full["secrets"] == ["signing-key"]
    assert full["source"] == "hosts" and full["branch"] == "release"
    assert Step.from_dict(full) == step(
        secrets=["signing-key"], source="hosts", branch="release"
    )
    assert Step.from_dict(plain) == step()


def test_check_steps_refuses_a_name_twice() -> None:
    assert check_steps([step("a"), step("b")]) == (step("a"), step("b"))
    with pytest.raises(ClusterError):
        check_steps([step("a"), step("a")])
    with pytest.raises(ClusterError):
        check_steps(step("a"))


def test_secret_variable() -> None:
    assert secret_variable("signing-key") == "PICELI_SECRET_SIGNING_KEY"
    assert secret_variable("cosign.key") == "PICELI_SECRET_COSIGN_KEY"


def test_check_declared_needs_a_source_with_records() -> None:
    release = SimpleNamespace(name="web", source=source())
    host = SimpleNamespace(name="builder-1", kind="docker")
    composition = SimpleNamespace(
        sources=(source(),),
        nix_releases=(release,),
        cluster=SimpleNamespace(dev=SimpleNamespace(hosts=(host,))),
    )
    candidate = SimpleNamespace(steps=(step(),), releases=("web",), rehearse=())
    assert check_declared(candidate, composition) is None
    bare = SimpleNamespace(
        sources=(source(records=()),),
        nix_releases=(release,),
        cluster=composition.cluster,
    )
    assert "declares no Source(records=)" in str(check_declared(candidate, bare))
    elsewhere = SimpleNamespace(steps=(step(builder="builder-9"),), releases=("web",))
    assert "no declared build host" in str(check_declared(elsewhere, composition))
    unnamed = SimpleNamespace(steps=(step(),), releases=(), rehearse=())
    assert "names no source" in str(check_declared(unnamed, composition))


# ---------------------------------------------------------------- the entry


def test_wanted_step_names_the_step_not_its_command() -> None:
    entry = wanted_step(
        C,
        record(),
        step(secrets=["signing-key"]),
        head=H,
        url=URL,
        now=NOW,
        attempt=1,
        source="hosts",
        environment="staging",
        branch="main",
        source_records=("config/**",),
    )
    assert re.fullmatch(r"[0-9a-f]{20}", entry["id"])
    assert entry["kind"] == KIND
    assert entry["label"] == f"step-{C[:12]}-sign-1"
    assert entry["candidate"] == C and entry["step"] == "sign"
    assert entry["builder"] == "builder-1"
    assert entry["commits"] == {"hosts": H} and entry["urls"] == {"hosts": URL}
    assert entry["branch"] == "main"
    assert entry["source_records"] == ["config/**"]
    assert entry["candidate_record"] == {
        "schema": "piceli.candidate.v1",
        "commit": C,
        "environment": "staging",
        "copies": [
            {
                "component": "web",
                "target": "oci://ghcr.io/org/web:cccccccccccc",
                "digest": "sha256:" + "a" * 64,
            }
        ],
    }
    assert entry["requested_at"] == "2033-05-18T03:33:20Z"
    text = repr(entry)
    assert "sign.sh" not in text and "signing-key" not in text


def test_a_new_attempt_is_a_new_id() -> None:
    common: dict[str, Any] = {
        "head": H, "url": URL, "now": NOW, "source": "hosts",
        "environment": "staging", "branch": "main",
    }  # fmt: skip
    first = wanted_step(C, record(), step(), attempt=1, **common)
    second = wanted_step(C, record(), step(), attempt=2, **common)
    assert first["id"] != second["id"]


def test_only_the_steps_builder_may_claim() -> None:
    entry = {"kind": KIND, "step": "sign", "builder": "builder-1"}
    check_claim(entry, {"host": "builder-1"})
    with pytest.raises(GitOpsError):
        check_claim(entry, {"host": "builder-2"})
    check_claim({"kind": "nix-publish", "builder": "x"}, {"host": "y"})


# ---------------------------------------------------------------- the answers


def _entry() -> dict[str, Any]:
    entry = wanted_step(
        C, record(), step(), head=H, url=URL, now=NOW, attempt=1,
        source="hosts", environment="staging", branch="main",
    )  # fmt: skip
    claim(entry)
    return entry


def _body(entry: dict[str, Any], **answer: Any) -> dict[str, Any]:
    fields = {"outcome": "passed", "commit": None, "files": [], "seconds": 1.5}
    fields.update(answer)
    return candidate_step_done_request(entry["id"], "builder-1", fields)[1] | (
        {"host": answer["host"]} if "host" in answer else {}
    )


def test_the_request_kind_is_known() -> None:
    assert "candidate-step-done" in REQUEST_KINDS
    key, body = candidate_step_done_request(
        "f" * 20, "builder-1", {"outcome": "passed", "commit": P, "files": ["a"]}
    )
    assert key.startswith("candidate-step-done.")
    assert body["commit"] == P and body["files"] == ["a"]


def test_a_passed_answer_records_the_pushed_commit() -> None:
    entry, candidate = _entry(), record()
    files = ["config/release-signatures/web.sig"]
    found = apply_answer(candidate, entry, _body(entry, commit=P, files=files), now=NOW)
    assert found["state"] == "done"
    assert found["commit"] == P and found["files"] == files
    assert found["build"] == entry["id"] and found["reason"] is None
    assert candidate["steps"]["sign"] is found


def test_a_failed_answer_keeps_reason_and_tail() -> None:
    entry, candidate = _entry(), record()
    found = apply_answer(
        candidate,
        entry,
        _body(
            entry,
            outcome="failed",
            reason=UNRECORDED,
            message="changed path(s) outside the records: README.md",
            log_tail="signing...\ndone",
        ),
        now=NOW,
    )
    assert found["state"] == "failed" and found["reason"] == UNRECORDED
    assert "README.md" in found["detail"]
    assert found["log_tail"].endswith("done")


def test_an_unknown_failure_reason_is_the_generic_one() -> None:
    entry, candidate = _entry(), record()
    found = apply_answer(
        candidate, entry, _body(entry, outcome="failed", reason="made-up"), now=NOW
    )
    assert found["reason"] == FAILED


@pytest.mark.parametrize(
    "answer",
    [
        {"host": "builder-2"},
        {"outcome": "maybe"},
        {"commit": P, "files": []},
        {"commit": None, "files": ["config/a"]},
        {"outcome": "failed", "commit": P, "files": ["config/a"]},
        {"commit": "not-a-commit", "files": ["config/a"]},
    ],
    ids=[
        "not-the-holder",
        "outcome",
        "commit-without-files",
        "files-without-commit",
        "failed-with-commit",
        "bad-commit",
    ],
)
def test_a_malformed_answer_is_refused(answer: dict[str, Any]) -> None:
    entry = _entry()
    body = _body(entry) | answer
    with pytest.raises(GitOpsError) as caught:
        apply_answer(record(), entry, body, now=NOW)
    assert caught.value.code == "gitops-request-invalid"


def test_an_answer_for_another_entry_is_refused() -> None:
    entry = _entry()
    body = _body(entry) | {"id": "0" * 20}
    with pytest.raises(GitOpsError):
        apply_answer(record(), entry, body)


def test_a_build_failed_answer_fails_the_step() -> None:
    entry, candidate = _entry(), record()
    found = apply_failure(
        candidate,
        entry,
        {"host": "builder-1", "reason": "secret signing-key missing", "log_tail": "x"},
        now=NOW,
    )
    assert found["state"] == "failed" and found["reason"] == FAILED
    assert found["detail"] == "secret signing-key missing"


# ---------------------------------------------------------------- the order


def test_steps_run_in_order_and_a_failure_stops_the_rest() -> None:
    steps = (step("a"), step("b"), step("c"))
    candidate: dict[str, Any] = {"steps": {}}
    assert next_step(candidate, steps) == steps[0]
    candidate["steps"]["a"] = {"state": "done"}
    assert next_step(candidate, steps) == steps[1]
    candidate["steps"]["b"] = {"state": "failed", "reason": PUSH_REJECTED}
    assert next_step(candidate, steps) is None
    assert failed_step(candidate, steps) == steps[1]
    assert not steps_done(candidate, steps)
    candidate["steps"]["b"] = {"state": "done"}
    candidate["steps"]["c"] = {"state": "done"}
    assert steps_done(candidate, steps) and next_step(candidate, steps) is None
    assert steps_done({}, ())


def test_advance_asks_for_the_first_step_at_the_head() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    verdict = poll(state, candidate, (step("a"), step("b")))
    assert verdict[0] == "building"
    (entry,) = state[WANTED].values()
    assert entry["step"] == "a" and entry["commits"] == {"hosts": H}
    assert entry["source_records"] == ["config/**"]
    assert candidate["steps"]["a"]["state"] == "waiting"
    assert candidate["steps"]["a"]["build"] == entry["id"]
    # asked again at the next poll, not twice
    poll(state, candidate, (step("a"), step("b")), now=NOW + 60)
    assert list(state[WANTED]) == [entry["id"]]
    assert entry["asked_epoch"] == NOW + 60


def test_advance_follows_a_claim_and_the_next_step_starts_from_the_push() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    steps = (step("a"), step("b"))
    poll(state, candidate, steps)
    (entry,) = state[WANTED].values()
    claim(entry, at=NOW + 30)
    poll(state, candidate, steps, now=NOW + 60)
    assert candidate["steps"]["a"]["state"] == "running"
    body = _body(entry, commit=P, files=["config/release-signatures/a"])
    apply_answer(candidate, entry, body, now=NOW + 90)
    del state[WANTED][entry["id"]]
    # the controller's view still shows H: step b starts from P
    poll(state, candidate, steps, head=H, now=NOW + 120)
    (second,) = state[WANTED].values()
    assert second["step"] == "b" and second["commits"] == {"hosts": P}
    claim(second, at=NOW + 130)
    apply_answer(candidate, second, _body(second), now=NOW + 150)
    del state[WANTED][second["id"]]
    assert poll(state, candidate, steps, head=P, now=NOW + 180) == ("done", None, None)


def test_a_newer_head_than_the_push_is_used_as_it_is() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    candidate["steps"] = {"a": {"state": "done", "commit": P, "base": H}}
    poll(state, candidate, (step("a"), step("b")), head=Q)
    (entry,) = state[WANTED].values()
    assert entry["commits"] == {"hosts": Q}


def test_advance_waits_without_a_head() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    verdict = advance(
        state, C, candidate, (step(),), environment="staging",
        sources={"hosts": source()}, refs={}, release_sources=["hosts"],
        release_branch="main", now=NOW,
    )  # fmt: skip
    assert verdict[0] == "building" and "waiting for the head of main" in str(
        verdict[2]
    )
    assert not state.get(WANTED)


def test_a_build_failed_entry_fails_the_candidate() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    poll(state, candidate, (step(),))
    (entry,) = state[WANTED].values()
    entry["failed"] = {"host": "builder-1", "reason": "no git", "log_tail": ""}
    verdict = poll(state, candidate, (step(),), now=NOW + 60)
    assert verdict == ("failed", FAILED, f"sign: {FAILED}: no git")
    assert not state[WANTED]
    # stays failed, asks nothing, until a request retries it
    assert poll(state, candidate, (step(),), now=NOW + 120)[0] == "failed"
    assert not state[WANTED]
    retry(candidate)
    assert candidate["steps"]["sign"]["state"] == "waiting"
    poll(state, candidate, (step(),), now=NOW + 180)
    (again,) = state[WANTED].values()
    assert again["label"].endswith("-sign-2")


def test_a_running_step_without_an_answer_times_out() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    short = step(timeout="1m")
    poll(state, candidate, (short,))
    (entry,) = state[WANTED].values()
    claim(entry, at=NOW + 10)
    entry["claimed"]["at"] = "2033-05-18T03:33:20Z"
    entry["progress"] = {"epoch": NOW + 2000}
    verdict = poll(state, candidate, (short,), now=NOW + 2000)
    assert verdict[0] == "failed"
    assert candidate["steps"]["sign"]["reason"] == TIMEOUT


def test_drop_forgets_the_wanted_entries() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    poll(state, candidate, (step(),))
    drop(state, candidate)
    assert not state[WANTED]
    assert candidate["steps"]["sign"]["state"] == "waiting"
    assert "build" not in candidate["steps"]["sign"]


def test_a_step_no_longer_declared_is_forgotten() -> None:
    state: dict[str, Any] = {}
    candidate = record()
    poll(state, candidate, (step("old"),))
    poll(state, candidate, (step("new"),), now=NOW + 60)
    assert set(candidate["steps"]) == {"new"}
    assert [item["step"] for item in state[WANTED].values()] == ["new"]


# ---------------------------------------------------------------- status


def test_status_and_describe() -> None:
    candidate = {
        "steps": {
            "a": {"state": "done", "commit": P, "files": ["x", "y"]},
            "b": {"state": "done", "commit": None, "files": []},
            "c": {
                "state": "failed",
                "reason": UNRECORDED,
                "detail": "README.md",
                "log_tail": "one\ntwo",
            },
            "d": {"state": "running"},
        }
    }
    found = status(candidate)
    assert found["c"]["log_tail"] == "one\ntwo" and "log_tail" not in found["a"]
    assert describe(found) == [
        f"step a: done (pushed {P[:12]}, 2 file(s))",
        "step b: done (no change)",
        f"step c: failed: {UNRECORDED} (README.md)",
        "    one",
        "    two",
        "step d: running",
    ]


def test_step_view_names_the_release_sources() -> None:
    from piceli.gitops.candidate_steps import step_view

    composition = SimpleNamespace(
        sources=(source(),),
        nix_releases=(SimpleNamespace(name="web", source=source()),),
    )
    candidate = SimpleNamespace(releases=("web",), rehearse=())
    view = step_view(composition, refs(), candidate)
    assert view.release_sources == ("hosts",)
    assert set(view.sources) == {"hosts"} and view.refs["hosts"].branches
