"""One journaled, resumable ``piceli deploy`` run: inputs → build → deliver → [prerollout →] [backup →] plan → apply → checks.

Planning (:meth:`PipelineRunner.plan`) computes every stage's plan without
changing anything outside the state directory and binds them into one
**combined hash**. Executing (:meth:`PipelineRunner.execute`) needs that hash
(the approval), journals each stage, and skips a stage whose content identity
is unchanged:

``inputs``
    Scans each build's contexts (the build plan hash covers every staged
    file) and records the sources' git identity as provenance. With
    ``refs`` (``piceli deploy --ref``) the pinned sources are read from
    temporary worktrees at the resolved commits (:mod:`piceli.pipeline.refs`)
    and the combined hash covers those commits.
``build``
    Skipped when the last receipt has the same build plan hash and its images
    are still in the local engine.
``deliver``
    Skipped per image when the registry (``HEAD`` of the manifest digest) or
    the node (config digest behind the content tag) already has it. Images
    are handed to the release by the delivery receipt's immutable reference,
    never by tag.
``prerollout`` (only when the app declares ``App.pre_rollout``)
    Runs each declared check as a Job with the delivered image and the
    workload's real pod settings (:mod:`piceli.pipeline.prerollout_stage`)
    before anything changes: before ``backup`` stops a writer (an upgrade
    check opens the claim next to the running pod that holds it) and before
    ``apply``. A failing check ends the run with the pods unchanged.
``backup`` (only with ``Pipeline(restore_points=...)``)
    Plans which retained claims the release touches (workloads whose image or
    storage settings change, one claim per StatefulSet replica) and, when
    executed, takes a verified restore point of them (:mod:`piceli.restore`):
    quiesce hooks, writers stopped and gone, archives read back. The release
    plan is then made from the stopped state and the apply starts the
    writers; a run that ends before its apply starts them again.
``plan``
    A release plan through :class:`~piceli.k8s.release_runner.ReleaseRunner`
    against live discovery. Before the images are delivered, planning adds a
    never-approvable preview computed with placeholder images (structure,
    ownership and blocking objects); the combined hash covers only its
    adopt/replace/delete set, and the real plan after delivery may not go
    beyond it (``pipeline-preview-changed``).
``apply``
    Skipped when the planned release is the one already deployed and ready
    and its remaining ``apply`` actions remove no field and differ only in
    what a plan cannot confirm; ``--reapply`` forces it.
``checks``
    Runs the pipeline's checks; the run is ``ready`` only when they pass.
    With ``rollback_on_failed_checks`` the previous release is re-applied and
    the rollback is journaled.

:meth:`PipelineRunner.resume` continues the latest unfinished run at its first
unfinished stage, reusing the outputs of the finished ones.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from piceli.k8s.ops.expect_ready import expected_not_ready
from piceli.pipeline.backend import Backend, RegistryRoute, public
from piceli.pipeline.checks import (
    CheckContext,
    checks_digest,
    describe_check,
    describe_result,
)
from piceli.pipeline.compose import (
    canonical,
    digest,
    mirror_node_registry,
    mirror_repository,
    mirrors,
    model_fingerprint,
    pending_image,
    pinned_images,
    registry_owner,
    registry_release_spec,
    release_spec,
    scoped_checks,
    tailnet_report,
    used_handles,
    used_mirrors,
    uses_pending_image,
)
from piceli.pipeline.errors import PipelineError
from piceli.pipeline.journal import FINISHED, Journal, Run, now, write_private
from piceli.pipeline.model import (
    Build,
    ClusterRegistry,
    NodeImport,
    NodeLoopbackRegistry,
    Pipeline,
    Registry,
    ordered_stages,
)
from piceli.pipeline.operate import (
    delivery_path,
    delivery_receipt,
    mirror_path,
    mirror_receipt,
)
from piceli.pipeline.prerollout import render_delivered, render_offline
from piceli.pipeline.prerollout_stage import PreRolloutStage, changing
from piceli.pipeline.refs import (
    RefRequest,
    SourceCheckouts,
    open_checkouts,
    recorded_requests,
)

if TYPE_CHECKING:
    from piceli.approval_policy import PolicyDecision
    from piceli.artifacts.build_spec import BuildPlan, BuildSpec
    from piceli.artifacts.host_build import HostBuildPlan, HostBuildSpec
    from piceli.artifacts.node_facts import NodeFacts
    from piceli.artifacts.source_identity import InputsLock, InputsSpec
    from piceli.k8s.release_runner import PlanResult, ReleaseRunner
    from piceli.k8s.release_spec import ImageRef
    from piceli.pipeline.compose import PipelineReleaseSpec
    from piceli.pipeline.prerollout_cluster import PreRolloutCluster
    from piceli.pipeline.registry_takeover import Takeover

PLAN_SCHEMA = "piceli.deploy-plan.v1"
#: A stage after ``backup`` that starts the writers it stopped.
STAGE_AFTER_BACKUP = "apply"
EVENT_SCHEMA = "piceli.deploy-event.v1"
EventSink = Callable[[dict[str, Any]], None]


def _hex(value: Any) -> str:
    return digest(value).removeprefix("sha256:")


# -------------------------------------------------------------- work state


@dataclass
class _BuildWork:
    build: Build
    spec: BuildSpec | HostBuildSpec
    plan: BuildPlan | HostBuildPlan
    inputs: InputsSpec | None
    lock: InputsLock | None
    directory: Path
    sources: dict[str, Any] | None = None
    cached: bool = False
    images: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def receipt_path(self) -> Path:
        return self.directory / "receipt.json"

    @property
    def host(self) -> bool:
        """Built on the host (``builder="host"``): images are OCI archives."""
        return self.spec.builder_kind == "host"

    def archive(self, name: str) -> Path | None:
        """The OCI archive of a host-built image (``None`` for a docker build)."""
        entry = self.images.get(name)
        path = entry.get("archive") if isinstance(entry, dict) else None
        if not self.host or not isinstance(path, str):
            return None
        return (self.directory / "outputs" / path).absolute()


@dataclass
class _Work:
    """What planning learned; execution continues from it."""

    builds: list[_BuildWork] = field(default_factory=list)
    used: list[str] = field(default_factory=list)
    producer: dict[str, _BuildWork] = field(default_factory=dict)
    registry_runner: ReleaseRunner | None = None
    registry_plan: PlanResult | None = None
    delivered: dict[str, ImageRef] = field(default_factory=dict)
    present: dict[str, bool] = field(default_factory=dict)
    runner: ReleaseRunner | None = None
    release_plan: PlanResult | None = None
    release_images: dict[str, str] = field(default_factory=dict)
    noop: bool = False
    provenance: dict[str, Any] = field(default_factory=dict)
    takeover: Takeover | None = None
    platforms: tuple[str, ...] | None = None
    mirrors: dict[str, dict[str, Any]] = field(default_factory=dict)
    restore_plan: Any = None
    claim_plan: Any = None


@dataclass
class CombinedPlan:
    """Every stage's plan and the one hash that approves them together."""

    until: str
    stages: dict[str, dict[str, Any]]
    hashed: dict[str, Any]
    combined_hash: str
    work: _Work = field(repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "combined_hash": self.combined_hash,
            "until": self.until,
            "stages": self.stages,
        }


def _compact(result: PlanResult) -> list[dict[str, Any]]:
    return [
        {
            "operation": item["operation"],
            "kind": item["kind"],
            "name": item["name"],
            "artifact_digest": item["artifact_digest"],
        }
        for item in result.to_dict()["actions"]
    ]


def _changes(result: PlanResult) -> list[dict[str, Any]]:
    return _changed(result.to_dict()["actions"])


def _changed(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "operation": item["operation"],
            "kind": item["kind"],
            "name": item["name"],
            **({"cluster_scoped": True} if item.get("cluster_scoped") else {}),
            # Every plan delete removes an object this release's owner wrote
            # and no longer declares (a prune; see ApprovalPolicy).
            **({"prune": True} if item["operation"] == "delete" else {}),
        }
        for item in actions
        if item["operation"] != "no-op"
    ]


def _last_seen(runner: ReleaseRunner, entry: Mapping[str, Any]) -> dict[str, Any]:
    """The ``expected_not_ready`` of the execution of history ``entry``, as an
    additive field (empty when the release declares none)."""
    try:
        execution = runner.run(str(entry["execution_id"]))["execution"]
    except (KeyError, ValueError):
        return {}
    found = execution.get("expected_not_ready")
    return {"expected_not_ready": found} if found else {}


def _drift(result: PlanResult) -> list[dict[str, Any]]:
    return _drifted(result.drift)


def _drifted(drift: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "kind": item["resource"]["kind"],
            "name": item["resource"]["name"],
            "managers": list(item["managers"]),
        }
        for item in drift
    ]


_POD_OWNERS = frozenset({"Deployment", "StatefulSet", "DaemonSet"})


def _replaced_pods(result: PlanResult) -> list[dict[str, Any]]:
    """0.130.0: the workloads whose pods an adoption replaces, and why.

    To adopt an object leaves it as it is, unless the app declares other pod
    fields (an image pinned by digest, for example). Fields the app leaves out
    are not listed: most are defaults that Kubernetes fills in again."""
    found = []
    for item in result.diffs:
        resource = item.get("resource") or {}
        if item.get("operation") != "adopt" or resource.get("kind") not in _POD_OWNERS:
            continue
        changes = [
            {
                "path": str(change["path"]),
                **(
                    {"before": change.get("before"), "after": change.get("after")}
                    if str(change["path"]).endswith("/image")
                    else {}
                ),
            }
            for change in item.get("changes") or []
            if str(change["path"]).startswith("/spec/template/")
            and change.get("op") != "remove"
        ]
        if changes:
            found.append(
                {"kind": resource["kind"], "name": resource["name"], "changes": changes}
            )
    return found


def _diff_fields(result: PlanResult) -> list[dict[str, Any]]:
    """Per changed object, the JSON pointers its apply changes (no values)."""
    found = []
    for item in result.diffs:
        resource = item.get("resource") or {}
        paths = [change["path"] for change in item.get("changes") or []]
        found.append(
            {
                "kind": resource.get("kind"),
                "name": resource.get("name"),
                "operation": item.get("operation"),
                "changed": len(paths),
                "fields": paths[:20],
            }
        )
    return found


#: Operations that change who owns an object or remove one. After delivery,
#: the real release plan may not do any of these to an object the approved
#: placeholder preview did not show.
OWNERSHIP_OPERATIONS = frozenset({"adopt", "replace", "delete"})


def _ownership(changes: list[dict[str, Any]]) -> list[str]:
    return sorted(
        f"{item['operation']} {item['kind']}/{item['name']}"
        for item in changes
        if item["operation"] in OWNERSHIP_OPERATIONS
    )


def pruned_objects(
    plan: Mapping[str, Any], apply_state: Any
) -> dict[str, list[dict[str, Any]]] | None:
    """What a run's prune did, from its plan stage output, or ``None``.

    ``deleted``: the objects the release deleted because it no longer
    declares them (only once the apply stage is done); ``kept_orphaned``:
    the ones it kept (claims, Secrets, retained objects), each with its
    ``kubectl`` command. ``None`` when the plan pruned and kept nothing.
    """
    deleted = (
        [
            {"kind": item.get("kind"), "name": item.get("name")}
            for item in plan.get("changes") or ()
            if isinstance(item, Mapping) and item.get("operation") == "delete"
        ]
        if apply_state == "done"
        else []
    )
    kept = [
        dict(item)
        for item in plan.get("kept_orphaned") or ()
        if isinstance(item, Mapping)
    ]
    if not deleted and not kept:
        return None
    return {"deleted": deleted, "kept_orphaned": kept}


