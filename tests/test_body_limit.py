"""A request over TDB_MAX_REQUEST_BYTES is refused before it fills memory."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from tdb.bodylimit import BodyLimitMiddleware
from tdb.config import get_max_request_bytes
from tdb.main import app

_LIMIT = 2000
_JSON = {"Content-Type": "application/json"}
client = TestClient(app)


@pytest.fixture
def limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TDB_MAX_REQUEST_BYTES", str(_LIMIT))


def _body(size: int) -> bytes:
    head = b'{"source_id": "s", "sql": "'
    return head + b"x" * (size - len(head) - 2) + b'"}'


def _chunks(size: int):
    for start in range(0, size, 100):
        yield b"x" * min(100, size - start)


@pytest.mark.usefixtures("limited")
@pytest.mark.parametrize("path", ["/v1/query", "/v1/mcp", "/v1/sources"])
@pytest.mark.parametrize("declared", [True, False])
def test_an_oversized_body_is_413_with_no_credentials(
    path: str, declared: bool
) -> None:
    content = _body(_LIMIT + 1) if declared else _chunks(_LIMIT + 1)
    r = client.post(path, content=content, headers=_JSON)
    assert r.status_code == 413, r.text
    assert "TDB_MAX_REQUEST_BYTES" in r.json()["detail"]


@pytest.mark.usefixtures("limited")
def test_a_body_at_the_limit_reaches_the_route() -> None:
    body = _body(_LIMIT)
    assert len(body) == _LIMIT
    for content in (body, iter([body])):
        r = client.post("/v1/query", content=content, headers=_JSON)
        assert r.status_code == 401, r.text


def test_reading_stops_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rest of an endless body is never asked for."""
    monkeypatch.delenv("TDB_MAX_REQUEST_BYTES", raising=False)
    asked = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal asked
        asked += 1
        return {"type": "http.request", "body": b"x" * 1024**2, "more_body": True}

    async def send(message: dict) -> None:
        sent.append(message)

    async def endless(scope, receive, send) -> None:
        while (await receive()).get("more_body"):
            pass

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    asyncio.run(BodyLimitMiddleware(endless)(scope, receive, send))
    assert asked == 5  # the default, 4 MiB, and the chunk that passed it
    assert sent[0]["status"] == 413


@pytest.mark.parametrize("value", ["0", "-1", "lots", ""])
def test_an_invalid_limit_means_the_default(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TDB_MAX_REQUEST_BYTES", value)
    assert get_max_request_bytes() == 4 * 1024 * 1024
