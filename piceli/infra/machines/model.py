"""The typed declaration of machines: servers, fixed IPs, firewalls, DNS records,
uploaded images and buckets.

Every class is a frozen dataclass checked when it is built, so a wrong
declaration fails at import with ``infra-invalid`` and never halfway through
a plan. Values are normalised (lists become tuples, CIDRs their canonical
text) so that :func:`piceli.infra.machines.render.render` is deterministic.

Importing this module is side-effect free.
"""

from __future__ import annotations

import ipaddress
import re
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from piceli.infra import Cluster
    from piceli.infra.machines.provider import Provider
    from piceli.infra.machines.state import StateBackend

__all__ = [
    "Bucket",
    "DnsRecord",
    "Firewall",
    "Hook",
    "Image",
    "ImageHost",
    "InfraError",
    "Infrastructure",
    "PrimaryIp",
    "Rule",
    "S3Key",
    "Server",
    "Ssh",
    "UserData",
]

#: A name Piceli gives a resource: a DNS label (also an OpenTofu identifier
#: once it starts with a letter).
_NAME = re.compile(r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?")
_ZONE = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
)
_RECORD_NAME = re.compile(
    r"@|(?:\*\.)?(?:[a-z0-9_](?:[-a-z0-9_]{0,61}[a-z0-9])?)(?:\.[a-z0-9_](?:[-a-z0-9_]{0,61}[a-z0-9])?)*|\*"
)
_LABEL_KEY = re.compile(
    r"(?:[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?/)?[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
)
_LABEL_VALUE = re.compile(r"(?:[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?")
_TOKEN = re.compile(r"[A-Za-z0-9][-A-Za-z0-9_.]{0,127}")
#: ``Server(on_image_change=)``: rebuilt in place (the default) or replaced.
ON_IMAGE_CHANGE = ("rebuild", "replace")
_HOST = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9.]{0,251}[A-Za-z0-9])?")
_USER = re.compile(r"[a-z_][-a-z0-9_]{0,31}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_URL = re.compile(r"https?://[^\s@]+")
#: S3-compatible bucket names: 3..63 lower-case letters, digits and hyphens.
_BUCKET = re.compile(r"[a-z0-9][-a-z0-9]{1,61}[a-z0-9]")
_PROPERTY = re.compile(r"[a-z][a-z0-9_:.-]{0,127}")
#: A file of the Nix store (the image a build host holds).
_STORE_FILE = re.compile(
    r"/nix/store/[0-9a-df-np-sv-z]{32}-[A-Za-z0-9+._?=-]+(?:/[A-Za-z0-9+._=-]+)*"
)
_HOST_CONTEXT = re.compile(r"(?:(?:ssh|tcp)://\S+|[A-Za-z0-9][A-Za-z0-9._-]{0,63})")
_HOST_CLI = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}")
_PINNED_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
IMAGE_FORMATS = ("qcow2", "raw", "vmdk", "vdi", "vhd", "vhdx", "iso")
#: Placeholders a :class:`Hook` may use, filled from the server's outputs.
HOOK_FIELDS = ("name", "id", "ipv4", "ipv6", "address")
RECORD_TYPES = ("A", "AAAA", "CNAME", "TXT", "CAA")
#: A CAA record as zone files write it: flags, tag, value (0.131.0).
_CAA = re.compile(r"\s*(\d{1,3})\s+([A-Za-z0-9]+)\s+(?:\"([^\"\\]*)\"|([^\s\"\\]+))\s*")
CAA_TAGS = ("issue", "issuewild", "iodef")
_CAA_PARAMETER = re.compile(r"[A-Za-z0-9][-A-Za-z0-9]*\s*=\s*[\x21-\x3a\x3c-\x7e]*")
#: Labels on every resource Piceli renders (ownership; destroy checks them).
MANAGED_BY = "piceli.io/managed-by"
INFRA_LABEL = "piceli.io/infra"
RESOURCE_LABEL = "piceli.io/resource"


