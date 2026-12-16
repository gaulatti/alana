"""The /mcp endpoint: stateless Streamable HTTP with JSON responses, on the private control server.

Requests are authenticated here, before the MCP SDK sees them. Only POST carries
JSON-RPC; GET from a browser gets a static connect page; everything else is 405.
The official SDK (mcp, pinned in requirements-mcp.txt) runs on a background event
loop and answers each authenticated POST through its own ASGI handler.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Callable

from alana_mcp_auth import PROGRAMS_READ_KEY, FailureLimiter, Outcome, authenticate
from alana_mcp_http import MAX_BODY_BYTES, Request, Response, html_response, json_response
from alana_mcp_tools import INSTRUCTIONS, ReadTools
from alana_pompeii import Authorizer

MCP_PATH = "/mcp"
SDK_START_TIMEOUT_SECONDS = 10
SDK_REQUEST_TIMEOUT_SECONDS = 30
# Headers the SDK needs; Authorization and Cookie are never forwarded.
FORWARDED_HEADERS = frozenset({"accept", "content-type", "mcp-protocol-version"})
CONNECT_PAGE = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<title>Alana MCP endpoint</title></head><body>"
    "<h1>Alana MCP endpoint</h1>"
    "<p>This endpoint speaks the Model Context Protocol over HTTP POST. "
    "Connect an MCP client with a bearer credential issued by Pompeii. "
    "It has read-only tools for one broadcast program.</p>"
    "</body></html>"
)


def _refusal(outcome: Outcome) -> Response:
    headers: tuple[tuple[str, str], ...] = ()
    if outcome.retry_after is not None:
        headers = (("Retry-After", str(outcome.retry_after)),)
    if outcome.status == 401:
        return json_response(401, {"error": "unauthorized"}, (("WWW-Authenticate", "Bearer"),))
    if outcome.status == 403:
        return json_response(403, {"error": "forbidden", "key": outcome.key})
    if outcome.status == 429:
        return json_response(429, {"error": "rate limited"}, headers)
    return json_response(503, {"error": "authorization unavailable"}, headers)


class McpEndpoint:
    def __init__(
        self,
        *,
        program_id: str,
        lifecycle: Callable[[], dict[str, object]],
        live_profile: Callable[[], dict[str, object]],
        authorizer: Authorizer,
        metrics: Any,
        clock: Callable[[], float] = time.monotonic,
        limiter: FailureLimiter | None = None,
    ) -> None:
        # Imported here so that importing the control server does not require the SDK.
        from mcp.server.fastmcp import FastMCP
        from mcp.server.transport_security import TransportSecuritySettings

        self._authorizer = authorizer
        self._metrics = metrics
        self._clock = clock
        self._limiter = limiter or FailureLimiter()
        # DNS-rebinding checks are off: every POST carries a bearer credential, which a
        # browser cannot attach on its own, and the Host header is the public origin.
        self._server = FastMCP(
            "alana",
            instructions=INSTRUCTIONS,
            json_response=True,
            stateless_http=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        ReadTools(
            program_id=program_id,
            lifecycle=lifecycle,
            live_profile=live_profile,
            metrics=metrics,
        ).register(self._server)
        # Builds the SDK session manager; the Starlette app itself is not served.
        self._server.streamable_http_app()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, name="alana-mcp", daemon=True)
        self._thread.start()
        if not self._ready.wait(SDK_START_TIMEOUT_SECONDS):
            raise RuntimeError("MCP session manager did not start")

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())

    async def _serve(self) -> None:
        async with self._server.session_manager.run():
            self._ready.set()
            await asyncio.Event().wait()

    def handle(self, request: Request) -> Response:
        if request.path != MCP_PATH:
            return json_response(404, {"error": "not found"})
        if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            return html_response(200, CONNECT_PAGE)
        if request.method != "POST":
            return json_response(405, {"error": "method not allowed"}, (("Allow", "POST"),))
        outcome = authenticate(
            request.headers.get("authorization"),
            PROGRAMS_READ_KEY,
            request.client,
            authorizer=self._authorizer,
            limiter=self._limiter,
            now=self._clock(),
        )
        self._metrics.observe_mcp_auth(outcome.result)
        if outcome.status != 200:
            return _refusal(outcome)
        if request.declared_length > MAX_BODY_BYTES:
            return json_response(413, {"error": "request body too large"})
        return self._dispatch(request)

    def _dispatch(self, request: Request) -> Response:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": MCP_PATH,
            "raw_path": MCP_PATH.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in request.headers.items()
                if name in FORWARDED_HEADERS
            ]
            + [(b"content-length", str(len(request.body)).encode())],
            "client": (request.client, 0),
            "server": None,
        }
        future = asyncio.run_coroutine_threadsafe(self._asgi(scope, request.body), self._loop)
        status, headers, body = future.result(timeout=SDK_REQUEST_TIMEOUT_SECONDS)
        return Response(status, body, headers)

    async def _asgi(self, scope: dict[str, Any], body: bytes) -> tuple[int, tuple[tuple[str, str], ...], bytes]:
        exchange = _AsgiExchange(body)
        await self._server.session_manager.handle_request(scope, exchange.receive, exchange.send)
        exchange.finish()
        return exchange.status, exchange.headers, exchange.body


class _AsgiExchange:
    """One ASGI request/response pair: the body in, the complete JSON response out."""

    def __init__(self, body: bytes) -> None:
        self._pending: list[dict[str, Any]] = [{"type": "http.request", "body": body, "more_body": False}]
        self._finished = asyncio.Event()
        self._chunks: list[bytes] = []
        self._start: dict[str, Any] = {}

    async def receive(self) -> dict[str, Any]:
        if self._pending:
            return self._pending.pop()
        await self._finished.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self._start.update(message)
        elif message["type"] == "http.response.body":
            self._chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                self._finished.set()

    def finish(self) -> None:
        self._finished.set()

    @property
    def status(self) -> int:
        return int(self._start["status"])

    @property
    def headers(self) -> tuple[tuple[str, str], ...]:
        return tuple((name.decode("latin-1"), value.decode("latin-1")) for name, value in self._start.get("headers", []))

    @property
    def body(self) -> bytes:
        return b"".join(self._chunks)
