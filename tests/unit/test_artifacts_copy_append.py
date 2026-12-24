"""0.131.0: ``piceli artifacts copy --append`` adds files while copying.

Two in-process OCI registries, no cluster: the plan names each file's sha256,
the target gets one new manifest per platform and a new index, the base's SBOM
and provenance go with it (its signatures do not), a copy that stopped runs
again, and a copy without files is what it was.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import tarfile
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from piceli.artifacts import copy_append
from piceli.artifacts.cli import build_parser, run_copy_command
from piceli.artifacts.copy_append import (
    DESCRIBES,
    AppendFile,
    image_path,
    pack,
    parse_options,
    unpack,
)
from piceli.artifacts.copy_cluster import job_name, rewrite_for_cluster, run_job
from piceli.artifacts.copy_set import CopyItem, load_set_file
from piceli.artifacts.image_copy import Copier, CopyError, CopyGrant, CopyPlan
from piceli.artifacts.publish import referrers
from piceli.artifacts.registry import (
    RegistryTarget,
    RetryPolicy,
    StreamedOciRegistryClient,
)
from piceli.artifacts.registry_delivery import RegistryDelivery
from tests.oci_registry import (
    OCI_CONFIG,
    OCI_INDEX,
    OCI_LAYER,
    OCI_MANIFEST,
    Fault,
    OciRegistry,
    oci_registry,
    sha,
)

BASE = "shop/api-base"
REPO = "example/api"
PATH = "/opt/shop/release"
SIGNATURE = "application/vnd.dev.sigstore.bundle.v0.3+json"
DIGEST = "sha256:" + "a" * 64


@pytest.fixture
def source() -> Iterator[OciRegistry]:
    with oci_registry() as registry:
        yield registry


@pytest.fixture
def target() -> Iterator[OciRegistry]:
    with oci_registry() as registry:
        yield registry


@pytest.fixture
def release(tmp_path: Path) -> Path:
    path = tmp_path / "release"
    path.write_text("1.4.0\n")
    path.chmod(0o644)
    return path


def _image(registry: OciRegistry, arch: str) -> str:
    """A real one-platform image (gzip layer, ``diff_ids``)."""
    plain = arch.encode() * 512
    layer = gzip.compress(plain, mtime=0)
    config = json.dumps(
        {
            "architecture": arch,
            "os": "linux",
            "config": {"Entrypoint": ["/usr/bin/api"]},
            "rootfs": {"type": "layers", "diff_ids": [sha(plain)]},
        }
    ).encode()
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI_MANIFEST,
            "config": {
                "mediaType": OCI_CONFIG,
                "digest": sha(config),
                "size": len(config),
            },
            "layers": [
                {"mediaType": OCI_LAYER, "digest": sha(layer), "size": len(layer)}
            ],
        }
    ).encode()
    registry.blobs[(BASE, sha(layer))] = layer
    registry.blobs[(BASE, sha(config))] = config
    registry.manifests[(BASE, sha(manifest))] = (manifest, OCI_MANIFEST)
    return sha(manifest)


def _sign(registry: OciRegistry, subject: str) -> str:
    """A cosign-style signature of ``subject``, listed under the fallback tag."""
    body = b'{"signature": 1}'
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI_MANIFEST,
            "artifactType": SIGNATURE,
            "config": {"mediaType": OCI_CONFIG, "digest": sha(b"{}"), "size": 2},
            "layers": [{"mediaType": SIGNATURE, "digest": sha(body), "size": 16}],
            "subject": {"mediaType": OCI_MANIFEST, "digest": subject, "size": 1},
        }
    ).encode()
    registry.blobs[(BASE, sha(body))] = body
    registry.blobs[(BASE, sha(b"{}"))] = b"{}"
    registry.manifests[(BASE, sha(manifest))] = (manifest, OCI_MANIFEST)
    tag = subject.replace(":", "-")
    stored = registry.manifests.get((BASE, tag))
    index = json.loads(stored[0]) if stored else {"schemaVersion": 2, "manifests": []}
    index["manifests"].append(
        {"mediaType": OCI_MANIFEST, "digest": sha(manifest), "size": len(manifest)}
    )
    registry.manifests[(BASE, tag)] = (json.dumps(index).encode(), OCI_INDEX)
    return sha(manifest)


def _built(registry: OciRegistry) -> tuple[str, dict[str, str], dict[str, str]]:
    """An index over two platforms with provenance, SBOM and a signature."""
    children = {f"linux/{arch}": _image(registry, arch) for arch in ("amd64", "arm64")}
    delivery = RegistryDelivery()
    repository = RegistryTarget.parse(f"oci://{registry.host}/{BASE}")
    index = delivery.push_index(repository, children)
    attached = {
        "provenance": delivery.attach_referrer(
            repository, children["linux/arm64"], b'{"provenance": 1}'
        )["digest"],
        "sbom": delivery.attach_referrer(
            repository, index, b'{"spdx": 1}', kind="sbom", title="api.sbom.json"
        )["digest"],
        "signature": _sign(registry, index),
    }
    return index, children, attached


def _run(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, Any, str]:
    code = run_copy_command(build_parser().parse_args(["copy", *arguments]))
    out, err = capsys.readouterr()
    return code, json.loads(out), err


def _document(registry: OciRegistry, digest: str) -> dict[str, Any]:
    return dict(json.loads(registry.manifests[(REPO, digest)][0]))


def _referrers(registry: OciRegistry, subject: str) -> list[dict[str, Any]]:
    client = StreamedOciRegistryClient(
        RegistryTarget.parse(f"oci://{registry.host}/{REPO}").endpoint()
    )
    return referrers(client, REPO, subject)


def _copy(
    source: OciRegistry, target: OciRegistry, digest: str, files: Any, **options: Any
) -> dict[str, Any]:
    plan = CopyPlan.parse(
        f"oci://{source.host}/{BASE}@{digest}",
        f"oci://{target.host}/{REPO}:1.4.0",
        append=files,
        **options,
    )
    return Copier().copy(plan, CopyGrant(plan.digest, 4e9))


# ------------------------------------------------------------------- the copy
def test_a_copy_adds_the_files_to_every_platform(
    source: OciRegistry,
    target: OciRegistry,
    release: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    index, children, attached = _built(source)
    common = [
        "--from", f"oci://{source.host}/{BASE}@{index}",
        "--to", f"oci://{target.host}/{REPO}:1.4.0",
        "--append", f"{PATH}={release}",
    ]  # fmt: skip
    before = list(source.requests)
    code, plan, err = _run(capsys, *common)
    assert code == 3 and source.requests == before and target.requests == []
    content = sha(b"1.4.0\n")
    assert plan["append"] == [
        {"path": PATH, "sha256": content, "size": 6, "mode": "0644"}
    ]
    assert str(release) not in json.dumps(plan) + err  # never the local path
    assert PATH in err and "signatures of the base do not cover it" in err

    code, receipt, err = _run(capsys, *common, "--approve", plan["plan_hash"])
    assert code == 0, receipt
    assert receipt["source"]["digest"] == index != receipt["digest"]
    assert receipt["derived_from"] == {
        "image": f"{source.host}/{BASE}",
        "digest": index,
    }
    assert receipt["files"] == {PATH: content}
    assert receipt["pull_ref"].endswith(f"{REPO}@{receipt['digest']}")
    # The tag names a new index, with one new manifest per platform.
    body, media = target.manifests[(REPO, "1.4.0")]
    assert sha(body) == receipt["digest"] and media == OCI_INDEX
    assert set(receipt["platforms"]) == set(children)
    layer = receipt["layer"]["digest"]
    for platform, digest in receipt["platforms"].items():
        old = json.loads(source.manifests[(BASE, children[platform])][0])
        new = _document(target, digest)
        assert new["layers"][:-1] == old["layers"]
        assert new["layers"][-1]["digest"] == layer
        config = json.loads(target.blobs[(REPO, new["config"]["digest"])])
        assert config["rootfs"]["diff_ids"][-1] == receipt["layer"]["diff_id"]
        assert config["config"]["Entrypoint"] == ["/usr/bin/api"]
    with tarfile.open(
        fileobj=io.BytesIO(gzip.decompress(target.blobs[(REPO, layer)]))
    ) as archive:
        member = archive.getmember(PATH[1:])
        assert (member.mode, member.uid, member.mtime) == (0o644, 0, 0)
        found = archive.extractfile(member)
        assert found is not None and found.read() == b"1.4.0\n"

    # The base's documents describe the base; its signature stays behind.
    assert [item["digest"] for item in receipt["not_carried"]] == [
        attached["signature"]
    ]
    assert receipt["not_carried"][0]["subject"] == index
    assert "1 signature(s)" in err
    by_origin = {item.get("copied_from"): item for item in receipt["referrers"]}
    assert set(by_origin) == {attached["sbom"], attached["provenance"], None}
    sbom = by_origin[attached["sbom"]]
    assert sbom["subject"] == receipt["digest"] and sbom["describes"] == index
    document = _document(target, sbom["digest"])
    assert document["annotations"][DESCRIBES] == index
    assert target.blobs[(REPO, document["layers"][0]["digest"])] == b'{"spdx": 1}'
    provenance = by_origin[attached["provenance"]]
    assert provenance["subject"] == receipt["platforms"]["linux/arm64"]
    # The statement of the added layer.
    own = _document(target, by_origin[None]["digest"])
    statement = json.loads(target.blobs[(REPO, own["layers"][0]["digest"])])
    assert statement["subject"][0]["digest"]["sha256"] == receipt["digest"][7:]
    definition = statement["predicate"]["buildDefinition"]
    assert definition["buildType"] == "https://piceli.dev/derived-image/v1"
    assert definition["externalParameters"]["derived_from"]["digest"] == index
    assert definition["externalParameters"]["files"] == {PATH: content}
    assert definition["internalParameters"]["layer"] == layer
    assert source.host not in json.dumps(statement)
    listed = {item["digest"] for item in _referrers(target, receipt["digest"])}
    assert listed == {sbom["digest"], by_origin[None]["digest"]}

    # Again: the same digest, nothing sent.
    code, again, _ = _run(capsys, *common, "--approve", plan["plan_hash"])
    assert code == 0 and again["result"] == "already-present"
    assert again["digest"] == receipt["digest"] and again["blobs"]["uploaded"] == 0
    assert {i["digest"] for i in again["referrers"]} == {
        i["digest"] for i in receipt["referrers"]
    }


def test_one_registry_mounts_the_base_layers(
    source: OciRegistry, release: Path
) -> None:
    digest = _image(source, "arm64")
    receipt = _copy(source, source, digest, parse_options([f"{PATH}={release}"]))
    assert receipt["state"] == "copied", receipt
    assert receipt["platforms"] == {"linux/arm64": receipt["digest"]}
    assert receipt["blobs"]["mounted"] == 1 and receipt["blobs"]["mounted_bytes"] > 0
    layer = json.loads(source.manifests[(BASE, digest)][0])["layers"][0]["digest"]
    assert not [p for m, p in source.requests if m == "GET" and layer in p]


def test_no_referrers_attaches_nothing(
    source: OciRegistry, target: OciRegistry, release: Path
) -> None:
    index, _, _ = _built(source)
    files = parse_options([f"{PATH}={release}"])
    receipt = _copy(source, target, index, files, referrers=False)
    assert receipt["state"] == "copied" and receipt["referrers"] == []
    assert _referrers(target, receipt["digest"]) == []


def test_a_tag_that_names_another_image_is_refused_before_any_push(
    source: OciRegistry, target: OciRegistry, release: Path
) -> None:
    index, _, _ = _built(source)
    _, body = target.add_image(REPO, arch="amd64")
    target.manifests[(REPO, "1.4.0")] = (body, OCI_MANIFEST)
    files = parse_options([f"{PATH}={release}"])
    receipt = _copy(source, target, index, files)
    assert receipt["reason"] == "copy-tag-exists" and target.mutations() == []
    receipt = _copy(source, target, index, files, move_tag=True)
    assert receipt["state"] == "copied" and receipt["previous"] == sha(body)


def test_a_base_that_takes_no_layer_is_refused_before_any_push(
    source: OciRegistry, target: OciRegistry, release: Path
) -> None:
    files = parse_options([f"{PATH}={release}"])
    digest, _ = source.add_image(BASE)  # its config names no diff_ids
    receipt = _copy(source, target, digest, files)
    assert receipt["reason"] == "derived-base-invalid" and receipt["message"]
    # An index entry with no platform would be lost without a word.
    child = _image(source, "amd64")
    entry = {"mediaType": OCI_MANIFEST, "digest": child, "size": 1}
    platform = {"os": "linux", "architecture": "amd64"}
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI_INDEX,
            "manifests": [{**entry, "platform": platform}, {**entry, "digest": digest}],
        }
    ).encode()
    source.manifests[(BASE, sha(index))] = (index, OCI_INDEX)
    receipt = _copy(source, target, sha(index), files)
    assert receipt["reason"] == "derived-base-invalid"
    assert target.mutations() == []
    # A base that is not there is the registry's answer, as for a plain copy.
    receipt = _copy(source, target, DIGEST, files)
    assert receipt["reason"] == "manifest-not-found"


# ------------------------------------------------------------ stop and resume
def test_a_stopped_copy_continues_with_the_same_ledger(
    source: OciRegistry,
    target: OciRegistry,
    release: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    index, _, _ = _built(source)
    arguments = [
        "--from", f"oci://{source.host}/{BASE}@{index}",
        "--to", f"oci://{target.host}/{REPO}:1.4.0",
        "--append", f"{PATH}={release}",
        "--ledger", "release", "--ledger-dir", str(tmp_path / "ledgers"),
    ]  # fmt: skip
    _, plan, _ = _run(capsys, *arguments)
    arguments += ["--approve", plan["plan_hash"]]
    # The registry refuses the index after the platforms' manifests went in.
    target.faults.append(
        Fault("PUT", "/manifests/", action="status", status=403, skip=2, times=1)
    )
    code, stopped, _ = _run(capsys, *arguments)
    assert code == 1 and (REPO, "1.4.0") not in target.manifests
    code, receipt, _ = _run(capsys, *arguments)
    assert code == 0 and receipt["state"] == "copied"
    # Two base layers, two configs and the added layer were there already (and
    # the empty config the SBOM and the provenance share).
    assert receipt["blobs"]["skipped"] == 6
    layer = receipt["layer"]["digest"]
    assert receipt["digest"] == stopped["digest"]
    assert layer == stopped["layer"]["digest"]
    # Done: the ledger answers, with what was added.
    seen = len(target.requests)
    code, resumed, _ = _run(capsys, *arguments)
    assert code == 0 and resumed["from_ledger"] is True
    assert resumed["digest"] == receipt["digest"] and len(target.requests) == seen
    assert resumed["files"] == receipt["files"]
    assert resumed["derived_from"] == receipt["derived_from"]
    # Another file under the same ledger is another copy, not a done one.
    release.write_text("1.4.1\n")
    code, refused, _ = _run(capsys, *arguments)
    assert code == 2 and refused["reason"] == "copy-not-approved"
    _, plan, _ = _run(capsys, *arguments[:-2])
    code, other, _ = _run(capsys, *arguments[:-1], plan["plan_hash"], "--move-tag")
    assert code == 2  # --move-tag is part of the plan
    code, other, _ = _run(capsys, *arguments[:-1], plan["plan_hash"])
    assert code == 1 and other["reason"] == "copy-tag-exists"


def test_a_dropped_read_of_the_base_is_tried_again(
    source: OciRegistry,
    target: OciRegistry,
    release: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A registry failure keeps its own reason, so the whole copy is retried."""
    digest = _image(source, "arm64")
    arguments = [
        "--from", f"oci://{source.host}/{BASE}@{digest}",
        "--to", f"oci://{target.host}/{REPO}:1", "--append", f"{PATH}={release}",
    ]  # fmt: skip
    _, plan, _ = _run(capsys, *arguments)
    source.faults.append(Fault("GET", "/manifests/", action="status", times=6))
    code = run_copy_command(
        build_parser().parse_args(["copy", *arguments, "--approve", plan["plan_hash"]]),
        client_factory=partial(StreamedOciRegistryClient, retry=RetryPolicy(base=0.0)),
        sleep=lambda _seconds: None,
    )
    receipt = json.loads(capsys.readouterr().out)
    assert code == 0 and receipt["state"] == "copied"
    # Five tries of one request, then the whole copy again.
    assert [item["reason"] for item in receipt["copy_retries"]] == ["registry-error"]


