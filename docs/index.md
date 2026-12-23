# Piceli Documentation

**Approve exactly what will change in your Kubernetes cluster, whoever proposed it.**

```{image} _static/img/deploy-flow.gif
:alt: piceli deploy: plan, approve the plan hash, stream each stage to ready, then piceli status
:width: 720px
:align: center
```

Piceli lets you describe a Kubernetes application in typed Python (a typed
`App`, Piceli templates, the official `kubernetes` client models, or plain
YAML/JSON), shows you exactly what would change in the live cluster, and
applies only the plan you approved, in dependency order, with a durable journal
that makes every run resumable. You approve a hash of the plan: if the cluster
or the plan changed since, nothing runs. It is a Python-native alternative to
hand-maintained YAML, Kustomize overlays and Helm templates.

```{admonition} Project status: pre-alpha
:class: warning

Piceli is under active development and its APIs change between releases. Every
cluster change goes through one recoverable engine: server-side apply with
preconditions, a durable journal and resume, always against an explicit
kubeconfig file and context. See {doc}`overview` for the architecture and
{doc}`roadmap` for the status of each feature.
```

## A first taste

```python
# app.py
from piceli import App, Checks, Pipeline, Target

target = Target.kubeconfig("hello.kubeconfig", context="kind-hello", namespace="hello")

app = App("hello")
web = app.deployment(
    "web",
    image="docker.io/library/nginx:1.27@sha256:<digest>",
    ports=[80],
    ready=app.probe.http("/", 80),
)
app.service(web, port=80, access=app.access.forward(local=18080, health="/"))

pipeline = Pipeline(app, target, checks=Checks.http(web, "/", expect=200))
```

```bash
piceli render app.py:app --namespace hello               # manifests, no cluster
piceli deploy app.py:pipeline --plan                     # review; prints a combined hash
piceli deploy app.py:pipeline --approve <combined-hash>  # runs exactly that plan
piceli status app.py:pipeline                            # is it up, which URLs
```

{doc}`getting_started/index` runs this end to end on a disposable `kind`
cluster.

## Where to start

::::{grid} 1 2 2 3
:gutter: 3

:::{grid-item-card} Getting started
:link: getting_started/index
:link-type: doc

From nothing to a running, checked app in a disposable cluster.
:::

:::{grid-item-card} Overview and architecture
:link: overview
:link-type: doc

The mental model (model → plan → execute → observe), the engine and a
glossary.
:::

:::{grid-item-card} When to use Piceli
:link: when_to_use
:link-type: doc

What Piceli covers and its current limits, and the same app written in
Piceli, Helm, Kustomize, cdk8s and Pulumi.
:::

:::{grid-item-card} A realistic app
:link: reference_app
:link-type: doc

One typed module for dev, staging and prod: StatefulSet, Gateway route,
custom resource, network policy, SOPS secret and checks.
:::

:::{grid-item-card} Deploy from source
:link: deploy
:link-type: doc

`piceli deploy`: plan, apply and check in one resumable run.
:::

:::{grid-item-card} Approve any manifests
:link: apply
:link-type: doc

`piceli apply`: plan and approve Helm output or plain YAML, no Python.
:::

:::{grid-item-card} Let an agent plan, approve it yourself
:link: mcp
:link-type: doc

`piceli mcp`: an AI agent plans and applies, and only your signature approves.
:::

:::{grid-item-card} Roll back, resume, stop
:link: release_cli
:link-type: doc

`piceli release`: work on what `deploy` and `apply` made.
:::

:::{grid-item-card} Coming from kubectl or YAML
:link: migrate_from_kubectl
:link-type: doc

Import a live namespace or manifest files as a typed app.
:::

:::{grid-item-card} Using Piceli from an agent
:link: agents
:link-type: doc

One page: the rules, the deploy steps and what needs approval.
:::

:::{grid-item-card} Command reference
:link: reference/cli
:link-type: doc

Every command and option, with side effects and approval rules.
:::

:::{grid-item-card} Error codes
:link: reference/errors
:link-type: doc

Every refusal code: cause, fix and whether a retry can succeed.
:::

:::{grid-item-card} Roadmap
:link: roadmap
:link-type: doc

The maturity of every feature, and where the project is heading.
:::
::::

## Extras

The pages above are the core. The extras are optional, and may change faster:

- **Images:** {doc}`containerized_builds`, {doc}`host_builds`, {doc}`dev_builds`
  and the registries.
- **GitOps:** {doc}`gitops`, one environment per branch, {doc}`compositions` and
  {doc}`multicluster`.
- **Web UI:** {doc}`ui`, on your machine or in the cluster.
- **Other people's clusters:** {doc}`client_delivery` and {doc}`helm_charts`.
- **Machines:** {doc}`infrastructure` and {doc}`nix_hosts`.
- **Merge trains:** {doc}`train`.

The {doc}`roadmap` lists every feature, core or extra, with its maturity.

## Part of the Pynenc ecosystem

Piceli is developed alongside [Pynenc](https://docs.pynenc.org), a distributed task
orchestration library, but it does not depend on it. It works with any Kubernetes
workload.

```{toctree}
:hidden:
:maxdepth: 2
:caption: Learn

getting_started/index
overview
when_to_use
comparisons
kubernetes_model/index
```

```{toctree}
:hidden:
:maxdepth: 2
:caption: Core

typed_apps
crds
environments
reference_app
deploy
plans_and_diffs
apply
mcp
release_cli
checks
pre_rollout_checks
state
secrets
access
managed_clusters
ci
migrate_from_kubectl
testing
compatibility
deployment_planning
```

```{toctree}
:hidden:
:maxdepth: 2
:caption: Extras: images

containerized_builds
host_builds
dev_builds
source_identity
publishing_images
image_scanning
node_delivery
node_local_registry
cluster_registry
registry_retention
artifact_delivery
release_files
maintenance
heavy_work
```

```{toctree}
:hidden:
:maxdepth: 2
:caption: Extras: GitOps and UI

gitops
compositions
components
multicluster
cluster_init
release_candidates
ui
ui_cluster_install
opentelemetry
deploy_events
operations_lens
operator_workflow
```

```{toctree}
:hidden:
:maxdepth: 2
:caption: Extras: clients and data

client_delivery
helm_charts
restore_points
```

```{toctree}
:hidden:
:maxdepth: 2
:caption: Extras: machines and trains

infrastructure
nix_hosts
single_nixos_host
train
```

```{toctree}
:hidden:
:maxdepth: 2
:caption: Reference

agents
agents_extras
cli/index
reference/cli
reference/errors
api
```

```{toctree}
:hidden:
:maxdepth: 1
:caption: Project

roadmap
faq
changelog
contributing/index
license
```
