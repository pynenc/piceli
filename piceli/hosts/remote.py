"""Talk to a host agent over SSH; decide a wait (0.24.0).

No Kubernetes and no cache access: ``ssh`` (``BatchMode``, strict host key
checking) runs ``cat`` of the status file, so ``piceli host status`` and
``piceli host wait`` work with every cluster down. :func:`control` runs the
agent once for ``piceli host pin|unpin|rollback``; :func:`age_key_state`,
:func:`file_state` and :func:`write_age_key` serve ``piceli host secrets``
(a secret goes on ssh's stdin, never in an argument, and is compared by its
sha256, never read back). :func:`rewrap` (0.109.0) gives a sops file a new
age recipient through a host whose key opens it: the stanzas go on the
agent's stdin and the new ones come back; the data key never leaves the
host. Importing this module is side-effect free.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from piceli.hosts.model import STATE_DIR, HostError, SshTarget

__all__ = [
    "age_key_state",
    "control",
    "file_state",
    "matches",
    "outcome",
    "read_status",
    "rewrap",
    "ssh_argv",
    "ssh_message",
    "unsigned",
    "write_age_key",
]

STATUS_PATH = f"{STATE_DIR}/status.json"
#: The agent's command, on the PATH of every system with its module.
AGENT = "/run/current-system/sw/bin/piceli-host-agent"
#: A pin may fetch a whole system: the agent's realise and switch limits.
CONTROL_SECONDS = 4 * 3600
_HEX = re.compile(r"[0-9a-f]{7,64}")
_LIMIT = 4 << 20
#: 0.26.2: a status read gives up within this: the connection (10 s), a
#: silent session (keepalives every 5 s, 2 unanswered) and the whole command.
STATUS_SECONDS = 30
#: 0.58.0: where status reads keep their shared connection (``%C`` is a
#: hash of the host, port and user; a short path, as sockets need one), and
#: how long it stays open after the last read.
CONTROL_PATH = "~/.ssh/piceli-%C"
CONTROL_PERSIST_SECONDS = 60
#: What ``ssh`` prints when it never got a session: no route, refused,
#: unresolved, the host key or the login. Anything else after an exit 255
#: (nothing at all, ``closed by remote host``) is a session that broke.
_UNREACHABLE = (
    "connect to host", "could not resolve", "no route", "network is unreachable",
    "connection refused", "connection timed out", "operation timed out",
    "host key verification failed", "remote host identification has changed",
    "permission denied", "too many authentication failures",
    "no matching host key", "kex_exchange_identification", "banner exchange",
)  # fmt: skip


def ssh_argv(
    target: SshTarget,
    known_hosts: Path | None = None,
    remote: list[str] | None = None,
    *,
    alive: tuple[int, int] = (30, 3),
) -> list[str]:
    """``ssh`` running ``remote`` (default: reading the status file): no
    prompt, a known host key only; as root, else through ``sudo -n``.
    ``alive`` is ``(ServerAliveInterval, ServerAliveCountMax)``: a session
    silent that long is closed."""
    ssh = shutil.which("ssh")
    if ssh is None:
        raise HostError("host-unreachable", "ssh was not found on PATH")
    files = ["~/.ssh/known_hosts", *([str(known_hosts)] if known_hosts else [])]
    words = remote or ["cat", "--", STATUS_PATH]
    if remote is not None and target.user != "root":
        words = ["sudo", "-n", *words]
    # 0.58.0: status reads (a wait polls every few seconds) share one
    # connection, so the host sees one login, not a session (and a user
    # manager started and stopped) per poll.
    shared = (
        []
        if remote is not None
        else [
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={CONTROL_PATH}",
            "-o", f"ControlPersist={CONTROL_PERSIST_SECONDS}",
        ]
    )  # fmt: skip
    return [
        ssh,
        *shared,
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={' '.join(files)}",
        "-o", "ConnectTimeout=10",
        "-o", f"ServerAliveInterval={alive[0]}",
        "-o", f"ServerAliveCountMax={alive[1]}",
        "-p", str(target.port),
        "-l", target.user,
        "--", target.address,
        *words,
    ]  # fmt: skip


def _ssh(
    target: SshTarget,
    remote: list[str] | None,
    *,
    known_hosts: Path | None,
    runner: Callable[..., Any],
    timeout: float,
    data: bytes | None = None,
    alive: tuple[int, int] = (30, 3),
) -> Any:
    try:
        done = runner(
            ssh_argv(target, known_hosts, remote, alive=alive),
            **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}),
            capture_output=True,
            timeout=timeout,
        )
    except OSError:
        raise HostError("host-unreachable", f"ssh to {target.address} failed") from None
    except subprocess.TimeoutExpired as hung:
        said = ssh_message(hung.stderr)
        raise HostError(
            "host-ssh-failed",
            f"ssh to {target.address} did not finish in {timeout:g}s"
            + (f": {said}" if said else ""),
        ) from None
    if done.returncode == 255:
        said = ssh_message(done.stderr)
        if any(mark in said.lower() for mark in _UNREACHABLE):
            raise HostError("host-unreachable", f"ssh to {target.address}: {said}")
        raise HostError(
            "host-ssh-failed",
            f"ssh to {target.address}: "
            + (said or "the session closed with no exit status"),
        )
    return done


def ssh_message(stderr: bytes | str | None) -> str:
    """The last line ``ssh`` printed (its diagnostic), printable, at most
    200 characters; a remote command's output is never on ssh's stderr
    here (status reads print nothing there)."""
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    return "".join(c for c in last if c.isprintable())[:200]


def control(
    target: SshTarget,
    action: str,
    tag: str | None = None,
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Run ``piceli-host-agent ACTION [TAG]`` once on the host; its result."""
    done = _ssh(
        target, [AGENT, action, *([tag] if tag else [])], known_hosts=known_hosts,
        runner=runner, timeout=CONTROL_SECONDS,
    )  # fmt: skip
    value: Any = None
    if done.returncode == 0 and done.stdout:
        try:
            value = json.loads(done.stdout[:_LIMIT].decode("utf-8", "replace"))
        except ValueError:
            value = None
    if not isinstance(value, dict) or value.get("action") != action:
        raise HostError(
            "host-control-unsupported",
            f"{target.address} did not run piceli-host-agent {action}: render the "
            "module with this Piceli and switch once",
        )
    return value


