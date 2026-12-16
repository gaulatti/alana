"""Bearer routing and refusal decisions for the MCP endpoint.

Credentials are routed by shape. A JWT and a well-formed ``pmp_pat_`` value go to
Pompeii's Authorize; any other shape is refused with 401 and no Pompeii call. A
personal access token may only ask for read keys. Repeated refusals from one
client are answered with 429 until the window clears. Nothing here logs or labels
a credential.
"""

from __future__ import annotations

import math
import re
import threading
from collections import deque
from dataclasses import dataclass

from alana_pompeii import Authorizer, Decision, Undecidable

PROGRAMS_READ_KEY = "alana:programs:read"
READ_KEYS = frozenset({PROGRAMS_READ_KEY})
PAT_PREFIX = "pmp_pat_"
PAT_BODY = re.compile(r"[A-Za-z0-9_-]{43}")
JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
FAILURE_LIMIT = 10
FAILURE_WINDOW_SECONDS = 60.0
RETRY_AFTER_SECONDS = 5
MAX_TRACKED_CLIENTS = 4096


@dataclass(frozen=True)
class Outcome:
    status: int
    result: str
    key: str
    retry_after: int | None = None


def bearer_credential(authorization: str | None) -> str | None:
    if authorization is None or not authorization.startswith("Bearer "):
        return None
    return authorization[len("Bearer ") :].strip()


def credential_kind(credential: str) -> str | None:
    if credential.startswith(PAT_PREFIX):
        return "pat" if PAT_BODY.fullmatch(credential[len(PAT_PREFIX) :]) else None
    return "jwt" if JWT.fullmatch(credential) else None


class FailureLimiter:
    """Counts refusals per client over a sliding window, in memory and bounded."""

    def __init__(
        self,
        limit: int = FAILURE_LIMIT,
        window: float = FAILURE_WINDOW_SECONDS,
        max_clients: int = MAX_TRACKED_CLIENTS,
    ) -> None:
        self._limit = limit
        self._window = window
        self._max_clients = max_clients
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, client: str, now: float) -> deque[float]:
        failures = self._failures.get(client, deque())
        while failures and now - failures[0] >= self._window:
            failures.popleft()
        if failures:
            self._failures[client] = failures
        else:
            self._failures.pop(client, None)
        return failures

    def retry_after(self, client: str, now: float) -> int | None:
        """Seconds until ``client`` may try again, or None when it is not limited."""
        with self._lock:
            failures = self._recent(client, now)
            if len(failures) < self._limit:
                return None
            return max(1, math.ceil(failures[0] + self._window - now))

    def record_failure(self, client: str, now: float) -> None:
        with self._lock:
            failures = self._recent(client, now)
            if client not in self._failures and len(self._failures) >= self._max_clients:
                # Bounded memory: forget the client that has been tracked the longest.
                self._failures.pop(next(iter(self._failures)))
            failures = self._failures.setdefault(client, failures)
            failures.append(now)

    def record_success(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


def _refused(limiter: FailureLimiter, client: str, now: float, status: int, result: str, key: str) -> Outcome:
    limiter.record_failure(client, now)
    return Outcome(status, result, key)


def authenticate(
    authorization: str | None,
    key: str,
    client: str,
    *,
    authorizer: Authorizer,
    limiter: FailureLimiter,
    now: float,
) -> Outcome:
    """Decide whether a request presenting ``authorization`` may use ``key``."""
    retry_after = limiter.retry_after(client, now)
    if retry_after is not None:
        return Outcome(429, "rate_limited", key, retry_after)
    credential = bearer_credential(authorization)
    if credential is None:
        return _refused(limiter, client, now, 401, "unauthenticated", key)
    kind = credential_kind(credential)
    if kind is None:
        return _refused(limiter, client, now, 401, "malformed", key)
    if kind == "pat" and key not in READ_KEYS:
        return _refused(limiter, client, now, 403, "denied", key)
    try:
        decision = authorizer.authorize(credential, key)
    except Undecidable:
        return Outcome(503, "undecidable", key, RETRY_AFTER_SECONDS)
    if decision is Decision.DENY:
        return _refused(limiter, client, now, 403, "denied", key)
    limiter.record_success(client)
    return Outcome(200, "allowed", key)
