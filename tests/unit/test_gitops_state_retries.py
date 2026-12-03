"""0.101.1: the ConfigMap channel retries a read on a dropped connection."""

from __future__ import annotations

import json
from typing import Any

import pytest
from urllib3.exceptions import ProtocolError

from piceli.gitops import state
from piceli.gitops.state import ConfigMapChannel, GitOpsError


class _Response:
    def __init__(self, data: bytes) -> None:
        self.data = data


class _Client:
    """Fails the first ``drops`` calls with a dropped connection."""

    def __init__(self, drops: int, data: bytes = b"null") -> None:
        self.drops = drops
        self.data = data
        self.calls: list[str] = []

    def call_api(self, path: str, method: str, **_: Any) -> Any:
        self.calls.append(method)
        if self.drops:
            self.drops -= 1
            raise ProtocolError(
                "Connection aborted.", ConnectionError("Remote end closed")
            )
        return (_Response(self.data),)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state.time, "sleep", lambda _s: None)


def test_a_read_retries_a_dropped_connection() -> None:
    document = json.dumps({"data": {state.STATUS_KEY: '{"controller": {}}'}}).encode()
    client = _Client(drops=2, data=document)
    channel = ConfigMapChannel(client, "piceli-system")
    assert channel.read_status() == {"controller": {}}
    assert client.calls == ["GET", "GET", "GET"]


def test_a_read_that_keeps_failing_is_a_piceli_error() -> None:
    client = _Client(drops=5)
    with pytest.raises(GitOpsError) as raised:
        ConfigMapChannel(client, "piceli-system").read_status()
    assert raised.value.code == "gitops-cluster-failed"
    assert "ProtocolError" in str(raised.value)
    assert client.calls == ["GET", "GET", "GET"]


def test_a_write_is_never_retried() -> None:
    client = _Client(drops=1)
    channel = ConfigMapChannel(client, "piceli-system")
    with pytest.raises(GitOpsError):
        channel._call(channel._path("x"), "PATCH", body={})
    assert client.calls == ["PATCH"]
