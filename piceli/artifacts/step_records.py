"""What a build step says about itself while it runs (0.143.0).

- :class:`StepMemory`: the most memory the build's container held during one
  step (:class:`piceli.dev.measure.MemoryWatch`). Steps that ran at the same
  time share the container, so each says ``shared``: its number is theirs
  together.
- the **step lines**: a build that is stopped is killed before it can print
  its receipt. So with ``PICELI_BUILD_STEP_LINES=1`` (what ``piceli builder
  serve`` sets) a build prints one line when a step starts and one when it
  ends; :class:`StepLines` reads them on the host, and knows what was done
  and what was running when the build stopped.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from piceli.dev.measure import MemoryWatch

#: Set to ``1`` by a builder that reads the step lines.
STEP_LINES_ENV = "PICELI_BUILD_STEP_LINES"
STEP_MARKER = "PICELI-BUILD-STEP "
#: A platform built beside another prefixes its lines: ``[linux/arm64] ``.
_LINE = re.compile(r"(?:\[[^\]\s]{1,64}\] )?" + re.escape(STEP_MARKER) + r"(\{.*\})\s*")
#: Steps kept of one build.
MAX_LINES = 256

_lock = threading.Lock()
_running: list[StepMemory] = []


class StepMemory:
    """Around one step; :meth:`record` is what its record gets: ``{"memory":
    {...}}``, or ``{}`` outside a container."""

    def __init__(self) -> None:
        self.shared = False
        self.found: dict[str, Any] = {}

    def __enter__(self) -> StepMemory:
        with _lock:
            for other in _running:
                other.shared = self.shared = True
            _running.append(self)
        self._watch = MemoryWatch().start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.found = self._watch.stop()
        with _lock:
            _running.remove(self)

    def record(self) -> dict[str, Any]:
        if not self.found:
            return {}
        shared = {"shared": True} if self.shared else {}
        return {"memory": {**self.found, **shared}}


def step_line(event: str, step: Mapping[str, Any], began: float) -> str:
    """The line of a step that ``started`` or ``ended``; ``began``: the epoch
    its ``start_seconds`` counts from."""
    body = {"event": event, "began": round(began, 3), "step": dict(step)}
    return STEP_MARKER + json.dumps(body, sort_keys=True, separators=(",", ":"))


class StepLines:
    """The step lines of one build, read on its host."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.began: float | None = None
        self.ended: list[dict[str, Any]] = []
        self.running: dict[tuple[str, str], tuple[dict[str, Any], float]] = {}

    def take(self, text: str, *, stopping: bool = False) -> bool:
        """Whether ``text`` is a step line (then it is no output). A step
        that fails while the build is being stopped was stopped with it."""
        if STEP_MARKER not in text:
            return False
        match = _LINE.fullmatch(text)
        if match is None:
            return False
        try:
            body = json.loads(match[1])
        except ValueError:
            return False
        step = body.get("step")
        if not isinstance(step, dict):
            return False
        began = body.get("began")
        if isinstance(began, int | float) and not isinstance(began, bool):
            if self.began is None:
                self.began = float(began)
            start = step.get("start_seconds")
            if isinstance(start, int | float) and float(began) != self.began:
                # A build of several components counts anew for each.
                later = float(start) + float(began) - self.began
                step = {**step, "start_seconds": round(max(0.0, later), 3)}
        key = (str(step.get("platform")), str(step.get("kind")))
        if body.get("event") == "started":
            if len(self.running) < MAX_LINES:
                self.running[key] = (step, self.clock())
            return True
        self.running.pop(key, None)
        if stopping and step.get("state") != "succeeded":
            step = {**step, "state": "cancelled"}
        if len(self.ended) < MAX_LINES:
            self.ended.append(step)
        return True

    def stopped(self, limit: int) -> list[dict[str, Any]]:
        """At most ``limit`` steps of a build that was stopped now: those
        that ended, then those it was stopped in (``cancelled``)."""
        now = self.clock()
        cut = [
            {**step, "state": "cancelled", "seconds": round(max(0.0, now - at), 3)}
            for step, at in self.running.values()
        ][:limit]
        return [*self.ended[: limit - len(cut)], *cut]


__all__ = [
    "STEP_LINES_ENV",
    "STEP_MARKER",
    "StepLines",
    "StepMemory",
    "step_line",
]
