"""``piceli approve``: read the whole request an agent made, and sign it.

What is printed comes from the bytes that are signed, and from nothing else.
The signature is made by ``ssh-keygen``, without the ssh-agent, so a passphrase
is asked for every time and a hardware key every time wants a touch.

Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import difflib
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli.bounds import printable
from piceli.k8s.cli.release import _adoption_note, _emit, _refusals, _refuse, _say

_RBAC = frozenset({"Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"})
_DECODED = "(decoded) "
#: Comparing longer texts line by line can take minutes: both are shown whole.
_DIFF_LINES = 2000


def register(app: typer.Typer) -> None:
    app.command("approve")(approve)


def approve(
    request: Annotated[
        Path,
        typer.Argument(
            metavar="REQUEST", help="The request file that `piceli mcp` made"
        ),
    ],
    key: Annotated[
        Path,
        typer.Option(
            "--key",
            help="Your SSH private key: a hardware key, or an ed25519 key with a "
            "passphrase",
            show_default=False,
        ),
    ],
) -> None:
    """Read what an agent wants to change and approve it with your SSH key."""
    from piceli.approval.keys import ApprovalError
    from piceli.approval.request import decode, expired

    try:
        try:
            data = request.expanduser().read_bytes()
        except OSError:
            raise ApprovalError(
                "approval-request-invalid", f"cannot read {request}"
            ) from None
        value = decode(data)
        if expired(value, datetime.now(UTC)):
            raise ApprovalError(
                "approval-expired", "this request expired; have it planned again"
            )
        if not value["changes"]:
            raise ApprovalError("approval-nothing", "this plan changes nothing")
        if not (sys.stdin.isatty() and sys.stderr.isatty()):
            raise ApprovalError(
                "approval-needs-terminal",
                "a person approves in a terminal: run this command yourself, not "
                "through an agent or a pipe",
            )
        _check_key(key)
        for line in (*describe(value), *summary(value)):
            _say(line)
        answer = typer.prompt(
            f"Type the name ({value['name']}) to approve all of this",
            default="",
            show_default=False,
            err=True,
        )
        if answer != value["name"]:
            raise ApprovalError("approval-declined", "not approved; nothing was signed")
        signature = _sign(key, data)
    except _refusals() as error:
        _refuse(error)
        return
    target = request.expanduser().with_suffix(".sig")
    try:
        target.write_text(signature)
        written: str | None = str(target)
        _say(f"approved; the signature is in {target}. Tell the agent to apply it")
    except OSError:
        written = None
        _say("approved; give the signature below to the agent")
    _emit(
        {
            "state": "approved",
            "request": value["id"],
            "signature": signature,
            "signature_file": written,
        }
    )


# ------------------------------------------------------------------- signing


def _ssh_keygen(*args: str, **options: Any) -> subprocess.CompletedProcess[bytes]:
    from piceli.approval.keys import ApprovalError

    # Without the agent: a key loaded there signs without asking anybody.
    environment = {k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK"}
    try:
        return subprocess.run(
            ["ssh-keygen", *args], env=environment, check=False, **options
        )
    except OSError:
        raise ApprovalError(
            "approval-sign-failed", "ssh-keygen (OpenSSH) is not installed"
        ) from None


def _check_key(key: Path) -> None:
    """Refuse a key that would sign without a person."""
    from piceli.approval.keys import HARDWARE, PLAIN, ApprovalError

    path = str(key.expanduser())
    # Succeeds only for a key without a passphrase.
    opened = _ssh_keygen("-y", "-P", "", "-f", path, capture_output=True)
    if opened.returncode == 0:
        kind = opened.stdout.decode(errors="replace").split(maxsplit=1)[0]
        if kind == PLAIN:
            raise ApprovalError(
                "approval-key-unprotected",
                "this key has no passphrase, so any program that reads the file "
                f"could approve for you; set one: ssh-keygen -p -f {path}",
            )
        if kind not in HARDWARE:
            raise ApprovalError(
                "approval-sign-failed",
                f"a {printable(kind)} key cannot approve: use an ssh-ed25519 key or "
                "a hardware key",
            )
    elif not key.expanduser().is_file():
        raise ApprovalError("approval-sign-failed", f"cannot read the key {key}")


def _sign(key: Path, data: bytes) -> str:
    from piceli.approval.keys import PURPOSE, ApprovalError

    done = _ssh_keygen(
        "-Y",
        "sign",
        "-n",
        PURPOSE,
        "-f",
        str(key.expanduser()),
        input=data,
        stdout=subprocess.PIPE,
    )
    if done.returncode != 0 or not done.stdout:
        raise ApprovalError("approval-sign-failed", "ssh-keygen did not sign")
    return done.stdout.decode("ascii", errors="replace")


# ------------------------------------------------------------------- showing


def describe(request: Mapping[str, Any]) -> Iterator[str]:
    """Every line a person needs to read, the most dangerous first."""
    what = (
        "return to an earlier release" if request["intent"] == "rollback" else "change"
    )
    yield f"An agent asks to {what}:"
    yield f"  name       {request['name']}"
    yield f"  context    {request['context']}"
    yield f"  cluster    {request['cluster_id']}"
    yield f"  namespace  {request['namespace']}"
    yield f"  release    {request['release']}"
    yield f"  expires    {request['expires_at']}"
    first = list(_first(request))
    if first:
        yield ""
        yield "Look at these first:"
        yield from (f"  ! {printable(line)}" for line in first)
    for entry in request["changes"]:
        yield ""
        yield from _entry(entry)
    for title, names in (
        ("Unchanged", request["unchanged"]),
        ("Helm hooks left out", request["left_out"]),
        ("No longer in the input, kept in the cluster", request["kept"]),
    ):
        if names:
            yield ""
            yield f"{title}: {', '.join(map(printable, names))}"
    yield ""
    yield f"plan hash  {request['plan_hash']}"


def summary(request: Mapping[str, Any]) -> Iterator[str]:
    """The last lines before the question: a long change may have pushed the
    first ones off the screen."""
    changes = len(request["changes"])
    yield ""
    yield f"That was {changes} change{'' if changes == 1 else 's'}, all shown above."
    first = list(_first(request))
    if first:
        yield "Before you approve, once more:"
        yield from (f"  ! {printable(line)}" for line in first)


def _first(request: Mapping[str, Any]) -> Iterator[str]:
    options = request["options"]
    for entry in request["changes"]:
        where = f"{entry['kind']}/{entry['name']}"
        operation = entry["operation"]
        if operation == "delete":
            yield f"deletes {where}"
        if operation == "replace":
            yield f"deletes {where} and creates it again"
        if operation == "adopt":
            yield f"takes over {where}, which something else made"
        if entry.get("notes", {}).get("expected_not_ready"):
            yield (
                f"{where} is declared expected not ready: nothing waits for it, and "
                "its failure is not reported as one"
            )
        if entry["kind"] == "Secret" and operation != "delete":
            yield f"writes the Secret {entry['name']}"
        if entry["kind"] in _RBAC:
            yield f"changes permissions: {where}"
        elif entry.get("cluster_scoped"):
            yield f"changes the whole cluster, not only the namespace: {where}"
        for image in sorted(set(_images(entry.get("object"), entry.get("fields")))):
            yield (
                f"{where} runs the image {image}, named by a tag: what it holds can "
                "change after you approve"
            )
        for reason in sorted(set(_powers(entry.get("object"), entry.get("fields")))):
            yield f"{where} {reason}"
    if options.get("skip_hooks") and request["left_out"]:
        yield "leaves out Helm hooks (listed at the end)"
    for item in request["drift"]:
        yield (
            f"overwrites fields of {item['object']} that {', '.join(item['managers'])} "
            "also sets"
        )


def _leaves(*values: Any) -> Iterator[tuple[str, Any]]:
    """Every (key, value) in an object."""
    for value in values:
        if isinstance(value, Mapping):
            for key, item in value.items():
                yield str(key), item
                yield from _leaves(item)
        elif isinstance(value, list):
            yield from _leaves(*value)


def _new(entry_object: Any, fields: Any) -> Iterator[tuple[str, Any]]:
    """Every (key, value) that a change writes."""
    yield from _leaves(entry_object)
    for change in fields or ():
        yield change["path"].rpartition("/")[2], change["after"]
        yield from _leaves(change["after"])


def _images(entry_object: Any, fields: Any) -> Iterator[str]:
    for key, value in _new(entry_object, fields):
        if key == "image" and isinstance(value, str) and "@sha256:" not in value:
            yield value


def _powers(entry_object: Any, fields: Any) -> Iterator[str]:
    for change in fields or ():
        path = change["path"].split("/")
        if change["op"] == "remove":
            continue
        if path[-1] == "serviceAccountName":
            yield f"gets the permissions of the service account {change['after']}"
        # A change inside one of them names only its last part.
        if "hostPath" in path[:-1]:
            yield "reads or writes files of its node (hostPath)"
        if path[-2:] == ["capabilities", "add"] or path[-3:-1] == [
            "capabilities",
            "add",
        ]:
            yield from _capabilities(change["after"])
    for key, value in _new(entry_object, fields):
        if key == "privileged" and value is True:
            yield "runs a privileged container, which controls its node"
        elif key == "hostPath" and value:
            yield "reads or writes files of its node (hostPath)"
        elif key == "hostProcess" and value is True:
            yield "runs as a process of its Windows node"
        elif key == "allowPrivilegeEscalation" and value is True:
            yield "may gain more privileges than it starts with"
        elif key == "procMount" and value == "Unmasked":
            yield "sees all of its node's /proc"
        elif key == "capabilities" and isinstance(value, Mapping):
            yield from _capabilities(value.get("add"))
        elif key in {"hostNetwork", "hostPID", "hostIPC"} and value is True:
            yield f"shares its node's {key[4:]}"


def _capabilities(value: Any) -> Iterator[str]:
    for item in value if isinstance(value, list) else [value]:
        if item:
            yield f"gets the Linux capability {item}"


def _entry(entry: Mapping[str, Any]) -> Iterator[str]:
    notes = entry.get("notes", {})
    yield (
        f"{entry['operation'].upper()} {printable(entry['kind'])}/"
        f"{printable(entry['name'])} ({printable(entry['api_version'])})"
        + _adoption_note(notes.get("adoption"))
    )
    if "replace" in notes:
        yield f"  deletes the object with uid {notes['replace']['deletes_uid']} first"
    for pointer in (*notes.get("removes", ()), *notes.get("metadata_only", ())):
        yield f"  field: {printable(pointer)}"
    if entry.get("maybe_unchanged"):
        yield "  (it may already be like this: the values it has now are hidden)"
    if entry.get("follows_secrets"):
        yield "  (its pods restart if a Secret they use changed)"
    is_secret = entry["kind"] == "Secret"
    for item in entry.get("fields", ()):
        yield from _field(item, is_secret)
    if "object" in entry:
        yield from _block(_readable(entry["object"]) if is_secret else entry["object"])
    if entry.get("hidden"):
        yield "  hidden (set by a release that was approved before):"
        yield from (f"    {printable(pointer)}" for pointer in entry["hidden"])


def _text(value: Any) -> str | None:
    """The text in a Secret's base64 value, when it is text."""
    try:
        return base64.b64decode(value, validate=True).decode()
    except (ValueError, TypeError):
        return None


