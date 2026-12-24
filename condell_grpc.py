"""condell.v1 StreamControl over gRPC for the render role (alana#45-6).

The binding Alcántara and the public condell endpoint speak: it decodes the order (condell_wire,
vendored from Croccante), resolves key_ref targets through Secrets Manager, and hands a JSON-shaped
order to condell_render.RenderEngine, which owns holder, lease and fencing. Errors carry the gRPC
code and, in grpc-status-details-bin, the contract's ErrorInfo reason, as Croccante's do.

grpc and boto3 are imported only where used, so the control server starts without them.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable, Iterable, Mapping

import condell_auth
import condell_wire as wire
from condell_render import CondellError, RenderEngine

DEFAULT_BIND = "0.0.0.0:50051"
DEFAULT_AUTHORIZER = "api.pompeii.gaulatti.com:443"
KEY_PROVIDER = "aws-secretsmanager"
KEY_CACHE_SECONDS = 300.0

# condell#1 error table: reason -> gRPC status code name.
GRPC_CODES = {
    "invalid-argument": "INVALID_ARGUMENT",
    "unauthenticated": "UNAUTHENTICATED",
    "permission-denied": "PERMISSION_DENIED",
    "stream-claimed": "FAILED_PRECONDITION",
    "stale-generation": "FAILED_PRECONDITION",
    "generation-conflict": "FAILED_PRECONDITION",
    "capacity": "RESOURCE_EXHAUSTED",
    "authorizer-unavailable": "UNAVAILABLE",
    "not-found": "NOT_FOUND",
}
STATUS_NUMBERS = {
    "INVALID_ARGUMENT": 3,
    "NOT_FOUND": 5,
    "PERMISSION_DENIED": 7,
    "RESOURCE_EXHAUSTED": 8,
    "FAILED_PRECONDITION": 9,
    "UNAVAILABLE": 14,
    "UNAUTHENTICATED": 16,
}
# Only these reasons travel in ErrorInfo; the others are plain status codes.
CONTRACT_REASONS = frozenset(
    {"stream-claimed", "stale-generation", "generation-conflict", "capacity", "authorizer-unavailable"}
)
STATES = {
    "ACCEPTED": wire.ACCEPTED,
    "WAITING_FOR_SIGNAL": wire.WAITING_FOR_SIGNAL,
    "LIVE": wire.LIVE,
    "STANDBY": wire.STANDBY,
    "FAILED": wire.FAILED,
    "EXPIRED": wire.EXPIRED,
}


class PompeiiDecisions:
    """condell_auth's Authorizer port over Pompeii's Authorize (pompeii_client, vendored from Croccante)."""

    def __init__(self, client: object):
        self.client = client

    def authorize(self, token: str, permission: str) -> condell_auth.Decision:
        from pompeii_client import PompeiiUnavailable

        try:
            result = self.client.authorize(token, permission)  # type: ignore[attr-defined]
        except PompeiiUnavailable:
            raise condell_auth.AuthorizerUnavailable("authorizer-unavailable") from None
        return condell_auth.Decision(result.authenticated, result.allowed, result.reason, result.principal_id)


def authorizer_from_environment(environ: Mapping[str, str] | None = None) -> object:
    """Pompeii's Authorize at CONDELL_AUTHORIZER_URL (host:port; :443 is TLS)."""
    from pompeii_client import PompeiiAuthorizer

    source = os.environ if environ is None else environ
    endpoint = source.get("CONDELL_AUTHORIZER_URL", "").strip() or DEFAULT_AUTHORIZER
    for prefix in ("https://", "http://"):
        if endpoint.startswith(prefix):
            endpoint = endpoint[len(prefix):]
            if prefix == "https://" and ":" not in endpoint:
                endpoint += ":443"
    timeout_ms = float(source.get("POMPEII_AUTHORIZATION_TIMEOUT_MS", "2000"))
    return PompeiiDecisions(PompeiiAuthorizer(endpoint.rstrip("/"), timeout_ms / 1000.0))


class SecretsManagerKeys:
    """Resolve a key_ref (AWS Secrets Manager, AWSCURRENT) to its value, cached for five minutes. Never logged."""

    def __init__(self, client_factory: Callable[[], object] | None = None, clock: Callable[[], float] = time.monotonic):
        self.client_factory = client_factory or _boto3_client
        self.clock = clock
        self.client: object | None = None
        self.cache: dict[tuple[str, str], tuple[float, str]] = {}
        self.lock = threading.Lock()

    def __call__(self, ref: wire.SecretRef) -> str:
        if ref.provider != KEY_PROVIDER or not ref.secret_id:
            raise CondellError("invalid-argument", f"key_ref needs provider {KEY_PROVIDER} and a secret_id")
        cache_key = (ref.secret_id, ref.field)
        with self.lock:
            hit = self.cache.get(cache_key)
            if hit is not None and self.clock() - hit[0] < KEY_CACHE_SECONDS:
                return hit[1]
            if self.client is None:
                self.client = self.client_factory()
            try:
                raw = self.client.get_secret_value(SecretId=ref.secret_id)["SecretString"]  # type: ignore[attr-defined]
                value = json.loads(raw)[ref.field] if ref.field else raw
            except Exception:  # noqa: BLE001 - the value and the AWS error text never leave this method
                raise CondellError("invalid-argument", "a key_ref could not be resolved") from None
            if not isinstance(value, str) or not value.strip():
                raise CondellError("invalid-argument", "a key_ref could not be resolved")
            self.cache[cache_key] = (self.clock(), value.strip())
            return value.strip()


def _boto3_client() -> object:
    import boto3

    return boto3.client("secretsmanager", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def decode_render_order(data: bytes, resolve_key: Callable[[wire.SecretRef], str]) -> tuple[str, dict[str, object]]:
    """The stream id and the engine's JSON-shaped order from an ApplyRequest."""
    order = wire.decode_apply_request(data)
    if order.role != wire.RENDER or order.spec != "render":
        raise CondellError("invalid-argument", "this runtime serves the render role only")
    order_fields = wire._messages(wire.parse(data), 1)[-1]
    spec = wire._messages(order_fields, 12)[-1]
    web = wire._messages(spec, 1)
    source: dict[str, object] = {"kind": "web", "url": wire._text(web[-1], 1)} if web else {"kind": "radio"}
    outputs = []
    for target in order.outputs:
        key = target.key if target.key_ref is None else resolve_key(target.key_ref)
        outputs.append({"id": target.id, "url": target.url, "key": key})
    body = {
        "generation": order.generation,
        "leaseSeconds": order.lease_seconds,
        "render": {
            "source": source,
            "width": wire._int(spec, 3),
            "height": wire._int(spec, 4),
            "fps": wire._int(spec, 5),
            "videoKbps": wire._int(spec, 6),
            "audioKbps": wire._int(spec, 7),
        },
        "outputs": outputs,
    }
    return order.stream_id, body


def stream_status(status: Mapping[str, object]) -> wire.StreamStatus:
    outputs = tuple(
        wire.TargetStatus(str(o["id"]), STATES.get(str(o["state"]), wire.STATE_UNSPECIFIED), str(o.get("lastError", "")))
        for o in status.get("outputs", ())  # type: ignore[union-attr]
    )
    return wire.StreamStatus(
        stream_id=str(status["streamId"]),
        generation=int(status.get("generation", 0)),  # type: ignore[call-overload]
        state=STATES.get(str(status["state"]), wire.STATE_UNSPECIFIED),
        holder_principal_id=str(status.get("holderPrincipalId", "")),
        lease_expires_at=str(status.get("leaseExpiresAt", "")),
        outputs=outputs,
    )


def bearer_token(metadata: Iterable[tuple[str, object]]) -> str:
    for name, value in metadata:
        if name.lower() == "authorization" and isinstance(value, str):
            return condell_auth.bearer_token(value)
    return ""


class StreamControlService:
    """The five StreamControl methods as raw-bytes handlers over a RenderEngine."""

    def __init__(self, engine: RenderEngine, resolve_key: Callable[[wire.SecretRef], str], version: str = "development"):
        self.engine = engine
        self.resolve_key = resolve_key
        self.version = version
        self.status_code: Callable[[str], object] = lambda name: name

    def method_handlers(self) -> dict[str, Callable[[bytes, object], bytes]]:
        return {
            "Capabilities": self.capabilities,
            "Apply": self.apply,
            "Get": self.get,
            "List": self.list,
            "Stop": self.stop,
        }

    def capabilities(self, request: bytes, context: object) -> bytes:
        caps = self.engine.capabilities()
        return wire.encode_capabilities(
            wire.Capabilities(
                contract=str(caps["contract"]),
                roles=(wire.RENDER,),
                service_name=str(caps["serviceName"]),
                service_version=self.version,
                max_streams=int(caps["maxStreams"]),  # type: ignore[call-overload]
                ingest_rtmp_url="",
                output_schemes=tuple(caps["outputSchemes"]),  # type: ignore[arg-type]
            )
        )

    def apply(self, request: bytes, context: object) -> bytes:
        def action(token: str) -> bytes:
            # Authorize before touching any key_ref: an unauthorized caller never makes Alana read a secret.
            self.engine._authorize(token, "condell:stream:apply")
            stream_id, body = decode_render_order(request, self.resolve_key)
            return wire.encode_stream_status(stream_status(self.engine.apply(token, stream_id, body)))

        return self._run(context, action)

    def get(self, request: bytes, context: object) -> bytes:
        def action(token: str) -> bytes:
            status = self.engine.get(token, wire.decode_get_request(request))
            if status is None:
                raise CondellError("not-found", "stream not found")
            return wire.encode_stream_status(stream_status(status))

        return self._run(context, action)

    def list(self, request: bytes, context: object) -> bytes:
        def action(token: str) -> bytes:
            listed = self.engine.list(token, wire.decode_list_request(request))
            return wire.encode_list_response([stream_status(s) for s in listed["streams"]])  # type: ignore[union-attr]

        return self._run(context, action)

    def stop(self, request: bytes, context: object) -> bytes:
        def action(token: str) -> bytes:
            stream_id, generation = wire.decode_stop_request(request)
            return wire.encode_stream_status(stream_status(self.engine.stop(token, stream_id, generation)))

        return self._run(context, action)

    def _run(self, context: object, action: Callable[[str], bytes]) -> bytes:
        token = bearer_token(context.invocation_metadata())  # type: ignore[attr-defined]
        try:
            return action(token)
        except wire.WireError:
            reason, message = "invalid-argument", "malformed request"
        except CondellError as error:
            reason, message = error.reason, error.message
        code = GRPC_CODES.get(reason, "INVALID_ARGUMENT")
        details = wire.encode_status_details(
            STATUS_NUMBERS[code], message, reason if reason in CONTRACT_REASONS else ""
        )
        context.set_trailing_metadata((("grpc-status-details-bin", details),))  # type: ignore[attr-defined]
        context.abort(self.status_code(code), message)  # type: ignore[attr-defined]
        raise AssertionError("context.abort returned")  # grpc's abort always raises


def serve(service: StreamControlService, bind: str = DEFAULT_BIND, *, grpc_module: object | None = None, max_workers: int = 8):
    """Serve StreamControl on ``bind``. grpc is imported only here."""
    if grpc_module is None:
        import grpc as grpc_module
    from concurrent import futures

    grpc = grpc_module
    service.status_code = lambda name: getattr(grpc.StatusCode, name)  # type: ignore[attr-defined]
    handlers = {
        name: grpc.unary_unary_rpc_method_handler(method)  # type: ignore[attr-defined]
        for name, method in service.method_handlers().items()
    }
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=max_workers))  # type: ignore[attr-defined]
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(wire.SERVICE, handlers),))  # type: ignore[attr-defined]
    if not server.add_insecure_port(bind):
        raise OSError(f"cannot bind condell StreamControl on {bind}")
    server.start()
    return server
