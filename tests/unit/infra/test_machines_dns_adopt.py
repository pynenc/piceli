"""``DnsRecord(adopt=)`` and CAA records (0.131.0).

:class:`Zone` stands in for both sides of the registrar: the list its API
answers with and the ``porkbun_dns_record`` resources OpenTofu reads, creates
and changes there (from the rendered configuration, import blocks included).
Nothing is contacted. One test runs a real OpenTofu on its built-in resource,
to check that import blocks plan and apply as the stand-in says.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from piceli.infra import DnsRecord, Hetzner, Infrastructure, Porkbun
from piceli.infra.machines import porkbun
from piceli.infra.machines.model import InfraError
from piceli.infra.machines.plan import (
    CONFIG,
    INVENTORY,
    Workspace,
    apply,
    plan,
    refresh_inventory,
)
from piceli.infra.machines.render import render
from piceli.infra.machines.state import read_record
from piceli.testing.infra import FakeProvider

from .machines_support import PASSPHRASE, hook, tofu_binary, tofu_error
from .test_machines_porkbun import CREDENTIAL

DNS = Porkbun(credentials="porkbun")
VERIFY = "mail-verification=abc123"
OTHER = "search-site-verification=xyz"
SOFT, HARD = "v=spf1 include:_spf.example.net ~all", "v=spf1 -all"
CAA = '0 issue "letsencrypt.org"'


def _txt(value: Any, adopt: Any = False, name: str = "@") -> DnsRecord:
    return DnsRecord("example.com", name, "TXT", value=value, provider=DNS, adopt=adopt)


class Zone:
    """example.com's records, and a ``Tofu`` that manages some of them."""

    version_text = "1.13.1"
    secrets: list[str] = []

    def __init__(self, *records: tuple[str, str, str]) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.state: dict[str, str] = {}
        self.planned: dict[str, dict[str, Any]] = {}
        self.fail_on: str | None = None  # the content whose write fails
        self.before_apply: Any = None
        self.lists = 0
        self._next = 900
        for record in records:
            self.add(*record)

    def add(self, name: str, type_: str, content: str, ttl: int = 600) -> str:
        self._next += 1
        self.records[str(self._next)] = {
            "id": self._next, "domain": "example.com", "subdomain": name,
            "type": type_, "content": content, "ttl": ttl,
        }  # fmt: skip
        return str(self._next)

    def contents(self) -> list[str]:
        return sorted(r["content"] for r in self.records.values())

    def id_of(self, content: str) -> str:
        return next(i for i, r in self.records.items() if r["content"] == content)

    def post(self, url: str, body: bytes, timeout: float) -> tuple[int, bytes]:
        self.lists += 1
        rows = [
            {"id": key, "type": r["type"], "content": r["content"],
             "ttl": str(r["ttl"]),
             "name": ".".join(p for p in (r["subdomain"], r["domain"]) if p)}
            for key, r in self.records.items()
        ]  # fmt: skip
        return 200, json.dumps({"status": "SUCCESS", "records": rows}).encode()

    # ------------------------------------------------------------ OpenTofu
    def run(self, args: Any, *, cwd: Path, env: Any, timeout: float = 0) -> Any:
        from piceli.infra.machines.tofu import TofuResult

        args = list(args)
        if args[0] == "plan":
            out = next(a for a in args if a.startswith("-out="))
            Path(out.removeprefix("-out=")).write_text("plan")
            config = json.loads((cwd / CONFIG).read_text())
            self.planned = self._changes(config, destroy="-destroy" in args)
        elif args[0] == "show" and len(args) == 3:
            changes = [
                {"address": a, "mode": "managed", "type": "porkbun_dns_record",
                 "change": c}
                for a, c in sorted(self.planned.items())
            ]  # fmt: skip
            return TofuResult(0, json.dumps({"resource_changes": changes}), "")
        elif args[0] == "show":
            resources = [
                {"address": a, "mode": "managed", "type": "porkbun_dns_record",
                 "values": self.records[i]}
                for a, i in sorted(self.state.items())
            ]  # fmt: skip
            values = {"values": {"root_module": {"resources": resources}}}
            return TofuResult(0, json.dumps(values), "")
        elif args[0] == "apply":
            if self.before_apply:
                self.before_apply()
            code, lines = self._apply()
            return TofuResult(code, "\n".join(lines), "")
        return TofuResult(0, "", "")

    def _changes(self, config: Any, destroy: bool) -> dict[str, dict[str, Any]]:
        wanted = {
            f"porkbun_dns_record.{name}": dict(body)
            for name, body in config["resource"]["porkbun_dns_record"].items()
        }
        imports = {item["to"]: item["id"] for item in config.get("import") or ()}
        found: dict[str, dict[str, Any]] = {}
        for address, after in wanted.items() if not destroy else ():
            held = self.state.get(address)
            if held is None and address in imports:
                domain, held = imports[address].split(":")
                assert domain == "example.com"
            if held is None:
                found[address] = {"actions": ["create"], "before": None, "after": after}
                continue
            before = dict(self.records[held])
            after = {**after, "id": before["id"]}
            found[address] = {
                "actions": ["no-op"] if before == after else ["update"],
                "before": before, "after": after,
            }  # fmt: skip
            if address not in self.state:
                found[address]["importing"] = {"id": imports[address]}
        for address, held in self.state.items():
            if destroy or address not in wanted:
                found[address] = {"actions": ["delete"], "after": None,
                                  "before": dict(self.records[held])}  # fmt: skip
        return found

    def _apply(self) -> tuple[int, list[str]]:
        lines, code = [], 0
        for address, change in self.planned.items():  # imported before any change
            if "importing" in change:
                self.state[address] = str(change["before"]["id"])
        for address, change in sorted(self.planned.items()):
            (action,) = change["actions"]
            after = change["after"] or {}
            if self.fail_on is not None and after.get("content") == self.fail_on:
                lines += [hook("apply_errored", address, action), tofu_error("refused")]
                code = 1
            elif action == "create":
                self.state[address] = self.add(
                    after["subdomain"], after["type"], after["content"], after["ttl"]
                )
                lines.append(hook("apply_complete", address, "create"))
            elif action == "update":
                self.records[self.state[address]] = dict(after)
                lines.append(hook("apply_complete", address, "update"))
            elif action == "delete":
                del self.records[self.state.pop(address)]
                lines.append(hook("apply_complete", address, "delete"))
        return code, lines


