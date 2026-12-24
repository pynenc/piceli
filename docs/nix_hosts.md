# Nix host releases

A NixOS host can follow a Git ref of its flake on its own: an agent on the
host finds the newest build of the ref in a binary cache, checks every
signature, fetches the prebuilt system, switches to it, runs your checks
and switches back when one fails. The host never builds and never needs Git
or the repository's credentials, and no cluster is involved: it keeps
working with every cluster down.

The builds come from `piceli dev nix build --publish` ({doc}`dev_builds`),
which signs the closure, its manifest and the ref pointers with the cache's
key.

The GitOps controller can also publish them itself when a tag appears
(0.25.0, a `NixRelease`): the build and the keys stay on a build host. See
[Nix host releases](#gitops-nix-releases) in {doc}`gitops`. A remote
machine that only publishes is declared as a docker host with an SSH
context to itself and `runs=False`, `BuildHost.docker("nix-builder",
context="ssh://builder@builder-1.example.org", runs=False)`, and runs
`piceli builder serve --host nix-builder --publish MODULE:ATTR` (0.25.0):
it claims no image build, and no development run lands on it. `BuildHost.native` would be wrong there: it means
whichever machine runs Piceli.

0.26.0: a `NixRelease` also publishes each new commit of a host that
follows `Branch("main")` (the branch's pointer, no tag: the host's agent
follows the branch's pointer as it does for `dev nix build --publish
--branch`), plans the newest tag or head again on `schedule="daily"` (or a
cron string), and plans a ref by hand: `piceli gitops build web-1 --ref
web-v1.4.0` or the UI's **Build now**. Every one of them passes the
promotion gate (`gate=`) and the approval first. `piceli gitops builds`
shows each publish with its trigger, build host, stages, log tail and the
hosts that run it now; `piceli gitops cancel web-1` stops one. See
[Every build](#gitops-builds) in {doc}`gitops`.

{doc}`single_nixos_host` takes one host from nothing to its first release
with one complete example, and compares it with a Kubernetes environment.

## Declare the host

```python
from piceli.infra import Branch, HostCheck, HostReport, NixCache, NixHost, Tag

cache = NixCache(
    "my-cache-1:<base64 public key>",
    url="s3://nix-cache?endpoint=s3.example.net&region=us-east-1",
    write_credentials="cache-s3-write",  # the builder only
)

web = NixHost(
    "web-1",
    server=web_server,  # a piceli.infra.Server, or "ssh://root@web-1.example.net"
    flake=".#web-1",  # nixosConfigurations.web-1 of the flake
    follow=Tag("v*"),  # or Branch("main")
    cache=cache,
    checks=[
        HostCheck.unit("nginx.service", stable=10),
        HostCheck.http("http://127.0.0.1/healthz", timeout=90),
        HostCheck.command("test", "-s", "/var/lib/app/ready"),
    ],
    report=HostReport(
        "https://collector.example.net:4318",
        headers_file="/run/secrets/piceli/otlp-headers",
    ),
    age_identity="web-1-age",  # its sops-nix key: piceli host secrets
)
```

| Field | Meaning (default) |
| --- | --- |
| `server=` | A `Server` Piceli created (its `Ssh(user=, port=, address=)`) or an SSH target `ssh://[user@]host[:port]` |
| `flake=` | `.#NAME` (the system of `nixosConfigurations.NAME`) or a full `.#ATTR`; the agent switches only to a build of this attribute |
| `follow=` | `Tag(pattern="v*", prereleases=False)` or `Branch(name="main")` |
| `cache=` | The `NixCache` the builds were published to; an `https://` cache can follow a `Branch` only (tags are listed) |
| `checks=` | `HostCheck.unit(UNIT)`, `HostCheck.http(URL)` (2xx), `HostCheck.command(ARG, ...)` (exit 0); each tried every 2 s until its `timeout=` (60 s). With `stable=N` it must keep passing for N seconds, so a unit that starts and dies a few seconds later is rolled back (0.44.0) |
| `report=` | `HostReport(endpoint, headers_file=None, insecure=False)`: OTLP/HTTP logs; a list of them reports to several places (0.131.0, see [Reports](#nix-host-reports)) |
| `second_key=` | An owner's public key that must also sign each release (0.131.0, see [A second signature](#nix-host-second-signature)); default none |
| `build=` | The manifests' name, `--name` of the publish (`NAME` of `.#NAME`, else the host's name) |
| `read_credentials_file=` | The host's file with the cache's read S3 keys. When the cache's bucket declares `S3Key(access="read")` (0.25.0) or the cache names a pair you made, `NixCache(read_credentials=)` (0.25.3): `/var/lib/piceli-host/cache.env`, which `piceli host secrets` writes. Otherwise a sops-nix secret (`/run/secrets/piceli/cache.env` for an `s3://` cache, none otherwise). A path you give is your own file: `host secrets` leaves it alone |
| `scope=` | `None` (the whole system) or `Services(PROFILE, units=[...])` (0.45.0): only a Nix profile and its units follow the releases; see [Only some services](#nix-host-services) |
| `poll_seconds=`, `history=` | How often the agent polls (300) and how many attempts the status keeps (20) |
| `generations=` | How many system generations the host keeps (5, at least 2: a rollback needs the previous one); see [Old systems](#old-systems) |
| `age_identity=`, `age_key_file=` | The local credential with the host's age identity, and where `piceli host secrets` puts it (`/var/lib/sops-nix/key.txt`, sops-nix's `sops.age.keyFile`) |

`Tag("v*")` follows the highest semantic version among the matching tags (an
optional `v`, `MAJOR.MINOR.PATCH`, `-prerelease`). A matching tag
that is not a version is ignored, and the status lists it under
`ignored_tags`. Pre-releases count only with `prereleases=True`. A tag
with build metadata (`v1.2.3+rollbacktest`) is a test tag: the host never
follows it, `piceli promote` never bumps from it, and a host still running
one goes back to the newest release at its next poll (0.44.0). A
declaration that does not hold is refused with `host-invalid` or
`host-check-invalid`.

(nix-host-services)=

### Only some services: `scope=Services(...)`

When the host's NixOS system is managed by hand (`nixos-rebuild`) and runs
more than your product, let the agent release only your packages (0.45.0):

```python
from piceli.infra import Services

shop = NixHost(
    "web-1",
    ...,
    follow=Tag("web-v*"),
    flake=".#packages.x86_64-linux.shop",  # a package, not a system
    scope=Services(
        "/nix/var/nix/profiles/shop", units=["shop-api.service", "shop-worker.service"]
    ),
    checks=[HostCheck.unit("shop-api.service", stable=10)],
)
```

The host's own config points the units at the profile, for example
`ExecStart = "/nix/var/nix/profiles/shop/bin/shop-api"`. On a release the
agent sets that profile to the new build (a new generation) and restarts
only the listed units. A failed restart or check sets the profile back and
restarts them again. It never runs `switch-to-configuration`, never moves
the boot entry, and `generations=` prunes this profile only. So a manual
`nixos-rebuild switch` never reverts a release, and a release never reverts
a manual switch. The system profile (`/nix/var/nix/profiles/system`) is
refused as a service profile.

### Several hosts in one repository: tag prefixes

Give each host its own tag prefix, and release each one with its own
tags:

```python
web = NixHost("web-1", ..., follow=Tag("web-v*"))  # web-v1.2.3
api = NixHost("api-1", ..., follow=Tag("api-v*"))  # api-v0.4.0
```

A tag counts for a host when it matches the glob **and** what follows the
pattern's literal prefix is a version as above. The prefix (`Tag.prefix`)
is the pattern before its first `*`, `?` or `[`, without the digits and
dots of a version it pins:

| Pattern | Prefix | Counts | Never counts |
| --- | --- | --- | --- |
| `v*` | `v` | `v1.2.3` | `web-v1.2.3` (no match) |
| `web-v*` | `web-v` | `web-v1.10.0` above `web-v1.9.0` | `api-v2.0.0`, `v3.0.0`, `web-vNext` (ignored) |
| `web-*` | `web-` | `web-1.2.3`, `web-v1.2.3` | `web-api-1.2.3` (ignored: `api-1.2.3` is no version) |
| `web-v1.*` | `web-v` | `web-v1.4.0` | `web-v2.0.0` (no match) |
| `*` | (none) | `1.2.3`, `v1.2.3` | `web-v1.2.3` (ignored) |

So two hosts with different prefixes never see each other's tags, in the
agent's resolve and ordering ("never older" included), in the pointer
`dev nix build --publish --tag-pattern 'web-v*'` writes, and in the
versions `dev nix gc --tag-pattern 'web-v*' --tag-pattern 'api-v*'` keeps
(see {doc}`dev_builds`). Put the prefix before the first wildcard:
`Tag("*-v*")` has no prefix, so `web-v1.2.3` is not a version for it.
`Tag(...).version(tag)` gives a tag's sort key, `None` when it does not
count.

### Only verified products: `gate=`

`NixHost(..., gate=Promotion(input="app", environment="main"))` (0.25.0)
makes the agent switch only to a build whose signed manifest carries the
promotion gate's verified `pinned` for that flake input and GitOps
environment; any other build is refused (`host-promotion-missing`). The
gate and `piceli promote` are described in {doc}`gitops` (Nix host
releases).

### Private flake inputs: fetched on the build host first

A flake whose `flake.lock` pins a private input (`app =
git+ssh://git@github.com/org/app`) builds on a build host whose build run
holds no Git credential (0.26.0). Before the build, a short fetch step on
the build host fetches each private input into the host's Nix store, with
the attributes `flake.lock` pins, and checks that the tree's `narHash` is
the locked one (else `infra-nix-input-unreachable`, naming both hashes).
It then stores a copy of `flake.lock` in which each fetched input points at
its tree in the store, and the build reads that copy (`nix build
--reference-lock-file`, 0.26.3): it never resolves a private input itself,
and builds the same store path. The credential reaches only that fetch step: never the build run,
the image, an argument, the build log, the cache, the receipt, the manifest
or the published closure.

Which inputs are fetched first:

- the input of the release's promotion gate (`Promotion(input="app")`);
- every input whose locked URL is the repository of a `Source` of the
  composition, by host and path: `git+ssh://git@github.com/org/app`,
  `git+https://github.com/org/app.git`, `github:org/app` and
  `git@github.com:org/app` are one repository;
- the inputs the release declares, `NixRelease(..., inputs={"lib":
  "lib-token"})`: the input's name in `flake.lock` and the credential that
  reads it.

Other inputs are public: the build fetches them as before. The plan (and so
the approval) lists the inputs and the credential of each:

```json
"inputs": [{"input": "app", "url": "git+ssh://git@github.com/org/app",
            "credential": "git", "why": "gate"}]
```

#### Two ways to give the fetch a credential

`NixRelease(..., credentials="host")` (the default) or
`credentials="controller"`:

| | `credentials="host"` (default) | `credentials="controller"` |
| --- | --- | --- |
| Whose credential | The build host's own, read-only, in its Piceli secrets | The composition's Git Secret (`piceli secrets git`), the one the controller clones with |
| Which | A fine-grained read-only token (`git-token`: `git+https` through `GIT_ASKPASS`, `git+ssh` of its host over HTTPS, `github:`/`gitlab:` as Nix's `access-tokens`) or a deploy key (`git-ssh-key`: `git+ssh`) | Its HTTPS token, for the inputs on the hosts of the composition's `Source`s only (the plan's `git_hosts`) |
| Named by | `inputs={"app": "NAME"}`, else `git` | always the controller's |
| Travels | Once, when you set the host up (`secrets backup --only` / `restore`, like the cache key) | Per build: the controller seals it to a one-time X25519 key the host claimed that build with (HKDF-SHA256, ChaCha20-Poly1305, bound to the build and the host); the host opens it in memory and forgets the key |
| Checked | At `builder serve` start (a warning per release and input it lacks), and `builder serve --check` | `piceli cluster status` shows the Git Secret |
| Risk | A build host's own read-only credential lives on it | The composition's token (often wider than read-only) reaches the host for each build; the sealed copy sits in the controller's status until the build answers. A short-lived token per job (a GitHub App installation token) is not minted yet |

Prefer `host` with a read-only token or deploy key per repository;
`controller` saves setting a credential on each build host.

**Owner's steps, `credentials="host"`.** On the build host (or on your
machine, then carried over):

```sh
# A fine-grained token with Contents: read, for that host only:
piceli secrets git-token git --host github.com --prompt
# Or a read-only deploy key, with the host key pinned:
ssh-keyscan github.com > github.known_hosts
piceli secrets git-ssh-key git --host github.com --file deploy_key \
  --known-hosts github.known_hosts
# Made elsewhere: carry it as the cache keys go.
piceli secrets backup --only git --to git.age --recipient AGE_RECIPIENT_OF_mini
piceli secrets restore git.age                        # on the build host
piceli builder serve --cluster infra.py:cluster --host mini \
  --publish infra.py:cache --check                     # every credential present?
```

**Owner's steps, `credentials="controller"`.** Store the composition's
token once (`piceli secrets git --cluster infra.py:cluster --prompt`, as
for its sources), declare `NixRelease(..., credentials="controller")`, and
run `builder serve` on the build host as before: nothing is stored there.

`piceli secrets status MODULE` lists each credential a `NixRelease`
declares in `inputs=` as an owner-made secret (`git-token`; a stored
`git-ssh-key` serves too) needed on its build host: `pending` with the
command that stores it, then, once stored here, the transfer as its next
step (`piceli secrets backup --only NAME --to PATH --recipient <the build
host's age1...>`, then `piceli secrets restore PATH` there), as for the
cache's signing key; `piceli secrets setup` leaves them for you to store
(a token needs its `--host`). With `credentials="controller"` it lists the
composition's Git Secret `piceli-build-git` instead, which lives in the
cluster. Its `nix_inputs` section gives each release's mode.

How each input is fetched, by the fetch step (a native host's Python, or a
`docker run --rm -i` of the run image with the host's `/nix`, as the
publisher; the credential on its stdin only, written to `0600` files in a
`0700` temporary directory removed on every exit). On a docker host both
steps run the image the build run uses (the host's `image`, else the
profile's, else the `DevBuilds` builder image; a host with none is refused
at start, `dev-nix-invalid`) as the run's user, 65532: the container starts
as root with only `SETUID` and `SETGID`, adds a `passwd` entry for 65532
when the image has none (Nix and `ssh` look the user up), drops to it, and
gives it a home it owns, before it reads the request (0.26.1).

- `git+https`: Git asks a `GIT_ASKPASS` script reading those files;
  credential helpers are off for that fetch, so none stores the token;
- `git+ssh` with a token of its host: fetched from the same repository over
  HTTPS (the store path is the same: Nix checks the `narHash`); with a
  deploy key: `GIT_SSH_COMMAND` with the key, `IdentitiesOnly`, and the
  pinned known_hosts (else the host key is taken on first use, each time);
- `github:`, `gitlab:`, `sourcehut:`: Nix's `access-tokens` for that host,
  in the step's `NIX_CONFIG` only;
- without a credential: the host's own access (a public input, or a native
  host's own credential helpers and SSH agent).

Nix's fetcher cache lives in the temporary directory too, so no clone of
the private repository stays on the host. On a native build host each
fetched tree gets an indirect GC root in a temporary directory, held until
the build ended, so a garbage collection in between cannot take it. A docker
host's steps see the host's `/nix` read-only; give it a directory for roots
(0.26.2), and they keep the same roots there:

```python
BuildHost.docker(
    "nix-builder",
    context="ssh://builder@builder-1.example.org",
    runs=False,
    roots_dir="/var/lib/piceli/gcroots",
)
```

`roots_dir` is an absolute directory of the host, writable by uid 65532
(on NixOS: `systemd.tmpfiles.rules = [ "d /var/lib/piceli/gcroots 0700
65532 65532 -" ]`). The fetch step bind-mounts it at the same path,
read-write (nothing else of the host), so the links it makes there are
roots the host's daemon honours; a short step removes the build's
directory when the build ended, on failure too. Without it a collection
between the fetch and the build (seconds) makes the build fail on the
input, and a retry fetches it again. On a docker host the run image
needs `git` (and `python3`). An input that cannot be fetched fails the
release before any build, naming the input, its URL (never a credential)
and the credential tried, and, when the step ended before Git ran, what
docker or Nix said:

```text
infra-nix-input-unreachable: app git+ssh://git@github.com/org/app (credential git over HTTPS): fatal: Authentication failed for 'https://github.com/org/app/'
infra-nix-input-unreachable: app git+ssh://git@github.com/org/app (credential app-read (a deploy key over SSH)): the fetch step ended without a result (exit 125): docker: invalid reference format: repository name must be lowercase.
```

A hand-run publish (`piceli dev nix build --publish`) covers the same
inputs with this machine's credentials when its composition has the
`NixRelease` (`--composition`, or the `--publish` module), and `--input
NAME[=CREDENTIAL]` adds others (see {doc}`dev_builds`). The release's
stages show the step as `inputs`.

(nix-host-second-signature)=

### A second signature: `second_key=`

By default a host installs whatever the cache's key signed. That key and
the cache's write keys live on the build host, so whoever takes over the
build host can install any system, as root, on every host that follows it.

With `second_key=` (0.131.0) a release also needs the signature of a key you
hold somewhere else:

```python
web = NixHost(
    "web-1",
    ...,
    second_key="ssh-ed25519 AAAAC3Nza...",  # the public key; never the private one
)
```

It is an SSH ed25519 key: one with a passphrase in your SSH agent, a hardware
security key (`ssh-keygen -t ed25519-sk`), or one in Piceli's secrets
(`piceli secrets signing-key owner --generate`; that one is a file without a
passphrase). Do not keep it on the build host.

Publish as before. The host sees the release, refuses it with
`host-second-signature-missing`, reports that once, and keeps running what
it runs. Then, from your machine:

```sh
piceli host countersign hosts.py:web v1.4.0            # exit 3: host, commit, system, digest
piceli host countersign hosts.py:web v1.4.0 --agent --approve sha256:<digest>
```

The first command reads the release from the cache, checks it as the host
would, and shows what you are about to sign. The second asks your SSH agent
to sign exactly that and puts the signature in the cache. The host installs
the release at its next poll. Use `--key NAME` for a key in Piceli's
secrets. For a host that follows a `Branch`, leave the tag out.

Your machine may have no write keys for the cache. Then `--output FILE`
writes the signature to a file, and a machine that has them publishes it:
`piceli host countersign hosts.py:web v1.4.0 --signature FILE`. To sign with
OpenSSH alone, write the bytes to sign with `--statement FILE`, run
`ssh-keygen -Y sign -f KEY -n piceli-host-release FILE`, and publish
`FILE.sig` the same way. `--signature` needs no `--approve`: only your key
can make it.

**What is signed.** The host's name, the whole release pointer (build, tag
or branch, commit, system path, manifest digest, publication time, the
cache's signature) and a digest of the contents of every store path the
system needs. The signature is made for the purpose `piceli-host-release`.
So it does not work for another host, another release or another kind of
file. Two hosts that follow the same build need one signature each. A
release published again needs a new one.

**What it protects against:**

- Someone with the cache's signing key and write keys publishes a release:
  the host refuses it.
- They replace a program inside a release you did sign: the host fetches
  it, sees that the contents differ, and does not switch
  (`host-closure-mismatch`).
- They put back an old release that you once signed: the host refuses a
  release published before the newest one it accepted. Going back on
  purpose is `piceli host pin` or `piceli host rollback`.
- A missing, damaged or unreadable signature: the host does not switch.

**What it does not protect against:**

- **A build host that was already taken over when it built the release.** You
  sign what is in the cache, not the source. Check that the commit is
  yours; build it a second time elsewhere if you need more.
- **Someone who has your key, or root on the host.**
- **An old release on a host with no memory.** A newly installed host, or one
  whose `/var/lib/piceli-host/state.json` was deleted, does not know what
  is old. It takes the newest release in the cache that has both signatures.
- **Someone who hides or blocks releases.** With the write keys they can
  delete a release, or publish a higher tag that you never sign: the host
  then waits on that tag and stays on what it runs.

**Turning it on and off.** The key is part of the host's configuration, so
it arrives with a release, and the agent of that release asks for it from
then on. Sign that release too, or its own polls report it as unsigned until
the next one. Changing or removing the key is a release as well, signed with
the key the host has now. If that release fails its checks, the host goes
back to the previous system, whose agent knows no second key. If you lose
the key, switch the host by hand (`nixos-rebuild`) to a configuration with a
new one. Leave the option off a host that rehearses release candidates: each
rehearsal would wait for you.

## Install the agent

```sh
piceli host module hosts.py:web --output hosts/web-1/piceli-host.nix
```

The command writes one self-contained NixOS module: the agent (one
standard-library Python file), its verifier, the host's configuration as
JSON, a systemd oneshot `piceli-host-agent.service` and its timer. Commit the
file and import it from the host's configuration (`imports = [
./piceli-host.nix ];`); Piceli never edits your flake. Install the first
system as usual (`nixos-rebuild`, or an image from `dev nix build --image`).
From then on the agent maintains itself, because it is part of every system
it switches to. Render the module again after you change the declaration or
upgrade Piceli.

## Secrets: one age key, the rest in sops-nix

The module holds no secret. The host's secrets live in Git, encrypted with
[sops-nix](https://github.com/Mic92/sops-nix): the cache's read S3 keys
(never the write ones; since 0.25.0 Piceli can create and install them,
below), the report's headers and your services'
secrets. The only secret Piceli puts on the host is the key sops-nix
decrypts them with, an age identity:

```sh
piceli secrets age web-1-age --generate      # prints age1...: put it in .sops.yaml
piceli host secrets hosts.py:web              # exit 3: the plan and its digest
piceli host secrets hosts.py:web --approve sha256:<digest>
```

`piceli secrets age NAME` stores the identity `0600` in Piceli's
credentials and prints only its public key (`--prompt` imports one,
`AGE-SECRET-KEY-1...`, from stdin). `piceli host secrets` plans first: the
host, the path (`age_key_file=`), mode `0600`, owner root, the public key,
and whether the host has the same key, another one or none. It compares
fingerprints: the host never sends its key back. Approved, the key goes on
ssh's stdin into a temporary file that is renamed over the path, and the
host re-runs its activation (`switch-to-configuration switch`) so sops-nix
decrypts with it. Another key is replaced only with `--replace`
(`host-secret-exists`); the same key is a no-op.

**The cache's read keys from Piceli** (0.25.0). When the cache's bucket
declares `S3Key("cache-read", access="read")`, `piceli infra apply`
creates that pair and stores it (see {doc}`infrastructure`), and `piceli
host secrets` also puts it on the host, at `/var/lib/piceli-host/cache.env`
(`0600` root; `AWS_ACCESS_KEY_ID=` and `AWS_SECRET_ACCESS_KEY=` lines), the
agent's default `read_credentials_file=` for such a cache. The plan's
`cache` shows the path, the credential, a short digest and whether the host
has the same file, another one or none (compared by sha256, never read
back). A different file is a rotated pair: it is replaced without
`--replace`, and nothing is re-activated, since the agent reads the file on
each poll. A host without `age_identity=` gets only this file. The pair is
not read-only at OpenStack (the plan of `infra apply` says
`read_only_enforced: false`); see {doc}`infrastructure` for what that means
and how to limit it. The sops-nix path below still works: give
`read_credentials_file=` the path of your sops secret, and keys you created
yourself.

**A read pair you made yourself** (0.25.3). Where Piceli cannot create the
keys (Infomaniak lets only the account's own user create them), make the
pair by hand (`openstack ec2 credentials create`, signed in as the
project's user), store it with `piceli secrets s3 cache-read --prompt` and
name it: `NixCache(..., write_credentials="cache-write",
read_credentials="cache-read")`. `piceli host secrets` then puts it at
`/var/lib/piceli-host/cache.env` with the same plan, digest and
comparison as a bucket's read key; while it is not stored it refuses
with `infra-credential-missing` and that command.

Declare the secrets in the host's configuration, encrypted to that public
key:

```nix
sops.defaultSopsFile = ./secrets/web-1.yaml;
sops.age.keyFile = "/var/lib/sops-nix/key.txt";
sops.secrets."piceli/cache.env" = { };      # AWS_ACCESS_KEY_ID=... and AWS_SECRET_ACCESS_KEY=... lines
sops.secrets."piceli/otlp-headers" = { };   # Authorization: Bearer ...
```

sops-nix decrypts them to `/run/secrets/piceli/cache.env` and
`/run/secrets/piceli/otlp-headers` (`0400` root), the agent's default for
an `s3://` cache and the path to give `HostReport(headers_file=)`. Any
other path works: `read_credentials_file=` and `headers_file=` take the
`path` of your sops secret. The agent refuses a file that its group or
others can read, or that root does not own (`host-credentials-exposed`). A
`file://` or `https://` cache needs no keys.

## What the agent does

Each poll (one minute after boot, then every `poll_seconds`) goes through
these stages:

1. **resolve**: it reads the signed pointer `piceli/BUILD/refs/heads/BRANCH.json`,
   or lists `refs/tags/` and takes the highest matching version. It refuses
   a pointer that is not signed by the cache's key (`host-signature-invalid`)
   or whose `published_at` is older than one it already saw
   (`host-pointer-replayed`). It never moves to an older version than the one
   it runs.
2. **verify**: it fetches the manifest and checks that its sha256 is the
   pointer's, its signature, its attribute and its system
   (`host-manifest-mismatch`, `host-system-mismatch`). Then it checks the
   store path's `.narinfo`: its signature and that its `NarHash` is the
   manifest's (`host-narinfo-mismatch`). Nothing is fetched into the store
   before all of these hold.
3. **realise**: `nix copy --from` the cache with `builders = ""`,
   `max-jobs = 0`, `substituters = ""`, `require-sigs = true` and only the
   cache's key in `trusted-public-keys`. The host cannot build, and it
   trusts no other key. Then it checks the realised path's NarHash.
4. **activate**: the agent records the attempt as `pending` in its state,
   then runs `PATH/bin/switch-to-configuration test`: the new system runs,
   but the system profile and the boot entry stay on the previous one. The
   switch never restarts the agent itself.
5. **checks**: in order, each with its timeout. A check that hangs fails.
   The first failure stops them.
6. **boot**: only after every check passed, `nix-env -p
   /nix/var/nix/profiles/system --set PATH` and `PATH/bin/switch-to-configuration
   boot` make the new system the profile and the boot default, and the
   pending mark goes.
7. **rollback**: after a failed activation, check or boot step, the agent
   activates the previous system again with `switch-to-configuration test`
   (and, when the boot step had started, makes it the profile and boot
   default again), and marks the build bad. A bad build is not tried
   again until a newer pointer for it (publish the same commit again to
   retry it). A failed fetch is not a bad build: the next poll tries again.

Activating an untested system can break the agent's own run: across a NixOS
release its Python or its unit may change, or a check may hang it, or the
host may reboot. Two things cover that:

- **The boot default moves last.** Until the checks pass, the boot entry is
  the previous system, so a reboot always comes up on it.
- **A pending attempt is recovered first.** When the agent starts (a poll, or
  a `pin`, `unpin` or `rollback` command) and finds an attempt still
  `pending` in its state, it rolls it back before anything else: when the
  new system still runs, it activates the previous one with `test` (and its
  boot entry, when the boot step had started); after a reboot the previous
  one already runs. The attempt is recorded as `rolled-back` with
  `host-deploy-interrupted`, its unfinished stages `interrupted`, and the
  build is marked bad.

Before 0.26.2 the agent ran `nix-env --set` and `switch-to-configuration
switch` first, so the boot default moved before any check, and a run that
died after the switch left the new system active with no record. Render the
module again (`piceli host module`) and switch once to get the new agent:
the switch to it still runs the old agent's sequence.

A system the agent did not switch to (the first install, a manual
`nixos-rebuild`) becomes its current one. When it is a published build, the
agent records its commit and tag.

## Pin, unpin and roll back

```sh
piceli host pin hosts.py:web v1.3.0 --json     # deploy v1.3.0 (older too) and hold it
piceli host unpin hosts.py:web --json          # follow Tag("v*") again
piceli host rollback hosts.py:web --json       # back to the previous system, held
```

Each runs the agent once over SSH (`piceli-host-agent pin TAG`, a command
the module puts on the host's PATH; as root, else `sudo -n`), after a poll
in progress (`host-busy` after 10 minutes). None needs an approval: they go
only to a build that was signed, published and verified, or to the system
the host ran before.

- **pin** resolves the tag's signed pointer and verifies the manifest and
  narinfo as a poll does, then fetches, switches and runs the checks. It may
  go to an older version: that is the point. When a check fails it switches
  back, exits 1 and holds nothing (`host-pin-not-found` when the tag has no
  published build).
- **rollback** switches to the previous system, already in the store
  (`host-rollback-unavailable` when there is none), and runs the checks. It
  also holds that system: otherwise the next poll would deploy the build
  you rolled away from. A second rollback returns to it. A failed check
  switches forward again (exit 1). It marks no build bad.
- **unpin** drops the hold and starts a poll at once: the host deploys the
  newest build of its `follow=` ref again.

A hold lives in `/var/lib/piceli-host/state.json`: it survives reboots and
switches. While it holds, polls deploy nothing (`poll.state` is `held`).
`host status` shows it (`hold`: `pin` or `rollback`, the tag, commit and
`at`), and `host wait` for another build exits 1 at once with
`host-pinned`. Each command reports `piceli.host.pin`, `piceli.host.unpin`
or `piceli.host.rollback` (the request and its outcome) with the deploy's
usual events.

The JSON of the three commands (`piceli.host-control.v1`): `action`,
`state` (`pinned`, `unpinned`, `rolled-back`; `failed` or `rejected` with a
`reason`), `hold`, `current`, `attempt` (its `trigger`, stages, checks and
rollback; `null` when nothing switched), `host` and `target`.

## Old systems

Every switch adds a generation to the system profile, and each one keeps
its whole closure in the store: a 20 GB disk fills with old systems. After
a deploy (a poll, a pin or a rollback) whose checks passed, the agent:

1. deletes the system profile's generations beyond `generations=` (5) with
   `nix-env -p /nix/var/nix/profiles/system --delete-generations +5`. It
   never deletes the current system, the previous one (what `piceli host
   rollback` goes back to) or a held one: when one of them is older than
   the newest five, the agent names the generations it deletes instead of
   `+5` and keeps the newest generation of that system;
2. collects the store (`nix-store --gc`; never `-d`, which deletes every
   old generation), so the space is freed.

Each step has a time limit (10 minutes, one hour for the collection). A
failure or a timeout is reported, `host-prune-failed`, and never fails the
deploy: the next one tries again. A deploy that failed or rolled back
prunes nothing.

The rendered module sets the boot menu's limit to the same number with
`lib.mkDefault` (`boot.loader.grub.configurationLimit` and
`boot.loader.systemd-boot.configurationLimit`), so your configuration can
still set another. The agent's attempt history (`history=`, 20) is separate:
it is a list in the status file, not systems on disk.

`prune` in the status and in each attempt:

```json
{"state": "done", "reason": null, "keep": 5, "current": 7,
 "deleted": [1, 2], "kept": [3, 4, 5, 6, 7], "protected": [],
 "gc": {"state": "done", "reason": null, "paths": 12, "freed": "345.60 MiB",
        "seconds": 41.2},
 "seconds": 41.9}
```

`state` is `done`, `failed` (with `reason: host-prune-failed`; `deleted`
is empty when the deletion failed, `gc.state` says whether the collection
did) or `skipped` (the profile is not a generation link). `protected`
lists generations kept beyond `keep` because they hold the previous or a
held system. `gc.paths` and `gc.freed` come from `nix-store`'s summary
(`null` when it printed none). The OTLP event is `piceli.host.prune`, with
the state, the number of generations deleted, which ones, and what the
collection freed.

## Status and wait

The agent writes `/var/lib/piceli-host/status.json` (`0644`, no secret,
`schema: piceli.nix-host-status.v1`). It holds `current` and `previous`
(store path, commit, tag, ref, `published_at`, `since`, and `pinned`: the
promotion gate's pin of that build from its signed manifest, `input`,
`commit`, `environment`, `verified_run`, `verified_at`, or `null` for a
build published without a gate; a rollback restores the previous build's), `poll` (the last
poll's state and reason), `last_attempt` (its `pinned`, its stages with `seconds`, the
check results, the `rollback`, the `prune`), `history` (the newest
attempts), `prune` (the last one), the ignored tags, the `hold` (or `null`)
and the report's state.

```sh
piceli host status hosts.py:web --infra infra.py:edge --json
piceli host wait web-1 v1.4.0 --infra hosts.py --timeout 1800 --json
piceli host status root@web-1.example.net
```

Both commands read the file over SSH (`BatchMode`, strict host key
checking: the key must be in `~/.ssh/known_hosts`, or pinned by `piceli
infra register` in the infrastructure's state; a server without
`cluster=` is registered for its host keys only). Give a `NixHost`
(`MODULE:ATTR`), the name of one that the `--infra MODULE` declares, or an
SSH target. `--infra` (a module, or `MODULE:ATTR` of its `Infrastructure`)
also gives the server's applied address when its `Ssh` has none, and the
pinned host keys. Every `piceli host` command takes the same arguments. `wait` takes a commit (7+ hex digits) or a tag. It exits
0 once the host runs that build with its checks passed. It exits 1 when the
attempt was refused or failed (`host-deploy-failed`), rolled back
(`host-rolled-back`), or after `--timeout` (`host-wait-timeout`). Its JSON
carries the attempt with its stage times.

Neither command hangs on SSH: each read connects within 10 s, closes a
session silent for 10 s (`ServerAliveInterval=5`, `ServerAliveCountMax=2`)
and gives up after 30 s. A failure has a code and SSH's own message:
`host-unreachable` when no session started (no route, refused, unresolved,
the host key, the login), `host-ssh-failed` when the session broke after
login (it closed with no exit status, the host closed it, or it did not
finish in time; a switch that broke the login shell, PAM or sshd looks like
this). `status` exits 2 with it. `wait` says each new failure once on
stderr and keeps reading until `--timeout`; its `host-wait-timeout` names
the last one (`last_error`). When the host declares a `HostReport`, the
message names its endpoint (and the JSON its `report`): the agent reports
every stage, check and rollback there, so its state is readable while SSH
is not.

Only the newest publication of the rev counts. Publishing the same commit
again retries it, so an earlier failure stays pending once the host has
seen a newer pointer (in its last poll or an attempt in progress), until
the agent records an attempt of that publication. Pass the pointer's
`published_at` from `dev nix build --publish --json` as
`--published-after` to wait for that publication before the host has even
polled:

```sh
piceli host wait hosts.py:web 3f2c1ab --published-after 2026-10-22T10:00:00.000000Z
```

## Every target in one view

`piceli targets` lists every GitOps environment and every NixHost of a
composition in one table (stderr), or one `piceli.targets.v1` object with
`--json`:

```sh
piceli targets --composition infra.py --infra infra.py --json
```

```text
KIND         NAME   WHERE        REVISION                 PINNED           CHECKS      STATE                                    AS OF
environment  main   shop         3f9c2d1e8a7b             product@3f9c2d1  passed 3/3  deployed                                 2026-10-23T09:30:00Z
environment  rc     shop-rc      9e1d0c4b2a33             product@9e1d0c4  failed 2/3  rolled-back (checks-failed-rolled-back)  2026-10-23T09:30:00Z
nix-host     db-1   203.0.113.8  -                        -                none        unreachable (host-unreachable)           -
nix-host     web-1  203.0.113.7  web-v1.2.0 d41c8e7f0a12  product@3f9c2d1  passed 1/1  deployed                                 2026-10-23T09:29:00Z
```

Each row has `kind` (`environment` or `nix-host`), `name`, `where`
(cluster and namespace, or the host's address), the deployed `revision`
(a commit and, for a host, its tag), `pinned` (the product commit it
runs), `checks` (`passed`, `failed`, `running` or `none`, with `at`),
`state` (`deployed`, `deploying`, `waiting`, `held`, `stopped`, `failed`,
`rolled-back`, `unreachable`, `unknown`) with its `reason`, `as_of`, and
`facts`: which source told each fact, `controller` or `host-agent`.

- An environment's `pinned` is its product source's deployed commit: the
  source a promotion gate verified in it, else its only source. Without
  either, `pinned.source` is `null` and `pinned.commits` lists every
  source's commit.
- A NixHost's `pinned` is the host agent's own `current.pinned` (the pin
  in the manifest of the build it runs; `facts.pinned` is `host-agent`).
  From an agent before that field, or when the host is not read, it is
  the `pinned` (`input`, `commit`, `environment`, `verified_run`,
  `verified_at`) of its release in the controller's status, when the host
  runs that release's latest commit; `null` without a gate.

The controller is read once, as `gitops status` reads it: from the
composition's home `Cluster` with its `piceli login` profile, as `gitops
enable` finds it (`--kubeconfig --context` or `--state-dir` win). Without
that profile the environments show `unreachable` (`profile-not-found`,
with the `piceli login` command to run); the hosts declared by `--composition` (its
`NixRelease`s) and `--infra` (its `NixHost`s, with their servers' applied
addresses and pinned host keys) over SSH, in parallel, each within
`--timeout` seconds (default 20). An unreachable source never fails the
view: its rows say `unreachable` with the reason, so host rows still work
with the home cluster down. Exit 0 when every target is reachable and none
failed; 1 when a target failed, rolled back or is unreachable, or its
checks failed; 2 when nothing is named (`targets-input-required`). The UI
shows the same document in its Targets view.

(nix-host-reports)=

## Reports

With `report=`, the agent sends OTLP/HTTP JSON logs to `ENDPOINT/v1/logs`
(`service.name` `piceli-host-agent`, `host.name` the host's name): the
events `piceli.host.deploy.start`, `piceli.host.stage`,
`piceli.host.check`, `piceli.host.deploy.result`, `piceli.host.rollback`,
`piceli.host.rejected`, `piceli.host.pointer`, `piceli.host.pin` and
`piceli.host.unpin`. From
0.38.0 each switch also sends a release marker, `piceli.release`
(`deployment.status` `succeeded`, or `rolled_back` after a failed switch or
check, an interrupted run or `piceli host rollback`), with the build's tag,
its commit, the attempt's window and the release before it: see
{doc}`deploy_events`. The resource adds `deployment.environment.name` (the
host's name). They
carry the commit, the state, the reason, the seconds and the deploy's
`piceli.trigger` (`poll`, `pin` or `rollback`); one deploy or command
shares one trace id. A collector that is down never
blocks or fails a deploy. The agent makes one 2-second try per run, keeps up
to 500 records in `otlp-queue.json` and sends them at the next run, even a
run with nothing new. From 0.51.0 a deploy tries once more after its checks
pass, so a release that restarts the collector still delivers its events,
and the last send error stays until a send succeeds: `host status` shows
the report `down` while records wait behind it, with `last_error`,
`last_error_detail` (for example `HTTP 415`), `last_error_at`,
`last_sent_at` and `sent_total`.

**Several endpoints (0.131.0).** A host that reports only to a service it
runs itself loses the report of the release that broke that service. Give it
a second place:

```python
report = [
    HostReport("http://127.0.0.1:4318"),
    HostReport(
        "https://collector.example.org:4318",
        headers_file="/run/secrets/piceli/otlp-headers",
    ),
]
```

Every endpoint gets every record, with its own headers file and its own
queue. They are sent at the same time: one that is down or hangs delays
neither the deploy nor the others, and gets its records at a later run. After
a run the agent waits at most 5 seconds for sends in progress. In the status,
`report.endpoints` lists each endpoint with its `state`, `sent`, `queued`,
`last_sent_at` and `last_error`; `queued: 0` means it accepted everything.
The other fields of `report` are the first endpoint's.

**Every new release pointer, once (0.131.0).** When the agent reads a pointer
it has not seen before, it sends one `piceli.host.pointer` with
`piceli.state` `accepted` or `rejected`, the `piceli.reason`, the tag or
branch, the commit, the store path and the publication time. An unexpected
release shows up within one poll, whether or not it was installed. It is
sent again only when the answer changes, for example once you signed the
release. The status lists the newest 20 under `pointers`, also without
`report=`. The agent reads one pointer per poll, the one it would deploy: a
tag lower than the highest is not read, and a host held by a pin or a
rollback reads none until `unpin`.

**One trace per release (0.52.0).** The build host writes the release's
W3C (World Wide Web Consortium) `traceparent` into the ref pointer it
signs. A deploy from a pointer with a valid one uses its trace id, and its
records carry the parent's span id (`spanId`), so the build, the publish
and the deploy show up as one trace in the collector. `host status` shows
the attempt's `trace_id` and `parent_span_id`. A pointer without one
(older build hosts), or with a bad one, gets a new trace id; `piceli host
pin` and `piceli host rollback` keep their own. Where the `traceparent`
comes from: {doc}`gitops` (`--traceparent`).

## Codes

| Code | Meaning |
| --- | --- |
| `host-invalid`, `host-check-invalid` | The declaration was refused |
| `host-not-found`, `host-address-unknown`, `host-unreachable`, `host-ssh-failed`, `host-status-missing` | `piceli host` cannot load the host or read its status |
| `host-wait-timeout`, `host-deploy-failed`, `host-rolled-back` | Outcomes of `piceli host wait` (exit 1) |
| `host-signature-invalid`, `host-pointer-replayed`, `host-manifest-mismatch`, `host-narinfo-mismatch`, `host-system-mismatch` | The agent refused a build; nothing was realised |
| `host-second-signature-missing`, `host-second-signature-invalid`, `host-closure-mismatch` | The agent refused a release that the owner's `second_key` did not sign, or whose contents are not what it signed; the host did not switch |
| `host-countersign-invalid`, `host-countersign-plan-changed` | `piceli host countersign` |
| `host-cache-unreachable`, `host-realise-failed`, `host-credentials-missing`, `host-credentials-exposed` | The agent could not read or fetch; it tries again at the next poll |
| `host-switch-failed`, `host-check-failed`, `host-rollback-failed`, `host-deploy-interrupted`, `host-build-bad`, `host-report-failed` | An activation, check or boot step failed, or a run died with an attempt pending (rolled back), or the report was not delivered |
| `host-pinned`, `host-pin-not-found`, `host-rollback-unavailable`, `host-busy`, `host-control-unsupported` | `pin`, `unpin`, `rollback`, and `wait` on a held host |
| `host-secret-undeclared`, `host-secret-exists`, `host-secret-plan-changed`, `host-secret-write-failed`, `host-secret-activation-failed` | `piceli host secrets` |

`piceli explain CODE` prints the cause and the fix of each.
