"""One ledger of a machine's cores and memory, for every job on it (0.145.0).

Development runs, image builds, holds and commands started with ``piceli dev
exec`` are each admitted by a rule of their own, and none knows of the others.
The ledger lists them together: what each is expected to use, what it used,
what was already committed when it came, and how long it would have waited in
one queue for the whole machine. It is a **shadow**: it holds nobody back, and
a job never waits for it.

**Where it is.** On the machine, so it works with the cluster's API server
down: in the volume :data:`VOLUME` of a docker host's engine (runs and builds
never mount it), or under ``state_dir/ledger`` of a native host. A native host
and the cluster's builder node use the docker host that declares the same
``machine`` when there is one; a builder node without one has no ledger.

**How a job is in it.** :class:`LedgerJob` starts :mod:`piceli.dev.ledger_agent`
beside the job, on a thread: over the engine's own connection, in the runs'
image (the builder's for a build). It ends the entry when the job's
client dies. A ledger that cannot be reached is said once and changes nothing.

**What it says** is a job's *facts* (:func:`piceli.dev.ledger_agent.facts_of`);
:func:`ledger_attributes` puts them on the job's root span under the same
names, whatever the kind of job.

Importing this module is side-effect free.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from piceli.dev.ledger_agent import number, used

#: The volume of a docker host that holds its machine's ledger.
VOLUME = "piceli-machine-ledger"
#: Marks the containers that keep it.
LEDGER_LABEL = "piceli.io/dev-ledger"
#: Seconds an ending job waits for its last facts.
LEAVE_SECONDS = 2.0
#: Seconds ``piceli dev status`` waits for a machine's ledger.
VIEW_SECONDS = 10.0
#: The most the facts of one job hold as text (a Job's annotation).
MAX_FACTS = 16_000
_NAMES = 10
_CLASSES = ("round", "agent", "normal", "image", "hold")
_SOURCES = ("learned", "declared", "whole-machine", "none")
#: How docker and podman say that ``--pull never`` found no image.
_NO_IMAGE = re.compile(r"no such image|image not known|unable to find image", re.I)
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def agent_source() -> str:
    """:mod:`piceli.dev.ledger_agent` as a ``python3 -c`` program."""
    return Path(__file__).with_name("ledger_agent.py").read_text()


@dataclass(frozen=True)
class Home:
    """Where one machine's ledger is: ``argv(*args)`` runs its program there.
    ``name`` is the build host it is reached through. ``reads``: the same
    program for a look, when that must be started in another way."""

    name: str
    prefix: tuple[str, ...]
    machine: str | None = None
    reads: tuple[str, ...] | None = None

    def argv(self, *args: str) -> list[str]:
        return [*self.prefix, *args]


def _docker_home(host: Any, image: str) -> Home:
    from piceli.dev.hosts import ContainerCli

    argv = ContainerCli(host).argv(
        "run", "--rm", "--pull", "missing", "-i", "--network", "none",
        "--label", f"{LEDGER_LABEL}=1", "--memory", "64m",
        # Root owns a new volume; without capabilities it can do no more.
        "--user", "0", "--cap-drop", "ALL", "--read-only",
        "--security-opt", "no-new-privileges",
        "-v", f"{VOLUME}:/ledger", "--entrypoint", "python3",
        image, "-I", "-c", agent_source(), "/ledger",
    )  # fmt: skip
    # 0.147.0: a look pulls nothing. It waits only for seconds, and the pull
    # it started ended with it, so each look began the same pull again.
    at = argv.index("--pull") + 1
    reads = (*argv[:at], "never", *argv[at + 1 :])
    return Home(host.name, tuple(argv), host.machine, reads)


def home_of(host: Any, dev: Any, image: str | None = None) -> Home | None:
    """The ledger of ``host``'s machine (see the module doc), or ``None``.
    ``image``: one with Python (default the runs'), pulled by the engine when
    it is missing, as a hold's is."""
    from piceli.dev.hosts import machine_mates

    beside = [host, *(machine_mates(dev, host) if dev is not None else ())]
    docker = next((item for item in beside if item.kind == "docker"), None)
    if docker is not None:
        image = image or docker.image or (dev.image if dev is not None else None)
        return _docker_home(docker, image) if image else None
    if host.kind != "native":
        return None
    root = Path(
        host.state_dir or Path.home() / ".cache" / "piceli" / "dev" / host.name
    ).expanduser()
    return Home(
        host.name,
        (sys.executable, "-I", "-c", agent_source(), str(root / "ledger")),
        host.machine,
    )


def homes(dev: Any) -> list[Home]:
    """The ledger of every machine ``dev`` declares hosts on, each once."""
    found: dict[tuple[str, ...], Home] = {}
    for host in dev.hosts:
        home = home_of(host, dev)
        if home is not None:
            found.setdefault(home.prefix, home)
    return list(found.values())


def command_id(command: Sequence[str], *more: str) -> str:
    """The key of a command whose use is learned: the same words, the same key."""
    text = json.dumps([list(command), *more])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def native_capacity() -> dict[str, float]:
    """This machine's, for a ledger kept inside a virtual machine on it."""
    from piceli.dev.measure import host_load

    load = host_load()
    return {
        "cores": number(load.get("cpus")),
        "memory_bytes": number(load.get("memory_total_bytes")),
    }


class LedgerJob:
    """One job's entry, from :meth:`enter` to :meth:`leave`.

    Nothing here raises, and only :meth:`leave` waits, at most
    :data:`LEAVE_SECONDS`, and not at all for a ledger that is still starting. ``facts`` is the last the ledger said (``{}``:
    nothing yet)."""

    def __init__(
        self,
        home: Home | None,
        job: Mapping[str, Any],
        say: Callable[[str], None] = lambda _line: None,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self.home = home
        self.job = dict(job)
        self.say = say
        self.popen = popen
        self.facts: dict[str, Any] = {}
        self._entered = 0.0
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._leaving: bytes | None = None
        self._left = False
        self._done = threading.Event()

    def enter(self) -> LedgerJob:
        """The job is on the machine from now; returns at once."""
        self._entered = time.monotonic()
        if self.home is None:
            self._done.set()
            return self
        threading.Thread(target=self._keep, name="piceli-ledger", daemon=True).start()
        return self

    def _write(self, process: subprocess.Popen[bytes], line: bytes) -> None:
        assert process.stdin is not None
        process.stdin.write(line)
        process.stdin.flush()

    def _keep(self) -> None:
        assert self.home is not None
        why = ""
        try:
            process = self.popen(
                self.home.argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                # A Ctrl-C of the job's is not the ledger's: it ends with its
                # input, once it wrote the job's end.
                start_new_session=True,
            )
            age = time.monotonic() - self._entered
            request = {"op": "enter", "job": {**self.job, "age": round(age, 3)}}
            with self._lock:
                self._write(process, _line(request))
                self._process = process
                if self._leaving is not None:
                    self._write(process, self._leaving)
            assert process.stdout is not None and process.stderr is not None
            final = False
            for raw in process.stdout:
                found = json.loads(raw)
                self.facts = clean(found.get("facts")) or self.facts
                final = bool(found.get("final"))
                if final or self.job.get("detached"):
                    break
            if self.job.get("detached") and process.stdin is not None:
                process.stdin.close()  # the entry stays, the program ends
                process.wait()
            if not final and not self.job.get("detached"):
                tail = process.stderr.read()[-2000:].decode("utf-8", "replace").strip()
                why = (tail.splitlines() or ["it ended"])[-1][:200]
        except Exception as error:  # a record, never a reason to stop a job
            why = type(error).__name__
        finally:
            self._done.set()
        if why and not self._left:
            self.say(
                f"piceli: the ledger of {self.home.name} does not have this job "
                f"({why}); nothing else is affected"
            )

    def wait(self, timeout: float = LEAVE_SECONDS) -> None:
        """Until the ledger has a hold, or cannot have it."""
        self._done.wait(timeout)

    def leave(
        self,
        measured: Mapping[str, Any] | None = None,
        state: str = "ended",
        timeout: float = LEAVE_SECONDS,
    ) -> dict[str, Any]:
        """The job ended; its last facts (once: later calls change nothing)."""
        with self._lock:
            if self._left:
                return self.facts
            self._left = True
            request = {"op": "leave", "measured": dict(measured or {}), "state": state}
            self._leaving = _line(request)
            if self._process is not None:
                try:
                    self._write(self._process, self._leaving)
                except (OSError, ValueError):
                    pass
        process = self._process
        if process is not None:
            self._done.wait(timeout)
        if process is not None and process.stdin is not None:
            try:  # what was written is still read: the program then ends
                process.stdin.close()
            except OSError:
                pass
        return self.facts


def _line(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True).encode() + b"\n"


def _once(home: Home, request: Mapping[str, Any], timeout: float) -> dict[str, Any]:
    """One request and its answer (``{}``: none in time)."""
    try:
        done = subprocess.run(
            home.argv(), input=_line(request), capture_output=True,
            timeout=timeout, check=False, start_new_session=True,
        )  # fmt: skip
        return clean(json.loads(done.stdout.splitlines()[-1])["facts"])
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError):
        return {}


def measured_of(result: Mapping[str, Any]) -> dict[str, Any]:
    """What :class:`piceli.dev.measure.MachineWatch` found, as a ledger's
    ``measured``."""
    cpu, memory = result.get("cpu"), result.get("memory")
    return {
        **(dict(cpu) if isinstance(cpu, Mapping) else {}),
        **{
            key: memory[key]
            for key in ("peak_bytes", "anon_peak_bytes")
            if isinstance(memory, Mapping) and memory.get(key)
        },
    }


# ------------------------------------------------------------------ each kind


def run_job(host: Any, dev: Any, request: Any, run: str, spec: Any) -> dict[str, Any]:
    """The entry of a development run. ``spec``: what its wrapper gets; the
    key is the command key its cache is chosen with."""
    from piceli.dev.model import bytes_of, cpu_of
    from piceli.dev.pod import command_key

    profile = dev.profile(request.profile)
    env = {**profile.env, **request.env}
    cores = (host.cpu if host is not None else None) or profile.cpu or dev.run_cpu
    memory = (
        (host.memory if host is not None else None) or profile.memory or dev.run_memory
    )
    return {
        "id": run,
        "kind": "run",
        "class": request.priority,
        "key": f"{spec['lineage_key']}/{command_key({**spec, 'env': env})}",
        "name": profile.name,
        "host": host.name if host is not None else dev.node,
        "requester": request.requester,
        "declared": {"cores": cpu_of(cores), "memory_bytes": bytes_of(memory)},
        **(
            {"capacity": native_capacity()}
            if host is not None and host.kind == "native"
            else {}
        ),
    }


def build_job(host: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """The entry of a build of ``piceli builder serve``: the same images for
    the same platforms are the same command."""
    images = sorted(str(name) for name in entry.get("images") or ())
    platforms = sorted(str(name) for name in entry.get("platforms") or ())
    kind = str(entry.get("kind") or "build")
    return {
        "id": _UNSAFE.sub("-", str(entry["id"]))[:128].lstrip("._-") or "build",
        "kind": "build",
        "class": "image",
        "key": f"build/{command_id([*images, *platforms], kind)}",
        "name": ", ".join(images)[:200] or kind,
        "host": host,
        "requester": "builder",
    }


def hold_job(record: Mapping[str, Any]) -> dict[str, Any]:
    """The entry of a hold. It has no program of its own: it lasts until it
    is released or its ``until`` passes."""
    from piceli.dev.hosts import _epoch

    return {
        "id": _UNSAFE.sub("-", f"hold-{record.get('at')}-{record.get('by')}")[:128],
        "kind": "hold",
        "class": "hold",
        "name": str(record.get("reason") or "")[:200],
        "host": record.get("host"),
        "requester": record.get("by"),
        "detached": True,
        "until": _epoch(record.get("until")) or 0.0,
    }


def enter_hold(home: Home | None, record: Mapping[str, Any]) -> LedgerJob:
    """``record`` was taken; returns at once. The entry stays when this
    process ends."""
    return LedgerJob(home, hold_job(record)).enter()


def leave_hold(
    home: Home | None,
    record: Mapping[str, Any],
    entered: LedgerJob | None = None,
    timeout: float = LEAVE_SECONDS,
) -> dict[str, Any]:
    """``record`` was released, by whoever took it; its facts. ``entered``:
    its entry, when this process took it (it may still be on its way)."""
    if home is None:
        return {}
    if entered is not None:
        entered.wait(timeout)
    request = {"op": "leave", "id": hold_job(record)["id"], "state": "released"}
    return _once(home, request, timeout)


# ------------------------------------------------------------------ reading


def clean(value: Any) -> dict[str, Any]:
    """The valid part of a job's facts: they come from another machine, a
    Job's annotation or a build's receipt."""
    if not isinstance(value, Mapping):
        return {}

    def amounts(item: Any, *names: str) -> dict[str, float]:
        item = item if isinstance(item, Mapping) else {}
        return {
            name: item[name]
            for name in names
            if item.get(name) == 0 or 0 < number(item.get(name)) < 2**63
        }

    def texts(item: Any) -> list[str]:
        items = item if isinstance(item, list) else []
        return [str(i)[:260] for i in items[:_NAMES] if isinstance(i, str)]

    both = ("cores", "memory_bytes")
    wanted = value.get("expected")
    before, wait = value.get("committed"), value.get("wait")
    if not isinstance(before, Mapping) or not isinstance(wait, Mapping):
        return {}
    source = wanted.get("source") if isinstance(wanted, Mapping) else None
    measured = amounts(
        value.get("measured"),
        "average_cores", "peak_cores", "peak_bytes", "anon_peak_bytes",
    )  # fmt: skip
    return {
        **{
            key: str(value[key])[:128]
            for key in ("id", "kind", "key")
            if isinstance(value.get(key), str)
        },
        **({"class": value["class"]} if value.get("class") in _CLASSES else {}),
        "expected": {
            **amounts(wanted, *both, "runs"),
            **({"source": source} if source in _SOURCES else {}),
        },
        **({"measured": measured} if measured else {}),
        "capacity": amounts(value.get("capacity"), *both),
        "committed": {
            **amounts(before, "jobs", "unknown", *both),
            "held": before.get("held") is True,
            "by": texts(before.get("by")),
        },
        "peak": amounts(value.get("peak"), *both),
        **amounts(value, "over_seconds"),
        "wait": {
            **amounts(wait, "seconds", "estimate_seconds"),
            "open": wait.get("open") is True,
            "for": texts(wait.get("for")),
        },
    }


def ledger_attributes(
    value: Any, measured: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """A job's facts as attributes of its root span, ``piceli.ledger.*``: the
    same names for a run, a build, a hold and a command. ``measured``: what
    is known of a job whose facts were read before it ended."""
    facts = clean(value)
    if not facts:
        return {}
    wait, before = facts["wait"], facts["committed"]
    found: dict[str, Any] = {
        **{key: facts.get(key) for key in ("id", "kind", "class", "key")},
        "expected.source": facts["expected"].get("source"),
        "expected.runs": facts["expected"].get("runs"),
        "committed.jobs": before.get("jobs"),
        "committed.unknown": before.get("unknown"),
        "committed.held": before["held"],
        "committed.by": before["by"] or None,
        "over.seconds": facts.get("over_seconds"),
        "wait.seconds": wait.get("seconds"),
        "wait.open": wait["open"],
        "wait.estimate_seconds": wait.get("estimate_seconds"),
        "wait.for": wait["for"] or None,
    }
    use = used(facts.get("measured") or dict(measured or {}))
    for name, item in (
        ("expected", facts["expected"]),
        ("measured", use),
        ("capacity", facts["capacity"]),
        ("committed", before),
        ("peak", facts["peak"]),
    ):
        for key in ("cores", "memory_bytes"):
            amount = item.get(key)
            if amount is not None:
                found[f"{name}.{key}"] = (
                    round(float(amount), 2) if key == "cores" else int(amount)
                )
    return {f"piceli.ledger.{k}": v for k, v in found.items() if v is not None}


def view(home: Home, timeout: float = VIEW_SECONDS) -> dict[str, Any]:
    """What is on ``home``'s machine now: ``host``, ``machine``, ``up`` and,
    when it answered, ``capacity``, ``committed``, ``free`` and ``jobs``;
    else why not (``detail``)."""
    who = {"host": home.name, "machine": home.machine}
    try:
        done = subprocess.run(
            [*(home.reads or home.prefix), "view"],
            stdin=subprocess.DEVNULL, capture_output=True,
            timeout=timeout, check=False,
        )  # fmt: skip
        if done.returncode == 0:
            return {**who, "up": True, **json.loads(done.stdout)}
        said = done.stderr.decode("utf-8", "replace").strip()
        detail = (said.splitlines() or ["no answer"])[-1][:200]
        if home.reads is not None and _NO_IMAGE.search(said):
            detail = (
                "the image of the runs is not on this engine yet; the next run, "
                "build or `piceli dev exec` there pulls it"
            )
    except subprocess.TimeoutExpired:
        detail = f"no answer in {timeout:.0f}s"
    except (OSError, ValueError) as error:
        detail = type(error).__name__
    return {**who, "up": False, "detail": detail}


def views(found: Iterable[Home]) -> list[dict[str, Any]]:
    """:func:`view` of several machines at once."""
    from concurrent.futures import ThreadPoolExecutor

    items = list(found)
    if not items:
        return []
    with ThreadPoolExecutor(len(items)) as pool:
        return list(pool.map(view, items))


def _use(item: Mapping[str, Any]) -> str:
    return (
        f"{number(item.get('cores')):.1f} cores, "
        f"{number(item.get('memory_bytes')) / 2**30:.1f} GiB"
    )


def view_lines(item: Mapping[str, Any]) -> list[str]:
    """:func:`view` for people."""
    name = str(item.get("machine") or item.get("host"))
    if not item.get("up"):
        return [f"ledger of {name}: not readable ({item.get('detail')})"]
    held = item["committed"].get("held")
    lines = [
        f"ledger of {name} (shadow, holds nobody back): "
        f"{_use(item['committed'])} expected of {_use(item['capacity'])}; "
        + ("held, nothing free" if held else f"free: {_use(item['free'])}")
    ]
    for job in item.get("jobs") or ():
        use = job.get("expected") or {}
        known = {"none": "use not known", "whole-machine": "the whole machine"}
        lines.append(
            f"  {job.get('kind')} {job.get('id')} {job.get('requester') or '-'} "
            f"({job.get('class')}{', ' + str(job['name']) if job.get('name') else ''}): "
            + known.get(str(use.get("source")), f"{_use(use)}, {use.get('source')}")
            + f", {number(job.get('seconds')) / 60:.0f} min"
            + ("; would still be waiting" if job.get("would_wait") else "")
        )
    return lines