# ------------------------------------------------------------------ the files
def test_a_file_that_changed_since_the_plan_is_refused(
    source: OciRegistry,
    target: OciRegistry,
    release: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    digest = _image(source, "arm64")
    arguments = [
        "--from", f"oci://{source.host}/{BASE}@{digest}",
        "--to", f"oci://{target.host}/{REPO}:1", "--append", f"{PATH}={release}",
    ]  # fmt: skip
    _, plan, _ = _run(capsys, *arguments)
    release.write_text("9.9.9\n")
    code, refused, _ = _run(capsys, *arguments, "--approve", plan["plan_hash"])
    assert code == 2 and refused["reason"] == "copy-not-approved"
    # A new mode is a change too.
    release.write_text("1.4.0\n")
    release.chmod(0o755)
    code, refused, _ = _run(capsys, *arguments, "--approve", plan["plan_hash"])
    assert code == 2 and refused["reason"] == "copy-not-approved"
    # Changed after the approval was checked: refused when it is read.
    files = parse_options([f"{PATH}={release}"])
    release.write_text("9.9.9\n")
    receipt = _copy(source, target, digest, files)
    assert receipt["reason"] == "copy-append-changed"
    assert target.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "opt/release", "/", "/opt/../etc/passwd", "/opt/./x", "/opt//x", "/opt/x/",
        "//opt/x", "/opt/.wh.x", "/opt/.wh..wh..opq", "/bin/x", "/lib/x", "/tmp/x",
        "/root/x", "/var/run/x", "/opt/a\nb", "/opt/a\\b", "", "/" + "x" * 255,
    ],
)  # fmt: skip
def test_an_unsafe_image_path_is_refused(path: str) -> None:
    with pytest.raises(CopyError) as refused:
        image_path(path)
    assert refused.value.code == "copy-append-invalid"