def _workspace(tmp_path: Path, zone: Zone, *records: DnsRecord) -> Workspace:
    infra = Infrastructure("web", records=records, state_dir=tmp_path)
    rendered = render(infra)
    (tmp_path / CONFIG).write_text(rendered.config_text)
    return Workspace(
        infra, tmp_path, zone, rendered, {}, {"porkbun": CREDENTIAL}  # type: ignore[arg-type]
    )  # fmt: skip


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch) -> Zone:
    """The apex holds a verification, an SPF and another service's record."""
    found = Zone(("", "TXT", VERIFY), ("", "TXT", SOFT), ("", "TXT", OTHER))
    monkeypatch.setattr(porkbun, "_post", lambda *a: found.post(*a))
    return found


def _refused(code: str, call: Any) -> InfraError:
    with pytest.raises(InfraError) as caught:
        call()
    assert caught.value.code == code, caught.value
    return caught.value


# ------------------------------------------------------------------ adoption


def test_without_adopt_an_existing_record_is_still_refused(
    tmp_path: Path, zone: Zone
) -> None:
    ws = _workspace(tmp_path, zone, _txt([VERIFY, HARD]))
    error = _refused("infra-dns-record-conflict", lambda: plan(ws))
    assert error.fields["conflicts"][0]["record"]["content"] == VERIFY
    assert "adopt=" in str(error)


def test_adopt_shows_current_and_new_and_owns_them_only_after_the_apply(
    tmp_path: Path, zone: Zone, capsys: pytest.CaptureFixture[str]
) -> None:
    from piceli.k8s.cli import infra as infra_cli

    ws = _workspace(tmp_path, zone, _txt([VERIFY, HARD], adopt={SOFT: HARD}))
    verify, spf = zone.id_of(VERIFY), zone.id_of(SOFT)
    found = plan(ws)
    body = found.to_dict()
    assert body["summary"] == {
        "create": 0, "update": 0, "replace": 0, "delete": 0, "adopt": 2,
    }  # fmt: skip
    assert body["foreign"] == [] and all(c["adopt"] for c in body["changes"])
    shown = {e["id"]: (e["current"], e["new"]) for e in body["adopt"]}
    assert shown == {
        verify: ({"content": VERIFY, "ttl": 600},) * 2,
        spf: ({"content": SOFT, "ttl": 600}, {"content": HARD, "ttl": 600}),
    }
    infra_cli._say_plan(found)
    err = capsys.readouterr().err
    assert f"adopt existing TXT @ in example.com (record {spf}" in err
    assert f"current: {SOFT} (ttl 600)" in err and f"new:     {HARD} (ttl 600)" in err
    assert "new:     unchanged" in err
    # The other service's record: named, not touched.
    (check,) = [c for c in body["checks"] if "warnings" in c]
    assert {w["record"]["content"] for w in check["warnings"]} == {OTHER}
    # A plan owns nothing and leaves the plain configuration behind.
    assert not read_record(tmp_path, INVENTORY).get("created")
    assert "import" not in json.loads((tmp_path / CONFIG).read_text())

    owned_during: list[Any] = []
    zone.before_apply = lambda: owned_during.append(
        read_record(tmp_path, INVENTORY).get("created")
    )
    _, inventory = apply(ws, found.plan_hash)
    assert owned_during == [[]]
    assert inventory["created"] == sorted(ws.rendered.resources)
    assert "adopting" not in inventory
    assert zone.contents() == sorted([VERIFY, HARD, OTHER])
    assert zone.id_of(HARD) == spf  # changed in place, not made again
    # Done: with or without adopt=, nothing is left to plan or to look up.
    lists = zone.lists
    for record in (ws.infra.records[0], _txt([VERIFY, HARD])):
        assert plan(_workspace(tmp_path, zone, record)).changes == ()
    assert zone.lists == lists
    # A destroy deletes what Piceli now owns, and only that.
    doomed = plan(ws, destroy=True)
    apply(ws, doomed.plan_hash, destroy=True)
    assert zone.contents() == [OTHER]


