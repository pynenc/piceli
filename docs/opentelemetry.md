# OpenTelemetry from the GitOps controller

```{admonition} Maturity: experimental
:class: note

The controller's OpenTelemetry is new in 0.16.0. Span, event, attribute and
metric names may change in a minor release, with a changelog entry. See the
{doc}`roadmap` for every feature's status.
```

The composition controller ({doc}`gitops`) can send what it does to an
OpenTelemetry Collector, or any backend that accepts OTLP: **one trace per
deploy** with a span per stage, **events** (log records) for approvals,
rollouts, rollbacks, failed checks, failed builds and stops, and **metrics**
for run durations, results, builds, checks and the controller's heartbeat.
A dashboard can then place a deploy marker on the workloads a run changed,
show where its time went, and alert on failures or a silent controller.

It is **off unless you configure it**, it **never blocks or fails a
deploy**, and it **never exports a secret**. The names follow the
[OpenTelemetry semantic conventions](https://opentelemetry.io/docs/specs/semconv/)
**v1.43.0** (CI/CD, VCS, deployment, Kubernetes and events); where no
convention exists the attribute is `piceli.*`.

For `piceli deploy` and `piceli release` on a laptop or in CI, see
{doc}`deploy_events` (a different, SDK-free export of one run).

## Turn it on

Declare where to send it on the controller of the composition's cluster:

```python
from piceli.infra import Cluster, Controller, Otlp

cluster = Cluster(
    "my-cluster",
    api="https://10.0.0.1:6443",
    credentials="my-cluster",
    controller=Controller(
        on="node-a",
        telemetry=Otlp(
            "https://collector.observability:4317",
            protocol="grpc",  # or "http/protobuf" (port 4318)
            headers_secret="otlp-auth",  # optional: auth headers
            ca_secret="otlp-ca",  # optional: the endpoint's CA
        ),
    ),
)
```

Then create the Secrets in the controller's namespace (`piceli-system` by
default) and run `piceli gitops enable` as usual (plan, then approve):

```sh
# One key per header; the value is read from a file, never typed on the command line.
kubectl -n piceli-system create secret generic otlp-auth \
  --from-file=authorization=./otlp-authorization.txt   # e.g. "Bearer <token>"
kubectl -n piceli-system create secret generic otlp-ca --from-file=ca.crt=./ca.crt
piceli gitops enable infra.py …                         # plan, then --approve HASH
```

| `Otlp(...)` | Meaning |
| --- | --- |
| `endpoint` | `https://host:4317` (gRPC) or `https://host:4318` (HTTP; Piceli appends `/v1/traces`, `/v1/logs`, `/v1/metrics`). No credentials, query or fragment. |
| `protocol` | `"grpc"` (default) or `"http/protobuf"`. |
| `headers_secret` | A Secret whose keys are header names and values header values (`authorization`). Mounted read-only into the controller at `/var/run/piceli-gitops/otlp-headers`. |
| `ca_secret` | A Secret with `ca.crt`, the CA that signs the endpoint's certificate (mounted at `/var/run/piceli-gitops/otlp-ca`). |
| `insecure` | `True` to send without TLS to an `http://` endpoint (an in-cluster Collector). Plain `http://` is refused without it, except on loopback. |
| `ca_file` | A CA file on the machine that exports, for a merge train ({ref}`train-telemetry`). The controller refuses it: give it `ca_secret` instead. |

`gitops enable` puts the setting in the controller's configuration (only
when it is set, so the configuration hash of a controller without telemetry
does not change) and mounts the Secrets; their values never enter the
configuration, the plan, a log line or an attribute. A changed setting rolls
the controller. An invalid one is refused with `cluster-invalid` when the
composition is imported.

Without `Controller(telemetry=...)`, the standard variables configure it
when the controller's environment has them (`OTEL_EXPORTER_OTLP_ENDPOINT`
or a per-signal `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` /
`_LOGS_ENDPOINT` / `_METRICS_ENDPOINT`, with `OTEL_EXPORTER_OTLP_PROTOCOL`,
`_HEADERS`, `_CERTIFICATE`, `_TIMEOUT` read by the OpenTelemetry SDK; the
protocol defaults to `http/protobuf`). This is for `piceli gitops run`
outside the cluster. `OTEL_SDK_DISABLED=true` turns telemetry off either
way.

The controller image includes the `telemetry` extra (the OpenTelemetry SDK
and its OTLP gRPC and HTTP exporters). Installing Piceli yourself:
`pip install "piceli[telemetry]"`.

## Traces

**One trace per pipeline run**: one environment's deploy of one revision,
from the step that starts it to its result. A run that waits for an
approval stays open: the approval wait is a span of it, and the deploy after
the approval continues the same trace. A run whose build a build host
still builds stays open the same way (0.74.0): the steps that find the
build in progress end no run, and the step after the delivery continues
the same trace. A retry after a failure is a run of its own
(`piceli.run.attempt`). A newer revision arriving while a run waits for its
approval or its build closes it as `superseded` (`cancellation`, status
unset, its unfinished builds `cancellation`).

