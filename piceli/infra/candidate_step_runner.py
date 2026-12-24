"""The build host's side of a candidate step (0.99.0).

``piceli builder serve`` claims a wanted build of kind ``candidate-step``
(:mod:`piceli.gitops.candidate_steps`) only when its builder is this host
and this host's *own* composition declares the step: :func:`run_step` takes
that :class:`~piceli.gitops.candidate_steps.Step` (its command, secrets and
record paths), never what the controller's entry says. It:

1. writes the entry's candidate record to a file in an owner-only temporary
   directory, removed when the step ends;
2. runs the command in the checkout of the branch's head with a clean
   environment: ``PATH`` and ``HOME`` of the host,
   ``PICELI_CANDIDATE_COMMIT``, ``PICELI_CANDIDATE_FILE`` and each secret as
   ``PICELI_SECRET_<NAME>``; the timeout kills it and everything it started;
3. keeps a bounded tail of its output, every secret value replaced by
   ``***``;
4. lists the changed paths (``git status --porcelain -z``): each must match
   the step's ``records`` and the source's ``Source(records=)``; otherwise
   the step fails (``candidate-step-unrecorded-change``) and nothing is
   pushed. No change: the step passed with no commit;
5. commits them as :data:`IDENTITY`, ``candidate <c[:12]>: <step>``, and
   pushes the commit to the branch (never forced) with the build host's Git
   write credential, handed to Git through ``GIT_ASKPASS`` as the build
   host fetches private flake inputs (:func:`piceli.dev.nix_fetch.input_env`):
   never on a command line, in the environment of the command or in the
   output. A push the branch moved under is retried once on the new head
   (the one commit cherry-picked onto it); refused again, the step fails
   (``candidate-step-push-rejected``).

0.135.0: a release run's steps and checks (:mod:`piceli.gitops.release_runs`)
run the same way, as this host's own ``Release`` declares them. A step
without ``records`` commits and pushes nothing.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from piceli.gitops.candidate_steps import (
    COMMIT_LENGTH,
    FAILED,
    PUSH_REJECTED,
    TIMEOUT,
    UNRECORDED,
    Step,
    secret_variable,
)

Runner = Callable[..., subprocess.CompletedProcess[bytes]]
#: The author and committer of a step's commit.
IDENTITY_NAME = "Piceli"
IDENTITY_EMAIL = "piceli@users.noreply.example"
IDENTITY = f"{IDENTITY_NAME} <{IDENTITY_EMAIL}>"
#: Lines and characters of the command's output kept in the answer.
TAIL_LINES = 40
TAIL_CHARS = 4000
#: Bytes of the command's output read back (its end).
OUTPUT_BYTES = 256 * 1024
#: Changed paths named in a refusal.
NAMED_PATHS = 5
#: Seconds a Git command may take.
GIT_TIMEOUT = 300
_REV = re.compile(r"[0-9a-f]{40}")
_SCP = re.compile(r"^(?:[^@/]+@)?([^/:]+):(?!//)(.+)$")
_REJECTED = re.compile(
    r"\[rejected\]|non-fast-forward|fetch first|updates were rejected|\[remote rejected\].*(?:stale|cannot lock)",
    re.IGNORECASE,
)


class StepRefused(Exception):
    """The step cannot run (``code`` its reason); nothing was pushed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- the host's own


@dataclass(frozen=True)
class HostStep:
    """A step as this build host's own composition declares it.

    :param step: The :class:`~piceli.gitops.candidate_steps.Step`.
    :param branch: The branch it pushes to (``Step(branch=)``, else the
        candidate's ``release_branch``).
    :param source: The key of the source it commits to (``None``: unknown
        here; the entry's is used).
    :param url: That source's URL, when this host's modules declare it.
    :param records: That source's ``Source(records=)``.
    """

    step: Step
    branch: str
    source: str | None = None
    url: str | None = None
    records: tuple[str, ...] = ()


