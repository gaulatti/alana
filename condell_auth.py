"""Condell v1 authorization port: any Authorizer that implements Pompeii's Authorize.

The principal is the ``principal_id`` of the decision (an opaque PAT has no issuer
claims). Decisions are cached for at most 30 seconds, keyed by token hash and
permission. The Authorizer, its gRPC channel factories and the clock are injected.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

import grpc

from condell_proto import authorization_pb2, authorization_pb2_grpc

DECISION_TTL_SECONDS = 30.0
AUTHORIZE_TIMEOUT_SECONDS = 2.0


class AuthorizerUnavailable(Exception):
    """The Authorizer cannot be reached; new actions fail closed."""


@dataclass(frozen=True)
class Decision:
    authenticated: bool
    allowed: bool
    reason: str = ""
    principal_id: str = ""


class Authorizer:
    """Port: any object with this method; implementations override it."""

    def authorize(self, token: str, permission: str) -> Decision:
        """Return the Authorizer decision for a token and one permission."""


class UnavailableAuthorizer:
    """Used when no Authorizer is configured: every action fails closed."""

    def authorize(self, token: str, permission: str) -> Decision:
        raise AuthorizerUnavailable("no authorizer configured")


class FakeAuthorizer:
    """An Authorizer backed by vectors/pat.json fixtures."""

    def __init__(self, fixtures: list[Mapping[str, object]], unavailable: bool = False):
        self.by_token = {str(item["token"]): item for item in fixtures}
        self.unavailable = unavailable
        self.calls: list[tuple[str, str]] = []

    def authorize(self, token: str, permission: str) -> Decision:
        self.calls.append((token, permission))
        if self.unavailable:
            raise AuthorizerUnavailable("authorizer-unavailable")
        fixture = self.by_token.get(token) if token else None
        if fixture is None:
            return Decision(False, False, "invalid-token")
        principal = str(fixture["principal_id"])
        if permission in fixture["permissions"]:  # type: ignore[operator]
            return Decision(True, True, "allowed", principal)
        return Decision(True, False, "permission-denied", principal)


class CachedAuthorizer:
    """Decision cache of at most 30 s; unavailable results are never cached."""

    def __init__(
        self,
        source: Authorizer,
        clock: Callable[[], float],
        ttl: float = DECISION_TTL_SECONDS,
    ):
        self.source = source
        self.clock = clock
        self.ttl = min(ttl, DECISION_TTL_SECONDS)
        self.cache: dict[tuple[str, str], tuple[float, Decision]] = {}

    def authorize(self, token: str, permission: str) -> Decision:
        key = (hashlib.sha256(token.encode()).hexdigest(), permission)
        now = self.clock()
        hit = self.cache.get(key)
        if hit is not None and now - hit[0] < self.ttl:
            return hit[1]
        decision = self.source.authorize(token, permission)
        self.cache[key] = (now, decision)
        return decision


class GrpcAuthorizer:
    """Any Authorizer serving pompeii.authorization.v1.AuthorizationService/Authorize.

    A transport failure is AuthorizerUnavailable, so new actions fail closed.
    """

    def __init__(self, stub: object, team_id: str = "", timeout: float = AUTHORIZE_TIMEOUT_SECONDS):
        self.stub = stub
        self.team_id = team_id
        self.timeout = timeout

    def authorize(self, token: str, permission: str) -> Decision:
        request = authorization_pb2.AuthorizeRequest(
            bearer_token=token, permission=permission, team_id=self.team_id
        )
        try:
            response = self.stub.Authorize(request, timeout=self.timeout)  # type: ignore[attr-defined]
        except grpc.RpcError:
            raise AuthorizerUnavailable("authorizer-unavailable") from None
        return Decision(
            bool(response.authenticated),
            bool(response.allowed),
            str(response.reason),
            str(response.principal_id),
        )


def build_authorizer(
    url: str,
    clock: Callable[[], float],
    team_id: str = "",
    insecure_channel: Callable[[str], object] = grpc.insecure_channel,
    secure_channel: Callable[[str, object], object] = grpc.secure_channel,
    credentials: Callable[[], object] = grpc.ssl_channel_credentials,
) -> CachedAuthorizer:
    """The cached Authorizer at CONDELL_AUTHORIZER_URL.

    ``grpcs://host:port`` uses TLS; ``grpc://host:port`` or a bare ``host:port`` does not.
    Without a URL every action fails closed (UNAVAILABLE).
    """
    url = (url or "").strip()
    if not url:
        return CachedAuthorizer(UnavailableAuthorizer(), clock)
    if url.startswith("grpcs://"):
        channel = secure_channel(url[len("grpcs://") :], credentials())
    else:
        channel = insecure_channel(url[len("grpc://") :] if url.startswith("grpc://") else url)
    stub = authorization_pb2_grpc.AuthorizationServiceStub(channel)
    return CachedAuthorizer(GrpcAuthorizer(stub, team_id), clock)


def bearer_token(header: str) -> str:
    """The token of an ``Authorization: Bearer <token>`` header, or ''."""
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def load_vectors(path: Path) -> dict[str, object]:
    document = json.loads(Path(path).read_text())
    if document.get("version") != "condell-pat-vectors/1":
        raise ValueError("unsupported vector version")
    return document
