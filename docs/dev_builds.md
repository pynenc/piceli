# Development builds

Run your build and test commands, or a coding agent's, on the cluster's
builder node instead of your laptop: for a commit, with a warm cache shared
by every run, from one command whose result an agent can read (0.18.0).

```sh
piceli dev run --cluster infra.py:my_cluster -- cargo test -p api --lib
```

Piceli packs your working tree (or a commit, `--ref`) on your machine, uploads it into a fresh pod on
the builder, runs the command there and streams its output back. The pod
builds in a **lineage** of the shared cache: a second run of a sibling
branch recompiles only what changed.

## Declare it

Development builds belong to a cluster declaration. The owner declares the
builder node, the image (Piceli's builder image has cargo, rustup targets,
cargo-zigbuild, zig and node) and the profiles runs may use:

```python
from piceli.infra import Cluster, Controller, DevBuilds, DevProfile, Node

my_cluster = Cluster(
    "my-cluster",
    api="https://10.0.0.1:6443",
    credentials="my-cluster",
    nodes=[Node("builder-1", arch="amd64", roles=["builder", "controller"])],
    controller=Controller(on="builder-1"),
    dev=DevBuilds(
        node="builder-1",
        image="ghcr.io/pynenc/piceli-builder@sha256:<digest>",
        run_cpu="6",
        run_memory="12Gi",
        cache_size="300Gi",
        profiles=[
            DevProfile("rust", tools=["cargo"], prefetch="cargo"),
            DevProfile(
                "cross", tools=["cargo", "cargo-zigbuild", "zig"], prefetch="cargo"
            ),
            DevProfile(
                "node",
                tools=["node", "npm"],
                toolchain=["node", "--version"],
                cpu="2",
                memory="2Gi",
            ),
        ],
    ),
)
```

`piceli cluster init infra.py:my_cluster` plans what it installs, and
applies it with `--approve <plan_hash>`:

- the namespace `piceli-dev` (Pod Security `restricted`);
- the cache claim `piceli-dev-cache` (`cache_size`, the cluster's storage
  class; 0.92.0: a size its class cannot resize replaces the claim, see
  {doc}`cluster_init`);
- the NetworkPolicy `piceli-dev-runs`: no ingress; egress to DNS and, with
  `network="fetch"` (default), to public addresses on ports 80 and 443
  (crates, toolchains), never to private, link-local or cluster addresses,
  so never to the API server or another workload;
- the ConfigMap `piceli-dev-config` (the declaration);
- with a controller, the Role that lets it manage runs in `piceli-dev`.

The owner's approval of that plan is the approval of every run inside it:
runs need no hash of their own.

Runs use the installed config, not the declaration. 0.90.0: when the two
differ, `piceli dev run` prints one line naming the fields, for example
`piceli: the installed development config differs from the declared one
(cache_size: 80Gi -> 110Gi); piceli cluster init applies it`.