class InfraError(ValueError):
    """A machine declaration or ``piceli infra`` command refused, with a code."""

    def __init__(
        self,
        code: str,
        message: str,
        details: Sequence[str] = (),
        fields: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        #: Redacted diagnostics (OpenTofu's errors) for stderr, never stdout.
        self.details = list(details)
        #: Machine fields for stdout (a partial apply: what was applied).
        self.fields = dict(fields or {})


def _invalid(message: str) -> InfraError:
    return InfraError("infra-invalid", message)


def _name(value: object, what: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise _invalid(
            f"{what} must be a DNS label starting with a letter (like edge-1), got {value!r}"
        )
    return value


def _tuple(value: object, what: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise _invalid(f"{what} must be a list")
    return tuple(value)


def _labels(value: object, what: str) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _invalid(f"{what} must be a mapping of strings")
    found: dict[str, str] = {}
    for key, item in sorted(value.items()):
        if (
            not isinstance(key, str)
            or not isinstance(item, str)
            or not _LABEL_KEY.fullmatch(key)
            or not _LABEL_VALUE.fullmatch(item)
        ):
            raise _invalid(f"{what}: {key!r} is not a valid label")
        if key.startswith("piceli.io/"):
            raise _invalid(f"{what}: piceli.io/ labels are Piceli's own")
        found[key] = item
    return found


def _port(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise _invalid(f"{what} must be a port in 1..65535")
    return value


@dataclass(frozen=True)
class Rule:
    """One inbound firewall rule: a protocol, a port or range, the allowed sources.

    Build it with :meth:`tcp`, :meth:`udp` or :meth:`icmp`. Sources default to
    every address (``0.0.0.0/0`` and ``::/0``); everything not allowed by a
    rule is dropped. Outbound traffic is not filtered.
    """

    protocol: Literal["tcp", "udp", "icmp"]
    port: int | tuple[int, int] | None = None
    sources: tuple[str, ...] = ("0.0.0.0/0", "::/0")
    name: str | None = None

    def __post_init__(self) -> None:
        if self.protocol not in ("tcp", "udp", "icmp"):
            raise _invalid("Rule protocol must be tcp, udp or icmp")
        if self.protocol == "icmp":
            if self.port is not None:
                raise _invalid("an icmp Rule has no port")
        elif isinstance(self.port, tuple):
            low, high = (_port(p, "Rule port") for p in self.port)
            if low >= high:
                raise _invalid("a Rule port range is (low, high) with low < high")
        else:
            _port(self.port, "Rule port")
        sources = _tuple(self.sources, "Rule(sources=)")
        if not sources:
            raise _invalid("a Rule needs at least one source")
        normal: list[str] = []
        for item in sources:
            try:
                normal.append(str(ipaddress.ip_network(item, strict=True)))
            except (TypeError, ValueError):
                raise _invalid(
                    f"Rule source {item!r} is not a CIDR (like 10.0.0.0/8)"
                ) from None
        object.__setattr__(self, "sources", tuple(sorted(set(normal))))
        if self.name is not None:
            _name(self.name, "Rule name")

    @classmethod
    def tcp(
        cls,
        port: int | tuple[int, int],
        *,
        sources: Sequence[str] = ("0.0.0.0/0", "::/0"),
        name: str | None = None,
    ) -> Rule:
        """Allow TCP to ``port`` (or the range ``(low, high)``) from ``sources``."""
        return cls("tcp", port, tuple(sources), name)

    @classmethod
    def udp(
        cls,
        port: int | tuple[int, int],
        *,
        sources: Sequence[str] = ("0.0.0.0/0", "::/0"),
        name: str | None = None,
    ) -> Rule:
        """Allow UDP to ``port`` (or the range ``(low, high)``) from ``sources``."""
        return cls("udp", port, tuple(sources), name)

    @classmethod
    def icmp(
        cls, *, sources: Sequence[str] = ("0.0.0.0/0", "::/0"), name: str | None = None
    ) -> Rule:
        """Allow ICMP (ping) from ``sources``."""
        return cls("icmp", None, tuple(sources), name)

    @property
    def port_text(self) -> str | None:
        """``"443"`` or ``"1000-2000"``; ``None`` for icmp."""
        if self.port is None:
            return None
        if isinstance(self.port, tuple):
            return f"{self.port[0]}-{self.port[1]}"
        return str(self.port)

    def describe(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "port": self.port_text,
            "sources": list(self.sources),
            "name": self.name,
        }


@dataclass(frozen=True)
class Firewall:
    """A named set of inbound :class:`Rule` s, attached to the servers that list it."""

    name: str
    rules: tuple[Rule, ...] = ()

    def __post_init__(self) -> None:
        _name(self.name, "Firewall name")
        rules = _tuple(self.rules, "Firewall(rules=)")
        if not all(isinstance(rule, Rule) for rule in rules):
            raise _invalid(f"Firewall {self.name}: rules are Rule objects")
        if len(set(rules)) != len(rules):
            raise _invalid(f"Firewall {self.name}: a rule is listed twice")
        object.__setattr__(self, "rules", rules)

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "rules": [rule.describe() for rule in self.rules]}


@dataclass(frozen=True)
class PrimaryIp:
    """A fixed address that outlives its server (``Server(ipv4=PrimaryIp(...))``).

    It is created in the server's location and assigned to it. Replacing
    the server keeps the address. ``protect=True`` turns on the provider's
    delete protection; ``piceli infra destroy`` then fails until it is
    turned off again.
    """

    name: str
    kind: Literal["ipv4", "ipv6"] = "ipv4"
    protect: bool = False

    def __post_init__(self) -> None:
        _name(self.name, "PrimaryIp name")
        if self.kind not in ("ipv4", "ipv6"):
            raise _invalid("PrimaryIp kind must be ipv4 or ipv6")
        if not isinstance(self.protect, bool):
            raise _invalid("PrimaryIp(protect=) is True or False")


@dataclass(frozen=True)
class Hook:
    """An external command that installs the server's operating system.

    Piceli does not own the OS. ``argv`` runs without a shell, from the
    working directory of ``piceli infra install``, after the owner approves
    its rendered form. Placeholders: ``{name}``, ``{id}``, ``{ipv4}``,
    ``{ipv6}`` and ``{address}`` (the SSH address). Example::

        Hook(["nixos-anywhere", "--flake", ".#edge-1", "root@{ipv4}"])
    """

    argv: tuple[str, ...]
    timeout: int = 3600

    def __post_init__(self) -> None:
        argv = _tuple(self.argv, "Hook(argv)")
        if not argv or not all(isinstance(part, str) and part for part in argv):
            raise _invalid("Hook argv is a non-empty list of non-empty strings")
        for part in argv:
            if "\0" in part or "\n" in part:
                raise _invalid("a Hook argument has no NUL or newline")
            try:
                fields = [
                    f for _, f, _, _ in string.Formatter().parse(part) if f is not None
                ]
            except ValueError:
                raise _invalid(
                    f"Hook argument {part!r} has unbalanced braces"
                ) from None
            for item in fields:
                if item not in HOOK_FIELDS:
                    raise _invalid(
                        f"Hook placeholder {{{item}}} is not one of "
                        + ", ".join(f"{{{f}}}" for f in HOOK_FIELDS)
                    )
        if (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, int)
            or not (1 <= self.timeout <= 24 * 3600)
        ):
            raise _invalid("Hook(timeout=) is seconds in 1..86400")
        object.__setattr__(self, "argv", argv)

    def render(self, values: Mapping[str, str]) -> list[str]:
        """``argv`` with its placeholders filled (missing values refused)."""
        rendered: list[str] = []
        for part in self.argv:
            try:
                rendered.append(part.format_map(dict(values)))
            except KeyError as error:
                raise InfraError(
                    "infra-install-unavailable",
                    f"the hook needs {{{error.args[0]}}}, which the server does not have",
                ) from None
        return rendered


@dataclass(frozen=True)
class Ssh:
    """How Piceli reaches a server over SSH (to fetch its k3s kubeconfig).

    ``address`` defaults to the server's IPv4; a private-network name (for
    example a VPN host name) works as well. The host key is scanned, shown
    and pinned by the approval of ``piceli infra register``.
    """

    user: str = "root"
    address: str | None = None
    port: int = 22
    kubeconfig_path: str = "/etc/rancher/k3s/k3s.yaml"

    def __post_init__(self) -> None:
        if not isinstance(self.user, str) or not _USER.fullmatch(self.user):
            raise _invalid("Ssh(user=) must be a user name")
        if self.address is not None:
            if not isinstance(self.address, str):
                raise _invalid("Ssh(address=) is a host name or an IP address")
            try:
                ipaddress.ip_address(self.address)
            except ValueError:
                if not _HOST.fullmatch(self.address):
                    raise _invalid(
                        "Ssh(address=) is a host name or an IP address"
                    ) from None
        _port(self.port, "Ssh(port=)")
        if (
            not isinstance(self.kubeconfig_path, str)
            or not self.kubeconfig_path.startswith("/")
            or any(c.isspace() or c in "'\"$`\\;&|<>" for c in self.kubeconfig_path)
        ):
            raise _invalid("Ssh(kubeconfig_path=) is an absolute path without spaces")


@dataclass(frozen=True)
class UserData:
    """The user data a server gets at creation: a stored secret, never in a file.

    ``secret`` names a local credential (``piceli secrets user-data NAME
    --file PATH``) holding the whole user data: a cloud-config, a script or
    a single value the image reads (a pre-authorized VPN key). It reaches
    OpenTofu as a sensitive variable in its environment and is loaded only
    by a plan that creates (or replaces) the server; later plans ignore it,
    so a missing, changed or expired value never replaces the server. The
    plan shows the secret's name and a short digest, never the value.
    """

    secret: str

    def __post_init__(self) -> None:
        from piceli.profiles import ProfileError, check_name

        try:
            check_name(self.secret)
        except (ProfileError, TypeError):
            raise _invalid("UserData(secret=) is a credential name") from None


@dataclass(frozen=True)
class ImageHost:
    """The build host that holds an image, and where (0.25.3).

    ``Image.from_build`` reads it from the sidecar of an image built on a
    remote docker host: Piceli then uploads the image from that host
    (a short ``docker run --rm -i`` of the run image with the host's
    ``/nix`` mounted read-only), not from this machine.

    :param name: The build host's name (shown in the plan).
    :param context: The container CLI's ``ssh://user@host`` (or a context name).
    :param image: The container image that runs the upload, pinned by digest.
    :param path: The image file in the host's Nix store.
    :param cli: The container CLI (``docker``, ``podman``).
    """

    name: str
    context: str
    image: str
    path: str
    cli: str = "docker"

    def __post_init__(self) -> None:
        _name(self.name, "ImageHost name")
        if not isinstance(self.context, str) or not _HOST_CONTEXT.fullmatch(
            self.context
        ):
            raise _invalid(f"ImageHost {self.name}: context is ssh://user@host")
        if not isinstance(self.image, str) or not _PINNED_IMAGE.fullmatch(self.image):
            raise _invalid(f"ImageHost {self.name}: image is pinned by digest")
        if (
            not isinstance(self.path, str)
            or not _STORE_FILE.fullmatch(self.path)
            or ".." in self.path.split("/")
        ):
            raise _invalid(f"ImageHost {self.name}: path is a file in /nix/store")
        if not isinstance(self.cli, str) or not _HOST_CLI.fullmatch(self.cli):
            raise _invalid(f"ImageHost {self.name}: cli is an executable name")

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "path": self.path}


@dataclass(frozen=True)
class Image:
    """A disk image Piceli uploads for ``Server(image=Image(...))``.

    Exactly one of ``file`` (a local file) or ``url`` (downloaded by Piceli
    at apply time); ``sha256`` is required and checked before anything is
    uploaded (``infra-image-checksum``). The configuration names the image
    by its checksum only, never by its path or URL, so moving the file
    changes nothing and a new checksum is a new image (and a replaced
    server). ``properties`` are the provider's image properties (for example
    ``{"hw_firmware_type": "uefi"}``).

    0.25.3: Piceli uploads the image itself (``PUT`` to Glance, retried,
    with progress, its checksums verified, a failed upload deleted) and
    OpenTofu adopts it. ``host`` (an :class:`ImageHost`, set by
    :meth:`from_build` for an image built on a remote docker host) uploads
    it from that host instead of this machine.
    """

    name: str
    file: Path | str | None = None
    url: str | None = None
    sha256: str = ""
    format: str = "qcow2"
    min_disk_gb: int | None = None
    properties: Mapping[str, str] = field(default_factory=dict)
    host: ImageHost | None = None
    #: The image's size in bytes, when known (from the sidecar).
    size: int | None = None

    def __post_init__(self) -> None:
        _name(self.name, "Image name")
        if (self.file is None) == (self.url is None):
            raise _invalid(f"Image {self.name}: give one of file= or url=")
        if self.file is not None:
            if not isinstance(self.file, (str, Path)) or not str(self.file):
                raise _invalid(f"Image {self.name}: file= is a path")
            object.__setattr__(self, "file", Path(self.file).expanduser())
        if self.url is not None and (
            not isinstance(self.url, str) or not _URL.fullmatch(self.url)
        ):
            raise _invalid(
                f"Image {self.name}: url= is an http(s) URL without credentials"
            )
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise _invalid(
                f"Image {self.name}: sha256= is required (64 lower-case hex digits)"
            )
        if self.format not in IMAGE_FORMATS:
            raise _invalid(
                f"Image {self.name}: format is one of {', '.join(IMAGE_FORMATS)}"
            )
        if self.min_disk_gb is not None and (
            isinstance(self.min_disk_gb, bool)
            or not isinstance(self.min_disk_gb, int)
            or not 1 <= self.min_disk_gb <= 65536
        ):
            raise _invalid(f"Image {self.name}: min_disk_gb is a size in GB")
        if not isinstance(self.properties, Mapping) or not all(
            isinstance(k, str)
            and _PROPERTY.fullmatch(k)
            and isinstance(v, str)
            and len(v) <= 255
            for k, v in self.properties.items()
        ):
            raise _invalid(f"Image {self.name}: properties map names to strings")
        object.__setattr__(self, "properties", dict(sorted(self.properties.items())))
        if self.host is not None and not isinstance(self.host, ImageHost):
            raise _invalid(f"Image {self.name}: host= is an ImageHost")
        if self.size is not None and (
            isinstance(self.size, bool)
            or not isinstance(self.size, int)
            or self.size < 1
        ):
            raise _invalid(f"Image {self.name}: size is a number of bytes")

    def __hash__(self) -> int:
        return hash(("Image", self.name, self.sha256))

    @classmethod
    def from_build(
        cls,
        name: str,
        build: Path | str,
        *,
        min_disk_gb: int | None = None,
        properties: Mapping[str, str] | None = None,
        upload: Literal["host", "local"] = "host",
    ) -> Image:
        """The image ``piceli dev nix build --image`` wrote, from its sidecar
        ``NAME.image.json``: the file (relative to the sidecar), its sha256
        and format, so nobody copies a checksum by hand
        (``infra-image-build-invalid`` when it is missing or malformed).

        0.25.3: a sidecar of an image built on a remote docker host also
        names that host and the image's store path (``built_on``); Piceli
        then uploads it from there (``upload="host"``, the default), not
        from this machine. ``upload="local"`` uploads the local copy."""
        import json

        path = Path(build).expanduser()
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise InfraError(
                "infra-image-build-invalid",
                f"Image {name}: {path} is not readable JSON; run piceli dev nix "
                "build ... --image",
            ) from None
        file = body.get("file") if isinstance(body, dict) else None
        if (
            not isinstance(body, dict)
            or body.get("schema") != "piceli.nix-image.v1"
            or not isinstance(file, str)
            or not file
            or Path(file).is_absolute()
            or not isinstance(body.get("sha256"), str)
            or not _SHA256.fullmatch(body["sha256"])
            or body.get("format") not in IMAGE_FORMATS
        ):
            raise InfraError(
                "infra-image-build-invalid",
                f"Image {name}: {path} is not a piceli.nix-image.v1 sidecar",
            )
        if upload not in ("host", "local"):
            raise _invalid(f"Image {name}: upload= is host or local")
        host: ImageHost | None = None
        built_on = body.get("built_on")
        if upload == "host" and isinstance(built_on, dict):
            try:
                host = ImageHost(
                    str(built_on.get("host")),
                    context=str(built_on.get("context")),
                    image=str(built_on.get("image")),
                    path=str(body.get("store_file")),
                    cli=str(built_on.get("cli") or "docker"),
                )
            except InfraError:
                raise InfraError(
                    "infra-image-build-invalid",
                    f"Image {name}: {path} names a build host Piceli cannot reach "
                    "(built_on, store_file)",
                ) from None
        size = body.get("bytes")
        return cls(
            name,
            file=path.parent / file,
            sha256=body["sha256"],
            format=body["format"],
            min_disk_gb=min_disk_gb,
            properties=dict(properties or {}),
            host=host,
            size=size if isinstance(size, int) and size > 0 else None,
        )

    @property
    def local_path(self) -> str:
        """Where the verified file is staged, relative to the state directory."""
        return f"images/{self.sha256}.{self.format}"

    def describe(self) -> dict[str, Any]:
        body = {"name": self.name, "sha256": self.sha256, "format": self.format}
        if self.host is not None:
            body["upload_from"] = self.host.name
        return body


S3_ACCESS = ("write", "read")


@dataclass(frozen=True)
class S3Key:
    """An S3 access key pair of a :class:`Bucket` that ``piceli infra apply``
    creates (0.25.0).

    The pair is a resource of the infrastructure's OpenTofu state (always
    encrypted); after the apply Piceli stores it as the local credential
    ``name`` (kind ``s3-keys``, by part: access key id and secret), where
    ``NixCache`` and ``piceli host secrets`` read it. It is never printed.

    :param name: The credential name it is stored under (``cache-write``).
    :param access: ``"write"`` (put, delete: the build host's) or ``"read"``
        (the hosts'). What the provider can enforce for ``"read"`` is in the
        plan (``s3_keys[].read_only_enforced``): an OpenStack EC2 credential
        cannot be limited to reading.
    """

    name: str
    access: Literal["write", "read"] = "write"

    def __post_init__(self) -> None:
        from piceli.profiles import ProfileError, check_name

        try:
            check_name(self.name)
        except (ProfileError, TypeError):
            raise _invalid(
                f"S3Key {self.name!r}: the name is a credential name (like cache-read)"
            ) from None
        if self.access not in S3_ACCESS:
            raise _invalid(f"S3Key {self.name}: access= is write or read")

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "access": self.access}


