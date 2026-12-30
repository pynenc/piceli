<p align="center">
  <img src="https://raw.githubusercontent.com/pynenc/piceli/main/docs/_static/logo.webp" alt="Piceli" width="300">
</p>
<h1 align="center">Piceli</h1>
<p align="center">
    <em>Approve exactly what will change in your Kubernetes cluster, whoever proposed it</em>
</p>
<p align="center">
    <a href="https://pypi.org/project/piceli" target="_blank">
        <img src="https://img.shields.io/pypi/v/piceli?color=%2334D058&label=pypi%20package" alt="Package version">
    </a>
    <a href="https://pypi.org/project/piceli" target="_blank">
        <img src="https://img.shields.io/pypi/pyversions/piceli.svg?color=%2334D058" alt="Supported Python versions">
    </a>
    <a href="https://github.com/pynenc/piceli/actions/workflows/ci.yml">
        <img src="https://github.com/pynenc/piceli/actions/workflows/ci.yml/badge.svg" alt="CI">
    </a>
    <a href="https://docs.pynenc.org/projects/piceli/en/stable/" target="_blank">
        <img src="https://img.shields.io/readthedocs/piceli" alt="Documentation">
    </a>
    <a href="https://github.com/pynenc/piceli/commits/main">
        <img src="https://img.shields.io/github/last-commit/pynenc/piceli" alt="GitHub last commit">
    </a>
    <a href="https://github.com/pynenc/piceli/issues">
        <img src="https://img.shields.io/github/issues/pynenc/piceli" alt="GitHub issues">
    </a>
    <a href="https://github.com/pynenc/piceli/blob/main/LICENSE">
        <img src="https://img.shields.io/github/license/pynenc/piceli" alt="GitHub license">
    </a>
</p>

---

**Documentation**: <a href="https://docs.pynenc.org/projects/piceli/en/stable/" target="_blank">https://docs.pynenc.org/projects/piceli/en/stable/</a>

**Source Code**: <a href="https://github.com/pynenc/piceli" target="_blank">https://github.com/pynenc/piceli</a>

---

<p align="center">
  <img src="https://raw.githubusercontent.com/pynenc/piceli/main/docs/_static/img/deploy-flow.gif" alt="piceli deploy: plan, approve the plan hash, stream each stage to ready, then piceli status" width="720">
</p>

Piceli describes a Kubernetes application in typed Python, shows you exactly
what would change in the cluster, and applies only the plan you approved. You
approve a hash of the plan, not a command: if the cluster or the plan changed
since, nothing runs. Every change is journaled, so an interrupted deploy resumes
where it stopped and a bad release rolls back.

