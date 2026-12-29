"""The same Rust source gives the same bytes on every build route (0.128.0).

rustc writes the paths of the files it compiles into its output, for panic
messages and debug information. A dependency's file is under ``CARGO_HOME`` and
a build script's generated file under ``CARGO_TARGET_DIR``, and each route
keeps those in its own place, so a development run and an image build of one
tree gave different bytes. Every route now runs rustc through a small wrapper
that writes the fixed names :data:`HOME` and :data:`TARGET` instead.

A wrapper (cargo's ``RUSTC_WRAPPER``), not ``RUSTFLAGS``: that variable replaces
the ``rustflags`` of a project's cargo config, and cargo compiles everything
again when it changes, which it would for each copy of a target directory.
A project's own wrapper (``RUSTC_WRAPPER`` or ``build.rustc-wrapper``, such as
sccache) still runs, inside this one. ``RUSTC_WRAPPER = ""`` turns this off.

Cargo does not see what a wrapper does, so :func:`refresh` makes a target
directory filled before 0.128.0 compile once more.

Standard library only: the run's wrapper bundles it as
``piceli_dev_rust_paths`` (:func:`piceli.dev.jobs.wrapper_source`).
Importing this module is side-effect free.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from pathlib import Path

#: The names compiled in for ``CARGO_HOME`` and ``CARGO_TARGET_DIR``.
HOME = "/cargo/home"
TARGET = "/cargo/target"
#: In a target directory: the revision of the names its units were built with.
MARKER = ".piceli-rust-paths"
REVISION = "1"
WRAPPER_ENV = "RUSTC_WRAPPER"
#: The project's own wrapper, which this one runs.
INNER_ENV = "PICELI_INNER_RUSTC_WRAPPER"

#: ``$@`` is ``[WRAPPER...] rustc ARGUMENTS``. The flags go before rustc's
#: first argument: rustc's last matching mapping wins, so a project's own
#: ``--remap-path-prefix`` stays in charge. :func:`script` adds the first line.
SCRIPT = f"""# Written by Piceli: rustc with fixed names for cargo's folders.
home=${{CARGO_HOME:-$HOME/.cargo}}
added=
for argument; do
  shift
  case "$added$argument" in
  -* | @*)
    set -- "$@" "--remap-path-prefix=$home={HOME}"
    [ -z "${{CARGO_TARGET_DIR:-}}" ] ||
      set -- "$@" "--remap-path-prefix=$CARGO_TARGET_DIR={TARGET}"
    added=yes
    ;;
  esac
  set -- "$@" "$argument"
done
[ -z "${{{INNER_ENV}:-}}" ] || set -- "${INNER_ENV}" "$@"
exec "$@"
"""

_CONFIGURED = re.compile(
    r"""^[^#\n]*?(?<![\w-])rustc-wrapper["']?\s*=\s*(["'])(.*?)\1""", re.MULTILINE
)


def script() -> str:
    """The wrapper for the machine this runs on, which is where cargo runs.

    Cargo sets variables such as ``CARGO_BIN_EXE_my-tool``. dash, the
    ``/bin/sh`` of Debian and Ubuntu, drops a variable whose name is no shell
    name, so bash runs the wrapper where there is one. The other common
    ``/bin/sh`` (busybox, or bash itself) pass every variable on. ``--posix``:
    bash reads no ``BASH_ENV`` file, as ``sh`` does not.
    """
    bash = os.access("/bin/bash", os.X_OK)
    return f"#!/bin/{'bash --posix' if bash else 'sh'}\n{SCRIPT}"


def install(cache: Path) -> Path:
    """The wrapper script in ``cache``, written once."""
    text = script()
    digest = hashlib.sha256(text.encode()).hexdigest()[:10]
    path = cache / "rust-paths" / digest / "rustc"
    if not os.access(path, os.X_OK):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Its own name: threads, and containers that share the cache, may
        # write it at once (their process ids repeat).
        descriptor, part = tempfile.mkstemp(prefix="rustc.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as file:
                file.write(text)
            os.chmod(part, 0o755)
            os.replace(part, path)
        except BaseException:
            Path(part).unlink(missing_ok=True)
            raise
    return path


def config_files(folders: Iterable[Path], home: Path | None) -> list[Path]:
    """Where cargo looks for its config, nearest first: ``folders`` (each with
    its parents), then the cargo ``home``."""
    places = [
        here / ".cargo"
        for folder in folders
        for here in (folder.absolute(), *folder.absolute().parents)
    ]
    return [
        place / name
        for place in dict.fromkeys([*places, *([home] if home else [])])
        for name in ("config", "config.toml")
    ]


def configured(folders: Iterable[Path], home: Path | None) -> str | None:
    """The ``build.rustc-wrapper`` of the cargo config that applies in
    ``folders`` (each with its parents), then in the cargo ``home``."""
    for path in config_files(folders, home):
        try:
            found = _CONFIGURED.search(path.read_text(errors="replace"))
        except OSError:
            continue
        if found and found.group(2):
            value = found.group(2)
            # As cargo reads it: a bare name is looked up on PATH, a
            # relative path starts at the folder that holds .cargo/.
            return str(path.parent.parent / value) if "/" in value else value
    return None


def cargo_home(env: Mapping[str, str]) -> Path | None:
    if env.get("CARGO_HOME"):
        return Path(env["CARGO_HOME"])
    return Path(env["HOME"]) / ".cargo" if env.get("HOME") else None


def select(env: MutableMapping[str, str], cache: Path, folders: Iterable[Path]) -> bool:
    """Make cargo, run with ``env`` in one of ``folders``, compile through the
    wrapper; ``False`` when the build turned that off (``RUSTC_WRAPPER = ""``)."""
    named = env.get(WRAPPER_ENV, env.get("CARGO_BUILD_RUSTC_WRAPPER"))
    if named == "":
        return False
    script = str(install(cache))
    inner = named or configured(folders, cargo_home(env))
    if inner and inner != script:
        env[INNER_ENV] = inner
    env[WRAPPER_ENV] = script
    return True


def records(target: Path) -> list[Path]:
    """Cargo's records of what is up to date: ``<profile>/.fingerprint``, and
    since cargo 1.100 ``<profile>/build/<name>/<hash>/fingerprint``."""
    return [
        path
        for profile in ("*", "*/*")
        for inside in (".fingerprint", "build/*/*/fingerprint")
        for path in target.glob(f"{profile}/{inside}")
        if path.is_dir() and not path.is_symlink()
    ]


def refresh(target: Path, *, fixed: bool, say: Callable[[str], None]) -> bool:
    """Before a build in ``target``: when its units were built with other
    names, forget them, so cargo compiles each once more; whether it did.
    ``fixed`` is what :func:`select` returned."""
    marker = target / MARKER
    if not fixed:
        marker.unlink(missing_ok=True)
        return False
    target.mkdir(parents=True, exist_ok=True)
    with marker.open("a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # builds may share a target directory
        held.seek(0)
        if held.read() == REVISION:
            return False
        found = records(target)
        if found:
            say(
                f"{target.name}: compiling every Rust crate once more, so that "
                "its bytes no longer depend on where cargo's folders are"
            )
        for path in found:
            shutil.rmtree(path)
        held.truncate(0)
        held.write(REVISION)
    return bool(found)


def real_names(line: str, home: Path | None, target: Path) -> str:
    """``line`` of a build's output with the real folders, not the fixed names."""
    if "/cargo/" not in line:
        return line
    if home is not None:
        line = line.replace(HOME + "/", f"{home}/")
    return line.replace(TARGET + "/", f"{target}/")