@dataclass(frozen=True)
class Bucket:
    """An object-storage bucket (S3-compatible) at a provider that has them.

    Piceli creates it and never empties it: destroying a bucket that still
    holds objects fails. ``protect=True`` also refuses its destroy plan.
    ``keys=`` (0.25.0) lists the :class:`S3Key` pairs Piceli creates for it.
    """

    name: str
    provider: Provider
    protect: bool = False
    keys: Sequence[S3Key] = ()

    def __post_init__(self) -> None:
        from piceli.infra.machines.provider import Provider

        if not isinstance(self.name, str) or not _BUCKET.fullmatch(self.name):
            raise _invalid(
                f"Bucket {self.name!r}: a bucket name is 3..63 lower-case letters, "
                "digits and hyphens"
            )
        if not isinstance(self.provider, Provider):
            raise _invalid(f"Bucket {self.name}: provider must be a Provider")
        if not self.provider.supports_buckets:
            raise _invalid(
                f"Bucket {self.name}: {self.provider.name} cannot hold buckets"
            )
        if not isinstance(self.protect, bool):
            raise _invalid(f"Bucket {self.name}: protect= is True or False")
        keys = _tuple(self.keys, f"Bucket {self.name}: keys=")
        if not all(isinstance(key, S3Key) for key in keys):
            raise _invalid(f"Bucket {self.name}: keys= is a list of S3Key")
        if len({key.name for key in keys}) != len(keys):
            raise _invalid(f"Bucket {self.name}: two keys have the same name")
        if keys and not self.provider.supports_s3_keys:
            raise _keys_unsupported(self.name, self.provider, keys)
        object.__setattr__(self, "keys", keys)

    def key(self, access: str) -> S3Key | None:
        """The bucket's one key with ``access`` (``None``: none, or several)."""
        found = [key for key in self.keys if key.access == access]
        return found[0] if len(found) == 1 else None

    def describe(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": self.name,
            "provider": self.provider.name,
            "protect": self.protect,
        }
        if self.keys:
            body["keys"] = [key.describe() for key in self.keys]
        return body


