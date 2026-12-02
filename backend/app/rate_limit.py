"""Limits how many requests one client address may send per minute, before any route runs."""

import ipaddress
import math
import time
from collections.abc import Callable

from starlette import status
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

WINDOW_SECONDS = 60


class FixedWindowCounter:
    """Counts requests per key in fixed windows of `window_seconds` and allows `limit` per window.

    Only the current window is kept, so memory grows with the addresses seen in one window.
    The counts live in this process, which is how Hoot runs (one uvicorn process).
    """

    def __init__(
        self,
        limit: int,
        window_seconds: int = WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        """Forget every count."""
        self._window: int | None = None
        self._counts: dict[str, int] = {}

    def hit(self, key: str) -> float | None:
        """Count a request for `key`; return None if it is allowed, else seconds until the next window."""
        now = self.clock()
        window = int(now // self.window_seconds)
        if window != self._window:
            self._window = window
            self._counts = {}
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        if count <= self.limit:
            return None
        return (window + 1) * self.window_seconds - now


# Signing in takes two requests (login, callback); every callback costs a token request to GitHub.
SIGN_IN = FixedWindowCounter(limit=20)
# A page load makes a handful of requests; this leaves room for a team behind one address.
API = FixedWindowCounter(limit=600)
# The first rule whose prefix matches the route path applies.
RULES: list[tuple[str, FixedWindowCounter]] = [("/auth/github/", SIGN_IN), ("/", API)]


def reset() -> None:
    """Forget the counts of every rule."""
    for _, counter in RULES:
        counter.reset()


class RateLimit:
    """ASGI middleware that answers 429 with Retry-After once a client address exceeds its limit."""

    def __init__(self, app: ASGIApp, rules: list[tuple[str, FixedWindowCounter]] = RULES) -> None:
        self.app = app
        self.rules = rules

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        counter = self._counter_for(_route_path(scope))
        retry_after = counter.hit(client_key(scope)) if counter else None
        if retry_after is None:
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": "Too many requests. Please try again in a minute."},
            headers={"Retry-After": str(math.ceil(retry_after))},
        )
        await response(scope, receive, send)

    def _counter_for(self, path: str) -> FixedWindowCounter | None:
        for prefix, counter in self.rules:
            if path.startswith(prefix):
                return counter
        return None


def client_key(scope: Scope) -> str:
    """The client's address; IPv6 addresses count per /64, the block one connection usually gets.

    Behind Caddy, uvicorn's proxy headers make this the visitor's address, not Caddy's.
    """
    client = scope.get("client")
    if not client:
        return "unknown"
    try:
        address = ipaddress.ip_address(client[0])
    except ValueError:
        return client[0]
    if address.version == 6 and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def _route_path(scope: Scope) -> str:
    """The request path without the root path a proxy may have left in it."""
    path = scope["path"]
    root_path = scope.get("root_path", "")
    if root_path and (path == root_path or path.startswith(f"{root_path}/")):
        return path[len(root_path):] or "/"
    return path