def host_steps(cluster: Any, values: Sequence[Any]) -> dict[str, HostStep]:
    """``{name: HostStep}`` of the steps the loaded cluster's
    ``Controller(candidate=Candidate(steps=...))`` declares and (0.135.0)
    those of the ``Release`` s among ``values``; ``values``: the
    values of the modules ``builder serve`` loaded (their ``Source`` s,
    ``NixRelease`` s and compositions), to find each step's source."""
    from piceli.gitops.candidate_steps import step_branch, step_source
    from piceli.gitops.release_runs import Release, steps_of
    from piceli.infra import Source
    from piceli.infra.nix_releases import NixRelease

    candidate = getattr(getattr(cluster, "controller", None), "candidate", None)
    steps = {step.name: step for step in getattr(candidate, "steps", ()) or ()}
    if candidate is not None:  # 0.135.0: a Release's own, "<Release>/<step>"
        for value in values:
            if isinstance(value, Release) and value.candidate == getattr(
                candidate, "environment", None
            ):
                steps |= {f"{value.name}/{s.name}": s for s in steps_of(value.phases)}
    if not steps:
        return {}
    sources: dict[str, Any] = {}
    releases: dict[str, Any] = {}
    for value in values:
        if isinstance(value, Source):
            sources.setdefault(value.key, value)
        elif isinstance(value, NixRelease):
            releases.setdefault(value.name, value)
        else:
            for item in getattr(value, "sources", None) or ():
                if isinstance(item, Source):
                    sources.setdefault(item.key, item)
    for release in releases.values():
        source = getattr(release, "source", None)
        if isinstance(source, Source):
            sources.setdefault(source.key, source)
    names = (*getattr(candidate, "releases", ()), *getattr(candidate, "rehearse", ()))
    release_sources = [releases[name].source.key for name in names if name in releases]
    branch = str(getattr(candidate, "release_branch", None) or "main")
    found: dict[str, HostStep] = {}
    for name, step in steps.items():
        key = step_source(step, release_sources)
        source = sources.get(key) if key is not None else None
        found[name] = HostStep(
            step=step,
            branch=step_branch(step, branch),
            source=key,
            url=None if source is None else str(source.url),
            records=tuple(getattr(source, "records", ()) or ()),
        )
    return found


def refusal(entry: Mapping[str, Any], own: HostStep | None, host: str) -> str | None:
    """Why build host ``host`` does not run the ``candidate-step`` ``entry``
    (``None``: it does). Its own composition must declare the step, on this
    host, to the same branch, source and URL: a controller cannot make it
    run another command or push elsewhere."""
    name = str(entry.get("step") or "")
    if own is None and entry.get("run"):
        return (
            f"this host's composition declares no Release with the step {name}; "
            "it runs no command for it"
        )
    if own is None:
        return (
            f"this host's composition declares no Candidate(steps=[Step({name!r})]); "
            "it runs no command for it"
        )
    if own.step.builder != host or entry.get("builder") != host:
        return f"step {name} runs on {own.step.builder}, not on {host}"
    if entry.get("branch") != own.branch:
        return (
            f"step {name} pushes to {own.branch} in this host's composition, "
            f"not {entry.get('branch')}"
        )
    if own.source is not None and entry.get("source") != own.source:
        return f"step {name} commits to {own.source}, not {entry.get('source')}"
    url = (entry.get("urls") or {}).get(str(entry.get("source") or ""))
    if own.url is not None and url != own.url:
        return f"step {name}: the entry names another URL of {own.source}"
    if entry.get("run") and entry.get("declared") != _own_digest(entry, own, url):
        return (
            f"step {name} is declared otherwise in this host's composition than in "
            "the plan that was approved: serve both from the same commit"
        )
    return None


def _own_digest(entry: Mapping[str, Any], own: HostStep, url: Any) -> str:
    """What this host would run for a release run's ``entry`` (0.135.0)."""
    from piceli.gitops.candidate_steps import declared
    from piceli.infra.nix_releases import digest

    records = own.records if own.url is not None else entry.get("source_records")
    source = str(own.source or entry.get("source"))
    return digest(declared(own.step, source, own.branch, str(url), records or ()))


# ---------------------------------------------------------------- secrets