def _keys_unsupported(
    bucket: str, provider: Provider, keys: tuple[S3Key, ...]
) -> InfraError:
    """``infra-s3-keys-unsupported``: why, and the commands that make and
    store each pair by hand and name it in the cache (0.25.3)."""
    where = getattr(provider, "preset", None) or provider.name
    why = provider.s3_keys_refused_because or "it has no API Piceli uses for them"
    by_hand = provider.s3_keys_by_hand
    make = (
        f"signed in as the project's user: {by_hand}"
        if by_hand
        else "with the provider's console or API"
    )
    store = ", ".join(
        f"piceli secrets s3 {key.name} --prompt ({key.access})" for key in keys
    )
    names = {key.access: key.name for key in keys}
    declared = ", ".join(
        f'{access}_credentials="{names[access]}"'
        for access in ("write", "read")
        if access in names
    )
    return InfraError(
        "infra-s3-keys-unsupported",
        f"Bucket {bucket}: Piceli cannot create S3 keys at {where}: {why}. "
        f"Remove keys= and make each pair by hand, {make}; store it: {store}; "
        f"then declare NixCache(bucket=..., {declared})",
    )


def _family(value: object, what: str) -> bool | PrimaryIp:
    if isinstance(value, (bool, PrimaryIp)):
        return value
    raise _invalid(f"{what} is True, False or a PrimaryIp")


