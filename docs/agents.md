# Using Piceli from an agent

How a coding agent or CI bot drives Piceli safely. This page covers the core:
describe an app, plan, get approval, apply, check, resume and roll back. It is
meant to be read once, in full.

```{admonition} Maturity: preview
:class: note

Options and JSON fields may still change in a minor release, always with a
{doc}`changelog` entry.
```

| Need | Where |
| --- | --- |
| One command's options, side effects and approval rule | `piceli help-json COMMAND`, for example `piceli help-json deploy` |
| What an error code means and what to do | `piceli explain CODE --json` |
| Builds, GitOps, machines, trains, client charts, the web UI | {doc}`agents_extras` |
| A ready skill with scripts | [`skills/piceli`](https://github.com/pynenc/piceli/tree/main/skills/piceli) |

## Rules

1. **Plan, show, wait, apply.** Never approve on the owner's behalf. An approval
   is the exact hash the plan printed, given by the owner after seeing that plan.
2. **Never widen what you may do.** Do not add `--auto-approve`, `--skip-checks`,
   `--adopt`, `--replace`, `--rotate` or an `--include-*` flag, and do not write
   `adopt=`, `replace=` or `auto_approve=` into the owner's code, unless the
   owner asked for exactly that.
3. **Never choose the cluster.** Piceli uses only the kubeconfig file and context
   it is given, never `~/.kube/config`, `KUBECONFIG` or the current context. Ask
   which context, environment (`--env`) or profile to use.
4. **Never read or print a secret value.**
5. **Never delete Piceli's own records:** `piceli-lock-*` Leases,
   `piceli-state-*` Secrets, the release `state_dir`.

## Output and exit codes

**stdout** has one JSON object per command (JSON lines while streaming; `render`
prints YAML). **stderr** has text for people: the summary and the hash to approve.

| Exit code | Meaning | What to do |
| --- | --- | --- |
| `0` | Success | Continue. |
| `1` | It ran but did not succeed (not ready, failed check) | Read the JSON; do not retry blindly. |
| `2` | Rejected before any change | Run `piceli explain <reason> --json` and follow its `fix`. |
| `3` | Approval required, nothing ran | Show the plan to the owner and wait. |

A refusal is `{"state": "rejected", "reason": "<code>", "message": "..."}`.
`reason` is stable; `message` is for people and may change. When the owner's
Python module raises, that is a refusal too: report it (`PICELI_DEBUG=1` adds the
traceback on stderr).

## Deploy

```sh
piceli render app.py:pipeline                               # manifests, no cluster
piceli deploy app.py:pipeline --plan --json                 # 1. plan
piceli deploy app.py:pipeline --approve <combined_hash> --json   # 3. after the yes
piceli status app.py:pipeline --json                        # 4. is it up, where
```

1. **Plan.** The last JSON line has `combined_hash` and every stage's plan.
2. **Show the owner** the summary from stderr: each `create`, `adopt`, `replace`,
   `apply`, `delete` and `drift` line with its changed fields, the images built or
   mirrored, and the checks. Point out `"cluster_scoped": true` (it affects the
   whole cluster) and every entry of `claim_changes` (data moves or grows).
3. **After the owner approves that hash, apply it** with the exact command `--plan`
   printed: it repeats `--env` and `--ref`. One environment's hash never approves
   another.
4. **Report.** Exit `0`: ready and checks passed. Exit `1`: name `reason`, and
   `checks.rollback` if a rollback ran.

If the images are not built yet, the plan shows a preview
(`stages.plan.preview`, `approvable: false`). Approve the `combined_hash`, never
the `preview_hash`.

| Refusal | Do |
| --- | --- |
| `pipeline-plan-changed`, `pipeline-preview-changed` | Something changed since the plan. Plan and ask again. |
| `blocking` objects in the plan | Another tool owns them. Report each `suggest`; the owner chooses to adopt or replace. |
| `pipeline-locked`, `release-locked` | Another deployer is running. Wait and retry. |
| `state-lock-lost` | Another runner took over. Run `piceli state show`, report it. |
| `deploy-ref-model-differs` | The module differs from the commit. Report it; never commit or stash the owner's changes. |
| `claim-migration-required`, `claim-shrink-refused`, `immutable-field-changed` | Report the code and what it suggests. Never change sizes or names, or replace, on your own. |

- **A commit instead of the working tree:** `--ref SOURCE=REV` with `--plan`.
- **Plan here, apply elsewhere:** `--plan --out FILE`, then
  `piceli deploy --apply FILE --approve <hash>` ({doc}`state`, {doc}`ci`).
- **A policy in the owner's code** (`auto_approve=ApprovalPolicy(...)`):
  `--approve-if-policy` runs a plan only when all of it is inside the policy;
  otherwise exit `3` with `approval-policy-exceeded`. Show the owner
  `policy.violations`. Never split a change to fit.

## Apply manifests

For YAML or `helm template` output, with no Python ({doc}`apply`):

```sh
piceli apply shop.yaml --name shop --namespace shop --kubeconfig F --context C --plan
piceli apply shop.yaml --name shop --namespace shop --kubeconfig F --context C --approve <hash>
```

Show the plan and wait, as above. Render a chart to a file once and use that file for
both steps. `--skip-hooks`, `--adopt`, `--replace`, `--update-secret` and `--prune` are the
owner's choice: report the refusal and ask. Never work around `owned-by-gitops`.

**If the owner gave you the `piceli mcp` tools, use those instead** ({doc}`mcp`): `plan`, give
the owner the `request_file` to sign with `piceli approve`, then `apply`. Never run `piceli
approve`, never ask for the owner's key or passphrase, and never look for another way to
apply that plan.

## Roll back and operate a release

`piceli release` works on what `piceli deploy` deployed: pass
`--spec app.py:pipeline` (for `piceli apply`, `.piceli/<name>/apply.json`; or a `release.toml`, whose cycle is `release plan`, then
`release apply --approve <hash>`).

```sh
piceli release status --spec app.py:pipeline             # local records only
piceli release rollback previous --spec app.py:pipeline  # prints a plan hash, exit 3
piceli release rollback previous --spec app.py:pipeline --approve <hash>
```

A rollback restores what the release declares. It never restores data.

## When something fails or stops

1. Run `piceli explain <reason> --json`: `cause`, `fix`, `retry_safe`. Re-run once
   only if `retry_safe` is `true`.
2. `apply-crashloop`, `pipeline-apply-crashloop`: the new pods cannot start. Report
   `diagnosis.workloads[].causes[]`. Do not retry unchanged.
3. `prerollout-*`: a check with the new image failed before anything changed.
   Report `stages.prerollout.output.checks[]`; never remove the check.
4. `access-port-conflict`: report who holds the port. Never stop another process;
   `piceli access stop --stale` only with the owner's go-ahead.

**Interrupted?** Resume, do not plan again: `piceli deploy app.py:pipeline --resume`,
or `piceli release resume --spec release.toml`. A write that reached the cluster is
not repeated. An interrupted `rollback` or re-apply cannot be resumed
(`not-resumable`): run the same command again, with a new approval.

**What did a run do?** Read `<state_dir>/runs/<id>/summary.json`; `piceli runs
app.py:pipeline --json` lists them, `piceli watch app.py:pipeline --json` follows one.

## Commands an agent may run without asking

None of these changes a cluster. Some write local files.

- `piceli render`, also `--env A --diff-env B` for the difference between two
  environments.
- `piceli deploy … --plan`, `piceli release plan`, `piceli release preview`,
  `piceli release diff`, `piceli release status`, `piceli release orphans --spec …`
  without `--prune`, `piceli release secret show` without `--reveal`.
- `piceli apply … --plan`.
- `piceli status`, `piceli runs`, `piceli watch`, `piceli state show`,
  `piceli state pull`, `piceli state export` without `--include-secrets`.
- `piceli import live`, `piceli import yaml`, `piceli codegen crd`: write one typed
  module; secret values are never read into it.
- `piceli profiles`, `piceli explain`, `piceli help-json`, `piceli --version`.

## Commands that need the owner's approval

| Command | Changes | Approve with |
| --- | --- | --- |
| `piceli deploy` | Builds, pushes images, the cluster | The combined hash from `--plan` |
| `piceli apply`, `piceli release apply`, `piceli release rollback` | The cluster | The plan hash each prints |
| `piceli approve` | Signs a request: this is the approval itself | The owner runs it, never you |
| `piceli mcp` | Starts the server of the `piceli mcp` tools | The owner starts it |
| `piceli release resume`, `piceli deploy … --resume` | The cluster (an approved run) | The owner's go-ahead |
| `piceli release orphans` with `--prune` | Deletes leftover objects | The plan hash it prints, after the owner read the list |
| `piceli release stop`, `piceli release retention` | Local release records | The owner's go-ahead |
| `piceli release check` | Runs the declared checks (pod execs, Python) | The owner's go-ahead for a spec you did not write |
| `piceli state import` | Replaces the release's state | The digest it prints |
| `piceli access`, `piceli access stop --stale` | Starts or stops local port forwards | The owner's go-ahead |
| `piceli login`, `piceli logout` | Stored cluster profiles | The owner runs or asks for it |

## Secrets and cluster access

- Do not open the secret store in `state_dir` or run `kubectl get secret -o yaml`.
  Plans, receipts and errors never contain values, so they are safe to share.
- The owner configures external sources (SOPS, Vault, AWS). Never read, create or
  copy their credentials. On `secret-source-*`, report the code.
- Exec credential plugins run a program with the owner's cloud login. Never add
  `allow_exec`, `exec_sha256` or `--allow-exec`. On `exec-auth-not-allowed` or
  `exec-pin-mismatch`, report and wait. `exec-plugin-failed` usually means the
  owner must log in again.
- `profile-not-found`: the owner runs `piceli login`. Never create a profile for a
  kubeconfig you found, and never switch to a more privileged context.