| Span | Kind | Parent | When |
| --- | --- | --- | --- |
| `SYNC <composition>/<env>` | SERVER | — | The run (`cicd.pipeline.action.name = SYNC`). |
| `build <image>` | INTERNAL | root | Each image built or mirrored (`cicd.pipeline.task.type = build`). |
| `approval wait` | INTERNAL | root | From the plan asking for approval to `piceli gitops approve` (or the UI). |
| `plan` | INTERNAL | root | The deploy's plan stage. |
| `restore point` | INTERNAL | root | Restore points (`RestorePoints`) taken before the rollout. |
| `pre-rollout` | INTERNAL | root | Pre-rollout and upgrade checks ({doc}`pre_rollout_checks`). |
| `apply` | INTERNAL | root | The release applied. |
| `prune` | INTERNAL | `apply` | Objects the release no longer declares, deleted (only when there were). |
| `checks` | INTERNAL | root | The post-deploy checks (`cicd.pipeline.task.type = test`). |
| `check <name>` | INTERNAL | `checks` | One check: its outcome and, when it failed, its detail line. |
| `rollback` | INTERNAL | root | The previous release re-applied after failed checks. |
| `STOP <composition>/<env>` | SERVER | — | A named environment stopped (or a branch environment stopped when idle). |
| `START <composition>/<env>` | SERVER | — | A stopped environment started. |
| `TEARDOWN <composition>/<env>` | SERVER | — | A branch environment removed (or a placement leaving a cluster). |

A span's status is `OK` when its task succeeded, `ERROR` (with the error
code as message) when it failed, and unset for a skipped stage or a
cancelled run or build. Only a build that failed carries
`error.type = component-build-failed`, or `build-timed-out` when a step
reached its time limit (0.146.0).

### Times

Every start and end of a deploy's spans is a recorded time, never an estimate:

- `plan`, `restore point`, `pre-rollout`, `apply` and `checks`: the run
  journal's `started_at` and `finished_at` of that stage;
- `build <image>`: the controller's clock when it started the build Job and
  when the image came back (one Job builds several images, so they share
  its start); a build entry's own `started_at` / `finished_at` win when the
  record has them. A build that waited for a build host is one span from
  the first step that asked for it to its end (the start of the step that
  found it delivered);
- `approval wait`: when the plan asked and when the approval arrived;
- `check <name>`: laid out from the `checks` stage's start in the order the
  checks ran, each as long as its recorded duration;