It works the same when a colleague, a pipeline or an AI agent proposes the
change. It is a Python-native alternative to hand-maintained YAML, Kustomize
overlays and Helm templates, and it accepts plain YAML/JSON and `kubernetes`
client objects, so you can migrate gradually.
[When to use Piceli](https://docs.pynenc.org/projects/piceli/en/latest/when_to_use.html)
lists what it covers and its current limits, and
[the same app in Piceli, Helm, Kustomize, cdk8s and Pulumi](https://docs.pynenc.org/projects/piceli/en/latest/comparisons.html)
compares them side by side (a CI test checks that all five render the same
objects).

> **Status: pre-alpha.** APIs change between releases, always with a
> [changelog](https://docs.pynenc.org/projects/piceli/en/stable/changelog.html)
> entry. Each documentation page states its maturity (stable, preview or
> experimental); the [roadmap](https://docs.pynenc.org/projects/piceli/en/stable/roadmap.html)
> lists them all.

## What's new in 0.151

- **Reserve a machine, and it stays quiet.** Holding your cluster's build machine now also holds the image builds that the
  cluster would start on it; they wait and say until when
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/dev_builds.html)).
- **A build that hangs tells you.** (0.150) An image build that says nothing for 20 minutes raises an alarm with its last line, and
  restarting a build host's service no longer leaves a build behind
  ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **Did waiting for another build help?** (0.149) When a build step waits for a run that makes the same output, its trace now shows
  the run, the time and whether it got the output
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/opentelemetry.html)).
- **See every build machine's runs, with no secret on it.** (0.148) A build host can report its runs through your cluster's
  controller, which already knows where your OpenTelemetry collector is
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/opentelemetry.html)).
- **Why does this deploy wait for me?** (0.147) A deploy outside your approval policy now names the rule and the object, such as
  a field that somebody set with `kubectl`, in the status, the alarm and the trace
  ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **The build that matters goes first.** (0.146) Say whose build goes first when several wait, and a build host no longer throws away
  a cluster build that is about to finish
  ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **Is your build machine doing too much at once?** (0.145) One ledger lists every run, image build, hold and command on a machine:
  what it needs, what it used, and how long it would have waited in one queue. It holds nobody back
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/dev_builds.html)).
- **One release is one deployment** (0.144) in tools that read OpenTelemetry's CI/CD names; its stages no longer count too
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/opentelemetry.html)).
- **Why was this build slow?** (0.143) Each run and image build records the memory it needed, how busy the machine was, why its
  cache was cold and who was ahead in the queue
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/opentelemetry.html)).
- **A missing report is no longer silent** (0.143). `piceli dev run --artifact` says when a pattern matches no file
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/dev_builds.html)).
- **A replaced build frees the builder** (0.142). When a newer commit arrives, the build host stops the old build within a
  minute, not when its compile ends ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **See where your builds spend their time** (0.142). Each image build and development run is a trace: which host, how long
  it waited, each step per platform, and whether your change or the machine failed
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/opentelemetry.html)).
- **A wait believes the approval you just gave** (0.141). `piceli gitops wait` goes on until the deploy ends, and says why
  when an approval was refused ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **No command waits for ever on a cluster that does not answer** (0.140), also with older versions of the
  `kubernetes` Python package ([how](https://docs.pynenc.org/projects/piceli/en/stable/changelog.html)).
- **A slow cluster no longer ends your build's client** (0.139). `piceli dev run` waits out a slow or absent API server
  and still brings back the result
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/dev_builds.html)).
- **A build that runs out of memory says so** (0.138). `piceli dev status` names the memory limit and how many
  compilers to try next, and a cold build starts only as many as fit
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/dev_builds.html)).
- **Build hosts repair their own cache** (0.137). A cache volume that was removed no longer fails every build, and
  `piceli builder cache clear` empties it safely
  ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **A deploy notices an app that crashes right after its start** (0.136). Changed workloads must stay ready for
  three seconds, also without a readiness probe
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/deploy.html)).
- **A release that checks itself and can go back** (0.135). Between hosts, a release run can now run your own
  steps. A check after each host stops the run when it fails and, if you ask for it, takes that host
  back to the system you approved ([how](https://docs.pynenc.org/projects/piceli/en/stable/release_candidates.html)).
- **Test your Helm chart as a client installs it** (0.134). An environment runs `helm upgrade --install` with
  your client's chart on every deploy, with Piceli's plan, approval and checks around it
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/chart_environments.html)).
- **Release several hosts with the laptop closed** (0.133). The controller publishes them in order, waits for
  each one to report that it is healthy, and tells you when it needs you. You approve the exact plan
  once ([how](https://docs.pynenc.org/projects/piceli/en/stable/release_candidates.html)).
- **Alarms go to the right people** (0.132). Each target can take only some environments or events, Slack is
  a target, and `piceli gitops alarms test` shows whether each one works
  ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **A cluster token only where it is needed** (0.131). `ServiceAccountTokenVolume()` gives it to one
  container of a pod; the others get none
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/typed_apps.html)).
- **Add files to an image while copying it** (0.131). `piceli artifacts copy --append PATH=FILE` puts a
  release number in an image you already tested, without a build
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/publishing_images.html)).
- **Take over DNS records you already have** (0.131), after a plan that shows each one's current and new
  value ([how](https://docs.pynenc.org/projects/piceli/en/latest/infrastructure.html)).
- **Two signatures for a NixOS host** (0.131). With `second_key` a host installs a release only when your
  own key signed it too, so a taken-over build host cannot install a system
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/nix_hosts.html)).
- **From a running app to a pipeline in one command** (0.130). `piceli import live` now writes a
  file that `piceli deploy` takes as it is: target, secrets, images by digest, and the list
  of objects to take over
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/migrate_from_kubectl.html)).
- **Rust image builds download each crate once** (0.129). A build host keeps cargo's downloads in
  its cache ([how](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html)).
