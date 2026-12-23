"""Run a command in a terminal of its own and answer its prompts."""

from __future__ import annotations

import os
import pty
import select
import signal
import time
from collections.abc import Mapping, Sequence


def in_terminal(
    command: Sequence[str],
    answers: Sequence[tuple[str, str]],
    *,
    env: Mapping[str, str],
    timeout: float = 90,
) -> tuple[int, str]:
    """``(exit code, everything shown)``; each answer is typed once, in order,
    when its prompt has appeared."""
    pid, terminal = pty.fork()
    if pid == 0:  # pragma: no cover - replaced by the command
        os.execvpe(command[0], list(command), dict(env))
    shown = ""
    seen = 0
    waiting = list(answers)
    ends = time.monotonic() + timeout
    status: int | None = None
    try:
        while time.monotonic() < ends:
            ready, _, _ = select.select([terminal], [], [], 0.2)
            if not ready:
                continue
            try:
                data = os.read(terminal, 65536)
            except OSError:
                data = b""
            if not data:
                status = os.waitpid(pid, 0)[1]
                break
            shown += data.decode(errors="replace")
            if waiting and waiting[0][0] in shown[seen:]:
                seen = len(shown)
                os.write(terminal, waiting.pop(0)[1].encode() + b"\n")
    finally:
        os.close(terminal)
        if status is None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
    assert status is not None, f"no end after {timeout} s:\n{shown[-3000:]}"
    return os.waitstatus_to_exitcode(status), shown.replace("\r\n", "\n")
