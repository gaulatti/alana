"""The Pompeii Authorize seam used by the MCP endpoint.

Pompeii decides whether a credential holds a key. The production wire client is
to be generated from gaulatti/pompeii's authorization.proto, which is neither in
this repository nor in the issue text (owner_decisions Class 4). Until that
client is injected, every decision is undecidable, so the endpoint fails closed.
"""

from __future__ import annotations

from enum import Enum
from typing import Callable


class Decision(Enum):
    ALLOW = "allow"
    DENY = "deny"


class Undecidable(Exception):
    """Pompeii gave no usable answer: no client, unreachable, timed out, or unknown."""


class Authorizer:
    """Asks Pompeii whether a credential holds a key.

    ``call`` receives the credential and key and returns ``"allow"`` or ``"deny"``.
    Any failure, and any other answer, raises :class:`Undecidable`; nothing is
    ever allowed by default.
    """

    def __init__(self, call: Callable[[str, str], str] | None = None) -> None:
        self._call = call

    def authorize(self, credential: str, key: str) -> Decision:
        if self._call is None:
            raise Undecidable("no Pompeii client is configured")
        try:
            answer = self._call(credential, key)
        except Exception as error:
            raise Undecidable("Pompeii did not answer") from error
        if answer == Decision.ALLOW.value:
            return Decision.ALLOW
        if answer == Decision.DENY.value:
            return Decision.DENY
        raise Undecidable("Pompeii answered with an unknown decision")
