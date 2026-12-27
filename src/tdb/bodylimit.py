"""
TDB — a ceiling on the size of a request.

FastAPI reads and parses a body before it runs the dependency that checks the key, so
the size has to be checked before either.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tdb.audit.logger import get_logger
from tdb.config import get_max_request_bytes

_log = get_logger(__name__)


class _BodyTooLargeError(Exception):
    pass


class BodyLimitMiddleware:
    """
    413 for a body over TDB_MAX_REQUEST_BYTES: before reading it when its length is
    declared, else as soon as that many bytes have arrived. Plain ASGI: Starlette's
    BaseHTTPMiddleware does not see the body as it arrives.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = get_max_request_bytes()
        declared = Request(scope).headers.get("content-length", "")
        if declared.isdecimal() and int(declared[:20]) > limit:
            await _refuse(limit, scope, receive, send)
            return

        received = 0
        over = started = False

        async def counted() -> Message:
            nonlocal received, over
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    over = True
                    raise _BodyTooLargeError
            return message

        async def guarded(message: Message) -> None:
            # A route may turn the failed read into an answer of its own (FastAPI's is
            # a 400), so that one is dropped for the 413 below.
            nonlocal started
            if over and not started:
                return
            started = True
            await send(message)

        try:
            await self.app(scope, counted, guarded)
        except Exception:
            if not over or started:
                raise
        if over and not started:
            await _refuse(limit, scope, receive, send)


async def _refuse(limit: int, scope: Scope, receive: Receive, send: Send) -> None:
    _log.warning("request_too_large limit_bytes=%d", limit)
    response = JSONResponse(
        status_code=413,
        content={
            "detail": (
                f"The request is over {limit} bytes, this deployment's "
                "TDB_MAX_REQUEST_BYTES."
            )
        },
    )
    await response(scope, receive, send)
