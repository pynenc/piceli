"""A release made from plain manifests: what ``piceli apply`` hands the engine.

:func:`manifest_spec` turns the objects :mod:`piceli.k8s.manifests` read into
a :class:`~piceli.k8s.release_spec.ReleaseSpec`. From there everything is the
engine behind ``piceli release``: plan, hash, approval, journal, resume and
rollback.

The state directory also gets :data:`APPLY_FILE`: the target and settings of
the last run, without the manifests. ``piceli release status|resume|rollback|
stop --spec <that file>`` works on the release through it.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from piceli.k8s.manifests import Manifests
from piceli.k8s.ops.plan import (
    DeploymentComponent,
    DeploymentComposition,
    ResourceIntent,
)
from piceli.k8s.release_secret_spec import GivenSecretSpec
from piceli.k8s.release_spec import (
    MANIFESTS_COMPOSITION,
    ImageRef,
    ReleaseContext,
    ReleaseSpec,
    ReleaseSpecError,
)

if TYPE_CHECKING:
    from piceli.k8s.release import ReleaseSource

#: The file in the state directory that ``piceli release --spec`` accepts.
APPLY_FILE = "apply.json"
APPLY_SCHEMA = "piceli.apply.v1"
FIELD_MANAGER = "piceli-apply"


@dataclass(frozen=True)
class ManifestReleaseSpec(ReleaseSpec):
    """A release whose composition is a set of manifests.

    ``manifests`` is ``None`` when the spec comes from :data:`APPLY_FILE`:
    enough to look at a release or finish one, not to plan a new one.
    """

    manifests: Manifests | None = field(default=None, compare=False)
    options: Mapping[str, Any] = field(default_factory=dict, compare=False)
    #: Every plan made with this spec needs a signed approval; its hash alone
    #: applies nothing (``piceli mcp``).
    signed: bool = field(default=False, compare=False)

    other_tools: ClassVar[bool] = True
    lists_dropped: ClassVar[bool] = True
    ran_only: ClassVar[bool] = True

    @property
    def given(self) -> Mapping[str, Any]:
        return {} if self.manifests is None else self.manifests.values

    @property
    def left_out(self) -> tuple[str, ...]:
        return () if self.manifests is None else self.manifests.left_out

    @property
    def plan_options(self) -> Mapping[str, Any]:
        return self.options

    def source(self) -> ReleaseSource | None:
        from piceli.k8s.release import ReleaseSource

        if self.manifests is None:
            return None
        return ReleaseSource("manifests", self.manifests.digest)

    def images(self) -> dict[str, ImageRef]:
        return {}

    def load_composition(self) -> Callable[[ReleaseContext], DeploymentComposition]:
        found = self.manifests

        def compose(ctx: ReleaseContext) -> DeploymentComposition:
            if found is None:
                raise ReleaseSpecError(
                    "this release was made from manifests: plan it with "
                    "`piceli apply`, which reads them",
                    code="manifests-required",
                )
            resources = []
            for manifest, private in zip(found.objects, found.private, strict=True):
                resource = ResourceIntent.from_manifest(manifest)
                for item in private:
                    resource = resource.with_secret(item.pointer, ctx.secret(item.name))
                resources.append(resource)
            # One component: the engine already orders objects by kind.
            return DeploymentComposition(
                (DeploymentComponent("manifests", tuple(resources)),)
            )

        return compose


def compose(_ctx: ReleaseContext) -> DeploymentComposition:
    """The entry point :data:`MANIFESTS_COMPOSITION` names; never called."""
    raise ReleaseSpecError(
        "plan this release with `piceli apply`", code="manifests-required"
    )


def owner(name: str, namespace: str) -> str:
    """The owner id on every object of one ``--name`` in one namespace."""
    return f"piceli-apply/{namespace}/{name}"


def manifest_spec(
    manifests: Manifests | None,
    *,
    name: str,
    target: Mapping[str, Any],
    state_dir: Path,
    state: str = "local",
    prune: bool = False,
    options: Mapping[str, Any] | None = None,
    signed: bool = False,
    window_seconds: int | None = None,
) -> ManifestReleaseSpec:
    """The release of ``manifests`` under ``name``; ``target`` is ``[target]``."""
    base = ReleaseSpec.from_dict(
        {
            "target": dict(target),
            "release": {
                "name": name,
                "owner": owner(name, str(target["namespace"])),
                "field_manager": FIELD_MANAGER,
                "composition": MANIFESTS_COMPOSITION,
                "state_dir": str(state_dir),
                "state": state,
                "prune": prune,
                **(
                    {}
                    if window_seconds is None
                    else {"approval_window_seconds": window_seconds}
                ),
            },
            # Charts are larger than hand-written apps.
            "execution": {"max_actions": 1024},
        },
        Path.cwd(),
    )
    model = base.model
    if manifests is not None:
        # Added after validation: a spec file can never declare this type.
        given: dict[str, Any] = {
            item.name: GivenSecretSpec(object=item.object, pointer=item.pointer)
            for fields in manifests.private
            for item in fields
        }
        model = model.model_copy(update={"secrets": given})
    return ManifestReleaseSpec(
        model,
        base.base,
        None,
        manifests=manifests,
        options=dict(options or {}),
        signed=signed,
    )


def write_apply_file(spec: ManifestReleaseSpec) -> Path:
    """Record how to reach this release again; returns the file."""
    from piceli.k8s.release_runner import _write_private

    release = spec.model.release
    path = spec.state_dir / APPLY_FILE
    _write_private(
        path,
        json.dumps(
            {
                "schema": APPLY_SCHEMA,
                "name": release.name,
                "state": release.state,
                "target": spec.model.target.model_dump(
                    mode="json", exclude_defaults=True
                ),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
    )
    return path


def read_apply_file(path: Path) -> ManifestReleaseSpec:
    """The spec :func:`write_apply_file` recorded (without its manifests)."""
    try:
        value = json.loads(path.read_text())
        if value["schema"] != APPLY_SCHEMA:
            raise ValueError
        return manifest_spec(
            None,
            name=value["name"],
            target=value["target"],
            state=value["state"],
            state_dir=path.resolve().parent,
        )
    except ReleaseSpecError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise ReleaseSpecError(f"{path} is not a file `piceli apply` wrote") from None


def is_apply_file(path: Path) -> bool:
    return path.name == APPLY_FILE


def private_objects(spec: ManifestReleaseSpec) -> Sequence[str]:
    """``Kind/name /pointer`` of every private value, for people (no value)."""
    if spec.manifests is None:
        return []
    return [
        f"{item.object} {item.pointer}"
        for fields in spec.manifests.private
        for item in fields
    ]