`DevBuilds` settings: `node` (a declared node), `image` (pinned by digest),
`profiles` (the first is the default), `slots` (`"auto"` or a number),
`run_cpu` (request; no CPU limit, so an idle builder lends its cores),
`run_memory` (request and limit), `run_storage` (the run's scratch),
`cache_size`, `cache_budget` (0.35.0: the share of `cache_size` the cache
may hold, default `0.8`; see "The shared cache"), `cache_free_share`
(0.90.0: the cache may also grow by at most this share of its disk's free
space, default `0.5`, `0` turns it off), `timeout` (a command's
deadline, default `1h`), `network` (`"fetch"` or `"none"`).

`DevProfile` settings: `name`, `image` (default the `DevBuilds` image),
`tools` (checked before the command runs: `dev-tool-missing`), `env`,
`prefetch="cargo"` (`cargo fetch --locked` first, so `--offline` commands
find their crates), `toolchain` (the command whose output keys the cache,
default `rustc --version`), `cpu`, `memory`, `timeout`, `toolchains`
(node, wasm-bindgen and binaryen pins; see below).

## Build hosts

Since 0.20.0 runs may also execute outside the cluster, on hosts the
declaration names: a laptop or a Mac mini running Linux containers, a Linux
server, this machine itself. `hosts` lists them in order of preference;
with `node=`, the in-cluster builder is the first one unless you place
`BuildHost.cluster(...)` yourself, and `node=None` means no in-cluster runs
at all:

```python
from piceli.infra import BuildHost, DevBuilds, DevProfile

dev = DevBuilds(
    node="builder-1",  # or None: no in-cluster runs
    image="ghcr.io/pynenc/piceli-builder@sha256:<digest>",
    hosts=[
        BuildHost.docker("laptop", slots=2, memory="7Gi"),
        BuildHost.docker("mini", context="ssh://me@mini.example.ts.net", slots=3),
        BuildHost.cluster("builder-1"),  # the in-cluster builder, last
        BuildHost.native("macos"),  # macOS-only builds, no container
    ],
    profiles=[DevProfile("rust", tools=["cargo"], prefetch="cargo")],
)
```

| Kind | Where the run executes | Needs |
| --- | --- | --- |
| `docker` | A Linux container of the profile's image, through a Docker-compatible CLI: Docker Desktop, OrbStack, colima or Podman on a Mac, Docker or Podman on Linux; locally, or over the CLI's own `ssh://` transport (`context=`) or a CLI context name | The engine on the host; nothing else is installed there. The cache is a named volume (`piceli-dev-cache`), given to the run user (uid 65532) before every run |
| `native` | This machine itself, the wrapper as a process (no container) | Python 3 and the tools; its lineages and queue live in `state_dir` (default `~/.cache/piceli/dev/NAME`); it keeps the user's own `CARGO_HOME` and rustup (crates already downloaded, `--offline` works). For builds that only work on the host's OS (macOS), and the fastest test runs |
| `cluster` | A Job on `DevBuilds.node`, as before | `piceli cluster init` |

`piceli dev run` asks the hosts in order and takes the first one that is up
and has a free slot (a docker host whose engine does not answer, or a
cordoned builder node, is skipped); when the chosen host turns out
unavailable at start, it tries the next one. `--host NAME` (or
`PICELI_DEV_HOST`) pins one. `--platform linux/amd64` runs another platform
on a docker host, emulated by its engine (QEMU or Rosetta: several times
slower than native; for Rust prefer a native run that cross-compiles with
`cargo zigbuild`). `piceli dev hosts` shows each host: up or down and why,
its platforms, busy slots and waiting runs, and (0.103.0) its hold, if
someone holds it (see [hold a build host](#the-queue)). (0.104.0) A host
declared with `machine="shop-1"` says which machine it lives on; hosts that
name the same machine are held together. (0.105.0) A docker host that also
declares `ssh=` says how it is reached from each machine
({ref}`one host, two transports <one-host-two-transports>`).

(one-host-two-transports)=
### One host, two transports (0.105.0)

A docker host's engine is reached through its local socket from the machine
it runs on, and over SSH from every other machine. Declare both once:

```python
BuildHost.docker(
    "shop-docker",
    context="unix:///var/run/docker.sock",  # on the machine itself
    machine="shop-1",
    ssh="ssh://builder@shop-1.example.org",  # from any other machine
)
```

The client compares `machine` with this machine's short host name
(`PICELI_MACHINE` overrides it, for a container or a name that differs).
On `shop-1` the container CLI runs with the `context`; anywhere else with
`--host ssh://...`. Rules: `ssh` is an `ssh://` URL, for docker hosts, and
needs `machine`; with `ssh` the `context` is a local `unix://` socket or
left out. A host without `ssh` is reached as before, whatever `machine` says.

Everything that names the host says the machine and the transport: `piceli
dev hosts` (`machine shop-1 (ssh)` or `(local socket)`; `--json` has
`machine` and `transport`), `piceli dev hold` (the line it prints and its
`--json`), the queue history records of a run (`machine`, `transport`) and
the run's `host` in its result. The line of `--publish` says which host and
machine keep the output.

**Each host keeps its own queue,** so it works while the cluster (or its
GitOps controller) is down, and every client of the host shares it: on a
docker host a slot is a container named `piceli-dev-HOST-N` (the engine
refuses a second container of a name, so taking a slot is atomic, locally
and over SSH) and a waiting run is a small attached container that goes
away with its client; on a native host they are lock files. Waiting runs
start in the order of the cluster's queue: priority (`round`, `agent`,
`normal`), then fair share per requester, then age. While a `round` run
runs, `agent` and `normal` runs wait (0.101.0), and a run whose client goes
away ends within seconds (both under *The queue* below).

A run on a docker host is the same as in a pod: the same wrapper, deltas,
lineages, corrupted-cache repair and result (`host`: the host's name,
kind and slots). The container runs as the image's user with no
capabilities, `no-new-privileges`, a PID limit and the profile's memory
(or the host's `memory=`); it has no credential: no kubeconfig, no Git or
registry secret is mounted (the source fetch then only reaches public
remotes; private ones travel as bundles from the client).

### Faulty hosts: health events and quarantine (0.22.0)

A machine with bad memory or a failing CPU keeps building, but its builds
fail in odd ways or, worse, pass with a corrupt artifact. When a run on a
docker or native host fails with a sign that points at the machine rather
than the code, or its cache had to be repaired, `piceli dev run` records a
**health event** for that host:

| Kind | Output that counts |
| --- | --- |
| `internal-compiler-error` | `internal compiler error`, `thread 'rustc' panicked` (also `thread 'rustc' (1169) panicked`), `the compiler unexpectedly panicked` |
| `segfault` | `Segmentation fault`, `SIGSEGV`, `signal: 11` |
| `illegal-instruction` | `Illegal instruction`, `SIGILL`, `signal: 4` |
| `bus-error` | `Bus error`, `SIGBUS`, `signal: 7` |
| `machine-check` | `mce:`, `Machine check`, `Hardware Error` |
| `link-symbol` | `undefined symbol`, `undefined hidden symbol`: only when the cache was repaired (alone it is usually the code's own error) |
| `cache-*` | a repaired cache (`cache-link`, `cache-loader`, ...), or a cached blob whose bytes no longer match their digest (`cache-corrupt`); 0.137.0: a build host's cache its builds cannot write (`cache-not-writable`) |

The result says so (`health: {"kind", "line", "repaired"}`) and stderr
names the host. After `quarantine_after` events within `quarantine_window`
(default **2 in 24 hours**) the host is **quarantined**: `piceli dev run`
skips it as if it were down and prints why (`--host NAME` on it is refused
with `dev-host-unavailable`), and `piceli builder serve` on it claims no
GitOps builds. `piceli dev hosts` shows the state and the reason:

```text
mini         docker   up, linux/amd64; 0/3 busy, 0 waiting
             QUARANTINED: 2 health events within 24h (segfault); last 2026-10-18T09:12:40Z: collect2: fatal error: ld terminated with signal 11 [Segmentation fault] (piceli dev release-host mini)
```

Once the machine is fixed (or a memory test found nothing), clear its
events:

```sh
piceli dev release-host mini --cluster infra.py:lab
```

The events live **with the host**, so they hold with the cluster down and
every client of the host sees the same ones: on a docker host one empty,
labelled volume per event (`piceli-health-mini-...`, created and listed
with the engine's CLI, locally or over `ssh://`), on a native host
`health.json` in its `state_dir`. The policy is per host:

```python
BuildHost.docker(
    "mini", context="ssh://me@mini", quarantine_after=3, quarantine_window="12h"
)
BuildHost.native("macos", quarantine_after=None)  # never quarantined
```

The in-cluster builder node's health is the GitOps controller's: see
{doc}`gitops` (`piceli gitops hosts`, `piceli gitops release-host`).

A host declared `runs=False` (0.25.0) only publishes Nix releases with
`piceli builder serve --publish` (see {doc}`gitops`): `dev run` and
`dev nix build` never pick it unless `--host` names it, and `piceli dev
hosts` shows it as publishing only.

### The toolchain the source pins

When the source has a `rust-toolchain.toml` (or a legacy `rust-toolchain`)
at or above the run's directory, a run in a pod or a docker host uses that
toolchain, not the image's: it is installed once into the cache with
`rustup` (channel, targets, components; under a lock, so concurrent runs
install it once) and selected for the command; the lineage and
`CARGO_HOME` follow it. The result's `toolchain.rust` says which file,
channel, and whether this run installed it (and how long it took). A
native host's own rustup reads the file itself.

```toml
# rust-toolchain.toml
[toolchain]
channel = "1.97.0"
targets = ["wasm32-unknown-unknown"]
components = ["clippy", "rustfmt"]
```

A profile can pin node, wasm-bindgen and binaryen the same way a host build
does ({doc}`host_builds`, "The toolchain the source pins"): paths relative
to the run's tree root, or versions. Each is installed once into the cache
(node and binaryen from their official tarballs, checked against the
published sha256; wasm-bindgen-cli with `cargo install --locked` and the
pinned Rust) and its `bin` directory comes first on the command's `PATH`.
The result's `toolchain` lists each one. Rust always follows the source's
own `rust-toolchain.toml`.

```python
DevProfile(
    "web",
    toolchains={
        "node": "shop/.nvmrc",
        "wasm-bindgen": "shop/Cargo.lock",
        "binaryen": "123",
    },
)
```

## Run

```sh
# The working tree you are in, as it is on disk: committed, changed and new
# files, never what Git ignores (target/ stays home). The command runs in
# your directory's place in the repository.
piceli dev run --cluster infra.py:my_cluster -- cargo test -p api --lib --offline

# Another working tree.
piceli dev run --cluster infra.py:my_cluster --worktree ../shop-wp-login -- cargo build

# A commit of the repository you are in (branch, tag or sha).
piceli dev run --cluster infra.py:my_cluster --ref wp-login -- cargo test -p api --lib --offline

# A sibling repository at a pinned commit, next to the root as ../shared-lib.
piceli dev run --cluster infra.py:my_cluster --ref HEAD \
  --source shared-lib=../shared-lib@3f2a91c -- cargo build --workspace

# Another profile, a report copied back, the JSON result on stdout.
piceli dev run --cluster infra.py:my_cluster --ref HEAD --profile node \
  --artifact target/report.json --json -- npm test

# A variable for this run only, over the profile's env (0.64.0); a bare
# name takes its value from your shell. Not for secrets: the Job shows it.
piceli dev run --cluster infra.py:my_cluster --env CARGO_INCREMENTAL=0 -- cargo check
```

A variable your shell holds does not reach the run unless `--env` names
it.

`PICELI_DEV_CLUSTER=infra.py:my_cluster` saves the `--cluster`. A ref
your repository does not have is `dev-ref-unknown`: `git fetch` it first.
A sibling `--source NAME=PATH` without `@REF` ships that working tree too;
a `--source` that is the tree being run is skipped with a note (`notes`).

(dev-builds-publish)=
### Publish an output for host builds (0.103.0)

A slow step, such as a browser bundle compiled for `wasm32`, often runs
twice: once in your development run, then again in the host build that
makes the image. A run can keep its output on the build host so that host
build copies it instead of building it again:

```sh
piceli dev run --host builder-1 --profile wasm \
  --publish site=target/wasm32-unknown-unknown/release/web.wasm \
  --reads crates --reads Cargo.toml --reads Cargo.lock \
  -- cargo build --release --target wasm32-unknown-unknown -p web
```

- `--publish NAME=PATH` (repeat for several outputs): PATH is a file or a
  directory of the repository, or `target/...` for the run's target
  directory (`$CARGO_TARGET_DIR`). `--reads PATH` (repeat) names what the
  output is made from, relative to the repository root. One needs the
  other (`dev-run-invalid`).
- (0.105.0) **Reads from several sources.** `--reads SOURCE:PATH` reads a
  source the run ships with `--source NAME=PATH[@REF]`; a bare `PATH` (or
  the root source's own name in front) is the root source's, as before.
  Every path of every source is in the key, listed with its source name, so
  a host build with a context of the same name and the same paths gets the
  same key. A source the run does not ship is refused before anything runs
  (`dev-reads-source-unknown`).
- Before anything ships, the client computes the output's key: a SHA-256
  (Secure Hash Algorithm) digest of the name, the command, the profile
  and the content of every tracked file under the `--reads` paths. The
  run prints the first 16 characters. (0.105.0) The variables of `--env`
  are in the key too (their names and values, in any order); a run with
  none keeps the key it had in 0.104.0. With `--key-toolchain` the
  toolchain version is also in the key: the output of the profile's
  `toolchain` probe (default `rustc --version`), read on the build host
  once the run has its toolchain; the key printed at the start is then
  finished there, and the result's `published` has the final one. When the
  host cannot read it (no probe, or it fails) the log says `toolchain
  version not read` and the key is made without it: put the version in the
  command (its argv) instead. The profile's own `env` is not in the key:
  rename the profile when it changes.
- Only a run that **passed** keeps its output, under
  `outputs/<name>/<key>/` in the build host's development cache. The log
  says `published <name> (key <k>)`, or `published nothing` and why: the
  run failed, PATH does not exist, a `--reads` path holds untracked files
  (Git does not ignore them, but a commit would not have them) or no
  tracked file. The result lists each one in `publish` (`name`, `key`,
  `reads_digest`, `refused`) and `published` (`state` `published` or
  `skipped`, `reason`).
- (0.124.0) While the run is making its output, a host build on the same
  host that needs the same key waits for the run instead of building it too
  ({ref}`one build per key <host-builds-reuse-wait>`). The run says so with a small locked file
  next to the stored outputs. The operating system ends the lock with the
  run, however the run ends.
- The newest 3 keys of a name stay. The cache's budget evicts outputs with
  the lineages, oldest first; the trim lists them as
  `outputs/<name>/<key>`.
- Outputs live on docker and native build hosts only: a run with
  `--publish` never goes to the cluster's builder node
  (`dev-run-invalid` when no other host can take it).

A host build step declares which output it may take and how its key is
made: see {ref}`host-builds-reuse`. Both sides compute the key the same way,
so the step reuses the output only when the run read exactly the files the
build stages, with the same command and profile.

## What travels: Git deltas

A run ships only what the builder lacks (0.19.0), so it works over a slow
link (a laptop on a VPN, a phone tether):

1. The builder keeps one Git mirror per repository on the cache claim.
   Before anything from the repository runs, the run pod's init container
   fetches the repository's remote into its mirror with the cluster's Git
   credentials (the GitOps controller keeps a copy for runs, the Secret
   `piceli-dev-git`, limited to the composition's source URLs; the
   container that runs your command never mounts it), then reports which
   of a few commits the mirror has: your branch's upstream tip, its merge
   base with the remote's default branch, and ancestors of `HEAD`.
2. Your machine then uploads a `git bundle` of the commits from the
   nearest of those to `HEAD` (none when the mirror has `HEAD`), plus, for
   a working tree, the uncommitted diff (`git diff --binary HEAD`) and the
   untracked files Git does not ignore. A typical agent run uploads a few
   kilobytes. Without any known commit (a new repository, a remote the
   cluster may not fetch) it uploads the whole history once: that seeds
   the mirror, and the next run is a delta.
3. The pod unbundles into the mirror, exports `HEAD`, applies the diff and
   the untracked files, and syncs the tree into its lineage, keeping the
   modification time of unchanged files as before.

Uploads go in 4 MiB chunks over `pods/exec`, each retried on a dropped
connection (after 1, 2, 4, 8 and 16 s), with progress on stderr (`upload
1.2 MB of 4.0 MB (1.1 MB/s)`); the run waits as long as parts keep
arriving. A `dev-upload-failed` names the chunk, how much was sent and the
cause. An image without `git` gets the whole tree, as in 0.18.

Options: `--worktree PATH` (default: here, without `--ref`), `--ref`,
`--repo PATH` (the root repository with `--ref`, default here),
`--name` (its directory name in the run and its lineage's key; default,
since 0.19.0, the repository's main checkout directory from Git's common
dir, so every worktree of a repository builds warm on the same lineages),
`--cwd` (where the command runs inside it), `--source NAME=PATH[@REF]`
(repeat), `--profile`, `--priority round|agent|normal`, `--requester`,
`--artifact GLOB` (repeat; `target/...` is the cargo target directory),
`--artifacts-dir`, `--artifact-max SIZE` (0.129.0, default `512Mi`: the most
all artifacts may hold together), `--queue-timeout`, `--unschedulable-seconds` (0.35.0,
default 60), `--quiet` (no streamed log), `--keep` (keep the Job), `--json`.

**Never a silent wait** (0.35.0). A new run says at once what it waits
behind: the queue (`queue: 2 running of 2 slot(s), 1 queued`), the cache
against its budget, and a builder node under disk pressure. While it waits
it repeats its state every 30 seconds. When the scheduler finds no node for
its pod (a taint, disk or memory pressure, not enough CPU) for
`--unschedulable-seconds`, the run fails with `dev-run-unschedulable` and
the scheduler's own reason (`0/3 nodes are available: 1 node(s) had
untolerated taint {node.kubernetes.io/disk-pressure: }`), instead of
waiting for `--queue-timeout`.

## The queue

Runs share `slots` on the builder. With `slots="auto"` (default) there are
as many as the node's allocatable CPU and memory hold runs of `run_cpu` and
`run_memory` (at least one); `slots=N` fixes it.

The GitOps controller runs the queue on a thread (or the owner runs
`piceli dev schedule --cluster MODULE:ATTR` on a cluster without one). While
it is alive, `dev run` creates its Job suspended and waits (`queued #2 of
5`); the queue starts runs into free slots in this order:

1. priority: `round` (integration rounds) before `agent` before `normal`;
2. fair share: within a priority, the requester with the fewest runs going
   (`--requester`, or `PICELI_DEV_REQUESTER`, else your user and host);
3. the oldest first.

It records every finished run (state, exit code, durations, tests, cache
use; the last 20 log lines of one that did not pass) in the ConfigMap
`piceli-dev-status`, keeps the last 50, and deletes the run's Job, which
removes its scratch. Without a queue, runs start at once (Kubernetes still
schedules them by their requests) and `dev run` deletes its own Job.

```sh
piceli dev status --cluster infra.py:my_cluster          # slots, running, queued (#position), recent, cache
piceli dev logs 20261008t071900-ab12 --cluster infra.py:my_cluster --follow
piceli dev cancel 20261008t071900-ab12 --cluster infra.py:my_cluster
```

`dev status --json` prints `piceli.dev-status.v1`: `node`, `slots`,
`scheduler {alive, at}`, `running[]`, `queued[]` (with `position`),
`recent[]`, `cache {used_bytes, max_bytes, at, lineages}` and, while runs
are held (0.38.1), `held {cause, message}`. `cache.lineages` (0.53.0) is
every lineage as the last finished run left it (`at`): `name`, `bytes`,
`last_used`, `busy`, `run`, `hint` (the branch), `taken_at` and `paused`,
and for a busy one (0.131.0) `expected_bytes`, what its run is expected to grow
it to (`running ... for 4 min, may reach 55.4 GiB`).
`dev status` prints the ten largest, one per line (running, paused or
free), and `--json` lists them all. `piceli dev hosts` shows a docker or
native host's own cache and lineages the same way, from the budget check
its last run wrote. `dev logs` streams a
running run (`--follow`) or prints the recorded tail of a finished one.
`dev cancel` ends a queued or running run (`dev-run-cancelled`).

**Why a run waits, and runs nobody waits for** (0.54.0). Each queued run
says why it waits (`waiting_for`): all slots busy, or the reason in `held`
(the node under disk pressure, the cache over its budget). `dev status`
prints `held` on its own line, and a waiting `dev run` prints the reason
next to its position. A `dev run` that leaves before its run starts (any
exit, a signal included) deletes its queued Job. A client killed outright
cannot, so it marks its Job every 30 s while it waits
(`piceli.io/dev-client-at`). The queue removes a queued run with no mark
for 5 minutes, or one that waited past its client's `--queue-timeout`
(2 hours for clients older than 0.54.0) as `dev-run-abandoned`. A
restarted controller shows the last published cache use and recent runs
until a new run ends.

**A running `round` run is protected** (0.101.0). While a `round` run runs,
`agent` and `normal` runs wait in the queue, even with a slot free; their
`waiting_for` says `a round run is running; agent and normal runs wait for
it`. Several `round` runs still share the slots. A waiting run keeps its
`--queue-timeout`, so it is never stuck for ever. The same rule holds on
the cluster queue and on every docker or native build host; `piceli dev
hosts` lists each host's running and waiting runs, and why each one waits.

**A run ends with its client** (0.101.0). When the client of a run goes
away (killed, ended by `timeout`, a dropped SSH (Secure Shell) connection),
the run stops too, and its slot is free again:

- on a docker or native build host, a small supervisor starts the run's
  command and watches its client: a native run's client holds a pipe to
  it, a docker run's client touches a heartbeat file in the container every
  2 seconds. Once the pipe closes, or the file is 15 seconds old, the
  supervisor stops the command and every process it started (`SIGTERM`,
  then `SIGKILL` 5 seconds later). The run is recorded as cancelled with
  `dev-run-client-gone`, and `piceli dev hosts` shows it under `ended`;
- on the cluster queue, a client beats every 30 s for the whole run, not
  only while it waits. The queue deletes the Job of a running run whose
  client has not beaten for 150 s, which stops its pod, and records it as
  `dev-run-client-gone`. Jobs of clients older than 0.101.0 are left as
  before.

**A slow API server does not end a run** (0.139.0). When the client cannot
read its run from the cluster's API server, it says `the API server does not
answer; trying again` and tries again. It gives up with
`dev-api-unreachable` only after the time the queue waits for a missing
client: 5 minutes while the run is queued, 150 seconds while it runs. A log
that sends nothing for 2 minutes is opened again, and no line is shown twice.

**Hold a build host** (0.103.0). `piceli dev hold` keeps a docker or native
build host for one job, for example a benchmark that needs the whole
machine:

```sh
# Hold mini for at most 10 minutes; wait up to 5 minutes (the default) for
# what runs there to end.
piceli dev hold --cluster infra.py:my_cluster --host mini --for 10m \
  --reason "benchmark" --drain-timeout 5m

# Hold it only while a command runs; the exit code is the command's.
piceli dev hold --cluster infra.py:my_cluster --host mini --for 30m \
  --reason "benchmark" -- ./bench.sh

# End the hold now.
piceli dev hold --cluster infra.py:my_cluster --host mini --release
```

While a host is held, no new run starts there and `builder serve` on it
claims no new build. Runs and builds that already run are not touched:
`dev hold` waits for them up to `--drain-timeout`, then says whether the
host drained or what still runs (each run with its requester and priority,
each builder build by id). A waiting run says `held by WHO until TIME:
REASON`. There is one hold per host: a second `dev hold` is refused with
`dev-host-held`, naming who holds it. A hold ends by itself at `--for`,
also when the client that took it was killed. With `-- CMD`, the hold ends
when the command exits; Ctrl-C or `SIGTERM` before `dev hold` returns
removes it too. `piceli dev hosts` shows each hold with the time left, and
`piceli gitops hosts` shows it for a host that runs `builder serve`.

`--json` prints `piceli.dev-hold.v1`: `host`, `reason`, `by`, `at`,
`until`, `drained`, `still_running` (and `exit_code`, `released` with a
command). `--release --json` prints `host`, `released` and the `hold` it
ended.

On a docker host the hold is a container named `piceli-dev-HOST-hold`,
created and never started; on a native host it is `queue/hold.json` in the
host's `state_dir`.

**Hold the builder node and its machine** (0.104.0). `--host` may also
name the cluster's builder node (the `BuildHost.cluster` host). Its hold is
the `piceli-dev-hold` ConfigMap in `piceli-system`: the dev scheduler reads
it every tick and starts no run while it lasts (a waiting run says `held by
WHO until TIME: REASON`; `piceli dev status` shows it). Running runs are not
killed; `dev hold` waits for them as above. A host that has no scheduler
alive starts runs at once, so this hold needs the GitOps controller (or
`piceli dev schedule`) running.

A machine often runs more than the node: a docker host on the same server, a
native host on the same Mac. Declare the machine on each of them:

```python
hosts = [
    BuildHost.cluster("builder-1", machine="shop-1"),
    BuildHost.docker("shop-docker", machine="shop-1"),
    BuildHost.native("shop-mac", machine="shop-1"),
]
```

Holding `builder-1` then also holds every docker or native host that
names `shop-1`, each with a hold of its own that says `(machine shop-1, held
with builder-1)`: their dev runs wait, and `piceli builder serve` on them
claims no build. The hold is taken and released together: when one of them
is already held by someone else, or its engine does not answer, nothing is
held and the command says which. (0.105.0) A docker mate that declares
`ssh` is held through it from another machine, so the hold of the node can
be taken from any machine. A native host has no remote transport: its queue
is lock files on its own machine, so hold it from there. `--release` ends the node's hold and
the ones it made. A host that names another machine, or none, is not
touched. `machine` is a host name (letters, digits, `.`, `_`, `-`); without
it nothing changes. A hold of a docker or native host alone holds only that
host.

**Image builds in the cluster wait for the hold too** (0.151.0). While the
builder node is held, the GitOps controller starts no image build Job on it:
not the in-cluster fallback of a build that waits for a build host, and not a
build of a controller with `builds=("cluster",)`. The environment says
`the in-cluster fallback waits: builder node builder-1 is held by WHO until
TIME: REASON`. `dev hold` waits for a build Job that already runs, as for a
run, and never stops it; one that outlasts the wait is listed as
`build NAME` (your account must be allowed to list Jobs in `piceli-system`). When the hold ends, the build hosts may claim the build first,
for one minute; then the fallback takes it. When `Cluster(nodes=)` gives the
role `builder` to other nodes only, build Jobs do not run on the held node and
nothing waits. A controller that cannot read the hold goes by the last one it
read, until its own end.

**Each host keeps its queue history** (0.103.0). When a run takes a slot,
one record is kept: the run, its requester, priority and profile, when it
asked for a slot (`queued_at`), when it got one (`started_at`) and the
wait in between (`queue_wait_seconds`). A native host keeps them in
`state_dir/queue/history.jsonl`; a docker host in its cache volume
(`queue-history.jsonl`, written through the run's own container). Each
keeps the newest 1000. The cluster queue keeps the newest 500 in its
status (`queue_history`). Records stay after the run ends; runs from before
0.103.0 have none. `piceli cycle report --cluster MODULE:ATTR` gives the p50
and p90 of the wait per host and priority (*Cycle report* in
[GitOps](gitops.md)).

(machine-ledger)=
## One ledger for the whole machine (0.145.0)

Development runs, image builds, holds and the commands you start yourself are
each let in by a rule of their own, and none knows of the others. So one
machine can end up with a run, four builds and a `nix build` at once, and all of
them become slow.

The ledger lists every job of a machine in one place: what it is expected to
use, what it used, and how long it would have waited in one queue for the whole
machine. **It is a shadow: it holds nobody back.** Use it to see whether one
queue would help before you have one.

`piceli dev status` shows it:

```text
ledger of web-1 (shadow, holds nobody back): 14.0 cores, 30.0 GiB expected of 16.0 cores, 62.7 GiB; free: 2.0 cores, 32.7 GiB
  run 20261229t112501-4be1 agent-1 (round, rust): 8.0 cores, 18.0 GiB, learned, 6 min
  build 7c1f builder (image, web): 6.0 cores, 12.0 GiB, learned, 2 min
  command exec-20261229t112903-51aa-09f1 ci (round, nix): 8.0 cores, 16.0 GiB, declared, 1 min; would still be waiting
```

**Which jobs are in it.** Development runs, image builds of `piceli builder
serve` and holds enter on their own. Not in it: image builds that run as a Job
in the cluster, and a builder's Nix publishes and release steps.

**Where it is.** On the machine, so it also works while the cluster's API server
is down: in the volume `piceli-machine-ledger` of a docker host, which runs and
builds never mount, or in `state_dir/ledger` of a native host. The cluster's
builder node, and a native host, use the docker host that declares the same
`machine`. A builder node without such a docker host has no ledger. A ledger that
cannot be reached costs one line on stderr and nothing else. `piceli dev status`
pulls no image (0.147.0): when the engine does not have the image of the runs
yet, it says so, and the next run, build or `piceli dev exec` there pulls it.

**What a job is expected to use** is the highest of the last five runs of the
same command: the cores of the busiest minute, and the memory its programs held.
Until it ran once, the declared values count (`cpu` and `memory` of the profile
or the host). They also stay for the Nix builds Piceli starts, because the host's
Nix daemon does that work outside of the run. On a machine with more work than cores a job gets fewer cores than
it would use alone, so the learned number is then too low.

### A command Piceli does not start: `piceli dev exec`

```bash
# Until it ran once, the numbers you give are expected; then what it used.
piceli dev exec --host web-1 --class round --cores 8 --memory 16Gi \
  --name site --measure-unit nix-daemon.service -- nix build .#site
```

The command starts at once, on the machine you are on, with your terminal. The
exit code is the command's. The entry ends when the command does, or when
`piceli dev exec` itself is killed.

- `--name`: commands of one name share what they are expected to use. Without it
  only the same words do, and a command with a new path in it is always new.
- `--measure-unit`: `nix build` asks a system service to do the work, so
  the command itself uses nearly nothing. This adds what the service used,
  including what it did for others at the same time.
- Use is measured on Linux, when you are on the host's own machine. From another
  one (`piceli dev exec --host web-1 -- ssh web-1 ...`) the entry is there, but
  nothing is measured and the declared numbers stay. On macOS only the average
  cores are known.
- With `BuildHost(report=...)` the command is sent as a trace of one span. It
  has the name, never the command's words.

### How long it would have waited

The shadow queue is simple on purpose. Jobs start in the order they came. Each
starts once its expected cores and memory fit beside those that still run, nobody
overtakes, and a hold takes the whole machine. Each job lasts as long as it
really did.

A short job is often over before the one it would have waited for. Its wait is
then marked `open`, with an estimate from how long that other command usually
takes.

So read the wait as an estimate, and rather a high one: on a crowded machine
every job lasted longer than it would have in a queue. A job whose use is not
known takes no room, and `committed.unknown` counts those. The span also has the
plain facts (expected, measured, committed, class), so you can work out
another rule from the same data. {ref}`The attributes <ledger-attributes>` have
the names and an example query.

## The shared cache

Each run builds in a **lineage**: a stable directory holding the synced
tree and its `CARGO_TARGET_DIR`, one of a few per cache key (the root
source's name, the profile and the toolchain's digest). A run takes the
lineage its ref used last, else (0.53.0) the free one whose last commit is
nearest the run's commit (the fewest commits between them in the builder's
Git mirror), else the most recently used free one, under an exclusive lock:
two runs never write one target directory.

**Warm for this command** (0.61.0). A lineage that built the tree for one
command can still be cold for another: a new target, profile or
`RUSTFLAGS` compiles every crate again. So a lineage remembers the
**command keys** it finished: the command up to `--`, its working
directory and its build environment (`RUSTFLAGS`, `CARGO_*`, `RUST*`,
`CC`, `CFLAGS`...). A run prefers the free lineages that finished its key,
then the order above. When only a busy lineage finished it, the run starts
a new lineage copied from that one if the key has room; at
`max_lineages` it waits for it up to 120 s (`warm_wait_seconds` in the run
spec), then takes the best free one. `cache.warm` is true only when the
lineage finished this key; `cache.tree_warm` says whether it was built
before at all, and `cache.command_key` names the key. The run logs
`(warm)`, `(warm, waited 40 s for it)` or `(cold for this command, built
before by others)`.

0.151.2: a copy has finished what its source had finished when the copy
began, so it is warm for those commands too. And **without room for the copy,
a run does not start from nothing beside a free lineage**: it waits for the
busy one as it does at `max_lineages`, then takes the nearest free one. Only
when every lineage stays busy does it start an empty one. The log says so, for
example `(cold for this command, built before by others, waited 120 s for a
warm one; no room to copy shop-rust-1a2b3c4d5e/0: 59.8 GiB, the cache's budget
leaves 17.1 GiB)`, and the result has `cache.no_copy`.

**A new lineage starts warm** (0.53.0). When every lineage of the key is
busy and a new one is made, it starts as a copy of its nearest sibling
(same order: branch, then commits apart, then most recent): its tree and
cargo target, reflinked where the filesystem can (`cp --reflink=auto`). The
sibling may be building meanwhile: after the copy, every copied file whose
size or modification time no longer matches the sibling's is removed, with
all of its build unit's entries, so cargo rebuilds just those units.
0.131.0: the tree's **own crates** (the packages of `Cargo.lock` without a
`source`) compile once more in the copy, because their programs hold paths of
the sibling (`env!("CARGO_BIN_EXE_shop")`, `env!("CARGO_MANIFEST_DIR")`) that
cargo does not see as changed: a test that starts such a program failed with
"No such file or directory". Downloaded crates stay built. A lineage that an
older Piceli copied gets this once too. The copy is made only
when the sibling fits the run's cap and the disk has room for it (without
room: above). The
result says `cache.warm: "seeded"` and `cache.seed {from, bytes, seconds,
method, dropped_units}`, and the run logs `[piceli-dev] lineage
shop-rust-1a2b3c4d5e/2 (seeded from shop-rust-1a2b3c4d5e/0: ...)`. Later runs
in that lineage log `(warm; seeded from shop-rust-1a2b3c4d5e/0 at
2027-01-08T09:15:00Z)`. The upload is
synced into the lineage **keeping the modification time of every unchanged
file**, so cargo's own fingerprints rebuild only the crates that changed.
Folders the sync leaves empty are removed too (0.36.0; `target/` and `.git/`
stay), so a cargo glob member such as `crates/app/*` never meets an empty
folder of a crate that is gone; the sync result counts them in
`removed_dirs`. 0.71.0: a full sync removes empty folders the upload itself
holds as well (Git tracks no empty folder, so one is a leftover of a branch
switch).
`CARGO_HOME` (the registry and downloaded crates) is shared per toolchain;
cargo locks it itself. Neither folder's place changes the program (0.128.0): an
image build of the same tree makes the same one ({ref}`rust-same-bytes`).

**The cache's budget** (0.35.0, held during a run since 0.38.1). On k3s
`local-path` storage a claim is a directory on the node's disk: its
declared size is **never enforced**, and a full cache is a node under
`DiskPressure`. So piceli enforces the budget itself, at three moments:

1. **Before a run.** The wrapper measures the whole cache (the lineages,
   the toolchains, cargo's home and the Git mirrors) and evicts free
   lineages, least recently used first, while it holds more than
   `cache_budget` (default `0.8`) of `cache_size`, or while the cache's disk
   has less than 15% free. A lineage in use is counted, never evicted. A
   lineage whose run was killed before it released it, or that never
   recorded its size, is measured again first.

   0.90.0: the budget of the run is the smaller of that and what the cache
   holds plus `cache_free_share` (default `0.5`) of its disk's free space
   now, so a bigger `cache_size` is safe on a disk shared with other data.
   The run's log says which applies, for example `[piceli-dev] cache budget:
   36.0 GiB (the cache plus 50% of its disk's 52.0 GiB free, under the
   configured 88.0 GiB)`.

   0.131.0: **a build that will not fit does not start.** When a run ends, the
   cache remembers how much its command added to its lineage, for 30 days, also
   after that lineage is evicted. The next run of that command is expected to
   add as much (a new lineage that starts as a copy: the copy too). That, and
   what the running runs are still expected to write, should leave 15% of the
   disk free. If it does not:
   - idle lineages are evicted first, least recently used first, never the
     run's own: `[piceli-dev] cache room: evicted 1 idle lineage(s), 42.8 GiB,
     before this run starts`;
   - when it fits only once the runs beside it end, it starts, and none is
     evicted for it. The log names them: `[piceli-dev] cache room: shares the
     disk with 20270108t091500-0d06; this run may pause until they end`. The
     pause is the one below, with its limit of 10 minutes;
   - when it would not fit even then, none is evicted and the run ends at once
     with `dev-cache-no-room` and the numbers. So does a build expected to be
     larger than the whole budget when no other run is building.

   A run expected to add 1 GiB or less always starts. So does one whose size is
   not known: the first run of a command, or one whose only known size also
   counts what other commands built (the log then says it may be stopped while
   it builds). For those the stop below stays the guard. The result has the
   numbers in `cache.admission` (`expected_growth_bytes`,
   `running_growth_bytes`, `fs_free_bytes`, `floor_bytes`, and `shares_with`,
   the runs beside it). `piceli dev cache clear` also forgets the expected sizes.
2. **During a run** (0.38.1). The run's lineage has a **cap**: the budget
   less what the rest of the cache held when the run took it. Every 15
   seconds the wrapper reads the cache's disk (cheap); only when the disk
   says the lineage may be over its cap, or the disk is under 15% free, it
   measures the lineage (at most once a minute; every 10 minutes anyway).
   A lineage over its cap first evicts free lineages, least recently used
   first, and its cap grows by what they held (0.48.0). When that is not
   enough (or it grew by 1 GiB in this run while the disk is under the
   floor), 0.53.0:
   - **while other runs hold lineages**, the youngest running run (the one
     that took its lineage last) **pauses**: its process group is stopped
     (`SIGSTOP`), its lineage is kept, and it logs `[piceli-dev] run paused
     (over-cap): ... while 2 other run(s) hold 31.0 GiB`. Every 15 seconds
     it evicts free lineages again and resumes (`SIGCONT`) once it fits, or
     once no older run is left. The paused time does not count against its
     timeout, and the result lists each pause in `cache.paused [{reason,
     seconds}]`. Every other run continues: the budget is soft while runs
     share it, and the oldest run always proceeds. 0.56.0: a run paused for
     10 minutes that still does not fit stops with `dev-cache-over-cap`, so
     its lineage is freed for the runs that wait (before, paused runs kept
     their lineages until the oldest run ended);
   - **when no other run holds a lineage**, this lineage alone is larger
     than the budget: the run stops with `dev-cache-over-cap` and its
     lineage is evicted at once. Run again: it builds cold; raise the
     budget if it repeats.
3. **After a run** (0.38.1). Every run, passed or not, evicts free
   lineages to the budget again when it ends, so the cache never sits over
   its budget until the next run.

The run says what went (`[piceli-dev] cache budget: evicted 2 lineage(s),
41.3 GiB (over-budget)`). Its result's `cache` carries the start-time check
(`used_bytes`, `max_bytes`, `other_bytes`, `freed_bytes`, `over_budget`,
`fs_free_bytes`, `fs_low`), the lineage's `cap_bytes` and last measured
`lineage_bytes` (with `over_cap` and `stopped_for` when it was stopped), and
`trim`, the end-of-run check (`evicted`, `freed_bytes`, `used_bytes`,
`over_budget`, `fs_free_bytes`, `fs_low`, `lineages` (0.53.0), and
`dropped_bytes` for an evicted over-cap lineage).

While the last run's `trim` is over budget or its disk low, the queue
(0.38.1) starts one run at a time, and only when none is running, so that
run's start-time eviction can trim the cache; while the builder node is
under disk pressure it starts none. `dev status` and a waiting `dev run`
say so (`held`). The controller never creates a Job in `piceli-dev`.

A cache still over its budget raises the controller's `cache-over-budget`
alarm, a node under disk pressure `node-disk-pressure` ({doc}`gitops`). On
a docker or native build host only the budget applies, not the disk floor (nor,
0.131.0, the check that a build fits before it starts).

The dev cache never feeds release builds: untrusted development code cannot
reach an image the controller deploys.

### A corrupted cache (0.19.0)

A run killed while writing (a timeout, a cancel, an out-of-memory kill) or
a faulty disk can leave a damaged artifact in a lineage's target, and then
every run on that lineage fails the same way although the code is fine.
When the command fails with a loader error (`error while loading shared
libraries`, `R_X86_64_RELATIVE`, a proc-macro that cannot be loaded),
invalid crate metadata (`E0786`) or a linker reading a bad object
(`undefined hidden symbol`, `file truncated`), the wrapper removes the
blamed crates' artifacts (deps, fingerprints, build script outputs,
incremental state), runs the command once more, and reports it. A rustc
crash (an ICE, internal compiler error, in any rustc's words) drops every
`incremental/` directory of the lineage instead (kind `incremental`):

```json
"cache": {"lineage": "shop-rust-1a2b3c4d5e/0", "warm": true,
          "repaired": {"kind": "link", "crates": ["geometry"], "entries": 3,
                       "first_error": ["error: linking with `cc` failed: exit status: 1", "…"]}}
```

Only the build's output counts (not the tests'), and only once per run. When
the damage is recognised but no crate is named, `cache.suspect` says so.

Some damage sits deeper, for example in a dependency's metadata under
`target/debug/deps/` (0.69.0). On a lineage that held a build before (warm
or seeded), the wrapper removes the lineage's whole `target/` (the source
tree stays) and runs the command once more, cold (kind `lineage`, with
`reason` and, after an earlier repair, `after`) when:

- the retry after a repair still fails with an ICE, a loader error or
  invalid metadata;
- a linker refuses a file inside the lineage's `target/`
  (`rust-lld: error: /cache/lineages/…/target/debug/deps/libarrow_ord-….rlib(…)`);
- rustc is killed by SIGSEGV or SIGBUS while compiling (`rustc interrupted
  by SIGSEGV`, `` process didn't exit successfully: `…/rustc …` (signal: 11 ``),
  or another process that names a path inside `target/` is.

The code's own errors never trigger it: an `undefined symbol` in your code,
or a test binary that crashes while the tests run. A run retries at most
twice (a repair, then cold), within its timeout. When the cold retry fails
the same way, or no time is left for it, the lineage is removed at the end
of the run (`cache.damaged` says why) and the next run starts a new one.
To clear by hand:

```sh
piceli dev cache clear --cluster infra.py:lab                      # every free lineage
piceli dev cache clear --cluster infra.py:lab --lineage shop       # every lineage of a root source
piceli dev cache clear --cluster infra.py:lab --lineage shop-rust-1a2b3c4d5e/0 --crate geometry
piceli dev cache clear --cluster infra.py:lab --registry-src --crate chrono   # its extracted sources only
piceli dev cache clear --cluster infra.py:lab --registry-src                  # every extracted source
```

**A damaged crate source** (0.77.0). Cargo extracts each crate it downloads
into the cache's cargo home, under `cargo-home/<toolchain>/registry/src/`.
A disk or memory that changes bytes at rest can damage those files, and then
every build fails the same way although the `.crate` archives in
`registry/cache/` still match their checksums. When the build fails because
cargo or rustc cannot read or parse a file there (`` couldn't read
`…/registry/src/…/chrono-0.4.45/src/lib.rs`: stream did not contain valid
UTF-8 ``, `` failed to parse manifest at `…/registry/src/…/Cargo.toml` ``,
`unknown start of token`), the wrapper removes that crate's directory, runs
the command once more (cargo extracts the crate again from its `.crate`),
and reports `cache.repaired {kind: "registry-src-reextracted", crates:
["chrono-0.4.45"], paths}`. It removes only a real directory strictly inside
the cargo home's `registry/src/<index>/` (no `..`, no symbolic link), while
it holds cargo's own package cache lock, so never while a cargo extracts
there. When the fresh copy fails the same way the run fails with
`dev-registry-src-damaged`: the host is likely corrupting files; check its
disk and memory.

`--crate NAME` removes that crate's extracted sources too (`NAME` every
version, `NAME-VERSION` one), in every cargo home of the cache;
`--registry-src` removes only extracted sources (all, or `--crate`'s) and
no lineage's target. Neither touches `registry/cache/` (the `.crate` files)
nor `registry/index/`, so the next build extracts them again without
downloading. A cargo home a build still uses (cargo's lock, held for 60 s)
is skipped and listed under `sources_busy`.

**A lineage on a damaged disk** (0.71.0). When preparing the lineage
(the tree sync) fails with a filesystem error on a path inside it
(`EUCLEAN` "Structure needs cleaning", `EIO`, `EBADMSG`, `EROFS`,
`ENOTEMPTY`), the wrapper moves the lineage aside in one rename, to
`quarantine/<key>-<n>-<time>` in the cache (with a `.json` next to it that
says why), logs `[piceli-dev] lineage … is damaged (…): set aside in …`
and continues the same run once on a new lineage (never seeded from the
damaged one). The result says `cache.repaired {kind: "lineage-quarantined",
lineage, error, moved_to}`. When the new lineage fails the same way, the
run fails with `dev-lineage-damaged`: the disk needs checking. When even
the rename fails, the lineage's `meta.json` is marked `quarantined` and no
run takes it again. Piceli never reads nor removes a quarantined lineage:
`dev status` and `piceli dev hosts` list it first (bytes unknown, `?`)
until a person removes its folder from the cache.

It runs a short Job on the builder (same user and claim as a run, no
Secret, no repository code) that empties the lineages' cargo targets, or
only the named crates' artifacts. `--host NAME` (0.20.0) clears a docker
host's cache volume (a short container, no network) or a native host's
cache directory instead. A lineage a run holds is skipped and
listed under `busy`. The next run on a cleared lineage is cold.
Since 0.35.0 the Job tolerates the `node.kubernetes.io/disk-pressure`
taint: it frees space, so it runs on a node whose disk is full.
Since 0.38.0 it also has the priority class `system-node-critical`:
under DiskPressure the kubelet admits only critical pods, and the toleration
alone got the pod scheduled and then evicted. Kubernetes allows that class
outside `kube-system` unless a ResourceQuota of the namespace limits it; the
Job's pod is then not created and the command says so with the quota's
message. A pod the node refuses or evicts fails the command with the node's
reason (`the cache-clear pod was rejected by the node: Evicted: The node had
condition: [DiskPressure].`, `dev-cache-clear-failed`, exit 1).

A failed run's result also carries `first_error`: the first `error` line
of the output and the 19 lines after it, so the cause survives a long log
whose `log_tail` only shows the end. `piceli dev run` prints it.

When a signal ended the failed command, or a process under it (a linker, a
test binary), the result says which and what it points at (0.67.0):

| Signal | `cause` | Counts against the host's health |
|---|---|---|
| SIGKILL (9) | `out-of-memory`: the kernel's out-of-memory killer or the run's memory limit; give the profile more `memory` or fewer build jobs. When the run's own limit did it, the reason is `dev-run-out-of-memory` (0.138.0) | no |
| SIGSEGV, SIGBUS, SIGILL | `host-or-toolchain`: a faulty machine or a crashing compiler or linker | yes |

For example `"signal": {"number": 9, "name": "SIGKILL", "from": "output",
"cause": "out-of-memory"}` (`from`: the command's own exit, or a line of
its output). A run Piceli stops itself (a timeout, the cache cap) has none.
`piceli dev status` keeps each failed run's `signal`, `cause`, `health`,
`first_error` and last 30 lines; `piceli dev logs RUN` prints them after
the pod is gone.
A failed run stays there for 7 days after it leaves the last 50 runs
(0.68.0; in `failed`, at most 60), so `piceli dev logs RUN` still finds it.

(dev-run-memory)=
### Memory of a run

0.138.0: a run that reaches its memory limit (`run_memory`, the profile's
`memory`, or a docker host's) ends with `dev-run-out-of-memory`. Its
`message` names the limit and a number of compilers to try next, and
`memory` has `limit_bytes` and `peak_bytes`. The kernel ends a run when it
cannot get more memory, so the peak is the limit. `piceli dev status` shows
the same.

Cargo starts one compiler per CPU. The first build of a new lineage compiles
every crate, so on a machine with many CPUs it needs the most memory. Piceli
therefore starts at most one compiler per 2 GiB of the limit in a cold
build, and says so in the log. It never starts more than `CARGO_BUILD_JOBS`
in the profile's `env` or `jobs` in the project's cargo config. Later builds
of the lineage use those numbers, and `--env CARGO_BUILD_JOBS=N` always
counts as it is. A native host has no memory limit, so nothing changes
there.

## Speed

What a warm run costs, and where it goes: the result's `timeline` has every
phase to the millisecond. Measured on an Apple M3 Pro laptop with a large
Rust workspace (a test build after a one-line change in one crate):

| Where | Warm build |
| --- | --- |
| Native macOS (`BuildHost.native`, macOS binaries) | 16 s |
| Docker Desktop host, image defaults (GNU ld, full debug info) | 44-63 s |
| Same, `CARGO_PROFILE_DEV_DEBUG=line-tables-only` | 34-41 s |

Piceli's own part of a warm run is 4-6 s: the upload is the delta (a few
hundred bytes for a one-line change), the lineage's tree is refreshed in
place (only the files the change touches; unchanged files keep their
mtime), and `cargo fetch` is skipped while `Cargo.lock` does not change.
The rest is the compiler.

A run's command can change the tree it runs in: a test that deletes,
moves or rewrites a fixture. Since 0.72.0 each in-place refresh checks
every other file the commit tracks (it exists, has the right kind: file,
executable or symlink, and the right size) and re-reads from the commit
those that differ; `sync.restored` counts them. That is one `stat` per
file, about 90 ms for 10,000 files. A content change that keeps the size
is not seen; the full sync every 50 runs still replaces it. When a file
the commit tracks is still missing after the sync, the run fails with
`dev-tree-mismatch` instead of running on the wrong tree, and the next
run syncs in full.

To make a warm run faster:

- **Tests that only need to pass:** a `native` host first; Linux containers
  only for Linux artifacts.
- **In a Linux container:** less debug info for test builds
  (`env={"CARGO_PROFILE_DEV_DEBUG": "line-tables-only"}` on the profile;
  backtraces keep file and line), and a faster linker
  (`RUSTFLAGS="-C link-arg=-fuse-ld=lld"` with lld in the image, or the
  toolchain's own `rust-lld` through its `gcc-ld` directory).
- **The container VM on a Mac** is the largest remaining factor (rustc's
  incremental front end runs mostly on one thread): give it more memory
  and free disk (a nearly full VM disk slows every build), or use a lighter
  VM (OrbStack). A Linux host over `ssh://` has no VM at all.
- **One lineage per kind of work:** a lineage evicted from the host's page
  cache by another large build makes its next run up to twice as slow;
  `slots` beyond what the host's memory holds do the same.

## Isolation

A run is untrusted code from a repository. Each one is its own pod in
`piceli-dev`, pinned to the builder: user 10001, no capabilities, no
privilege escalation, `RuntimeDefault` seccomp, no service account token,
no Secret, a memory limit, a bounded scratch (an `emptyDir` removed with
the pod) and a deadline; the NetworkPolicy above. A CNI programs a new
pod's NetworkPolicy a moment after its network comes up, so the wrapper
runs nothing from the repository until the API server is unreachable from
the pod; if it still is after a minute (a CNI without NetworkPolicy
support), the run ends as `dev-isolation-not-enforced` without running
anything. The wrapper that runs the
command is standard-library Python carried in the Job itself, so any image
with `python3` works.

## Observe the development cycle

Each finished run is in the UI's **Development builds** page (running and
queued runs with their position, recent results with their phases, tests
and cache use, the cache's size) and, with `Controller(telemetry=Otlp(...))`,
in OpenTelemetry: one trace per run (`DEV <profile> <requester>`) with a
span per phase (`queue`, `sync`, `fetch`, `build`, `test`), an event
`piceli.dev.run.finished`, and the histograms `piceli.dev.run.duration` and
`piceli.dev.queue.wait` (see {doc}`opentelemetry`). (0.142.0) A docker or
native host with `BuildHost(report=HostReport(...))` gets the same trace and
event for its runs, sent by the client, or (0.148.0) with `report="controller"`
{ref}`by the controller <report-through-the-controller>`; holds are sent too, and `TRACEPARENT`
in the environment of `piceli dev run` puts the run in its caller's trace.

## The result

`--json` prints one object (`piceli.dev-run.v1`):

```json
{
  "schema": "piceli.dev-run.v1",
  "run": "20261008t071900-ab12",
  "state": "failed",
  "exit_code": 101,
  "reason": "dev-command-failed",
  "command": ["cargo", "test", "-p", "api", "--lib"],
  "cwd": "shop/.",
  "profile": "rust",
  "node": "builder-1",
  "requester": "agent-7",
  "priority": "agent",
  "sources": {"shop": {"commit": "3f2a…", "ref": null, "dirty": true, "mode": "delta",
                       "base": "9c1e…", "bundle_bytes": 1840,
                       "fetch": {"fetched": true, "error": null, "note": null}}},
  "upload": {"mode": "delta", "bytes": 2711, "chunks": 1, "retries": 0, "seconds": 0.4},
  "upload_bytes": 2711,
  "durations": {"pack": 0.4, "queue": 2.1, "transfer": 0.9, "sync": 1.2,
                "fetch": 0.3, "build": 41.0, "test": 12.5, "command": 53.5, "total": 59.1},
  "tests": {"passed": 211, "failed": 1, "ignored": 3, "suites": 4},
  "cache": {"lineage": "shop-rust-1a2b3c4d5e/0", "warm": true,
            "crates_compiled": 3, "crates_locked": 412, "hit_ratio": 0.993},
  "log_tail": ["test api::login ... FAILED", "…"],
  "artifacts": []
}
```

- `state`: `passed`, `failed`, `timed-out`, `cancelled` or `error`;
  `reason` is a registered code (`piceli explain CODE`).
- `sources`: each source's `commit` (`HEAD` for a working tree), `dirty`,
  the `base` the mirror had and the `bundle_bytes` sent; `fetch` says
  whether the init container fetched the remote and, when it could not,
  why (`error`, credentials masked) or why it did not try (`note`).
- `upload`: `mode` (`delta`, or `tree` for an image without git), the
  `bytes` sent, `chunks`, `retries` and `seconds`.
- `durations` (seconds): `queue` (until the pod ran), `pack` (on your
  machine, against what the mirror has), `transfer` (the upload), `sync` (into the lineage), `fetch`
  (`prefetch`), `build` and `test` (split at cargo's `Finished` line),
  `command`, `total`.
- `tests`: summed from cargo's `test result:` lines (absent otherwise);
  since 0.20.0 `failed_names` lists the failed tests (`test NAME ...
  FAILED`, at most 100).
- `timeline` (0.20.0): contiguous phases with wall-clock times in seconds
  to the millisecond: `queue`, `pack`, `transfer` (this client), then the
  run's `extract`, `isolation`, `toolchain`, `lineage`, `sync`, `fetch`,
  `build` and `test` (or `command` when cargo printed no `Finished`),
  `repair` and the retried `command` after a corrupted cache, `artifacts`.
  Every second of the run belongs to one phase.
- `host` (0.20.0): the build host it ran on (`name`, `kind`, `slots`, ...);
  `toolchain.rust`: the source's pinned toolchain (`file`, `channel`,
  `targets`, `components`, `installed`, `seconds`).
- `cache`: the lineage, whether it was warm, crates compiled against the
  packages in `Cargo.lock` (`hit_ratio`).
- `log_tail`: the last 80 lines, when the command did not pass.
- `artifacts`: the local paths of copied files.
- `artifacts_left_out` (0.129.0): the files that did not fit in
  `artifact_max_bytes` (`--artifact-max`), each with its `name` and `bytes`.
  The run then ends as `failed` with `dev-artifacts-too-large`, also when the
  command passed (`exit_code` stays `0`). The files that fit are copied.
- `artifacts_unmatched` (0.143.0): the `--artifact` patterns that named no
  file. The run says so on stderr too and does not fail for it. A pattern counts
  from the command's directory; `target/...` is cargo's target directory. A
  directory is not a file: use `target/report/*`.
- `memory` (0.143.0): `peak_bytes`, the most memory the run held, and
  `limit_bytes`. `source` says how it is known: `kernel` (the container's own
  peak), `sampled` (an older kernel, read twice a second) or `limit` (the run was
  killed before it could tell, so its limit stands in). The kernel's peak
  counts cached files, which it gives back when memory is short;
  `anon_peak_bytes` (sampled) is what programs really held. Absent on a native
  host: there is no container to measure.
- `host_load` (0.143.0): the machine at the `start` and the `end` of the run:
  `load1`, `load5`, `cpus`, `memory_total_bytes`, `memory_available_bytes`, and
  its memory pressure: on Linux `memory_pressure_some` and
  `memory_pressure_full` (percent of the last 10 seconds in which some or all
  work waited for memory), on macOS `memory_pressure_level`. With Docker Desktop
  it is the virtual machine's.
- `cpu` (0.145.0): `average_cores`, and `peak_cores`, the average of the busiest
  minute. A native host gives only the average.
- `ledger` (0.145.0): what the machine's ledger says of the run
  ({ref}`above <machine-ledger>`); absent when the machine has none.
- `cache.cold` (0.143.0): why the build did not start warm; see
  {ref}`below <why-a-run-was-cold>`.
- `cache.no_copy` (0.151.2): the run would have started from a copy of `lineage`,
  but there was no room: the copy takes `bytes`, and the `budget` or the `disk`
  (`limited_by`) left `room_bytes`.
- `queue` (0.143.0, docker and native hosts): how many runs were `running` and
  `waiting` before this one when it asked for a slot, the first 10 of them
  (`ahead`), and `waited_for`: the run whose end, or the hold whose release, let
  it start.
- `publish` and `published` (0.103.0): the outputs the run was asked to
  keep, their keys, and which were kept; see
  {ref}`dev-builds-publish`.

Exit codes: `0` the command passed; `1` it failed, timed out, ran out of
memory, was cancelled or the run broke; `2` refused before anything ran.

(why-a-run-was-cold)=
### Why a run was cold

`cache.cold.cause` (0.143.0) is one of:

| Cause | The run did not start warm because |
| --- | --- |
| `new` | it is the first build of this source and profile |
| `command` | the lineage was built before, but never with this command |
| `toolchain` | only lineages of another toolchain are there (`lineage` names one) |
| `other-lineage` | another run held the lineage (`lineage`) |
| `evicted` | the lineage had to go: `evicted_for` is `over-budget`, `filesystem-low` or `over-cap` (it grew too large itself), `evicted_run` the run the room was for, `evicted_at` when |
| `cleared` | `piceli dev cache clear` emptied it |
| `unfinished` | the last run in it was killed before it ended |
| `damaged` | its files were damaged and it was removed |

A run that starts from a copy of another lineage (`warm` is `"seeded"`) has a
cause too. Lineages removed before 0.143.0 left no note, so a run after them says
`new`.

## For coding agents

Development builds are what an agent should compile and test with when the
cluster has them: your laptop stays free, the builder has the cores and the
cache is warm. The owner approved them once (the `DevBuilds` declaration);
you may run as many as your task needs.

```sh
export PICELI_DEV_CLUSTER=infra.py:my_cluster PICELI_DEV_REQUESTER=agent-login
# Your working tree, as it is now: compile and test one crate.
piceli dev run --json --quiet -- cargo test -p api --lib --offline > result.json
echo "exit $?"
jq '{state, exit_code, reason, tests, durations: .durations | {queue, build, test}}' result.json
```

- Read the result, not the log: `state`, `exit_code`, `reason`, `tests`,
  `log_tail` (the last 80 lines when it did not pass). `--quiet` keeps the
  streamed log out of your context; `piceli dev logs RUN` shows more of it.
- Exit `0`: passed. Exit `1`: `dev-command-failed` is your code (fix it,
  run again); `dev-run-out-of-memory` and `dev-run-timed-out` need a smaller
  command or another profile; `dev-upload-failed`, `dev-run-failed` and
  `dev-queue-timeout` may be retried once, then reported. Exit `2`: fix the
  arguments the message names (`piceli explain CODE`).
- Keep the default `--priority agent`; integration rounds use `round`. Give
  each agent its own `PICELI_DEV_REQUESTER`: fair share is per requester.
- A sibling repository your build reads by path goes in with `--source
  NAME=PATH[@REF]`; pin it to the commit your round uses.
- Copy reports back with `--artifact target/nextest/default/junit.xml`
  (`target/...` is the run's `CARGO_TARGET_DIR`).
- Never edit the declaration, the profiles or `piceli-dev` objects, and
  never cancel another requester's run.

## Recipe: an integration round

A coordinator merges the branches agents finished into one worktree, runs
the integration tests once on the builder at the top priority, and reports:

```sh
#!/usr/bin/env bash
# int-round.sh BASE BRANCH...: merge, test on the builder, report.
set -euo pipefail
base=$1; shift
wt=$(mktemp -d)/int
trap 'git worktree remove --force "$wt" 2>/dev/null || true' EXIT
git worktree add -q -b "int/$(date +%F-%H%M%S)" "$wt" "$base"
merged=() ejected=()
for branch in "$@"; do
  if git -C "$wt" merge -q --no-ff --no-edit "$branch" >/dev/null 2>&1; then
    merged+=("$branch")
  else
    git -C "$wt" merge --abort; ejected+=("$branch")
  fi
done
status=0
piceli dev run --worktree "$wt" --priority round --requester coordinator \
  --source shared-lib=../shared-lib@"$(git -C ../shared-lib rev-parse tested)" \
  --artifact target/nextest/default/junit.xml --json --quiet \
  -- ./scripts/int-test.sh > round.json || status=$?
jq -r '"merged: '"${merged[*]:-none}"'; ejected: '"${ejected[*]:-none}"'",
       "tests: \(.state) (exit \(.exit_code)), \(.tests.passed // 0) passed, \(.tests.failed // 0) failed",
       "time: queue \(.durations.queue)s, build \(.durations.build // 0)s, test \(.durations.test // 0)s"' round.json
[ "$status" -eq 0 ] || jq -r '.log_tail[]' round.json
exit "$status"
```

The run builds the merged tree (`--worktree`) in the lineage the last round
used, so only what the merged branches changed recompiles; `--priority
round` puts it ahead of every agent's run, and `round.json` is the report:
its `tests`, `durations` and `log_tail`.

## Nix builds and a signed binary cache (0.24.0)

`piceli dev nix build ATTR` builds a flake output of your source (a NixOS
system, a disk image) as a development run on a build host with Nix, and
with `--publish` pushes it, signed, to a binary cache that hosts substitute
from. Declare a Nix profile and a host that has Nix:

```python
from piceli.infra import Bucket, BuildHost, DevBuilds, DevProfile, Infomaniak, NixCache

dev = DevBuilds(
    node=None,
    image="ghcr.io/pynenc/piceli-builder@sha256:<digest>",
    hosts=[BuildHost.docker("nix-1", context="ssh://builder@nix-1.example.net")],
    profiles=[DevProfile.for_nix(timeout="2h")],
)
cache = NixCache(
    "my-cache-1:<base64 public key>",
    bucket=Bucket("nix-cache", Infomaniak(credentials="infomaniak")),
    write_credentials="cache-s3-write",  # put and delete: builds, gc
)
```

- **Where it runs.** On a **docker** host (a NixOS machine reached with the
  container CLI's own `ssh://`, nothing else installed), a
  `DevProfile(nix=True)` run mounts the host's `/nix` read-only (the store
  and the daemon's socket) and sets `NIX_REMOTE=daemon` and, since 0.43.0,
  `NIX_CONFIG=max-jobs = auto` (the container has no `nix.conf`, so its
  client would otherwise ask the daemon to build one derivation at a time;
  a profile's own `NIX_CONFIG` in `env` replaces it): the run image needs
  only `python3` (and `git` to fetch private flake inputs), evaluation
  runs in the container, the builds in the host
  daemon's sandbox, and the store (the cache that makes the next build
  fast) is the host's own. A **native** host uses its own `nix`, and its
  run's out-link keeps the lineage's last build from garbage collection.
  Cluster nodes do not run Nix builds (`dev-nix-host-unsupported`).
- **Keys.** `piceli secrets nix-cache my-cache-1 --generate` stores the
  secret key (`0600`, never printed) and prints the public key
  `my-cache-1:<base64>` for `NixCache(public_key=)` and the hosts'
  `trusted-public-keys` (`--prompt` imports a key from `nix key
  generate-secret`). `piceli secrets s3 cache-s3-write --prompt` stores
  S3 keys that may put and delete objects (two lines on stdin): only
  `--publish` and `gc` use them. Hosts substitute with separate read-only
  keys that live in sops-nix on the host ({doc}`nix_hosts`), never in
  Piceli; the build side never reads them.

`--cluster` (or `--dev`, or `PICELI_DEV_CLUSTER`) names that `DevBuilds`
itself, or a `Cluster` that declares it as `dev=`: Nix builds need no
cluster.

```sh
# A build: the store path, and with --image the image file and its sha256
piceli dev nix build nixosConfigurations.web-1.config.system.build.openstackImage \
  --cluster infra.py:dev --image --name web-1-image --json
# Publish a commit: the plan and its digest first (exit 3), then approve it
piceli dev nix build nixosConfigurations.web-1.config.system.build.toplevel \
  --ref v1.4.0 --publish infra.py:cache
piceli dev nix build ... --approve sha256:<digest>
```

**Private flake inputs** (0.26.0). `--input NAME[=CREDENTIAL]` (repeat)
names an input of `flake.lock` that the build host fetches into its store
before the build, with a `git-token` of this machine's Piceli secrets
(`piceli secrets git-token NAME --host github.com --prompt`; default name
`git`); with `--publish`, the composition's `NixRelease` of that output
adds its own (its gate's input, its `inputs=`, the inputs that are its
`Source`s), and the plan lists them all. 0.26.2: the composition is
`--composition`, else the `--publish` module, else the `--dev` module; a
build without `--publish` of another output of the flake (an `--image`)
fetches what every `NixRelease` there covers, as the release path does. The build never sees the token; an
input that cannot be fetched refuses before the build
(`infra-nix-input-unreachable`, naming the input, its URL and the
credential). See {doc}`nix_hosts` (private flake inputs).

```sh
piceli dev nix build nixosConfigurations.web-1.config.system.build.toplevel \
  --ref v1.4.0 --publish infra.py:cache --input app=git
```

**Files of the output** (0.73.0). `--artifact PATH` (repeat) copies a file
of the built output back: a path or glob relative to the output
(`release.json`, `share/*.txt`; no absolute path, `..` or `**`). The files
land under `--artifacts-dir` and the result's `artifacts` lists each:
`path` in the output, local `file`, `bytes` and `sha256`. A path that
matches no file fails the build (`dev-nix-no-output`, exit 1, naming it).
With `--composition`, the private inputs are fetched as for any build, so
an output that needs them is built and read on the build host, never on a
machine that has no access to those inputs.

```sh
piceli dev nix build .#site --ref main --dev infra.py:dev \
  --composition infra.py --artifact release.json --json
```

The approved command builds the commit as any run: isolated, with no key
and no cloud credential. Then, **on the same host**, a separate short step
that runs no project code receives the secret key and the S3 keys on its
stdin, writes the key to a `0600` file in a private temporary directory
(removed on every exit), and runs `nix copy --to 's3://BUCKET?endpoint=...&
secret-key=FILE' PATH`: each uploaded path's narinfo is signed by the key,
so the host's store is never changed and its daemon need not trust the
user. Last, Piceli signs and uploads the **build manifest**
`piceli/NAME/COMMIT.json` (`schema: piceli.nix-build.v1`: `commit`,
`tag`, `attribute`, `store_path`, `system`, `nar_hash`, `nar_size`,
`closure_size` from `nix path-info -S`, `built_at`, `host`, `image`,
`signed_by`, and `signature`: the cache key's Ed25519 signature over the
canonical JSON of the rest). The result
(`piceli.dev-nix-build.v1`) carries the store path, `image.file`,
`image.sha256` and `image.build`, the cache URL, the public key and the
manifest; never a secret. With `--image`, the build also writes
`ARTIFACTS_DIR/NAME.image.json` (`piceli.nix-image.v1`: the image's path
relative to it, `sha256`, `format`, `bytes`, `store_path`, `commit`), which
`Image.from_build("my-image", "piceli-dev-artifacts/web-1-image.image.json")`
reads: nobody copies a checksum by hand (`infra-image-build-invalid` when
it is missing or malformed). 0.25.3: built on a docker host over SSH, the
sidecar also names that host (`built_on`: its name, context, CLI and run
image) and the image's file in its store (`store_file`), and `piceli infra
apply` uploads the image from there, not from this machine
({ref}`image uploads <image-uploads>`). The host's Nix store must still hold it: a garbage
collection in between fails the upload with `infra-image-unavailable`
before anything is created (build again, or `upload="local"`). 0.26.2: on
a docker host with `BuildHost.docker(roots_dir=...)` (see {doc}`nix_hosts`)
the build keeps the image's GC root `ROOTS_DIR/images/NAME` there until the
next build of the same `--name`, so a collection cannot take it.

**Ref pointers.** After the manifest, publishing writes a signed pointer for
the tag at the commit and for the branch `--ref` names (or `--branch NAME`):
`piceli/NAME/refs/tags/TAG.json` and `piceli/NAME/refs/heads/BRANCH.json`
(`schema: piceli.nix-ref.v1`: `ref`, `commit`, `manifest`, the manifest's
`manifest_sha256`, `store_path`, `system`, `published_at` and the
signature). `published_at` only grows, even when the publishing clock is
behind. The plan lists them. When one commit carries tags of several hosts
(`web-v1.4.0`, `api-v2.0.0`), `--tag-pattern 'web-v*'` (a `NixHost`'s
`Tag` pattern) names the tag the pointer gets: `--ref` when it is a version
tag of that pattern (another tag is refused, `dev-nix-invalid`), else the
highest version at the commit after the pattern's prefix (see
{doc}`nix_hosts`). Without it, the pointer gets `--ref` when it is a tag,
else the first tag at the commit. A host resolves its ref from them with read
access to the cache alone, no Git: see {doc}`nix_hosts`.

A host that follows a tag reads the manifest of the tag's commit and
trusts it only when `piceli.dev.nix_verify.verify_manifest(body,
public_key)` holds, and the store path's narinfo in the cache verifies with
the same key (`verify_narinfo`) with the manifest's `NarHash`: an attacker
with write access to the bucket can neither point a commit at another
closure nor forge one. `piceli.dev.nix_verify` is standard library only
(Ed25519 as in RFC 8032): a host needs neither a crypto package nor `nix`
to check.

**Retention.** `piceli dev nix gc --cache infra.py:cache` keeps the
manifests of the newest five tags (`--keep-tags`) and of the current
`main` (`--main`), every store path their closures reach (a kept closure
that shares a path with an old build keeps it), and every object younger
than `--grace` (an hour: a publish in progress); it lists the manifests,
narinfos and NAR files it would delete with a digest (exit 3) and deletes
them only with `--approve <digest>`, manifests first. Branch pointers stay
and keep the build they name; tag pointers of tags it does not keep go
first, then their manifests, so a host never finds a pointer whose build is
gone. When the repository releases several hosts by tag prefix, give each
host's pattern, `--tag-pattern 'web-v*' --tag-pattern 'api-v*'`: gc then
keeps the newest `--keep-tags` versions of each pattern (compared after its
prefix) instead of the newest tags by date, so one host's releases never
push another's out. The plan lists them under `tag_patterns`.

## Failure codes

| Code | Meaning | What to do |
| --- | --- | --- |
| `dev-command-failed` | The command exited non-zero | Read `first_error` and `log_tail`, fix, run again; with `cache.suspect`, `piceli dev cache clear --lineage NAME` |
| `dev-artifacts-too-large` | The command passed, but files that match `--artifact` do not fit in the limit (0.129.0) | Raise `--artifact-max`, or copy fewer or smaller files |
| `dev-cache-clear-failed` | `dev cache clear`'s Job ended without a result | Check its pod in `piceli-dev`; run it again |
| `dev-registry-src-damaged` | A crate's extracted source in the cargo home was damaged again after a fresh extraction, or could not be removed (0.77.0) | Check the build host's disk and memory; `piceli dev cache clear --registry-src` |
| `dev-exec-invalid` | `piceli dev exec` got no command after `--`, or an option it cannot use (0.145.0) | Correct the option the message names |
| `dev-run-timed-out` | Over the profile's `timeout` (process group killed) | Split the command or find what hangs |
| `dev-cache-over-cap` | The run's lineage grew past its cap (the budget less the rest of the cache), or grew while the cache's disk was under 15% free, and no other run held a lineage (0.53.0: while others do, the run pauses or continues instead); the run was stopped and the lineage evicted | Run again (cold); if it repeats, raise `cache_size` or `cache_budget`, or give the build host its own `BuildHost(cache_max="300Gi")` (0.48.0) |
| `dev-cache-no-room` | 0.131.0: refused before the command started: the build is expected to leave the cache's disk under 15% free, or to be larger than the cache's budget, even with every idle lineage evicted and every running run ended | Free the disk, or raise the budget it names |
| `dev-run-out-of-memory` | Killed at the memory limit; the message names it (0.138.0) | `--env CARGO_BUILD_JOBS=N` with the number it proposes, or ask for a bigger profile |
| `dev-run-failed` | The pod ended without a result or could not start | Check the image; report it |
| `dev-run-cancelled` | The Job was deleted (Ctrl-C) | Run again when wanted |
| `dev-run-client-gone` | The run's client went away; the host or queue ended the run (0.101.0) | Run again from a client that stays until the run ends |
| `dev-run-abandoned` | A queued run's client left (no mark for 5 minutes, or past its queue timeout) (0.54.0) | Run again when wanted |
| `dev-api-unreachable` | The API server did not answer the client for 5 minutes (queued) or 150 seconds (running) (0.139.0) | Check the network to it, then run again; `piceli dev status` shows what became of the run |
| `dev-queue-timeout` | No start within `--queue-timeout` | Wait or raise it |
| `dev-run-unschedulable` | The run's pod found no node for `--unschedulable-seconds`; the message has the scheduler's reason | Under disk pressure, `piceli dev cache clear`; else free capacity on the node |
| `dev-upload-failed` | The upload did not arrive intact; the message names the chunk and the cause (a dropped link after five retries, a bundle that does not apply, a commit the mirror lacks) | Run again; check `pods/exec` rights and the link |
| `dev-isolation-not-enforced` | The cluster does not enforce the NetworkPolicy; nothing ran | Report it to the owner |
| `dev-tool-missing` | The image lacks a profile tool | Use another profile |
| `dev-ref-unknown` | The commit is not in your repository | `git fetch` it |
| `dev-source-invalid` | A source is not `NAME=PATH@REF` in a Git repository | Fix the argument |
| `dev-profile-unknown` | No such profile | Use a declared one |
| `dev-run-invalid` | No command, a bad priority, `--cwd` or `--node` | Fix the argument |
| `dev-host-unavailable` | No declared build host could take the run (engine down, ssh unreachable, builder cordoned); the message names each | `piceli dev hosts`; start the engine or pass `--host` |
| `dev-host-unknown` | `--host` names an undeclared host | Use one from `piceli dev hosts` |
| `dev-host-held` | `dev hold` found the host already held (0.103.0); the message names who holds it, until when and why | Wait (`piceli dev hosts` shows the time left), ask its holder, or `dev hold --host NAME --release` |
| `dev-hold-invalid` | `dev hold` without `--for` or `--reason`, a bad duration, or `--release` with a command (0.103.0) | Pass `--for DURATION --reason TEXT`, or only `--release` |
| `dev-toolchain-invalid` | The source's `rust-toolchain.toml` or a profile's pin cannot be read | Fix the file the message names |
| `dev-toolchain-failed` | rustup (or a profile's tool) could not be installed | Check channel, targets, components or the version; runs need public HTTPS once |
| `dev-toolchain-checksum` | A profile's toolchain download does not match its published sha256 | Run again; check the network path |
| `dev-run-unknown` | No such run queued, running or recorded | `piceli dev status` |
| `dev-not-enabled` | No `DevBuilds` installed on the cluster | Ask the owner to declare it and run `cluster init` |
| `dev-nix-*` (0.24.0) | A Nix build or publish was refused or failed (`dev-nix-invalid`, `-host-unsupported`, `-cache-invalid`, `-key-invalid`, `-key-mismatch`, `-plan-changed`, `-no-output`, `-publish-failed`, `-manifest-failed`, `-gc-failed`) | `piceli explain CODE` |