def load_secrets(names: Sequence[str]) -> dict[str, str]:
    """The values of this host's Piceli secrets ``names``, whatever their
    kind (a git-token's value is its token).

    :raises InfraError: one is missing, unsafe or unreadable."""
    from piceli.infra.machines.credentials import load_credential, stored_kind
    from piceli.infra.machines.model import InfraError

    found: dict[str, str] = {}
    for name in names:
        _, kind = stored_kind(name)
        if kind is None:
            raise InfraError(
                "infra-credential-invalid", f"credential {name!r} is unreadable"
            )
        found[name] = load_credential(name, kind)
    return found


def load_push_credential(name: str) -> dict[str, str]:
    """``{host, username, token}`` of this host's ``git-token`` ``name``.

    :raises InfraError: missing, unsafe or another kind."""
    from piceli.dev.nix_inputs import load_git_token

    return load_git_token(name)


# ---------------------------------------------------------------- helpers


def mask(text: str, secrets: Sequence[str]) -> str:
    """``text`` with every secret value replaced by ``***`` (longest first)."""
    for value in sorted({item for item in secrets if item}, key=len, reverse=True):
        text = text.replace(value, "***")
    return text


def tail(output: bytes | str | None, secrets: Sequence[str]) -> str:
    """The last :data:`TAIL_LINES` lines of ``output``, masked, bounded."""
    text = (
        output.decode("utf-8", "replace")
        if isinstance(output, bytes)
        else str(output or "")
    )
    lines = text.replace("\r", "").splitlines()
    kept = mask("\n".join(lines[-(TAIL_LINES * 4) :]), secrets).splitlines()
    return "\n".join(kept[-TAIL_LINES:])[-TAIL_CHARS:]


def push_url(url: str, credential: Mapping[str, str] | None) -> str:
    """Where the step's commit goes: ``url`` itself without a credential (or
    for a local repository); an HTTPS URL of the same repository with one
    (``git@host:org/repo`` and ``ssh://`` URLs are pushed over HTTPS), only
    on the credential's own host.

    :raises StepRefused: ``candidate-step-push-rejected`` (another host)."""
    if credential is None:
        return url
    text = url.strip().removeprefix("git+")
    scp = _SCP.match(text) if "://" not in text else None
    if scp is not None and not text.startswith("/"):
        host, path = scp.group(1).lower(), scp.group(2)
    else:
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme in ("", "file"):
            return url  # a local repository: no credential is used
        if parsed.scheme not in ("https", "ssh", "http") or not parsed.hostname:
            raise StepRefused(PUSH_REJECTED, f"cannot push to {parsed.scheme} URLs")
        host, path = parsed.hostname.lower(), parsed.path
    wanted = str(credential.get("host") or "").lower()
    if not wanted or wanted != host:
        raise StepRefused(
            PUSH_REJECTED,
            f"the push credential is for {wanted or 'no host'}, not {host}",
        )
    return f"https://{host}/{path.strip('/')}"


def changed_paths(porcelain: bytes) -> list[str]:
    """The paths ``git status --porcelain -z`` names (both of a rename)."""
    found: list[str] = []
    items = porcelain.split(b"\0")
    index = 0
    while index < len(items):
        item = items[index]
        index += 1
        if len(item) < 4:
            continue
        status, path = item[:2], item[3:].decode("utf-8", "surrogateescape")
        found.append(path)
        if status[:1] in (b"R", b"C") and index < len(items):
            found.append(items[index].decode("utf-8", "surrogateescape"))
            index += 1
    return list(dict.fromkeys(found))


def unrecorded(
    paths: Sequence[str], records: Sequence[str], source_records: Sequence[str]
) -> list[str]:
    """The ``paths`` that match no pattern of ``records`` or, when the
    source declares any, of ``source_records``."""
    from piceli.infra.records import matches

    return [
        path
        for path in paths
        if not matches(records, path)
        or (bool(source_records) and not matches(source_records, path))
    ]


