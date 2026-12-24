"""A small ``helm`` for tests: releases and live objects in one JSON file.

:func:`install` writes the program into a directory for ``PATH``. The program
finds its cluster in the kubeconfig (``{"state": FILE, "log": FILE}``), renders
the chart's ``objects.json`` and behaves like Helm 4 where the chart runner
depends on it: revisions and their statuses, a pending release refuses an
upgrade, ``upgrade --install --dry-run=server -o json`` prints the release with
its values, a failed upgrade leaves the revision before it ``deployed``.

``objects.json`` is a list of manifests. A string ``$values.a.b`` becomes that
value, ``$random`` changes at each render, ``$keep`` keeps the live value of a
Secret (Helm's ``lookup``) or makes one, ``$revision`` is the next revision.

A fault (``state["faults"]``, used once) stops one command at one step:
``{"command": "upgrade", "at": "start|pending|applied|end", "do":
"fail|die|hang", "message": TEXT}``. ``$secret`` in a message becomes the
secret values the command was given, plain and in base64.
"""

from __future__ import annotations

import sys
from pathlib import Path

SOURCE = r"""
import base64, fcntl, json, os, signal, sys, tarfile, time, uuid

argv = sys.argv[1:]


def option(name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default


def options(name):
    return [argv[i + 1] for i, item in enumerate(argv) if item == name]


config = json.load(open(option("--kubeconfig")))
namespace = option("--namespace")
TAKES = {"--kubeconfig", "--namespace", "--kube-context", "--output", "--values",
         "--timeout", "--revision"}
words, skip = [], False
for item in argv:
    if skip:
        skip = False
    elif item in TAKES:
        skip = True
    elif not item.startswith("-"):
        words.append(item)
command = "get" if words[0] == "get" else words[0]
args = words[2:] if command == "get" else words[1:]
with open(config["log"], "a") as log:
    log.write(json.dumps({"argv": argv, "env": dict(os.environ), "cwd": os.getcwd()}) + "\n")


class State:
    def __enter__(self):
        self.lock = open(config["state"] + ".lock", "a+")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.data = json.load(open(config["state"]))
        return self.data

    def __exit__(self, kind, *_):
        if kind is None:
            with open(config["state"] + ".new", "w") as stream:
                json.dump(self.data, stream)
            os.replace(config["state"] + ".new", config["state"])
        self.lock.close()


def refuse(message):
    sys.stderr.write("level=WARN msg=\"something\"\nError: " + message + "\n")
    sys.exit(1)


name = args[0]
key = namespace + "/" + name
dry = "--dry-run=server" in argv or command == "template"
given = {}


def merge(into, value):
    for k, v in value.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            merge(into[k], v)
        else:
            into[k] = v


def leaves(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    else:
        yield str(value)


secret = []
for path in options("--values"):
    loaded = json.load(open(path))
    merge(given, loaded)
    if "secret" in os.path.basename(path):
        assert os.stat(path).st_mode & 0o777 == 0o600
        assert os.stat(os.path.dirname(path)).st_mode & 0o777 == 0o700
        secret = list(leaves(loaded))


def update(do):
    with State() as state:
        return do(state)


def status(value, number=None):
    def do(state):
        item = state["releases"][key][-1] if number is None else next(
            r for r in state["releases"][key] if r["revision"] == number)
        item["status"] = value
    update(do)


def fault(at):
    def take(state):
        for item in state["faults"]:
            if item["command"] == command and item["at"] == at and bool(item.get("dry")) == dry:
                state["faults"].remove(item)
                return item
        return None
    found = update(take)
    if found is None:
        return
    if found["do"] == "die":
        os.kill(os.getpid(), signal.SIGKILL)
    if found["do"] == "hang":
        if found.get("mark"):  # as Helm 4: SIGTERM marks the revision failed
            def stop(*_):
                status("failed")
                refuse("UPGRADE FAILED: context canceled")
            signal.signal(signal.SIGTERM, stop)
        open(config["state"] + ".hanging", "w").write(str(os.getpid()))
        time.sleep(300)
    message = found.get("message", "it did not work")
    for item in secret:
        encoded = base64.b64encode(item.encode()).decode()
        message = message.replace("$secret", item + " " + encoded + " " + json.dumps(item))
    if at != "start" and not dry:
        status("failed")
    refuse(message)


def render(state, revision):
    with tarfile.open(args[1]) as archive:
        member = next(m for m in archive.getnames() if m.endswith("/objects.json"))
        objects = json.load(archive.extractfile(member))
        chart = json.load(archive.extractfile(member.replace("objects.json", "meta.json")))

    def fill(value, live):
        if isinstance(value, dict):
            return {k: fill(v, (live or {}).get(k) if isinstance(live, dict) else None)
                    for k, v in value.items()}
        if isinstance(value, list):
            return [fill(item, None) for item in value]
        if value == "$random":
            return uuid.uuid4().hex
        if value == "$revision":
            return str(revision)
        if value == "$keep":
            return live or base64.b64encode(uuid.uuid4().hex.encode()).decode()
        if isinstance(value, str) and value.startswith("$values."):
            found = given
            for part in value[len("$values."):].split("."):
                found = found.get(part) if isinstance(found, dict) else None
            return found
        return value

    result = []
    for item in objects:
        live = state["live"].get(namespace, {}).get(item["kind"] + "/" + item["metadata"]["name"])
        result.append(fill(item, live))
    plain = [m for m in result if "helm.sh/hook" not in (m["metadata"].get("annotations") or {})]
    hooks = [m for m in result if m not in plain]
    return chart, plain, hooks


def text(objects):
    return "".join("---\n# Source: x\n" + json.dumps(m, indent=1) + "\n" for m in objects)


def named(m):
    return m["kind"] + "/" + m["metadata"]["name"]


def apply(state, new, old):
    live = state["live"].setdefault(namespace, {})
    for m in old:
        if named(m) not in {named(n) for n in new}:
            if (m["metadata"].get("annotations") or {}).get("helm.sh/resource-policy") != "keep":
                live.pop(named(m), None)
    for m in new:
        live[named(m)] = m


def stored(item):
    return item["objects"]


def deployed(state):
    return next((r for r in reversed(state["releases"].get(key, [])) if r["status"] == "deployed"), None)


if command == "history":
    fault("start")
    with State() as state:
        rows = state["releases"].get(key)
        if not rows:
            refuse("release: not found")
        print(json.dumps([{k: r[k] for k in ("revision", "status", "chart")} for r in rows]))
elif command == "get":
    with State() as state:
        number = int(option("--revision"))
        print(text(stored(next(r for r in state["releases"][key] if r["revision"] == number))))
elif command == "template":
    fault("start")
    with State() as state:
        _, plain, hooks = render(state, 1)
        print(text(plain + hooks))
elif command == "upgrade":
    assert "--install" in argv and "--reset-values" in argv
    fault("start")
    with State() as state:
        rows = state["releases"].setdefault(key, [])
        last = rows[-1] if rows else None
        if last and last["status"].startswith("pending"):
            refuse("UPGRADE FAILED: another operation (install/upgrade/rollback) is in progress")
        number = last["revision"] + 1 if last else 1
        chart, plain, hooks = render(state, number)
        release = {
            "name": name, "version": number, "namespace": namespace, "config": given,
            "manifest": text(plain),
            "hooks": [{"name": m["metadata"]["name"], "kind": m["kind"], "manifest": json.dumps(m),
                       "events": m["metadata"]["annotations"]["helm.sh/hook"].split(",")}
                      for m in hooks],
        }
        if not dry:
            rows.append({"revision": number, "chart": chart["name"] + "-" + chart["version"],
                         "status": "pending-upgrade" if last else "pending-install",
                         "objects": plain, "config": given})
    if dry:
        print(json.dumps(release))
        sys.exit(0)
    fault("pending")
    with State() as state:
        base = deployed(state) or (state["releases"][key][-2] if number > 1 else None)
        apply(state, plain, stored(base) if base else [])
    fault("applied")
    with State() as state:
        for r in state["releases"][key]:
            if r["status"] == "deployed":
                r["status"] = "superseded"
        state["releases"][key][-1]["status"] = "deployed"
    fault("end")
    print(json.dumps(release))
elif command == "rollback":
    fault("start")
    target = int(args[1])
    with State() as state:
        rows = state["releases"][key]
        source = next(r for r in rows if r["revision"] == target)
        last = rows[-1]
        rows.append({**source, "revision": last["revision"] + 1, "status": "pending-rollback"})
    fault("pending")
    with State() as state:
        rows = state["releases"][key]
        apply(state, stored(rows[-1]), stored(rows[-2]))
        for r in rows:
            if r["status"] == "deployed":
                r["status"] = "superseded"
        rows[-1]["status"] = "deployed"
    print("Rollback was a success! Happy Helming!")
elif command == "uninstall":
    fault("start")
    status("uninstalling")
    fault("pending")
    with State() as state:
        apply(state, [], stored(state["releases"][key][-1]))
        del state["releases"][key]
    print("uninstalled")
else:
    refuse("unknown command " + command)
"""


def install(directory: Path) -> Path:
    """Write the program as ``directory/helm``."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "helm"
    path.write_text(f"#!{sys.executable} -I\n{SOURCE}")
    path.chmod(0o755)
    return path
