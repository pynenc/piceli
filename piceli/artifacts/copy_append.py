"""Add files to an image while copying it (0.131.0).

``piceli artifacts copy --append <image path>=<local file>`` copies an image
and adds the files as one layer on top, so a release can put its number in
an image that was already built and tested. The result is a **derived image**
(:mod:`piceli.artifacts.derived_image` makes it) with its own digest:

* **The plan** names each file's image path, sha256, size and mode, never the
  local path. A file that changes after the plan changes the plan digest, so
  the approval no longer matches; one that changes during the run is refused
  (``copy-append-changed``): the bytes are read once and hashed.
* **Nothing is sent before the checks.** The derived digest is computed first
  (it depends only on the base and the files), the tag is compared with it,
  and the base is scanned.
* **The image**: one new manifest per platform and a new index. Base blobs
  are mounted when both repositories are on one registry, else streamed.
* **The referrers**: the SBOM and provenance documents of the base are attached
  to the matching new manifest, unchanged, with the annotation
  :data:`DESCRIBES` naming the base digest they describe. A provenance
  statement for the added layer names the base, the files and the layer.
  A signature covers the base digest only, so it is never attached to the new
  image: the receipt lists it in ``not_carried``.
* **A copy that stopped** runs again: every step is content-addressed and the
  statement holds no time, so a rerun gives the same digests.

Importing this module runs nothing.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import stat
import tempfile
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from piceli.artifacts.derived_image import (
    MAX_DERIVED_BYTES,
    Derived,
    DerivedFile,
    append,
    write_layer_of,
)
from piceli.artifacts.image_copy import (
    MAX_REFERRERS,
    CopyError,
    _children,
)
from piceli.artifacts.image_manifest import INDEX_TYPES, MANIFEST_TYPES
from piceli.artifacts.mirror import MirrorError, _Copy, _descriptor, _sha
from piceli.artifacts.multi_platform import IndexEntry
from piceli.artifacts.oci_layers import BlobStore, Descriptor, LayerError
from piceli.artifacts.plan import canonical, digest, relative, validate_digest
from piceli.artifacts.publish import _extend_fallback, attach, referrers
from piceli.artifacts.scan import scan_registry

if TYPE_CHECKING:
    from piceli.artifacts.image_copy import Copier, CopyPlan

#: Most files one copy adds.
MAX_FILES = 64
MAX_PATH = 255
#: Most bytes (together) a cluster Job takes: they travel in the ConfigMap that
#: holds the set, and a ConfigMap holds 1 MiB with the ledger.
MAX_CLUSTER_BYTES = 512 * 1024
#: The digest a carried SBOM or provenance document describes (the base).
DESCRIBES = "dev.piceli.describes"
#: Referrers that are documents about an image. Anything else (a signature, a
#: signed attestation) covers one digest and is not carried to another.
CARRIED_TYPES = frozenset(
    {
        "application/spdx+json",
        "application/vnd.cyclonedx+json",
        "application/vnd.in-toto+json",
    }
)
#: Folders a layer must not touch. The layer holds each parent folder as a
#: plain ``0755`` root folder: over ``/bin`` or ``/lib``, a link to ``/usr`` in
#: most distributions, that would hide every program or library in it; over
#: ``/tmp`` or ``/root`` it would change who may use it. The rest is not kept.
RESERVED = (
    "bin", "sbin", "lib", "lib32", "lib64", "libx32", "tmp", "root", "run",
    "proc", "sys", "dev", "var/run", "var/lock", "var/tmp",
)  # fmt: skip
_MODES = {"0644": False, "0755": True}


def _invalid(message: str) -> CopyError:
    return CopyError("copy-append-invalid", message)


def image_path(value: Any) -> str:
    """``value`` when a file may be added there: absolute, normal (no ``..``,
    ``.``, ``//`` or final ``/``), not a whiteout and not in :data:`RESERVED`.

    :raises CopyError: ``copy-append-invalid``.
    """
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > MAX_PATH
        or not value.isprintable()
    ):
        raise _invalid(
            f"an image path starts with / and has at most {MAX_PATH} characters"
        )
    inner = value[1:]
    try:
        relative(inner)
    except ValueError:
        raise _invalid(
            f"{value}: an image path has no '..', '.', '//' or final '/'"
        ) from None
    if any(part.startswith(".wh.") for part in PurePosixPath(inner).parts):
        raise _invalid(f"{value}: a .wh. name would delete a file of the image")
    for reserved in RESERVED:
        if inner == reserved or inner.startswith(reserved + "/"):
            raise _invalid(
                f"{value}: /{reserved} is a link or a special folder in most "
                "images; use another folder, for example /opt or /usr/local"
            )
    return value


@dataclass(frozen=True)
class AppendFile:
    """One file to add: where it goes, and what it held when it was planned.

    ``source`` (a local file) or ``data`` (what a cluster Job was sent) is
    where the bytes come from; neither is part of the plan."""

    path: str
    sha256: str
    size: int
    executable: bool = False
    source: Path | None = field(default=None, repr=False, compare=False)
    data: bytes | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        image_path(self.path)
        try:
            validate_digest(self.sha256)
        except ValueError:
            raise _invalid("invalid sha256 of an added file") from None
        if isinstance(self.size, bool) or not isinstance(self.size, int):
            raise _invalid("invalid size of an added file")

    @classmethod
    def local(cls, path: str, source: Path) -> AppendFile:
        """The file ``source`` as it is now, to add at ``path``.

        :raises CopyError: ``copy-append-invalid``, ``copy-append-too-large``.
        """
        image_path(path)
        data, executable = _read(source, path)
        return cls(path, digest(data), len(data), executable, source)

    def read(self) -> DerivedFile:
        """The bytes, when they are still the planned ones.

        :raises CopyError: ``copy-append-changed``.
        """
        data, executable = self.data, self.executable
        if data is None:
            if self.source is None:
                raise CopyError(
                    "copy-append-changed", f"{self.path}: its bytes are missing"
                )
            data, executable = _read(self.source, self.path)
        if digest(data) != self.sha256 or executable != self.executable:
            raise CopyError(
                "copy-append-changed", f"{self.path}: the file changed since the plan"
            )
        return DerivedFile(self.path, data, executable)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "mode": "0755" if self.executable else "0644",
        }

    @classmethod
    def from_dict(cls, value: Any) -> AppendFile:
        if (
            not isinstance(value, Mapping)
            or set(value) != {"path", "sha256", "size", "mode"}
            or value["mode"] not in _MODES
        ):
            raise _invalid("invalid added file")
        return cls(value["path"], value["sha256"], value["size"], _MODES[value["mode"]])


def _read(source: Path, path: str) -> tuple[bytes, bool]:
    """The bytes of a regular file and whether it is executable."""
    try:
        # O_NONBLOCK: a named pipe is refused below, not waited for.
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise _invalid(f"{path}: the local file is not a regular file")
            data = stream.read(MAX_DERIVED_BYTES + 1)
    except OSError:
        raise _invalid(f"{path}: the local file cannot be read") from None
    if len(data) > MAX_DERIVED_BYTES:
        raise _too_large(MAX_DERIVED_BYTES)
    return data, bool(info.st_mode & 0o111)


def _too_large(maximum: int, where: str = "one copy adds") -> CopyError:
    return CopyError(
        "copy-append-too-large", f"{where} at most {maximum} bytes of files"
    )


def check_files(files: Iterable[AppendFile]) -> tuple[AppendFile, ...]:
    """``files`` sorted by path: at most :data:`MAX_FILES`, no path twice, none
    inside another, within the size a derived image may add.

    :raises CopyError: ``copy-append-invalid``, ``copy-append-too-large``.
    """
    found = tuple(sorted(files, key=lambda item: item.path))
    if len(found) > MAX_FILES:
        raise _invalid(f"one copy adds at most {MAX_FILES} files")
    paths = {item.path for item in found}
    if len(paths) != len(found):
        raise _invalid("two files at one image path")
    for path in paths:
        if any(str(parent) in paths for parent in PurePosixPath(path).parents):
            raise _invalid(f"{path}: another added file is its folder")
    if sum(item.size for item in found) > MAX_DERIVED_BYTES:
        raise _too_large(MAX_DERIVED_BYTES)
    return found


def parse_options(values: Sequence[str] | None) -> tuple[AppendFile, ...]:
    """The files of ``--append <image path>=<local file>`` options.

    :raises CopyError: ``copy-append-invalid``, ``copy-append-too-large``.
    """
    found = []
    for value in values or ():
        path, separator, local = value.partition("=")
        if not separator or not local:
            raise _invalid("--append is <path in the image>=<local file>")
        found.append(AppendFile.local(path, Path(local).absolute()))
    return check_files(found)


def parse_table(value: Any, base: Path) -> tuple[AppendFile, ...]:
    """The ``append`` table of a ``--set`` entry: image path → local file
    (relative to the folder ``base`` of the set file).

    :raises CopyError: ``copy-append-invalid``, ``copy-append-too-large``.
    """
    if value is None:
        return ()
    if not isinstance(value, Mapping) or not value:
        raise _invalid("append is a table of image path = local file")
    found = []
    for path, local in value.items():
        if not isinstance(local, str) or not local:
            raise _invalid("append is a table of image path = local file")
        found.append(AppendFile.local(path, (base / local).absolute()))
    return check_files(found)


# ------------------------------------------------------------- to a cluster Job
def pack(files: Iterable[AppendFile]) -> dict[str, str]:
    """``{sha256: base64}`` of the files a cluster Job needs, each once.

    :raises CopyError: ``copy-append-too-large`` (over
        :data:`MAX_CLUSTER_BYTES`), ``copy-append-changed``.
    """
    unique = {item.sha256: item for item in files}
    if sum(item.size for item in unique.values()) > MAX_CLUSTER_BYTES:
        raise _too_large(MAX_CLUSTER_BYTES, "with --in-cluster a set adds")
    return {
        key: base64.b64encode(item.read().data).decode()
        for key, item in sorted(unique.items())
    }


def unpack(files: Iterable[AppendFile], packed: Any) -> tuple[AppendFile, ...]:
    """The files with the bytes :func:`pack` sent, each checked by its sha256.

    :raises CopyError: ``copy-append-changed``.
    """
    found = []
    for item in files:
        text = packed.get(item.sha256) if isinstance(packed, Mapping) else None
        try:
            data = base64.b64decode(text or "", validate=True)
        except (ValueError, TypeError, binascii.Error):
            data = b""
        ready = replace(item, data=data)
        ready.read()
        found.append(ready)
    return tuple(found)


# ------------------------------------------------------------------- the copy
def copy_with_files(
    copier: Copier,
    plan: CopyPlan,
    receipt: dict[str, Any],
    deadline: float,
    cancel: threading.Event | None,
) -> None:
    """Run ``plan``, which adds files, and fill ``receipt`` (see the module
    doc). A failure is raised; :meth:`Copier.copy` turns it into the receipt."""
    files = [item.read() for item in plan.append]
    with tempfile.TemporaryDirectory(prefix="piceli-append-") as directory:
        store = BlobStore(Path(directory))
        layer = write_layer_of(store, files, epoch=0).descriptor
        _run(copier, plan, receipt, deadline, cancel, store, layer)


def _run(
    copier: Copier,
    plan: CopyPlan,
    receipt: dict[str, Any],
    deadline: float,
    cancel: threading.Event | None,
    store: BlobStore,
    layer: Descriptor,
) -> None:
    origin, target = plan.source.repository, plan.target
    base = plan.source.digest
    source, sink = copier._clients(plan, deadline)
    sink.authenticate(target.repository)
    source.authenticate(origin.repository)
    copy = _Copy(
        source,
        sink,
        origin.repository,
        target.repository,
        deadline,
        cancel,
        {
            "uploaded": 0,
            "skipped": 0,
            "uploaded_bytes": 0,
            "skipped_bytes": 0,
            "items": [],
        },
    )

    def derive(push: bool) -> Derived:
        copy.check()
        try:
            return append(
                sink,
                source_repository=origin.repository,
                base_digest=base,
                repository=target.repository,
                store=store,
                layer=layer,
                created_by="piceli artifacts copy --append: "
                + ", ".join(item.path for item in plan.append)[:500],
                source_client=source,
                mount=(origin.registry, origin.tls) == (target.registry, target.tls),
                transfer=copy.blob,
                push=push,
            )
        except (CopyError, LayerError, MirrorError):
            raise
        except (KeyError, TypeError, ValueError):
            raise CopyError(
                "derived-base-invalid", "the base manifest or config is malformed"
            ) from None

    # 1. What the copy will be, from the base's manifests and configs alone.
    planned = derive(push=False)
    dropped = [
        platform
        for platform in planned.omitted.values()
        if not platform.startswith("unknown/")
    ]
    if dropped:
        raise CopyError(
            "derived-base-invalid",
            "the base index lists an entry that is not a platform's image "
            f"({dropped[0]}): it cannot get the added files",
        )
    wanted = planned.digest
    receipt["digest"] = wanted
    receipt["layer"] = {
        "digest": layer.digest,
        "diff_id": layer.diff_id,
        "size": layer.size,
    }
    previous = (
        sink.manifest_digest(target.repository, target.tag)
        if target.tag is not None
        else None
    )
    if previous is not None and previous != wanted:
        if not plan.move_tag:
            raise CopyError("copy-tag-exists", "the tag names another image")
        receipt["previous"] = previous
    receipt["scan"] = scan_registry(
        plan.scan,
        source,
        origin.repository,
        base,
        image=f"{origin.registry}/{origin.repository}",
        scanner=copier.scanner,
    )
    # 2. The image, every platform.
    derived = derive(push=True)
    if derived.digest != wanted:
        raise CopyError("copy-failed", "the base changed while it was copied")
    body, _ = sink.get_manifest(target.repository, wanted)
    if _sha(body) != wanted:
        raise CopyError(
            "copy-verification-failed",
            f"manifest read back: the target served {len(body)} bytes "
            f"with digest {_sha(body)} for {wanted}",
        )
    receipt["media_type"] = derived.media_type
    receipt["platforms"] = dict(
        sorted(
            (
                _children(json.loads(body))
                if derived.media_type in INDEX_TYPES
                else derived.platforms
            ).items()
        )
    )
    # 3. The referrers.
    carried_from = len(copy.blobs["items"])
    if plan.referrers:
        receipt["referrers"], receipt["not_carried"] = _carry(copy, derived)
        receipt["referrers"].append(_statement(copy, plan, derived, receipt))
    receipt["blobs"] = _count(derived, copy.blobs["items"][carried_from:])
    # 4. The tag, last.
    if target.tag is not None and previous != wanted:
        sink.push_manifest(target.repository, target.tag, body, derived.media_type)
    changed = (
        bool(derived.pushed)
        or (target.tag is not None and previous != wanted)
        or any(item["result"] == "copied" for item in receipt["referrers"])
    )
    receipt["result"] = "copied" if changed else "already-present"
    copier._verify(sink, plan, body, receipt, wanted)
    receipt["pull_ref"] = f"{target.registry}/{target.repository}@{wanted}"


def _count(derived: Derived, attached: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """The receipt's ``blobs``: ``mounted`` ones were linked, not sent."""
    found = dict.fromkeys(
        (
            "uploaded",
            "skipped",
            "mounted",
            "uploaded_bytes",
            "skipped_bytes",
            "mounted_bytes",
        ),
        0,
    )
    names = {"copied": "uploaded", "present": "skipped"}
    for item in (*derived.transfers, *attached):
        name = names.get(item["action"], item["action"])
        found[name] += 1
        found[f"{name}_bytes"] += int(item["size"])
    return found


def _carry(
    copy: _Copy, derived: Derived
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Attach the base's SBOM and provenance documents to the new manifests;
    ``(attached, not carried)``."""
    attached: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = [
        {"subject": None, "digest": value, "artifact_type": None}
        for value in derived.omitted  # attestations inside the base index
    ]
    for base, subject in derived.sources.items():
        for descriptor in referrers(copy.source, copy.source_repository, base):
            value = descriptor.get("digest")
            if not isinstance(value, str):
                continue
            validate_digest(value)
            if len(attached) + len(left) >= MAX_REFERRERS:
                raise CopyError("copy-failed", f"more than {MAX_REFERRERS} referrers")
            body, media, document = copy.manifest(value)
            named = document.get("subject")
            if media not in MANIFEST_TYPES or not (
                isinstance(named, Mapping) and named.get("digest") == base
            ):
                raise MirrorError("mirror-manifest-invalid")
            kind = document.get("artifactType") or descriptor.get("artifactType")
            if kind not in CARRIED_TYPES:
                left.append(
                    {
                        "subject": base,
                        "digest": value,
                        "artifact_type": str(kind) if kind else None,
                    }
                )
                continue
            attached.append(
                _attach_document(copy, base, subject, value, media, document, str(kind))
            )
    return attached, left


def _attach_document(
    copy: _Copy,
    base: str,
    subject: Descriptor,
    value: str,
    media: str,
    document: Mapping[str, Any],
    kind: str,
) -> dict[str, Any]:
    """One document of the base as a referrer of ``subject``: the same blobs, a
    manifest that names the new subject and the digest it describes."""
    annotations = document.get("annotations")
    annotations = dict(annotations) if isinstance(annotations, Mapping) else {}
    # A base that was itself made this way keeps the digest it first described.
    annotations.setdefault(DESCRIBES, base)
    body = canonical(
        {**document, "subject": subject.to_oci(), "annotations": annotations}
    )
    found = digest(body)
    repository = copy.target_repository
    present = copy.target.manifest_digest(repository, found) == found
    if present:
        indexed = copy.target.referrers(repository, subject.digest) is not None
    else:
        for item in (document.get("config"), *(document.get("layers") or ())):
            copy.blob(*_descriptor(item))
        copy.check()
        _, indexed = copy.target.put_manifest(repository, found, body, media)
    if not indexed:
        _extend_fallback(
            copy.target,
            repository,
            subject.digest,
            {
                "mediaType": media,
                "digest": found,
                "size": len(body),
                "artifactType": kind,
                "annotations": annotations,
            },
        )
    return {
        "subject": subject.digest,
        "digest": found,
        "artifact_type": kind,
        "result": "already-present" if present else "copied",
        "fallback_tag": None if indexed else subject.digest.replace(":", "-"),
        "copied_from": value,
        "describes": annotations[DESCRIBES],
    }


def statement(repository: str, plan: CopyPlan, derived: Derived) -> bytes:
    """The provenance statement of the added layer (in-toto, SLSA provenance
    v1, build type ``derived-image``): the base digest, each file's sha256 and
    the layer digest. It names the base by its repository, not its registry (a
    private host does not end up in a public image), and holds no time, so the
    same copy gives the same statement."""
    from piceli.infra import provenance

    document = json.loads(
        provenance.statement(
            repository,
            derived.digest,
            {
                "builder": "derive",
                "host": "artifacts-copy",
                "platforms": sorted(derived.platforms),
                "derived_from": {
                    "image": plan.source.repository.repository,
                    "digest": plan.source.digest,
                },
                "files": {item.path: item.sha256 for item in plan.append},
            },
        )
    )
    definition = document["predicate"]["buildDefinition"]
    definition["internalParameters"]["layer"] = derived.layer.digest
    return canonical(document)


def _statement(
    copy: _Copy, plan: CopyPlan, derived: Derived, receipt: Mapping[str, Any]
) -> dict[str, Any]:
    repository = copy.target_repository
    before = {
        item.get("digest")
        for item in referrers(copy.target, repository, derived.digest)
    }
    copy.check()
    found = attach(
        copy.target,
        repository,
        IndexEntry("", derived.digest, derived.size, derived.media_type),
        "provenance",
        statement(repository, plan, derived),
        "append.provenance.json",
    )
    return {
        "subject": derived.digest,
        "digest": found["digest"],
        "artifact_type": found["artifact_type"],
        "result": "already-present" if found["digest"] in before else "copied",
        "fallback_tag": found["fallback_tag"],
        "describes": derived.digest,
    }


__all__ = [
    "CARRIED_TYPES",
    "DESCRIBES",
    "MAX_CLUSTER_BYTES",
    "MAX_FILES",
    "RESERVED",
    "AppendFile",
    "check_files",
    "copy_with_files",
    "image_path",
    "pack",
    "parse_options",
    "parse_table",
    "statement",
    "unpack",
]
