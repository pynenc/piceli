# Release candidates

```{admonition} Maturity: experimental
:class: note

Release candidates are new in 0.83.0 and may change in a minor release, with a
changelog entry. See the {doc}`roadmap` for every feature's status.
```

A **release candidate** is a commit that an environment already tested, with
its images copied to the registry paths you release from. The GitOps
controller prepares it for you: once an environment passes a commit (its deploy
run ended with every check green) and no newer commit passes for a quiet time,
it copies the images of that run, by digest, to your outside registry. The
bytes you release are the bytes that were tested.

## Declare it

```python
from piceli.infra import Candidate, CandidateCopy, Controller

controller = Controller(
    on="node-a",
    candidate=Candidate(
        environment="staging",
        quiet="30m",
        keep=5,
        copies=(
            CandidateCopy(
                component="web",
                to="oci://ghcr.io/example/shop-web",
                tag="{commit}",
            ),
        ),
    ),
)
```

- `environment`: the environment whose passed commits are candidates. With
  several sources, the first source's commit names the candidate, unless you
  set `source`.
- `source` (optional, 0.85.0): the name of the followed source whose commit
  names the candidate, for example `source="product"` for an environment that
  follows `{workspace: "main", product: "main"}`. It is the name the source has
  in the environment (the key `gitops history` lists under `sources`), not the
  name of a Python variable. That commit fills `{commit}`
  in a copy's tag, its passed commits are the ones recorded, and the commit you
  give to `candidate request` is that source's. Unset keeps the first source.
  An environment that does not follow the source is refused when the
  composition loads (`candidate-source-unknown`, naming the sources it follows).
- A copy takes the run's image of the component, whatever commit built it: an
  image whose inputs did not change since an older commit (`current_for` in
  `gitops history`) is the one the candidate copies. Nothing compares the build
  commit to the candidate's (0.86.0).
- `quiet` (default `30m`): how long no newer commit may have passed.
- `keep` (default `5`): how many of the newest candidates stay. A released
  candidate always stays.
- `copies`: one `CandidateCopy` per image. `component` is the component whose
  image of the passed run is copied; `to` is `oci://host/repository` (no tag, no
  digest); `tag` is optional and may hold `{commit}` (the first 12 characters of
  the commit). Without a tag the image is copied by digest only. A component
  and a target appear once. `copies` may be empty: the candidate is then a
  ready marker. It copies nothing and becomes `ready` after the quiet time (or a
  `request`) once the run that passed the commit is found; `digests` lists the
  image digests of that run (a component without an image is not listed).
- `credentials` of a copy names a Secret in the controller's namespace with the
  key `credentials.json`: `{"username": "...", "password": "..."}` or
  `{"token": "..."}`. The controller mounts it as a file, never as a variable.
  Without it, the copy is anonymous. The Secret may be missing when the
  controller starts: the mount is optional, so a missing Secret fails the
  candidate with `candidate-credentials-missing` (the detail names the Secret),
  never the controller.

The copies are done by the resumable copy set (`piceli.artifacts.copy_set`):
every image is copied by digest, a ledger remembers what is done, and a retry
continues where it stopped.

## States

`piceli gitops status` prints one line per candidate:

```text
candidate abc1234: ready
candidate def5678: not ready: waiting for a quiet time until 2026-11-26T10:30:00Z
candidate 0123abc: not ready: candidate-no-image (component web has no image reference)
```

| State | Meaning |
| --- | --- |
| `waiting` | The commit passed; the quiet time is not over. |
| `building` | The images are being copied. A temporary failure (a registry that does not answer; since 0.96.0 also `copy-verification-failed` and `copy-failed`, a registry still settling after a push) is tried again, 60 seconds later, then 5, 15 and 30 minutes, up to five tries. A missing credentials Secret is tried again the same way (it may be created later; a mounted Secret appears without a restart), and a `request` tries at once. |
| `ready` | Every image is copied. |
| `failed` | `reason` says why; it is not tried again until you ask. |
| `cancelled` | A newer commit passed while it was building. A request continues it from its ledger. |

Reasons: `candidate-no-image` (a component of the run has no image digest;
the detail names it; since 0.87.0 a digest without an image reference is
copied from the cluster registry, `<registry repository>/<component>@digest`), `candidate-no-component` (the run has no such component),
`candidate-run-missing` (the history no longer has the run), `candidate-copy-error`,
`candidate-credentials-missing`, and the reason the copy set reports.
The detail names the component and, since 0.96.0, the copy's own text:
for `copy-verification-failed` the check that failed and what it compared
(`web: tag abc1234def56: the target names nothing, not sha256:…`).
`candidate-superseded` is the reason of a cancelled candidate.

