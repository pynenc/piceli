"""Records-only commits count as verified as their base (0.99.0).

:func:`piceli.infra.promotion.remember` with ``records_only`` (the
controller's ``{source: {commit: base}}``) adds each commit whose base
passed, with the base's entry and ``via``; :func:`verify` and
:func:`passed` accept it with the base's run, :func:`newest` skips it.
"""

from __future__ import annotations

from typing import Any

import pytest

from piceli.infra.promotion import (
    Promotion,
    PromotionError,
    newest,
    passed,
    remember,
    verify,
)
from tests.unit.infra.promotion_support import history, run

P, C1, C2, X = "a" * 40, "b" * 40, "c" * 40, "d" * 40
GATE = Promotion(input="app", environment="main")
AT = "2026-10-20T10:00:00Z"


def test_a_records_only_commit_passes_through_its_base() -> None:
    store: dict[str, Any] = {}
    document = history(run(P, "r1", AT))
    remember(store, document, [GATE], records_only={"app": {C1: P}})
    entry = store["main"]["app"][C1]
    assert entry == {**store["main"]["app"][P], "via": P}
    pinned = verify(GATE, C1, document, record=store)
    assert pinned == {
        "input": "app",
        "commit": C1,
        "environment": "main",
        "verified_run": "r1",  # the base's run: no new run
        "verified_at": AT,
    }
    assert verify(GATE, C1, None, record=store)["verified_run"] == "r1"
    assert passed(GATE, C1[:8], document, record=store)["run_id"] == "r1"
    # The newest is the base, never the records-only commit.
    assert newest(document, GATE, store) == {
        "commit": P,
        "run_id": "r1",
        "verified_at": AT,
    }


def test_a_records_only_commit_of_an_unpassed_base_is_not_added() -> None:
    store: dict[str, Any] = {}
    document = history(run(P, "r1", AT, passed=False))
    remember(store, document, [GATE], records_only={"app": {C1: P}})
    assert store == {}
    with pytest.raises(PromotionError) as refused:
        verify(GATE, C1, document, record=store)
    assert refused.value.code == "promotion-not-verified"


def test_a_chain_resolves_to_its_first_base() -> None:
    store: dict[str, Any] = {}
    document = history(run(P, "r1", AT))
    remember(store, document, [GATE], records_only={"app": {C1: P, C2: C1}})
    assert store["main"]["app"][C2]["via"] == P
    assert verify(GATE, C2, document, record=store)["verified_run"] == "r1"


def test_a_commit_with_its_own_run_keeps_its_own_entry() -> None:
    store: dict[str, Any] = {}
    document = history(run(P, "r1", AT), run(C1, "r2", "2026-10-21T10:00:00Z"))
    remember(store, document, [GATE], records_only={"app": {C1: P}})
    assert "via" not in store["main"]["app"][C1]
    assert verify(GATE, C1, document, record=store)["verified_run"] == "r2"


def test_records_only_commits_follow_their_base_and_take_no_room() -> None:
    store: dict[str, Any] = {}
    document = history(run(P, "r1", AT), run(X, "r2", "2026-10-21T10:00:00Z"))
    moves = {"app": {C1: P, C2: P}}
    remember(store, document, [GATE], limit=2, records_only=moves)
    assert set(store["main"]["app"]) == {P, X, C1, C2}  # the limit counts runs
    remember(store, history(), [GATE], limit=1, records_only=moves)
    assert set(store["main"]["app"]) == {X}  # P dropped out, and with it C1, C2
    # Another source's records change nothing.
    other: dict[str, Any] = {}
    remember(other, document, [GATE], records_only={"hosts": {C1: P}})
    assert C1 not in other["main"]["app"]


def test_the_refusal_hint_names_a_commit_with_a_run() -> None:
    store: dict[str, Any] = {}
    document = history(run(P, "r1", AT))
    remember(store, document, [GATE], records_only={"app": {C1: P}})
    with pytest.raises(PromotionError) as refused:
        verify(GATE, X, document, record=store)
    assert refused.value.detail["newest_passed"]["commit"] == P