def declared_not_ready(
    plan: Mapping[str, Any], apply: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The workloads a run's release expects not to be ready.

    From the apply stage's output (``ready`` and ``at``: as the last execution
    saw each), else from the plan stage's (``kind`` and ``name`` only: not
    applied, so not looked at). Empty when none is declared.
    """
    execution = apply.get("execution")
    seen = execution if isinstance(execution, Mapping) else apply
    found = seen.get("expected_not_ready") or plan.get("expected_not_ready") or ()
    return [dict(item) for item in found if isinstance(item, Mapping)]


def unchanged(runner: ReleaseRunner, result: PlanResult) -> bool:
    """Whether applying ``result`` would only re-apply what is already deployed.

    The release name is the fingerprint of the desired state (images,
    rendered objects, secret settings), so it is the apply stage's content
    identity. The apply is skipped when that release is the one deployed and
    ready, the plan creates, deletes, adopts and replaces nothing, and no
    other field manager owns a desired field (``drift``: someone edited,
    patched or scaled an object). Remaining ``apply`` actions are objects
    whose live form differs only by server defaults a dry run could not
    confirm; an action that removes fields (three-way removal) always runs.
    """
    history = runner.history
    entries = history.entries()
    deployed = history.deployed()
    if not entries or entries[-1]["state"] != "ready" or not deployed:
        return False
    if deployed[-1] != result.release or result.drift:
        return False
    actions = result.to_dict()["actions"]
    return not any("removes" in item for item in actions) and all(
        item["operation"] == "apply" for item in _changes(result)
    )


def classify(error: BaseException) -> PipelineError:
    """Map an engine error to a registered code; messages are safe to print."""
    from piceli.errors import ERRORS

    if isinstance(error, PipelineError):
        return error
    from piceli.artifacts.build_spec import FAILED_CODES, BuildSpecError
    from piceli.artifacts.source_identity import SourceDriftError, SourceIdentityError

    if isinstance(error, BuildSpecError):
        return PipelineError(error.code, str(error), failed=error.code in FAILED_CODES)
    if isinstance(error, SourceDriftError):
        return PipelineError("source-drift", str(error))
    if isinstance(error, SourceIdentityError):
        return PipelineError("source-identity", str(error))
    from piceli.k8s.ops.kubernetes_provider import ProviderError

    if isinstance(error, ProviderError):
        code = error.category if error.category in ERRORS else "provider-error"
        return PipelineError(code, str(error))
    code = getattr(error, "code", None)
    details = getattr(error, "details", None) or {}
    if isinstance(code, str) and code in ERRORS:
        return PipelineError(code, str(error), details=details)
    if isinstance(error, ValueError):
        return PipelineError("pipeline-release-refused", str(error), details=details)
    return PipelineError("pipeline-stage-error", f"{type(error).__name__}: {error}")


#: How a pipeline authorizes unmanaged objects: its own declaration, since
#: ``piceli deploy`` takes no ``--adopt``/``--replace`` (they are part of the
#: pipeline, and so of the combined hash).
def pipeline_authorization(names: Sequence[str]) -> str:
    """How to unblock the unmanaged objects ``names`` (``Kind/name``): one
    list to paste (0.130.0)."""
    return (
        f"declare them in the Pipeline: adopt={json.dumps(list(names))} takes them "
        'over as they are, replace=["Kind/name"] deletes and makes them again'
    )


def adoptable(blocking: Sequence[Mapping[str, Any]]) -> list[str]:
    """The ``Kind/name`` of every blocking object that only needs ``adopt=``."""
    return [
        f"{item['kind']}/{item['name']}"
        for item in blocking
        if item.get("code") == "resource-requires-adoption"
    ]


def pipeline_suggestion(suggestion: str) -> str:
    """A release engine suggestion rewritten for a pipeline's declaration.

    ``--adopt Kind/name`` becomes ``Pipeline(adopt=["Kind/name"])`` and
    ``--replace Kind/name`` ``Pipeline(replace=["Kind/name"])``; any other
    suggestion (such as changing the model) is kept.
    """
    for flag in ("adopt", "replace"):
        prefix = f"--{flag} "
        if suggestion.startswith(prefix):
            return f"Pipeline({flag}={json.dumps([suggestion[len(prefix) :]])})"
    head, found, _ = suggestion.partition(" from --replace/[release] replace")
    if found and head.startswith("remove "):
        return f'remove "{head[len("remove ") :]}" from Pipeline(replace=...)'
    return suggestion


def app_release_refusal(error: BaseException) -> PipelineError:
    """:func:`classify` for the app's release plan (and its preview).

    Objects that block the plan keep their ``code`` and ``message``; their
    ``suggest`` entries and the refusal's message name the ``Pipeline``
    declaration (``adopt=``/``replace=``) that unblocks them, never release
    flags ``piceli deploy`` does not take.
    """
    from piceli.k8s.release_runner import blocking_message

    failure = classify(error)
    blocking = failure.details.get("blocking")
    if not blocking:
        return failure
    rewritten = [
        {
            **item,
            "suggest": [
                pipeline_suggestion(entry) for entry in item.get("suggest", ())
            ],
        }
        for item in blocking
    ]
    return PipelineError(
        failure.code,
        blocking_message(
            rewritten, pipeline_authorization(adoptable(rewritten)), each=False
        ),
        failed=failure.failed,
        details={**failure.details, "blocking": rewritten},
    )


# ------------------------------------------------------------------ runner


class PipelineRunner:
    """Plan, execute and resume one :class:`~piceli.pipeline.Pipeline`.

    :param pipeline: The pipeline.
    :param backend: Side effects of the build and deliver stages.
    :param on_event: Receives one event per stage change (JSON-safe dicts).
    :param say: Receives human progress lines.
    :param check_runner: Overrides the checks runner (tests, custom checks).
    :param refs: Sources to read from a commit instead of the working tree
        (``--ref``); run planning and execution inside :meth:`sources` so the
        temporary worktrees are removed afterwards.
    :param revision: The source commits this run deploys (``{source:
        commit}``, from the GitOps controller). Checks that passed on an
        unchanged release for other commits run again (0.88.0).
    """

    def __init__(
        self,
        pipeline: Pipeline,
        *,
        backend: Backend | None = None,
        on_event: EventSink | None = None,
        say: Callable[[str], None] | None = None,
        check_runner: Any = None,
        refs: Sequence[RefRequest] = (),
        revision: Mapping[str, str] | None = None,
    ) -> None:
        self.pipeline = pipeline
        #: The source commits this run deploys (``{}``: not told).
        self.revision = {
            str(key)[:64]: str(value)[:64] for key, value in (revision or {}).items()
        }
        #: The stages of this pipeline's runs (``backup``/``prerollout`` only when declared).
        self.stages = pipeline.stages
        self.refs = tuple(refs)
        self.checkouts: SourceCheckouts | None = None
        self.backend = backend or Backend()
        self.on_event = on_event or (lambda _event: None)
        self.say = say or (lambda _line: None)
        self.check_runner = check_runner
        self.journal = Journal(pipeline.state_dir)
        self.run: Run | None = None
        #: The ``cache_budget`` outcome of the last run (``None``: no budget).
        self.cache: dict[str, Any] | None = None
        #: The open state session (:mod:`piceli.state`) while :meth:`locked`.
        self.session: Any = None
        #: Node facts read for host builds in this process, by node name.
        self._facts: dict[str, NodeFacts] = {}

    # ------------------------------------------------------------ helpers
    def identity(self) -> dict[str, Any]:
        pipeline = self.pipeline
        return {
            "app": pipeline.app.name,
            "owner": pipeline.owner,
            "field_manager": pipeline.field_manager,
            "target": pipeline.target.identity(),
            # Added in 0.7.0 only for an environment, so other plans keep
            # their hashes: the name and every resolved override value.
            **(
                {"environment": pipeline.environment.identity()}
                if pipeline.environment is not None
                else {}
            ),
            # Added in 0.7.0 only when declared, so other plans keep their
            # hashes: the owner's approval policy is part of the combined hash.
            **(
                {"approval_policy": pipeline.auto_approve.identity()}
                if pipeline.auto_approve is not None
                else {}
            ),
            # Added in 0.9.0 only when declared, so other plans keep their
            # hashes: the restore point settings.
            **(
                {"restore_points": pipeline.restore_points.describe()}
                if pipeline.restore_points is not None
                else {}
            ),
        }

    def _emit(
        self, stage: str, state: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        event = {
            "schema": EVENT_SCHEMA,
            "event": "stage",
            "run_id": self.run.run_id if self.run else None,
            "stage": stage,
            "state": state,
            "at": now(),
        }
        if detail:
            event["detail"] = json.loads(canonical(detail))
        self.on_event(event)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the release's state for this run (see :mod:`piceli.state`).

        ``local``: the state directory's lock file. ``cluster``: the release
        lock in the namespace; the working copy is refreshed from the cluster
        first, and every journaled change is written back (fenced).
        """
        from piceli.state import session
        from piceli.state.scopes import pipeline_scope

        with session(pipeline_scope(self.pipeline), write=True, say=self.say) as held:
            self.session = held
            self.journal.on_save = lambda: held.checkpoint(force=True)
            try:
                yield
            finally:
                self.journal.on_save = None
                self.session = None

    def _checkpoint(self) -> None:
        """Write the working state through (throttled; shared state only)."""
        if self.session is not None:
            self.session.checkpoint()

    def _bind(self, runner: ReleaseRunner, prefix: str) -> None:
        """Progress lines and journal write-through for a release runner."""
        runner.progress = self._progress(prefix)
        if self.session is not None:
            session = self.session
            runner.checkpoint = lambda: session.checkpoint(force=True)

    def _progress(self, prefix: str) -> Callable[[str], None]:
        """A release runner progress sink: say the line, then checkpoint."""

        def progress(text: str) -> None:
            self.say(f"{prefix}{text}")
            if self.run is not None:
                self.run.note(prefix.split("]")[0].lstrip("["), text)
            else:
                self._checkpoint()

        return progress

    def adopt_plan_file(self, document: Mapping[str, Any]) -> list[str]:
        """Check a plan file against this pipeline and seed its receipts.

        Refuses another pipeline or target (``deploy-plan-file-mismatch``) and
        another cluster than the one planned (``deploy-plan-target-mismatch``).
        Call it inside :meth:`locked` (after the working copy is refreshed)
        and before :meth:`plan`.
        """
        from piceli.pipeline.planfile import observed_target, seed_receipts

        if document.get("pipeline") != json.loads(canonical(self.identity())):
            raise PipelineError(
                "deploy-plan-file-mismatch",
                "the plan file was made for another pipeline, owner or target",
            )
        observed = document.get("observed_target")
        if observed and observed_target(self.pipeline) != observed:
            raise PipelineError(
                "deploy-plan-target-mismatch",
                "the kubeconfig reaches another cluster or namespace than the "
                "one the plan was made against",
            )
        return seed_receipts(self.pipeline, dict(document))

    @contextmanager
    def sources(self) -> Iterator[None]:
        """Scope of the ``--ref`` worktrees: removed on exit, whatever happened."""
        try:
            yield
        finally:
            checkouts, self.checkouts = self.checkouts, None
            if checkouts is not None:
                checkouts.close()

    def _open_checkouts(self, requests: Sequence[RefRequest]) -> None:
        if self.checkouts is None and requests:
            self.checkouts = open_checkouts(self.pipeline, requests, say=self.say)

    def _load(
        self, build: Build
    ) -> tuple[BuildSpec | HostBuildSpec, InputsSpec | None, InputsLock | None]:
        """A build's spec, inputs and lock: from the pinned commits, or from disk.

        A host build is bound to its node's facts (read from the target once
        per run) and to its cache directory.
        """
        from piceli.artifacts.host_build import HostBuildSpec
        from piceli.artifacts.source_identity import InputsLock

        if self.checkouts:
            spec, inputs, lock = self.checkouts.load_build(build)
        else:
            spec = build.load()
            inputs = spec.load_inputs()
            lock = InputsLock.from_json(build.lock.read_text()) if build.lock else None
        if isinstance(spec, HostBuildSpec):
            cache = build.cache_dir or (
                self.pipeline.state_dir / "toolchains" / "host-build"
            )
            spec = spec.for_node(self._node_facts(build)).with_cache_dir(cache)
        return spec, inputs, lock

    def _node_facts(self, build: Build) -> NodeFacts:
        """The facts of a host build's node (one read-only GET per node and run)."""
        from piceli.artifacts.node_facts import NodeFactsError, store_facts

        target = self.pipeline.target
        if not target.nodes:
            raise PipelineError(
                "pipeline-invalid",
                "a host build reads its node's facts: declare the node in the "
                "target (nodes={alias: node name})",
            )
        _, node = target.node(build.node)
        if build.node_facts is not None:
            return build.node_facts
        if node.name not in self._facts:
            try:
                facts = self.backend.node_facts(target, node.name)
            except NodeFactsError as error:
                raise PipelineError(error.code, str(error)) from None
            except Exception as error:
                facts = self._cached_facts(node.name)
                if facts is None:
                    raise PipelineError(
                        "node-facts-unavailable",
                        f"could not read node {node.name!r} "
                        f"({type(error).__name__}) and no cached facts exist; "
                        "declare them with Build.spec(node_facts=...)",
                    ) from None
            else:
                store_facts(self.pipeline.state_dir, facts)
            self._facts[node.name] = facts
        return self._facts[node.name]

    def _cached_facts(self, node: str) -> NodeFacts | None:
        """The facts of the last successful read of ``node``, said aloud with their age."""
        from piceli.artifacts.node_facts import cached_facts

        found = cached_facts(self.pipeline.state_dir, node)
        if found is None:
            return None
        facts, age = found
        self.say(
            f"node {node!r}: the API is unreachable; using node facts cached "
            f"{int(age // 60)} minute(s) ago "
            f"({facts.architecture}, {facts.page_size} byte pages)"
        )
        return facts

    def _provenance(self, sources: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
        """What the release records about its sources (commit, dirty, ``--ref``)."""
        refs = self.checkouts.describe() if self.checkouts else {}
        entries = {
            name: {
                "commit": value.get("commit"),
                "dirty": value.get("dirty"),
                **({"ref": refs[name]["ref"]} if name in refs else {}),
            }
            for name, value in sorted(sources.items())
        }
        return {"sources": entries} if entries else {}

    def _route(self) -> RegistryRoute:
        strategy = self.pipeline.deliver
        target = self.pipeline.target
        if isinstance(strategy, NodeLoopbackRegistry):
            return RegistryRoute(
                push=None,
                node_registry=f"127.0.0.1:{strategy.port}",
                forward=f"deployment/{strategy.registry_name}",
                namespace=target.namespace,
                remote_port=strategy.port,
                kubeconfig=target.kubeconfig,
                context=target.context,
            )
        if isinstance(strategy, ClusterRegistry):
            # From here (a laptop or a runner outside the cluster) the
            # registry is reached through a supervised port-forward to its
            # Service; nodes pull by the stable name through their mirror.
            return RegistryRoute(
                push=None,
                node_registry=strategy.host,
                forward=f"service/{strategy.name}",
                namespace=strategy.namespace,
                remote_port=strategy.port,
                kubeconfig=target.kubeconfig,
                context=target.context,
            )
        assert isinstance(strategy, Registry)
        from piceli.artifacts.registry import RegistryTarget

        parsed = RegistryTarget.parse(strategy.url + "/x")
        return RegistryRoute(
            push=parsed.registry,
            node_registry=strategy.node_registry,
            tls=parsed.tls,
            credentials=strategy.credentials,
            ca_file=strategy.ca_file,
        )

    def _repository(self, image: str) -> str:
        strategy = self.pipeline.deliver
        if isinstance(strategy, NodeLoopbackRegistry):
            prefix = strategy.repository or self.pipeline.app.name
            return f"{prefix}/{image}"
        if isinstance(strategy, Registry):
            from piceli.pipeline.compose import registry_prefix

            prefix = registry_prefix(strategy.url)
            return f"{prefix}/{image}" if prefix else image
        work = self._work_producer(image)
        ref = work.images.get(image, {}).get("ref") or ""
        return ref.rpartition(":")[0] if ":" in ref.rsplit("/", 1)[-1] else ref

    def _work_producer(self, image: str) -> _BuildWork:
        assert self._work is not None
        return self._work.producer[image]

    def _node_url(self) -> str:
        strategy = self.pipeline.deliver
        assert isinstance(strategy, NodeImport)
        if strategy.target is not None:
            return strategy.target
        _, node = self.pipeline.target.node(strategy.node)
        return f"docker://{node.name}?runtime=containerd"

    def _delivery_path(self, image: str, config: str) -> Path:
        """One receipt per image and config digest, so earlier images stay known."""
        return delivery_path(self.pipeline.state_dir, image, config)

    _work: _Work | None = None

    def _shown(self, path: Path) -> str:
        """``path`` for human output: relative to the working directory when
        under it, else to the state directory; never an absolute local path."""
        for base, prefix in (
            (Path.cwd(), ""),
            (self.pipeline.state_dir, "<state_dir>/"),
        ):
            try:
                return prefix + str(path.resolve().relative_to(base.resolve()))
            except ValueError:
                continue
        return path.name

    # ----------------------------------------------------------- planning
    def plan(self, until: str = "checks", *, reapply: bool = False) -> CombinedPlan:
        """Plan every stage up to ``until``; nothing outside the state dir changes."""
        if until not in self.stages:
            raise PipelineError("deploy-stage-unknown", f"unknown stage {until!r}")
        limit = self.stages.index(until)
        self._open_checkouts(self.refs)
        work = _Work()
        self._work = work
        stages: dict[str, dict[str, Any]] = {}
        hashed: dict[str, Any] = {}
        for index, name in enumerate(self.stages):
            if index > limit:
                stages[name] = {"state": "not-planned"}
                continue
            stages[name], hashed[name] = getattr(self, f"_plan_{name}")(work, reapply)
            self._emit(name, "planned", stages[name])
        combined = _hex(
            {
                "schema": PLAN_SCHEMA,
                "pipeline": self.identity(),
                "until": until,
                "stages": hashed,
            }
        )
        return CombinedPlan(until, stages, hashed, combined, work)

    def _plan_inputs(
        self, work: _Work, _reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        pipeline = self.pipeline
        builds: dict[str, Any] = {}
        sources: dict[str, Any] = {}
        for build in pipeline.builds:
            try:
                spec, inputs, lock = self._load(build)
                plan = spec.plan(inputs)
            except OSError as error:
                raise PipelineError("pipeline-invalid", str(error)) from None
            except Exception as error:
                raise classify(error) from None
            if any(item.spec.name == spec.name for item in work.builds):
                raise PipelineError(
                    "pipeline-invalid", f"two builds are named {spec.name!r}"
                )
            item = _BuildWork(
                build,
                spec,
                plan,
                inputs,
                lock,
                pipeline.state_dir / "builds" / spec.name,
            )
            if inputs is not None:
                try:
                    item.sources = self.backend.record_sources(inputs, lock)
                except Exception as error:
                    raise classify(error) from None
                for source in item.sources.get("sources", []):
                    sources[source["name"]] = {
                        "commit": source["commit"],
                        "dirty": source["dirty"],
                        "diff_sha256": source["diff_sha256"],
                    }
            for image in spec.images:
                if image.name in work.producer:
                    raise PipelineError(
                        "pipeline-invalid",
                        f"image {image.name!r} is produced by two builds",
                    )
                work.producer[image.name] = item
            work.builds.append(item)
            builds[spec.name] = {
                "plan_hash": plan.plan_hash,
                "contexts": {
                    name: {"files": len(manifest.files), "sha256": manifest.sha256}
                    for name, manifest in plan.contexts.items()
                },
            }
            if item.host:
                # Shown and covered by the plan hash (the substituted values).
                builds[spec.name]["node_facts"] = plan.facts.to_dict()  # type: ignore[union-attr]
        work.used = used_handles(pipeline)
        unknown = [name for name in work.used if name not in work.producer]
        if unknown:
            raise PipelineError(
                "pipeline-image-unknown",
                f"the app uses build images {unknown} that no build produces",
            )
        work.provenance = self._provenance(sources)
        stage = {"builds": builds, "sources": sources, "images": work.used}
        hashed: dict[str, Any] = {
            "builds": {name: value["plan_hash"] for name, value in builds.items()}
        }
        if self.checkouts:
            # The commits, not the requested names: a branch that moves after
            # --plan changes the combined hash.
            stage["refs"] = self.checkouts.describe()
            stage["model"] = {"checked_against": self.checkouts.model_source}
            hashed["refs"] = self.checkouts.hashed()
        return stage, hashed

    def _plan_build(
        self, work: _Work, _reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        from piceli.artifacts.host_build import HostBuildSpec

        stage: dict[str, Any] = {}
        hashed: dict[str, Any] = {}
        for item in work.builds:
            item.cached, item.images = self._cached_build(item)
            spec = item.spec
            if isinstance(spec, HostBuildSpec):
                stage[spec.name], hashed[spec.name] = self._host_stage(item)
                continue
            stage[spec.name] = {
                "action": "cached" if item.cached else "build",
                "builder_kind": "docker",
                "builder": spec.builder.ref,
                "network": spec.network,
                "platform": spec.platforms[0],
                "images": {
                    image.name: item.images.get(image.name, {}).get("image_id")
                    for image in spec.images
                },
            }
            hashed[spec.name] = {
                "builder": spec.builder.ref,
                "network": spec.network,
                "platform": spec.platforms[0],
                "images": sorted(image.name for image in spec.images),
            }
        return {"builds": stage}, hashed

    def _host_stage(self, item: _BuildWork) -> tuple[dict[str, Any], dict[str, Any]]:
        """The build stage entry of a host build: builder, tools and node facts."""
        plan: HostBuildPlan = item.plan  # type: ignore[assignment]
        builder = plan.builder()
        shown = {
            "action": "cached" if item.cached else "build",
            "builder": "host",
            "builder_kind": "host",
            "tools": builder["tools"],
            "network": "host",
            "platform": plan.platform,
            "node_facts": plan.facts.to_dict(),
            "images": {
                image.name: item.images.get(image.name, {}).get("image_id")
                for image in item.spec.images
            },
        }
        hashed = {
            "builder": "host",
            "tools": builder["tools"],
            "platform": plan.platform,
            "images": sorted(image.name for image in item.spec.images),
        }
        return shown, hashed

    def _local_present(self, entry: Mapping[str, Any], image_id: str) -> bool:
        """The local engine holds the built image (by its own ID when that is
        not the config digest: Docker's containerd image store)."""
        local_id = entry.get("local_id")
        if isinstance(local_id, str):
            return self.backend.image_present(image_id, local_id=local_id)
        return self.backend.image_present(image_id)

    def _image_here(self, item: _BuildWork, name: str, image_id: str) -> bool:
        """The built image is on this machine (docker engine, or a host archive)."""
        if not item.host:
            return self._local_present(item.images.get(name) or {}, image_id)
        path = item.archive(name)
        return path is not None and path.is_file()

    def _cached_build(self, item: _BuildWork) -> tuple[bool, dict[str, dict[str, Any]]]:
        path = item.receipt_path
        if not path.is_file():
            return False, {}
        try:
            receipt = json.loads(path.read_text())
            images = dict(receipt["outputs"]["images"])
        except (OSError, ValueError, KeyError, TypeError):
            return False, {}
        if receipt.get("plan_hash") != item.plan.plan_hash:
            return False, {}
        used = set(self._work.used) if self._work is not None else set()
        for name, entry in images.items():
            image_id = entry.get("image_id") if isinstance(entry, dict) else None
            if not isinstance(image_id, str):
                return False, {}
            if item.host:
                path = entry.get("archive")
                if (
                    isinstance(path, str)
                    and (item.directory / "outputs" / path).is_file()
                ):
                    continue
            elif self._local_present(entry, image_id):
                continue
            # Another runner built it: the build is not needed again when the
            # registry or node still has this exact image (by digest).
            if name in used and self._delivered_elsewhere(name, image_id):
                continue
            return False, {}
        return True, images

    def _delivered_elsewhere(self, name: str, config: str) -> bool:
        if self._work is None or self.pipeline.deliver is None:
            return False
        if self._receipt(name, config) is None:
            return False
        try:
            return self._present(name, config, self._work)
        except Exception:
            return False

    def _plan_deliver(
        self, work: _Work, _reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        strategy = self.pipeline.deliver
        mirrored = mirrors(self.pipeline)
        if not work.used and not mirrored:
            return {"action": "none"}, {"action": "none"}
        assert strategy is not None
        stage: dict[str, Any] = {"strategy": strategy.describe()}
        hashed: dict[str, Any] = {"strategy": strategy.describe()}
        registry_ready = True
        if isinstance(strategy, NodeLoopbackRegistry):
            spec = self._registry_spec(work)
            runner = self.backend.release_runner(spec)
            try:
                result = runner.plan()
            except Exception as error:
                raise classify(error) from None
            work.registry_runner, work.registry_plan = runner, result
            changes = _changes(result)
            registry_ready = not any(
                item["operation"] in {"create", "replace"} for item in changes
            )
            stage["registry"] = {
                "action": "unchanged" if unchanged(runner, result) else "apply",
                "release": result.release,
                "mode": result.mode,
                "summary": result.counts,
                "changes": changes,
            }
            hashed["registry"] = {
                "release": result.release,
                "actions": _hex(_compact(result)),
            }
            assert work.takeover is not None
            if work.takeover.existing is not None:
                stage["registry"]["existing"] = work.takeover.existing
                hashed["registry"]["existing"] = work.takeover.existing
            if work.platforms:
                stage["registry"]["index_platforms"] = list(work.platforms)
                hashed["registry"]["index_platforms"] = list(work.platforms)
        elif isinstance(strategy, ClusterRegistry):
            # Installed once per cluster (`piceli registry install`); the
            # deploy only reads whether it serves (not part of the hash).
            stage["registry"] = self._cluster_registry_stage(strategy)
        images: dict[str, Any] = {}
        for name in work.used:
            config = work.producer[name].images.get(name, {}).get("image_id")
            present = False
            if config is not None and registry_ready:
                present = self._present(name, config, work)
            work.present[name] = present
            images[name] = {
                "config_digest": config,
                "action": "present"
                if present
                else ("deliver" if config else "pending-build"),
            }
        stage["images"] = images
        hashed["images"] = {
            name: value["config_digest"] or "pending-build"
            for name, value in images.items()
        }
        if mirrored:
            stage["mirrors"], hashed["mirrors"] = self._plan_mirrors(
                work, registry_ready
            )
        return stage, hashed

    def _cluster_registry_stage(self, strategy: ClusterRegistry) -> dict[str, Any]:
        try:
            state = self.backend.cluster_registry_state(self.pipeline.target, strategy)
        except Exception as error:
            raise PipelineError(
                "pipeline-registry-unreadable",
                f"could not read the in-cluster registry ({type(error).__name__}); "
                "check access with piceli registry status",
            ) from None
        if state == "not-installed":
            raise PipelineError(
                "cluster-registry-not-installed",
                f"no in-cluster registry {strategy.name} in namespace "
                f"{strategy.namespace}; install it once with piceli registry install",
            )
        if state != "ready":
            raise PipelineError(
                "cluster-registry-not-ready",
                f"the in-cluster registry {strategy.name} is not ready ({state}); "
                "see piceli registry status",
            )
        return {
            "action": "unchanged",
            "host": strategy.host,
            "namespace": strategy.namespace,
            "node": strategy.on,
            "state": state,
        }

    def _registry_inputs(self, work: _Work) -> None:
        """Read the live registry and the node platform (read-only, once per run)."""
        from piceli.pipeline.registry_takeover import decide

        if work.takeover is not None and work.platforms is not None:
            return
        strategy = self.pipeline.deliver
        assert isinstance(strategy, NodeLoopbackRegistry)
        target = self.pipeline.target
        _, node = target.node(strategy.node)
        try:
            deployments = self.backend.list_deployments(target)
            platform = (
                self.backend.node_platform(target, node.name)
                if strategy.mirror
                else None
            )
        except PipelineError:
            raise
        except Exception as error:
            raise PipelineError(
                "pipeline-registry-unreadable",
                "could not read the namespace's Deployments or the registry node "
                f"({type(error).__name__}); check access with a read-only tool",
            ) from None
        if platform is not None and (
            platform.count("/") != 1 or platform.endswith(("/None", "/"))
        ):
            raise PipelineError(
                "pipeline-registry-unreadable",
                f"node {node.name} reports no architecture",
            )
        work.takeover = decide(
            strategy,
            node=node.name,
            owner=registry_owner(self.pipeline),
            deployments=deployments,
        )
        work.platforms = (platform,) if platform else ()

    def _registry_spec(self, work: _Work) -> PipelineReleaseSpec:
        self._registry_inputs(work)
        assert work.takeover is not None and work.platforms is not None
        return registry_release_spec(
            self.pipeline, platforms=work.platforms, takeover=work.takeover.takeover
        )

    def _mirror_platform(self, work: _Work) -> str | None:
        """The platform copied from a multi-arch index (``None``: every one)."""
        if not isinstance(self.pipeline.deliver, NodeLoopbackRegistry):
            return None
        self._registry_inputs(work)
        return work.platforms[0] if work.platforms else None

    def _plan_mirrors(
        self, work: _Work, registry_ready: bool
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pipeline = self.pipeline
        keys = mirrors(pipeline)
        platform = self._mirror_platform(work)
        used = used_mirrors(pipeline)
        host = mirror_node_registry(pipeline)
        repositories = {key: mirror_repository(pipeline, key) for key in keys}
        present = [False] * len(keys)
        if registry_ready:
            present = self.backend.registry_present(
                self._route(),
                [(repositories[key], key.rpartition("@")[2]) for key in keys],
            )
        stage: dict[str, Any] = {}
        hashed: list[dict[str, Any]] = []
        for key, found in zip(keys, present, strict=True):
            repository = repositories[key]
            found = bool(found) and (
                mirror_receipt(pipeline.state_dir, key, repository) is not None
            )
            work.mirrors[key] = {"repository": repository, "present": found}
            stage[key] = {
                "action": "present" if found else "mirror",
                "repository": repository,
                "reference": f"{host}/{repository}@{key.rpartition('@')[2]}",
                "platform": platform or "all",
                "used": key in used,
            }
            hashed.append(
                {"source": key, "repository": repository, "platform": platform or "all"}
            )
        return stage, hashed

    def _receipt(self, name: str, config: str) -> tuple[Path, dict[str, Any]] | None:
        return delivery_receipt(self.pipeline.state_dir, name, config)

    def _present(self, name: str, config: str, work: _Work) -> bool:
        """The last delivery of this exact image is still in the registry/node."""
        from piceli.k8s.release_spec import ImageHandoffError, load_delivery_receipt

        found = self._receipt(name, config)
        if found is None:
            return False
        path, receipt = found
        strategy = self.pipeline.deliver
        if isinstance(strategy, NodeImport):
            reference = (receipt.get("image") or {}).get("reference")
            if not isinstance(reference, str) or receipt.get("target") is None:
                return False
            if not self.backend.node_present(self._node_url(), reference, config):
                return False
        else:
            route = self._route()
            repository = self._repository(name)
            target = receipt.get("target") or {}
            manifest = (receipt.get("image") or {}).get("manifest_digest")
            if (
                target.get("repository") != repository
                or receipt.get("node_registry")
                != (route.node_registry or target.get("registry"))
                or not isinstance(manifest, str)
            ):
                return False
            if not self.backend.registry_present(route, [(repository, manifest)])[0]:
                return False
        try:
            work.delivered[name] = load_delivery_receipt(name, path)
        except ImageHandoffError:
            return False
        return True

    # ------------------------------------------------ restore points (backup)
    def _desired_workloads(self, work: _Work) -> list[dict[str, Any]]:
        """The workloads as the release will apply them.

        Build images not delivered yet stay placeholders (a change); mirrored
        images use their mirror reference, as the release does.
        """
        from piceli.pipeline.compose import (
            mirror_references,
            preview_context,
            render_app,
            resolve,
        )

        delivered = all(name in work.delivered for name in work.used)
        composition = resolve(
            render_app(self.pipeline, preview_context(self.pipeline)),
            images=self._release_images(work) if delivered else None,
            secrets={},
            pin_node=None,
            mirrors=mirror_references(self.pipeline),
        )
        return [
            json.loads(json.dumps(dict(resource.manifest)))
            for component in composition.components
            for resource in component.resources
        ]

    def _restore_plan(self, work: _Work) -> tuple[Any, list[dict[str, Any]]]:
        """The restore point this release needs, against live state (read-only)."""
        from piceli.pipeline.model import handle_image
        from piceli.restore.claims import plan_claims
        from piceli.restore.model import RestorePointError
        from piceli.restore.plan import plan

        desired = self._desired_workloads(work)
        cluster = self.backend.restore_cluster(self.pipeline.target)
        classes: dict[str | None, bool] = {}

        def expandable(name: str | None) -> bool:
            if name not in classes:
                classes[name] = cluster.expandable(name)
            return classes[name]

        try:
            live, claims = cluster.workloads(), cluster.claims()
            growth = getattr(self.pipeline.app, "claim_growth", None)
            try:
                claim_plan = plan_claims(
                    desired,
                    live,
                    claims,
                    declared=growth() if callable(growth) else {},
                    expandable=expandable,
                )
            except RestorePointError as error:
                raise PipelineError(error.code, str(error)) from None
        finally:
            cluster.close()
        work.claim_plan = claim_plan
        try:
            result = plan(
                desired,
                live,
                claims,
                pending=lambda image: handle_image(image) is not None,
                hooks=self.pipeline.app.quiesce_hooks(),
                include=self.pipeline.restore_points.include
                if self.pipeline.restore_points is not None
                else "touched",
                also=claim_plan.touched(),
            )
        except RestorePointError as error:
            raise PipelineError(error.code, str(error)) from None
        return result, desired

    def _plan_backup(
        self, work: _Work, _reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        settings = self.pipeline.restore_points
        assert settings is not None
        result, _desired = self._restore_plan(work)
        work.restore_plan = result
        stage = {
            "action": "backup" if result.claims else "skip",
            "directory": self._shown(self.pipeline.restore_point_directory),
            "claims": result.claims,
            "writers": [
                {
                    key: item[key]
                    for key in ("workload", "replicas", "claims", "quiesce")
                }
                for item in result.writers
            ],
            **(
                {"why": "the release changes no workload that writes a retained claim"}
                if not result.claims
                else {}
            ),
        }
        hashed: dict[str, Any] = {
            "settings": settings.describe(),
            "restore": result.identity(),
        }
        claim_plan = work.claim_plan
        if claim_plan is not None and not claim_plan.empty:
            # Only when a claim grows or moves, so other plans keep their hashes.
            stage["claim_changes"] = list(claim_plan.steps)
            hashed["claims"] = claim_plan.identity()
        if claim_plan is not None and claim_plan.notes:
            stage["claim_notes"] = list(claim_plan.notes)
        return stage, hashed

    def _plan_plan(
        self, work: _Work, reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        fingerprint = model_fingerprint(self.pipeline)
        # 0.19: what goes on the tailnet and why not the rest; shown, not
        # hashed (the objects themselves are in the plan's actions).
        tailnet = tailnet_report(self.pipeline)
        access = {"access": tailnet} if tailnet is not None else {}
        if any(name not in work.delivered for name in work.used):
            preview = self._preview(work)
            # The preview itself is never hashed (its digests are
            # placeholders); only its ownership outcome is, and after
            # delivery the real plan may not go beyond it (see _run_plan).
            hashed_preview: dict[str, Any] = {
                "model": fingerprint,
                "ownership": _ownership(preview["changes"]),
            }
            if preview.get("secret_adoptions"):
                hashed_preview["secret_adoptions"] = preview["secret_adoptions"]
            if preview.get("expected_not_ready"):
                hashed_preview["expected_not_ready"] = preview["expected_not_ready"]
            return (
                {
                    "state": "pending",
                    "why": "images are not delivered yet",
                    "preview": preview,
                    **access,
                },
                hashed_preview,
            )
        result = self._release_plan(work)
        drift = _drift(result)
        kept = result.to_dict()["kept_orphaned"]
        adopted = result.secret_adoptions
        replaced = _replaced_pods(result)
        broken = expected_not_ready(result.to_dict()["actions"])
        stage = {
            "state": "planned",
            "release": result.release,
            "mode": result.mode,
            "summary": result.counts,
            "changes": _changes(result),
            "drift": drift,
            **({"replaces_pods": replaced} if replaced else {}),
            **({"expected_not_ready": broken} if broken else {}),
            "images": work.release_images,
            **({"kept_orphaned": kept} if kept else {}),
            **({"secret_adoptions": adopted} if adopted else {}),
            **access,
        }
        hashed = {
            "model": fingerprint,
            "release": result.release,
            "actions": _hex(_compact(result)),
            "drift": drift,
        }
        if adopted:
            # Only when secret values are read back from the cluster, so other
            # plans keep their hash.
            hashed["secret_adoptions"] = adopted
        if broken:
            # Only when declared, so other plans keep their hash.
            hashed["expected_not_ready"] = broken
        if kept:
            # Only when a prune keeps something, so other plans keep their hash.
            hashed["kept_orphaned"] = [
                {key: item[key] for key in ("kind", "name", "namespace")}
                for item in kept
            ]
        return stage, hashed

    def _placeholders(self, work: _Work) -> dict[str, str]:
        """``pending-build`` or ``pending-delivery`` per undelivered build image."""
        return {
            name: (
                "pending-delivery"
                if work.producer[name].images.get(name, {}).get("image_id")
                else "pending-build"
            )
            for name in work.used
            if name not in work.delivered
        }

    def _preview(self, work: _Work) -> dict[str, Any]:
        """The release plan's structure with placeholder digests; never approvable.

        Built on a separate release runner, so it never becomes the work's
        release plan: nothing is persisted, and objects that carry a
        placeholder image are not sent to the cluster (not even as a dry run).
        A plan that needs adoption or replacement is refused here, before
        anything is built or delivered, with the release engine's
        ``blocking`` list.
        """
        placeholders = self._placeholders(work)
        images: dict[str, ImageRef] = dict(pinned_images(self.pipeline, work.producer))
        for name in work.used:
            images[name] = work.delivered.get(name) or pending_image(
                name, placeholders[name]
            )
        marker = {"approvable": False, "placeholders": placeholders}
        try:
            runner = self.backend.release_runner(release_spec(self.pipeline, images))
            result = runner.placeholder_preview(skip_dry_run=uses_pending_image)
        except Exception as error:
            failure = app_release_refusal(error)
            failure.details = {**failure.details, "stage": "plan", "preview": marker}
            raise failure from None
        changes = _changed(result["actions"])
        broken = expected_not_ready(result["actions"])
        preview = {
            **marker,
            "state": "previewed",
            "summary": result["summary"],
            "changes": changes,
            **({"expected_not_ready": broken} if broken else {}),
            **(
                {"kept_orphaned": result["kept_orphaned"]}
                if result.get("kept_orphaned")
                else {}
            ),
            "drift": _drifted(result["drift"]),
            "authorized": result["authorized"],
            "dry_run_skipped": result["dry_run_skipped"],
            "dry_run_unavailable": result["dry_run_unavailable"],
            **(
                {"secret_adoptions": result["secret_adoptions"]}
                if result.get("secret_adoptions")
                else {}
            ),
        }
        preview["preview_hash"] = _hex(
            {
                "schema": "piceli.deploy-preview.v1",
                "placeholders": placeholders,
                "actions": [
                    {key: item[key] for key in ("operation", "kind", "name")}
                    for item in result["actions"]
                ],
                "authorized": result["authorized"],
                **({"expected_not_ready": broken} if broken else {}),
            }
        )
        return preview

    def _release_images(self, work: _Work) -> dict[str, ImageRef]:
        images: dict[str, ImageRef] = dict(pinned_images(self.pipeline, work.producer))
        for name in work.used:
            images[name] = work.delivered[name]
        return images

    def _release_plan(self, work: _Work) -> PlanResult:
        images = self._release_images(work)
        spec = release_spec(self.pipeline, images, provenance=work.provenance)
        runner = self.backend.release_runner(spec)
        try:
            result = runner.plan()
        except Exception as error:
            raise app_release_refusal(error) from None
        work.runner, work.release_plan = runner, result
        work.release_images = {name: ref.identity for name, ref in images.items()}
        return result

    def _unchanged(self, work: _Work, reapply: bool) -> bool:
        if reapply or work.runner is None or work.release_plan is None:
            return False
        return unchanged(work.runner, work.release_plan)

    def _plan_apply(
        self, work: _Work, reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if work.release_plan is None:
            return {"action": "pending"}, {"reapply": reapply}
        work.noop = self._unchanged(work, reapply)
        return (
            {
                "action": "skip" if work.noop else "apply",
                "release": work.release_plan.release,
            },
            {"reapply": reapply},
        )

    def _cluster(self) -> PreRolloutCluster:
        return self.backend.prerollout_cluster(
            self.pipeline.target,
            poll_seconds=float(self.pipeline.execution.get("poll_seconds", 2.0)),
        )

    def _prerollout(self) -> PreRolloutStage:
        return PreRolloutStage(self.pipeline, self._cluster, self.say)

    def _plan_prerollout(
        self, _work: _Work, _reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return self._prerollout().plan(render_offline(self.pipeline))

    def _plan_checks(
        self, _work: _Work, _reapply: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        kept, skipped = scoped_checks(self.pipeline)
        described = [describe_check(check) for check in kept]
        value: dict[str, Any] = {
            "checks": described,
            "rollback_on_failed_checks": self.pipeline.rollback_on_failed_checks,
        }
        if skipped:
            # Bound into the hash only when an environment's stack drops a
            # check, so other pipelines keep their combined hash.
            value["skipped"] = skipped
        return dict(value), value

    # ------------------------------------------------------ approval policy
    def policy_decision(self, plan: CombinedPlan) -> PolicyDecision:
        """Whether every action of ``plan`` is inside the owner's policy.

        Covers the release plan (or, before the images exist, its placeholder
        preview: the real plan may not adopt, replace or delete beyond it and
        is checked against the policy again after delivery) and the
        node-loopback registry's release.

        :raises PipelineError: ``approval-policy-missing`` when the pipeline
            declares no ``auto_approve``.
        """
        policy = self.pipeline.auto_approve
        if policy is None:
            raise PipelineError(
                "approval-policy-missing",
                "the pipeline declares no auto_approve policy; approve the "
                "combined hash instead",
            )
        release = plan.stages.get("plan", {})
        if release.get("state") == "pending":
            release = release.get("preview") or {}
        actions = list(release.get("changes", ()))
        drift = list(release.get("drift", ()))
        registry = plan.stages.get("deliver", {}).get("registry")
        if isinstance(registry, dict):
            actions.extend(registry.get("changes", ()))
            existing = registry.get("existing") or {}
            if existing.get("action") in {"adopt", "replace"}:
                actions.append(
                    {
                        "operation": existing["action"],
                        "kind": "Deployment",
                        "name": existing.get("name"),
                    }
                )
        return policy.evaluate(actions, drift=drift)

    def _within_policy(self, result: PlanResult) -> None:
        """Refuse a policy-approved run whose real release plan left the policy."""
        if self.run is None or self.run.data.get("approved_by") != "policy":
            return
        policy = self.pipeline.auto_approve
        decision = (
            policy.evaluate(_changes(result), drift=_drift(result))
            if policy is not None
            else None
        )
        if decision is None or not decision.allowed:
            raise PipelineError(
                "approval-policy-exceeded",
                "after delivery the release plan is outside the owner's "
                "approval policy ("
                + ", ".join(decision.violations if decision else ["no policy"])
                + "); nothing was applied: plan again and have the owner "
                "approve the combined hash",
                details={"policy": decision.to_dict()} if decision else {},
            )

    # ---------------------------------------------------------- execution
    def execute(
        self,
        plan: CombinedPlan,
        approval: str,
        *,
        reapply: bool = False,
        policy: PolicyDecision | None = None,
    ) -> dict[str, Any]:
        """Run an approved plan (``approval`` must equal its combined hash).

        ``policy`` is the decision of :meth:`policy_decision` when the run is
        approved by the owner's policy instead of a human (it must allow the
        plan); the release plan made after delivery is then checked again.
        """
        if policy is not None and not policy.allowed:
            raise PipelineError(
                "approval-policy-exceeded",
                "the plan is outside the owner's approval policy: "
                + ", ".join(policy.violations),
                details={"policy": policy.to_dict()},
            )
        if approval == preview_hash(plan):
            raise PipelineError(
                "pipeline-preview-not-approvable",
                "this is the hash of a placeholder preview, not of a plan; "
                "approve the combined hash",
            )
        if approval != plan.combined_hash:
            raise PipelineError(
                "pipeline-plan-changed",
                "the approved hash is not the current combined plan; plan again",
            )
        self._work = plan.work
        self.run = self.journal.create(
            pipeline=self.identity(),
            combined_hash=plan.combined_hash,
            until=plan.until,
            approval=approval,
            plan={"hashed": plan.hashed, "stages": plan.stages},
            refs=self.checkouts.describe() if self.checkouts else None,
            approved_by="policy" if policy is not None else None,
            stages=self.stages,
        )
        return self._continue(plan.until, reapply=reapply)

    def resume(self) -> dict[str, Any]:
        """Continue the latest unfinished run at its first unfinished stage."""
        run = self.journal.latest()
        if run is None or run.state in FINISHED:
            raise PipelineError(
                "pipeline-nothing-to-resume",
                "no interrupted or failed deploy run to resume",
            )
        if run.data["pipeline"] != self.identity():
            raise PipelineError(
                "pipeline-resume-changed",
                "the pipeline's app, owner or target differs from the run's",
            )
        self.run = run
        refs = run.data.get("refs") or {}
        if refs:
            # The run's own commits, never a re-resolved branch.
            self._open_checkouts(
                recorded_requests({n: v["commit"] for n, v in refs.items()})
            )
            assert self.checkouts is not None
            for name, value in refs.items():
                self.checkouts.checkouts[name].rev = str(value.get("ref"))
        self._work = self._restore(run)
        self._rebuild_missing(run)
        run.set_state("running", resumed_at=now())
        return self._continue(str(run.data["until"]), reapply=False, resuming=True)

    def _restore(self, run: Run) -> _Work:
        """Rebuild the work state from the journal (finished stages keep outputs)."""
        from piceli.k8s.release_spec import load_delivery_receipt

        work = _Work()
        approved = run.data["plan"]["hashed"].get("inputs", {}).get("builds", {})
        build_out = run.output("build")
        for build in self.pipeline.builds:
            try:
                spec, inputs, lock = self._load(build)
                plan = spec.plan(inputs)
            except Exception as error:
                raise classify(error) from None
            item = _BuildWork(
                build,
                spec,
                plan,
                inputs,
                lock,
                self.pipeline.state_dir / "builds" / spec.name,
            )
            done = build_out.get(spec.name)
            if done:
                item.cached = True
                item.images = dict(done["images"])
            elif approved.get(spec.name) != plan.plan_hash:
                raise PipelineError(
                    "pipeline-resume-changed",
                    f"build {spec.name!r} changed since the run was approved; "
                    "plan and approve a new run",
                )
            for image in spec.images:
                work.producer[image.name] = item
            work.builds.append(item)
        work.used = used_handles(self.pipeline)
        work.provenance = self._provenance(
            run.output("inputs").get("sources")
            or run.data["plan"]["stages"].get("inputs", {}).get("sources")
            or {}
        )
        if run.stage("deliver").get("state") in {"done", "skipped"}:
            for name, entry in run.output("deliver").get("images", {}).items():
                # By digest in this state directory: the run may have started
                # on another runner (shared state), where the path differed.
                config = entry.get("config_digest")
                path = (
                    self._delivery_path(name, config)
                    if isinstance(config, str)
                    else Path(entry["receipt"])
                )
                work.delivered[name] = load_delivery_receipt(name, path)
                work.present[name] = True
        return work

    def _rebuild_missing(self, run: Run) -> None:
        """Build again what a resume cannot deliver (the run began elsewhere).

        With shared state a run can be resumed on another runner. When its
        build finished but its delivery did not, the images exist only in the
        first runner's engine: the build stage runs again (same approved
        build plan), unless each image is here or already delivered.
        """
        work = self._work
        if (
            work is None
            or run.stage("build").get("state") not in {"done", "skipped"}
            or run.stage("deliver").get("state") in {"done", "skipped"}
        ):
            return
        missing = False
        for item in work.builds:
            for name, entry in item.images.items():
                config = entry.get("image_id") if isinstance(entry, dict) else None
                if not isinstance(config, str) or name not in work.used:
                    continue
                if self._image_here(item, name, config) or self._delivered_elsewhere(
                    name, config
                ):
                    continue
                item.cached, item.images, missing = False, {}, True
                break
        if missing:
            self.say(
                "[build] images of the interrupted run are not here: building again"
            )
            run.set_stage("build", state="pending")

    def _continue(
        self, until: str, *, reapply: bool, resuming: bool = False
    ) -> dict[str, Any]:
        assert self.run is not None
        run = self.run
        names = ordered_stages(run.data.get("stages") or {})
        limit = names.index(until)
        for name in names[: limit + 1]:
            if run.stage(name).get("state") in {"done", "skipped"}:
                continue
            started = time.monotonic()
            run.set_stage(name, state="running")
            self._emit(name, "running")
            try:
                state, output = getattr(self, f"_run_{name}")(reapply, resuming)
            except KeyboardInterrupt:
                run.set_stage(name, state="interrupted")
                run.set_state("interrupted")
                self._emit(name, "interrupted")
                self._finish()
                raise
            except BaseException as error:
                failure = classify(error)
                result = "failed" if failure.failed else "rejected"
                run.set_stage(
                    name,
                    state=result,
                    reason=failure.code,
                    message=str(failure),
                    seconds=round(time.monotonic() - started, 3),
                    **(
                        {"output": failure.details.get("output")}
                        if "output" in failure.details
                        else {}
                    ),
                )
                final = failure.details.get("run_state", "failed")
                run.set_state(final, reason=failure.code)
                self._emit(name, result, {"reason": failure.code})
                self._finish()
                raise failure from None
            run.set_stage(
                name,
                state=state,
                output=output,
                seconds=round(time.monotonic() - started, 3),
            )
            self._emit(name, state, output)
        final = "ready" if limit == len(names) - 1 else "stopped"
        run.set_state(final)
        self._finish()
        return self.result(final)

    def _finish(self) -> None:
        """After a run ends (any outcome): write its summary, then keep the
        state directory within ``cache_budget``. Neither may fail the run."""
        assert self.run is not None
        from piceli.pipeline import summary

        self._start_stopped_writers()
        try:
            summary.write(self.run, self.pipeline.state_dir)
        except Exception as error:  # a summary never changes the outcome
            self.say(f"[summary] not written ({type(error).__name__})")
        self.cache = self._enforce_budget()

    def _enforce_budget(self) -> dict[str, Any] | None:
        """Prune the state directory to ``cache_budget`` (the run lock is held)."""
        budget = self.pipeline.cache_budget
        if budget is None:
            return None
        from piceli.maintenance.cache import (
            PruneOptions,
            format_size,
            prune_one,
            prune_temporary,
            state_dirs,
        )

        try:
            item = state_dirs(self.pipeline)[0]
            report = prune_one(item, PruneOptions(budget=budget))
            prune_temporary()
        except Exception as error:
            self.say(f"[cache] budget not enforced ({type(error).__name__})")
            return None
        over = report["budget"]["over"]
        if report["freed_bytes"] or over:
            self.say(
                f"[cache] {format_size(report['bytes_after'])} of "
                f"{format_size(budget)} budget"
                + (
                    f", freed {format_size(report['freed_bytes'])}"
                    if report["freed_bytes"]
                    else ""
                )
                + (" (still over budget: piceli cache status)" if over else "")
            )
        return {
            "budget_bytes": budget,
            "bytes": report["bytes_after"],
            "freed_bytes": report["freed_bytes"],
            "over_budget": over,
        }

    def result(self, state: str) -> dict[str, Any]:
        assert self.run is not None
        run = self.run
        stages = {
            name: run.stage(name).get("state")
            for name in ordered_stages(run.data.get("stages") or {})
        }
        plan = run.output("plan")
        apply = run.output("apply")
        from piceli.pipeline.summary import summary_paths

        body = {
            "schema": EVENT_SCHEMA,
            "event": "result",
            "state": state,
            "run_id": run.run_id,
            "combined_hash": run.data["combined_hash"],
            "stages": stages,
            "release": apply.get("release") or plan.get("release"),
            "images": plan.get("images", {}),
            **(
                {"approved_by": "policy"}
                if run.data.get("approved_by") == "policy"
                else {}
            ),
        }
        json_path, markdown_path = summary_paths(run.path)
        if json_path.is_file() and markdown_path.is_file():
            body["summary"] = {"json": str(json_path), "markdown": str(markdown_path)}
        if self.cache is not None:
            body["cache"] = self.cache
        point = run.output("backup").get("restore_point")
        if isinstance(point, str):
            body["restore_point"] = point
        broken = declared_not_ready(plan, apply)
        if broken:
            body["expected_not_ready"] = broken
        pruned = pruned_objects(plan, run.stage("apply").get("state"))
        if pruned is not None:
            body["pruned"] = pruned
        checks = run.output("checks")
        if isinstance(checks.get("verification"), Mapping):
            # The checks re-ran against a release whose manifests did not
            # change (a changed check set): a verification, not a deploy.
            body["verification"] = {
                **checks["verification"],
                "checks_hash": checks.get("checks_hash"),
                "passed": bool(checks.get("passed")),
            }
        return body

    # -------------------------------------------------------- stage: inputs
    def _run_inputs(
        self, _reapply: bool, _resuming: bool
    ) -> tuple[str, dict[str, Any]]:
        work = self._work
        assert work is not None
        if not work.builds:
            return "skipped", {"why": "no build"}
        return "done", {
            **({"refs": self.checkouts.describe()} if self.checkouts else {}),
            "builds": {item.spec.name: item.plan.plan_hash for item in work.builds},
            "sources": {
                source["name"]: {
                    key: source.get(key)
                    for key in ("commit", "dirty", "diff_sha256", "changed_paths")
                }
                for item in work.builds
                for source in (item.sources or {}).get("sources", [])
            },
        }

    # --------------------------------------------------------- stage: build
    def _run_build(self, _reapply: bool, _resuming: bool) -> tuple[str, dict[str, Any]]:
        from piceli.artifacts.build_spec import BuildGrant
        from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec

        work = self._work
        assert work is not None
        if not work.builds:
            return "skipped", {"why": "no build"}
        output: dict[str, Any] = {}
        built = False
        for item in work.builds:
            name = item.spec.name
            began = now()  # 0.16.0: each build's own times
            if not item.cached:
                item.cached, item.images = self._cached_build(item)
            if item.cached:
                self.say(f"[build] {name}: cached (plan {item.plan.plan_hash[7:19]})")
            else:
                log = self._shown(item.directory / "build.log")
                grant: BuildGrant | HostBuildGrant
                if isinstance(item.spec, HostBuildSpec):
                    self.say(f"[build] {name}: building on the host (log: {log})")
                    grant = HostBuildGrant(
                        item.plan.plan_hash,
                        time.time() + item.spec.timeout_seconds + 3600,
                    )
                else:
                    self.say(f"[build] {name}: building (log: {log})")
                    grant = BuildGrant(
                        item.spec.builder.digest,
                        time.time() + item.spec.timeout_seconds + 3600,
                        item.spec.network != "none",
                        item.plan.plan_hash,
                    )
                item.directory.mkdir(parents=True, exist_ok=True)

                def progress(line: str, name: str = name) -> None:
                    self.say(f"[build] {name}: {line}")

                receipt = self.backend.build(
                    item.spec,
                    grant,
                    item.directory / "outputs",
                    inputs=item.inputs,
                    lock=item.lock,
                    log=item.directory / "build.log",
                    progress=progress,
                )
                if self.checkouts:
                    # The requested revisions next to the sources' commits.
                    receipt = {**receipt, "refs": self.checkouts.describe()}
                write_private(
                    item.receipt_path, json.dumps(receipt, sort_keys=True, indent=2)
                )
                item.images = dict(receipt["outputs"]["images"])
                built = True
            output[name] = {
                "cached": item.cached,
                "started_at": began,
                "finished_at": now(),
                "plan_hash": item.plan.plan_hash,
                "receipt": str(item.receipt_path),
                "images": {
                    image: {
                        key: entry.get(key)
                        for key in ("image_id", "digest", "ref", "platform")
                    }
                    | (
                        {"size_bytes": entry["size_bytes"]}
                        if type(entry.get("size_bytes")) is int
                        else {}
                    )
                    for image, entry in item.images.items()
                },
            }
        return ("done" if built else "skipped"), output

    # ------------------------------------------------------- stage: deliver
    def _run_deliver(
        self, _reapply: bool, resuming: bool
    ) -> tuple[str, dict[str, Any]]:
        from piceli.k8s.release_spec import load_delivery_receipt

        work = self._work
        assert work is not None
        mirrored = mirrors(self.pipeline)
        if not work.used and not mirrored:
            return "skipped", {"why": "no built image is used"}
        strategy = self.pipeline.deliver
        output: dict[str, Any] = {"strategy": strategy.kind if strategy else None}
        acted = False
        if isinstance(strategy, NodeLoopbackRegistry):
            registry, changed = self._ensure_registry(work, resuming)
            output["registry"] = registry
            acted = acted or changed
        images: dict[str, Any] = {}
        for name in work.used:
            config = work.producer[name].images[name]["image_id"]
            ref = work.delivered.get(name)
            if ref is None or ref.image_id != config:
                work.delivered.pop(name, None)
                if not self._present(name, config, work):
                    result = self._deliver(name, config)
                    work.delivered[name] = load_delivery_receipt(
                        name, self._delivery_path(name, config)
                    )
                    acted = True
                    images[name] = {"action": result}
                else:
                    images[name] = {"action": "present"}
            else:
                images[name] = {"action": "present"}
            delivered = work.delivered[name]
            if delivered.image_id != config:
                raise PipelineError(
                    "image-digest-mismatch",
                    f"image {name!r}: the delivery receipt is not the built image",
                )
            images[name].update(
                reference=delivered.reference,
                identity=delivered.identity,
                config_digest=config,
                receipt=str(self._delivery_path(name, config)),
            )
            self.say(
                f"[deliver] {name}: {images[name]['action']} "
                f"{_short_reference(delivered.reference)}"
            )
        output["images"] = images
        if mirrored:
            output["mirrors"], copied = self._run_mirrors(work)
            acted = acted or copied
        return ("done" if acted else "skipped"), output

    def _run_mirrors(self, work: _Work) -> tuple[dict[str, Any], bool]:
        """Copy each ``mirror=`` image that is not present yet (content-addressed)."""
        from piceli.artifacts.mirror import MirrorSource, public

        pipeline = self.pipeline
        strategy = pipeline.deliver
        assert isinstance(strategy, NodeLoopbackRegistry | Registry)
        platform = self._mirror_platform(work)
        output: dict[str, Any] = {}
        acted = False
        for key in mirrors(pipeline):
            repository = mirror_repository(pipeline, key)
            path = mirror_path(pipeline.state_dir, key, repository)
            known = work.mirrors.get(key, {})
            if known.get("present") and mirror_receipt(
                pipeline.state_dir, key, repository
            ):
                receipt = json.loads(path.read_text())
                action = "present"
            else:
                self.say(f"[deliver] mirror {_short_reference(key)}: copying")
                domain = MirrorSource.parse(key).domain
                receipt = self.backend.mirror_deliver(
                    self._route(),
                    key,
                    repository,
                    platform=platform,
                    credentials=(strategy.mirror_credentials or {}).get(domain),
                )
                write_private(
                    path, json.dumps(receipt, sort_keys=True, indent=2) + "\n"
                )
                if receipt.get("state") != "succeeded":
                    from piceli.errors import ERRORS

                    reason = receipt.get("reason")
                    failed = receipt.get("state") == "failed"
                    details = {"output": {"mirrors": {key: public(receipt)}}}
                    message = f"mirror of {key!r} did not succeed ({reason})"
                    if not (isinstance(reason, str) and reason in ERRORS):
                        raise PipelineError(
                            "pipeline-mirror-failed",
                            message,
                            failed=failed,
                            details=details,
                        )
                    raise PipelineError(reason, message, failed=failed, details=details)
                action = str(receipt.get("result") or "mirrored")
                acted = acted or action == "mirrored"
            work.mirrors[key] = {"repository": repository, "present": True}
            reference = str(receipt.get("pull_ref"))
            output[key] = {
                "action": action,
                "reference": reference,
                "digest": key.rpartition("@")[2],
                "platform": receipt.get("platform"),
                "receipt": str(path),
            }
            self.say(f"[deliver] mirror {_short_reference(key)}: {action}")
        return output, acted

    def _ensure_registry(
        self, work: _Work, resuming: bool
    ) -> tuple[dict[str, Any], bool]:
        """Apply the node-loopback registry's release when its plan changes anything."""
        runner, result = work.registry_runner, work.registry_plan
        if runner is None or result is None or resuming:
            runner = self.backend.release_runner(self._registry_spec(work))
            result = runner.plan()
            work.registry_runner, work.registry_plan = runner, result
        info: dict[str, Any] = {"release": result.release, "summary": result.counts}
        if unchanged(runner, result):
            info["action"] = "unchanged"
            return info, False
        self.say(f"[deliver] registry {result.release}: applying")
        self._bind(runner, "[deliver] registry: ")
        outcome = runner.apply(result.plan_hash)
        info["action"] = "applied"
        info["execution"] = outcome["execution"]
        if outcome["execution"]["state"] != "ready":
            raise PipelineError(
                "pipeline-registry-not-ready",
                "the node-loopback registry did not become ready",
                failed=True,
                details={"output": {"registry": info}},
            )
        return info, True

    def _archive(self, name: str) -> Path | None:
        """The OCI archive a host build wrote for image ``name`` (else ``None``)."""
        work = self._work
        if work is None or name not in work.producer:
            return None
        return work.producer[name].archive(name)

    def _source(self, name: str) -> dict[str, Any]:
        """Where a delivery reads image ``name``: a host build's archive, or the
        engine's own ID when it is not the config digest; else nothing extra."""
        archive = self._archive(name)
        if archive is not None:
            return {"archive": archive}
        work = self._work
        entry = work.producer[name].images.get(name) if work is not None else None
        local_id = entry.get("local_id") if isinstance(entry, dict) else None
        return {"local_id": local_id} if isinstance(local_id, str) else {}

    def _deliver(self, name: str, config: str) -> str:
        """Deliver one image; returns the receipt's result (pushed, imported …)."""
        strategy = self.pipeline.deliver
        if isinstance(strategy, NodeImport):
            from piceli.k8s.release_spec import content_tag

            reference = f"{self._repository(name)}:{content_tag(config)}"
            self.say(f"[deliver] {name}: importing into the node as {reference}")
            receipt = self.backend.node_deliver(
                self._node_url(), config, reference, **self._source(name)
            )
        else:
            route = self._route()
            repository = self._repository(name)
            self.say(f"[deliver] {name}: pushing to {repository}")
            receipt = self.backend.registry_deliver(
                route, config, repository, **self._source(name)
            )
        path = self._delivery_path(name, config)
        write_private(path, json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        if receipt.get("state") != "succeeded":
            from piceli.errors import ERRORS

            reason = receipt.get("reason")
            failed = receipt.get("state") == "failed"
            details = {"output": {"images": {name: public(receipt)}}}
            message = f"delivery of image {name!r} did not succeed ({reason})"
            if not (isinstance(reason, str) and reason in ERRORS):
                raise PipelineError(
                    "pipeline-delivery-failed", message, failed=failed, details=details
                )
            raise PipelineError(reason, message, failed=failed, details=details)
        return str(receipt.get("result") or "delivered")

    # -------------------------------------------------------- stage: backup
    def _run_backup(
        self, _reapply: bool, _resuming: bool
    ) -> tuple[str, dict[str, Any]]:
        """Take the restore point the approved plan showed (see ``restore_points``).

        The claims and writers are planned again against live state with the
        delivered images; they may be fewer than approved (an image turned
        out unchanged) but never more (``restore-point-plan-changed``).
        """
        from piceli.restore.model import RestorePointError
        from piceli.restore.runner import take

        work = self._work
        settings = self.pipeline.restore_points
        assert work is not None and self.run is not None and settings is not None
        approved = (
            self.run.data["plan"]["hashed"].get("backup", {}).get("restore") or {}
        )
        result, desired = self._restore_plan(work)
        allowed_claims = {item["claim"] for item in approved.get("claims", ())}
        allowed_writers = {item["workload"] for item in approved.get("writers", ())}
        extra = sorted(
            {item["claim"] for item in result.claims} - allowed_claims
        ) + sorted({item["workload"] for item in result.writers} - allowed_writers)
        claim_plan = work.claim_plan
        steps = list(claim_plan.steps) if claim_plan is not None else []
        approved_steps = [
            json.dumps(item, sort_keys=True)
            for item in self.run.data["plan"]["hashed"].get("backup", {}).get("claims")
            or ()
        ]
        extra += sorted(
            f"claim {item['claim']} ({item['action']})"
            for item in (claim_plan.identity() if claim_plan is not None else [])
            if json.dumps(item, sort_keys=True) not in approved_steps
        )
        if extra:
            raise PipelineError(
                "restore-point-plan-changed",
                "the release now touches " + ", ".join(extra) + ", which the "
                "approved plan's backup stage did not show; plan again",
            )
        if not result.claims:
            self.say("[backup] no workload that writes a retained claim changes")
            return "skipped", {
                "why": "the release changes no workload that writes a retained claim"
            }
        declared = {
            f"{item.get('kind')}/{(item.get('metadata') or {}).get('name')}"
            for item in desired
            if (item.get("spec") or {}).get("replicas") is not None
        }
        # The release starts writers whose replicas it declares; the others
        # (autoscaled) start right after the copy, and all of them when the
        # run stops here.
        keep = (
            declared
            if STAGE_AFTER_BACKUP in self.run.data.get("stages", {})
            and self.run.data.get("until") != "backup"
            else set()
        )
        if steps and keep != declared:
            # A move is switched by the apply; a run that ends before it
            # leaves the workloads on their old claims.
            raise PipelineError(
                "claim-growth-needs-apply",
                "the release grows or moves a claim, which only a run that "
                "goes on to the apply may do; run without --until backup",
            )
        cluster = self.backend.restore_cluster(
            self.pipeline.target, say=self._progress("[backup] ")
        )
        grown: list[dict[str, Any]] = []
        try:
            record = take(
                cluster,
                result,
                settings,
                self.pipeline.restore_point_directory,
                context={
                    "app": self.pipeline.app.name,
                    "namespace": self.pipeline.target.namespace,
                    "target": self.pipeline.target.identity(),
                    "run_id": self.run.run_id,
                    "combined_hash": self.run.data.get("combined_hash"),
                },
                # Every writer stays stopped while claims grow or move.
                keep_stopped=(
                    {item["workload"] for item in result.writers} if steps else keep
                ),
                say=self._progress("[backup] "),
            )
            if steps:
                grown = self._grow_claims(cluster, record, steps, keep)
        except RestorePointError as error:
            started = error.details.get("writers_started")
            if started:
                self.say(
                    "[backup] started again on the running release: "
                    + ", ".join(started)
                )
            raise PipelineError(
                error.code,
                str(error),
                failed=True,
                details={"writers_started": started} if started is not None else None,
            ) from None
        finally:
            cluster.close()
        skipped = record.get("skipped") or []
        if record.get("state") == "skipped":
            return "skipped", {
                "why": "every claim the release touches is over max_claim_bytes",
                "skipped_claims": skipped,
            }
        # Writers changed: the release plan is made again from live state.
        work.runner, work.release_plan = None, None
        self.say(
            f"[backup] restore point {record['id']}: "
            f"{len(record['claims'])} claim(s) verified"
        )
        return "done", {
            "restore_point": record["id"],
            "directory": self._shown(self.pipeline.restore_point_directory),
            "claims": [
                {
                    key: item[key]
                    for key in (
                        "claim",
                        "workload",
                        "bytes",
                        "sha256",
                        "content_sha256",
                    )
                }
                for item in record["claims"]
            ],
            "stopped": record["writers"],
            "left_stopped": record.get("left_stopped", []),
            **({"claim_changes": grown} if grown else {}),
            **({"skipped_claims": skipped} if skipped else {}),
        }

    def _grow_claims(
        self,
        cluster: Any,
        record: dict[str, Any],
        steps: list[dict[str, Any]],
        keep: set[str],
    ) -> list[dict[str, Any]]:
        """Grow or move the planned claims while every writer is stopped.

        On success the writers the release does not start are started again;
        on any failure every writer is started again on its old claims (the
        workloads were not switched) and the error propagates.
        """
        from piceli.restore.claims import grow
        from piceli.restore.model import RestorePointError
        from piceli.restore.runner import _Writers

        settings = self.pipeline.restore_points
        assert settings is not None
        say = self._progress("[backup] ")
        writers = _Writers(cluster, say)
        writers.stopped = list(record["writers"])
        directory = self.pipeline.restore_point_directory / str(record["id"])
        try:
            jobs = self._cluster()
            try:
                grown = grow(
                    cluster,
                    steps,
                    record=record,
                    directory=directory,
                    workloads={
                        item["workload"]: cluster.workload(item["kind"], item["name"])
                        for item in writers.stopped
                    },
                    verifies=self.pipeline.app.restore_verifies(),
                    jobs=jobs,
                    app=self.pipeline.app.name,
                    image=settings.image,
                    timeout_seconds=settings.timeout_seconds,
                    run_as_user=settings.run_as_user,
                    say=say,
                )
            finally:
                close = getattr(jobs, "close", None)
                if callable(close):
                    close()
        except BaseException as error:
            started = writers.start()
            record["left_stopped"] = []
            if isinstance(error, RestorePointError):
                error.details["writers_started"] = started
            raise
        started = writers.start(keep)
        record["left_stopped"] = [
            item["workload"]
            for item in writers.stopped
            if item["workload"] not in started and item["replicas"]
        ]
        return grown

    def _start_stopped_writers(self) -> None:
        """Start writers the backup stage left stopped when no apply started them.

        Only writers still at zero replicas are scaled back (to their count
        before the restore point); never fails the run.
        """
        if self.run is None or self.pipeline.restore_points is None:
            return
        output = self.run.output("backup")
        left = set(output.get("left_stopped") or ())
        if not left or self.run.stage("apply").get("state") in {"done"}:
            return
        from piceli.restore.runner import _Writers

        try:
            cluster = self.backend.restore_cluster(self.pipeline.target)
            try:
                writers = _Writers(cluster, self._progress("[backup] "))
                writers.stopped = [
                    item
                    for item in output.get("stopped") or ()
                    if item["workload"] in left
                ]
                writers.start()
            finally:
                cluster.close()
        except Exception as error:  # never changes the run's outcome
            self.say(
                "[backup] writers left stopped could not be started again "
                f"({type(error).__name__}); scale them back: " + ", ".join(sorted(left))
            )

    # ---------------------------------------------------------- stage: plan
    def _run_plan(self, _reapply: bool, resuming: bool) -> tuple[str, dict[str, Any]]:
        work = self._work
        assert work is not None
        images = self._release_images(work)
        identities = {name: ref.identity for name, ref in images.items()}
        if work.release_plan is None or work.release_images != identities or resuming:
            result = self._release_plan(work)
        else:
            result = work.release_plan
        if resuming:
            approved = (
                self.run.data["plan"]["hashed"].get("plan", {}) if self.run else {}
            )
            if approved.get("release") not in (None, result.release):
                raise PipelineError(
                    "pipeline-resume-changed",
                    "the release differs from the approved one; plan again",
                )
        self._within_preview(result)
        self._within_policy(result)
        self.say(
            f"[plan] release {result.release} ({result.mode}): "
            + (
                ", ".join(f"{n} {op}" for op, n in result.counts.items())
                or "no actions"
            )
        )
        adopted = result.secret_adoptions
        for item in adopted:
            self.say(
                f"[plan] secret {item['secret']}: adopted from Secret "
                + ", ".join(item["from"])
                + " (no record in the state; values kept, not rotated)"
            )
        kept = result.to_dict()["kept_orphaned"]
        broken = expected_not_ready(result.to_dict()["actions"])
        return "done", {
            **({"secret_adoptions": adopted} if adopted else {}),
            "release": result.release,
            "mode": result.mode,
            "plan_hash": result.plan_hash,
            "summary": result.counts,
            "changes": _changes(result),
            "diff": _diff_fields(result),
            "images": work.release_images,
            "source": result.source,
            **({"expected_not_ready": broken} if broken else {}),
            **({"kept_orphaned": kept} if kept else {}),
        }

    def _within_preview(self, result: PlanResult) -> None:
        """Refuse a real plan that adopts, replaces or deletes beyond the preview.

        An approval given before the images existed covered the placeholder
        preview's ownership outcome only. When the real plan (with digests)
        takes over or removes another object, nothing is applied: plan again
        (build and delivery are now skipped) and approve the real plan.
        """
        if self.run is None:
            return
        approved = self.run.data["plan"]["stages"].get("plan", {}).get("preview")
        if not isinstance(approved, dict):
            return
        allowed = set(_ownership(approved.get("changes", [])))
        extra = [item for item in _ownership(_changes(result)) if item not in allowed]
        # Secret values read back from the cluster are covered only when the
        # preview showed them (same generator, same Secrets).
        shown = {
            (item["secret"], tuple(item["from"]))
            for item in approved.get("secret_adoptions", ())
        }
        extra += [
            f"adopt secret {item['secret']} from Secret {', '.join(item['from'])}"
            for item in result.secret_adoptions
            if (item["secret"], tuple(item["from"])) not in shown
        ]
        if extra:
            raise PipelineError(
                "pipeline-preview-changed",
                "after delivery the release plan would "
                + ", ".join(extra)
                + ", which the approved preview did not show; plan again and "
                "approve the real release plan",
            )

    # --------------------------------------------------------- stage: apply
    def _run_apply(self, reapply: bool, resuming: bool) -> tuple[str, dict[str, Any]]:
        work = self._work
        assert work is not None and self.run is not None
        planned = self.run.output("plan")
        if work.runner is None or work.release_plan is None:
            self._release_plan(work)
        assert work.runner is not None and work.release_plan is not None
        runner = work.runner
        release = planned.get("release") or work.release_plan.release
        plan_hash = planned.get("plan_hash") or work.release_plan.plan_hash
        self._bind(runner, f"[apply] {release}: ")
        if self._unchanged(work, reapply):
            self.say(f"[apply] {release}: unchanged, already deployed and ready")
            return "skipped", {
                "release": release,
                "why": "unchanged",
                **_last_seen(runner, runner.history.entries()[-1]),
            }
        outcome: dict[str, Any] | None = None
        if resuming:
            entry = next(
                (
                    item
                    for item in reversed(runner.history.entries())
                    if item.get("plan_hash") == plan_hash
                ),
                None,
            )
            if entry is not None and entry["state"] == "ready":
                return "done", {
                    "release": release,
                    "execution": {"state": "ready", **_last_seen(runner, entry)},
                }
            if (
                entry is not None
                and entry["mode"] == "create"
                and entry["state"]
                # "refused" is the history state of releases before 0.4.1.
                not in {"cancelled", "rejected", "refused"}
            ):
                self.say(f"[apply] {release}: resuming the interrupted execution")
                outcome = runner.resume(release)
        if outcome is None:
            # A refusal (including stale/expired approval) cannot authorize a
            # replacement plan. Recovery must retain the recorded plan hash;
            # the caller can explicitly plan and approve another run.
            self.say(f"[apply] {release}: applying")
            outcome = runner.apply(plan_hash)
        output = {
            "release": outcome.get("release", release),
            "execution": outcome["execution"],
            **({"source": outcome["source"]} if "source" in outcome else {}),
        }
        if outcome["execution"]["state"] != "ready":
            category = outcome["execution"].get("failure_category", "not ready")
            diagnosis = outcome.get("diagnosis")
            # ``output`` (journaled) keeps only the compact causes;
            # ``diagnosis`` (log tails, events) is for this result only.
            details = {
                "output": output,
                **({"diagnosis": diagnosis} if diagnosis else {}),
            }
            if category == "apply-crashloop":
                raise PipelineError(
                    "pipeline-apply-crashloop",
                    f"release {release} cannot start ({category})",
                    failed=True,
                    details=details,
                )
            from piceli.k8s.ops.executor import precondition_text

            found = diagnosis or outcome["execution"].get("diagnosis") or {}
            refused = precondition_text(found.get("precondition"))
            if refused:
                # 0.26.3: refused before any write, so the live release (and
                # its pods) is untouched: say what failed, not "not ready".
                raise PipelineError(
                    "pipeline-apply-not-ready",
                    f"release {release} was not applied: a precondition failed "
                    f"({category}): {refused}",
                    failed=True,
                    details=details,
                )
            raise PipelineError(
                "pipeline-apply-not-ready",
                f"release {release} did not become ready ({category})",
                failed=True,
                details=details,
            )
        return "done", output

    # --------------------------------------------------- stage: prerollout
    def _run_prerollout(
        self, reapply: bool, _resuming: bool
    ) -> tuple[str, dict[str, Any]]:
        work = self._work
        assert work is not None and self.run is not None
        if work.runner is None or work.release_plan is None:
            self._release_plan(work)
        assert work.release_plan is not None
        if self._unchanged(work, reapply):
            return "skipped", {"why": "unchanged", "checks": [], "skipped": []}
        rendered = render_delivered(self.pipeline, self._release_images(work))
        runner, release = work.runner, work.release_plan.release
        assert runner is not None

        def release_config(
            wanted: set[tuple[str, str]],
        ) -> Mapping[tuple[str, str], Any]:
            return runner.release_config(release, wanted)

        return self._prerollout().run(
            rendered,
            changed=changing(work.release_plan.to_dict()["actions"]),
            run_id=self.run.run_id,
            release_config=release_config,
        )

    # -------------------------------------------------------- stage: checks
    def _run_checks(
        self, _reapply: bool, _resuming: bool
    ) -> tuple[str, dict[str, Any]]:
        work = self._work
        assert work is not None and self.run is not None
        pipeline = self.pipeline
        checks, skipped = scoped_checks(pipeline)
        extra: dict[str, Any] = {"skipped": skipped} if skipped else {}
        if self.revision:
            # 0.88.0: the commits these checks stand for.
            extra["revision"] = dict(self.revision)
        for item in skipped:
            self.say(f"[checks] {item['check']}: skipped (not in stack)")
        digest = checks_digest(checks)
        if not checks:
            return "skipped", {
                "passed": True,
                "why": "no checks",
                "checks_hash": digest,
                **extra,
            }
        release = self.run.output("plan").get("release")
        # The release's manifests did not change (nothing applied): its checks
        # run only when this check set was not verified against it yet (a
        # check changed, was added or removed), and a failure never rolls a
        # release back that this run did not roll out. A new revision (other
        # source commits, 0.88.0) runs them too: each commit gets checks of
        # its own, even when its images and manifests did not change.
        verifying = self.run.stage("apply").get("state") == "skipped"
        verification: dict[str, Any] | None = None
        if verifying:
            last = self.journal.last_checks(str(release))
            same = last is not None and last["passed"] and last["checks_hash"] == digest
            covered = not self.revision or (last or {}).get("revision") == self.revision
            if same and covered:
                self.say(f"[checks] {release}: already verified")
                return "skipped", {
                    "passed": True,
                    "why": "release already verified",
                    "checks_hash": digest,
                    **({"revision": extra["revision"]} if self.revision else {}),
                }
            if same:
                trigger = "new-revision"
            elif (
                last is not None
                and last["checks_hash"] is not None
                and last["checks_hash"] != digest
            ):
                trigger = "checks-changed"
            else:
                trigger = "unverified"
            verification = {"trigger": trigger, "applied": False}
            self.say(
                f"[checks] {release}: manifests unchanged; verifying the running "
                f"release ({trigger})"
            )
        runner = self.check_runner or self.backend.check_runner()
        context = CheckContext(
            target=pipeline.target,
            kubeconfig=pipeline.target.kubeconfig.absolute(),
            context=pipeline.target.context,
            namespace=pipeline.target.namespace,
            release=str(release),
            images={name: ref.reference for name, ref in work.delivered.items()},
            app=pipeline.app,
            state_dir=pipeline.state_dir,
            base=pipeline.base,
        )
        report = runner(checks, context)
        passed = bool(report.passed)
        output: dict[str, Any] = {
            "passed": passed,
            "results": [describe_result(item) for item in report.results],
            "checks_hash": digest,
            **({"verification": verification} if verification is not None else {}),
            **extra,
        }
        self.say(f"[checks] {release}: {'passed' if passed else 'FAILED'}")
        if passed:
            return "done", output
        run_state = "failed"
        if verification is not None:
            # Nothing was applied: the running release stays (no rollback).
            self.say(
                f"[checks] {release}: not rolled back (its manifests did not "
                "change); the environment is degraded until a check passes"
            )
        elif pipeline.rollback_on_failed_checks:
            output["rollback"] = self._rollback(work)
            if output["rollback"].get("state") == "ready":
                run_state = "rolled-back"
        raise PipelineError(
            "pipeline-checks-failed",
            f"release {release} failed its checks",
            failed=True,
            details={"output": output, "run_state": run_state},
        )

    def _rollback(self, work: _Work) -> dict[str, Any]:
        """Re-apply the previous release (journaled in the run's checks stage)
        with its ``started_at`` and ``finished_at`` (0.16.0)."""
        began = now()
        result = self._rollback_to_previous(work)
        return {**result, "started_at": began, "finished_at": now()}

    def _rollback_to_previous(self, work: _Work) -> dict[str, Any]:
        from piceli.k8s.release_runner import ReleaseError

        runner = work.runner
        if runner is None:
            # Resuming at the checks stage: the release was planned and applied
            # by an earlier invocation, so bind the runner without re-planning.
            runner = work.runner = self.backend.release_runner(
                release_spec(
                    self.pipeline,
                    self._release_images(work),
                    provenance=work.provenance,
                )
            )
        try:
            target = runner.resolve_rollback_target("previous")
        except ReleaseError as error:
            self.say(f"[checks] rollback: not possible ({error})")
            return {
                "state": "unavailable",
                "reason": "checks-rollback-unavailable",
                "message": str(error),
            }
        self.say(f"[checks] rolling back to {target}")
        self._bind(runner, f"[checks] rollback {target}: ")
        try:
            # The whole previous release (0.16.0): what the failed release
            # removed and the previous one declares is created again. No
            # loop: the environment stops at ``checks-failed-rolled-back``.
            result = runner.plan(rollback_to="previous")
            outcome = runner.apply(
                result.plan_hash, expected_intent="rollback", expected_release=target
            )
        except Exception as error:
            failure = classify(error)
            self.say(f"[checks] rollback to {target} rejected: {failure}")
            return {
                "state": "rejected",
                "release": target,
                "reason": failure.code,
                "message": str(failure),
            }
        return {
            "state": outcome["execution"]["state"],
            "release": target,
            "execution": outcome["execution"],
        }


def preview_hash(plan: CombinedPlan) -> str | None:
    """The placeholder preview's hash in ``plan``, if its release plan is pending."""
    preview = plan.stages.get("plan", {}).get("preview")
    return preview.get("preview_hash") if isinstance(preview, dict) else None


def _short_reference(reference: str) -> str:
    """``repo@sha256:<12 hex>…`` for human lines; receipts keep the full digest."""
    name, sep, digest = reference.partition("@sha256:")
    return f"{name}@sha256:{digest[:12]}…" if sep and len(digest) > 12 else reference
