"""Condell v1 render role: one stateless web-source render driven by an order.

Holder, lease and fencing live here, in memory. The launcher (a wrapper of
startup.sh), the clock and the Authorizer are injected. Keys never leave this
module except through the launcher environment.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping
from urllib.parse import urlsplit

from condell_auth import Authorizer, AuthorizerUnavailable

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
    "not-found": 404,
}


def lifecycle_adapter_enabled(program_id: str | None) -> bool:
    """The legacy lifecycle routes exist only while PROGRAM_ID is configured."""
    return bool((program_id or "").strip())


class CondellError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason
        self.status = HTTP_STATUS[reason]
        self.message = message or reason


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
            raise CondellError("invalid-argument", "keyRef is not supported by this runtime")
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
        "WINDOW_SIZE": f"{spec['width']}x{spec['height']}",  # type: ignore[index]
        "FPS": str(spec["fps"]),  # type: ignore[index]
        "VIDEO_BITRATE": f"{video}k",
        "VIDEO_MAXRATE": f"{video}k",
        "VIDEO_BUFSIZE": f"{video * 2}k",
        "AUDIO_BITRATE": f"{spec['audioKbps']}k",  # type: ignore[index]
        "RTMP_OUTPUTS": ",".join(f"{t['url']}/{t['key']}" for t in order["outputs"]),  # type: ignore[attr-defined]
    }


def output_hosts(value: str | None) -> frozenset[str] | None:
    """Rule 6 configuration: comma-separated allowed output hosts; unset or empty means no restriction."""
    hosts = frozenset(h.strip().lower() for h in (value or "").split(",") if h.strip())
    return hosts or None


def audit_line(principal: str, permission: str, stream_id: str, generation: object, reason: str) -> None:
    """Rule 7: one line per decision, never a token or key."""
    print(
        f"[condell] event=decision principal={principal or '-'} permission={permission} "
        f"stream={stream_id or '-'} generation={generation if generation is not None else '-'} reason={reason}",
        flush=True,
    )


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
        allowed_hosts: Iterable[str] | None = None,
        audit: Callable[[str, str, str, object, str], None] = audit_line,
    ):
        self.authorizer = authorizer
        self.launcher = launcher
        self.clock = clock
        self.wall_clock = wall_clock or clock
        self.blocked = blocked
        self.allowed_hosts = None if allowed_hosts is None else frozenset(allowed_hosts)
        self.audit = audit
        self.claim: Claim | None = None
        self.lock = threading.RLock()
        self.local = threading.local()

    # -- authorization -------------------------------------------------
    def _authorize(self, token: str, permission: str) -> str:
        try:
            decision = self.authorizer.authorize(token, permission)
        except AuthorizerUnavailable:
            raise CondellError("authorizer-unavailable", "authorizer unavailable") from None
        if not decision.authenticated or not decision.principal_id:
            # No principal means no holder identity: refused, never shared as "".
            raise CondellError("unauthenticated", "invalid token")
        self.local.principal = decision.principal_id
        if not decision.allowed:
            raise CondellError("permission-denied", f"{permission} not granted")
        return decision.principal_id

    def _may_take_over(self, token: str) -> bool:
        try:
            self._authorize(token, TAKEOVER)
        except CondellError as error:
            if error.reason == "authorizer-unavailable":
                raise
            return False
        self.local.takeover = True
        return True

    def _audited(self, permission: str, stream_id: str, generation: object, action: Callable[[], object]):
        """Run one contract action and write its audit line (rule 7), accepted or refused."""
        self.local.principal, self.local.takeover = "", False
        try:
            result = action()
        except CondellError as error:
            self.audit(self.local.principal, permission, stream_id, generation, error.reason)
            raise
        self.audit(
            self.local.principal, permission, stream_id, generation,
            "takeover" if self.local.takeover else "accepted",
        )
        return result

    def _guard_outputs(self, order: Mapping[str, object]) -> None:
        """Rule 6: an output host outside the configured allowlist is refused."""
        if self.allowed_hosts is None:
            return
        for target in order["outputs"]:  # type: ignore[attr-defined]
            if (urlsplit(target["url"]).hostname or "") not in self.allowed_hosts:
                raise CondellError("permission-denied", "output host is not allowed")

    def live(self) -> bool:
        """Whether a render order holds the runtime (the lifecycle start refuses it then)."""
        with self.lock:
            self.expire()
            return self.claim is not None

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

    def apply(self, token: str, stream_id: str, body: object, keys_allowed: bool = True) -> dict[str, object]:
        generation = body.get("generation") if isinstance(body, dict) else None
        return self._audited(
            APPLY, stream_id, generation, lambda: self._apply(token, stream_id, body, keys_allowed)
        )

    def _apply(self, token: str, stream_id: str, body: object, keys_allowed: bool) -> dict[str, object]:
        principal = self._authorize(token, APPLY)
        order = validate_order(stream_id, body)
        if not keys_allowed:
            # Every accepted output carries a key (keyRef is refused), and a key needs TLS.
            raise CondellError("invalid-argument", "a target key needs a TLS listener")
        self._guard_outputs(order)
        with self.lock:
            self.expire()
            claim = self.claim
            if claim is not None and claim.stream_id != stream_id:
                raise CondellError("capacity", "a render is already live")
            if claim is None and self.blocked():
                raise CondellError("capacity", "the lifecycle pipeline is running")
            if claim is not None:
                if claim.principal != principal:
                    if not self._may_take_over(token):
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
            if claim.principal != principal and not self._may_take_over(token):
                raise CondellError(conflict, "stream is held by another principal")
            return claim

    def get(self, token: str, stream_id: str) -> dict[str, object] | None:
        return self._audited(READ, stream_id, None, lambda: self._get(token, stream_id))

    def _get(self, token: str, stream_id: str) -> dict[str, object] | None:
        with self.lock:
            claim = self._visible(token, stream_id, READ)
            return None if claim is None else self._status(claim)

    def list(self, token: str, all_holders: bool = False) -> dict[str, object]:
        permission = ADMIN if all_holders else READ
        return self._audited(permission, "", None, lambda: self._list(token, all_holders))

    def _list(self, token: str, all_holders: bool) -> dict[str, object]:
        principal = self._authorize(token, READ)
        if all_holders:
            self._authorize(token, ADMIN)
        with self.lock:
            self.expire()
            claim = self.claim
            visible = claim is not None and (all_holders or claim.principal == principal)
            return {"streams": [self._status(claim)] if visible and claim else []}

    def stop(self, token: str, stream_id: str, generation: object) -> dict[str, object]:
        return self._audited(STOP, stream_id, generation, lambda: self._stop(token, stream_id, generation))

    def _stop(self, token: str, stream_id: str, generation: object) -> dict[str, object]:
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


def redact(text: str, keys: list[str]) -> str:
    for key in keys:
        if key:
            text = text.replace(key, "[redacted]")
    return text
