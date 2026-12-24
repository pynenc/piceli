"""A stand-in for macOS' ``security`` program: tests never use a real Keychain.

:func:`write_security` writes a script that keeps its items in a JSON file
and appends every argument list it gets to ``argv.log``. Its state file also
holds ``mode``: ``locked`` fails every command as a locked Keychain does,
``lossy`` stores another value than it was given.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_SCRIPT = """#!{python}
import json, shlex, sys
from pathlib import Path

here = Path({root!r})
with (here / "argv.log").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
state = json.loads((here / "state.json").read_text())


def run(args):
    if state["mode"] == "locked":
        return 36
    command, options, rest = args[0], {{}}, args[1:]
    while rest:
        flag = rest.pop(0)
        if flag == "-w" and not rest:
            options[flag] = None
        else:
            options[flag] = rest.pop(0)
    key = options["-s"] + "/" + options["-a"]
    items = state["items"]
    if command == "add-generic-password":
        if key in items:
            return 45
        value = options["-w"]
        items[key] = value[:-4] + "AAAA" if state["mode"] == "lossy" else value
    elif key not in items:
        return 44
    elif command == "delete-generic-password":
        del items[key]
    elif command == "find-generic-password":
        print(items[key])
    else:
        return 2
    (here / "state.json").write_text(json.dumps(state))
    return 0


if sys.argv[1:] == ["-i"]:
    code = 0
    for line in sys.stdin:
        assert len(line) < 4096, "security -i cuts longer lines"
        code = run(shlex.split(line))
    sys.exit(code)
sys.exit(run(sys.argv[1:]))
"""


class FakeSecurity:
    """The script's path, its items and the argument lists it got."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "security"

    def _state(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads((self.root / "state.json").read_text())
        return state

    @property
    def items(self) -> dict[str, str]:
        items: dict[str, str] = self._state()["items"]
        return items

    def mode(self, mode: str) -> None:
        (self.root / "state.json").write_text(
            json.dumps({**self._state(), "mode": mode})
        )

    def clear(self) -> None:
        (self.root / "state.json").write_text(json.dumps({"mode": "", "items": {}}))

    @property
    def argv(self) -> str:
        log = self.root / "argv.log"
        return log.read_text() if log.is_file() else ""


def write_security(root: Path) -> FakeSecurity:
    root.mkdir(parents=True)
    fake = FakeSecurity(root)
    fake.path.write_text(_SCRIPT.format(python=sys.executable, root=str(root)))
    fake.path.chmod(0o700)
    fake.clear()
    return fake