A newer passed commit cancels a candidate still building (the copy stops between
two images) and starts a new quiet time. The same lines are in the status
document (`piceli gitops status --json`) as `candidates`: a list of
`{commit, state, since, reason, detail, copies, released, run, passed_at,
digests}` (and `quiet_until` while waiting). `copies` maps each component to
`pending`, `copied` or `failed`.

## Commands

```console
$ piceli gitops candidate request abc1234     # start it now, no quiet wait
$ piceli gitops candidate release abc1234     # mark a ready one released
$ piceli gitops candidate list [--json]       # every candidate, newest first
```

`request` accepts a commit that passed (7 to 40 characters). A candidate that is
already building or ready is left as it is; a failed or cancelled one starts
again. `release` accepts only a ready candidate and keeps it whatever `keep`
says. All three take `--kubeconfig` and `--context`, or `--state-dir` for a local
controller.

## Protected digests

The controller keeps the newest `keep` candidates and every released one, and
forgets the others. The images of the kept candidates must survive the registry
cleanup. `piceli gitops candidate list --json` gives their digests; pass them to
the cleanup as pins:

```console
$ piceli gitops candidate list --json | jq -r '.candidates[].digests[]' > pins.txt
$ piceli artifacts retention --pin-file pins.txt
```

In code, `piceli.gitops.candidates.protected_digests(state)` returns the same set
from the controller's state.

## Prebuilt releases (0.99.0)

A candidate can also build the Nix host releases ahead of time, so the later
tag release only moves a pointer: nothing is built when you release.

```python
from piceli.infra import Candidate, Controller, NixRelease, Promotion

web_release = NixRelease(
    web,
    source=hosts,
    builder="builder-1",
    gate=Promotion(input="app", environment="staging", source="app"),
)

controller = Controller(
    on="node-a",
    candidate=Candidate(
        environment="staging",
        releases=(web_release,),
        release_branch="main",
    ),
)
```

- `releases`: the `NixRelease`s (or their names) the candidate prebuilds.
- `release_branch` (default `main`): the branch of each release's source whose
  head is prebuilt.

Once the copies are done (right away without copies), the controller reads the
head of `release_branch` in the release's source (here `hosts`). When that
head's `flake.lock` pins the gate's input (`app`) to the candidate's commit, it
asks the release's build host to build the head, push the closure to the cache
and upload its signed manifest. No tag and no pointer are written.

What the composition must hold, checked when it loads:

- each name is a `NixRelease` with a `gate` (`Promotion`) whose environment is
  the candidate's and whose source is the candidate's source;
- a name is not in both `releases` and `rehearse`.

And what your repositories must hold: the head of `release_branch` pins the
candidate's commit. Until it does, the candidate stays `building` with the
reason `candidate-release-not-pinned`; the detail names the head and the
commit it pins. Push a head that pins it and the next poll prebuilds.

Each release of a candidate has a state:

| State | Meaning |
| --- | --- |
| `waiting` | Nothing asked yet: the head pins another commit, or the gate cannot be read. |
| `building` | The build host builds it. |
| `built` | The closure and its manifest are in the cache. |
| `failed` | The build host answered `build-failed`: the candidate fails with `candidate-release-failed`, detail `RELEASE: REASON: TEXT`. |

The candidate is `ready` when every release is `built` (and every rehearsal
passed, below). A newer head that still pins the candidate's commit is
prebuilt again; a head that pins another commit leaves a built release as it
is. A superseded or cancelled candidate drops what it asked for.
`candidate request COMMIT` starts the failed parts again; built ones stay.

**What the release then does.** When the release later plans a tag (or branch)
publish of a commit a candidate prebuilt, with the same attribute, cache,
inputs and pinned commit, the plan names the prebuild (`prebuilt`: store path,
NAR (Nix archive) hash, manifest digest, candidate). The approval covers it, as it covers the
rest of the plan. The build host then checks the prebuild in the cache, signs
a manifest for the tag and moves the pointer: no build.

## Rehearsal (0.99.0)

A rehearsal deploys the prebuilt closure on a canary host and waits for its
checks before the candidate is ready.

```python
canary = NixHost("canary-1", ..., follow=Branch("canary"), cache=cache)
canary_release = NixRelease(canary, source=hosts, builder="builder-1", gate=gate)

Candidate(
    environment="staging",
    releases=(web_release,),
    rehearse=(canary_release,),
)
```

