"""Refuses request bodies above a fixed size before any route or dependency reads them."""

from starlette import status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# The largest body the frontend sends is PUT /overview/filters at its limits: 500 owners or
# repositories and 100 labels, about 130 KB even with every label character escaped.
MAX_BODY_BYTES = 256 * 1024


class BodySizeLimit:
    """ASGI middleware that answers 413 to a request body larger than `max_bytes`.

    FastAPI reads the whole body before it checks the session, so without this an
    unauthenticated request could make the backend buffer any amount of data.

    Not FastAPI's `max_body_size`: that one lets a route which reads no body run (an oversized
    POST /logout would still log out) and only swaps its response for 413 (#194).
    """

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if _declared_length(scope) > self.max_bytes:
            await _too_large(scope, receive, send)
            return

        # Content-Length may be missing (chunked) or wrong, so the bytes are counted as well.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.max_bytes:
                await _too_large(scope, receive, send)
                return
            body += chunk
            if not message.get("more_body", False):
                break

        await self.app(scope, _replay(bytes(body), receive), send)


def _declared_length(scope: Scope) -> int:
    """The Content-Length header's value, or 0 when it is missing or not a number."""
    for name, value in scope["headers"]:
        if name == b"content-length" and value.isdigit():
            return int(value)
    return 0


async def _too_large(scope: Scope, receive: Receive, send: Send) -> None:
    """Send the 413 response."""
    response = JSONResponse(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        content={"detail": "The request body is too large."},
    )
    await response(scope, receive, send)


def _replay(body: bytes, receive: Receive) -> Receive:
    """A receive that hands out the already read body once, then listens to the client again."""
    body_sent = False

    async def replay() -> Message:
        nonlocal body_sent
        if body_sent:
            return await receive()
        body_sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay
