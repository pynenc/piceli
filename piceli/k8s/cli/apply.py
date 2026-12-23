"""``piceli apply``: plan, approve and apply plain Kubernetes manifests.

The input is what ``helm template``, ``kustomize build`` or a person wrote: a
file, a folder, or ``-`` for standard input. No Python is needed.

``--plan`` shows what would change and prints a hash. ``--approve HASH`` reads
the input again, refuses when it no longer says what was planned, and applies
that plan. Without either, the plan is shown and confirmed at the prompt.

JSON goes to stdout and people read stderr, with the exit codes of
``piceli release``: ``0`` success, ``1`` not ready, ``2`` refused before any
change, ``3`` approval required.
"""

from __future__ import annotations

import dataclasses
import shlex
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from piceli.k8s.cli.cluster_access import AllowExecOption, ExecSha256Option
from piceli.k8s.cli.env import TransportOption
from piceli.k8s.cli.release import (
    EXIT_APPROVAL,
    _confirm,
    _describe_plan,
    _emit,
    _finish,
    _progress,
    _refusals,
    _refuse,
    _say,
)

if TYPE_CHECKING:
    from piceli.k8s.manifest_spec import ManifestReleaseSpec

_SHOWN = 10


class StateBackend(StrEnum):
    local = "local"
    cluster = "cluster"


def register(app: typer.Typer) -> None:
    app.command("apply")(apply)


def apply(
    source: Annotated[
        str,
        typer.Argument(
            metavar="INPUT",
            help="A manifest file, a folder of them, or - for standard input",
        ),
    ],
    name: Annotated[
        str,
        typer.Option(
            "--name",
            help="What to call this set of objects; the same name on every run "
            "says which objects belong together",
            show_default=False,
        ),
    ],
    namespace: Annotated[
        str,
        typer.Option(
            "--namespace",
            help="The namespace of this run; objects that name none get it",
            show_default=False,
        ),
    ],
    kubeconfig: Annotated[
        Path | None,
        typer.Option("--kubeconfig", help="Kubeconfig file", show_default=False),
    ] = None,
    context: Annotated[
        str | None,
        typer.Option(
            "--context",
            help="Context in that kubeconfig (never the current one)",
            show_default=False,
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="A profile made by `piceli login`, instead of --kubeconfig and "
            "--context",
            show_default=False,
        ),
    ] = None,
    plan: Annotated[
        bool,
        typer.Option("--plan", help="Only show what would change, and print its hash"),
    ] = False,
    approve: Annotated[
        str | None,
        typer.Option(
            "--approve",
            help="Apply the plan with this hash, if the input still says the same",
            show_default=False,
        ),
    ] = None,
    skip_hooks: Annotated[
        bool,
        typer.Option(
            "--skip-hooks",
            help="Leave out the Helm hooks of an install or upgrade, which "
            "Piceli does not run (the plan lists them)",
        ),
    ] = False,
    adopt: Annotated[
        list[str] | None,
        typer.Option(
            "--adopt",
            help="Take over this existing object, as Kind/name; nothing is "
            "recreated (repeatable)",
            show_default=False,
        ),
    ] = None,
    replace: Annotated[
        list[str] | None,
        typer.Option(
            "--replace",
            help="Delete this existing object and create it from the input, as "
            "Kind/name, after a backup (repeatable; never a volume or Secret)",
            show_default=False,
        ),
    ] = None,
    update_secret: Annotated[
        list[str] | None,
        typer.Option(
            "--update-secret",
            help="Write the input's values into this existing Secret (repeatable)",
            show_default=False,
        ),
    ] = None,
    prune: Annotated[
        bool,
        typer.Option(
            "--prune",
            help="Delete the objects of this --name that left the input (never "
            "a volume claim, a Secret or helm.sh/resource-policy: keep)",
        ),
    ] = False,
    state: Annotated[
        StateBackend,
        typer.Option(
            "--state",
            help="Where the history of this --name lives: local (--state-dir) or "
            "cluster (in the namespace, for CI and teams)",
        ),
    ] = StateBackend.local,
    state_dir: Annotated[
        Path | None,
        typer.Option(
            "--state-dir",
            help="Folder of the local history (default: .piceli/<name>); it holds "
            "Secret values",
            show_default=False,
        ),
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
) -> None:
    """Plan, approve and apply any Kubernetes manifests (a file, a folder or -)."""
    from piceli.cli_contract import reject

    if approve is not None and (
        plan or skip_hooks or adopt or replace or update_secret or prune
    ):
        reject(
            "approve-with-planning-flags",
            "--approve applies a stored plan, with the flags it was planned with; "
            "pass only the input, --name, the target and --approve",
        )
    target = {
        "namespace": namespace,
        "transport": transport,
        **(
            {"credentials": profile}
            if profile is not None
            else {
                key: value
                for key, value in (
                    (
                        "kubeconfig",
                        str(kubeconfig.expanduser().resolve()) if kubeconfig else None,
                    ),
                    ("context", context),
                )
                if value is not None
            }
        ),
        **({"allow_exec": True} if allow_exec else {}),
        **({"exec_sha256": exec_sha256} if exec_sha256 is not None else {}),
    }
    folder = state_dir or Path(".piceli") / name
    build = _builder(name, target, folder, state.value)
    try:
        if approve is not None:
            outcome = _approved(source, namespace, build, approve)
        else:
            options = {"skip_hooks": skip_hooks}
            from piceli.k8s.manifests import read_manifests

            found = read_manifests(
                source, namespace, skip_hooks=skip_hooks, state_dir=folder
            )
            spec = build(found, prune, options)
            if state_dir is None:
                _ignore_in_git(folder.parent)
            with _open(spec) as open_runner:
                runner = open_runner(spec)
                result = _planned(
                    runner,
                    adopt=adopt or (),
                    replace=replace or (),
                    update_secrets=update_secret or (),
                )
                _describe(result, spec, _command(source, name, target, folder, state))
                if plan:
                    _emit({"state": "planned", **result.to_dict()})
                    return
                if not result.changes:
                    _say("nothing to change")
                    _emit({"state": "succeeded", "changed": False, **result.to_dict()})
                    return
                if not _confirm(result):
                    _emit({"state": "approval-required", **result.to_dict()})
                    raise typer.Exit(EXIT_APPROVAL)
                outcome = runner.apply(result.plan_hash)
    except _refusals() as error:
        _refuse(error)
        return
    _finish(outcome)
    _say(
        "look at it, resume it or roll it back with: piceli release "
        f"status|resume|rollback --spec {shlex.quote(str(folder / 'apply.json'))}"
    )


# --------------------------------------------------------------------- parts

Build = Callable[[Any, bool, Mapping[str, Any]], "ManifestReleaseSpec"]


def _builder(name: str, target: Mapping[str, Any], folder: Path, state: str) -> Build:
    from piceli.k8s.manifest_spec import manifest_spec

    def build(found: Any, prune: bool, options: Mapping[str, Any]) -> Any:
        return manifest_spec(
            found,
            name=name,
            target=target,
            state_dir=folder.expanduser().resolve(),
            state=state,
            prune=prune,
            options=options,
        )

    return build


@contextmanager
def _open(spec: ManifestReleaseSpec) -> Iterator[Callable[[Any], Any]]:
    """The state of ``spec``, open for writing; yields ``runner(spec)``."""
    from piceli.k8s.manifest_spec import write_apply_file
    from piceli.k8s.release_runner import ReleaseRunner
    from piceli.state import session
    from piceli.state.scopes import release_scope

    scope = release_scope(spec)
    if scope.settings.backend == "local":
        _refuse_second_history(scope)
    with session(scope, write=True, say=_say) as held:
        write_apply_file(spec)

        def progress(text: str) -> None:
            _progress(text)
            held.checkpoint()

        def runner(value: Any) -> Any:
            opened = ReleaseRunner(value, progress=progress)
            opened.checkpoint = lambda: held.checkpoint(force=True)
            return opened

        yield runner


def _refuse_second_history(scope: Any) -> None:
    """A local run is refused when the namespace already holds this name's state."""
    from piceli.k8s.manifests import ManifestError
    from piceli.state.backend import STORE_FACTORY, StateSettings
    from piceli.state.errors import StateError

    store = STORE_FACTORY[0](
        dataclasses.replace(scope, settings=StateSettings("cluster"))
    )
    try:
        _, manifest = store.head()
    except StateError as error:
        if error.code != "state-unavailable":
            raise
        _say(
            "note: could not look for a shared history of this name in the "
            "namespace (reading Secrets is not allowed)"
        )
        return
    finally:
        store.close()
    if manifest is not None:
        raise ManifestError(
            "apply-state-in-cluster",
            f"the namespace already holds the history of {scope.name!r}; pass "
            "--state cluster to continue it (a second, local history would not "
            "know what the first one did)",
        )


def _planned(runner: Any, **authorized: Any) -> Any:
    from piceli.k8s.manifests import ManifestError
    from piceli.k8s.ops.plan import RetainedContentDiffers

    try:
        return runner.plan(**authorized)
    except RetainedContentDiffers as error:
        ref = error.ref
        if ref.kind != "Secret":
            raise
        keys = ", ".join(item.rpartition("/")[2] for item in error.pointers)
        adopting = any(
            entry.endswith(f"Secret/{ref.name}") for entry in authorized["adopt"]
        )
        raise ManifestError(
            "secret-update-required",
            f"the input changes values of the existing Secret {ref.name} ({keys})"
            + (
                "; adopt it with the values it has now, then change them in a "
                f"second run with --update-secret {ref.name}"
                if adopting
                else f"; plan again with --update-secret {ref.name} to write them. "
                "If a chart invents the value on every render, render it once to a "
                "file and keep that file"
            ),
            details={"secret": ref.name, "fields": list(error.pointers)},
        ) from None


def _approved(source: str, namespace: str, build: Build, approve: str) -> Any:
    from piceli.k8s.manifests import ManifestError, read_manifests

    bare = build(None, False, {})
    with _open(bare) as open_runner:
        pending = open_runner(bare).pending_plan(approve)
        options = pending.get("input")
        if options is None:
            raise ManifestError(
                "plan-intent-mismatch",
                "this hash is a rollback; approve it with `piceli release "
                "rollback` and the same --spec it was planned with",
            )
        found = read_manifests(
            source,
            namespace,
            skip_hooks=options["skip_hooks"],
            state_dir=bare.state_dir,
        )
        runner = open_runner(build(found, bool(pending["prune"]), options))
        changed = runner.changed_since(pending["release"])
        if list(found.left_out) != list(pending.get("left_out", ())):
            changed.append("the Helm hooks that are left out")
        if changed:
            more = len(changed) - _SHOWN
            raise ManifestError(
                "manifests-changed",
                "the input is not the one this plan was made from: "
                + ", ".join(changed[:_SHOWN])
                + (f" and {more} more" if more > 0 else "")
                + ". Review it with --plan and approve the new hash. If a chart "
                "invents values on every render, render it once to a file and use "
                "that file for both steps",
                details={"changed": changed},
            )
        return runner.apply(approve)


def _describe(result: Any, spec: ManifestReleaseSpec, command: str) -> None:
    """The plan for people, with input fields instead of internal names."""
    assert spec.manifests is not None
    shown = {
        item.name: f"{item.object} {item.pointer}"
        for fields in spec.manifests.private
        for item in fields
    }
    result.secrets = {
        shown.get(name, name): origin for name, origin in result.secrets.items()
    }
    _describe_plan(result, "", "apply", approve_with=command)
    report = result.to_dict()
    for item in (*spec.left_out, *spec.manifests.never_run):
        _say(f"  left out: {item}")
    for item in report["authorized"].get("from_helm", ()):
        _say(
            f"  warning: {item['kind']}/{item['name']} came from Helm "
            f"({item['helm_release']}); a later `helm upgrade` would overwrite it"
        )
    for item in result.dropped:
        _say(
            f"  no longer in the input, kept: {item['kind']}/{item['name']} "
            + (
                f"({item['managed_by']} manages it now)"
                if "managed_by" in item
                else "(--prune deletes it)"
            )
        )
    for item in report["kept_orphaned"]:
        _say(
            f"  no longer in the input, never deleted: {item['kind']}/{item['name']} "
            f"(by hand: {item['command']})"
        )


def _command(
    source: str,
    name: str,
    target: Mapping[str, Any],
    folder: Path,
    state: StateBackend,
) -> str:
    words = ["piceli", "apply", source, "--name", name]
    for key, flag in (
        ("credentials", "--profile"),
        ("kubeconfig", "--kubeconfig"),
        ("context", "--context"),
        ("namespace", "--namespace"),
    ):
        if key in target:
            words += [flag, str(target[key])]
    if target.get("allow_exec"):
        words.append("--allow-exec")
    if state is not StateBackend.local:
        words += ["--state", state.value]
    if folder != Path(".piceli") / name:
        words += ["--state-dir", str(folder)]
    return shlex.join(words)


def _ignore_in_git(folder: Path) -> None:
    """Keep the default state folder, which holds Secret values, out of Git."""
    from piceli.state.snapshot import private_dir

    private_dir(folder)
    marker = folder / ".gitignore"
    if not marker.exists():
        marker.write_text("*\n")
