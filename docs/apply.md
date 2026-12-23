# Approve any manifests

`piceli apply` takes plain Kubernetes manifests, shows what they would change in
your cluster, and applies exactly the plan you approve. It needs no Python: the
manifests can come from Helm, from Kustomize or from an editor.

```{admonition} Maturity: preview
:class: note

New in 0.122.0. Options and JSON fields may still change, always with a
{doc}`changelog` entry.
```

## The three steps

```bash
helm template shop ./chart > shop.yaml                       # 1. any manifests

piceli apply shop.yaml --name shop --namespace shop \
  --kubeconfig cluster.kubeconfig --context kind-shop --plan           # 2. look

piceli apply shop.yaml --name shop --namespace shop \
  --kubeconfig cluster.kubeconfig --context kind-shop --approve <hash> # 3. apply
```

The input is a file, a folder (every `.yaml`, `.yml` and `.json` below it, except
hidden files and folders) or `-` for standard input. Values are read as `kubectl` reads
them. `--name` says which objects belong together from one run to the
next. The namespace must exist.

`--approve` **reads the input again**. If it no longer says what you approved, nothing
runs and the message names the fields. If an object in the cluster changed in between,
nothing runs and the message names the object. Without `--plan` or `--approve`, the plan is shown and you confirm it at the
prompt.

Running it again with the same input changes nothing.

## What stops a plan

Piceli refuses, before any change, what it cannot do safely. Each refusal says what
to do; `piceli explain <code>` says more.

| In the input or the cluster | What happens | Your options |
| --- | --- | --- |
| Helm hooks that run at install or upgrade | Refused: Piceli does not run hooks, and the app may need them | `--skip-hooks` leaves them out; the plan lists them |
| Helm hooks for tests, deletes or rollbacks | Left out and listed; not part of the hash | |
| An object Argo CD or Flux manages | Refused, with no override: they would undo the change | Change it where that tool reads it |
| An object Helm manages | Refused | `--adopt Kind/name` takes it over without recreating it. A later `helm upgrade` would overwrite your change |
| An object nobody manages | Refused | `--adopt Kind/name`, or `--replace Kind/name` to recreate it |
| A Secret whose values changed | Refused | `--update-secret NAME` writes the new values |
| An object in another namespace | Refused: one run covers one namespace | A run of its own |
| A Namespace, custom resource definition or PersistentVolume | Refused: they belong to the whole cluster | Create them first with `kubectl` |
| Nothing at all | Refused: the command that made the input probably failed | |

The flags belong to the plan, so give them with `--plan`. `--approve` takes the hash
and no planning flag.

A custom resource that belongs to the whole cluster needs the annotation
`piceli.io/namespace: <namespace>`, which says which release manages it.

## What left the input

An object that you take out of the input stays in the cluster, and the plan lists it.
`--prune` deletes it: one line per object, inside the hash you approve. Only objects of
this `--name` can be deleted, and never a volume claim, a Secret, an object marked
`helm.sh/resource-policy: keep` or one that Argo CD, Flux or Helm manages by now.

## Secrets

Charts print passwords in plain text. Piceli takes them out of the manifests as soon as
it reads them: the values of every Secret, any field whose name says it holds one, such
as an environment variable called `DB_PASSWORD` or `API_KEY`, and any URL with a password
in it. Plans, errors and records show names only. A password under a name that says
nothing, such as `GREETING`, is shown like any other value. The values are kept in the state folder.

Some charts invent a new password every time they are rendered. Then the approved input
never matches the next one. Render once to a file, as above, and use that file for both
steps.

## Where the history lives

Piceli remembers what it applied, to resume an interrupted run and to roll back.

- **On this machine** (the default): `.piceli/<name>/`, or `--state-dir`. It holds Secret
  values, so it is readable by you only and ignored by Git.
- **In the cluster**: `--state cluster`, for CI and teams. Pass it on every run. See
  {doc}`state`.

If the cluster already holds the history of a name, a local run is refused.

## Resume, roll back, look

The state folder has a file that the {doc}`release commands <release_cli>` accept:

```bash
piceli release status   --spec .piceli/shop/apply.json
piceli release resume   --spec .piceli/shop/apply.json            # after an interruption
piceli release rollback previous --spec .piceli/shop/apply.json   # prints a hash to approve
```

A rollback never puts old values back into a Secret: the plan says which Secrets keep
the values they have now, and the rest rolls back. To restore old values, apply the older
manifests with `--update-secret`.

## Limits

- Hooks are not run, and one run covers one namespace.
- Piceli does not call Helm. Render the chart first.
- An image named by tag can change without the manifest changing. Name images by digest
  when that matters.