- `rehearse`: releases of rehearsal hosts. Each host must follow
  `Branch(...)`; the composition refuses another one. Its gate follows the same
  rule as in `releases`.
- The controller never publishes a `rehearse` release on its own: only its
  candidates do.

A `rehearse` release is prebuilt first, as above. Then the controller asks
the build host to rehearse it: the build host moves the rehearsal host's branch
pointer (`canary`) to the prebuilt commit, then reads the host's status until
it deployed it, failed, or 30 minutes passed. The build host answers
`nix-rehearsed`, and only the build host holding the claim may answer.

| Rehearsal | Meaning |
| --- | --- |
| `waiting` | The prebuild is not built yet. |
| `running` | The build host moved the pointer and waits for the host. |
| `passed` | The host deployed it and its checks passed. |
| `failed` | The host failed it, the wait timed out, or the build host could not start: the candidate fails with `candidate-rehearsal-failed`. |

`piceli gitops candidate list` prints one line per release under its
candidate (state, commit, store path or reason) and one per rehearsal (host,
state, checks passed). `--json` adds `releases` to each candidate:
`{name: {state, commit, build, store_path, nar_hash, manifest_sha256, reason,
detail, rehearsal}}`.

(release-runs)=
## Release runs (0.133.0)

A release often ends with several hosts, published in order: the workers first,
then the web server. A `Release` names that order, and the controller does it
as **one run**. For each host it publishes the prebuild, waits until the host
itself reports that it runs that system with its checks passed, and goes on to
the next. You approve once, at the start. Then you can close your laptop.

```python
from piceli.infra import Candidate, Controller, Publish, Release

controller = Controller(
    on="node-a",
    candidate=Candidate(
        environment="staging",
        releases=(worker_release, web_release),
    ),
)

shop = Release(
    "shop",
    candidate="staging",
    phases=[
        Publish(worker_release),
        Publish(web_release, time_limit="30m"),
    ],
)
```

- `candidate`: the environment of `Controller(candidate=)`.
- `phases`: one `Publish` per host, in order. Each names a `NixRelease` that the
  candidate prebuilds and that has no `auto_approve=True` (it would publish
  before its turn).
- `Publish(time_limit=)` (default `1h`): the time from asking for the publish to
  the host's report. When it is over, the run fails; it never waits for ever.
- `Publish(signature_limit=)` (default `24h`): the same for the time a host waits
  for its second signature.

The build host reads each host's status over SSH, as in a rehearsal. So it must
run `piceli builder serve --publish` from a composition that declares the
`Release`, and `piceli host status NAME --infra MODULE` must work there, as its
user. The controller and that build host both need Piceli 0.133.0.

### Start a run

```console
$ piceli gitops release plan shop
$ piceli gitops release start shop --commit COMMIT --approve sha256:<hash>
$ piceli gitops release wait shop
```

`plan` changes nothing. It prints the hosts in order, each one's commit, tag and
prebuilt system, and one hash. Each host must follow the prebuilt commit: push
the tags first. `start` hands the run to the controller and returns. `wait`
follows it to the end; stopping `wait` does not stop the run.
`piceli gitops release status shop` shows where it is.

These are not the commands of `piceli release`, which deploys a cluster
application without a controller.

### What the approval covers

The hash covers the candidate's commit, the order, and the whole publish plan
of each host: commit, tag, cache and prebuilt system. It also covers each step
and check in full (command, build host, names of the secrets, records, time
limit and commit), what follows a failed check, and the system a host would go
back to. When a host's turn comes,
the controller makes that host's plan again. It publishes only when the plan
is exactly the approved one. Anything else stops the run and waits for you: a
newer tag, another system, a changed declaration, a candidate that is gone, or a
plan it cannot make.

Starting a run needs the same rights as `piceli gitops approve`: both write
to the controller's request inbox. The run records who approved it (`--by`), and
each publish records the run.

While a run is going, no other run may publish one of its hosts
(`gitops-release-running`).

### When a run stops

| State | Meaning | What to do |
| --- | --- | --- |
| `running` | It publishes a host, or waits for the host's report. | Nothing. |
| `waiting` for `signature` | A host with `second_key=` waits for its {ref}`second signature <nix-host-second-signature>`. | Run the `piceli host countersign` command it prints. The run then goes on by itself. |
| `waiting` for `approval` | A plan was not the approved one, nobody knows how a step ended, or a host has no way back. Nothing more was done. | Read the reason, then `resume`, or start a new run. |
| `failed` | A publish, a host, a step or a check failed, or a time limit passed. | Fix it, then `resume`. |
| `done` | Every host runs the release. | Nothing. |

