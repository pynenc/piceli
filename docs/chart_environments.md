# Environments that install a client's chart

**Maturity: preview** (since 0.134.0). See {doc}`roadmap` for what that means.

A GitOps environment can install the Helm chart your clients get, with the
command they run (`helm upgrade --install`), on every deploy. Your own cluster
then tests the chart before a client does. Piceli keeps what it does for other
environments: it builds the images, shows a plan, waits for the approval, runs
the checks and records the history.

It needs a composition ({doc}`compositions`) and a chart declared with
`HelmChart` (see "As a Helm chart" in {doc}`client_delivery`).

## Example

```python
from piceli import HelmChart
from piceli.envs import ChartInstall, Environment, SecretValues

environments = [
    Environment(
        "client",
        namespace="shop-client",
        pipeline=pipeline,            # the app, its images and its checks
        cluster=cluster,
        follow={shop: "main"},
        chart=ChartInstall(
            chart=HelmChart(pipeline, scheduling=True),
            release="shop",
            values={"nodeSelector": {"disk": "ssd"}},
            secret_values=SecretValues("shop-values", {"token": "pollToken"}),
            timeout="10m",
        ),
    ),
]
```

- `chart` is the declaration `piceli bundle --helm` takes. The chart is the one
  that command writes, with this deploy's image digests; the same input gives
  the same bytes.
- `release` is the Helm release's name, `values` a `values.yaml` in Python.
- `secret_values` fills values from a Secret (see below).
- `timeout` is the longest wait for one deploy, from `1s` to `6h`.
- `rollback_on_failure=True` goes back to the revision that ran before when the
  upgrade, the wait or the checks fail. It is off by default, so you can look
  at the failed release. A first install has nothing to go back to and stays. The
  pipeline's own `rollback_on_failed_checks` does
  not apply to a chart.

**Use a new namespace.** Helm refuses to take over objects that a pipeline
environment already created, so do not turn an existing environment into a
chart environment in place.

## What the plan shows

The plan lists the objects that Helm would create, change or delete compared
with the installed revision, by kind and name. `piceli gitops status` prints
the hash to approve, as for any environment, and `auto_approve` works the same
way. The plan compares two charts: a change that someone made by hand in the
cluster is not in it.

After a deploy, `piceli gitops status`, `piceli gitops show RUN` and their JSON
have `chart`: the release, its Helm revision, the chart's version and its
digest. The version is always `0.1.0`, because every object carries it as a
label and a new version would change them all; the digest tells two charts
apart.

## Checks

The release is ready when its workloads are ready and stay so for three seconds.
A container without a readiness probe counts as ready from its start, even if it
crashes a moment later; give yours a probe.

The pipeline's checks run in the release's namespace once it is ready. A chart
names its Services and workloads as the app does, so a check of
`service/web` works on both. Two things differ:

- a check of an object that the chart does not have, or renders only with a
  value that is off, is refused before anything is planned
  (`chart-check-unknown`);
- cluster-wide objects have other names in a chart (one per release), so a
  Python check must not look for them by the app's name.

When a new commit changes no image and no value, nothing is installed and the
checks run again for that commit. Without `auto_approve` it still asks for an
approval first, as other environments do.

## Secrets

Prefer the chart's own `existing_secrets` (see {doc}`client_delivery`): the
chart then only names a Secret that you created in the namespace, and Piceli
never reads it.

`secret_values` is for values that the chart itself must hold.
`SecretValues("shop-values", {"token": "pollToken"})` reads the key `token` of
the Secret `shop-values` in the environment's namespace into the value
`pollToken` (a nested value is `smtp.password`; the chart's README lists its
secret inputs). Create that Secret first. Two things to know:

- **Helm stores the values it installs with**, these included, in its release
  Secret (`sh.helm.release.v1.…`) in the same namespace. Whoever can read
  Secrets there can read them. This is how Helm works and cannot be turned off.
- `piceli gitops enable` gives the controller's pod a directory in memory for
  the files Helm reads, when the composition declares a chart at that moment.
  After adding the first chart environment, run `piceli gitops enable` again.

A plain `values` entry that fills one of the chart's secret inputs is refused:
it would sit in Git.

## Rights

By default the controller installs into the environment's namespace only. When
the chart creates cluster-wide objects, name their kinds and let the owner
allow them:

```python
ChartInstall(..., allow_cluster=("PriorityClass",))
```

```sh
piceli gitops enable infra.py --image "$IMAGE" --chart-cluster-kinds
```

`--chart-cluster-kinds` adds exactly the kinds that the charts of the
composition declare to the controller's ClusterRole, and nothing else.
`ClusterRole` and `ClusterRoleBinding` need `--cluster-rbac` instead. Pass the
option every time you run `gitops enable`; without it the rules are removed.
`piceli cluster init` keeps them. The controller asks the API for these rights
before it starts Helm; a missing one stops the deploy with
`chart-right-missing`, which names the kind and the option.

## Several releases in one cluster

Give each environment its own namespace and release name. The chart makes the
names of cluster-wide objects per release, so they do not collide.

## Remove an environment

Removing the environment from the composition leaves the release running, as
for every named environment. Uninstall it yourself:

```sh
helm uninstall shop -n shop-client
```

Volume claims and Secrets that the chart marks as kept stay.

## What is not supported

- `stack`, `replicas`, `on_nodes`, `quota`, `access`, `restore_points`,
  `early_apply`, `stopped` and `clusters` on the same environment, and charts
  per branch. Each is refused with the reason; most have a chart value that
  does the same.
- Another cluster than the one that runs the controller.
- `piceli env stop` and `piceli env start`
  (`gitops-env-stop-unsupported`): Helm owns the workloads.
- Someone else's chart: only the chart Piceli makes of your app.
- A controller older than 0.134.0. `piceli gitops enable` refuses an `--image`
  that it can tell is older (`chart-controller-too-old`). An older controller
  that is not upgraded cannot import the new composition; it keeps the last one
  that worked and says so in its status.

## Errors

These come from the environment around the chart. {doc}`reference/errors` lists
every code that starts with `chart-`, the ones of the deploy itself included.

| Code | Meaning |
| --- | --- |
| `env-config-invalid` | The declaration is wrong; the message says which part. |
| `chart-check-unknown` | A check names an object that the chart does not install. |
| `chart-right-missing` | The controller may not create a cluster-wide kind the chart declares. |
| `chart-controller-too-old` | `--image` is a controller that does not know charts. |
| `gitops-env-stop-unsupported` | `env stop` or `env start` named a chart environment. |