def test_adopt_true_takes_only_records_with_the_declared_value(
    tmp_path: Path, zone: Zone
) -> None:
    ws = _workspace(tmp_path, zone, _txt([VERIFY, "new=1"], adopt=True))
    found = plan(ws)
    assert sorted(c.action for c in found.changes) == ["adopt", "create"]
    apply(ws, found.plan_hash)
    assert zone.contents() == sorted([VERIFY, "new=1", SOFT, OTHER])


@pytest.mark.parametrize("what", ["content", "ttl", "gone"])
def test_a_record_that_changed_since_the_plan_is_refused(
    tmp_path: Path, zone: Zone, what: str
) -> None:
    ws = _workspace(tmp_path, zone, _txt([HARD], adopt={SOFT: HARD}))
    approved = plan(ws).plan_hash
    record = zone.records[zone.id_of(SOFT)]
    if what == "content":
        record["content"] = "v=spf1 include:_spf.example.org ~all"
    elif what == "ttl":
        record["ttl"] = 3600
    else:
        del zone.records[zone.id_of(SOFT)]
    before = zone.contents()
    code = "infra-plan-changed" if what == "ttl" else "infra-dns-adopt-mismatch"
    _refused(code, lambda: apply(ws, approved))
    assert zone.contents() == before and zone.state == {}
    assert not read_record(tmp_path, INVENTORY).get("created")


