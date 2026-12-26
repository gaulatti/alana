"""Condell v1 render role: stateless web-source renders driven by orders, one per stream.

Up to ``max_streams`` streams render at once (ALANA_MAX_STREAMS), each in its own slot:
its own Xvfb display, PulseAudio sink, DevTools port, fan-out ports and state directory
(``slot_environment``). Slot 0 keeps the single-render values, which the legacy lifecycle
pipeline also uses.

Holder, lease and fencing live here, in memory. The launcher (a wrapper of
startup.sh), the clock and the Authorizer are injected. Keys never leave this
module except through the launcher environment.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from typing import Callable, Mapping
from urllib.parse import quote, unquote, urlsplit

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


# Slot 0 is the single-render layout of startup.sh; slot k > 0 moves every per-render resource.
SLOT_DISPLAY_BASE = 98
SLOT_DEVTOOLS_BASE = 9222
SLOT_FANOUT_BASE = 23000
SLOT_FANOUT_STRIDE = 100  # above MAX_OUTPUTS: one UDP port per output
MAX_STREAMS_CEILING = 16


def configured_max_streams(environ: Mapping[str, str] = os.environ) -> int:
    """ALANA_MAX_STREAMS: how many renders run at once; 1 when unset or not a positive integer."""
    text = (environ.get("ALANA_MAX_STREAMS") or "").strip()
    if not text.isdigit() or int(text) < 1:
        return 1
    return min(int(text), MAX_STREAMS_CEILING)


def slot_environment(slot: int) -> dict[str, str]:
    """The startup.sh environment that isolates render slot ``slot``; slot 0 keeps today's values."""
    return {
        "ALANA_SLOT": str(slot),
        "ALANA_SLOT_DIR": "/tmp" if slot == 0 else f"/tmp/alana-slot-{slot}",
        "DISPLAY_NUM": f":{SLOT_DISPLAY_BASE + slot}",
        "PULSE_SINK_NAME": "stream_out" if slot == 0 else f"stream_out_{slot}",
        "CHROME_DEVTOOLS_PORT": str(SLOT_DEVTOOLS_BASE + slot),
        "RTMP_FANOUT_BASE_PORT": str(SLOT_FANOUT_BASE + SLOT_FANOUT_STRIDE * slot),
    }


# A Pompeii personal access token: the key of a condell service's ingest. condell#1: a condell stream key is
# `<streamId>?key=<PAT>`; the next hop admits the publisher by stream name and PAT.
CONDELL_PAT_PREFIX = "pmp_pat_"


def output_url(url: str, key: str, stream_id: str) -> str:
    """The publish URL of one target: `<url>/<streamId>?key=<PAT>` for a condell PAT, `<url>/<key>` otherwise."""
    if key.startswith(CONDELL_PAT_PREFIX) and stream_id:
        return f"{url}/{stream_id}?key={quote(key, safe='')}"
    return f"{url}/{key}"


PAGE_KEY = re.compile(r"^alrk_[A-Za-z0-9_-]{16,128}$")
DEFAULT_PAGE_KEY_ORIGIN = "https://alcantara.gaulatti.com"


def page_key(url: str, environ: Mapping[str, str] | None = None) -> str:
    """The renderer key of the Alcántara program page an order renders, or "" when it has none.

    Alana is one of the machines that serve a program (alcantara docs/renderer-keys.md): with the program's key
    its page joins the guests of a call. ALANA_PAGE_KEYS_FILE is a JSON object {"<programId>": "alrk_…"}; a key is
    given only to `<ALANA_PAGE_KEY_ORIGIN>/program/<programId>`, never to another origin or path. Read on every
    launch, so a rotated key is picked up by the next one. Never logged; any failure means no key.
    """
    environ = os.environ if environ is None else environ
    path = environ.get("ALANA_PAGE_KEYS_FILE", "")
    if not path:
        return ""
    origin = environ.get("ALANA_PAGE_KEY_ORIGIN", DEFAULT_PAGE_KEY_ORIGIN).rstrip("/")
    try:
        parts = urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" != origin or parts.query or parts.fragment:
            return ""
        segments = parts.path.split("/")
        if len(segments) != 3 or segments[1] != "program" or not segments[2]:
            return ""
        with open(path, encoding="utf-8") as handle:
            keys = json.load(handle)
        key = keys.get(unquote(segments[2]), "") if isinstance(keys, dict) else ""
    except (OSError, ValueError):
        return ""
    return key if isinstance(key, str) and PAGE_KEY.match(key) else ""


def launcher_environment(order: Mapping[str, object], stream_id: str = "") -> dict[str, str]:
    """The startup.sh environment an order maps to. Carries keys: never log it."""
    spec = order["spec"]  # type: ignore[index]
    video = int(spec["videoKbps"])  # type: ignore[index]
    key = page_key(str(spec["url"]))  # type: ignore[index]
    return {
        **({"CHANNEL_BROWSER_KEY": key} if key else {}),
        "CHANNEL_BROWSER_URL": str(spec["url"]),  # type: ignore[index]
        "RESOLUTION": f"{spec['width']}x{spec['height']}",  # type: ignore[index]
        "FPS": str(spec["fps"]),  # type: ignore[index]
        "VIDEO_BITRATE": f"{video}k",
        "VIDEO_MAXRATE": f"{video}k",
        "VIDEO_BUFSIZE": f"{video * 2}k",
        "AUDIO_BITRATE": f"{spec['audioKbps']}k",  # type: ignore[index]
        "RTMP_OUTPUTS": ",".join(
            output_url(t["url"], t["key"], stream_id) for t in order["outputs"]  # type: ignore[attr-defined]
        ),
    }


class Claim:
    def __init__(
        self, stream_id: str, principal: str, order: dict[str, object], handle: Handle, expires: float, slot: int = 0
    ):
        self.stream_id = stream_id
        self.slot = slot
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
        max_streams: int = 1,
    ):
        self.authorizer = authorizer
        self.launcher = launcher
        self.clock = clock
        self.wall_clock = wall_clock or clock
        self.blocked = blocked
        self.max_streams = max(1, int(max_streams))
        self.claims: dict[str, Claim] = {}
        self.lock = threading.RLock()

    def _free_slot(self) -> int | None:
        used = {claim.slot for claim in self.claims.values()}
        return next((slot for slot in range(self.max_streams) if slot not in used), None)

    # -- authorization -------------------------------------------------
    def _authorize(self, token: str, permission: str) -> str:
        try:
            decision = self.authorizer.authorize(token, permission)
        except AuthorizerUnavailable:
            raise CondellError("authorizer-unavailable", "authorizer unavailable") from None
        if not decision.authenticated:
            raise CondellError("unauthenticated", "invalid token")
        if not decision.allowed:
            raise CondellError("permission-denied", f"{permission} not granted")
        return decision.principal_id

    def _may_take_over(self, token: str) -> bool:
        try:
            self._authorize(token, TAKEOVER)
            return True
        except CondellError as error:
            if error.reason == "authorizer-unavailable":
                raise
            return False

    # -- lease ---------------------------------------------------------
    def expire(self) -> None:
        with self.lock:
            now = self.clock()
            for claim in [c for c in self.claims.values() if now >= c.expires]:
                self._release(claim)

    def expire_all(self) -> None:
        with self.lock:
            for claim in list(self.claims.values()):
                self._release(claim)

    def _release(self, claim: Claim) -> None:
        if self.claims.get(claim.stream_id) is claim:
            del self.claims[claim.stream_id]
        claim.handle.stop()

    # -- contract ------------------------------------------------------
    def capabilities(self) -> dict[str, object]:
        return {
            "contract": CONTRACT,
            "roles": ["render"],
            "serviceName": "alana",
            "maxStreams": self.max_streams,
            "outputSchemes": list(OUTPUT_SCHEMES),
            "sourceKinds": ["web"],
        }

    def apply(self, token: str, stream_id: str, body: object) -> dict[str, object]:
        principal = self._authorize(token, APPLY)
        order = validate_order(stream_id, body)
        with self.lock:
            self.expire()
            claim = self.claims.get(stream_id)
            if claim is None and len(self.claims) >= self.max_streams:
                raise CondellError("capacity", f"{self.max_streams} of {self.max_streams} renders are live")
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
                    if launcher_environment(order, stream_id) == launcher_environment(claim.order, stream_id):
                        # A higher generation that renders the same page to the same outputs (the controller
                        # raises it when another role's order changes, such as a destination added downstream):
                        # the running render is kept, so its output is never interrupted.
                        claim.order = order
                        claim.expires = self.clock() + int(order["leaseSeconds"])  # type: ignore[call-overload]
                        return self._status(claim)
                self._release(claim)
            slot = self._free_slot()
            if slot is None:  # unreachable: a free slot exists below max_streams
                raise CondellError("capacity", "no free render slot")
            handle = self.launcher({**launcher_environment(order, stream_id), **slot_environment(slot)})
            claim = Claim(stream_id, principal, order, handle, self.clock() + int(order["leaseSeconds"]), slot)  # type: ignore[call-overload]
            self.claims[stream_id] = claim
            return self._status(claim)

    def _visible(
        self, token: str, stream_id: str, permission: str, conflict: str = "permission-denied"
    ) -> Claim | None:
        principal = self._authorize(token, permission)
        with self.lock:
            self.expire()
            claim = self.claims.get(stream_id)
            if claim is None:
                return None
            if claim.principal != principal and not self._may_take_over(token):
                raise CondellError(conflict, "stream is held by another principal")
            return claim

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
            return {
                "streams": [
                    self._status(claim)
                    for claim in sorted(self.claims.values(), key=lambda c: c.stream_id)
                    if all_holders or claim.principal == principal
                ]
            }

    def stop(self, token: str, stream_id: str, generation: object) -> dict[str, object]:
        self._authorize(token, STOP)
        generation = _integer(generation, "generation", 1, 2**62)
        with self.lock:
            claim = self._visible(token, stream_id, STOP, "stream-claimed")
            if claim is None:
                return {"streamId": stream_id, "state": "EXPIRED"}
            if generation < int(claim.order["generation"]):  # type: ignore[call-overload]
                raise CondellError("stale-generation", "generation is lower than the current one")
            self._release(claim)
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
