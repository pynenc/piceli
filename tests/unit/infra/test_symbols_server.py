"""0.100.0: the read-only debuginfod server of the symbol store."""

from __future__ import annotations

import http.client
from collections.abc import Iterator
from pathlib import Path

import pytest

from piceli.artifacts.symbol_store import SymbolStore
from piceli.infra import symbols_server
from tests.unit.symbols_support import elf, hex_id

BODY = elf(bytes.fromhex(hex_id(5))) + b"x" * 5000


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[str, int]]:
    store = SymbolStore(tmp_path / "store")
    source = tmp_path / "app.debug"
    source.write_bytes(BODY)
    store.add(source)
    running, thread = symbols_server.start(store, "127.0.0.1", 0)
    try:
        yield "127.0.0.1", int(running.server_address[1])
    finally:
        symbols_server.stop(running, thread)  # closes the socket, joins the thread


def fetch(
    where: tuple[str, int], path: str, method: str = "GET"
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection(*where, timeout=10)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return (
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read(),
        )
    finally:
        connection.close()


def test_debuginfo_is_served_with_its_size(server: tuple[str, int]) -> None:
    status, headers, body = fetch(server, f"/buildid/{hex_id(5)}/debuginfo")
    assert status == 200
    assert body == BODY
    assert headers["content-type"] == "application/octet-stream"
    assert headers["content-length"] == str(len(BODY))


def test_head_answers_the_headers_without_a_body(server: tuple[str, int]) -> None:
    status, headers, body = fetch(server, f"/buildid/{hex_id(5)}/debuginfo", "HEAD")
    assert status == 200 and body == b""
    assert headers["content-length"] == str(len(BODY))


def test_an_unknown_id_and_the_executable_are_404(server: tuple[str, int]) -> None:
    assert fetch(server, f"/buildid/{hex_id(6)}/debuginfo")[0] == 404
    assert fetch(server, f"/buildid/{hex_id(5)}/executable")[0] == 404
    assert fetch(server, f"/buildid/{hex_id(5)}/source")[0] == 404
    assert fetch(server, "/")[0] == 404
    assert fetch(server, "/buildid/")[0] == 404
    assert fetch(server, f"/other/{hex_id(5)}/debuginfo")[0] == 404
    assert fetch(server, f"/buildid/{hex_id(6)}/debuginfo", "HEAD")[0] == 404


def test_a_bad_id_or_a_traversal_never_reaches_a_file(
    server: tuple[str, int],
) -> None:
    for path in (
        "/buildid/not-hex/debuginfo",
        f"/buildid/{hex_id(5)[:-1]}/debuginfo",  # 39 characters
        f"/buildid/{'AB' * 20}/debuginfo",  # upper case
        "/buildid/%2e%2e%2f%2e%2e/debuginfo",
        f"/buildid/{hex_id(5)}%00/debuginfo",
    ):
        assert fetch(server, path)[0] == 400, path
    for path in (
        "/buildid/../../etc/passwd/debuginfo",
        f"/buildid/{hex_id(5)}/../debuginfo",
        f"/buildid//{hex_id(5)}/debuginfo",
    ):
        status, _, body = fetch(server, path)
        assert status == 404 and b"root:" not in body, path


def test_only_get_and_head_are_allowed(server: tuple[str, int]) -> None:
    for method in ("POST", "PUT", "DELETE"):
        status, headers, _ = fetch(server, f"/buildid/{hex_id(5)}/debuginfo", method)
        assert status == 405 and headers["allow"] == "GET, HEAD"


def test_a_query_string_does_not_change_the_answer(server: tuple[str, int]) -> None:
    assert fetch(server, f"/buildid/{hex_id(5)}/debuginfo?x=1")[2] == BODY


@pytest.mark.parametrize(
    ("value", "bind", "expected"),
    [
        ("8002", None, ("127.0.0.1", 8002)),
        ("8002", "100.64.0.5", ("100.64.0.5", 8002)),
        ("100.64.0.5:8002", None, ("100.64.0.5", 8002)),
        ("100.64.0.5:8002", "100.64.0.5", ("100.64.0.5", 8002)),
        ("[::1]:8002", None, ("::1", 8002)),
        ("0", None, ("127.0.0.1", 0)),
    ],
)
def test_the_listen_value_takes_a_port_or_an_address_and_port(
    value: str, bind: str | None, expected: tuple[str, int]
) -> None:
    assert symbols_server.parse_listen(value, bind) == expected


@pytest.mark.parametrize(
    ("value", "bind"),
    [
        ("port", None),
        ("70000", None),
        ("-1", None),
        (":8002", None),
        ("10.0.0.1:", None),
        ("10.0.0.1:8002", "10.0.0.2"),
        ("[::1]8002", None),
        ("", None),
    ],
)
def test_a_bad_listen_value_is_refused(value: str, bind: str | None) -> None:
    with pytest.raises(ValueError):
        symbols_server.parse_listen(value, bind)