- `rollback` and `prune`: the journal's own `started_at` / `finished_at`
  of the rollback (in the checks stage's output) and of the prune (in the
  apply's execution). A journal without them (written before 0.16) gives
  the rollback the rest of the `checks` stage after the last check, and the
  prune the `apply` window;
- the root: from the start of the run's first step to the end of its last.

### Root span attributes

| Attribute | Value |
| --- | --- |
| `cicd.pipeline.name` | `<composition>/<env>`. |
| `cicd.pipeline.run.id` | `<env>/<run>` (unique; also in event ids). |
| `cicd.pipeline.action.name` | `SYNC`. |
| `cicd.pipeline.result` | `success`, `failure` (also rolled back), `error` (interrupted), `cancellation` (superseded). |
| `piceli.deploy.result` | `success`, `failure`, `rolled-back`, `interrupted`, `superseded`. |
| `error.type` | The registered error code when it did not succeed (`pipeline-checks-failed`, `component-build-failed`, `controller-restarted`, …). |
| `deployment.environment.name` | The environment. |
| `deployment.id`, `deployment.status` | `<env>/<run>`; `succeeded` or `failed`. |
| `cicd.worker.name`, `cicd.worker.id` | `piceli-controller`; its pod name. |
| `vcs.ref.head.revision`, `vcs.ref.head.name`, `vcs.ref.head.type`, `vcs.repository.name` | The first source (by name): its commit, branch or tag name, `branch` or `tag`, and its name. |
| `piceli.sources`, `piceli.source.revisions`, `piceli.source.refs` | Every source of the revision, sorted by name, with its commit and followed ref at the same index. |
| `piceli.trigger`, `piceli.trigger.kind` | What started it (`push web/main@…`) and its kind: `push`, `tag`, `promote`, `sync`, `start`. |
| `piceli.approval.via` | Who approved: `policy`, `cli` or `ui`. |
| `piceli.approval.violations` | On `approval wait` (0.147.0): what the plan had outside the approval policy, a list such as `drift StatefulSet/db (also written by kubectl-set)`. |
| `piceli.approval.rules` | On `approval wait` (0.147.0): the rules alone (`drift`, `delete`, `max_objects`), to count waits by their cause. |
| `piceli.release.id`, `piceli.plan.hash` | The release applied; the approved plan hash. |
| `piceli.image.digests` | `name=sha256:…` per component. |
| `piceli.run.attempt`, `piceli.run.kind` | The attempt of this revision; `deploy`, `stop`, `start_owner`, `teardown`. |
| `k8s.namespace.name` | The environment's namespace. |
| `k8s.deployment.name`, `k8s.statefulset.name` | The Deployment or StatefulSet the run created or changed, when it is one. |
| `piceli.k8s.deployments`, `piceli.k8s.statefulsets` | All of them. |
| `piceli.cluster` | The cluster of a placement, for an environment on several clusters. |

Stage spans carry `cicd.pipeline.task.name`, `cicd.pipeline.task.run.id`,
`cicd.pipeline.task.run.result` (`success`, `failure`, `error`, `skip`,
`cancellation`), `piceli.stage`, `error.type` and the run's
`cicd.pipeline.name`, `cicd.pipeline.run.id`,
`deployment.environment.name` and `k8s.namespace.name`. Build spans add
`piceli.image`, `piceli.image.digest` and, when a build made the image,
`piceli.build.id` and `piceli.build.host` ({ref}`below <image-build-traces>`);
`cicd.pipeline.task.type` is `build` on builds and `test` on pre-rollout and
checks. No stage has the type `deploy` (0.144.0): one release is one deployment,
and its root span is the one to count. Check spans add `piceli.check.name`,
`piceli.check.type`, `piceli.check.attempts` and, when failed,
`piceli.check.detail` (its short detail line, at most 300 characters);
`rollback` adds `piceli.rollback.from`, `.to` and `.state`; `prune` adds
`piceli.pruned` (`Kind/name`) and `piceli.pruned.count`; `apply` adds the
`k8s.*` workloads and `piceli.release.id`.

(image-build-traces)=
## Image builds

A build often makes several images: one compile, five images. So each build
is a trace of its own (0.142.0), and the `build <image>` spans of the
deploys that waited for it have a span link to its root. Count compile time
on the build's trace, never on `build <image>`: those five spans cover the
same work.

This covers builds on a build host (`piceli builder serve`) and in-cluster
build Jobs. A build is sent when it ends, once, also when several
environments waited for it.

| Span | When |
| --- | --- |
| `BUILD <composition>` | The build, from when it was asked for to its end. |
| `queue` | Asked for, until a host claimed it (a Job: until its container started). |
| `fetch` | The host fetched the sources and prepared the build. |
| `shared-N`, `command-N`, `image-NAME`, … | One step of the build, for one platform. |
| `wait` (0.149.0) | A step waited for a development run that was making its output ({ref}`why <host-builds-reuse-wait>`). `piceli.build.wait.step` names the step. |
| `deliver` | After the last step: pushes, symbols. |

Every one of them carries `piceli.build.id`, `piceli.build.host` (the build
host, or the node of the Job; also as `cicd.worker.name`), `cicd.pipeline.name`
(`<composition>/build`) and `cicd.pipeline.run.id` (the build's id).

| Attribute of the root | Value |
| --- | --- |
| `cicd.pipeline.result` | `success`; `failure`: one of the build's own commands failed; `error`: the machine did (out of memory, the container engine, a fetch, a push); `timeout`; `cancellation`. |
| `error.type` | `command-failed`, `killed` (exit code 137, what a memory limit does), `timeout`, `build-engine`, `build-source`, `build-failed`. |
| `piceli.build.builder` | `host` or `cluster-job`. |
| `piceli.build.platforms`, `piceli.build.images`, `piceli.image.digests` | What it built. |
| `piceli.build.environments` | The environments that waited for it. |
| `piceli.build.queue.wait` | Seconds in the queue. |
| `piceli.build.steps`, `piceli.build.steps.reused` | How many steps it had, and how many a stored output replaced. |
| `piceli.build.failed_step`, `piceli.build.stage` | Where it failed. |
| `piceli.build.stopped_step` (0.143.0) | The step a dropped build was stopped in. |
| `piceli.build.dropped`, `piceli.build.dropped_at`, `piceli.build.stop.seconds` | A build nobody wanted any more: why (`replaced` by a newer commit, `cancelled`, `settled`: its environment waits for nothing, `unasked`), since when, and how long it still held the host. |
| `piceli.sources`, `piceli.source.revisions` | The commits it was built from. |

| Attribute of a step | Value |
| --- | --- |
| `cicd.pipeline.task.name`, `cicd.pipeline.task.run.result` | `command-1`; the same results as above. |
| `piceli.build.step.kind` | `shared`, `command`, `image`, … |
| `piceli.build.platform` | `linux/amd64`, …; `any` for a shared command. |
| `piceli.build.step.tool`, `piceli.build.step.seconds`, `piceli.build.step.exit_code` | What ran, how long, how it ended. |
| `piceli.build.step.reuse`, `piceli.build.step.reuse.name` | `reused` (a stored output replaced the command) or `built`; empty for a command that stores nothing. |
| `piceli.build.step.waited.for`, `.seconds`, `.outcome` (0.149.0) | The development run whose output the step waited for, how long, and what that gave: `taken` (it took the output), `maker-ended` (the run ended without it, so the step built it), `gave-up` (the wait reached its limit) or `not-copied`. Also on the `wait` span. A step that built starts after its wait. |

0.143.0 adds what the machine did to the build. These attributes are only
there when they were measured or known:

| Attribute of the root | Value |
| --- | --- |
| `piceli.build.memory.peak_bytes`, `.anon_peak_bytes`, `.limit_bytes`, `.source`, `.shared`, `.step` | The step that held the most memory, and which one it was. |
| `piceli.build.host.load.start.*`, `piceli.build.host.load.end.*` | The machine when the build began and ended: `load1`, `load5`, `cpus`, `memory_total_bytes`, `memory_available_bytes`, `memory_pressure_some`, `memory_pressure_full` (percent of the last 10 seconds in which some, or all, of its work waited for memory). |
| `piceli.build.cpu.average_cores`, `piceli.build.cpu.peak_cores` | (0.145.0) The cores the build used, on average and in its busiest minute. |
| `piceli.ledger.*` | (0.145.0) What its machine's ledger says of it, for a build on a build host ({ref}`the names <ledger-attributes>`). |
| `piceli.build.cache.evicted`, `.evicted_units`, `.evicted_for`, `.freed_bytes` | What the check before the build removed from the build cache: how many parts, which, why (`over-budget`, `filesystem-low`) and how much. |
| `piceli.build.cache.trimmed_units`, `.trimmed_bytes` | Old cargo output removed inside parts that stayed. |
| `piceli.build.cache.fs_low`, `.fs_free_bytes`, `.over_budget`, `.used_bytes`, `.max_bytes` | The cache and its disk after that check. |
| `piceli.build.queue.class` | `deploy`, or `later`: no deploy waits for it. |
| `piceli.build.queue.ahead.count`, `.ahead.running`, `.ahead.builds` | The builds already there when it was asked for: how many, how many of them a host was building, and the first 16 (id, kind, state, host). With several build hosts, not each of them delayed it. |
| `piceli.build.queue.waited_for.kind` (`build` or `hold`), `.build` (its id), `.hold` (its reason), `.requester` (who held it), `.ended_at` | What kept its host busy last while it waited. Empty: neither did. |
| `piceli.build.takeover.job_seconds` | The host took the build over from its Job in the cluster ({ref}`which it does only when that is sooner <build-host-takeover>`): how long that Job had run, which is the work that was lost. |

| Attribute of a step | Value |
| --- | --- |
| `piceli.build.step.memory.peak_bytes` | The most memory the build's container held during the step, with the file cache. |
| `piceli.build.step.memory.source` | `kernel`: the kernel's own peak (`memory.peak`). `sampled`: the step stayed under an earlier step's peak, so this is the highest of two readings per second. |
| `piceli.build.step.memory.anon_peak_bytes` | The part programs allocated, which the kernel cannot give back; read twice per second. |
| `piceli.build.step.memory.limit_bytes` | The container's memory limit, when it has one. |
| `piceli.build.step.memory.shared` | Other steps ran at the same time in the same container: the number is theirs together. |
| `piceli.build.step.cache.cold.cause` | On the first command of a target directory that was empty: `evicted` (with `piceli.build.step.cache.cold.evicted_for` and `.evicted_at`), or `new`: this cache has no record of removing it, so it was never built here or a person removed it. |

Memory is measured for commands and image steps, on a build host and in a
build Job, with cgroups version 2 and Linux 5.19 or newer for the kernel's
peak. The host's load is read inside the container and is the machine's; with
Docker Desktop, that of its virtual machine. A build Job has no
`piceli.build.queue.*`: Kubernetes places it. A build that was stopped has no
load and no cache attributes, as its container ended before it could tell.

The minutes of compile per platform of each build are then one query on the
spans, with no join (here for a table with the attributes as a map):

```sql
SELECT attributes['piceli.build.id']       AS build,
       attributes['piceli.build.platform'] AS platform,
       sum(duration_seconds) / 60          AS minutes
FROM spans
WHERE attributes['piceli.build.step.kind'] IN ('command', 'shared')
GROUP BY 1, 2
```

Steps of different platforms can run at the same time, so their sum can be
longer than the build.

A build that was dropped has the steps it had finished, and the one it was
stopped in with the result `cancellation` (0.143.0; none when its build host
or its builder image is older).

Not sent: a build whose host disappeared and never answered, an in-cluster
Job that a newer commit replaced, and images a merge train had already built.
A builder image before 0.142.0 does not say when its first step started: the
steps are then placed from the build's start. One before 0.78.0 gives no
start for each step: they are laid out one after the other and carry
`piceli.build.step.start_estimated`.

## Events

Events are OpenTelemetry log records with an event name (the
`EventName` field of OTLP log records) and a short display body, emitted
when they happen and correlated to the run's trace and to the span they
belong to. Severity is `INFO`, or `ERROR` for failures.

| Event | Span | Attributes (besides the common ones) |
| --- | --- | --- |
| `piceli.controller.started` | — | `piceli.controller.version` |
| `piceli.deploy.started` (0.17.0) | root | `piceli.run.attempt`, `piceli.trigger`, `piceli.trigger.kind` |
| `piceli.deploy.stage` (0.17.0) | the stage's span | `piceli.stage` (`prerollout`, `backup`, `plan`, `apply`, `checks`), `piceli.stage.result`, `error.type`; stamped when the stage finished |
| `piceli.deploy.retry` (0.17.0) | root | `piceli.run.attempt` (the attempt that failed), `error.type`, `piceli.retry.at`, `piceli.retry.in_seconds` |
| `piceli.deploy.finished` (0.17.0) | root | `piceli.deploy.result`, `piceli.run.attempt`, `error.type` |
| `piceli.deploy.approval.required` | `approval wait` | `piceli.plan.hash`, `piceli.approval.violations`, `piceli.approval.rules` |
| `piceli.deploy.approved` | `approval wait` (cli, ui) or root (policy) | `piceli.approval.via`, `piceli.plan.hash` |
| `piceli.deploy.rolled` | `apply` | `piceli.components` (rolled), `piceli.image.digests`, `piceli.release.id`, `k8s.deployment.name`, `k8s.statefulset.name`, `piceli.k8s.*` |
| `piceli.deploy.pruned` | `prune` | `piceli.pruned` |
| `piceli.deploy.checks.failed` | `checks` | `piceli.checks.failed` (names), `piceli.checks.detail` (`name: detail`), `error.type` |
| `piceli.deploy.rollback` | `rollback` | `piceli.rollback.from`, `piceli.rollback.to` (releases), `piceli.rollback.state` |
| `piceli.build.waiting` (0.74.0) | root | Once per run, when its build waits for a build host: `piceli.build.images`, `piceli.build.waiting_for` |
| `piceli.build.failed` | `build <image>` | `piceli.build.images`, `piceli.build.log_tail` (the last 80 lines, 20 before 0.17.0, redacted as the build log is), `piceli.build.kept_job`, `error.type` |
| `piceli.environment.stopped` | `STOP …` | `piceli.stop.reason` (`declared`, `requested`, `idle-stop`), `piceli.stop.via` |
| `piceli.environment.started` | `START …` | — |
| `piceli.deploy.interrupted` | root | `error.type = controller-restarted` |
| `piceli.release` (0.38.0) | root | The release marker of a deploy that applied a release (and of a published `NixRelease`): `deployment.id`, `deployment.status`, `service.version`, the window and the previous release; see {doc}`deploy_events` |

Common attributes: `piceli.event.id`, `cicd.pipeline.name`,
`cicd.pipeline.run.id`, `deployment.environment.name`,
`k8s.namespace.name`, `piceli.cluster`.

**`piceli.event.id`** is stable: `<cluster>:<env>/<run>:<what>` (for
example `my-cluster:main/20261004T101500123Z:rolled:1`;
`<cluster>:controller/<start>:started` for the controller). An event sent
again carries the same id, so a backend can drop the duplicate.

## Metrics

| Metric | Type | Unit | Attributes |
| --- | --- | --- | --- |
| `cicd.pipeline.run.duration` | Histogram | `s` | `cicd.pipeline.name`, `cicd.pipeline.run.state` (`pending`: waiting for an approval; `executing`), `cicd.pipeline.result`, `piceli.deploy.result`, `deployment.environment.name` |
| `cicd.pipeline.run.active` | UpDownCounter | `{run}` | `cicd.pipeline.name`, `cicd.pipeline.run.state`, `deployment.environment.name` |
| `cicd.pipeline.run.errors` | Counter | `{error}` | `cicd.pipeline.name`, `error.type`, `deployment.environment.name` |
| `cicd.worker.count` | UpDownCounter | `{worker}` | `cicd.worker.state` (`available`, `busy`): the controller |
| `piceli.build.duration` | Histogram | `s` | `piceli.image`, `piceli.build.result`, `deployment.environment.name` |
| `piceli.check.runs` | Counter | `{check}` | `piceli.check.name`, `piceli.check.result` (`passed`, `failed`), `deployment.environment.name` |
| `piceli.deploy.approval.wait` | Histogram | `s` | `cicd.pipeline.name`, `deployment.environment.name` |
| `piceli.deploy.queue.wait` | Histogram | `s` | time from a wanted revision to its deploy step; `cicd.pipeline.name`, `deployment.environment.name` |
| `piceli.deploy.queue.size` | Gauge | `{run}` | environments due for a deploy step |
| `piceli.deploy.last_success.age` | Gauge | `s` | seconds since the environment's last successful deploy; `deployment.environment.name` |
| `piceli.controller.heartbeat` | Gauge | `s` | Unix time of the controller's last heartbeat |
| `piceli.controller.heartbeats` | Counter | `{heartbeat}` | — |

The heartbeat comes from a background thread every 15 seconds, so it keeps
ticking while a step runs for minutes (a long build): alert when
`piceli.controller.heartbeats` stops increasing. Metrics are exported every
30 seconds.

The resource of every signal: `service.name = piceli-controller`,
`service.version`, `service.namespace = piceli`, `service.instance.id` (the
pod), `k8s.cluster.uid` (the `kube-system` namespace's UID, when the
controller may read it), `k8s.cluster.name` (the composition's cluster) and
`piceli.controller.namespace`.

## Development runs

With development builds (0.18.0, {doc}`dev_builds`), the controller runs
their queue and sends each finished run as its own trace:

- root span `DEV <profile> <requester>` (from the run's creation to its
  end; status `OK` when it passed, unset when it was cancelled, otherwise
  `ERROR`), with `piceli.dev.run`,
  `piceli.dev.requester`, `piceli.dev.priority`, `piceli.dev.profile`,
  `piceli.dev.state`, `piceli.dev.exit_code`, `error.type`,
  `piceli.dev.queue.wait` (seconds), `piceli.dev.cache.lineage`,
  `piceli.dev.cache.warm`, `piceli.dev.cache.crates_compiled`,
  `piceli.dev.cache.hit_ratio`, `piceli.dev.tests.passed` and
  `piceli.dev.tests.failed`;
- child spans `queue` (created to started) and, one after the other from
  the start, `sync`, `fetch`, `build` and `test` (their durations as the run
  measured them). A run that ended in the queue has only `queue`;
- (0.142.0) on every span the OpenTelemetry names for CI/CD (continuous
  integration and delivery): `cicd.pipeline.name` (`dev/<profile>`),
  `cicd.pipeline.run.id` (the run) and `cicd.worker.name` (the builder node or
  the build host); on each phase `cicd.pipeline.task.name`; on the root
  `cicd.pipeline.result`: `success`, `failure` (the change's own red: a
  command or test failed), `error` (the machine's: memory limit, disk, lost
  host, a crashed compiler), `timeout` (the run's or the queue's limit) or
  `cancellation`;
- (0.143.0) on the root span, what the machine did to the run. What is not
  known is left out; {doc}`dev_builds` explains the values:
  - `piceli.dev.memory.peak_bytes`, `.anon_peak_bytes`, `.limit_bytes` and
    `.source` (`kernel`, `sampled` or `limit`);
  - `piceli.dev.host.load.start.*` and `piceli.dev.host.load.end.*`: `load1`,
    `load5`, `cpus`, `memory_total_bytes`, `memory_available_bytes`,
    `memory_pressure_some` and `memory_pressure_full` (Linux),
    `memory_pressure_level` (macOS);
  - `piceli.dev.cache.cold.cause` when the cache was not warm, with `.lineage`,
    `.evicted_for`, `.evicted_run` and `.evicted_at`;
  - `piceli.dev.queue.ahead.count` (`0`: it never waited), `.ahead.running`,
    `.ahead.waiting` and `.ahead.runs` (the first 10: run, requester, priority);
  - `piceli.dev.queue.waited_for.kind` (`run` or `hold`) with `.run`,
    `.priority` and `.requester`, or `.hold` (its reason): what ended the wait;
- (0.145.0) on the root span the cores the run used, `piceli.dev.cpu.average_cores`
  and `.peak_cores` (its busiest minute), and what its machine's ledger says
  of it ({ref}`below <ledger-attributes>`);
- the event `piceli.dev.run.finished` on the root span (same attributes).
  Its severity is `ERROR` only when the run went wrong. A cancelled run is
  `INFO`: `piceli.dev.state` is `cancelled` and `error.type` says why;
- histograms `piceli.dev.run.duration` (by profile and state) and
  `piceli.dev.queue.wait` (by priority).

(ledger-attributes)=
### What a machine's ledger says of a job (0.145.0)

The root span of a development run (`DEV ...`), an image build (`BUILD ...`), a
hold (`HOLD ...`) and a command of `piceli dev exec` (`EXEC ...`) has the same
attributes, all starting with `piceli.ledger.`.
{ref}`One ledger for the whole machine <machine-ledger>` explains them.

| Attribute | Value |
| --- | --- |
| `id`, `kind`, `class`, `key` | The entry; `run`, `build`, `hold` or `command`; `round`, `agent`, `normal`, `image` or `hold`; what tells one command from another. |
| `expected.cores`, `expected.memory_bytes`, `expected.source`, `expected.runs` | What it was expected to use, whether that was `learned`, `declared`, the `whole-machine` (a hold) or not known (`none`), and from how many runs. |
| `measured.cores`, `measured.memory_bytes` | What it used: the cores of its busiest minute, and the memory its programs held. |
| `capacity.cores`, `capacity.memory_bytes` | What the machine has. |
| `committed.jobs`, `.cores`, `.memory_bytes`, `.by` | The jobs already on the machine when it started, what they were expected to use together, and the first 10 of them (id, kind, class, requester). |
| `committed.unknown`, `committed.held` | How many of them had no known use, and whether the machine was held. |
| `peak.cores`, `peak.memory_bytes`, `over.seconds` | The most that was committed at once while it ran, itself included, and for how long that was more than the machine has. |
| `wait.seconds`, `wait.for` | How long it would have waited in one queue, and for which jobs (the first 10). |
| `wait.open`, `wait.estimate_seconds` | `true`: a job it would have waited for had not ended yet, so the wait is at least `wait.seconds`. The estimate is what it comes to when those jobs last as long as their command usually does; it is left out when that is not known. |

What is not known is left out. A run of the cluster sends the values its client
last told the cluster, at most 30 seconds old. A hold has them when the command
that took it, or `--release`, ended it; not when it ran out.

For example, the jobs that would have waited, and whether a run that ended at its
limit had a machine with too much work (adapt the names to how your store keeps
attributes):

```sql
SELECT span_name,
       attributes['piceli.ledger.id']                 AS job,
       COALESCE(attributes['piceli.ledger.wait.estimate_seconds'],
                attributes['piceli.ledger.wait.seconds']) / 60 AS would_wait_minutes,
       attributes['piceli.ledger.wait.for']           AS behind,
       attributes['cicd.pipeline.result']             AS result,
       attributes['piceli.ledger.over.seconds'] / 60  AS over_capacity_minutes
FROM   spans
WHERE  attributes['piceli.ledger.id'] IS NOT NULL
  AND  start_time > now() - INTERVAL '7 days'
ORDER  BY would_wait_minutes DESC;
```

A command of `piceli dev exec` on a docker or native host with a `report` is one
span, `EXEC <name>`: `piceli.dev.exec` (its id), `piceli.dev.exec.name`,
`piceli.dev.exit_code`, `piceli.dev.requester`, `piceli.dev.priority` (its
class), `piceli.dev.host`, the `piceli.dev.memory.*`, `piceli.dev.cpu.*` and
`piceli.dev.host.load.*` of a run, and `cicd.pipeline.result` (`success`,
`failure` or `cancellation`). `TRACEPARENT` puts it under your own span.

### Runs on docker and native build hosts

**Runs on docker and native build hosts** (0.142.0) never pass through the
controller, so the program that starts them reports them. It can hand the
report to the controller, or send it to an endpoint itself.

(report-through-the-controller)=

**Through the controller** (0.148.0). Nothing to install and no secret on the
machines that start runs; the controller sends the trace with its own
telemetry (`Controller(telemetry=Otlp(...))`):

```python
from piceli.infra import BuildHost

BuildHost.docker(
    "mini",
    context="ssh://me@mini.example.org",
    report="controller",
)
```

- When a run, a hold or a `piceli dev exec` ends, the client leaves its record
  in the ConfigMap `piceli-gitops-requests`, where approvals go too. The
  controller takes it on its next poll, so the trace appears a little later.
- The client reaches the cluster with the credential profile of
  `Cluster(credentials=...)`. A machine without that profile names a kubeconfig
  and a context for the reports only, with `PICELI_DEV_REPORT_KUBECONFIG` and
  `PICELI_DEV_REPORT_CONTEXT` (both). Its account needs only `get` and `patch`
  on that one ConfigMap.
- Every span has `piceli.dev.reported_by` = `client`: whoever may write
  requests may write a report, so do not decide anything important on it. The
  controller refuses what is not a report, is larger than 24 kB or has
  impossible times.
- At most 40 reports wait at once, so there is always room for approvals. When
  the controller takes none (older than 0.148.0, or without telemetry), or
  the cluster cannot be reached, the report is **dropped** after one line on
  stderr.
- **Update the controller first**, then add `report="controller"` to the
  cluster's configuration: an older controller cannot read it.

**To an endpoint of its own.** Give the host the same `HostReport` a `NixHost`
takes (one, or a list of up to 8; `"controller"` may be in the list):

```python
from piceli.infra import BuildHost, HostReport

BuildHost.docker(
    "mini",
    context="ssh://me@mini.example.org",
    report=HostReport(
        "https://collector.example.org:4318",
        headers_file="/etc/piceli/otlp-headers",
    ),
)
```

In both cases the client of the run (`piceli dev run`, `piceli dev nix build`,
`piceli builder serve`) reports the same trace and event when the run ends, with
`service.name` `piceli-dev` and also `piceli.dev.host`, `piceli.dev.host.kind`
and `piceli.dev.host.machine`. It sends no histogram: the spans have the
times. Things to know:

- with a `HostReport` the client sends, so the endpoint must be reachable from the machine that
  runs `piceli dev run`, and `headers_file` is an absolute path on that
  machine, readable only by its user (mode `0600`): `Name: value` lines;
- (0.143.0) several machines may start runs on one host, each with its own way
  to the collector. Give each its own report with `machine`: a client sends only
  to the reports of its own machine, and to those without `machine`. The name is
  compared with the machine's short host name, or `PICELI_MACHINE`:

  ```python
  report=[
      HostReport(
          "https://collector.example.org:4318",
          headers_file="/Users/me/.config/otlp-headers",
          machine="laptop-1",
      ),
      HostReport("http://127.0.0.1:4318", machine="builder-1"),
  ]
  ```

  A machine that no report names sends nothing, without a warning;
- a run's result and exit code never depend on it. The client spends at most 2
  seconds on it. What an endpoint did not take in that time is **dropped**,
  after one line on stderr; nothing is kept to send later;
- a cancelled run, a run ended by a limit, a lost host and a client ended by
  `Ctrl-C`, `SIGTERM` or `SIGHUP` are sent. A client killed with `SIGKILL`, or
  whose machine went down, sends nothing.

**A run in its caller's trace** (0.142.0). `piceli dev run` reads
`TRACEPARENT` from its environment (the W3C trace context,
`00-<trace id>-<span id>-<flags>`): the run's root span is then a child of
that span, on every kind of host. A value that is not valid is ignored, with
one line on stderr. The variable is not passed on to the command of the run.

**Holds** (0.142.0). `piceli dev hold` gives one trace per hold, for a host
with `report` and, through the controller, for the cluster's builder node:

- root span `HOLD <host>`, from when it was taken to its end, with
  `piceli.dev.hold.host`, `.reason`, `.by`, `.until`, `.ended` (`released` or
  `expired`), `.waited.count`, `.waited.seconds` (all waits added up) and
  `.waited` (the 50 longest: run, requester and seconds behind the hold);
- child span `drain`, until nothing ran on the host any more, with
  `piceli.dev.hold.drained`, `.still_running` and `.drain.seconds`.

On a docker or native host, the command that releases the hold sends it. A
hold that ends by its `--for` is sent by the first client that looks at the
host afterwards (a waiting run, `piceli dev hosts`, `builder serve`), with its
real end; when nobody looks at the host again, it is not sent. The runs listed are
those still waiting when the hold's end is noticed; `builder serve` builds that waited are
not listed. For the builder node the scheduler follows the hold every few
seconds, so it also counts runs that gave up; a hold that ends while no
scheduler runs is not sent.

## Nix host releases

Each attempt of a `NixRelease` (0.25.0, see {doc}`gitops`) that ends,
published or failed, is a trace of its own: the root span `PUBLISH <name>
<tag>` (from the tag's sight to the end; status `ERROR` unless published)
with `piceli.nix.release`, `piceli.nix.tag`, `vcs.ref.head.revision`,
`piceli.nix.state`, `piceli.nix.builder`, `piceli.nix.build_host`,
`piceli.nix.trigger`, `piceli.nix.manifest_sha256` and `error.type`; a child
span per stage (`approval`, `queue`, `fetch`, `build`, `publish`); and the
event `piceli.nix.release.finished` on the root span. A published release also sends
the release marker `piceli.release` (0.38.0, {doc}`deploy_events`).

Each step, check and going back of a {ref}`release run <release-runs>` that
ends (0.135.0) is a trace too: `STEP <release> <step>`,
`CHECK <release> <step>` or `ROLLBACK <release> <host>`, with
`piceli.release.name`, `piceli.release.run`, `piceli.release.step`,
`piceli.release.step.part`, `piceli.release.step.state`,
`vcs.ref.head.revision`, `piceli.nix.build_host` and `error.type`; a child span
for the queue and one for the work; and the event
`piceli.release.step.finished`.

## A controller restart

The open run (its ids, start, stage marks and the events it sent) is kept
in the controller's state volume (`telemetry/runs.json`); the heartbeat
writes its time there too. Trace and span ids are derived from the cluster,
the environment and the run (a SHA-256), so a run's ids never change.

When the controller dies inside a run (a node lost, the pod killed), the
next controller closes that run at start as `interrupted`
(`cicd.pipeline.result = error`), in the same trace, ending at the last
heartbeat (a run journal marked `interrupted` gives the same result); the run's events are sent again (same `piceli.event.id`) with a
`piceli.deploy.interrupted` event, then the environment's deploy runs again
as a new run. A run waiting for an approval is not interrupted: it continues
after the restart.

## Failure behaviour

Telemetry is off the deploy path:

- spans and events go to bounded in-memory queues (2048 per signal); the
  SDK exports them in background threads in batches, each export bounded
  to 5 seconds with the exporter's own retries inside that time; when the
  queue is full, new data is dropped;
- spans and events the endpoint refuses are spooled (0.17.0): each refused
  batch is written as its OTLP request to the controller's state volume
  (`telemetry/spool/traces`, `telemetry/spool/logs`; at most 64 MiB per
  signal, the oldest dropped first) and sent again, oldest first and with
  its original timestamps, after the next successful export and on the
  heartbeat (at most every 30 seconds while the endpoint stays away). A
  controller whose deploy stops its own receiver (an app that observes the
  cluster) no longer loses that deploy's trace. Metrics are not spooled:
  the next reading carries the totals;
- every hook catches its own errors: a telemetry problem logs one line per
  kind (`telemetry: step end skipped (…)`) and the deploy goes on;
- a configuration that cannot work logs `telemetry: off (…)` once at start
  and the controller runs without telemetry; failed exports log one error
  line per batch (retries are not logged);
- shutting down flushes for at most 5 seconds.

Header values and the CA are read from the mounted files at start. They are
never printed, logged, written to the configuration or put in an attribute;
the build log tail of `piceli.build.failed` is the redacted tail the status
already shows.

## Semantic conventions

Followed: [CI/CD spans and metrics](https://opentelemetry.io/docs/specs/semconv/cicd/)
(`cicd.pipeline.*`, `cicd.pipeline.run.*`, `cicd.pipeline.task.*`,
`cicd.worker.*`), [VCS](https://opentelemetry.io/docs/specs/semconv/registry/attributes/vcs/)
(`vcs.ref.head.*`, `vcs.repository.name`),
[deployment](https://opentelemetry.io/docs/specs/semconv/registry/attributes/deployment/)
(`deployment.environment.name`, `deployment.id`, `deployment.status`),
Kubernetes resource attributes (`k8s.cluster.*`, `k8s.namespace.name`,
`k8s.deployment.name`, `k8s.statefulset.name`) and
[events](https://opentelemetry.io/docs/specs/semconv/general/events/)
(log records with an event name), all at v1.43.0, schema URL
`https://opentelemetry.io/schemas/1.43.0`. As the Collector's GitHub
receiver does for workflow runs, trace and span ids are derived from the
run's identity.

Choices where the conventions leave room:

- a run has several sources: the `vcs.*` attributes name the first one,
  and `piceli.sources` / `.source.revisions` / `.source.refs` list all;
- task spans have no `cicd.pipeline.task.run.url.full` (the controller
  serves no URL per task);
- a run changes several workloads: `k8s.deployment.name` /
  `k8s.statefulset.name` only when there is one, `piceli.k8s.*` lists all;
- events use the log record's event name field (the `event.name` attribute
  is deprecated in these conventions);
- UIDs of the workloads are not looked up (one more API read per object).