def _readable(secret: Mapping[str, Any]) -> dict[str, Any]:
    data = secret.get("data")
    if not isinstance(data, Mapping):
        return dict(secret)
    shown = {
        key: item if (text := _text(item)) is None else _DECODED + text
        for key, item in data.items()
    }
    return {**secret, "data": shown}


def _field(change: Mapping[str, Any], is_secret: bool) -> Iterator[str]:
    before, after = change["before"], change["after"]
    if is_secret and change["path"].startswith("/data/"):
        text = _text(after)
        after = after if text is None else _DECODED + text
    symbol = {"add": "+", "remove": "-", "replace": "~"}.get(change["op"], "?")
    yield f"  {symbol} {printable(change['path'])}"
    if change["op"] == "remove":
        yield from _block(before, "    was: ")
    elif change["op"] == "add":
        yield from _block(after, "    ")
    elif isinstance(before, str) and isinstance(after, str) and "\n" in before + after:
        # Only "\n" ends a line here: `splitlines` also splits at other
        # characters and drops them, so a change of those would not show.
        old, new = before.split("\n"), after.split("\n")
        if len(old) + len(new) > _DIFF_LINES:
            yield from _block(before, "    from: ")
            yield from _block(after, "    to:   ")
            return
        yield from (
            f"    {printable(line)}"
            for line in difflib.unified_diff(old, new, "now", "after", lineterm="")
        )
    else:
        yield from _block(before, "    from: ")
        yield from _block(after, "    to:   ")


def _block(value: Any, prefix: str = "    ") -> Iterator[str]:
    """``value`` whole, as YAML: scripts on their own lines, odd characters escaped."""
    import yaml

    class Dumper(yaml.SafeDumper):
        def ignore_aliases(self, data: Any) -> bool:
            return True

    def text(dumper: Any, item: str) -> Any:
        lines = item.split("\n")
        plain = len(lines) > 1 and all(line.isprintable() for line in lines)
        return dumper.represent_scalar(
            "tag:yaml.org,2002:str", item, style="|" if plain else None
        )

    Dumper.add_representer(str, text)
    out = yaml.dump(
        value, Dumper=Dumper, sort_keys=False, default_flow_style=False, width=10**6
    )
    lines = out.removesuffix("...\n").rstrip("\n").split("\n")
    yield prefix + printable(lines[0])
    yield from (" " * len(prefix) + printable(line) for line in lines[1:])