#: How long a rewrap on the host may take (pure Python X25519, a few stanzas).
REWRAP_SECONDS = 120


def rewrap(
    target: SshTarget,
    stanzas: Sequence[str],
    recipients: Sequence[str],
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> list[dict[str, str]]:
    """``[{"recipient", "enc"}]`` for ``recipients``: ``piceli-host-agent
    rewrap`` opens the sops data key from one of ``stanzas`` with the host's
    age key and wraps it for each recipient (``host-rewrap-failed``)."""
    request = json.dumps({"stanzas": list(stanzas), "recipients": list(recipients)})
    done = _ssh(
        target, [AGENT, "rewrap"], known_hosts=known_hosts, runner=runner,
        timeout=REWRAP_SECONDS, data=request.encode("utf-8"),
    )  # fmt: skip
    value: Any = None
    try:
        value = json.loads((done.stdout or b"")[:_LIMIT].decode("utf-8", "replace"))
    except ValueError:
        value = None
    if done.returncode == 0 and isinstance(value, dict):
        entries = value.get("entries")
        if isinstance(entries, list) and all(
            isinstance(e, dict)
            and isinstance(e.get("recipient"), str)
            and isinstance(e.get("enc"), str)
            for e in entries
        ):
            return [{"recipient": e["recipient"], "enc": e["enc"]} for e in entries]
    code = value.get("error") if isinstance(value, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9-]{1,60}", code):
        reason = {
            "host-rewrap-failed": "the host's age key opens none of the file's stanzas",
            "host-age-key-missing": "the host has no readable age key file",
            "host-rewrap-invalid": "the host refused the request (a stanza or recipient)",
        }.get(code, code)
    else:
        said = ssh_message(done.stderr)
        reason = (
            "piceli-host-agent rewrap did not run: render the module with this "
            "Piceli and switch once" + (f" ({said})" if said else "")
        )
    raise HostError("host-rewrap-failed", f"{target.address}: {reason}")


def _key_line(identity: str) -> str:
    return hashlib.sha256(identity.strip().encode()).hexdigest()


def age_key_state(
    target: SshTarget,
    path: str,
    identity: str,
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """``same``, ``different`` or ``absent``: what the host's key file holds.

    The host prints the sha256 of the file's ``AGE-SECRET-KEY-1`` line (a
    fingerprint, never the key), compared here with the identity's."""
    script = (
        f"if [ -e {shlex.quote(path)} ]; then "
        f"grep -o 'AGE-SECRET-KEY-1[0-9A-Z]*' {shlex.quote(path)} | head -n 1 "
        "| tr -d '\\n' | sha256sum | cut -d ' ' -f 1; else echo absent; fi"
    )
    done = _ssh(
        target, ["sh", "-c", shlex.quote(script)], known_hosts=known_hosts,
        runner=runner, timeout=60,
    )  # fmt: skip
    found = (done.stdout or b"").decode("ascii", "replace").strip()
    if done.returncode != 0 or not re.fullmatch(r"absent|[0-9a-f]{64}", found):
        raise HostError("host-secret-write-failed", "the key file could not be read")
    if found == "absent":
        return "absent"
    return "same" if found == _key_line(identity) else "different"


def file_state(
    target: SshTarget,
    path: str,
    content: bytes,
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """``same``, ``different`` or ``absent``: whether the host's file holds
    exactly ``content`` (the host prints its sha256, never the file)."""
    quoted = shlex.quote(path)
    script = (
        f"if [ -e {quoted} ]; then sha256sum {quoted} | cut -d ' ' -f 1; "
        "else echo absent; fi"
    )
    done = _ssh(
        target, ["sh", "-c", shlex.quote(script)], known_hosts=known_hosts,
        runner=runner, timeout=60,
    )  # fmt: skip
    found = (done.stdout or b"").decode("ascii", "replace").strip()
    if done.returncode != 0 or not re.fullmatch(r"absent|[0-9a-f]{64}", found):
        raise HostError("host-secret-write-failed", "the file could not be read")
    if found == "absent":
        return "absent"
    return "same" if found == hashlib.sha256(content).hexdigest() else "different"


def write_age_key(
    target: SshTarget,
    path: str,
    content: bytes,
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Write ``content`` (on stdin) to ``path``: a temporary file in its
    directory, ``0600`` root, renamed over it (any secret file, also the
    cache's read keys)."""
    quoted = shlex.quote(path)
    script = (
        "set -eu; umask 077; "
        f'd=$(dirname {quoted}); mkdir -p "$d"; '
        't=$(mktemp "$d/.piceli-age.XXXXXX"); trap \'rm -f "$t"\' EXIT; '
        'cat > "$t"; chmod 0600 "$t"; chown 0:0 "$t"; '
        f'mv -f "$t" {quoted}; trap - EXIT'
    )
    done = _ssh(
        target, ["sh", "-c", shlex.quote(script)], known_hosts=known_hosts,
        runner=runner, timeout=120, data=content,
    )  # fmt: skip
    if done.returncode != 0:
        raise HostError("host-secret-write-failed", "writing the key file failed")


def activate(
    target: SshTarget,
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> bool:
    """Re-run the current system's activation (``switch-to-configuration
    switch``), so sops-nix decrypts with the new key."""
    done = _ssh(
        target, ["/run/current-system/bin/switch-to-configuration", "switch"],
        known_hosts=known_hosts, runner=runner, timeout=1800,
    )  # fmt: skip
    return bool(done.returncode == 0)


def read_status(
    target: SshTarget,
    *,
    known_hosts: Path | None = None,
    runner: Callable[..., Any] = subprocess.run,
    timeout: float = STATUS_SECONDS,
) -> dict[str, Any]:
    """The agent's status (``host-unreachable``, ``host-ssh-failed``,
    ``host-status-missing``); never longer than ``timeout``."""
    done = _ssh(
        target,
        None,
        known_hosts=known_hosts,
        runner=runner,
        timeout=timeout,
        alive=(5, 2),
    )  # the status file is readable by anyone: no sudo
    if done.returncode != 0 or not done.stdout:
        raise HostError(
            "host-status-missing",
            f"{target.address} has no {STATUS_PATH}: is the agent's module imported?",
        )
    try:
        value = json.loads(done.stdout[:_LIMIT])
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise HostError("host-status-missing", "the status file is not JSON")
    return value


def matches(entry: Mapping[str, Any] | None, rev: str) -> bool:
    """Whether a build (``current``, an attempt) is ``rev``: a commit prefix
    of 7+ hex digits, or a tag."""
    if not isinstance(entry, Mapping):
        return False
    commit = str(entry.get("commit") or "")
    if _HEX.fullmatch(rev) and commit.startswith(rev):
        return True
    return entry.get("tag") == rev


def unsigned(status: Mapping[str, Any], rev: str) -> bool:
    """Whether the host's last poll refused ``rev`` only because its second
    signature is missing (``piceli host countersign``, 0.131.0)."""
    poll = status.get("poll")
    return (
        isinstance(poll, Mapping)
        and poll.get("reason") == "host-second-signature-missing"
        and matches(poll, rev)
    )


def _published(entry: Any) -> str:
    return str(entry.get("published_at") or "") if isinstance(entry, Mapping) else ""


def outcome(
    status: Mapping[str, Any], rev: str, published_after: str | None = None
) -> tuple[str, str | None]:
    """``("deployed"|"failed"|"waiting", reason)`` of ``rev`` on the host.

    Only the newest publication of ``rev`` counts: the newest ``published_at``
    the host has seen for it (its last poll, an attempt in progress, its
    attempts) or ``published_after``, when it is newer. A failure of an older
    publication is pending until the agent records an attempt of that one.
    """
    if matches(status.get("current"), rev):
        return "deployed", None
    hold = status.get("hold")
    if isinstance(hold, Mapping) and hold.get("kind"):
        # Pinned or rolled back: it moves to nothing else until unpinned.
        return "failed", "host-pinned"
    attempt, poll = status.get("last_attempt"), status.get("poll")
    history = status.get("history")
    seen = [
        _published(entry)
        for entry in (poll, status.get("in_progress"), attempt,
                      *(history if isinstance(history, list) else ()))
        if matches(entry, rev)
    ]  # fmt: skip
    newest = max([published_after or "", *seen])
    if (
        matches(attempt, rev)
        and isinstance(attempt, Mapping)
        and _published(attempt) >= newest
    ):
        state = attempt.get("state")
        if state == "rolled-back":
            return "failed", "host-rolled-back"
        if state in ("failed", "rejected"):
            return "failed", "host-deploy-failed"
    if (
        isinstance(poll, Mapping)
        and poll.get("state") == "skipped"
        and matches(poll, rev)
        and _published(poll) >= newest
    ):
        return "failed", "host-deploy-failed"
    return "waiting", None
