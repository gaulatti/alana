"""Condell v1 render role: one stateless web-source render driven by an order.

Holder, lease and fencing live here, in memory. The launcher (a wrapper of
startup.sh), the clock and the Authorizer are injected. Keys never leave this
module except through the launcher environment.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone
from typing import Callable, Mapping
from urllib.parse import urlsplit

from condell_auth import Authorizer, AuthorizerUnavailable

# Rule 7: every decision is audited with principal_id, permission, stream id, generation and
# reason. Tokens and keys are never passed to this logger.
AUDIT_LOG = logging.getLogger("condell.audit")

STREAM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TARGET_ID = STREAM_ID
MAX_OUTPUTS = 20
LEASE_MIN, LEASE_MAX = 30, 3600
OUTPUT_SCHEMES = ("rtmp", "rtmps")
APPLY, STOP, READ = "condell:stream:apply", "condell:stream:stop", "condell:stream:read"
ADMIN, TAKEOVER = "condell:stream:admin", "condell:stream:takeover"
CONTRACT = "condell/v1"

HTTP_STATUS = {
    "unauthenticated": 401,
    "permission-denied": 403,
    "stream-claimed": 409,
    "stale-generation": 409,
    "generation-conflict": 409,
    "capacity": 429,
    "invalid-argument": 400,
    "authorizer-unavailable": 503,
}


def lifecycle_adapter_enabled(program_id: str | None) -> bool:
    """The legacy lifecycle routes exist only while PROGRAM_ID is configured."""
    return bool((program_id or "").strip())


def audit(**fields: object) -> None:
    """One audit record (rule 7). Callers pass identifiers and reasons only."""
    AUDIT_LOG.info("condell.audit %s", json.dumps(fields, sort_keys=True, default=str))


class CondellError(Exception):
    def __init__(self, reason: str, message: str = "", principal: str = ""):
        super().__init__(message or reason)
        self.reason = reason
        self.status = HTTP_STATUS[reason]
        self.message = message or reason
        # The principal the Authorizer named, when it answered (known even on a refusal).
        self.principal = principal

    def body(self) -> dict[str, str]:
        return {"error": self.message, "reason": self.reason}


class Handle:
    """Port: a running render; launchers return implementations of it."""

    def stop(self) -> None:
        """Stop the render."""

    def ready(self) -> bool:
        """Whether the render produces output."""

    def targets(self) -> Mapping[int, Mapping[str, object]]:
        """Per output index (1-based): {"running": bool, "progressing": bool, "code": int|None}."""


Launcher = Callable[[Mapping[str, str]], Handle]


def _integer(value: object, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise CondellError("invalid-argument", f"{name} must be an integer from {low} to {high}")
    return value


def validate_order(stream_id: str, body: object) -> dict[str, object]:
    """A normalized order from the JSON body of Apply; INVALID_ARGUMENT otherwise."""
    if not STREAM_ID.fullmatch(stream_id or ""):
        raise CondellError("invalid-argument", "invalid stream id")
    if not isinstance(body, dict):
        raise CondellError("invalid-argument", "order must be an object")
    generation = _integer(body.get("generation"), "generation", 1, 2**62)
    lease = _integer(body.get("leaseSeconds"), "leaseSeconds", LEASE_MIN, LEASE_MAX)
    render = body.get("render")
    if not isinstance(render, dict):
        raise CondellError("invalid-argument", "render spec is required")
    source = render.get("source")
    if not isinstance(source, dict) or source.get("kind") != "web":
        raise CondellError("invalid-argument", "only source.kind web is supported")
    url = source.get("url")
    if (
        not isinstance(url, str)
        or not re.fullmatch(r"https?://[^\s,]+", url)
    ):
        raise CondellError("invalid-argument", "source.url must be an http(s) URL")
    spec = {
        "url": url,
        "width": _integer(render.get("width"), "width", 16, 7680),
        "height": _integer(render.get("height"), "height", 16, 4320),
        "fps": _integer(render.get("fps"), "fps", 1, 120),
        "videoKbps": _integer(render.get("videoKbps"), "videoKbps", 100, 100000),
        "audioKbps": _integer(render.get("audioKbps"), "audioKbps", 16, 1000),
    }
    outputs = body.get("outputs")
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= MAX_OUTPUTS:
        raise CondellError("invalid-argument", f"outputs must hold 1 to {MAX_OUTPUTS} targets")
    targets: list[dict[str, str]] = []
    for item in outputs:
        if not isinstance(item, dict):
            raise CondellError("invalid-argument", "output must be an object")
        target_id, target_url, key = item.get("id"), item.get("url"), item.get("key")
        if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
            raise CondellError("invalid-argument", "invalid output id")
        if any(target_id == t["id"] for t in targets):
            raise CondellError("invalid-argument", "duplicate output id")
        if item.get("keyRef") is not None:
            raise CondellError("invalid-argument", "output key must be a raw key sent over TLS; keyRef is not resolved here")
        if (
            not isinstance(target_url, str)
            or not re.fullmatch(r"(?:%s)://[^\s,@?#]+" % "|".join(OUTPUT_SCHEMES), target_url)
            or not isinstance(key, str)
            or not re.fullmatch(r"[^\s,]{1,2048}", key)
        ):
            raise CondellError("invalid-argument", "output needs an rtmp(s) url without a key, and a key")
        targets.append({"id": target_id, "url": target_url.rstrip("/"), "key": key})
    return {"generation": generation, "leaseSeconds": lease, "spec": spec, "outputs": targets}


def launcher_environment(order: Mapping[str, object]) -> dict[str, str]:
    """The startup.sh environment an order maps to. Carries keys: never log it."""
    spec = order["spec"]  # type: ignore[index]
    video = int(spec["videoKbps"])  # type: ignore[index]
    return {
        "CHANNEL_BROWSER_URL": str(spec["url"]),  # type: ignore[index]
        "RESOLUTION": f"{spec['width']}x{spec['height']}",  # type: ignore[index]
        "FPS": str(spec["fps"]),  # type: ignore[index]
        "VIDEO_BITRATE": f"{video}k",
        "VIDEO_MAXRATE": f"{video}k",
        "VIDEO_BUFSIZE": f"{video * 2}k",
        "AUDIO_BITRATE": f"{spec['audioKbps']}k",  # type: ignore[index]
        "RTMP_OUTPUTS": ",".join(f"{t['url']}/{t['key']}" for t in order["outputs"]),  # type: ignore[attr-defined]
    }


class Claim:
    def __init__(self, stream_id: str, principal: str, order: dict[str, object], handle: Handle, expires: float):
        self.stream_id = stream_id
        self.principal = principal
        self.order = order
        self.handle = handle
        self.expires = expires


class RenderEngine:
    def __init__(
        self,
        authorizer: Authorizer,
        launcher: Launcher,
        clock: Callable[[], float],
        wall_clock: Callable[[], float] | None = None,
        blocked: Callable[[], bool] = lambda: False,
        output_hosts: frozenset[str] | None = None,
    ):
        self.authorizer = authorizer
        self.launcher = launcher
        self.clock = clock
        self.wall_clock = wall_clock or clock
        self.blocked = blocked
        # Rule 6: when configured, an output host outside this set is refused.
        self.output_hosts = output_hosts
        self.claim: Claim | None = None
        self.lock = threading.RLock()

    # -- authorization -------------------------------------------------
    def _authorize(self, token: str, permission: str) -> str:
        try:
            decision = self.authorizer.authorize(token, permission)
        except AuthorizerUnavailable:
            raise CondellError("authorizer-unavailable", "authorizer unavailable") from None
        if not decision.authenticated:
            raise CondellError("unauthenticated", "invalid token")
        if not decision.allowed:
            raise CondellError("permission-denied", f"{permission} not granted", decision.principal_id)
        return decision.principal_id

    def _may_take_over(self, token: str, stream_id: str, generation: object) -> bool:
        try:
            principal = self._authorize(token, TAKEOVER)
        except CondellError as error:
            if error.reason == "authorizer-unavailable":
                raise
            return False
        audit(event="takeover", principal=principal, permission=TAKEOVER, stream_id=stream_id,
              generation=generation, outcome="allowed")
        return True

    # -- lease ---------------------------------------------------------
    def expire(self) -> None:
        with self.lock:
            claim = self.claim
            if claim is not None and self.clock() >= claim.expires:
                self._release()

    def expire_all(self) -> None:
        with self.lock:
            self._release()

    def _release(self) -> None:
        claim, self.claim = self.claim, None
        if claim is not None:
            claim.handle.stop()

    # -- contract ------------------------------------------------------
    def capabilities(self) -> dict[str, object]:
        return {
            "contract": CONTRACT,
            "roles": ["render"],
            "serviceName": "alana",
            "maxStreams": 1,
            "outputSchemes": list(OUTPUT_SCHEMES),
            "sourceKinds": ["web"],
        }

    def apply(self, token: str, stream_id: str, body: object) -> dict[str, object]:
        principal = self._authorize(token, APPLY)
        order = validate_order(stream_id, body)
        if self.output_hosts is not None and any(
            urlsplit(target["url"]).hostname not in self.output_hosts for target in order["outputs"]  # type: ignore[attr-defined]
        ):
            raise CondellError("permission-denied", "output host is not allowed", principal)
        with self.lock:
            self.expire()
            claim = self.claim
            if claim is not None and claim.stream_id != stream_id:
                raise CondellError("capacity", "a render is already live")
            if claim is None and self.blocked():
                raise CondellError("capacity", "the lifecycle pipeline is running")
            if claim is not None:
                if claim.principal != principal:
                    if not self._may_take_over(token, stream_id, order["generation"]):
                        raise CondellError("stream-claimed", "stream is held by another principal")
                else:
                    held = int(claim.order["generation"])  # type: ignore[call-overload]
                    if order["generation"] < held:  # type: ignore[operator]
                        raise CondellError("stale-generation", "generation is lower than the current one")
                    if order["generation"] == held:
                        if order != claim.order:
                            raise CondellError("generation-conflict", "same generation with a different order")
                        claim.expires = self.clock() + int(order["leaseSeconds"])  # type: ignore[call-overload]
                        return self._status(claim)
                self._release()
            handle = self.launcher(launcher_environment(order))
            self.claim = Claim(stream_id, principal, order, handle, self.clock() + int(order["leaseSeconds"]))  # type: ignore[call-overload]
            return self._status(self.claim)

    def _visible(
        self, token: str, stream_id: str, permission: str, conflict: str = "permission-denied"
    ) -> Claim | None:
        principal = self._authorize(token, permission)
        with self.lock:
            self.expire()
            claim = self.claim
            if claim is None or claim.stream_id != stream_id:
                return None
            if claim.principal != principal and not self._may_take_over(token, stream_id, None):
                raise CondellError(conflict, "stream is held by another principal")
            return claim

    def busy(self) -> bool:
        """Whether a render order is live; an expired lease is released first."""
        with self.lock:
            self.expire()
            return self.claim is not None

    def get(self, token: str, stream_id: str) -> dict[str, object] | None:
        with self.lock:
            claim = self._visible(token, stream_id, READ)
            return None if claim is None else self._status(claim)

    def list(self, token: str, all_holders: bool = False) -> dict[str, object]:
        principal = self._authorize(token, READ)
        if all_holders:
            self._authorize(token, ADMIN)
        with self.lock:
            self.expire()
            claim = self.claim
            visible = claim is not None and (all_holders or claim.principal == principal)
            return {"streams": [self._status(claim)] if visible and claim else []}

    def stop(self, token: str, stream_id: str, generation: object) -> dict[str, object]:
        self._authorize(token, STOP)
        generation = _integer(generation, "generation", 1, 2**62)
        with self.lock:
            claim = self._visible(token, stream_id, STOP, "stream-claimed")
            if claim is None:
                return {"streamId": stream_id, "state": "EXPIRED"}
            if generation < int(claim.order["generation"]):  # type: ignore[call-overload]
                raise CondellError("stale-generation", "generation is lower than the current one")
            self._release()
            return {"streamId": stream_id, "generation": generation, "state": "EXPIRED"}

    # -- status --------------------------------------------------------
    def _status(self, claim: Claim) -> dict[str, object]:
        order = claim.order
        states = claim.handle.targets()
        keys = [t["key"] for t in order["outputs"]]  # type: ignore[attr-defined]
        outputs = []
        for index, target in enumerate(order["outputs"], 1):  # type: ignore[attr-defined]
            info = states.get(index, {})
            code = info.get("code")
            if info.get("running"):
                state = "LIVE" if info.get("progressing") else "WAITING_FOR_SIGNAL"
                last_error = ""
            elif code is not None:
                state, last_error = "FAILED", f"exited code={code}"
            else:
                state, last_error = "ACCEPTED", ""
            outputs.append({"id": target["id"], "state": state, "lastError": redact(last_error, keys)})
        if any(o["state"] == "LIVE" for o in outputs):
            state = "LIVE"
        elif outputs and all(o["state"] == "FAILED" for o in outputs):
            state = "FAILED"
        else:
            running = any(o["state"] == "WAITING_FOR_SIGNAL" for o in outputs)
            state = "WAITING_FOR_SIGNAL" if running else "ACCEPTED"
        expires = datetime.fromtimestamp(
            self.wall_clock() + max(0.0, claim.expires - self.clock()), timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {
            "streamId": claim.stream_id,
            "generation": order["generation"],
            "state": state,
            "holderPrincipalId": claim.principal,
            "leaseExpiresAt": expires,
            "outputs": outputs,
        }


def output_hosts_from_environ(environ: Mapping[str, str]) -> frozenset[str] | None:
    """Rule 6: the output hosts this service may publish to (CONDELL_OUTPUT_HOSTS, comma separated); None is no guard."""
    hosts = frozenset(part.strip().lower() for part in environ.get("CONDELL_OUTPUT_HOSTS", "").split(",") if part.strip())
    return hosts or None


def redact(text: str, keys: list[str]) -> str:
    for key in keys:
        if key:
            text = text.replace(key, "[redacted]")
    return text
