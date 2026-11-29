"""Release candidates skip records-only commits (0.99.0).

A records-only commit is in the record of passed commits with ``via``, its
base's entry: it made no run, so it makes no candidate of its own.
"""

from __future__ import annotations

import pytest

from piceli.gitops import GitOpsError
from piceli.gitops.candidates import STATE_KEY
from tests.unit.gitops.test_candidates import NOW, Rig, passed

A, B = "a" * 40, "b" * 40


def test_a_records_only_commit_makes_no_candidate() -> None:
    rig = Rig(copies=())
    record = passed((A, NOW, "run-1"))
    commits = record["staging"]["app"]
    # Its last_at is the base's; even a later one never makes it the newest.
    commits[B] = {**commits[A], "last_at": "2033-05-18T03:40:00Z", "via": A}
    rig.poll(record)
    assert set(rig.state[STATE_KEY]) == {A}
    rig.state["passed_commits"] = record
    with pytest.raises(GitOpsError):
        rig.candidates.request(B)
