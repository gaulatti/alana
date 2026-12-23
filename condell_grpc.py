"""Condell v1 StreamControl over gRPC for the render role, served by condell_render.RenderEngine.

Every RPC authorizes first (rule 1), then validates and runs the engine. A refusal becomes
a gRPC status with the pinned code and, for the reasons the pinned error table lists, a
google.rpc.ErrorInfo reason. Every decision is audited (rule 7). Keys are never logged or returned.

The server is opt-in: CONDELL_GRPC_ADDRESS (host:port) starts it; unset, nothing binds.
A raw Target.key is accepted only over TLS (CONDELL_TLS_CERT_FILE and CONDELL_TLS_KEY_FILE).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Mapping

import grpc
from google.protobuf import any_pb2
from google.rpc import error_details_pb2, status_pb2
from grpc_status import rpc_status

import condell_auth
import condell_render
from condell_proto import control_pb2, control_pb2_grpc

DOMAIN = "condell.v1"
GRPC_CODES = {
    "unauthenticated": grpc.StatusCode.UNAUTHENTICATED,
    "permission-denied": grpc.StatusCode.PERMISSION_DENIED,
    "stream-claimed": grpc.StatusCode.FAILED_PRECONDITION,
    "stale-generation": grpc.StatusCode.FAILED_PRECONDITION,
    "generation-conflict": grpc.StatusCode.FAILED_PRECONDITION,
    "capacity": grpc.StatusCode.RESOURCE_EXHAUSTED,
    "invalid-argument": grpc.StatusCode.INVALID_ARGUMENT,
    "authorizer-unavailable": grpc.StatusCode.UNAVAILABLE,
}
# The reasons the pinned error table lists; the other codes carry no ErrorInfo.
PINNED_REASONS = frozenset(
    {"stream-claimed", "stale-generation", "generation-conflict", "capacity", "authorizer-unavailable"}
)


# The permission each RPC is authorized with (the pinned table in condell#1).
METHOD_PERMISSION = {
    "Apply": condell_render.APPLY,
    "Get": condell_render.READ,
    "List": condell_render.READ,
    "Stop": condell_render.STOP,
}


def status_for(error: condell_render.CondellError) -> grpc.Status:
    """The gRPC status of a refusal: the pinned code, and ErrorInfo.reason where the table gives one."""
    details = []
    if error.reason in PINNED_REASONS:
        packed = any_pb2.Any()
        packed.Pack(error_details_pb2.ErrorInfo(reason=error.reason, domain=DOMAIN))
        details.append(packed)
    status = status_pb2.Status(code=GRPC_CODES[error.reason].value[0], message=error.message, details=details)
    return rpc_status.to_status(status)


def order_from_proto(order: control_pb2.Order, secure: bool) -> dict[str, object]:
    """The engine's order from an Order message. It never raises: the engine validates after authorization.

    A non-render role or spec gives no render (refused as invalid); a radio source is refused by
    validation; a key is kept only over TLS, and a key_ref is refused by validation.
    """
    render = None
    if order.role == control_pb2.RENDER and order.WhichOneof("spec") == "render":
        spec = order.render
        source = spec.WhichOneof("source")
        render = {
            "source": {"kind": "web", "url": spec.web.url} if source == "web" else {"kind": source or "none"},
            "width": spec.width,
            "height": spec.height,
            "fps": spec.fps,
            "videoKbps": spec.video_kbps,
            "audioKbps": spec.audio_kbps,
        }
    outputs = []
    for target in order.outputs:
        item: dict[str, object] = {"id": target.id, "url": target.url}
        credential = target.WhichOneof("credential")
        if credential == "key" and secure:
            item["key"] = target.key
        elif credential:
            item["keyRef"] = credential
        outputs.append(item)
    return {"generation": order.generation, "leaseSeconds": order.lease_seconds, "render": render, "outputs": outputs}


def status_to_proto(status: Mapping[str, object]) -> control_pb2.StreamStatus:
    """A StreamStatus from the engine's status. The engine carries no key and no URL with one."""
    outputs = [
        control_pb2.TargetStatus(
            id=str(item["id"]),
            state=control_pb2.State.Value(str(item["state"])),
            last_error=str(item["lastError"]),
        )
        for item in status.get("outputs", [])  # type: ignore[union-attr]
    ]
    return control_pb2.StreamStatus(
        stream_id=str(status["streamId"]),
        generation=int(status.get("generation", 0)),  # type: ignore[call-overload]
        state=control_pb2.State.Value(str(status["state"])),
        holder_principal_id=str(status.get("holderPrincipalId", "")),
        lease_expires_at=str(status.get("leaseExpiresAt", "")),
        outputs=outputs,
    )


def token_from(context: object) -> str:
    """The bearer token of the ``authorization`` metadata, or '' when absent."""
    for key, value in context.invocation_metadata():  # type: ignore[attr-defined]
        if key.lower() == "authorization":
            return condell_auth.bearer_token(value)
    return ""


