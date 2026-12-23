"""Condell v1 authorization port: any Authorizer that implements Pompeii's Authorize.

The principal is the ``principal_id`` of the decision (an opaque PAT has no issuer
claims). Decisions are cached for at most 30 seconds, keyed by token hash and
permission. The clock is injected; the only I/O is the gRPC call a GrpcAuthorizer
makes through its injected stub.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

import grpc

import condell_proto

DECISION_TTL_SECONDS = 30.0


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


def bearer_token(header: str) -> str:
    """The token of an ``Authorization: Bearer <token>`` header, or ''."""
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def load_vectors(path: Path) -> dict[str, object]:
    document = json.loads(Path(path).read_text())
    if document.get("version") != "condell-pat-vectors/1":
        raise ValueError("unsupported vector version")
    return document


class GrpcAuthorizer:
    """Pompeii's ``Authorize`` (or any Authorizer with that gRPC shape), called through an injected stub.

    A transport failure is ``AuthorizerUnavailable``: the caller fails closed and nothing is cached.
    """

    def __init__(self, stub: object, timeout: float = 5.0):
        self.stub = stub
        self.timeout = timeout

    def authorize(self, token: str, permission: str) -> Decision:
        request = condell_proto.authorization_pb2.AuthorizeRequest(bearer_token=token, permission=permission)
        try:
            reply = self.stub.Authorize(request, timeout=self.timeout)  # type: ignore[attr-defined]
        except grpc.RpcError:
            raise AuthorizerUnavailable("authorizer call failed") from None
        return Decision(reply.authenticated, reply.allowed, reply.reason, reply.principal_id)


def authorizer_from_environ(
    environ: Mapping[str, str],
    *,
    insecure: Callable[[str], object] = grpc.insecure_channel,
    secure: Callable[[str, object], object] = grpc.secure_channel,
    ssl_credentials: Callable[[], object] = grpc.ssl_channel_credentials,
) -> Authorizer:
    """The Authorizer named by CONDELL_AUTHORIZER_URL (host:port, grpc://, or grpcs://); unset fails closed."""
    target = environ.get("CONDELL_AUTHORIZER_URL", "").strip()
    if not target:
        return UnavailableAuthorizer()
    if target.startswith("grpcs://"):
        channel = secure(target.removeprefix("grpcs://"), ssl_credentials())
    else:
        channel = insecure(target.removeprefix("grpc://"))
    return GrpcAuthorizer(condell_proto.authorization_pb2_grpc.AuthorizationServiceStub(channel))  # type: ignore[return-value]
