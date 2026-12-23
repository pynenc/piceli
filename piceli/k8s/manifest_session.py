"""Open the state of a release made from manifests, for one command.

Shared by ``piceli apply`` (a person or CI) and ``piceli mcp`` (an agent).
Importing this module is side-effect free.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from piceli.k8s.manifest_spec import ManifestReleaseSpec


@contextmanager
def open_state(
    spec: ManifestReleaseSpec,
    *,
    say: Callable[[str], None],
    progress: Callable[[str], None],
) -> Iterator[Callable[[Any], Any]]:
    """The state of ``spec``, open for writing; yields ``runner(spec)``."""
    from piceli.k8s.manifest_spec import write_apply_file
    from piceli.k8s.release_runner import ReleaseRunner
    from piceli.state import session
    from piceli.state.scopes import release_scope

    scope = release_scope(spec)
    if scope.settings.backend == "local":
        _refuse_second_history(scope, say)
    with session(scope, write=True, say=say) as held:
        write_apply_file(spec)

        def report(text: str) -> None:
            progress(text)
            held.checkpoint()

        def runner(value: Any) -> Any:
            opened = ReleaseRunner(value, progress=report)
            opened.checkpoint = lambda: held.checkpoint(force=True)
            return opened

        yield runner


def _refuse_second_history(scope: Any, say: Callable[[str], None]) -> None:
    """A local run is refused when the namespace already holds this name's state."""
    from piceli.k8s.manifests import ManifestError
    from piceli.state.backend import STORE_FACTORY, StateSettings
    from piceli.state.errors import StateError

    store = STORE_FACTORY[0](
        dataclasses.replace(scope, settings=StateSettings("cluster"))
    )
    try:
        _, manifest = store.head()
    except StateError as error:
        if error.code != "state-unavailable":
            raise
        say(
            "note: could not look for a shared history of this name in the "
            "namespace (reading Secrets is not allowed)"
        )
        return
    finally:
        store.close()
    if manifest is not None:
        raise ManifestError(
            "apply-state-in-cluster",
            f"the namespace already holds the history of {scope.name!r}; pass "
            "--state cluster to continue it (a second, local history would not "
            "know what the first one did)",
        )