class StreamControlServicer(control_pb2_grpc.StreamControlServicer):
    """The StreamControl RPCs over one RenderEngine. ``secure`` says whether raw keys may be accepted."""

    def __init__(self, engine: condell_render.RenderEngine, *, service_version: str = "dev", secure: bool = False):
        self.engine = engine
        self.service_version = service_version
        self.secure = secure

    def Capabilities(self, request, context):  # noqa: N802 - gRPC method names
        caps = self.engine.capabilities()
        return control_pb2.Capabilities(
            contract=str(caps["contract"]),
            roles=[control_pb2.RENDER],
            service_name=str(caps["serviceName"]),
            service_version=self.service_version,
            max_streams=int(caps["maxStreams"]),  # type: ignore[call-overload]
            output_schemes=list(caps["outputSchemes"]),  # type: ignore[call-overload]
        )

    def Apply(self, request, context):  # noqa: N802
        order = request.order
        return self._run(
            "Apply",
            context,
            order.stream_id,
            order.generation,
            lambda token: status_to_proto(
                self.engine.apply(token, order.stream_id, order_from_proto(order, self.secure))
            ),
        )

    def Get(self, request, context):  # noqa: N802
        def call(token: str) -> control_pb2.StreamStatus:
            found = self.engine.get(token, request.stream_id)
            return status_to_proto(found or {"streamId": request.stream_id, "state": "EXPIRED"})

        return self._run("Get", context, request.stream_id, None, call)

    def List(self, request, context):  # noqa: N802
        def call(token: str) -> control_pb2.ListResponse:
            listing = self.engine.list(token, request.all_holders)
            return control_pb2.ListResponse(streams=[status_to_proto(item) for item in listing["streams"]])  # type: ignore[union-attr]

        return self._run("List", context, "", None, call)

    def Stop(self, request, context):  # noqa: N802
        return self._run(
            "Stop",
            context,
            request.stream_id,
            request.generation,
            lambda token: status_to_proto(self.engine.stop(token, request.stream_id, request.generation)),
        )

    def _run(self, method: str, context: object, stream_id: str, generation: object, call: Callable[[str], object]):
        permission = METHOD_PERMISSION[method]
        try:
            result = call(token_from(context))
        except condell_render.CondellError as error:
            condell_render.audit(method=method, permission=permission, outcome=error.reason,
                                 principal=error.principal, stream_id=stream_id, generation=generation)
            context.abort_with_status(status_for(error))  # type: ignore[attr-defined]
        condell_render.audit(method=method, permission=permission, outcome="allowed",
                             principal=getattr(result, "holder_principal_id", ""),
                             stream_id=stream_id, generation=generation)
        return result


def build_server(
    servicer: StreamControlServicer,
    address: str,
    credentials: object | None = None,
    *,
    server_factory: Callable[[object], object] = grpc.server,
    max_workers: int = 8,
) -> object:
    """A gRPC server with StreamControl on ``address``; TLS when credentials are given. Not started."""
    server = server_factory(ThreadPoolExecutor(max_workers=max_workers))  # type: ignore[call-arg]
    control_pb2_grpc.add_StreamControlServicer_to_server(servicer, server)  # type: ignore[arg-type]
    if credentials is None:
        server.add_insecure_port(address)  # type: ignore[attr-defined]
    else:
        server.add_secure_port(address, credentials)  # type: ignore[attr-defined]
    return server


def _read(path: str) -> bytes:
    return Path(path).read_bytes()


def tls_credentials(
    environ: Mapping[str, str],
    *,
    read: Callable[[str], bytes] = _read,
    ssl_server: Callable[[list], object] = grpc.ssl_server_credentials,
) -> object | None:
    """Server TLS from CONDELL_TLS_CERT_FILE and CONDELL_TLS_KEY_FILE; None when neither is set."""
    certificate = environ.get("CONDELL_TLS_CERT_FILE", "").strip()
    key = environ.get("CONDELL_TLS_KEY_FILE", "").strip()
    if not certificate and not key:
        return None
    if not (certificate and key):
        raise ValueError("CONDELL_TLS_CERT_FILE and CONDELL_TLS_KEY_FILE must be set together")
    return ssl_server([(read(key), read(certificate))])


def serve_from_environ(
    engine: condell_render.RenderEngine,
    environ: Mapping[str, str],
    *,
    build: Callable[..., object] = build_server,
    tls: Callable[[Mapping[str, str]], object | None] = tls_credentials,
) -> object | None:
    """Start the StreamControl server when CONDELL_GRPC_ADDRESS is set; None (nothing bound) otherwise."""
    address = environ.get("CONDELL_GRPC_ADDRESS", "").strip()
    if not address:
        return None
    credentials = tls(environ)
    servicer = StreamControlServicer(
        engine,
        service_version=environ.get("ALANA_BUILD_VERSION", "dev"),
        secure=credentials is not None,
    )
    server = build(servicer, address, credentials)
    server.start()  # type: ignore[attr-defined]
    return server


def stop_server(server: object | None) -> None:
    """Stop a server started by serve_from_environ; a None server is nothing to stop."""
    if server is not None:
        server.stop(grace=5)  # type: ignore[attr-defined]