```console
$ piceli gitops release resume shop
```

`resume` goes on at the host where the run ended. Finished hosts are not
published again. It needs no approval when what is left is what you approved.
When something changed, it prints the new plan and hash, and exits with 3 until
you give `--approve`.

The approval ends with the run. After a run failed or stopped, `piceli gitops sync`
of one of its hosts asks a person for approval, as any other publish.

A run survives a restart of the controller, and never publishes a host twice.
The alarms `release-failed` and `release-waiting` ({doc}`gitops`) tell you when
it needs you. `piceli gitops history shop` lists the runs, and
`piceli gitops show RUN` shows one.

### Steps between hosts (0.135.0)

A phase can also be a `Step`: a command that runs on a build host between two
publishes, for example to upload a client once the workers run.

```python
from piceli.infra import Publish, Release, Step

shop = Release(
    "shop",
    candidate="staging",
    phases=[
        Publish(worker_release),
        Step(
            "client",
            command=["./scripts/publish-client.sh"],
            builder="builder-1",
            secrets=["store-token"],
            timeout="10m",
        ),
        Publish(
            web_release,
            check=Step(
                "pages",
                command=["./scripts/check-pages.sh"],
                builder="builder-1",
                timeout="5m",
            ),
            on_failed_check="rollback",
        ),
    ],
)
```

It is the `Step` of a candidate, with the same options, environment, secrets
and hidden secret values ({ref}`below <candidate-steps>`). Two things differ:

- `records` and `push` may be left out, both together. Then the step commits
  nothing, and the files it changed are thrown away.
- It runs at the commit the candidate was prebuilt from. With another `source`
  or `branch`, it runs at the commit that was the head when you made the plan.
  A branch that moves later changes nothing.

When a step pushes records to a branch that a later host follows, the run still
publishes the commit you approved. After the run, that host sees the pushed
commit as new and asks for approval as usual.

### A check after a publish (0.135.0)

`Publish(check=Step(...))` runs a command once the host has reported that it
runs the release. The run goes on only when the command exits with 0. A check
has no `records`.

A check that fails, or runs past its `timeout`, fails the run. By default the
host keeps the release, and the alarm tells you. Piceli never goes back unless
you ask for it with `on_failed_check="rollback"`.

A check that could not run at all, for example because a secret is missing, says
nothing about the release. It fails the run too, but never takes the host back.

### Going back (0.135.0)

With `on_failed_check="rollback"`, the build host then does what
`piceli host rollback` does: the host switches to the system it ran before.
`piceli gitops release plan` shows which one, for example
`back to web-v1.0.0@1a2b3c4d5e6f`, and the approval covers it.

- The run goes back only when the host runs exactly this release, and its
  previous system is exactly the one in the plan.
- Only that host goes back. Earlier hosts and steps stay as they are.
- The run still ends as `failed`. The alarm comes when going back starts, and
  again when it is over.
- The host is then held at the old system. `piceli host unpin NAME` lets it
  follow releases again. Do that before `resume`: the run then waits for the
  host to take the release, and runs the check again.
- It may take 30 minutes. If it fails, the phase says `rollback-failed` and the
  reason is `gitops-release-rollback-failed`. Look at that host at once.

Sometimes there is no way back: Piceli published no earlier system for the
host, or the host has a `second_key=`, whose signature only a person can give.
The plan says so before you approve. If the check then fails, the run stops and
waits for you (`gitops-release-rollback-unavailable`).

### A step runs once (0.135.0)

A step can send a mail or upload a file, so Piceli never runs one twice by
itself. This is the rule:

| What happened | What the run does |
| --- | --- |
| The controller restarted | It goes on. The answer of the build host still counts. |
| No build host took the step for an hour | The run fails. |
| The step failed | The run fails. `resume` runs the step again. |
| A build host took it and never said how it ended | The run stops (`gitops-release-step-unknown`). Look at what the step did. `resume` runs it again from the start. |
| The step finished, and a later phase failed | `resume` does not run it again, unless you changed the step. Then it asks for approval first. |

Checks follow the same rule. A host that finished is not checked again.

### What steps and going back need (0.135.0)

- The controller and the build hosts run Piceli 0.135.0. An older controller
  does not accept the new composition, and the `release` commands say so.
- The build host runs `piceli builder serve` from the same commit of the
  composition as the controller. It takes the command from its own copy. When
  the two differ, it does not run the step.
- For going back, its user on the host is root, or may use `sudo` without a
  password.

