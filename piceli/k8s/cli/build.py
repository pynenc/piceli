"""``piceli build job``: run the pipeline's host builds as a Job in the cluster.

``build job MODULE:ATTR --commit SHA --image BUILDER --repo URL`` plans a Job
on a labelled builder node (see :mod:`piceli.artifacts.cluster_build`):
without ``--approve`` it prints the plan and its hash (exit ``3``);
``--approve HASH`` creates the cache claim if missing and the Job, waits, and
prints a summary (image digests by platform). The full receipt is written
(private file) to ``--receipt-out``, default
``<state_dir>/cluster-builds/<commit>.json``.

``build job-run`` is the command the Job itself runs; it prints the receipt as
one line.

Output follows the CLI contract: one JSON object on stdout, human text on
stderr. Importing this module is side-effect free.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli.cli_contract import EXIT_APPROVAL, EXIT_FAILED, emit_json, reject, say

SCHEMA = "piceli.build-job.v1"

app = typer.Typer(
    rich_markup_mode=None,
    help="Builds that run in the cluster.",
    no_args_is_help=True,
)


def _selector(values: list[str] | None) -> dict[str, str] | None:
    if not values:
        return None
    result = {}
    for item in values:
        key, sep, value = item.partition("=")
        if not sep or not key:
            reject("cluster-build-invalid", "--selector is KEY=VALUE")
        result[key] = value
    return result


def _with_fetch(
    receipt: dict[str, Any], budget: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The build Job's source fetch time (0.23.0; its script measures it) and
    its cache budget check (0.35.0)."""
    import os

    value = os.environ.get("PICELI_BUILD_FETCH_SECONDS")
    if value and value.isdigit():
        receipt["fetch_seconds"] = float(value)
    if budget is not None:
        receipt["cache"] = budget
    return receipt


def _cache_budget(cache: Path) -> dict[str, Any] | None:
    """0.35.0: keep the Job's cache claim within its budget before building
    (never fails the build)."""
    from piceli.artifacts.cache_budget import from_environment

    try:
        return from_environment(cache, say=say)
    except OSError as error:
        say(f"[build] cache budget not checked ({type(error).__name__})")
        return None


@app.command("job")
def job(
    target: Annotated[
        str,
        typer.Argument(
            help="The pipeline, MODULE:ATTR or path/to/file.py:ATTR",
            show_default=False,
        ),
    ],
    commit: Annotated[str, typer.Option("--commit", help="Full Git commit id")],
    image: Annotated[
        str, typer.Option("--image", help="Builder image, name@sha256:...")
    ],
    repo: Annotated[
        str, typer.Option("--repo", help="Git remote URL (no credentials)")
    ],
    cache_key: Annotated[
        str | None, typer.Option("--cache-key", help="The branch (default: the commit)")
    ] = None,
    platform: Annotated[
        list[str] | None,
        typer.Option("--platform", help="linux/arm64, linux/amd64 (repeat)"),
    ] = None,
    git_secret: Annotated[
        str, typer.Option("--git-secret", help="Secret with keys username, password")
    ] = "piceli-build-git",
    selector: Annotated[
        list[str] | None,
        typer.Option("--selector", help="Builder node label KEY=VALUE (repeat)"),
    ] = None,
    namespace: Annotated[str | None, typer.Option("--namespace")] = None,
    storage: Annotated[
        str, typer.Option("--storage", help="Cache claim size")
    ] = "20Gi",
    storage_class: Annotated[str | None, typer.Option("--storage-class")] = None,
    timeout: Annotated[
        int, typer.Option("--timeout", help="Job deadline in seconds")
    ] = 3600,
    registry_url: Annotated[
        str | None, typer.Option("--registry-url", help="oci://host[:port]/prefix")
    ] = None,
    node_registry: Annotated[str | None, typer.Option("--node-registry")] = None,
    repo_root: Annotated[Path | None, typer.Option("--repo-root")] = None,
    receipt_out: Annotated[
        Path | None, typer.Option("--receipt-out", help="Where to write the receipt")
    ] = None,
    approve: Annotated[
        str | None, typer.Option("--approve", help="The plan hash to execute")
    ] = None,
    env: Annotated[str | None, typer.Option("--env")] = None,
) -> None:
    """Build at a commit as a Job on a builder node (plan, then --approve HASH)."""
    from piceli.artifacts.cluster_build import (
        DEFAULT_PLATFORMS,
        DEFAULT_SELECTOR,
        ClusterBuildConfig,
        plan_build_job,
        run_build_job,
    )
    from piceli.k8s.cli.maintenance import _pipeline
    from piceli.pipeline.errors import PipelineError

    pipeline = _pipeline(target, env)
    try:
        config = ClusterBuildConfig(
            image=image,
            repo=repo,
            git_secret=git_secret,
            selector=_selector(selector) or dict(DEFAULT_SELECTOR),
            namespace=namespace,
            storage=storage,
            storage_class=storage_class,
            timeout_seconds=timeout,
            registry_url=registry_url,
            node_registry=node_registry,
            repo_root=repo_root,
        )
        platforms = tuple(platform or DEFAULT_PLATFORMS)
        key = cache_key or commit
        plan = plan_build_job(
            pipeline, commit, cache_key=key, platforms=platforms, config=config
        )
        say(
            f"build job {plan.job['metadata']['name']}: {commit[:12]} for "
            f"{', '.join(plan.platforms)} on {plan.job['spec']['template']['spec']['nodeSelector']}"
        )
        if approve is None:
            say(
                f"approve with: piceli build job {target} ... --approve {plan.plan_hash}"
            )
            emit_json(
                {"schema": SCHEMA, "state": "approval-required", **plan.preview()}
            )
            raise typer.Exit(EXIT_APPROVAL)
        receipt = run_build_job(
            pipeline,
            commit,
            cache_key=key,
            platforms=platforms,
            config=config,
            approve=approve,
            say=say,
        )
    except PipelineError as error:
        if error.failed:
            emit_json(
                {
                    "schema": SCHEMA,
                    "state": "failed",
                    "reason": error.code,
                    **error.details,
                }
            )
            say(f"failed: {error} [{error.code}]")
            raise typer.Exit(EXIT_FAILED) from None
        reject(error.code, str(error))
    from piceli.pipeline.journal import write_private

    path = (
        receipt_out or pipeline.state_dir / "cluster-builds" / f"{commit[:12]}.json"
    ).absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, json.dumps(receipt, sort_keys=True, indent=2) + "\n")
    emit_json(
        {
            "schema": SCHEMA,
            "state": "succeeded",
            "commit": commit,
            "receipt": str(path),
            "job": receipt.get("job"),
            "images": receipt.get("delivered", {}),
        }
    )


