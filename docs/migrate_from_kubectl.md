# From kubectl scripts to Piceli

You have an app that you made by hand with `kubectl` commands. This tutorial
moves it into one Python file that you deploy with `piceli deploy`. Nothing
restarts: Piceli reads the live objects, writes the Python for them, and takes
them over as they are. From then on, you see every change as a plan and
approve it.

```{admonition} Maturity: preview
:class: note

`piceli import live`, `piceli import yaml` and `App.override` are **preview**:
the generated code, the command options and the JSON fields may change before
1.0. The error codes listed under [If it fails](#if-it-fails) are stable.
```

The example is a small shop, made by hand:

```sh
kubectl create namespace shop
kubectl -n shop create configmap web-settings --from-literal=greeting=hello
kubectl -n shop create secret generic web-token --from-literal=token=made-up-value
kubectl -n shop create -f web.yaml          # a volume claim and the Deployment "web"
kubectl -n shop expose deployment web --port 8080 --target-port 80
```

:::{dropdown} web.yaml, to follow along
```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: web-data
spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 100Mi
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  labels:
    app: web
spec:
  selector:
    matchLabels:
      app: web
  template:
    metadata:
      labels:
        app: web
    spec:
      containers:
        - name: nginx
          image: nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10
          ports:
            - containerPort: 80
          env:
            - name: GREETING
              valueFrom:
                configMapKeyRef: {name: web-settings, key: greeting}
            - name: TOKEN
              valueFrom:
                secretKeyRef: {name: web-token, key: token}
          readinessProbe:
            httpGet: {path: /, port: 80}
            periodSeconds: 2
          securityContext:
            allowPrivilegeEscalation: false
          volumeMounts:
            - name: data
              mountPath: /data
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: web-data
```
:::

## Prerequisites

- Piceli installed (`pip install piceli`), and `kubectl` on your `PATH`
  (Piceli uses it for the check after a deploy).