def test_a_record_that_changes_while_it_is_planned_is_refused(
    tmp_path: Path, zone: Zone, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(tmp_path, zone, _txt([HARD], adopt={SOFT: HARD}))

    def post(*args: Any) -> tuple[int, bytes]:
        answer = zone.post(*args)
        zone.records[zone.id_of(SOFT)]["content"] = "changed"
        return answer

    monkeypatch.setattr(porkbun, "_post", post)
    _refused("infra-dns-adopt-mismatch", lambda: plan(ws))


def test_a_mismatch_lists_what_the_name_holds(tmp_path: Path, zone: Zone) -> None:
    ws = _workspace(tmp_path, zone, _txt([HARD], adopt={"v=spf1 ?all": HARD}))
    error = _refused("infra-dns-adopt-mismatch", lambda: plan(ws))
    assert error.fields["adopt"] == {
        "type": "TXT", "name": "example.com", "content": "v=spf1 ?all",
    }  # fmt: skip
    assert sorted(r["content"] for r in error.fields["records"]) == sorted(
        [VERIFY, SOFT, OTHER]
    )


def test_an_apply_that_stops_half_way_can_be_repeated(
    tmp_path: Path, zone: Zone
) -> None:
    ws = _workspace(tmp_path, zone, _txt([VERIFY, HARD, "new=1"], adopt={SOFT: HARD}))
    zone.fail_on = HARD
    error = _refused("infra-apply-failed", lambda: apply(ws, plan(ws).plan_hash))
    done = {i["address"]: i["action"] for i in error.fields["applied"]}
    assert sorted(done.values()) == ["adopt", "create"]
    (left,) = error.fields["not_applied"]
    assert left["action"] == "adopt" and left["failed"]
    assert zone.contents() == sorted([VERIFY, SOFT, OTHER, "new=1"])
    zone.fail_on = None
    again = plan(ws)
    assert [c.action for c in again.changes] == ["update"] and again.foreign == ()
    apply(ws, again.plan_hash)
    assert zone.contents() == sorted([VERIFY, HARD, OTHER, "new=1"])
    assert plan(ws).changes == ()


@pytest.mark.parametrize("finished", [False, True])
def test_an_apply_that_was_killed_can_be_repeated(
    tmp_path: Path, zone: Zone, finished: bool
) -> None:
    """Killed after OpenTofu imported the record (or finished), before the
    ledger was written: the next plan still knows the record."""
    ws = _workspace(tmp_path, zone, _txt([HARD], adopt={SOFT: HARD}))
    spf = zone.id_of(SOFT)
    (address,) = ws.rendered.resources

    def killed() -> None:
        zone.state[address] = spf
        if finished:
            zone.records[spf]["content"] = HARD
        raise KeyboardInterrupt

    zone.before_apply = killed
    approved = plan(ws).plan_hash
    with pytest.raises(KeyboardInterrupt):
        apply(ws, approved)
    zone.before_apply = None
    assert not read_record(tmp_path, INVENTORY).get("created")
    again = plan(ws)
    assert again.foreign == ()
    assert [c.action for c in again.changes] == ([] if finished else ["update"])
    _, inventory = apply(ws, again.plan_hash)
    assert inventory["created"] == [address] and zone.id_of(HARD) == spf


def test_a_state_record_with_another_id_stays_foreign(
    tmp_path: Path, zone: Zone
) -> None:
    from piceli.infra.machines.state import write_record

    ws = _workspace(tmp_path, zone, _txt([HARD]))
    (address,) = ws.rendered.resources
    zone.state[address] = zone.id_of(SOFT)
    write_record(tmp_path, INVENTORY, {"adopting": {address: "1"}})
    assert plan(ws).foreign == (address,)
    assert refresh_inventory(ws)["created"] == []


def test_a_record_piceli_owns_is_never_adopted_twice(
    tmp_path: Path, zone: Zone
) -> None:
    """Else one apply would import the record under its new name and delete it
    under the old one."""
    ws = _workspace(tmp_path, zone, _txt([HARD], adopt={SOFT: HARD}))
    apply(ws, plan(ws).plan_hash)
    later = _workspace(tmp_path, zone, _txt(["v=spf1 ?all"], adopt={HARD: "v=spf1 ?all"}))  # fmt: skip
    _refused("infra-dns-adopt-mismatch", lambda: plan(later))


def test_an_address_beside_the_adopted_one_is_a_conflict(
    tmp_path: Path, zone: Zone
) -> None:
    zone.add("www", "A", "192.0.2.10")
    record = DnsRecord("example.com", "www", "A", value="192.0.2.20", provider=DNS,
                       adopt={"192.0.2.10": "192.0.2.20"})  # fmt: skip
    ws = _workspace(tmp_path, zone, record)
    assert [c.action for c in plan(ws).changes] == ["adopt"]
    zone.add("www", "A", "192.0.2.11")
    error = _refused("infra-dns-record-conflict", lambda: plan(ws))
    assert [c["record"]["content"] for c in error.fields["conflicts"]] == ["192.0.2.11"]


def test_adopt_keeps_the_rendered_configuration_and_its_digest() -> None:
    plain, adopting = (
        render(Infrastructure("web", records=[_txt([VERIFY, HARD], adopt=adopt)]))
        for adopt in (False, {SOFT: HARD})
    )
    assert plain.digest == adopting.digest and plain.adopt == {}
    assert sorted(adopting.adopt.values(), key=str) == [None, SOFT]
    assert "adopt" not in _txt(HARD).describe()
    assert _txt(HARD, {SOFT: HARD}).describe()["adopt"] == {SOFT: HARD}


@pytest.mark.parametrize(
    ("adopt", "match"),
    [
        ({}, "True or"),
        ("v=spf1", "True or"),
        ({SOFT: "other"}, "not one of its values"),
        ({SOFT: HARD, "x": HARD}, "twice"),
        ({SOFT: 3}, "text to text"),
        ({VERIFY: HARD}, "also declared"),
    ],
)
def test_adopt_is_checked_when_it_is_declared(adopt: Any, match: str) -> None:
    with pytest.raises(InfraError, match=match):
        _txt([VERIFY, HARD], adopt=adopt)


def test_adopt_is_refused_where_it_is_not_available() -> None:
    with pytest.raises(InfraError, match="not available at hetzner"):
        DnsRecord("example.com", "@", "TXT", value="a", adopt=True,
                  provider=Hetzner(credentials="hcloud", location="fsn1"))  # fmt: skip


# ----------------------------------------------------------------------- CAA


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        (CAA, CAA),
        ("0  ISSUE letsencrypt.org", CAA),
        ('128 issuewild ";"', '128 issuewild ";"'),
        ('0 iodef "mailto:security@example.com"',
         '0 iodef "mailto:security@example.com"'),
        ('0 issue "ca.example.net; validationmethods=dns-01"',
         '0 issue "ca.example.net; validationmethods=dns-01"'),
    ],
)  # fmt: skip
def test_a_caa_record_is_sent_as_flags_tag_and_quoted_value(
    given: str, sent: str
) -> None:
    record = DnsRecord("example.com", "@", "CAA", value=given, provider=DNS)
    config = render(Infrastructure("web", records=[record])).config
    (body,) = config["resource"]["porkbun_dns_record"].values()
    assert body == {"domain": "example.com", "subdomain": "", "type": "CAA",
                    "content": sent, "ttl": 600}  # fmt: skip


