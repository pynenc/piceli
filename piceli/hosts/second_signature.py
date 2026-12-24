"""An owner's second signature over a published host release (0.131.0).

A host with ``NixHost(second_key=)`` installs a release only when two keys
signed it: the cache's, on the build host, and the owner's, afterwards and
from any machine (``piceli host countersign``). :func:`read_release` reads
the published release as the host would, walks its whole closure in the
cache, and gives the bytes to sign (:func:`~piceli.dev.nix_verify.second_statement`):
the host, the signed pointer (build, ref, commit, store path, manifest
digest, publication time) and the digest of every store path's contents.
:func:`envelope` checks a signature and :func:`upload` puts it next to the
pointers, where the agent (:mod:`piceli.hosts.agent`) looks for it.

Importing this module is side-effect free.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from piceli.dev import nix_verify
from piceli.hosts import agent as host_agent
from piceli.hosts.model import Branch, HostError, NixHost, agent_config

__all__ = [
    "Release",
    "accepted",
    "closure_of",
    "envelope",
    "read_release",
    "upload",
]

#: How many ``.narinfo`` files are read at once.
WORKERS = 16
#: More paths than any system has: a cache that never ends is refused.
MAX_PATHS = 200_000


@dataclass(frozen=True)
class Release:
    """A published release of a host, and what its second key signs."""

    host: str
    pointer: Mapping[str, Any]
    manifest: Mapping[str, Any]
    closure: Mapping[str, Any]
    #: The cache key the signature goes to.
    key: str

    @property
    def statement(self) -> bytes:
        return nix_verify.second_statement(self.host, self.pointer, self.closure)

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.statement).hexdigest()

    def describe(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "build": self.pointer["name"],
            "ref": self.pointer["ref"],
            "commit": self.pointer["commit"],
            "store_path": self.pointer["store_path"],
            "published_at": self.pointer["published_at"],
            "manifest_sha256": self.pointer["manifest_sha256"],
            "built_on": self.manifest.get("host"),
            "closure": dict(self.closure),
            "key": self.key,
        }


def _agent(host: NixHost, opener: Any, second_key: str | None) -> host_agent.Agent:
    """The host's own agent, to read and check what it would: no report."""
    config = {
        k: v for k, v in agent_config(host).items() if k not in ("report", "reports")
    }
    return host_agent.Agent({**config, "second_key": second_key}, opener=opener)


def _cache(
    host: NixHost, keys: tuple[str, str] | None, opener: Any
) -> host_agent.Cache:
    objects = agent_config(host)["cache"]["objects"]
    return host_agent.Cache(objects, keys, opener=opener)


def ref_of(host: NixHost, ref: str | None) -> str:
    """``refs/tags/TAG``, or the followed branch's ref without ``ref``."""
    from piceli.dev.nix import ref_name_ok

    if ref is None and isinstance(host.follow, Branch):
        return f"refs/heads/{host.follow.name}"
    if ref is None or not ref_name_ok(ref):
        raise HostError("host-countersign-invalid", "name the release's tag")
    if isinstance(host.follow, Branch) and ref == host.follow.name:
        return f"refs/heads/{ref}"
    return f"refs/tags/{ref}"


def closure_of(cache: host_agent.Cache, store_path: str, public: str) -> dict[str, str]:
    """Every store path ``store_path`` needs and its ``NarHash``, from the
    cache's ``.narinfo`` files, each signed by the cache's key."""

    def read(name: str) -> tuple[str, str, list[str]]:
        raw = cache.get(f"{name.split('-', 1)[0]}.narinfo")
        if raw is None:
            raise HostError("host-cache-unreachable", f"no narinfo of {name}")
        text = raw.decode("utf-8", "replace")
        fields = nix_verify.narinfo_fields(text)
        path = f"/nix/store/{name}"
        if not nix_verify.verify_narinfo(text, public):
            raise HostError("host-signature-invalid", f"the narinfo of {name}")
        if fields.get("StorePath") != path:
            raise HostError("host-narinfo-mismatch", f"the narinfo of {name}")
        found = nix_verify.nar_hash(fields.get("NarHash", ""))
        return path, found, fields.get("References", "").split()

    paths: dict[str, str] = {}
    seen = {Path(store_path).name}
    waiting = sorted(seen)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while waiting:
            following: set[str] = set()
            for path, digest, references in pool.map(read, waiting):
                paths[path] = digest
                following.update(references)
            waiting = sorted(following - seen)
            seen |= following
            if len(seen) > MAX_PATHS:
                raise HostError("host-narinfo-mismatch", "the closure never ends")
    return paths