- A kubeconfig **file** (the file that says how to reach a cluster) and the
  name of a context in it. Piceli never uses `~/.kube/config`, `KUBECONFIG` or
  the current context: you always name both. For a
  [kind](https://kind.sigs.k8s.io/) cluster called `my-cluster`:
  `kind get kubeconfig --name my-cluster > my-cluster.kubeconfig`.
- Static credentials in that file: a client certificate or a token. To import,
  they must be able to `list` ConfigMaps, Secrets, Services,
  PersistentVolumeClaims, Deployments, NetworkPolicies and Pods in the
  namespace. To deploy, they must also be able to change those objects.
- Images named by **digest** (`nginx:1.27-alpine@sha256:…`, the exact content),
  as in `web.yaml`. If yours have only a tag (`nginx:1.27-alpine`), the pods
  are replaced once: read
  [If an image has only a tag](#if-an-image-has-only-a-tag) before step 4.

Work in one folder that holds `my-cluster.kubeconfig`.

## Steps

### 1. Import the namespace

```console
$ piceli import live --kubeconfig my-cluster.kubeconfig --context kind-my-cluster \
    --namespace shop --out app.py
imported 5 objects from live namespace shop: 4 typed, 0 raw, 1 existing claims; 2 untyped fields kept as overrides; 1 secret inputs to declare (listed in the module docstring)
skipped ConfigMap/kube-root-ca.crt: created by Kubernetes in every namespace
wrote app.py
{"app": "shop", "images": [{"container": "nginx", "deployment": "web", "image": "nginx:1.27-alpine@sha256:6564…2a10", "running_digest_ref": "docker.io/library/nginx@sha256:6564…2a10"}], "module_sha256": "4d85…4351", "namespace": "shop", "objects": […], "out": "app.py", "secret_inputs": [{"input": "web-token-token", "key": "token", "secret": "web-token"}], "skipped": […], "source": "live", "state": "imported"}
```

The command only reads the cluster. It writes `app.py` (refused if the file
exists, unless `--force`) and prints a JSON summary on stdout (human lines go
to stderr). Without `--out` it prints the module itself.
`--select Deployment/web` or `--select app=web` (repeatable) imports only
matching objects; `--name` sets the app name (default: the namespace).

**1b. From files.** `piceli import yaml manifests/ --out app.py` reads every
`*.yaml`, `*.yml` and `*.json` file below `manifests/` and generates the same
kind of module, without a cluster. The namespace is the one the files name (or
`--namespace`).

### 2. Read the generated module

The file starts with notes: the secrets to declare, the volume claims it
mounts, the running images and what was skipped. Then comes one function that
declares your objects ({doc}`typed_apps` explains each call):

```python
def build(ctx: ReleaseContext) -> DeploymentComposition:
    app = App("shop", labels={})

    web_settings = app.config("web-settings", {"greeting": "hello"})

    web_token = app.secret("web-token", {"token": ctx.secret("web-token-token")})

    web = app.deployment(
        "web",
        container="nginx",
        image="nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10",
        env={"GREETING": web_settings.key("greeting"), "TOKEN": web_token.key("token")},
        ports=[80],
        ready=app.probe.http("/", 80, period_seconds=2),
        volumes={"/data": ExistingClaim("web-data", name="data")},
        selector={"app": "web"},
        roll_on_change=False,
    )
    # not typed: spec.template.spec.containers[nginx].securityContext
    app.override(
        web,
        {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "nginx",
                                "securityContext": {"allowPrivilegeEscalation": False},
                            }
                        ]
                    }
                }
            }
        },
    )

    web_service = app.service(web, 8080, target_port=80)
    # not typed: metadata.labels
    app.override(web_service, {"metadata": {"labels": {"app": "web"}}})

    return app.composition(ctx)
```

What the importer did:

| Live object | In the module |
| --- | --- |
| ConfigMap, Deployment, Service, NetworkPolicy | Declared with the typed API (`app.config`, `app.deployment`, `app.service`, `app.network_policy`) |
| Secret | `app.secret(...)` with one `ctx.secret(...)` input per key. **Values are never copied**: the docstring lists an `import` generator for each key |
| PersistentVolumeClaim | `ExistingClaim(...)` where a Deployment mounts it: the release never creates, changes or deletes it |
| A Deployment that reads a ConfigMap or Secret | `roll_on_change=False`, so the adoption changes nothing (the content digest would roll the pods once); remove it to roll the pods when their configuration changes ({ref}`roll-on-change`) |
| A field the typed API does not cover (a security context, tolerations, an extra label, an env var from `resourceFieldRef`, a list order the model cannot produce) | `app.override(obj, {...})`, with one `# not typed: <field>` comment per field |
| Another kind (StatefulSet, Ingress, …) or an object the typed API cannot express | A raw manifest in `app.add(DeploymentComponent(...))`, with a comment giving the reason |
| Server-populated fields (UIDs, status, cluster IPs, `managedFields`, revision annotations) and API defaults (`dnsPolicy: ClusterFirst`, `protocol: TCP` …) | Left out |
| The `kube-root-ca.crt` ConfigMap, service-account token Secrets, objects owned by another object | Skipped (listed in the docstring and the summary) |

The module is deterministic (the same objects give the same file) and passes
`ruff check` and `ruff format --check`. Before writing it, the importer
executes it and checks that it renders back **every** imported field; if not,
it refuses with `import-roundtrip-mismatch` and writes nothing.

### 3. Turn it into a pipeline

`piceli deploy` needs a `Pipeline`: the app, the cluster it runs on, and how to
check it. The importer does not write one yet, so make four edits by hand:

1. **Add the target**: the kubeconfig file, the context and the namespace.
2. **Declare the secrets.** The notes at the top of the file list them as a
   block for `release.toml`, another way to configure a release. Here they go in
   Python: one `ImportSecretSpec` per key. The first deploy reads the value
   from the live Secret, so it never appears in the file.
3. **Take the declarations out of `build(ctx)`**: delete the `def` and `return`
   lines, remove the indentation, and replace `ctx.secret("web-token-token")`
   with `secrets.ref("web_token")`.
4. **Add the pipeline** at the end, with a check: after each deploy, `/` must
   answer `200`.

This is the complete `app.py` afterwards:

```python
"""The shop, imported from the live namespace and deployed with Piceli."""

from piceli import App, Checks, ExistingClaim, Pipeline, Secrets, Target
from piceli.k8s.release_secret_spec import ImportSecretSpec, LiveSecretKey

target = Target.kubeconfig(
    "my-cluster.kubeconfig",  # an explicit file, next to this one
    context="kind-my-cluster",
    namespace="shop",
)

# Read the value from the live Secret on the first deploy. It is not in this file.
secrets = Secrets(
    web_token=ImportSecretSpec(
        type="import", secret=LiveSecretKey(name="web-token", key="token")
    ),
)

app = App("shop", labels={})

web_settings = app.config("web-settings", {"greeting": "hello"})

web_token = app.secret("web-token", {"token": secrets.ref("web_token")})

web = app.deployment(
    "web",
    container="nginx",
    image="nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10",
    env={"GREETING": web_settings.key("greeting"), "TOKEN": web_token.key("token")},
    ports=[80],
    ready=app.probe.http("/", 80, period_seconds=2),
    volumes={"/data": ExistingClaim("web-data", name="data")},
    selector={"app": "web"},
    roll_on_change=False,
)
# not typed: spec.template.spec.containers[nginx].securityContext
app.override(
    web,
    {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "nginx",
                            "securityContext": {"allowPrivilegeEscalation": False},
                        }
                    ]
                }
            }
        }
    },
)

web_service = app.service(web, 8080, target_port=80)
# not typed: metadata.labels
app.override(web_service, {"metadata": {"labels": {"app": "web"}}})

pipeline = Pipeline(
    app,
    target,
    secrets=secrets,
    checks=Checks.http(web_service, "/", expect=200),
)
```

Now you can print the Kubernetes objects it describes. This contacts no
cluster, and secret values show as `<redacted>`:

```sh
piceli render app.py:pipeline
```

Review the file like any code change. You can rename variables, or replace an
override with a typed argument when one exists.

### 4. Plan, and adopt what is there

A plan shows what a deploy would do, and changes nothing in the cluster. The
first one is refused (exit `2`), because Piceli never touches objects it did
not make unless you say so:

```console
$ piceli deploy app.py:pipeline --plan
rejected: existing objects are not managed by this release's owner: … (resource-requires-adoption)
  blocking ConfigMap/web-settings: exists and is not managed by this release's owner -> Pipeline(adopt=["ConfigMap/web-settings"]) or Pipeline(replace=["ConfigMap/web-settings"])
  blocking Deployment/web: exists and is not managed by this release's owner -> Pipeline(adopt=["Deployment/web"]) or Pipeline(replace=["Deployment/web"])
  blocking Secret/web-token: exists and is not managed by this release's owner; retained: replace is never allowed -> Pipeline(adopt=["Secret/web-token"])
  blocking Service/web: exists and is not managed by this release's owner -> Pipeline(adopt=["Service/web"]) or Pipeline(replace=["Service/web"])
```

To **adopt** an object is to take it over in place. (`replace` deletes it and
makes it again; you do not want that here.) Name all four in the pipeline:

```python
pipeline = Pipeline(
    app,
    target,
    secrets=secrets,
    adopt=[
        "ConfigMap/web-settings",
        "Secret/web-token",
        "Deployment/web",
        "Service/web",
    ],
    checks=Checks.http(web_service, "/", expect=200),
)
```

Plan again:

```console
$ piceli deploy app.py:pipeline --plan
deploy plan for app.py:pipeline (until checks):
  plan     release shop-f191a2ce97d3 (create): adopt ConfigMap/web-settings, adopt Secret/web-token,
           adopt Deployment/web, adopt Service/web
  apply    apply
  checks   1 check(s)
combined hash: 8ebaa2b2…7668
approve with:
  piceli deploy app.py:pipeline --approve 8ebaa2b2…7668
```

The volume claim is not in the plan: it is an `ExistingClaim`, so Piceli mounts
it and never changes it.

This plan names the objects, not their fields. To see the fields, run
`piceli release plan --spec app.py:pipeline`; it does not change the cluster
either. It lists fields that adoption removes, such as
`progressDeadlineSeconds: 600`. Those are defaults that Kubernetes filled in,
and it fills them in again with the same values. A line that starts with `~` is
a real change: a changed `image`, for example, replaces the pods.

### 5. Approve

Look at the pods first, so you can compare:

```console
$ kubectl --kubeconfig my-cluster.kubeconfig --context kind-my-cluster -n shop get pods
NAME                  READY   STATUS    RESTARTS   AGE
web-944679f9c-vtbql   1/1     Running   0          6s
```

Then approve the plan with its full hash:

```console
$ piceli deploy app.py:pipeline --approve 8ebaa2b2…7668
…
[plan] release shop-f191a2ce97d3 (reapply): 4 adopt
[plan] done
[apply] shop-f191a2ce97d3: applying
[apply] shop-f191a2ce97d3: applying 1/4: ConfigMap/web-settings
[apply] done
[checks] shop-f191a2ce97d3: passed
[checks] done
deploy ready: release shop-f191a2ce97d3
```

It is still the same pod, with no restart:

```console
$ kubectl --kubeconfig my-cluster.kubeconfig --context kind-my-cluster -n shop get pods
NAME                  READY   STATUS    RESTARTS   AGE
web-944679f9c-vtbql   1/1     Running   0          12s
```

The Service keeps its cluster IP address and the Secret keeps its value. The
Deployment's `metadata.generation` does go up by one, because Piceli takes over
its fields; that does not touch the pods.

You can now delete the `adopt=[…]` lines: they were for this first deploy. A new
plan says `no changes`, with or without them.

Piceli keeps its history, and its copy of the secret values, in `.piceli-deploy`
next to `app.py`. A rollback needs it, so do not delete it, and do not commit it
to Git. To share it with other machines, see {doc}`state`.

### 6. Deploy from now on

Delete the `kubectl` scripts. To change the app, edit `app.py`, plan and
approve. For example, add `replicas=2,` to `app.deployment(...)` to run two
pods:

```console
$ piceli deploy app.py:pipeline --plan
deploy plan for app.py:pipeline (until checks):
  plan     release shop-831071a5010c (create): apply Deployment/web
  apply    apply
  checks   1 check(s)
combined hash: ef4435f8…608d
approve with:
  piceli deploy app.py:pipeline --approve ef4435f8…608d

$ piceli deploy app.py:pipeline --approve ef4435f8…608d
…
[plan] release shop-831071a5010c (reapply): 1 apply, 3 no-op
…
deploy ready: release shop-831071a5010c
```

Only the Deployment changes, and the first pod keeps running beside the new one.

One line to remove when you are ready: `roll_on_change=False`. While it is there,
a new `greeting` reaches the ConfigMap but not the running pods. Without it,
Piceli replaces the pods whenever their configuration changes, and once when
you remove the line ({ref}`roll-on-change`).

### 7. Go back

`piceli release` works on what `piceli deploy` made. To return to the release
before this one:

```console
$ piceli release rollback previous --spec app.py:pipeline
release shop-f191a2ce97d3 (reapply, rollback): 1 apply, 3 no-op
    apply Deployment/web
            ~ /spec/replicas: 2 -> 1
  checks after readiness: http-service-web
plan hash: a726941d…1722 (valid until 2026-12-24T04:37:49.081529+00:00)
approve with: piceli release rollback previous --spec app.py:pipeline --approve a726941d…1722

$ piceli release rollback previous --spec app.py:pipeline --approve a726941d…1722
  applying 1/4: ConfigMap/web-settings
  checking release post-deploy checks
  check http-service-web: passed GET / returned 200
rollback shop-f191a2ce97d3: ready
```

The first command exits `3`, which means "waiting for your approval". A rollback
does not edit `app.py`: undo the change there too, or the next deploy brings it
back.

- `piceli status app.py:pipeline` says whether the app is up.
- `piceli release status --spec app.py:pipeline` lists the releases.
- `piceli release stop --spec app.py:pipeline` gives up on a deploy that was
  interrupted; `piceli deploy app.py:pipeline --resume` continues it.

See {doc}`release_cli` for the rest.

## If an image has only a tag

A tag such as `nginx:1.27-alpine` can point to a different image tomorrow, so a
`Pipeline` refuses it:

```console
$ piceli deploy app.py:pipeline --plan
rejected: Deployment/web container 'nginx' uses 'nginx:1.27-alpine', which is not pinned by digest; use repository@sha256:… or a build handle (pipeline-image-not-pinned)
```

Use the digest that runs now. `piceli import live` wrote it in the notes at the
top of the module, under "Running images":

```python
    image="docker.io/library/nginx@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10",
```

The new pods run the same image, but its name in the Deployment changes, and
Kubernetes replaces the pods for that. So here the adoption in step 5 **does
replace the pods, once**, as a normal rolling update. Choose a quiet moment. The
plan of `piceli deploy` says only `adopt Deployment/web`;
`piceli release plan --spec app.py:pipeline` shows the new image:

```text
    adopt Deployment/web  […]
            ~ /spec/template/spec/containers/0/image:
                "nginx:1.27-alpine"
             -> "docker.io/library/nginx@sha256:65645c7bb6a0…2f2a10"
```

## If it fails

`piceli import` exits `2` and prints `{"state": "rejected", "reason":
"<code>"}` on stdout and the detail on stderr. `piceli explain <code>`
prints the same entry as {doc}`reference/errors`.

| Code | Cause | Fix |
| --- | --- | --- |
| `import-target-invalid` | The kubeconfig, context or namespace cannot be used (missing file, unknown context, exec credentials, non-https server, missing namespace). | Pass an explicit kubeconfig file and context with static credentials, and an existing namespace. |
| `import-discovery-failed` | Listing a kind failed (`rbac-denied`, `api-unavailable` …). | Grant `list` on the kinds above; retry when the API is reachable. |
| `import-select-invalid` | A `--select` is neither `Kind/name` nor `label=value`. | Fix it; kinds are case-sensitive (`Deployment/web`). |
| `import-nothing-selected` | No importable object, or none matches `--select`. | Check the namespace, directory and selectors. |
| `import-name-invalid` | `--name` (or the namespace) is not a DNS label. | Pass `--name` with lowercase letters, digits and `-`. |
| `import-manifests-invalid` | A file is not YAML/JSON, a document lacks `apiVersion`/`kind`/`metadata.name`, an object is declared twice, or the files name several namespaces. | Fix the file named on stderr, or pass `--namespace`. |
| `import-output-refused` | `--out` exists, or its directory does not. | Add `--force`, or choose another path. |
| `import-roundtrip-mismatch` | The generated module does not render back every imported field (a bug). Nothing was written. | Report it; import the other objects with `--select`. |

What can stop `piceli deploy` after the import is in
[Deploy: If it fails](deploy.md#if-it-fails).

## `piceli import live` contract

```text
piceli import live --kubeconfig FILE --context NAME --namespace NS
    [--select Kind/name|label=value ...] [--name APP] [--out FILE [--force]] [--json]
    [--transport https|loopback-http]
```

| | |
| --- | --- |
| Reads | The kubeconfig file named by `--kubeconfig`, and the namespace: ConfigMaps, Secrets, Services, PersistentVolumeClaims, Deployments, NetworkPolicies, and Pods (only for their running image digests). Secret values are replaced before generation and never written. |
| Writes | Only `--out` (atomically; refused if it exists without `--force`). Never writes to the cluster. |
| stdout | With `--out`: one JSON summary. Without: the module source, or with `--json` one JSON object that also holds `module`. |
| Summary fields | Schema: `docs/schemas/piceli-import-summary-v1.schema.json`. `state` (`imported`), `app`, `namespace`, `source` (`live`/`yaml`), `out`, `module_sha256`, `objects` (`kind`, `name`, `as`: `typed`/`raw`/`existing-claim`, `untyped_fields`, `reason`), `secret_inputs` (`input`, `secret`, `key`), `skipped` (`kind`, `name`, `reason`), `images` (`deployment`, `container`, `image`, `running_digest_ref`). |
| Approval | None. |
| Retry | Always safe; the output is deterministic for the same objects. |
| Exit codes | `0` imported, `2` rejected. |
| `--transport loopback-http` | Only for a local test API server ({doc}`testing`). |

## `piceli import yaml` contract

```text
piceli import yaml DIR [--namespace NS] [--select ...] [--name APP] [--out FILE [--force]] [--json]
```

Reads `*.yaml`, `*.yml` and `*.json` below `DIR` (recursively, in path order;
`kind: List` documents are expanded; cluster-scoped objects are skipped).
Never contacts a cluster. Output, approval, retry and exit codes are the same
as `import live`; the summary has no running digests.

## The override escape hatch

`app.override(obj, patch)` is part of the typed API ({doc}`typed_apps`), not
only of imported modules. It merges `patch` into the rendered manifest:
mappings merge key by key and `None` removes a key; lists of objects with a
unique `name` (containers, env, volumes, ports) merge item by item on `name`
and new names are appended; any other value replaces the rendered one. It
cannot change an object's identity or a Secret's data.
