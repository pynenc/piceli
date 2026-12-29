# Builds without a VM

```{admonition} Maturity: experimental
:class: note

`builder="host"` and the `piceli.host-build.v1` format are new in 0.9.0 and
may change in a minor release, with a changelog entry. The Docker builder
({doc}`containerized_builds`) stays the default. See the {doc}`roadmap` for
every feature's status.
```

A **host build** compiles with the toolchain installed on the machine that
runs `piceli deploy` (for Rust: `cargo`, and `cargo zigbuild` to cross-compile
for `linux/arm64` or `linux/amd64` from macOS) and assembles the image itself.
No container engine takes part, so on macOS Docker Desktop and its VM can
stay closed; a laptop keeps its memory for the compiler.

```python
from piceli import App, Build, Pipeline, Registry, Target

target = Target.kubeconfig(
    "cluster.kubeconfig",
    context="my-cluster",
    namespace="shop",
    nodes={"worker": "worker-1"},
)
images = Build.spec("host-build.toml", builder="host")  # opt-in, per build
app = App("shop")
app.deployment("api", image=images["api"], ports=[8080])
pipeline = Pipeline(
    app, target, build=images, deliver=Registry("oci://registry.example:5000/shop")
)
```

`Build.spec(path)` without `builder=` keeps building a `build.toml` in the
local Docker engine. A spec written for one builder is refused by the other
(`build-builder-mismatch`).

## What a host build does

1. **Plan.** `piceli deploy --plan` reads the target node's facts (below),
   scans the declared contexts, and pins every declared tool by the sha256
   of its binary. Nothing runs. The plan shows `builder: host`, the tools,
   the platform and the node facts; the build plan hash covers the context
   files, the tools, the substituted commands and `env`, and the facts.
2. **Stage.** The contexts are copied to `<cache>/stage/<name>/<context>`:
   the same path every build. The stage is synchronised, not recreated: an
   unchanged file keeps its modification time, a changed one gets the current
   time, an undeclared one is removed. The compiler sees exactly the edited
   files.
3. **Compile.** Each command runs on the host with a minimal environment:
   `PATH` holds only the directories of the declared tools and the system
   default, `CARGO_TARGET_DIR` is `<cache>/target`, **one target directory
   shared by every host build of the cache**, and `SOURCE_DATE_EPOCH`.
   `CARGO_ZIGBUILD_CACHE_DIR` is `.zigbuild-cache` inside that target
   directory, so two `cargo zigbuild` running at once never share it. From
   the caller's environment only locators pass (`HOME`, `USER`, `TMPDIR`,
   `CARGO_HOME`, `RUSTUP_HOME`, `RUSTUP_TOOLCHAIN`, `SSL_CERT_FILE`,
   `NIX_SSL_CERT_FILE`). A tool whose binary changes during the build fails
   it (`tool-pin-mismatch`). Before the first command, the toolchains the
   spec pins are installed into the cache and selected (below).
4. **Assemble.** Each image is its base, pulled once by its pinned digest
   into `<cache>/blobs`, plus **one layer per declared file mapping**
   (sorted by destination, directories first). Layers are deterministic:
   sorted entries, `mtime = source_date_epoch`, root owner unless declared,
   modes `0755`/`0644`, a gzip header without name or time. The same files
   give the same digest on any machine. The image is written as an OCI
   image-layout tar under the build's outputs and read back to check its
   digests.
5. **Deliver.** Delivery pushes the archive by digest and sends only the
   blobs the registry lacks. A one-line change that alters one binary
   uploads that binary's layer and the new config; the base and every other
   layer are skipped (the delivery receipt lists each blob as `uploaded` or
   `skipped`). `NodeImport` imports the same archive; its `docker://`
   transport (a kind node container) still needs the docker CLI to reach the
   node, `ssh://` does not.

```{warning}
A host build runs the declared tools **as your user, outside any container**:
build scripts (`build.rs`, proc macros) can read your home directory and use
the network. Approving the plan approves that. Use the Docker builder for
sources you do not trust.
```

(rust-same-bytes)=
## The same Rust program from every build

rustc writes the paths of the files it compiles into the program: a panic message
names the dependency's file under `CARGO_HOME`, or a build script's generated file
under `CARGO_TARGET_DIR`. A development run ({doc}`dev_builds`), a build host and a
cluster Job keep those folders in different places. Since 0.128.0 all of them write two
fixed names instead:

| Folder | Written into the program as |
| --- | --- |
| `CARGO_HOME` | `/cargo/home` |
| `CARGO_TARGET_DIR` | `/cargo/target` |

So one source tree, built with the same toolchain, commands and `env`, gives the same
program wherever Piceli builds it.

How it works: Piceli sets `RUSTC_WRAPPER` to a small script that adds
`--remap-path-prefix` to each rustc command. It does not touch `RUSTFLAGS`, so the
flags in your cargo config still apply.

- **Your own wrapper still runs**, whether you set `RUSTC_WRAPPER` or cargo's
  `build.rustc-wrapper` (sccache, for example).
- **To turn it off**, set `RUSTC_WRAPPER = ""` in the build's `env`.
- **The first build after updating to 0.128.0 compiles everything once more**, because
  the crates already in the cache carry the old paths. The log says so.
- **Compiler messages and backtraces of an image build** show the fixed names. A
  development run's log shows the real folders.
- **The source folder is not renamed.** A finished program holds it only in its debug
  information, so compare programs after stripping them.

## Target node facts