@dataclass(frozen=True)
class Server:
    """One machine at a provider.

    :param name: The server's name at the provider (a DNS label).
    :param provider: The provider (for example ``Hetzner(...)``).
    :param type: The provider's server type (``cax11``).
    :param image: The image it boots first (the install hook may replace it):
        the provider's image name, or an :class:`Image` Piceli uploads.
    :param location: The provider's location (default: the provider's).
    :param ipv4: ``True`` (an address that goes with the server), ``False``,
        or a :class:`PrimaryIp` (a fixed address).
    :param ipv6: The same for IPv6.
    :param firewall: A :class:`Firewall`, or a list of :class:`Rule` s (a
        firewall named after the server), or ``None``.
    :param ssh_keys: Public keys put into the first boot image.
    :param install: The :class:`Hook` that installs the OS.
    :param ssh: How to reach it to fetch the k3s kubeconfig (:class:`Ssh`).
    :param cluster: The :class:`~piceli.infra.Cluster` its k3s becomes
        (``piceli infra register``); ``None`` for a plain host.
    :param labels: Extra provider labels (``piceli.io/`` keys are Piceli's).
    :param user_data: :class:`UserData` given to the server at creation only
        (providers with ``supports_user_data``).
    :param on_image_change: What a new ``image`` does to the server (0.26.2).
        ``"rebuild"`` (the default) lets the provider update the image in
        place: OpenStack rebuilds the server with Nova, which boots it with
        its *original* user data (a plan doing so for a server with
        ``user_data`` warns). ``"replace"`` destroys the server and creates
        it again (``tofu plan -replace``), on the same persistent port
        (``PrimaryIp``: same addresses), with the current user data, which
        the plan then needs, as for a create. Choose it for a host that
        bootstraps with a one-time key.
    """

    name: str
    provider: Provider
    type: str
    image: str | Image
    location: str | None = None
    ipv4: bool | PrimaryIp = True
    ipv6: bool | PrimaryIp = True
    firewall: Firewall | Sequence[Rule] | None = None
    ssh_keys: tuple[str, ...] = ()
    install: Hook | None = None
    ssh: Ssh = field(default_factory=Ssh)
    cluster: Cluster | None = None
    labels: Mapping[str, str] = field(default_factory=dict)
    user_data: UserData | None = None
    on_image_change: str = "rebuild"

    def __post_init__(self) -> None:
        from piceli.infra import Cluster
        from piceli.infra.machines.provider import Provider

        _name(self.name, "Server name")
        if not isinstance(self.provider, Provider):
            raise _invalid(
                f"Server {self.name}: provider must be a Provider (like Hetzner(...))"
            )
        if not self.provider.supports_servers:
            raise _invalid(f"Server {self.name}: {self.provider.name} holds no servers")
        for attribute in ("type", "image"):
            value = getattr(self, attribute)
            if attribute == "image" and isinstance(value, Image):
                if not self.provider.supports_images:
                    raise _invalid(
                        f"Server {self.name}: {self.provider.name} cannot upload "
                        "images (image= is an image name there)"
                    )
                continue
            if not isinstance(value, str) or not _TOKEN.fullmatch(value):
                raise _invalid(
                    f"Server {self.name}: {attribute} must be a provider name like cax11"
                )
        location = (
            self.location if self.location is not None else self.provider.location
        )
        if (
            location is None
            or not isinstance(location, str)
            or not _TOKEN.fullmatch(location)
        ):
            raise _invalid(
                f"Server {self.name}: a location is required (Server or provider)"
            )
        object.__setattr__(self, "location", location)
        ipv4 = _family(self.ipv4, f"Server {self.name}: ipv4")
        ipv6 = _family(self.ipv6, f"Server {self.name}: ipv6")
        if isinstance(ipv4, PrimaryIp) and ipv4.kind != "ipv4":
            raise _invalid(f"Server {self.name}: ipv4= needs PrimaryIp(kind='ipv4')")
        if isinstance(ipv6, PrimaryIp) and ipv6.kind != "ipv6":
            raise _invalid(f"Server {self.name}: ipv6= needs PrimaryIp(kind='ipv6')")
        if ipv4 is False and ipv6 is False and self.ssh.address is None:
            raise _invalid(
                f"Server {self.name}: no public address and no Ssh(address=)"
            )
        firewall = self.firewall
        if firewall is not None and not isinstance(firewall, Firewall):
            rules = _tuple(firewall, f"Server {self.name}: firewall")
            if not all(isinstance(rule, Rule) for rule in rules):
                raise _invalid(
                    f"Server {self.name}: firewall is a Firewall or a list of Rule"
                )
            firewall = Firewall(self.name, rules)
        object.__setattr__(self, "firewall", firewall)
        keys = _tuple(self.ssh_keys, f"Server {self.name}: ssh_keys")
        for key in keys:
            parts = key.split() if isinstance(key, str) else []
            if len(parts) < 2 or not parts[0].startswith(("ssh-", "ecdsa-", "sk-")):
                raise _invalid(
                    f"Server {self.name}: an ssh key is a public key line (ssh-ed25519 AAAA...)"
                )
        object.__setattr__(self, "ssh_keys", tuple(sorted(set(keys))))
        if self.install is not None and not isinstance(self.install, Hook):
            raise _invalid(f"Server {self.name}: install is a Hook")
        if not isinstance(self.ssh, Ssh):
            raise _invalid(f"Server {self.name}: ssh is an Ssh")
        if self.cluster is not None and not isinstance(self.cluster, Cluster):
            raise _invalid(f"Server {self.name}: cluster is a piceli.infra.Cluster")
        object.__setattr__(
            self, "labels", _labels(self.labels, f"Server {self.name}: labels")
        )
        if self.user_data is not None:
            if not isinstance(self.user_data, UserData):
                raise _invalid(f"Server {self.name}: user_data is a UserData(secret=)")
            if not self.provider.supports_user_data:
                raise _invalid(
                    f"Server {self.name}: {self.provider.name} takes no user data here"
                )
        if self.on_image_change not in ON_IMAGE_CHANGE:
            raise _invalid(
                f"Server {self.name}: on_image_change is "
                + " or ".join(repr(v) for v in ON_IMAGE_CHANGE)
            )
        self.provider.check_server(self)

    def __hash__(self) -> int:
        return hash(("Server", self.name))

    def primary_ips(self) -> tuple[PrimaryIp, ...]:
        return tuple(ip for ip in (self.ipv4, self.ipv6) if isinstance(ip, PrimaryIp))

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider.name,
            "type": self.type,
            "image": self.image.name if isinstance(self.image, Image) else self.image,
            "location": self.location,
            "ipv4": self.ipv4.name if isinstance(self.ipv4, PrimaryIp) else self.ipv4,
            "ipv6": self.ipv6.name if isinstance(self.ipv6, PrimaryIp) else self.ipv6,
            "firewall": self.firewall.name
            if isinstance(self.firewall, Firewall)
            else None,
            "install": list(self.install.argv) if self.install is not None else None,
            "cluster": self.cluster.name if self.cluster is not None else None,
            "user_data": self.user_data.secret if self.user_data else None,
            # Only when chosen: the default leaves descriptions as they were.
            **(
                {"on_image_change": self.on_image_change}
                if self.on_image_change != "rebuild"
                else {}
            ),
        }