def read_release(
    host: NixHost,
    ref: str | None,
    *,
    keys: tuple[str, str] | None = None,
    opener: Any = None,
) -> Release:
    """The published release ``ref`` (a tag; the followed branch by default)
    after every check the host's agent makes of it, and its closure.
    ``keys``: S3 keys that read the cache (``None``: read without any).

    :raises HostError: not published, or refused, with the agent's code."""
    name = ref_of(host, ref)
    agent, cache = _agent(host, opener, None), _cache(host, keys, opener)
    try:
        pointer = agent.pointer(cache, f"piceli/{host.build}/{name}.json")
        if pointer is None:
            raise HostError(
                "host-pin-not-found", f"no published build of {name} for {host.build}"
            )
        manifest = agent.verify(cache, pointer)
        paths = closure_of(cache, str(pointer["store_path"]), agent.public)
    except host_agent.Failure as failed:
        raise HostError(failed.code, failed.detail or failed.code) from None
    return Release(
        host=host.name,
        pointer=pointer,
        manifest=manifest,
        closure={"sha256": nix_verify.closure_digest(paths), "paths": len(paths)},
        key=nix_verify.second_signature_key(str(host.build), host.name, name),
    )


def envelope(host: NixHost, release: Release, signature: str) -> dict[str, Any]:
    """The object the agent reads, once ``signature`` (OpenSSH's armored
    text) checks out as ``NixHost(second_key=)``'s of ``release``.

    :raises HostError: ``host-second-signature-invalid``."""
    body = {
        "schema": nix_verify.SECOND_SCHEMA,
        "closure": dict(release.closure),
        "signature": signature.strip() + "\n",
    }
    if (
        nix_verify.verify_second_signature(
            body, host.name, release.pointer, str(host.second_key)
        )
        is None
    ):
        raise HostError(
            "host-second-signature-invalid",
            "that is not the declared second_key's signature of this release "
            f"(namespace {nix_verify.SECOND_NAMESPACE})",
        )
    return body


def encode(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, indent=2).encode() + b"\n"


def signature_of(text: str) -> str:
    """The armored signature in a file: OpenSSH's text, or the object
    ``piceli host countersign --output`` writes."""
    if text.lstrip().startswith("{"):
        try:
            return str(json.loads(text)["signature"])
        except (ValueError, KeyError, TypeError):
            raise HostError(
                "host-countersign-invalid", "the signature file is not one"
            ) from None
    return text


def upload(
    host: NixHost,
    release: Release,
    body: Mapping[str, Any],
    s3_keys: tuple[str, str] | None,
    *,
    opener: Callable[[Any], Any] | None = None,
) -> str:
    """Put the signature into the cache; its URL. :raises DevError:"""
    from piceli.dev.nix import CacheObjects

    objects = CacheObjects(host.cache, s3_keys, opener=opener)
    return objects.put(release.key, encode(body))


def accepted(
    host: NixHost,
    release: Release,
    *,
    keys: tuple[str, str] | None = None,
    opener: Any = None,
) -> str | None:
    """``None`` when the host would take ``release`` as the cache is now,
    else the agent's code (``host-second-signature-missing``...)."""
    agent, cache = _agent(host, opener, host.second_key), _cache(host, keys, opener)
    key = f"piceli/{host.build}/{release.pointer['ref']}.json"
    try:
        found = agent.pointer(cache, key)
    except host_agent.Failure as failed:
        return failed.code
    if found != release.pointer or agent.second is None:
        return "host-countersign-plan-changed"
    return None if agent.second[1] == release.closure else "host-closure-mismatch"