@app.command("job-run")
def job_run(
    cache: Annotated[Path, typer.Option("--cache")],
    out: Annotated[Path, typer.Option("--out")],
    registry_url: Annotated[str, typer.Option("--registry-url")],
    source: Annotated[Path | None, typer.Option("--source")] = None,
    commit: Annotated[str | None, typer.Option("--commit")] = None,
    spec: Annotated[
        list[str] | None, typer.Option("--spec", help="host-build.toml (repeat)")
    ] = None,
    sources: Annotated[
        Path | None,
        typer.Option(
            "--sources",
            help="A composition build: the directory holding each fetched source",
        ),
    ] = None,
    component: Annotated[
        list[str] | None,
        typer.Option(
            "--component",
            help='A composition build: {"component","source","digest","repository"} '
            "as JSON (repeat)",
        ),
    ] = None,
    platform: Annotated[
        list[str] | None,
        typer.Option("--platform", help="A composition build: linux/amd64 (repeat)"),
    ] = None,
    image: Annotated[
        list[str] | None,
        typer.Option(
            "--image",
            help="A pipeline image build (with --sources and --spec SOURCE/PATH): "
            '{"image","repository","key"} as JSON (repeat)',
        ),
    ] = None,
    facts: Annotated[
        str | None,
        typer.Option(
            "--facts", help="A pipeline image build: declared node facts (JSON)"
        ),
    ] = None,
    node_registry: Annotated[str | None, typer.Option("--node-registry")] = None,
    timeout: Annotated[int, typer.Option("--timeout")] = 3600,
    archives_only: Annotated[
        bool,
        typer.Option(
            "--archives-only",
            help="Push nothing: list each image's OCI archive per platform in the "
            "receipt (a build host delivers them, 0.21.0)",
        ),
    ] = False,
    parallel: Annotated[
        int,
        typer.Option(
            "--parallel",
            min=1,
            help="A pipeline image build: build up to N platforms at once (a "
            "build host gives its free slots; default 1: one after another; "
            "0.114.0)",
        ),
    ] = 1,
    early_platforms: Annotated[
        bool,
        typer.Option(
            "--early-platforms",
            help="A pipeline image build: print a PICELI-PLATFORM-BUILT line "
            "as soon as each platform is built and delivered (a build host "
            "pushes it at once; 0.114.0)",
        ),
    ] = False,
) -> None:
    """Inside the build Job: build and push; print the receipt line."""
    import sys

    from piceli.artifacts.build_spec import BuildSpecError
    from piceli.artifacts.cache_budget import in_use
    from piceli.artifacts.cluster_build import encode_receipt
    from piceli.artifacts.cluster_build import job_run as run
    from piceli.artifacts.node_facts import NodeFacts, NodeFactsError
    from piceli.pipeline.errors import PipelineError

    budget = _cache_budget(cache)
    # 0.121.0: other builds of a docker build host share the blobs; none
    # evicts them while this one runs.
    blobs = [cache / "blobs"]
    if sources is not None and image:
        from piceli.infra.builders import job_run_spec

        try:
            wanted = [json.loads(item) for item in image]
            declared = json.loads(facts) if facts else None
        except ValueError:
            reject("cluster-build-invalid", "--image and --facts take JSON objects")
        if len(spec or []) != 1 or not all(isinstance(i, dict) for i in wanted):
            reject("cluster-build-invalid", "name one --spec SOURCE/PATH and --image")
        try:
            with in_use(cache, blobs):
                receipt = job_run_spec(
                    sources=sources,
                    spec=(spec or [""])[0],
                    images=wanted,
                    platforms=tuple(platform or ("linux/amd64",)),
                    cache=cache,
                    out=out,
                    registry_url=registry_url,
                    node_registry=node_registry,
                    facts=declared,
                    say=say,
                    archives_only=archives_only,
                    parallel=parallel,
                    early_platforms=early_platforms,
                )
        except BuildSpecError as error:
            _say_tail(error)
            with _failed_receipt(error, budget):
                reject(error.code, str(error))
        except PipelineError as error:
            _say_tail(error)
            with _failed_receipt(error, budget):
                reject(error.code, str(error), exit_code=EXIT_FAILED)
        sys.stdout.write("\n" + encode_receipt(_with_fetch(receipt, budget)) + "\n")
        sys.stdout.flush()
        return
    if sources is not None:
        from piceli.infra.builders import job_run_components

        try:
            items = [json.loads(item) for item in component or []]
        except ValueError:
            reject("cluster-build-invalid", "--component takes a JSON object")
        if not items or not all(isinstance(item, dict) for item in items):
            reject("cluster-build-invalid", "name at least one --component")
        try:
            with in_use(cache, blobs):
                receipt = job_run_components(
                    sources=sources,
                    items=items,
                    platforms=tuple(platform or ("linux/amd64",)),
                    cache=cache,
                    out=out,
                    registry_url=registry_url,
                    node_registry=node_registry,
                    say=say,
                    archives_only=archives_only,
                )
        except BuildSpecError as error:
            _say_tail(error)
            reject(error.code, str(error))
        except PipelineError as error:
            _say_tail(error)
            reject(error.code, str(error), exit_code=EXIT_FAILED)
        sys.stdout.write("\n" + encode_receipt(_with_fetch(receipt, budget)) + "\n")
        sys.stdout.flush()
        return
    if source is None or commit is None or not spec:
        reject(
            "cluster-build-invalid",
            "pass --source, --commit and --spec (or --sources and --component)",
        )
    try:
        raw: dict[str, Any] = json.loads(os.environ.get("PICELI_BUILD_FACTS", ""))
        facts = {name: NodeFacts.from_dict(value) for name, value in raw.items()}
    except (ValueError, NodeFactsError, AttributeError):
        reject("node-facts-unavailable", "PICELI_BUILD_FACTS is missing or invalid")
    try:
        with in_use(cache, blobs):
            receipt = run(
                source=source,
                specs=spec,
                cache=cache,
                out=out,
                registry_url=registry_url,
                node_registry=node_registry,
                facts=facts,
                commit=commit,
                timeout_seconds=timeout,
                say=say,
            )
    except BuildSpecError as error:
        _say_tail(error)
        reject(error.code, str(error))
    except PipelineError as error:
        reject(error.code, str(error), exit_code=EXIT_FAILED)
    sys.stdout.write("\n" + encode_receipt(_with_fetch(receipt, budget)) + "\n")
    sys.stdout.flush()


