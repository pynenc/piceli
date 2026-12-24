# Operations Lens

```{admonition} Maturity: preview
:class: note

The operations lens is under active development. Its commands may change
between minor releases. See the {doc}`roadmap` for every feature's status.
```

The operations lens answers three questions about a deployment:

- *What does this release declare?*
- *What is actually running in the cluster?*
- *How do I reach a service safely from my machine?*

It works from a {doc}`deployment session archive <deployment_planning>` and an
explicitly selected kubeconfig. It is available as a Python API and as JSON CLI
commands. For a web page instead, use {doc}`ui`.

## Where it runs

The lens runs **on the operator's own machine**, not inside the cluster.

- It uses the kubeconfig and context you pass explicitly and never falls back to
  ambient credentials. `--context` is **required** on every command that takes
  `--kubeconfig`: the file's `current-context` is never used, neither by the
  lens nor by the `kubectl` processes it starts (they always get `--context`).
- The kubeconfig goes through the same checks as `piceli release`: proxies,
  `insecure-skip-tls-verify`, non-https servers and legacy `auth-provider`
  users are refused (`target-refused`, `auth-provider-refused`). A context
  whose user runs an exec credential plugin (GKE, EKS, AKS, OIDC) needs
  `--allow-exec`, optionally with `--exec-sha256 sha256:…`; see
  {doc}`managed_clusters`. For commands that run `kubectl` (`forward-run`,
  `logs-run`, `forwards apply`) the plugin is resolved
  and pinned first, but `kubectl` runs it with your environment.
- Refusals print `{"state": "rejected", "reason": …}` and exit `2`.
- Port forwards are `kubectl port-forward` processes it starts and supervises
  itself. They bind to loopback, and it never adopts or kills processes it did
  not start.
- Cluster credentials never leave your machine, and workloads in the cluster
  cannot reach the lens.

## Reconcile a session with the cluster

```bash
piceli observe status \
  --archive ./session.archive.json \
  --kubeconfig ./my-cluster.kubeconfig --context my-cluster
```

The JSON report classifies every object:

| Classification | Meaning |
| --- | --- |
| Declared | Part of the session archive and present in the cluster. |
| Missing | Declared by the archive but not found in the cluster. |
| Undeclared | Present in the namespace but not part of the archive. This is information only; Piceli never adopts or deletes such objects automatically. |
| Unknown | Could not be inspected (for example a transient API error). Never treated as absent. |

## Logs

```bash
# Print the exact kubectl argv without running it
piceli observe logs-command --namespace my-app --target deployment/api --tail 200 \
  --kubeconfig ./my-cluster.kubeconfig --context my-cluster

# Run it in the foreground
piceli observe logs-run --namespace my-app --target deployment/api --tail 200 \
  --kubeconfig ./my-cluster.kubeconfig --context my-cluster
```

## Saved port forwards

Forward preferences are stored per local user as non-secret JSON with owner-only
permissions (default `~/.config/piceli/observe.json`, or `--preferences PATH`).

```bash
piceli observe forward-save --user "$USER" --name api \
  --namespace my-app --target service/api \
  --local-port 18080 --remote-port 8080 \
  --kubeconfig ./my-cluster.kubeconfig --context my-cluster

piceli observe forward-list --user "$USER"
piceli observe forward-run  --user "$USER" --name api \
  --kubeconfig ./my-cluster.kubeconfig --context my-cluster
```

`--kubeconfig` and `--context` on `forward-save` are optional and record which
cluster the forward is for: Piceli stores the context name and a digest of the
context's API server URL (never the kubeconfig path), and `forward-list` shows
them. Nothing starts a saved forward by itself: you run it with `forward-run`.

## Access profiles and connection health

A running `kubectl port-forward` process is not proof that its connection
works: when the upstream pod goes away, the process can stay alive while it
resets every connection. The supervisor therefore probes each forward it owns
and restarts one whose probe keeps failing.

An access profile is a TOML file that lists forwards (*shortcuts*). Each one may
add a health probe and a restart policy:

```toml
[[shortcuts]]
id = "api"
label = "HTTP API"
target = "service/api"
namespace = "my-app"        # optional; otherwise --namespace
local_port = 18080
remote_port = 8000
required = true             # false: skip it when the local port is taken

  [shortcuts.health]
  type = "http"             # "tcp" (default) or "http"
  path = "/healthz"
  expect_status = [200, 399]
  interval = 5.0            # seconds between probes
  timeout = 2.0
  failure_threshold = 3     # consecutive failures before a restart
  startup_grace = 3.0       # failures right after a (re)start don't count

  [shortcuts.restart]
  backoff_initial = 1.0     # doubles per consecutive restart ...
  backoff_max = 30.0        # ... up to this cap
  max_restarts = 10         # then the forward is marked failed
```

- A `tcp` probe connects to the loopback port and watches the connection for a
  moment (`settle`, 0.3 s by default). A forward whose upstream is gone accepts
  the connection and then closes or resets it, which counts as a failure.
- An `http` probe sends `GET path` and expects a status within `expect_status`.
  The older `health_path = "/x"` key still works: it is an HTTP probe that
  accepts any status below 500. Use either `health_path` or `[shortcuts.health]`,
  not both.
- `max_restarts` counts consecutive restarts without a healthy probe in between.
  After that the forward stays stopped with state `failed` until you start it
  again.
- Probes only contact `127.0.0.1`. They never send credentials.

Start and supervise every declared forward in the foreground:

```bash
piceli observe forwards apply --profile ./access.toml \
  --kubeconfig ./my-cluster.kubeconfig --context my-cluster --namespace my-app
```

Before it starts anything, `apply` runs a port-conflict preflight. If another
process already serves a required shortcut's local port, it prints
`{"state": "rejected", "reason": "forward-port-conflict", "message": "…",
"ok": false, "preflight": {…}}` on stdout and exits with code 2 without
starting any forward (before 0.4.0 this object went to stderr, without
`state`/`reason`). An optional
shortcut (`required = false`) on an occupied port is listed as `external` and
skipped. While running, it prints one JSON line per status change and stops
every forward it owns on Ctrl-C, `SIGTERM` or `SIGHUP`. Use `--only ID`
(repeatable) to supervise a subset.

A complete example lives in
[`examples/access-profile.toml`](https://github.com/pynenc/piceli/blob/main/examples/access-profile.toml).

To check the declared endpoints once and print JSON, run
`piceli observe forwards status --profile ./access.toml`. It probes loopback
only and exits with code 1 if a required forward is unhealthy
(`"state": "failed"`, `"reason": "forward-unhealthy"`; otherwise
`"state": "healthy"`).

Every `observe` command prints machine JSON on stdout and human
text on stderr. A rejection prints `{"state": "rejected", "reason": "<code>",
"message": "…"}` on stdout and exits 2, for example `invalid-session-archive`,
`invalid-access-profile`, `unknown-shortcut`, `no-saved-forwards`, `unknown-forward`, `invalid-log-request` or
`kubeconfig-rejected` (`piceli explain <code>` for each). Before 0.4.0 some
of these were usage errors or tracebacks.

Each forward's status line has these fields:

| Field | Meaning |
| --- | --- |
| `state` | Process state: `starting`, `running`, `degraded`, `backoff`, `failed` or `stopped` |
| `health` | Connection health: `healthy`, `unhealthy`, `starting`, `restarting`, `conflict`, `failed` or `stopped` |
| `restarts` | Restarts since the forward was added |
| `consecutive_failures` | Probe failures since the last healthy probe |
| `last_error`, `last_probe_at` | Last failure reason and last probe time (UTC) |
| `probe` | The effective probe settings |
| `owner` | On a `conflict`: the process holding the port (`pid`, `command`, `parent`), or `null` |

A local port that another process already serves is reported as `conflict`,
with the owning process in `owner` and in the error text. The supervisor never
kills that process and never spawns a forward on the port. A conflict is final
(state `failed`) until the forward is started again explicitly: the supervisor
does not wait for the port to free up and then silently take it back, so two
Piceli processes never trade a declared port behind your back.