def run_command(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    **_ignored: Any,
) -> subprocess.CompletedProcess[bytes]:
    """``subprocess.run`` for a step's command: its output (stdout and
    stderr) goes to a temporary file, of which the end is read back; on the
    timeout its whole process group is killed, then
    :class:`subprocess.TimeoutExpired` is raised with the output so far."""
    import tempfile

    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        def read() -> bytes:
            size = output.seek(0, os.SEEK_END)
            output.seek(max(size - OUTPUT_BYTES, 0))
            return output.read()

        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                process.kill()
            process.wait()
            raise subprocess.TimeoutExpired(
                list(argv), timeout or 0, output=read()
            ) from None
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            process.wait()
            raise
        return subprocess.CompletedProcess(list(argv), code, read(), b"")


# ---------------------------------------------------------------- the step


class _Git:
    """Git in the checkout, with a fixed identity, no hooks, no signing."""

    def __init__(self, checkout: Path, git: Runner, secrets: Sequence[str]) -> None:
        self.checkout = checkout
        self.runner = git
        self.secrets = list(secrets)
        base = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "PICELI_ASKPASS"))
        }
        self.env = base | {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSH_COMMAND": os.environ.get(
                "GIT_SSH_COMMAND", "ssh -o BatchMode=yes"
            ),
            "GIT_AUTHOR_NAME": IDENTITY_NAME,
            "GIT_AUTHOR_EMAIL": IDENTITY_EMAIL,
            "GIT_COMMITTER_NAME": IDENTITY_NAME,
            "GIT_COMMITTER_EMAIL": IDENTITY_EMAIL,
        }

    def __call__(
        self, *args: str, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        options = [
            "-c", f"user.name={IDENTITY_NAME}", "-c", f"user.email={IDENTITY_EMAIL}",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        ]  # fmt: skip
        try:
            return self.runner(
                ["git", *options, *args],
                cwd=self.checkout,
                env=dict(env if env is not None else self.env),
                capture_output=True,
                timeout=GIT_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return subprocess.CompletedProcess(
                ["git", *args], 1, b"", f"git {args[0]}: {error}".encode()
            )

    def text(self, result: subprocess.CompletedProcess[bytes]) -> str:
        raw = b"\n".join(
            part
            for part in (result.stdout, result.stderr)
            if isinstance(part, bytes) and part
        )
        return tail(raw, self.secrets)

    def checked(self, *args: str, env: Mapping[str, str] | None = None) -> bytes:
        result = self(*args, env=env)
        if result.returncode != 0:
            last = [line for line in self.text(result).splitlines() if line.strip()]
            raise StepRefused(
                FAILED,
                f"git {args[0]} failed (exit {result.returncode})"
                + (f": {last[-1][:200]}" if last else ""),
            )
        return result.stdout or b""


def _head(git: _Git) -> str:
    return git.checked("rev-parse", "HEAD").decode().strip()


def _command_env(
    step: Step, commit: str, record_file: Path, secrets: Mapping[str, str]
) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["PICELI_CANDIDATE_COMMIT"] = commit
    env["PICELI_CANDIDATE_FILE"] = str(record_file)
    for name in step.secrets:
        env[secret_variable(name)] = secrets[name]
    return env


def run_step(
    entry: Mapping[str, Any],
    step: Step,
    *,
    checkout: Path,
    git: Runner,
    secrets: Mapping[str, str],
    push_credential: Mapping[str, str] | None,
    clock: Callable[[], float],
    say: Callable[[str], None],
    run: Runner = run_command,
    branch: str | None = None,
    source_records: Sequence[str] = (),
    named: str | None = None,
) -> dict[str, Any]:
    """Run ``step`` for the claimed ``entry`` in ``checkout`` (a Git checkout
    of the entry's head with ``origin`` the source); the fields of the
    ``candidate-step-done`` answer: ``outcome`` (``passed``/``failed``),
    ``commit`` (pushed, or ``None``), ``files``, ``reason``, ``message``,
    ``log_tail`` and ``seconds``.

    :param step: The step of this host's own composition (by
        ``entry["step"]``), never one built from the entry.
    :param git: Runs Git (``subprocess.run``'s signature).
    :param secrets: ``{name: value}`` of the step's secrets on this host.
    :param push_credential: ``{host, username, token}`` of the step's
        ``push`` git-token; ``None``: this host's own Git access (a local
        repository in tests).
    :param run: Runs the command (``subprocess.run``'s signature); the
        default kills its whole process group on the timeout.
    :param branch: The branch to push to, from this host's composition
        (default: ``step.branch``, else the entry's). The entry must name
        the same one.
    :param source_records: The source's ``Source(records=)`` patterns.
    :param named: The step's name in the entry (0.135.0: ``<Release>/<step>``
        of a release run; default: the step's own).

    0.135.0: ``ran`` when the command itself ended or was stopped by its
    timeout (else it never got to a verdict), and ``parent``, the commit
    under the pushed one.
    """
    from piceli.tempfiles import temporary_directory

    began = clock()
    values = [str(secrets.get(name) or "") for name in step.secrets]
    if push_credential is not None:
        values.append(str(push_credential.get("token") or ""))
    answer: dict[str, Any] = {
        "outcome": "failed",
        "commit": None,
        "files": [],
        "reason": None,
        "message": None,
        "log_tail": "",
        "seconds": 0.0,
    }

    def finish(**fields: Any) -> dict[str, Any]:
        answer.update(fields)
        answer["seconds"] = round(max(clock() - began, 0.0), 3)
        if answer["message"] is not None:
            answer["message"] = mask(str(answer["message"]), values)[:300]
        return answer

    commit = str(entry.get("candidate") or "")
    head = next(iter(sorted((entry.get("commits") or {}).values())), "")
    wanted_branch = branch or step.branch or entry.get("branch")
    if entry.get("step") != (named or step.name):
        return finish(reason=FAILED, message="the entry names another step")
    if not _REV.fullmatch(commit) or not _REV.fullmatch(str(head)):
        return finish(reason=FAILED, message="the entry names no candidate or head")
    if not wanted_branch or (
        entry.get("branch") and entry.get("branch") != wanted_branch
    ):
        return finish(
            reason=FAILED,
            message=f"the entry names branch {entry.get('branch')}, "
            f"this host's composition {wanted_branch}",
        )
    missing = [name for name in step.secrets if not secrets.get(name)]
    if missing:
        return finish(
            reason=FAILED, message=f"this host lacks secret(s) {', '.join(missing)}"
        )
    url = str((entry.get("urls") or {}).get(str(entry.get("source") or "")) or "")
    if not url:
        url = next(iter(sorted((entry.get("urls") or {}).values())), "")
    if not url:
        return finish(reason=FAILED, message="the entry names no source URL")
    shell = _Git(checkout, git, values)
    name = f"step {named or step.name}"
    try:
        target = push_url(url, push_credential) if step.records else ""
        if _head(shell) != head:
            raise StepRefused(FAILED, f"the checkout is not at {head[:COMMIT_LENGTH]}")
        if changed_paths(
            shell.checked("status", "--porcelain", "-z", "--untracked-files=all")
        ):
            raise StepRefused(FAILED, "the checkout has changes before the step")
        with temporary_directory("candidate-step") as scratch:
            record_file = scratch / "candidate.json"
            descriptor = os.open(
                record_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(descriptor, "w") as handle:
                json.dump(entry.get("candidate_record") or {}, handle, sort_keys=True)
            say(f"builder: {name}: running {step.command[0]} in {head[:COMMIT_LENGTH]}")
            env = _command_env(step, commit, record_file, secrets)
            try:
                result = run(
                    list(step.command),
                    cwd=checkout,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=step.timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                answer["log_tail"], answer["ran"] = tail(error.output, values), True
                raise StepRefused(
                    TIMEOUT, f"the command ran longer than {step.timeout}"
                ) from None
            except OSError as error:
                raise StepRefused(
                    FAILED, f"the command could not start ({error.strerror or error})"
                ) from None
            answer["log_tail"], answer["ran"] = tail(result.stdout, values), True
            if result.returncode != 0:
                raise StepRefused(FAILED, f"the command exited {result.returncode}")
            if not step.records:  # 0.135.0: what it changed is thrown away
                return finish(outcome="passed", files=[])
            if _head(shell) != head:
                raise StepRefused(
                    FAILED, "the command made a commit; Piceli commits the records"
                )
            files = changed_paths(
                shell.checked("status", "--porcelain", "-z", "--untracked-files=all")
            )
            if not files:
                say(f"builder: {name}: no change")
                return finish(outcome="passed", files=[])
            outside = unrecorded(files, step.records, source_records)
            if outside:
                shown = ", ".join(outside[:NAMED_PATHS]) + (
                    f", +{len(outside) - NAMED_PATHS} more"
                    if len(outside) > NAMED_PATHS
                    else ""
                )
                answer["files"] = sorted(files)[:100]
                raise StepRefused(
                    UNRECORDED, f"changed path(s) outside the records: {shown}"
                )
            shell.checked("add", "--all", "--", *files)
            what = "release" if named else "candidate"
            message = f"{what} {commit[:COMMIT_LENGTH]}: {named or step.name}"
            shell.checked("commit", "--quiet", "--no-verify", "-m", message)
            pushed = _push(shell, target, str(wanted_branch), push_credential, scratch)
            say(f"builder: {name}: pushed {pushed[:COMMIT_LENGTH]} to {wanted_branch}")
            answer["parent"] = shell.checked("rev-parse", "HEAD^").decode().strip()
            return finish(outcome="passed", commit=pushed, files=sorted(files))
    except StepRefused as refused:
        say(f"builder: {name}: {refused.code}: {mask(str(refused), values)}")
        return finish(outcome="failed", commit=None, reason=refused.code,
                      message=str(refused))  # fmt: skip


def _auth_env(
    git: _Git, credential: Mapping[str, str] | None, scratch: Path
) -> dict[str, str]:
    """Git's environment for the push: the credential through ``GIT_ASKPASS``
    (files in ``scratch``, no credential helper), else the host's own."""
    if credential is None:
        return dict(git.env)
    from piceli.dev.nix_fetch import input_env

    own = scratch / "git"
    own.mkdir(mode=0o700, exist_ok=True)
    return input_env(
        {
            "mode": "askpass",
            "index": 0,
            "username": str(credential.get("username") or "git"),
            "token": str(credential.get("token") or ""),
        },
        str(own),
        git.env,
    )


def _push(
    git: _Git,
    target: str,
    branch: str,
    credential: Mapping[str, str] | None,
    scratch: Path,
) -> str:
    """Push ``HEAD`` to ``branch`` (never forced); when the branch moved,
    cherry-pick the one commit onto its new head and push once more. The
    commit pushed. :raises StepRefused: ``candidate-step-push-rejected``."""
    env = _auth_env(git, credential, scratch)
    ref = f"HEAD:refs/heads/{branch}"
    first = git("push", "--porcelain", target, ref, env=env)
    if first.returncode == 0:
        return _head(git)
    said = git.text(first)
    if not _REJECTED.search(said):
        raise StepRefused(PUSH_REJECTED, f"the push failed: {_last(said)}")
    mine = _head(git)
    fetched = git(
        "fetch", "--quiet", "--no-tags", target, f"refs/heads/{branch}", env=env,
    )  # fmt: skip
    if fetched.returncode != 0:
        raise StepRefused(
            PUSH_REJECTED,
            f"the branch moved and could not be fetched: {_last(git.text(fetched))}",
        )
    git.checked("checkout", "--quiet", "--detach", "FETCH_HEAD")
    picked = git("cherry-pick", "--allow-empty", mine)
    if picked.returncode != 0:
        git("cherry-pick", "--abort")
        raise StepRefused(
            PUSH_REJECTED, f"the records conflict with the new head of {branch}"
        )
    again = git("push", "--porcelain", target, ref, env=env)
    if again.returncode != 0:
        raise StepRefused(
            PUSH_REJECTED,
            f"the push was refused twice: {_last(git.text(again))}",
        )
    return _head(git)


def _last(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else "no output"
