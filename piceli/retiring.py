"""The commands a coming version removes, and what to use instead.

One table, read by the commands' warnings (standard error, so the JSON on
standard output stays the same), by ``piceli help-json`` (the ``notes`` of
each command) and by the tests. A command listed here still works.

Importing this module is side-effect free.
"""

from __future__ import annotations

#: The version that removes everything in :data:`RETIRING`.
REMOVED_IN = "0.127.0"

_UI = "Use `piceli ui serve` (it needs `pip install 'piceli[ui]'`)."
_LOCK = "Use your system's own lock tool, such as `flock` (Linux) or `lockf` (macOS)."
_OWN_FILES = "It has no replacement: it only handles files of `piceli operator` itself."

#: Command (or option, or environment variable) -> what to use instead.
RETIRING: dict[str, str] = {
    "operator status": "Use `piceli status TARGET`, and `piceli release orphans` "
    "for the objects that no release declares any more.",
    "operator serve": _UI,
    "operator promote": "Use `piceli promote` (it needs the GitOps controller).",
    "operator approve": _OWN_FILES,
    "operator backup": _OWN_FILES,
    "operator restore": _OWN_FILES,
    "observe serve": _UI,
    "access --dashboard": "Use `piceli access TARGET` for the forwards. "
    "For a browser workspace: " + _UI[0].lower() + _UI[1:],
    "heavy run": _LOCK,
    "heavy status": _LOCK,
    "PICELI_HEAVY_LOCK": _LOCK,
}


def notice(name: str) -> str:
    """``Removed in 0.127.0. Use …`` for a name of :data:`RETIRING`."""
    return f"Removed in {REMOVED_IN}. {RETIRING[name]}"


def warning(name: str) -> str:
    """The line a person sees when they use ``name``."""
    shown = name if name.isupper() else f"piceli {name}"
    return (
        f"warning: `{shown}` will be removed in Piceli {REMOVED_IN}. {RETIRING[name]}"
    )


def warn(name: str) -> None:
    """Print :func:`warning` on standard error."""
    from piceli.cli_contract import say

    say(warning(name))
