"""One render as a client chart: what ``piceli bundle --helm`` and a chart
environment (:class:`piceli.envs.chart.ChartInstall`) both build.

Importing this module is side-effect free.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from piceli.bundle.build import Bundle, BundleError, build_bundle, part_of
from piceli.bundle.helm import HelmBundle, HelmChart, apply_toggle, build_helm

if TYPE_CHECKING:
    from piceli.bundle.naming import Naming

#: ``piceli bundle --version``'s default, and the version of the chart a chart
#: environment installs. Every object carries it as a label, so a version per
#: commit would change every object on every deploy.
CHART_VERSION = "0.1.0"


@dataclass(frozen=True)
class ChartBuild:
    """A chart and the bundle it was made of (its objects, before templating)."""

    base: Bundle
    chart: HelmBundle


def build_chart(
    components: list[dict[str, Any]],
    declaration: HelmChart | None,
    *,
    name: str,
    namespace: str,
    generators: Mapping[str, Any],
    version: str = CHART_VERSION,
    environment: str | None = None,
    storage_class: str | None = None,
    app_version: str | None = None,
    naming: Naming | None = None,
) -> ChartBuild:
    """The chart of a render, with the patched render of each of its toggles.

    :raises BundleError: as :func:`~piceli.bundle.build.build_bundle` and
        :func:`~piceli.bundle.helm.build_helm`.
    """

    def bundled(rendered: list[dict[str, Any]]) -> Bundle:
        return build_bundle(
            rendered,
            name=name,
            version=version,
            namespace=namespace,
            generators=generators,
            environment=environment,
            storage_class=storage_class,
            naming=naming,
        )

    base = bundled(components)
    patched = declaration.patched_values() if declaration is not None else {}
    variants = {
        toggle: bundled(apply_toggle(components, toggle, spec))
        for toggle, spec in patched.items()
    }
    return ChartBuild(
        base,
        build_helm(
            base, variants=variants, declaration=declaration, app_version=app_version
        ),
    )


def chart_with_images(
    declaration: HelmChart,
    images: Mapping[str, str],
    mirrors: Mapping[str, str] | None = None,
) -> ChartBuild:
    """The chart of ``declaration`` with its build images at ``images``.

    ``images`` maps a build image to its delivered reference by digest and
    ``mirrors`` a third-party reference to its copy. The app is rendered as
    ``piceli bundle --helm`` renders it (its own target namespace, no
    environment isolation, no node pin).

    :raises PipelineError: a pipeline that needs an environment, an image no
        build makes.
    :raises BundleError: see :func:`build_chart`.
    """
    from piceli.app import App
    from piceli.app import render as rendering
    from piceli.pipeline import Pipeline, PipelineError
    from piceli.pipeline.compose import (
        _pinned_ref,
        preview_context,
        render_app,
        resolve,
    )

    target = declaration.target
    generators: Mapping[str, Any] = {}
    if isinstance(target, Pipeline):
        if target.needs_environment:
            raise PipelineError(
                "pipeline-invalid",
                f"HelmChart: pipeline {target.name!r} has one target per app "
                "environment; pass HelmChart(pipeline.for_environment(NAME))",
            )
        context = preview_context(target)
        composition, generators = render_app(target, context), dict(target.secrets)
        app: Any = target.app
    elif isinstance(target, App):
        context = rendering.empty_context(
            rendering.environment_namespace(target, None) or "default"
        )
        try:
            composition, app = target.composition(context), target
        except ValueError as error:
            raise PipelineError("render-model-invalid", str(error)) from None
    else:
        raise PipelineError(
            "render-target-invalid", "a HelmChart wraps a Pipeline or an App"
        )
    components = rendering.rendered(
        rendering.as_released(
            resolve(
                composition,
                images={name: _pinned_ref(name, ref) for name, ref in images.items()},
                secrets={},
                pin_node=None,
                mirrors=mirrors,
            )
        ),
        dict(context.secrets),
    )
    name = part_of(components) or getattr(app, "name", None)
    if not name:
        raise BundleError("bundle-invalid", "the render has no part-of label")
    return build_chart(
        components,
        declaration,
        name=name,
        namespace=context.namespace,
        generators=generators,
    )