def test_only_a_whole_folder_name_is_reserved() -> None:
    assert image_path("/usr/bin/x") and image_path("/library/x")


def test_the_local_file_must_be_a_small_regular_file(
    tmp_path: Path, release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.mkfifo(tmp_path / "pipe")  # must not hang
    for local in (tmp_path, tmp_path / "missing", tmp_path / "pipe"):
        with pytest.raises(CopyError) as refused:
            parse_options([f"/opt/x={local}"])
        assert refused.value.code == "copy-append-invalid"
        assert str(tmp_path) not in str(refused.value)
    for bad in (
        ["/opt/x"],
        ["/opt/x="],
        [f"/opt/x={release}", f"/opt/x={release}"],
        [f"/opt/x={release}", f"/opt/x/y={release}"],
        [f"/opt/{number}={release}" for number in range(copy_append.MAX_FILES + 1)],
    ):
        with pytest.raises(CopyError) as refused:
            parse_options(bad)
        assert refused.value.code == "copy-append-invalid"
    monkeypatch.setattr(copy_append, "MAX_DERIVED_BYTES", 5)
    with pytest.raises(CopyError) as refused:
        parse_options([f"/opt/x={release}"])
    assert refused.value.code == "copy-append-too-large"


def test_a_set_names_the_files_of_each_copy(
    tmp_path: Path, release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "images.toml"
    path.write_text(
        f"""
        [[copy]]
        from = "oci://registry.example.org/shop/api-base@{DIGEST}"
        to = "oci://registry.example.org/shop/api:1.4.0"
        append = {{ "{PATH}" = "release" }}
        [[copy]]
        from = "oci://registry.example.org/shop/web@{DIGEST}"
        to = "oci://ghcr.io/example/web:1.4.0"
        """
    )
    first, second = load_set_file(path)
    assert first.append == (AppendFile(PATH, sha(b"1.4.0\n"), 6),)
    assert second.append == ()
    code, plan, _ = _run(capsys, "--set", str(path))
    assert code == 3
    assert ["append" in item for item in plan["items"]] == [True, False]
    release.write_text("1.4.1\n")
    code, other, _ = _run(capsys, "--set", str(path))
    assert other["plan_hash"] != plan["plan_hash"]
    code, refused, _ = _run(capsys, "--set", str(path), "--append", f"/opt/x={release}")
    assert code == 2 and refused["reason"] == "copy-append-invalid"


# ------------------------------------------------------------- the cluster Job
def test_a_job_gets_the_files_and_checks_them(
    source: OciRegistry, target: OciRegistry, release: Path, tmp_path: Path
) -> None:
    digest = _image(source, "arm64")
    item = CopyItem(
        f"oci://{source.host}/{BASE}@{digest}",
        f"oci://{target.host}/{REPO}:1.4.0",
        append=parse_options([f"{PATH}={release}"]),
    )
    sent = rewrite_for_cluster(item, "piceli-system")
    assert sent.append == item.append
    mounted = {
        "revision": "piceli.copy-job-set.v1",
        "items": [json.loads(json.dumps(item.to_dict()))],
        "options": {"referrers": True},
        "files": pack(item.append),
    }
    assert str(release) not in json.dumps(mounted)
    release.unlink()  # the Job has no such file
    (tmp_path / "set.json").write_text(json.dumps(mounted))
    options: dict[str, Any] = {"ledger": "r", "attempts": 1, "environ": {}}
    report = run_job(tmp_path, emit=lambda _line: None, **options)
    assert report.ok and report.items[0].key == item.key
    assert report.items[0].receipt is not None
    assert report.items[0].receipt["files"] == {PATH: sha(b"1.4.0\n")}
    # Bytes that are not the approved ones, or none at all, are refused.
    for files in ({sha(b"1.4.0\n"): "eA=="}, {}, None):
        (tmp_path / "set.json").write_text(json.dumps({**mounted, "files": files}))
        with pytest.raises(CopyError) as refused:
            run_job(tmp_path, emit=lambda _line: None, **options)
        assert refused.value.code == "copy-append-changed"


def test_files_too_large_for_the_job_are_refused_with_the_plan(
    release: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    release.write_bytes(b"x" * (copy_append.MAX_CLUSTER_BYTES + 1))
    arguments = [
        "--from", f"oci://127.0.0.1:5000/{BASE}@{DIGEST}",
        "--to", f"oci://127.0.0.1:5000/{REPO}:1", "--append", f"{PATH}={release}",
    ]  # fmt: skip
    code, refused, _ = _run(capsys, *arguments, "--in-cluster")
    assert code == 2 and refused["reason"] == "copy-append-too-large"
    code, _, _ = _run(capsys, *arguments)
    assert code == 3  # not in the cluster: within the limit


def test_a_changed_file_is_another_job_and_another_ledger_entry(
    release: Path,
) -> None:
    def item() -> CopyItem:
        return CopyItem("a", "b", append=parse_options([f"{PATH}={release}"]))

    first = item()
    release.write_text("1.4.1\n")
    assert first.key != item().key
    assert job_name("release", [first]) != job_name("release", [item()])
    assert unpack((), None) == ()


# ------------------------------------------------------------- without --append
def test_a_copy_without_files_is_what_it_was(
    source: OciRegistry, target: OciRegistry
) -> None:
    plan = CopyPlan.parse(
        f"oci://registry.example/{BASE}@{DIGEST}", f"oci://ghcr.io/{REPO}:1.4.0"
    )
    # Written with 0.130.0.
    assert (
        plan.digest
        == "sha256:9bb7432adeaa08cf136288a25265eb3dd915d60102acc8226132442283e2c788"
    )
    item = CopyItem(f"oci://registry.example/{BASE}@{DIGEST}", "oci://ghcr.io/x:1")
    assert item.key == "3baa19a04cdca685d591"
    assert set(item.to_dict()) == {"source", "target"}
    index, _, attached = _built(source)
    receipt = _copy(source, target, index, ())
    assert receipt["digest"] == index
    assert not {"derived_from", "files", "layer", "not_carried"} & set(receipt)
    assert set(receipt["blobs"]) == {
        "uploaded", "skipped", "uploaded_bytes", "skipped_bytes",
    }  # fmt: skip
    assert {i["digest"] for i in receipt["referrers"]} == set(attached.values())