@pytest.mark.parametrize(
    "value",
    [
        "letsencrypt.org",
        '1 issue "letsencrypt.org"',
        '0 issued "letsencrypt.org"',
        '0 issue ""',
        '0 issue "https://letsencrypt.org"',
        '0 issue "letsencrypt.org; dns-01"',
        '0 iodef "security@example.com"',
        '0 issue "letsencrypt.org',
    ],
)
def test_a_wrong_caa_value_is_refused(value: str) -> None:
    with pytest.raises(InfraError, match="write it like") as caught:
        DnsRecord("example.com", "@", "CAA", value=value, provider=DNS)
    assert caught.value.code == "infra-invalid"


def test_caa_records_at_one_name_are_a_set(tmp_path: Path, zone: Zone) -> None:
    zone.add("", "CAA", '0 issue "ca.example.net"')
    record = DnsRecord("example.com", "@", "CAA", value=CAA, provider=DNS)
    ws = _workspace(tmp_path, zone, record)
    checks = plan(ws).to_dict()["checks"]
    assert [w["kind"] for w in checks[1]["warnings"]] == ["caa-beside"]
    # The same record, spelled another way: a conflict, or adopted.
    zone.add("", "CAA", "0 issue letsencrypt.org")
    _refused("infra-dns-record-conflict", lambda: plan(ws))
    adopting = DnsRecord("example.com", "@", "CAA", value=CAA, provider=DNS, adopt=True)
    found = plan(_workspace(tmp_path, zone, adopting))
    assert [c.action for c in found.changes] == ["adopt"]


# ------------------------------------------------------------- real OpenTofu


@dataclass(frozen=True)
class AdoptingFake(FakeProvider):
    """``terraform_data`` records, one of which "exists" with id ``901``."""

    supports_dns_adoption = True

    def __hash__(self) -> int:
        return hash("AdoptingFake")

    def record_answer(self, resource: Any) -> str:
        return str(resource.body["input"]["records"][0])

    def find_adoptions(
        self, document: Any, wanted: Any, credential: Any
    ) -> dict[str, dict[str, str]]:
        return {
            item["address"]: {"import_id": "901", "id": "901", "type": "TXT",
                              "zone": "example.com", "name": "@", "content": SOFT}
            for item in document["resource_changes"]
            if item["address"] in wanted and item["change"]["before"] is None
        }  # fmt: skip

    def record_content(self, values: Mapping[str, Any]) -> str | None:
        found = values.get("input")  # an imported terraform_data has none
        return found["records"][0] if found else SOFT


@pytest.mark.tofu
@pytest.mark.timeout(240)
@pytest.mark.skipif(tofu_binary() is None, reason="needs OpenTofu")
def test_a_real_opentofu_adopts_in_one_approved_plan(homes: Path) -> None:
    from piceli.infra.machines import credentials
    from piceli.infra.machines.plan import workspace

    credentials.save_credential("edge-state", "state-key", PASSPHRASE)
    fake = AdoptingFake()

    records = [
        DnsRecord("example.com", "@", "TXT", value=HARD, provider=fake,
                  adopt={SOFT: HARD}),
        DnsRecord("example.com", "www", "TXT", value="new=1", provider=fake),
    ]  # fmt: skip
    infra = Infrastructure("edge", records=records, state_dir=homes / "state")
    with workspace(infra) as ws:
        found = plan(ws)
        assert sorted(c.action for c in found.changes) == ["adopt", "create"]
        _, inventory = apply(ws, found.plan_hash)
        shown = json.loads(ws.run("show", "-json").stdout)
        assert plan(ws).changes == ()
    ids = [r["values"]["id"] for r in shown["values"]["root_module"]["resources"]]
    assert "901" in ids and len(inventory["created"]) == 2