The build compiles for one node: `Build.spec(..., builder="host", node="worker")`
(default: the target's only declared node). At plan time Piceli reads that
Node object (one read-only `GET`) and records:

| Fact | Source | Placeholder |
| --- | --- | --- |
| `platform`, `architecture` | `status.nodeInfo` (`linux/arm64`, `arm64`) | `{platform}`, `{arch}`, `{rust_arch}` (`aarch64`, `x86_64`) |
| `page_size` | label `piceli.io/page-size`, else the kernel release (`16k`, `64k` suffixes, the Raspberry Pi 5 `rpi-2712` kernel: 16 KiB), else the architecture (4 KiB) | `{page_size}`, `{page_size_log2}` |
| `kernel_version` | `status.nodeInfo.kernelVersion` | shown, not substituted |

`page_size_source` says which rule gave the page size (`label`, `kernel` or
`architecture`). When a kernel is not recognised, check `getconf PAGESIZE`
on the node and label it: `kubectl label node worker-1 piceli.io/page-size=16384`.
A new label value changes the plan hash, so the next deploy rebuilds.

### Building while the API is down

Every successful read is cached in `<state_dir>/node-facts/<node>.json` (the
facts and when they were read). When the API cannot be reached, a plan or
build uses that cache, says so on stderr with its age ("using node facts
cached 12 minute(s) ago"), and the plan hash covers the facts used, so a build
planned from the cache and one planned from a live read agree while the node
is unchanged. Without a cache (a fresh checkout) it stops with
`node-facts-unavailable`.

To build with no API at all, declare the facts:

```python
Build.spec(
    "host-build.toml",
    builder="host",
    node_facts={
        "node": "worker-1",
        "os": "linux",
        "architecture": "arm64",
        "kernel_version": "6.6.51+rpt-rpi-2712",
        "page_size": 16384,
        "page_size_source": "label",
    },
)
```

Declared facts are never read from or written to the cluster.

Placeholders work in `build.commands`, `build.env` values and
`target_files` paths. For example jemalloc fixes its page size at compile
time:

```toml
env = { JEMALLOC_SYS_WITH_LG_PAGE = "{page_size_log2}" }
```

(host-builds-source-rev)=
### The source commit in `build.env` (0.37.0)

A `build.env` value may also use `{source_rev:<context>}`: the full commit
of the source the named context reads (its `source`, from `inputs`). It
lets a program know the commit it was built from:

```toml
env = { APP_BUILD_REV = "{source_rev:shop}" }

[context.shop]
source = "shop"
path = "."
include = ["src/**"]
```

Piceli fills it in when the build runs, after the plan hash: a new commit
that changes none of the staged files keeps the same plan hash, so it needs
no new approval. The plan and its preview
show the placeholder, not the commit. The name must be a declared context
that names a source; anything else fails when the file is loaded. Only
`build.env` values accept it.

## `host-build.toml`

```toml
revision = "piceli.host-build.v1"
name = "shop"
inputs = "inputs.toml"                  # optional source identity

[build]
tools = ["cargo", "cargo-zigbuild", "zig"]   # the only programs a command may start
commands = [
    ["cargo", "zigbuild", "--release", "--locked",
     "--target", "{rust_arch}-unknown-linux-gnu.2.36",
     "--manifest-path", "app/Cargo.toml"],
]
env = { CARGO_TERM_COLOR = "never", JEMALLOC_SYS_WITH_LG_PAGE = "{page_size_log2}" }
# platform = "linux/arm64"   # optional: refuse a node with another platform
# workdir = "."              # relative to the stage root
# toolchains = { rust = "app/rust-toolchain.toml", node = "app/.nvmrc" }   # optional, below
source_date_epoch = 0
timeout_seconds = 1800

[context.app]                   # staged into <stage>/app (or `into = "dir"`)
source = "shop"
path = "."
include = ["Cargo.toml", "Cargo.lock", "src/**", "crates/**"]

[[output.image]]
name = "api"
repository = "shop/api"
base = { image = "docker.io/library/debian:bookworm-slim", digest = "sha256:…" }
target_files = { "{rust_arch}-unknown-linux-gnu/release/api" = "/usr/local/bin/api" }
files = { "app/static" = "/srv/static" }          # from the stage (files or trees)
dirs = { "/var/lib/api" = "10001:10001:0700" }    # owned directories
user = "10001:10001"
entrypoint = ["/usr/local/bin/api"]
env = { RUST_LOG = "info" }
labels = { "org.opencontainers.image.licenses" = "MIT", "org.opencontainers.image.source" = "https://example.org/shop" }
```

- `target_files` paths are relative to the shared target directory,
  `files` paths to the stage root. Each entry is one layer.
- `base` must be pinned by digest (an index or a manifest); `"scratch"` or
  no base builds from nothing. Only `tar` and `tar+gzip` base layers are
  supported (`base-layer-unsupported`).
- An `entrypoint` without `cmd` clears the base image's `Cmd`, as a
  Dockerfile `ENTRYPOINT` does.
- `labels` (0.31.0) are the image config's labels, the same on a build host
  and in the cluster; registries read the OCI ones
  (`org.opencontainers.image.licenses`, `.source`, `.description`). A
  `build.toml` image takes the same table (`docker buildx build --label`).
- `build.env` cannot set `PATH`, `CARGO_TARGET_DIR`, `SOURCE_DATE_EPOCH` or
  `PICELI_SHARED_TARGET_DIR`.
- `contexts = ["api", "config"]` (optional, default every context) names
  the contexts an image reads. A composition controller rebuilds an image
  only when the files of those contexts (or its tables) changed (see
  {doc}`compositions`); a local build still builds every image. An empty
  list (0.95.0) reads none: the image changes only with its tables, as an
  OpenTelemetry Collector built from its `collector` table does.
- There is no smoke check: nothing can run a `linux/arm64` binary on the
  build machine without a VM. Use {doc}`checks` after the rollout.
- **A command that names a file its context does not stage is refused when
  the spec is loaded** (0.41.0, `host-build-path-not-staged`). A context is
  staged as `<stage>/<into or name>/` with only the files its `include`
  selects, so `["bash", "app/scripts/build.sh"]` with
  `include = ["src/**"]` would fail on the build host with `No such file or
  directory`. The error names the command, the path and the include list.
  The check is careful not to refuse a good spec: it looks only at plain
  relative paths whose first directory is a context's (taking `workdir`
  into account), and in a `sh -c` / `bash -c` script only at the programs it
  runs. It skips paths with a placeholder (`{rust_arch}`), paths after an
  output option (`-o`, `--out-dir` …), commands that write files (`cp`,
  `mkdir` …), directories that hold staged files and an image's `files`
  paths.

A full example: `examples/builds/rust-hello/host-build.toml`.

## Plain files, without an image (0.39.0)

To ship binaries as release downloads, declare `[[output.files]]` instead
of (or beside) `[[output.image]]`. No image is assembled for them:

```toml
[build]
tools = ["cargo", "cargo-zigbuild", "zig"]
platforms = ["linux/amd64", "linux/arm64"]
commands = [["cargo", "zigbuild", "--release", "--locked",
             "--target", "{rust_arch}-unknown-linux-gnu.2.36"]]

[[output.files]]
name = "bin"
target_files = { "{rust_arch}-unknown-linux-gnu/release/app-cli" = "app-cli-{arch}",
                 "{rust_arch}-unknown-linux-gnu/release/app-agent" = "app-agent-{arch}" }
```

- Keys are paths under the target directory, as an image's `target_files`;
  each must be a regular file. Values are file names (one path segment,
  placeholders allowed). Put `{arch}` in the name when you build several
  platforms, so the files keep different names when published together.
- Each file is copied to `files/<name>/<file name>` in the output
  directory (`<platform>/files/…` for several platforms, for example
  `linux-arm64/files/bin/app-cli-arm64`).
- The receipt lists each file (see [Receipts](#receipts)).
  `piceli artifacts publish-files --receipt receipt.json --to … --tag …
  --artifact-type …` publishes them (see {doc}`release_files`).
- A spec with only files is for `piceli artifacts build-spec run`. A deploy
  (`Build.spec(…, builder="host")`, `piceli build job`) needs at least one
  image and refuses it (`pipeline-invalid`); a composition controller builds
  images only and refuses any `[[output.files]]` (`composition-invalid`).
- Adding the section changes the spec digest and the plan hash only of a
  spec that declares it.

## Symbol files for debuggers (0.100.0)

A build can hand its debug symbols to the build host, which keeps them by
GNU build id and serves them on the debuginfod protocol (the HTTP protocol
of elfutils). A debugger or profiler then finds the symbols of the exact
binary it looks at, even a release built weeks ago.

```toml
[output]
symbols = "{rust_arch}-unknown-linux-gnu/release/debug-files"
# or: symbols = "$CARGO_TARGET_DIR/debug-files/{arch}"
```

- The value is a directory **under the build's target directory** (as the
  keys of `target_files`): a relative path, placeholders (`{arch}`,
  `{rust_arch}`, `{platform}`, `{page_size}`) allowed. `$CARGO_TARGET_DIR/`
  (or `${CARGO_TARGET_DIR}/`) in front means the same directory; no other
  variable is expanded and an absolute path is refused. The directory must
  exist when the commands end (`host-output-missing`).
- Every ELF file in it (a `.debug` file, or any ELF with a section) with a
  `NT_GNU_BUILD_ID` note is kept; other files are skipped and counted
  (`outputs.symbols.skipped` in the receipt, and a line in the build log).
  The files are copied to `symbols/<id>.debug` in the output directory.
- 0.101.0: on a builder that keeps symbols (`builder serve --symbols-port`,
  0.101.1), each copied file is then **removed** from the declared directory
  (moved), so the directory does not grow by one large file per build. A
  build that no builder keeps (no `--symbols-port`, or `piceli build` by
  hand) leaves the directory as it is. Only
  files whose build id was copied are removed; other files and symlinks
  stay. A file that cannot be removed is said in the build log, never a
  failure (`outputs.symbols.removed` counts the removed ones). Declare a
  directory that holds only symbol files the build writes.
- Adding the key changes the spec digest and the plan hash only of a spec
  that declares it. A spec may declare symbols with or without images.

On the build host, start the builder with a port. Nothing is served
without it:

```sh
piceli builder serve --cluster infra.py:cluster --symbols-port 8002
# a private address (a tailnet address), by one flag or the other:
piceli builder serve --cluster infra.py:cluster --symbols-port 100.64.0.5:8002
piceli builder serve --cluster infra.py:cluster --symbols-port 8002 \
  --symbols-bind 100.64.0.5
```

The server is read-only (GET and HEAD of `/buildid/<id>/debuginfo`;
`/executable` is always 404) and holds no secret, but it has no login: bind
`127.0.0.1` (the default) or a private address, never a public one. At start
the builder first keeps the symbol files already on the host in the folders
its specs declare (under the host cache directory), then takes builds; after
each build it keeps that build's files. A file already kept is not copied
again. 0.101.0: at start each of those files is removed from its folder once
the store holds a copy of the same size, so the left-overs of earlier builds
go too. `piceli builder symbols index DIR...` does the same for folders you
name, and removes them only with `--move`.

Use it from any debuginfod client:

```sh
export DEBUGINFOD_URLS=http://100.64.0.5:8002
debuginfod-find debuginfo 3f0c...        # the file, by build id
gdb ./app-cli                            # finds symbols by itself
perf report                              # the same
```

To check a build id, find it with `readelf -n app-cli | grep 'Build ID'`
(or `eu-readelf -n`), then resolve an address:

```sh
llvm-addr2line -fC -e path/to/id.debug 0x1a2b3c
```

It prints the function and `file:line`. `eu-addr2line` and `llvm-addr2line`
also read `DEBUGINFOD_URLS` for a binary without its symbols.

Retention is separate from the build cache prune: the newest 30 files stay
(`--symbols-keep N`), every **pinned** file stays for good and every
**deployed** file stays while an environment runs its image.

- **Deployed** (0.101.0): a build's answer lists its symbol build ids; the
  controller keeps them in the image's provenance and publishes the ids of
  the images every environment runs or rolls out
  (`controller.symbols_deployed` in its status). The builder reads that list
  and keeps those files; when no environment runs an image any more, its
  files fall back to the newest-30 rule. Builds that were never deployed
  only follow that rule. Only an environment's current image counts: a
  rollback to an older image keeps it while it is among the newest.
- **Pinned**: by hand, for good. `piceli builder symbols pin ID` keeps one
  (for example the build of a release); the builder never unpins it.

`piceli builder symbols list` shows the files, with when they were kept,
what recorded them and whether they are pinned or deployed;
`piceli builder symbols prune [--keep N] [--dry-run]` removes the others. The files are in
`symbols/<id[:2]>/<id>.debug` of the builder's state directory
(`~/.cache/piceli/builder`, or `--state-dir`).

## Steps that are the same for every platform

Some steps give the same result whatever the node: a browser bundle compiled
for `wasm32`, generated assets, a site. Declared in `build.commands`, a
multi-platform build would run them once per platform. Declare them in
`build.shared_commands` instead (0.23.0):

```toml
[build]
tools = ["cargo", "cargo-zigbuild", "zig", "sh"]
platforms = ["linux/amd64", "linux/arm64"]
shared_commands = [
    ["cargo", "build", "--release", "--locked", "--target", "wasm32-unknown-unknown",
     "--manifest-path", "app/Cargo.toml", "-p", "web", "--lib"],
    ["sh", "-ec", "mkdir -p \"$CARGO_TARGET_DIR/site\" && cp -R app/web/assets/. \"$CARGO_TARGET_DIR/site/\""],
]
commands = [
    ["cargo", "zigbuild", "--release", "--locked",
     "--target", "{rust_arch}-unknown-linux-gnu.2.36",
     "--manifest-path", "app/Cargo.toml", "-p", "server"],
]

[[output.image]]
name = "server"
repository = "shop/server"
target_files = { "{rust_arch}-unknown-linux-gnu/release/server" = "/usr/local/bin/server" }
shared_files = { "site" = "/srv/site" }      # from the shared target directory
```

- Shared commands run before `build.commands` (or alongside them, see
  below), from the same working directory, with the same tools and
  toolchains. A build for several
  platforms runs them once, with its first platform; the other platforms
  skip them (their log says so) and copy the same outputs into their images.
  A build for one platform (a deploy) runs them every time, first.
- Their target directory is `<cache>/target/shared`, the same for every
  platform: it is their `$CARGO_TARGET_DIR`, and every command of the build
  finds it in `$PICELI_SHARED_TARGET_DIR` (set only when the spec declares
  shared commands). A later per-platform command reads their outputs there,
  and an image copies them with `shared_files` (paths relative to that
  directory). Write their outputs there, not into the stage: the stage is
  synchronised again for each platform, which removes anything the build
  wrote into it.
- They cannot use the node's facts: a placeholder (`{rust_arch}`,
  `{page_size_log2}` …) in a shared command or a `shared_files` path is
  refused (`invalid-spec`). A `build.env` value that uses a placeholder is
  not set for them; the others are. The plan preview shows both
  (`shared_commands`, `shared_env`).
- The plan hash and the provenance cover them. Each runs as a step of kind
  `shared-<n>` with platform `any`; a multi-platform receipt lists it once,
  in `steps` and in `shared_commands` (`ran_with`: the platform whose run
  ran it, and its steps with their times).
- A spec without `shared_commands` builds, hashes and records exactly as
  before.

Piceli does not find such steps by itself: a command whose arguments are the
same for every platform still sees its platform's `$CARGO_TARGET_DIR` and
`build.env`, and its outputs land in that platform's target directory, so
running it once is only correct when the spec says so.

### Shared commands alongside the platform commands (0.78.0)

By default the shared commands finish before the first platform's commands
start, so a platform command may read their outputs. When no platform
command reads them (only images do, through `shared_files`), the build can
run both at once:

```toml
[build]
shared_commands_alongside = true
```

- The shared commands start at the same time as the first platform's
  commands, in a thread of their own. They keep their own target directory
  (`<cache>/target/shared`, the platform's is `<cache>/target/<arch>-<page
  size>`), so cargo's build-directory lock never makes one side wait for the
  other. Both share `CARGO_HOME`; cargo's package-cache lock covers that
  (you may see a short "waiting for file lock" line).
- An image is assembled once its platform's commands have finished and
  every shared command that names it has finished (every shared command,
  for a plain argv entry; see the next section for `images`). The
  platform's `[[output.files]]` need only its commands. The next platform
  starts once the first platform's images are assembled, so a two-platform
  build takes about the longer of the two sides plus the second platform.
- The first failure on either side fails the build as before and stops the
  other side: its running command gets `SIGTERM`, then `SIGKILL` five
  seconds later, and is recorded with state `cancelled`. The error, the
  receipt's `steps` (the failing step last) and the log name the failing
  command; the log also says which command was stopped and why.
- A platform command must then not read the shared outputs: they may not
  exist yet. Leave the field out when one does.
- The field is part of the spec digest and the plan hash (and the plan
  preview shows it) only when it is `true`; it needs `build.shared_commands`
  (`invalid-spec` otherwise).

Every step of a host build records `start_seconds` (0.78.0): when it started,
in seconds from the start of the whole build (all platforms), next to its
`seconds`. Steps that overlap show it: `piceli gitops builds` prints the
wall time of the commands and, when they overlapped, the sum as `of work`.

## Steps for some images only (0.68.0)

A composition controller builds only the images whose change key changed
(see {doc}`compositions`). Every command still ran for them, and every image
was assembled. To skip the steps of an image that did not change, write the
command as a table that names its images, in `build.commands` or
`build.shared_commands`:

```toml
[build]
tools = ["cargo", "sh"]
shared_commands = [
    { run = ["sh", "-ec", "cargo build --release -p site --target wasm32-unknown-unknown"], images = ["site"] },
]
commands = [
    { run = ["cargo", "build", "--release", "-p", "api"], images = ["api"] },
    ["cargo", "build", "--release", "-p", "common"],   # a plain list: every build
]
```

- A build of some images runs a table command only when one of its
  `images` is among them, and assembles, packages and pushes only those
  images. The other images keep the image they already have.
- A plain argv list runs in every build, as before.
- `images` lists 1 to 32 names of `[[output.image]]` tables of the same
  spec, each once; `run` is checked like a plain command. Anything else is
  refused when the spec is loaded (`invalid-spec`).
- The plan, its preview and its hash hold only the commands and images the
  build runs, so a build of `api` alone has another plan hash than a build
  of every image. A local `piceli artifacts build-spec run` builds every
  image and runs every command.
- `$PICELI_SHARED_TARGET_DIR` stays set when the build runs none of the
  shared commands: a command can read their outputs of an earlier build.

(host-builds-reuse)=
## Reuse a development run's output (0.103.0)

A step that a development run already did, with the same inputs, need not
run again. When a run published its output on the build host
(`piceli dev run --publish site=... --reads ...`, see
{ref}`dev-builds-publish`), a command table may take it. A long table is
easier to read as an array of tables (every entry of the list is then a
table):

```toml
[build]
tools = ["cargo", "sh"]

[[build.shared_commands]]
run = ["cargo", "build", "--release", "--target", "wasm32-unknown-unknown", "-p", "web"]
reuse = "site"
reads = ["crates", "Cargo.toml", "Cargo.lock"]
reuse_command = ["cargo", "build", "--release", "--target", "wasm32-unknown-unknown", "-p", "web"]
reuse_profile = "wasm"
reuse_into = "$CARGO_TARGET_DIR/wasm32-unknown-unknown/release"
```

- `reuse`: the output's name (`--publish NAME=...`).
- `reads`: the paths its key is made from, relative to the context root.
  Use the same paths as the run's `--reads` (relative to the repository
  root): the keys match when the context stages the repository root and
  every tracked file under those paths.
- `reads_context`: the context a bare `reads` path is in; needed when the
  build has more than one context.
- (0.105.0) `reads` may also name other contexts: `"CONTEXT:PATH"`, such as
  `reads = ["crates", "lib:src"]`. This is the build side of the run's
  `--reads SOURCE:PATH`: give the context the name of the run's source. A
  path with the `reads_context` name in front is the bare path. Every path
  of every context is in the key. A context the spec does not declare is
  refused when the spec is read (`reuse-reads-unknown`).
- (0.105.0) `reuse_env`: the variables of the run's `--env`, as a table
  (`reuse_env = { CARGO_INCREMENTAL = "0" }`). They are in the key, so a
  run with other variables is another output. Leave it out for a run with
  no `--env` (the key is then the one of 0.104.0).
- (0.105.0) `reuse_toolchain`: an argv whose output is the toolchain
  version (`["rustc", "--version"]`), for a run published with
  `--key-toolchain`. It runs through the build's own pinned tools, so its
  first word must be in `tools`. When it cannot be read (not a declared
  tool, or it fails) the build log says `toolchain version not read`, the
  key is made without it and so the run's output is not found (a miss,
  never a wrong reuse): put the version in `reuse_command` instead.
- `reuse_command` and `reuse_profile`: the run's command (its argv, word
  for word) and profile name.
- `reuse_into`: where the output goes: a path relative to the build's
  working directory, or `$CARGO_TARGET_DIR[/...]` (the command's target
  directory). A directory output's contents become that directory (0.105.0:
  it replaces it whole); a file lands in it by its name. It may use the node's placeholders, except in a shared command.
- `reuse` without `reads`, `reuse_command`, `reuse_profile` and
  `reuse_into` (or one of them without `reuse`) is refused when the spec is
  loaded (`invalid-spec`). `images` may be given too. The spec digest and
  the plan hash cover every field.

At run time the step computes the key over the staged files under
`reads`, the same way the run did, and looks in `$PICELI_DEV_OUTPUTS` (set
by `piceli builder serve`, which mounts the docker host's development cache
read-only into its build container):

- a stored output: copied into `reuse_into`, the command does not run; the
  log says `reused site (key <k>)`. (0.105.0) A **directory** output
  replaces the directory `reuse_into` whole: it is copied to a temporary
  sibling and swapped in, so a file of an earlier build does not stay, and
  a failure leaves the old directory as it was (the step then builds). A
  **file** output replaces the file of that name, as before. An output
  stored by 0.104.0 (no kind in its record) is merged as before;
- none: the command runs as before; the log says
  `built site (no stored output for key <k>)`. A miss never fails the
  build, and a build without `$PICELI_DEV_OUTPUTS` (in the cluster, on
  your laptop) always builds.

(host-builds-reuse-wait)=
**One build per key (0.124.0).** When a development run on the same host is
making that key right now (it was started with `--publish` and has not
ended), the step waits for it and takes its output:

- the log says `waiting for run <id>, which is making site`, then once a
  minute that it still waits, and at the end how long it waited;
- when the run fails, is cancelled or dies, the step runs its own command at
  once, as for any miss;
- the wait has an end: the command's `timeout_seconds`, or half of the time
  the whole build has left, whichever is shorter. Then the step runs its
  command;
- a cancelled build stops waiting.

It works in one direction: a development run does not wait for a host build,
which has the outputs read-only. The run's client and the builder must both
be 0.124.0 or newer; with an older one, both build, as before.

The receipt's step carries `reuse` (`name`, `key`, `outcome`: `reused` or
`built`, and after a wait `waited_for`, `waited_seconds` and, 0.149.0,
`waited_outcome`: `taken`, `maker-ended`, `gave-up` or `not-copied`); `builder
serve` sends it with the steps and `piceli gitops builds` shows it after the
command times (`; reused site after waiting 320s for run <id>`). In the
build's trace the wait is a span of its own ({doc}`opentelemetry`).

(host-builds-derived)=
## Derived images (0.89.0)

A release often adds one small file (its number) to an image the test
environment already ran. Rebuilding for that takes minutes and ships digests
nobody tested. A **derived image** instead takes a built image of the same
spec, by its digest, and appends the files as one layer. Nothing is compiled
and no command runs:

```toml
[context.release]
source = "decisions"
include = ["release/**"]

[[output.image]]
name = "web-base"
repository = "shop/web-base"
contexts = ["app"]                     # the base no longer reads the decision
# base, target_files, entrypoint ... as usual

[[output.image]]
name = "web"
repository = "shop/web"
from = "web-base"                      # another [[output.image]] of this spec
files = { "release/release.json" = "/usr/local/share/release.json" }   # from the stage
contexts = ["release"]                 # only these feed its key
```

- A derived image takes only `name`, `repository`, `from`, `files`,
  `contexts` and `labels`. Anything else (`base`, `target_files`,
  `entrypoint`, `user` ...) is refused when the spec is loaded
  (`invalid-spec`). `from` must name a built `[[output.image]]` of the same
  spec: not itself, not another derived image. Each `files` key must be in
  a context the image reads, and a command's `images` cannot name it.
- **Its change key** (see {doc}`compositions`) is the base image's key plus
  the files of its own contexts. A new release decision changes only the
  derived keys; a change of the base changes both.
- **No build.** When only derived keys changed, a composition controller
  claims no build host and starts no build Job. It reads the base image the
  environment already recorded for the base's key, pinned by digest, and
  appends the files in the cluster registry over the OCI (Open Container
  Initiative) Distribution API, as `crane append` does: the base layers and
  config are kept, the config's `rootfs.diff_ids` and `history` get one
  entry, and a new manifest is pushed by digest. The base layers are mounted
  from the base's repository, not downloaded.
- **Never from a rebuilt base.** When the base's key is the one the
  environment last recorded but the controller lost its image record, the
  controller does not build the base again on its own: the step fails with
  `derived-base-unrecorded`. Rebuild it on purpose with
  `piceli gitops sync ENV --component BASE`.
- **Several platforms.** A base that is an OCI image index gets one derived
  manifest per platform and a new index over them (attestation manifests of
  the base are left out).
- **The same files give the same layer**: sorted entries, `mtime` from
  `build.source_date_epoch`, root owner, modes `0644`/`0755`, a gzip header
  without name or time. One layer blob is shared by every image derived with
  the same files.
- **Recorded like a built image**: digest, `pull_ref`, and a provenance
  record with `builder: derive`, `derived_from: {image, digest}`, the added
  files' sha256 and the layer digest. The status, `piceli gitops history`
  and `piceli gitops show --json` show `derived_from` on the derived
  component, so a release can compare it with the digest of the run that
  passed. The SLSA (Supply-chain Levels for Software Artifacts) provenance
  statement (build type `https://piceli.dev/derived-image/v1`) names the
  base digest and each file's sha256; it is attached to the image as an OCI
  referrer when the registry takes it.
- The controller, its builder image and every build host must run 0.89.0
  or later: an older one refuses a spec with `from` (`invalid-spec`).
- **Only a composition controller makes them.** `piceli artifacts
  build-spec run` refuses a spec with a derived image
  (`derived-image-local-unsupported`). A `piceli deploy` outside a
  composition does not make them either: an app that uses one is refused
  (`pipeline-image-unknown`).
- To add a file to an image that is already in a registry, for example a
  release number at release time, use `piceli artifacts copy --append`
  (0.131.0, {ref}`artifacts-copy-append`): the same layer, no spec.

## The toolchain the source pins

By default a command uses whatever Rust, node or wasm tools the build
machine has: on a laptop your own, in the cluster the builder image's. A spec
can instead pin them in `[build]`, so the build follows the source:

```toml
[build]
tools = ["cargo", "sh"]
commands = [["sh", "-c", "cargo build --release --target wasm32-unknown-unknown && wasm-bindgen … && wasm-opt …"]]
toolchains = { rust = "app/rust-toolchain.toml", node = "app/.nvmrc", wasm-bindgen = "app/Cargo.lock", binaryen = "123" }
```

Every key is optional. A value is a path relative to the stage root
(`<context>/<file>`, and the context must include the file) or, except for
`rust`, a version:

| Key | Reads | Installs |
| --- | --- | --- |
| `rust` | a `rust-toolchain.toml` (or legacy `rust-toolchain`): channel, targets, components, profile; plus the build platform's `<arch>-unknown-linux-gnu`, which a host build links for | `rustup toolchain install` into `<cache>/toolchains/rustup` |
| `node` | a `.nvmrc` or `.node-version` holding an exact version, or `"24.11.0"` | the `nodejs.org` tarball, checked against that release's `SHASUMS256.txt` |
| `wasm-bindgen` | the `wasm-bindgen` version of a `Cargo.lock`, or `"0.2.114"` | `cargo install --locked wasm-bindgen-cli --version …`, with the pinned Rust |
| `binaryen` | a file holding a version, or `"123"` | the GitHub release tarball, checked against its published `.sha256` |
| `go` (0.94.0) | a `go.mod` with a `toolchain go1.26.11` line, or `"1.26.11"`; a `go 1.26` line alone is a minimum, not a release, and is refused | the `go.dev` tarball, checked against the sha256 in `https://go.dev/dl/?mode=json&include=all` |

- **Plan.** The versions are read from the scanned contexts. The plan hash
  and the preview cover them, and a composition's image change key covers
  the pin files (even in a context the image does not read), so changing a
  pin rebuilds. A node alias (`lts/*`) or a major alone (`24`) is refused:
  it would not give the same tool tomorrow.
- **Install.** Each tool is installed once per cache, keyed by its version
  (Rust: by the parsed pin), under a file lock, so concurrent builds install
  it once; a done-marker lets the next build skip it. Downloads are for the
  machine that runs the commands (`linux` or `darwin`, `amd64` or `arm64`);
  in the cluster that is the builder node. `rustup` and `cargo` are looked
  up on the commands' `PATH`, then on yours.
- **Run.** `RUSTUP_HOME` and `RUSTUP_TOOLCHAIN` select the pinned Rust (the
  rustup proxies of a declared `cargo` honour them; `build.env` cannot set
  them), and the `bin` directories of node, wasm-bindgen, binaryen and go
  come first on `PATH`. Commands still start declared tools only: call
  `node`, `wasm-bindgen`, `wasm-opt` or `go` from a declared `sh`, a build
  script or a cargo command. A pinned Go also sets `GOTOOLCHAIN=local` (no
  other Go is downloaded), `GOMODCACHE=<cache>/go/mod`,
  `GOCACHE=<cache>/go/build`, `GOPATH=<cache>/go/path` and
  `GOFLAGS=-modcacherw -trimpath` (the module cache stays removable);
  `build.env` cannot set them, and `build.tools` cannot list `go` (a declared
  tool runs this machine's own go).

```text
<cache>/toolchains/rustup/                          RUSTUP_HOME
<cache>/toolchains/node/<version>-<os>-<arch>/bin
<cache>/toolchains/binaryen/<version>-<os>-<arch>/bin
<cache>/toolchains/wasm-bindgen/<version>-<os>-<arch>/bin
<cache>/toolchains/go/<version>-<os>-<arch>/bin     (GOROOT is its parent)
<cache>/toolchains/<tool>-<key>.done
<cache>/go/mod, <cache>/go/build                    GOMODCACHE, GOCACHE
```

Installing needs public HTTPS once per version. The receipt's `toolchains`
records each tool's pin, whether this build installed it, how long it took,
and the download's URL and sha256; the provenance records the pins and the
downloads (below). Development runs read the same pins ({doc}`dev_builds`).

(host-builds-collector)=
## An OpenTelemetry Collector (0.94.0)

An image can be an OpenTelemetry Collector holding only the components you
list. Piceli builds it with OCB (OpenTelemetry Collector Builder) and the Go
the spec pins; you write no command:

```toml
[build]
toolchains = { go = "1.26.11" }        # or "<context>/go.mod" with a toolchain line

[context.conf]
path = "otel"
include = ["config.yaml"]

[[output.image]]
name = "collector"
repository = "shop/collector"
base = "scratch"                       # or a base pinned by digest
user = "10001:10001"
files = { "conf/config.yaml" = "/etc/otelcol/config.yaml" }
cmd = ["--config", "/etc/otelcol/config.yaml"]

[output.image.collector]
version = "0.166.0"                    # the OCB and collector release, exact
receivers = ["otlp", "statsd"]
processors = ["memory_limiter", "resource",
              "github.com/open-telemetry/opentelemetry-collector-contrib/processor/k8sattributesprocessor v1.5.0"]
extensions = ["health_check", "file_storage"]
exporters = ["otlp_http"]
# connectors = [], binary = "/otelcol", notices = "/THIRD-PARTY-NOTICES"
```

- **Components.** Each entry is a short name (its module at `v<version>`)
  or a full pin `"<module path> v<semver>"`. Short names: receivers `otlp`,
  `statsd`, `mongodb`, `rabbitmq`, `prometheus`, `hostmetrics`, `datadog`
  (0.106.0); processors
  `batch`, `memory_limiter`, `resource`, `attributes`, `filter`,
  `transform`; exporters `otlp`, `otlp_http`, `debug`; extensions
  `health_check`, `file_storage`, `zpages`. Renamed types take both
  spellings (`otlphttp`, `memorylimiter`, `healthcheck`, `filestorage`).
  `k8sattributes` is a stable module with its own version (v1.5.0 at
  collector 0.166.0), so it needs the full pin. An unknown name, a module
  listed twice, or a collector without a receiver or an exporter is refused
  (`invalid-spec`, the message lists the known names).
- **A fork's module (0.112.0).** To carry a fork's change to one component
  until upstream merges it, write the entry as
  `"<component> => <module path> <version>"`:

  ```toml
  receivers = ["otlp",
               "statsd => github.com/example/opentelemetry-collector-contrib/receiver/statsdreceiver v0.166.1-0.20261212000000-abcdef123456"]
  ```

  The left side is the component as usual (a short name or a full pin);
  the right side is the fork's module path and its version, a semver or a
  Go pseudo-version (`vX.Y.Z-0.<date and time>-<12 hex of the commit>`).
  The manifest keeps the upstream `gomod` and adds OCB's
  `replaces` line `"<upstream module> => <fork module> <version>"`. The fork
  must be the same component (a path ending in the same directory, here
  `/statsdreceiver`). A local directory (`./x`, `/x`, or no version), a
  version that is not a semver, or another component's module is refused
  (`invalid-spec`). The notices list the fork under its own path, with its
  own licence, and say which module it replaces; the receipt and the
  provenance list the replacement, and the manifest's sha256 changes with
  it.
- **What runs.** After the spec's own commands (if any), for each platform:
  Piceli writes the OCB manifest (the distribution and only those
  components; OCB adds its default configuration providers) to
  `<target>/piceli-collector/<image>/manifest.yaml`, runs `go install
  go.opentelemetry.io/collector/cmd/builder@v<version>` (into
  `<cache>/go/ocb/`), then OCB with `CGO_ENABLED=0`, `GOOS=linux` and the
  platform's `GOARCH`. The steps are `collector-<image>-install`,
  `-build` and `-notices`. A build of other images only skips them.
- **The image.** The binary goes to `binary` and is the entrypoint. A
  collector image cannot set `target_files`, `shared_files` or
  `entrypoint`; it takes `files` (a configuration), `dirs`, `cmd`, `env`,
  `user`, `labels` and `base` as usual. The spec needs `toolchains.go`
  (`invalid-spec` names the key); `build.tools` and `build.commands` become
  optional.
- **Notices.** Piceli runs `go version -m` on the binary and writes
  `/THIRD-PARTY-NOTICES`: Go's own `LICENSE`, then for each linked module (by
  path and version) its `LICENSE*`, `LICENCE*`, `COPYING*` and `NOTICE*`
  files from the module cache. A module without one uses the files of its
  nearest parent module in the list and says so; with none, the build fails
  (`collector-licence-missing`).
- **Records.** The SBOM lists every linked module (`pkg:golang/<path>@<version>`,
  its `go.sum` hash as a comment) and the Go standard library; the
  provenance and the receipt record the version, the components (and their
  replacements) and the manifest's sha256. The plan hash, the spec digest and a composition's
  change key cover the table.

Building needs public HTTPS (the Go module proxy) the first time; set
`GOPROXY` in `build.env` to use another proxy. A pinned Go older than the
collector's `go.mod` needs stops the build (`GOTOOLCHAIN=local` downloads no
other Go). A full example: `examples/builds/otel-collector/host-build.toml`.

## Several platforms

A `host-build.toml` may declare `platforms = ["linux/amd64", "linux/arm64"]`
in `[build]`. `piceli artifacts build-spec run --spec host-build.toml` then
builds every platform (without a node: the platform's facts, 4 KiB pages)
and joins each image's manifests in an OCI image index; `piceli artifacts
publish` pushes them for other people's clusters. See
{doc}`publishing_images`. `piceli deploy` still builds for its one node,
and the node's platform must be in the list. A GitOps pipeline
environment (0.74.0) builds every declared platform and records the index
digest, so a release can copy it by digest (see
{ref}`pipeline-declared-platforms`). Steps that are the same for every
platform (a `wasm32` bundle) run once when declared in
`build.shared_commands` (see above).

### Platforms at once (0.114.0)

A build host's `piceli builder serve` builds the platforms of one build at
the same time when the host has free slots: the `slots` its `BuildHost`
declares, less the development runs running on it, at most the build's
platforms (`build job-run --parallel N`). A host with one slot, or every slot busy,
builds one platform after another, as before. `piceli artifacts build-spec
run --parallel N` does the same for a local build (default 1).

- The first platform runs `build.shared_commands`; the others wait for them
  before their own commands (with `shared_commands_alongside`: only before
  assembling their images).
- The contexts are staged once for all platforms, so a platform command must
  not write into the source tree: write under `$CARGO_TARGET_DIR`, which is
  per platform.
- The first platform to fail stops the others and its error is reported.
  The receipt is the same as one platform after another, in the same order.
- Each log line starts with its platform (`[linux/arm64] `).

Two platform builds on one machine share its CPUs, and a `cargo` build
already uses every core: the gain depends on the host (on a machine with
many cores, or steps that wait on the network or a single thread, it is
larger). Measure both ways (`piceli gitops builds` shows each step's
times) before giving a host more slots for this.

### Early platform (0.114.0)

An environment declared with `early_apply=True` can deploy as soon as its
nodes' platform is built, before the other platforms end (see
[GitOps](gitops.md)). The controller then asks the build host for an early
platform, and the host runs `build job-run --early-platforms`:

- The build prints a `PICELI-PLATFORM-BUILT` line once each platform's
  images are built. That platform builds first, and with platforms at once
  it is handed over as soon as it is done, without waiting for the others.
- On that platform's line the host pushes its images at once and tells the
  controller (`build-platform`, each image's single-platform digest). The
  other platforms keep building meanwhile.
- At the end the host pushes the other platforms and the image index, as
  before, without pushing the early platform again, and sends `built`.
- A failed early push fails the build, as any failed push does. The build
  goes on until it ends, then reports the failure.

## The cache directory

`Build.spec(..., cache_dir="…")` (relative to the declaring file) sets where
the stage, the shared target directory and the base blobs live; the default
is `<state_dir>/toolchains/host-build`, reported by `piceli cache status`
under `toolchains` and `blobs`. Builds that share a cache share their
compiled dependencies, except across architectures and page sizes: the shared
target directory is `<cache>/target/<architecture>-<page size>` (for example
`arm64-16384`), so builds for 4 KiB and 16 KiB pages keep separate caches
instead of recompiling jemalloc and everything above it on each switch.
`build.shared_commands` use `<cache>/target/shared`, shared by every
platform. A `.lock` file per build name keeps two runs from
syncing the same stage at once. Deleting the directory is always safe: the
next build compiles and pulls again.

**Nothing cached is trusted by its name alone (0.22.0).** A staged file is
reused only when its size and sha256 match the context's; a blob (a base
layer, a manifest, a config) only after its bytes were hashed again and
matched its digest. A blob that does not match (a faulty disk or memory, a
write cut short) is removed, fetched or written again, and the build says
so in its log:

```text
[piceli] cache-corrupt: blob sha256:3c1f… discarded (content hashes to sha256:9a0e…); fetching or writing it again
```

On a build host (`piceli builder serve`) that line is a health event for
the machine, as it is for the cluster's builder node when its build Job
fails (see {doc}`dev_builds` and {doc}`gitops`).

## Building in the cluster

`piceli build job` (and `piceli.artifacts.cluster_build.run_build_job`) runs
the pipeline's host builds as a Kubernetes Job on a labelled builder node
(default selector `piceli.io/builder=true`, `kubernetes.io/arch=amd64`), so a
push can be built without a laptop:

```console
$ piceli build job deploy/app.py:pipeline --commit <sha> --cache-key wp/fix-1 \
    --image registry.example/builder@sha256:… --repo https://git.example/shop.git
$ piceli build job … --approve <plan hash>
```

The first command prints the plan (Job, cache claim, node facts, hash; exit
`3`); `--approve HASH` runs it. The Job fetches exactly `--commit` (the
credentials come from the Secret `--git-secret`, keys `username` and
`password`, and reach Git only through `GIT_ASKPASS`: never a URL, argument
or log line), builds every `--platform` (default `linux/arm64` and
`linux/amd64`; the arm64 image is cross-built with the tools the spec
declares, such as `cargo-zigbuild`), and pushes each image by digest to the
node registry, sending only the blobs it lacks. The builder image is pinned by
digest and holds `piceli` and the declared tools.

The cache lives on a claim `piceli-build-cache-<branch>-<page sizes>`,
created when missing and kept after the Job: one per branch (`--cache-key`)
and per set of page sizes, with a separate target directory per architecture
and page size inside it. Node facts come from the build's declared
`node_facts`, else the target node (API, else the cache above), else the
platform's 4 KiB defaults.

The receipt has the shape of a local host build's (first platform's images in
`outputs.images`) plus `delivered` (per platform and image: repository,
manifest digest, `pull_ref`), `platform_receipts` (the other platforms), and
`job` (name, commit, cache claim, plan hash, seconds); the command writes it to
`--receipt-out` (default `<state_dir>/cluster-builds/<commit>.json`). A failed
or timed-out Job raises `cluster-build-failed` with a scrubbed log tail; the
Job is always removed. A Registry on the node's loopback is reached with
`hostNetwork`, so the builder node must be the registry's node (or set
`--registry-url` to an address the Job can reach).

### A digest built on a laptop

`piceli env push BRANCH MODULE:ATTR --receipt FILE` (or `--digest
IMAGE=sha256:…`, repeated) records the digest for a branch environment in
the ConfigMap `piceli-env-<branch>` of the environment's namespace (keys
`images`, `commit`, `pushed_at`), where `env up` and the controller read it.
It plans first (exit `3`, hash) and needs `--approve HASH`; it pushes no
image.

## Receipts

The build receipt (`piceli.build-receipt.v1`) records `builder: {kind: host,
tools: {name: sha256}}`, `node_facts`, and for each image its config digest
(`image_id`), manifest digest, platform, archive path (relative to the
outputs), every layer (`digest`, `diff_id`, `size`, `origin`: `base` or
`build`) and every file the build put in it (`path`, `sha256`, `size`).

With `[[output.files]]` (0.39.0), `outputs.files` maps each file's path
(relative to the output directory) to its sha256, the shape a Docker
`build.toml` receipt has, and `outputs.file_details` gives, per path,
`output` (the `[[output.files]]` name), `file` (the file name), `platform`,
`sha256` and `size`. A spec without files keeps `outputs.files = {}` and has
no `file_details`.

With `[output] symbols` (0.100.0), `outputs.symbols` is `{dir, ids: {build id:
size}, skipped}` (`dir` is `symbols`, relative to the output directory; for
several platforms `outputs.symbols` maps each platform's `<slug>` to it).

## SBOM and provenance

Next to each archive the build writes `attestations/<image>.spdx.json`, an
SPDX 2.3 document (the image by manifest digest, its base by digest, every
file the build put in it with its sha256, and every package pinned by a
staged `Cargo.lock`, with its registry checksum and `pkg:cargo` URL; the
lockfiles pin a superset of what one binary links; for a collector image,
every Go module linked into it, see above), and
`attestations/<image>.provenance.json`, an in-toto Statement v1 with a SLSA
provenance v1 predicate (subject: the manifest digest; the spec and plan
hashes, commands, `env`, node facts, tool digests, source commits,
contexts and base; the pinned toolchains, and each toolchain download by URL
and sha256). The receipt records both by path and sha256. They hold
no local path, secret or process output. The SBOM is deterministic; the
provenance records the build's start and end times.

Each image is then scanned for known vulnerabilities before it is pushed or
recorded (0.94.0): see {doc}`image_scanning`.

## Errors

| Code | Meaning |
| --- | --- |
| `node-facts-unavailable` | The node reports no supported architecture or kernel |
| `node-page-size-invalid` | The `piceli.io/page-size` label is not 4096, 16384 or 65536 |
| `node-platform-mismatch` | `build.platform` differs from the node's |
| `host-tool-missing` | A declared tool is not on `PATH` at plan time |
| `host-output-missing` | An image file does not exist after the build |
| `host-toolchain-invalid` | A pin of `build.toolchains` cannot be read (the message names the file) |
| `host-toolchain-checksum` | A toolchain download does not match its published sha256 |
| `host-toolchain-failed` | A pinned tool could not be installed |
| `base-image-unavailable`, `base-image-invalid`, `base-platform-unavailable`, `base-layer-unsupported` | The base image cannot be used |
| `build-builder-mismatch` | The spec was written for the other builder |
| `host-build-path-not-staged` | A command names a path inside a context that its `include` does not stage |
| `derived-base-unavailable`, `derived-base-invalid` | The base of a derived image cannot be read by its digest, or does not match it |
| `derived-base-unrecorded` | A derived image changed, but the record of its unchanged base is gone; the base is not rebuilt silently |
| `derived-image-local-unsupported` | A local `build-spec run` was given a derived image |
| `collector-notices-failed` | `go version -m` could not list a collector's modules, or a linked module is not in the module cache |
| `collector-licence-missing` | A module linked into a collector has no licence file, and no parent module in the list has one |

`piceli explain <code>` prints the cause and the fix of each.