- **What you tested is what you ship** (0.128). A development run and an image build of the same
  source now make the same Rust program, byte for byte
  ([how](https://docs.pynenc.org/projects/piceli/en/stable/host_builds.html)).
- **A smaller Piceli** (0.127). `piceli operator`, its old local dashboard and
  `piceli heavy` are gone ([what to use instead](https://docs.pynenc.org/projects/piceli/en/stable/changelog.html)).
- **Let an AI agent deploy, and approve the exact change yourself** (0.123).
  `piceli mcp` is a server through which an agent plans and applies Kubernetes manifests.
  It cannot approve its own plan: you read the request and sign it with your SSH key.

  ```bash
  pip install 'piceli[mcp]'
  piceli mcp --name shop --namespace shop --kubeconfig F --context C --approvers approvers
  piceli approve .piceli/shop/requests/<id>.json --key ~/.ssh/approve
  ```

  [How it works, and what it does not protect against](https://docs.pynenc.org/projects/piceli/en/latest/mcp.html).
- **Approve any manifests, no Python needed** (0.122). `piceli apply` takes the output of
  `helm template`, or any YAML, and applies only the plan you approve
  ([guide](https://docs.pynenc.org/projects/piceli/en/latest/apply.html)).

## Installation

```bash
pip install piceli        # or: uv add piceli
```

Python 3.12 or later. Optional extras: `piceli[telemetry]` (OTLP deployment
telemetry), `piceli[gcp]` (GKE cluster helpers) and `piceli[aws]` (AWS Secrets
Manager as a secret source). The PyPI release can lag
behind `main` while the project is pre-alpha; to follow `main`:
`pip install git+https://github.com/pynenc/piceli.git`.

## Quick start

You need a cluster reachable through an **explicit** kubeconfig file, and
`kubectl` on your `PATH` (for checks and port forwards). A disposable
[kind](https://kind.sigs.k8s.io/) cluster works:

```bash
kind create cluster --name hello --kubeconfig hello.kubeconfig
kubectl --kubeconfig hello.kubeconfig create namespace hello
```

Describe the app, where it runs and how to check it in `app.py`:

<!-- readme-example: examples/readme/app.py -->

```python
from piceli import App, Checks, Pipeline, Target

target = Target.kubeconfig(
    "hello.kubeconfig",  # an explicit file; never ~/.kube/config
    context="kind-hello",  # an explicit context; never current-context
    namespace="hello",
)

app = App("hello")
web = app.deployment(
    "web",
    image=(
        "docker.io/library/nginx:1.27"
        "@sha256:6784fb0834aa7dbbe12e3d7471e69c290df3e6ba810dc38b34ae33d3c1c05f7d"
    ),
    ports=[80],
    ready=app.probe.http("/", 80),
)
app.service(web, port=80, access=app.access.forward(local=18080, health="/"))

pipeline = Pipeline(app, target, checks=Checks.http(web, "/", expect=200))
```

Render it, review the plan, approve that exact plan, and reach the app:

<!-- readme-example: examples/readme/commands.sh -->

```bash
piceli render app.py:app --namespace hello   # the manifests; never contacts a cluster
piceli deploy app.py:pipeline --plan         # what would change, and a combined hash
piceli deploy app.py:pipeline --approve <combined-hash>   # runs exactly that plan
piceli status app.py:pipeline                # is it up, and at which URLs
piceli access app.py:pipeline                # forwards http://127.0.0.1:18080/
```

Run `piceli deploy` again without changes and the plan reports no changes, so
nothing is applied. Change the app and only what changed moves. If a run is
interrupted,
`piceli deploy app.py:pipeline --resume` continues it.

Next steps:

- [Getting started](https://docs.pynenc.org/projects/piceli/en/stable/getting_started/index.html)
  walks through the same app step by step.
- [Deploy an app from source](https://docs.pynenc.org/projects/piceli/en/stable/deploy.html)
  adds pinned image builds and delivery to a registry or node.
- [Roll back, resume and stop](https://docs.pynenc.org/projects/piceli/en/stable/release_cli.html)
  covers `piceli release`, which works on what `deploy` and `apply` made.
- [From kubectl scripts to Piceli](https://docs.pynenc.org/projects/piceli/en/stable/migrate_from_kubectl.html)
  imports what already runs in a namespace.

## Key features

- **Typed apps**: Deployments, Services, config, secrets, volumes and network
  policies declared with `piceli.App`, validated as you write them. Templates,
  `kubernetes` client objects and YAML/JSON can be mixed into the same release.
  `piceli render` prints plain manifests without a cluster.
- **Plan before apply**: every change is computed against the live cluster
  (with server-side dry runs, so defaults are not reported as changes), shown
  field by field, and executed only with an explicit approval of its hash.
- **One recoverable engine**: server-side apply with UID and resourceVersion
  preconditions, dependency ordering, readiness waits and a durable journal.
  `resume`, `stop` and `rollback` work on every release.
- **Safe by default**: Piceli only talks to the kubeconfig file and context you
  name, never changes objects it does not own unless you adopt them, never
  prunes Namespaces, PersistentVolumes, PersistentVolumeClaims or Secrets, and
  never prints secret values.
- **Checks and rollback**: `http`, `exec`, `metric` and Python checks run after
  every apply; a failed check can re-apply the previous release automatically.
- **Status and access**: `piceli status` says whether the app is up and how to
  reach it; `piceli access` supervises the port forwards the model declares.
- **Import**: `piceli import live` writes a pipeline you can deploy from the objects
  of a running namespace; `piceli import yaml` does it from existing manifests.
- **Built for agents and CI**: machine output as JSON on stdout, fixed error
  codes explained by `piceli explain`, one command's options, side effects and
  approval rule from `piceli help-json COMMAND`, and a public fake Kubernetes API
  (`piceli.testing`) for your own tests.

## Extras

The features above are the core. Piceli also has extras. You can ignore them
until you need one; they may change faster than the core.

| Extra | What it does |
| --- | --- |
| [Image builds and delivery](https://docs.pynenc.org/projects/piceli/en/stable/containerized_builds.html) | Pinned builds from source, build hosts, registries |
| [GitOps](https://docs.pynenc.org/projects/piceli/en/latest/gitops.html) | A controller that follows Git, with one environment per branch and several clusters |
| [Web UI](https://docs.pynenc.org/projects/piceli/en/stable/ui.html) | Topology, plans, deployment history and logs; `make ui` opens it with sample data |
| [Client charts](https://docs.pynenc.org/projects/piceli/en/stable/client_delivery.html) | A Helm chart or bundle for a cluster you never access |
| [Machines](https://docs.pynenc.org/projects/piceli/en/latest/infrastructure.html) and [NixOS hosts](https://docs.pynenc.org/projects/piceli/en/stable/nix_hosts.html) | Servers, DNS and buckets through OpenTofu; host releases |
| [Merge trains](https://docs.pynenc.org/projects/piceli/en/latest/train.html) | Branches tested together before they reach `main` |

## For coding agents

Start with [Using Piceli from an agent](https://docs.pynenc.org/projects/piceli/en/stable/agents.html):
one page with the rules, the steps and what needs the owner's approval. The
documentation index for language models is
[`llms.txt`](https://docs.pynenc.org/projects/piceli/en/stable/llms.txt). To
change Piceli itself, read [AGENTS.md](https://github.com/pynenc/piceli/blob/main/AGENTS.md).

## Requirements

- Python 3.12 or later.
- Kubernetes 1.34 to 1.37 (the four most recent minor versions, each tested
  on kind; see
  [Supported Kubernetes versions](https://docs.pynenc.org/projects/piceli/en/latest/compatibility.html#supported-kubernetes-versions)).
- A kubeconfig file with a context for the target cluster. Piceli never uses
  `~/.kube/config`, `KUBECONFIG` or the current context implicitly: the file and
  context are named in the pipeline, the release spec or on the command line.
- `kubectl` on `PATH` for checks, `piceli access` and the node-local registry;
  `docker` with `buildx` for containerized builds.

## Contributing

Contributions are welcome. See
[CONTRIBUTING.md](https://github.com/pynenc/piceli/blob/main/CONTRIBUTING.md)
for setup, tests and pull request guidelines.

## Community and support

- **[GitHub Issues](https://github.com/pynenc/piceli/issues)**: bug reports,
  feature requests and questions
- **[Documentation](https://docs.pynenc.org/projects/piceli/en/stable/)**: guides, command
  reference and error codes
- **[Roadmap](https://docs.pynenc.org/projects/piceli/en/stable/roadmap.html)**:
  feature maturity and direction
- **Security**: report vulnerabilities privately, see
  [SECURITY.md](https://github.com/pynenc/piceli/blob/main/SECURITY.md)

Piceli is developed alongside [Pynenc](https://docs.pynenc.org), but it does
not depend on it and works with any Kubernetes workload.

## License

Piceli is made available under the [MIT License](https://github.com/pynenc/piceli/blob/main/LICENSE).