## Not in this release

Nix closure candidates, a macOS build host, records-only paths and an upgrade
environment are not part of 0.83.0.

(candidate-steps)=
## Steps (0.99.0)

A candidate's prebuild starts from the head of `release_branch` only once
that head's `flake.lock` pins the candidate's commit. Steps make that commit
without a person: a command runs on a build host, and Piceli commits and
pushes the files it changed (release signatures, build records, the
`flake.lock` pin).

```python
hosts = Source(
    "https://github.com/org/hosts.git",
    records=["config/release-signatures/**", "flake.lock"],
)

Candidate(
    environment="staging",
    releases=(web_release,),
    steps=(
        Step(
            "sign",
            command=["./scripts/sign-release.sh"],
            builder="builder-1",
            secrets=["signing-key"],
            records=["config/release-signatures/**", "flake.lock"],
            timeout="30m",
            push="git-write",
        ),
    ),
)
```

- `name`: the step's name (a DNS label), unique in the candidate.
- `command`: the command and its arguments, run without a shell.
- `builder`: the build host that runs it.
- `secrets`: names of Piceli secrets on that build host.
- `records`: the paths the step may change (glob patterns, at least one;
  `*` stays in one folder, `**` spans folders).
- `timeout`: how long the command may run (default `30m`).
- `source`: the source it commits to (default: the source of the
  candidate's releases). The composition refuses a source without
  `Source(records=)`.
- `branch`: the branch it commits to (default: `release_branch`).
- `push`: the name of the build host's Git write credential.

Steps run in order, once the copies are done and before the prebuilds. A
failed step stops the later ones and fails the candidate
(`candidate-step-failed`). `piceli gitops candidate request COMMIT` runs it
again.

The records are one slot on the branch: each candidate's steps overwrite
the last ones. So once a newer candidate has run, an older ready one no
longer has a head to release from. `piceli gitops candidate request
COMMIT` on that older candidate runs its steps again on the current head
(0.110.0); its prebuilds follow, since the new head pins it. Its image
copies stay. A candidate's records no longer stand when the last head read
pins a release's gate input to another commit, or when another candidate's
step of the same name pushed records after its own. Without a request
nothing moves, so candidates never take the branch back and forth on their
own; on a candidate whose records stand, the request changes nothing.

### What the command gets

It runs in a checkout of the branch's head, with a clean environment:

- `PATH` and `HOME` of the build host;
- `PICELI_CANDIDATE_COMMIT`: the candidate's commit;
- `PICELI_CANDIDATE_FILE`: a JSON (JavaScript Object Notation) file, removed
  when the step ends:
  `{"schema": "piceli.candidate.v1", "commit", "environment", "copies":
  [{"component", "target", "digest"}]}`;
- each secret as `PICELI_SECRET_<NAME>`, upper case, `-` and `.` as `_`
  (`signing-key` is `PICELI_SECRET_SIGNING_KEY`).

Every secret value is replaced by `***` in the log tail Piceli keeps. A
command past its timeout is stopped with everything it started
(`candidate-step-timeout`).

### What Piceli commits

- Every changed path must match the step's `records` and the source's
  `Source(records=)`, so the commit starts no run. Any other change fails the
  step (`candidate-step-unrecorded-change`, naming up to 5 paths), and
  nothing is pushed.
- No change: the step is done, with no commit.
- Otherwise one commit by `Piceli <piceli@users.noreply.example>`, message
  `candidate <commit>: <step>`, pushed to the branch, never forced.
- When the branch moved meanwhile, the commit is put on the new head once
  and pushed again. If that fails too, the step fails
  (`candidate-step-push-rejected`).
- The next step starts from the pushed commit. The prebuild starts from the
  new head once it pins the candidate's commit.

### What the build host needs

- Its own composition declares the step: `piceli builder serve` loads the
  cluster module itself and takes the command, the secrets and the record
  paths from there, never from the controller's request. A step its own
  composition does not declare is not claimed.
- The secrets, in its Piceli secrets (`piceli secrets ...`, or `piceli
  secrets restore` of a backup).
- A Git token with write access to the source, as a `git-token`:
  `piceli secrets git-token git-write --host github.com --prompt`. Git reads
  it through `GIT_ASKPASS`, over HTTPS on that host only; it never reaches
  the command, a command line or the log.

`piceli gitops candidate list` shows each step: done (with the commit it
pushed, or no change), running, waiting, or failed (with its reason and log
tail). `--json` adds `steps` to each candidate: `{name: {state, commit, files,
reason, detail, at, log_tail}}`.
