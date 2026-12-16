"""OAuth sign-in proxy for the MCP endpoint: discovery, registration, authorize, callback, token.

Clients register a redirect URI that is on the allowlist (loopback on any port, or
https on a listed host). Consent is a page that carries a SameSite=Strict binding
cookie, signed with a per-process HMAC key. Sign-in continues at the injected
``sign_in_url`` and returns to ``/oauth/callback``, which must match the binding.
Issued codes are single-use, PKCE-bound and live 60 seconds. Pending sign-ins live
10 minutes. All state is in memory and capped at 1000 entries per store.

Two seams are injected and both default to unavailable (fail closed):
``sign_in_url`` (the Cognito hosted-UI target, owner_decisions Class 4) and
``exchange`` (the Cognito code exchange that yields the access token).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from alana_mcp_http import MAX_BODY_BYTES, Request, Response, html_response, json_response

HTTPS_CALLBACK_HOSTS = frozenset({"chatgpt.com", "claude.ai", "claude.com", "www.cursor.com"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
CODE_TTL_SECONDS = 60
PENDING_TTL_SECONDS = 600
MAX_ENTRIES = 1000
BINDING_COOKIE = "alana_oauth_bind"
HOST = re.compile(r"[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?")
DISCOVERY_PATHS = frozenset({"/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource"})
OAUTH_PATHS = frozenset({"/oauth/register", "/oauth/authorize", "/oauth/callback", "/oauth/token"})


class SignInUnavailable(Exception):
    """The Cognito seam is not configured or cannot be reached."""


class SignInRefused(Exception):
    """Cognito refused the sign-in or the code."""


def callback_allowed(uri: str) -> bool:
    try:
        parts = urlsplit(uri)
        parts.port
    except ValueError:
        return False
    if parts.username or parts.password or parts.fragment:
        return False
    if parts.scheme == "https":
        return parts.hostname in HTTPS_CALLBACK_HOSTS and parts.port is None
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _cookie(header: str, name: str) -> str | None:
    for part in header.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


def _form(body: bytes) -> dict[str, str]:
    values = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
    return {key: items[0] for key, items in values.items()}


def _error(status: int, code: str) -> Response:
    return json_response(status, {"error": code})


class OAuthProxy:
    def __init__(
        self,
        *,
        metrics: Any,
        sign_in_url: Callable[[str], str] | None = None,
        exchange: Callable[[str], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._metrics = metrics
        self._sign_in_url = sign_in_url
        self._exchange = exchange
        self._clock = clock
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._clients: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._codes: dict[str, dict[str, Any]] = {}

    # --- storage -------------------------------------------------------------

    def _room(self, store: dict[str, dict[str, Any]], now: float) -> bool:
        """Drop expired entries; report whether one more entry fits."""
        for key in [k for k, v in store.items() if v.get("expires") is not None and v["expires"] <= now]:
            del store[key]
        return len(store) < MAX_ENTRIES

    def _sign(self, value: str) -> str:
        return hmac.new(self._key, value.encode(), hashlib.sha256).hexdigest()

    def _bound(self, request: Request) -> str | None:
        """The pending sign-in this browser is bound to, or None."""
        value = _cookie(request.headers.get("cookie", ""), BINDING_COOKIE)
        if not value or "." not in value:
            return None
        pending_id, _, signature = value.rpartition(".")
        return pending_id if hmac.compare_digest(signature, self._sign(pending_id)) else None

    # --- routing -------------------------------------------------------------

    def handle(self, request: Request) -> Response:
        path = request.path
        if path in DISCOVERY_PATHS and request.method == "GET":
            return self._discovery(request)
        if path == "/oauth/register" and request.method == "POST":
            return self._record("register", self._register, request)
        if path == "/oauth/authorize" and request.method == "GET":
            return self._record("authorize", self._consent, request)
        if path == "/oauth/authorize" and request.method == "POST":
            return self._record("authorize", self._approve, request)
        if path == "/oauth/callback" and request.method == "GET":
            return self._record("callback", self._callback, request)
        if path == "/oauth/token" and request.method == "POST":
            return self._record("token", self._token, request)
        self._metrics.observe_mcp_oauth("other", "other")
        return _error(404, "not_found")

    def _record(self, step: str, handler: Callable[[Request], Response], request: Request) -> Response:
        response = handler(request)
        if response.status == 503:
            result = "unavailable"
        elif response.status >= 400:
            result = "refused"
        else:
            result = "success"
        self._metrics.observe_mcp_oauth(step, result)
        return response

    # --- steps ---------------------------------------------------------------

    def _discovery(self, request: Request) -> Response:
        host = request.headers.get("host", "")
        if not HOST.fullmatch(host):
            self._metrics.observe_mcp_oauth("discovery", "refused")
            return _error(400, "invalid_request")
        origin = f"https://{host}"
        self._metrics.observe_mcp_oauth("discovery", "success")
        if request.path == "/.well-known/oauth-protected-resource":
            return json_response(200, {"resource": f"{origin}/mcp", "authorization_servers": [origin]})
        return json_response(
            200,
            {
                "issuer": origin,
                "authorization_endpoint": f"{origin}/oauth/authorize",
                "token_endpoint": f"{origin}/oauth/token",
                "registration_endpoint": f"{origin}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
            },
        )

    def _register(self, request: Request) -> Response:
        try:
            payload = json.loads(request.body) if request.body else None
        except json.JSONDecodeError:
            payload = None
        uris = payload.get("redirect_uris") if isinstance(payload, dict) else None
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and callback_allowed(u) for u in uris):
            return _error(400, "invalid_redirect_uri")
        with self._lock:
            if not self._room(self._clients, self._clock()):
                return _error(503, "temporarily_unavailable")
            client_id = secrets.token_urlsafe(16)
            self._clients[client_id] = {"redirect_uris": set(uris), "expires": None}
        return json_response(
            201,
            {
                "client_id": client_id,
                "redirect_uris": uris,
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
            },
        )

    def _consent(self, request: Request) -> Response:
        query = {k: v[0] for k, v in parse_qs(request.query, keep_blank_values=True).items()}
        client = self._clients.get(query.get("client_id", ""))
        redirect = query.get("redirect_uri", "")
        if (
            client is None
            or redirect not in client["redirect_uris"]
            or not callback_allowed(redirect)
            or query.get("response_type") != "code"
            or query.get("code_challenge_method") != "S256"
            or not query.get("code_challenge")
        ):
            return _error(400, "invalid_request")
        with self._lock:
            now = self._clock()
            if not self._room(self._pending, now):
                return _error(503, "temporarily_unavailable")
            pending_id = secrets.token_urlsafe(24)
            self._pending[pending_id] = {
                "client_id": query["client_id"],
                "redirect_uri": redirect,
                "state": query.get("state", ""),
                "challenge": query["code_challenge"],
                "expires": now + PENDING_TTL_SECONDS,
            }
        cookie = f"{BINDING_COOKIE}={pending_id}.{self._sign(pending_id)}; Max-Age={PENDING_TTL_SECONDS}; Path=/oauth; HttpOnly; Secure; SameSite=Strict"
        page = (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Allow Alana access</title></head><body>"
            f"<p>Allow <strong>{html.escape(urlsplit(redirect).hostname or '')}</strong> to use Alana's MCP tools?</p>"
            "<form method=\"post\" action=\"/oauth/authorize\">"
            f"<input type=\"hidden\" name=\"pending\" value=\"{html.escape(pending_id)}\">"
            "<button type=\"submit\">Allow</button></form></body></html>"
        )
        return html_response(200, page, (("Set-Cookie", cookie),))

    def _approve(self, request: Request) -> Response:
        pending_id = _form(request.body).get("pending", "")
        if self._bound(request) != pending_id or not pending_id:
            return _error(400, "unbound")
        with self._lock:
            pending = self._pending.get(pending_id)
            if pending is None or pending["expires"] <= self._clock():
                return _error(400, "expired")
        if self._sign_in_url is None:
            return _error(503, "temporarily_unavailable")
        location = self._sign_in_url(pending_id)
        return Response(303, b"", (("Location", location), ("Cache-Control", "no-store")))

    def _callback(self, request: Request) -> Response:
        query = {k: v[0] for k, v in parse_qs(request.query, keep_blank_values=True).items()}
        state = query.get("state", "")
        if not state or self._bound(request) != state:
            return _error(400, "unbound")
        with self._lock:
            pending = self._pending.get(state)
            if pending is None or pending["expires"] <= self._clock():
                return _error(400, "expired")
        if self._exchange is None:
            return _error(503, "temporarily_unavailable")
        try:
            access_token = self._exchange(query.get("code", ""))
        except SignInRefused:
            return _error(400, "access_denied")
        except SignInUnavailable:
            return _error(503, "temporarily_unavailable")
        with self._lock:
            now = self._clock()
            pending = self._pending.pop(state, None)
            if pending is None or not self._room(self._codes, now):
                return _error(503, "temporarily_unavailable")
            code = secrets.token_urlsafe(32)
            self._codes[code] = {
                "client_id": pending["client_id"],
                "redirect_uri": pending["redirect_uri"],
                "challenge": pending["challenge"],
                "token": access_token,
                "expires": now + CODE_TTL_SECONDS,
            }
        query_string = urlencode({"code": code, "state": pending["state"]})
        separator = "&" if urlsplit(pending["redirect_uri"]).query else "?"
        location = f"{pending['redirect_uri']}{separator}{query_string}"
        clear = f"{BINDING_COOKIE}=; Max-Age=0; Path=/oauth; HttpOnly; Secure; SameSite=Strict"
        return Response(303, b"", (("Location", location), ("Set-Cookie", clear), ("Cache-Control", "no-store")))

    def _token(self, request: Request) -> Response:
        form = _form(request.body)
        with self._lock:
            record = self._codes.pop(form.get("code", ""), None)
        if record is None or record["expires"] <= self._clock():
            return _error(400, "invalid_grant")
        if form.get("grant_type") != "authorization_code":
            return _error(400, "unsupported_grant_type")
        if (
            form.get("client_id") != record["client_id"]
            or form.get("redirect_uri") != record["redirect_uri"]
            or not hmac.compare_digest(_s256(form.get("code_verifier", "")), record["challenge"])
        ):
            return _error(400, "invalid_grant")
        return json_response(200, {"access_token": record["token"], "token_type": "Bearer"})