def _caa(text: str) -> str:
    """``text`` as ``<flags> <tag> "<value>"`` (raises ``ValueError``, saying
    what is wrong)."""
    match = _CAA.fullmatch(text)
    if match is None:
        raise ValueError("is not '<flags> <tag> \"<value>\"'")
    flags, tag = int(match[1]), match[2].lower()
    value = (match[3] if match[3] is not None else match[4]).strip()
    if flags not in (0, 128):
        raise ValueError("has flags other than 0 or 128 (critical)")
    if tag not in CAA_TAGS:
        raise ValueError(f"has a tag other than {', '.join(CAA_TAGS)}")
    if not value.isascii() or not value.isprintable():
        raise ValueError("has a value that is not printable ASCII")
    if tag == "iodef":
        if not re.fullmatch(r"(?:mailto:[^\s@]+@[^\s@]+|https?://\S+)", value):
            raise ValueError("needs a mailto: or http(s):// URL after iodef")
    else:
        issuer, *parameters = (part.strip() for part in value.split(";"))
        if not value or (issuer and not _ZONE.fullmatch(issuer.lower())):
            raise ValueError(
                f"needs a certificate authority's domain after {tag} "
                '(";": no authority may issue)'
            )
        if any(p and not _CAA_PARAMETER.fullmatch(p) for p in parameters):
            raise ValueError("has a parameter that is not name=value")
    return f'{flags} {tag} "{value}"'


def canonical_content(type_: str, text: str) -> str:
    """A record's content in the one spelling Piceli compares: an address or
    a CAA record normalised, a CNAME in lower case without its final dot, a
    TXT as it is. Content that does not parse stays as it is."""
    try:
        if type_ in ("A", "AAAA"):
            return str(ipaddress.ip_address(text.strip()))
        if type_ == "CAA":
            return _caa(text)
    except ValueError:
        return text
    return text.strip().rstrip(".").lower() if type_ == "CNAME" else text


@dataclass(frozen=True)
class DnsRecord:
    """One record set in a zone the owner already has at the provider.

    Give exactly one of ``value`` (a string or a list of strings), ``server``
    or ``servers`` (A takes their IPv4, AAAA their IPv6). Several servers
    give one record set with every address (round robin). Piceli manages the
    record set, never the zone. Health-checked failover is a later seam: it
    changes the answers of the same record set (see the infrastructure docs).

    ``provider`` defaults to the first server's. The servers may be at
    another provider than the record (``provider=Porkbun(...)`` for an
    OpenStack server): each address is a reference through the server's own
    provider, so the record follows a replaced server. ``ttl`` defaults to
    the provider's (300 s; Porkbun's 600 s).

    A ``CAA`` value (0.131.0) is written as in a zone file, ``<flags> <tag>
    "<value>"``: ``0 issue "letsencrypt.org"``; the tag is ``issue``,
    ``issuewild`` or ``iodef``.

    ``adopt`` (0.131.0) takes over records that already exist at the provider
    and that Piceli did not create (Porkbun). ``True``: those of this name
    and type that already hold a declared value. ``{current: declared}``:
    also the record that now holds ``current``, which gets the declared value
    (or, for ``servers``, the address of the server of that name). The plan
    lists each one with its current and new value; nothing else at the name
    is adopted, changed or removed.
    """

    zone: str
    name: str
    type: Literal["A", "AAAA", "CNAME", "TXT", "CAA"]
    value: str | Sequence[str] | None = None
    server: Server | None = None
    servers: Sequence[Server] = ()
    ttl: int | None = None
    provider: Provider | None = None
    adopt: bool | Mapping[str, str] = False

    def __post_init__(self) -> None:
        from piceli.infra.machines.provider import Provider

        if not isinstance(self.zone, str) or not _ZONE.fullmatch(self.zone):
            raise _invalid(
                f"DnsRecord zone {self.zone!r} must be a domain like example.com"
            )
        if not isinstance(self.name, str) or not _RECORD_NAME.fullmatch(self.name):
            raise _invalid(
                f"DnsRecord name {self.name!r}: '@' for the apex, else a relative name"
            )
        if self.type not in RECORD_TYPES:
            raise _invalid(f"DnsRecord type must be one of {', '.join(RECORD_TYPES)}")
        servers = _tuple(self.servers, "DnsRecord(servers=)")
        if self.server is not None:
            servers = (self.server, *servers)
        if not all(isinstance(item, Server) for item in servers):
            raise _invalid("DnsRecord servers are Server objects")
        if len({item.name for item in servers}) != len(servers):
            raise _invalid("DnsRecord lists a server twice")
        object.__setattr__(self, "server", None)
        object.__setattr__(self, "servers", servers)
        value = self.value
        if value is not None:
            values = (
                (value,)
                if isinstance(value, str)
                else _tuple(value, "DnsRecord(value=)")
            )
            if not values or not all(
                isinstance(v, str) and v and len(v) <= 4096 for v in values
            ):
                raise _invalid(
                    "DnsRecord value is a non-empty string or list of strings"
                )
            object.__setattr__(self, "value", tuple(sorted(set(values))))
        if (value is None) == (not servers):
            raise _invalid(f"DnsRecord {self.key}: give value= or server(s)=, not both")
        if servers and self.type not in ("A", "AAAA"):
            raise _invalid(f"DnsRecord {self.key}: server= needs type A or AAAA")
        family = "ipv4" if self.type == "A" else "ipv6"
        for item in servers:
            if getattr(item, family) is False:
                raise _invalid(
                    f"DnsRecord {self.key}: server {item.name} has no {family}"
                )
        if isinstance(self.value, tuple) and self.type in ("A", "AAAA"):
            for text in self.value:
                try:
                    address = ipaddress.ip_address(text)
                except ValueError:
                    raise _invalid(
                        f"DnsRecord {self.key}: {text!r} is not an address"
                    ) from None
                if (address.version == 4) != (self.type == "A"):
                    raise _invalid(
                        f"DnsRecord {self.key}: {text!r} does not fit type {self.type}"
                    )
        if isinstance(self.value, tuple) and self.type == "CAA":
            found = set()
            for text in self.value:
                try:
                    found.add(_caa(text))
                except ValueError as error:
                    raise _invalid(
                        f"DnsRecord {self.key}: {text!r} {error}; write it like "
                        '0 issue "letsencrypt.org"'
                    ) from None
            object.__setattr__(self, "value", tuple(sorted(found)))
        provider = self.provider
        if provider is None and servers:
            provider = servers[0].provider
        if not isinstance(provider, Provider):
            raise _invalid(f"DnsRecord {self.key}: provider= is required with value=")
        if not provider.supports_dns:
            raise _invalid(
                f"DnsRecord {self.key}: {provider.name} serves no DNS records here "
                "(give provider=, like Porkbun(...))"
            )
        ttl = provider.default_ttl if self.ttl is None else self.ttl
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, int)
            or not provider.min_ttl <= ttl <= 86400
        ):
            raise _invalid(
                f"DnsRecord {self.key}: ttl is seconds in "
                f"{provider.min_ttl}..86400 at {provider.name}"
            )
        object.__setattr__(self, "ttl", ttl)
        object.__setattr__(self, "provider", provider)
        self._check_adopt(provider)

    def _check_adopt(self, provider: Provider) -> None:
        """``adopt`` as ``False``, ``True`` or sorted ``(current, declared)`` pairs."""
        adopt: Any = self.adopt
        if isinstance(adopt, tuple):  # normalised already (dataclasses.replace)
            adopt = dict(adopt)
        if adopt is False:
            return
        what = f"DnsRecord {self.key}: adopt="
        if not provider.supports_dns_adoption:
            raise _invalid(f"{what} is not available at {provider.name}")
        if adopt is True:
            return
        if not isinstance(adopt, Mapping) or not adopt:
            raise _invalid(f"{what} is True or {{current content: declared value}}")
        declared: set[str] = (
            {item.name for item in self.servers}
            if self.servers
            else set(self.value or ())
        )
        pairs: dict[str, str] = {}
        for current, target in adopt.items():
            if not all(isinstance(t, str) and t for t in (current, target)):
                raise _invalid(f"{what} maps text to text")
            if not self.servers:
                target = canonical_content(self.type, target)
                target = next(
                    (v for v in declared if canonical_content(self.type, v) == target),
                    target,
                )
            if target not in declared:
                raise _invalid(
                    f"{what} gives a record to {target!r}, which is not one of its "
                    + ("servers" if self.servers else "values")
                )
            current = canonical_content(self.type, current)
            if not self.servers and current != target and current in declared:
                raise _invalid(
                    f"{what} changes the record that holds {current!r}, which is "
                    "also declared"
                )
            pairs[current] = target
        if len(pairs) != len(adopt) or len(set(pairs.values())) != len(pairs):
            raise _invalid(f"{what} names a record or a declared value twice")
        object.__setattr__(self, "adopt", tuple(sorted(pairs.items())))

    @property
    def adopts(self) -> dict[str, str]:
        """Declared value (or server name) -> the content of the existing
        record it takes over, for the pairs ``adopt`` names."""
        pairs: Any = self.adopt
        if not isinstance(pairs, tuple):
            return {}
        return {declared: current for current, declared in pairs}

    @property
    def key(self) -> str:
        """``name.zone/TYPE`` (``@`` for the apex)."""
        return f"{self.name}.{self.zone}/{self.type}"

    @property
    def resource_name(self) -> str:
        """The OpenTofu resource name: ``record-<zone>-<name>-<type>`` as a label."""
        name = {"@": "apex", "*": "wildcard"}.get(self.name, self.name)
        text = f"record-{self.zone}-{name}-{self.type}".lower()
        return re.sub(r"[^a-z0-9-]+", "-", text.replace("*", "wildcard"))

    def describe(self) -> dict[str, Any]:
        return {
            "zone": self.zone,
            "name": self.name,
            "type": self.type,
            "ttl": self.ttl,
            "value": list(self.value) if isinstance(self.value, tuple) else None,
            "servers": [item.name for item in self.servers],
            **(
                {"adopt": dict(self.adopt) if isinstance(self.adopt, tuple) else True}
                if self.adopt
                else {}
            ),
        }