@contextlib.contextmanager
def _failed_receipt(
    error: Exception, budget: Mapping[str, Any] | None = None
) -> Iterator[None]:
    """0.75.0: after a failed build's rejection, its steps as the Job's last
    line (a receipt with ``state`` ``failed``), so the controller keeps the
    times of the steps that ran (``piceli gitops builds``). 0.143.0: with the
    cache check (``budget``) and the machine's load."""
    try:
        yield
    finally:
        steps = [dict(item) for item in getattr(error, "steps", None) or ()]
        if steps:
            import sys

            from piceli.artifacts.cluster_build import encode_receipt

            receipt: dict[str, Any] = {"state": "failed", "steps": steps}
            began = getattr(error, "steps_started_at", None)
            if began:  # 0.142.0
                receipt["steps_started_at"] = began
            # 0.143.0: the machine's load; 0.145.0: what the build used.
            receipt.update(getattr(error, "machine", None) or {})
            if budget is not None:
                receipt["cache"] = dict(budget)
            sys.stdout.write("\n" + encode_receipt(receipt) + "\n")
            sys.stdout.flush()


def _say_tail(error: Exception) -> None:
    """The end of a failed command's output, into the Job's log (redacted)."""
    tail = getattr(error, "output_tail", "")
    if not tail:
        return
    lines = tail.splitlines()
    say(f"[piceli] the failing command's last {len(lines)} line(s) of output:")
    for line in lines:
        say(f"  | {line}")
    first = getattr(error, "first_error", "")
    if first and first.splitlines()[0] not in lines[-len(first.splitlines()) :]:
        # 0.19: last, so the controller's short read of the log keeps it.
        say("[piceli] the first error:")
        for line in first.splitlines():
            say(f"  | {line}")