@dataclass(frozen=True)
class Infrastructure:
    """Everything one OpenTofu state holds: servers and DNS records.

    :param name: Names the state (``piceli.io/infra=<name>`` on every resource).
    :param servers: The :class:`Server` s.
    :param records: The :class:`DnsRecord` s.
    :param state_dir: Where the encrypted state lives (default
        ``$XDG_STATE_HOME/piceli/infra/<name>``); never inside a Git work tree.
    :param state_key: The local credential holding the state passphrase
        (``piceli secrets state-key NAME``; default ``<name>-state``).
    :param backend: Where the encrypted state is stored: ``LocalState()``
        (default, the state directory) or ``HttpState(...)``.
    :param home: The cluster whose GitOps controller deploys onto these
        machines; ``piceli infra register`` then also gives that controller
        the new cluster's credentials (multi-cluster registration).
    :param buckets: The :class:`Bucket` s (object storage).
    """

    name: str
    servers: tuple[Server, ...] = ()
    records: tuple[DnsRecord, ...] = ()
    state_dir: Path | None = None
    state_key: str | None = None
    backend: StateBackend | None = None
    home: Cluster | None = None
    buckets: tuple[Bucket, ...] = ()

    def __post_init__(self) -> None:
        from piceli.infra import Cluster
        from piceli.infra.machines.state import LocalState, StateBackend
        from piceli.profiles import ProfileError, check_name

        _name(self.name, "Infrastructure name")
        servers = _tuple(self.servers, "Infrastructure(servers=)")
        records = _tuple(self.records, "Infrastructure(records=)")
        if not all(isinstance(item, Server) for item in servers):
            raise _invalid("Infrastructure servers are Server objects")
        if not all(isinstance(item, DnsRecord) for item in records):
            raise _invalid("Infrastructure records are DnsRecord objects")
        buckets = _tuple(self.buckets, "Infrastructure(buckets=)")
        if not all(isinstance(item, Bucket) for item in buckets):
            raise _invalid("Infrastructure buckets are Bucket objects")
        if len({item.name for item in buckets}) != len(buckets):
            raise _invalid("a bucket is declared twice")
        key_names = [key.name for item in buckets for key in item.keys]
        if len(set(key_names)) != len(key_names):
            raise _invalid("two buckets declare S3 keys with the same name")
        object.__setattr__(self, "servers", servers)
        object.__setattr__(self, "records", records)
        object.__setattr__(self, "buckets", buckets)
        names = [item.name for item in servers]
        if len(set(names)) != len(names):
            raise _invalid("a server is declared twice")
        for record in records:
            for item in record.servers:
                if item.name not in names or self.server(item.name) != item:
                    raise _invalid(
                        f"DnsRecord {record.key}: server {item.name} is not in servers="
                    )
        keys = [record.key for record in records]
        if len(set(keys)) != len(keys):
            raise _invalid("a DNS record set is declared twice")
        firewalls: dict[str, Firewall] = {}
        ips: dict[str, str] = {}
        for item in servers:
            if isinstance(item.firewall, Firewall):
                seen = firewalls.setdefault(item.firewall.name, item.firewall)
                if seen != item.firewall:
                    raise _invalid(
                        f"two different firewalls are named {item.firewall.name}"
                    )
            for ip in item.primary_ips():
                if ips.setdefault(ip.name, item.name) != item.name:
                    raise _invalid(f"PrimaryIp {ip.name} is given to two servers")
        images: dict[str, Server] = {}
        for item in servers:
            if isinstance(item.image, Image):
                seen_by = images.setdefault(item.image.name, item)
                if seen_by.image != item.image or seen_by.provider != item.provider:
                    raise _invalid(
                        f"two different images (or providers) are named {item.image.name}"
                    )
        providers: dict[str, Provider] = {}
        for provider in (
            [item.provider for item in servers]
            + [r.provider for r in records]
            + [b.provider for b in buckets]
        ):
            assert provider is not None
            if providers.setdefault(provider.name, provider) != provider:
                raise _invalid(f"two different {provider.name} providers are declared")
        if self.state_dir is not None:
            if not isinstance(self.state_dir, (str, Path)):
                raise _invalid("Infrastructure(state_dir=) is a path")
            object.__setattr__(self, "state_dir", Path(self.state_dir).expanduser())
        key = self.state_key if self.state_key is not None else f"{self.name}-state"
        try:
            check_name(key)
        except ProfileError:
            raise _invalid(
                "Infrastructure(state_key=) must be a credential name"
            ) from None
        object.__setattr__(self, "state_key", key)
        taken = {key} | {
            p.credentials for p in providers.values() if p.credentials is not None
        }
        for name in key_names:
            if name in taken:
                raise _invalid(
                    f"S3Key {name}: the name is the state key or a provider credential"
                )
        backend = self.backend if self.backend is not None else LocalState()
        if not isinstance(backend, StateBackend):
            raise _invalid("Infrastructure(backend=) is LocalState() or HttpState(...)")
        object.__setattr__(self, "backend", backend)
        if self.home is not None and not isinstance(self.home, Cluster):
            raise _invalid("Infrastructure(home=) is a piceli.infra.Cluster")

    def server(self, name: str) -> Server | None:
        """The declared server ``name``, if any."""
        return next((item for item in self.servers if item.name == name), None)

    def providers(self) -> list[Provider]:
        """Each provider once, sorted by name."""
        found: dict[str, Provider] = {}
        for item in self.servers:
            found.setdefault(item.provider.name, item.provider)
        for record in self.records:
            assert record.provider is not None
            found.setdefault(record.provider.name, record.provider)
        for bucket in self.buckets:
            found.setdefault(bucket.provider.name, bucket.provider)
        return [found[name] for name in sorted(found)]

    def images(self) -> list[tuple[Image, Provider]]:
        """Each uploaded image once (with its provider), sorted by name."""
        found: dict[str, tuple[Image, Provider]] = {}
        for item in self.servers:
            if isinstance(item.image, Image):
                found.setdefault(item.image.name, (item.image, item.provider))
        return [found[name] for name in sorted(found)]

    def firewalls(self) -> list[Firewall]:
        """Each firewall once, sorted by name."""
        found: dict[str, Firewall] = {}
        for item in self.servers:
            if isinstance(item.firewall, Firewall):
                found.setdefault(item.firewall.name, item.firewall)
        return [found[name] for name in sorted(found)]

    def s3_keys(self) -> list[tuple[S3Key, Bucket]]:
        """Each declared :class:`S3Key` with its bucket, in declaration order."""
        return [(key, bucket) for bucket in self.buckets for key in bucket.keys]

    def describe(self) -> dict[str, Any]:
        """The declaration as data (``piceli.infra.v1``); no credentials, no paths."""
        body: dict[str, Any] = {
            "schema": "piceli.infra.v1",
            "name": self.name,
            "servers": [item.describe() for item in self.servers],
            "firewalls": [item.describe() for item in self.firewalls()],
            "records": [item.describe() for item in self.records],
            "providers": [item.describe() for item in self.providers()],
            "backend": self.backend.describe() if self.backend is not None else None,
        }
        images = self.images()
        if images:
            body["images"] = [image.describe() for image, _ in images]
        if self.buckets:
            body["buckets"] = [item.describe() for item in self.buckets]
        return body
