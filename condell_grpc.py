"""Condell v1 gRPC binding: condell.v1.StreamControl served over RenderEngine.

This module holds only the gRPC edges: proto <-> engine conversion, status codes
with google.rpc.ErrorInfo reasons, the Authorize client, and server construction.
Every decision (authentication, holder, fencing, lease, output guard) is made by
condell_render.RenderEngine, which calls the injected Authorizer. The stubs come
from proto_gen/ (regenerated with grpc_tools.protoc, see requirements-condell.txt).
"""

from __future__ import annotations

import re
import sys
from concurrent import futures
from pathlib import Path
from typing import Callable, Mapping, Sequence

import grpc
from google.protobuf import any_pb2
from google.rpc import error_details_pb2, status_pb2
from grpc_status import rpc_status

sys.path.insert(0, str(Path(__file__).resolve().parent / "proto_gen"))

from condell.v1 import control_pb2, control_pb2_grpc  # noqa: E402
from pompeii.authorization.v1 import authorization_pb2, authorization_pb2_grpc  # noqa: E402

import condell_auth  # noqa: E402
import condell_render  # noqa: E402
from condell_render import CondellError, RenderEngine  # noqa: E402

DEFAULT_ADDRESS = "0.0.0.0:50051"
ERROR_DOMAIN = "condell.v1"
AUTHORIZE_TIMEOUT_SECONDS = 5.0

# Pinned error table (spec/condell-v1.md): reason -> gRPC code. Reasons listed as "—" carry none.
GRPC_CODES: dict[str, grpc.StatusCode] = {
    "unauthenticated": grpc.StatusCode.UNAUTHENTICATED,
    "permission-denied": grpc.StatusCode.PERMISSION_DENIED,
    "stream-claimed": grpc.StatusCode.FAILED_PRECONDITION,
    "stale-generation": grpc.StatusCode.FAILED_PRECONDITION,
    "generation-conflict": grpc.StatusCode.FAILED_PRECONDITION,
    "capacity": grpc.StatusCode.RESOURCE_EXHAUSTED,
    "invalid-argument": grpc.StatusCode.INVALID_ARGUMENT,
    "authorizer-unavailable": grpc.StatusCode.UNAVAILABLE,
}
REASONED = frozenset(
    {"stream-claimed", "stale-generation", "generation-conflict", "capacity", "authorizer-unavailable"}
)

STATES = {
    "ACCEPTED": control_pb2.ACCEPTED,
    "WAITING_FOR_SIGNAL": control_pb2.WAITING_FOR_SIGNAL,
    "LIVE": control_pb2.LIVE,
    "FAILED": control_pb2.FAILED,
    "EXPIRED": control_pb2.EXPIRED,
}
AUTHORIZATION_METADATA = "authorization"


def _state(name: object) -> int:
    return STATES.get(str(name), control_pb2.STATE_UNSPECIFIED)


def status_message(view: Mapping[str, object]) -> control_pb2.StreamStatus:
    """A StreamStatus from the engine's JSON-shaped view. Never carries a key."""
    status = control_pb2.StreamStatus(
        stream_id=str(view["streamId"]),
        generation=int(view.get("generation", 0)),  # type: ignore[call-overload]
        state=_state(view.get("state")),
        holder_principal_id=str(view.get("holderPrincipalId", "")),
        lease_expires_at=str(view.get("leaseExpiresAt", "")),
    )
    for output in view.get("outputs", []):  # type: ignore[attr-defined]
        status.outputs.add(
            id=str(output["id"]),
            state=_state(output["state"]),
            last_error=str(output["lastError"]),
        )
    return status


def order_body(order: control_pb2.Order) -> dict[str, object]:
    """The JSON-shaped body RenderEngine.apply validates, from a proto Order."""
    if order.role != control_pb2.RENDER:
        raise CondellError("invalid-argument", "only the render role is served")
    if order.WhichOneof("spec") != "render":
        raise CondellError("invalid-argument", "a render spec is required")
    if order.HasField("fallback"):
        raise CondellError("invalid-argument", "fallback is not supported by this runtime")
    render = order.render
    if render.WhichOneof("source") != "web":
        raise CondellError("invalid-argument", "only the web source is supported")
    outputs: list[dict[str, object]] = []
    for target in order.outputs:
        credential = target.WhichOneof("credential")
        item: dict[str, object] = {"id": target.id, "url": target.url, "key": ""}
        if credential == "key":
            item["key"] = target.key
        elif credential == "key_ref":
            item["keyRef"] = {
                "provider": target.key_ref.provider,
                "secretId": target.key_ref.secret_id,
                "field": target.key_ref.field,
            }
        outputs.append(item)
    return {
        "generation": order.generation,
        "leaseSeconds": order.lease_seconds,
        "render": {
            "source": {"kind": "web", "url": render.web.url},
            "width": render.width,
            "height": render.height,
            "fps": render.fps,
            "videoKbps": render.video_kbps,
            "audioKbps": render.audio_kbps,
        },
        "outputs": outputs,
    }


def bearer_from_context(context: grpc.ServicerContext) -> str:
    for name, value in context.invocation_metadata() or ():
        if str(name).lower() == AUTHORIZATION_METADATA:
            return condell_auth.bearer_token(str(value))
    return ""


def abort(context: grpc.ServicerContext, error: CondellError) -> None:
    """End the RPC with the pinned code, and ErrorInfo.reason where the table lists one."""
    details = []
    if error.reason in REASONED:
        packed = any_pb2.Any()
        packed.Pack(error_details_pb2.ErrorInfo(reason=error.reason, domain=ERROR_DOMAIN))
        details.append(packed)
    status = status_pb2.Status(
        code=GRPC_CODES[error.reason].value[0], message=error.message, details=details
    )
    context.abort_with_status(rpc_status.to_status(status))


class StreamControlServicer(control_pb2_grpc.StreamControlServicer):
    """The StreamControl RPCs. `tls` says whether the listener is TLS (keys need it)."""

    def __init__(
        self,
        engine: RenderEngine,
        *,
        tls: bool = False,
        audit: Callable[[Mapping[str, object]], None] | None = None,
    ):
        self.engine = engine
        self.tls = tls
        self.audit = audit

    def _call(self, method: str, context, stream_id: str, generation: int, action):
        try:
            result = action(bearer_from_context(context))
        except CondellError as error:
            self._record(method, stream_id, generation, error.reason)
            abort(context, error)  # raises: the RPC ends here
        self._record(method, stream_id, generation, "allowed")
        return result

    def _record(self, method: str, stream_id: str, generation: int, outcome: str) -> None:
        if self.audit is not None:
            self.audit({"event": "rpc", "method": method, "stream": stream_id,
                        "generation": generation, "outcome": outcome})

    def Capabilities(self, request, context):
        return control_pb2.Capabilities(
            contract=condell_render.CONTRACT,
            roles=[control_pb2.RENDER],
            service_name="alana",
            max_streams=1,
            output_schemes=list(condell_render.OUTPUT_SCHEMES),
        )

    def Apply(self, request, context):
        order = request.order

        def action(token: str):
            body = order_body(order)
            return status_message(self.engine.apply(token, order.stream_id, body, keys_over_tls=self.tls))

        return self._call("Apply", context, order.stream_id, order.generation, action)

    def Get(self, request, context):
        view = self._call(
            "Get", context, request.stream_id, 0,
            lambda token: self.engine.get(token, request.stream_id),
        )
        if view is None:
            context.abort(grpc.StatusCode.NOT_FOUND, "no such stream")
        return status_message(view)

    def List(self, request, context):
        result = self._call(
            "List", context, "", 0,
            lambda token: self.engine.list(token, request.all_holders),
        )
        return control_pb2.ListResponse(streams=[status_message(s) for s in result["streams"]])  # type: ignore[index]

    def Stop(self, request, context):
        view = self._call(
            "Stop", context, request.stream_id, request.generation,
            lambda token: self.engine.stop(token, request.stream_id, request.generation),
        )
        return status_message({"generation": request.generation, **view})


class GrpcAuthorizer:
    """Calls Authorize (AuthorizationService) on any compatible Authorizer.

    Any RPC failure, including a closed channel, is AuthorizerUnavailable: new actions fail closed.
    An empty token is refused locally, without a call.
    """

    def __init__(self, stub, timeout: float = AUTHORIZE_TIMEOUT_SECONDS):
        self.stub = stub
        self.timeout = timeout

    def authorize(self, token: str, permission: str) -> condell_auth.Decision:
        if not token:
            return condell_auth.Decision(False, False, "invalid-token")
        try:
            reply = self.stub.Authorize(
                authorization_pb2.AuthorizeRequest(bearer_token=token, permission=permission),
                timeout=self.timeout,
            )
        except grpc.RpcError:
            raise condell_auth.AuthorizerUnavailable("authorizer-unavailable") from None
        return condell_auth.Decision(
            bool(reply.authenticated), bool(reply.allowed), str(reply.reason), str(reply.principal_id)
        )


def authorizer_from_target(url: str) -> GrpcAuthorizer:
    """CONDELL_AUTHORIZER_URL: host:port, with https:// for TLS (http:// or none is plaintext)."""
    secure = url.startswith("https://")
    target = re.sub(r"^https?://", "", url).rstrip("/")
    channel = (
        grpc.secure_channel(target, grpc.ssl_channel_credentials())
        if secure
        else grpc.insecure_channel(target)
    )
    return GrpcAuthorizer(authorization_pb2_grpc.AuthorizationServiceStub(channel))


def authorizer_from_environ(environ: Mapping[str, str]) -> condell_auth.Authorizer:
    """No CONDELL_AUTHORIZER_URL means no Authorizer: every action fails closed."""
    url = environ.get("CONDELL_AUTHORIZER_URL", "").strip()
    if not url:
        return condell_auth.UnavailableAuthorizer()
    return authorizer_from_target(url)


def tls_from_environ(environ: Mapping[str, str]) -> tuple[bytes, bytes] | None:
    """(private key, certificate chain) from CONDELL_GRPC_TLS_KEY and CONDELL_GRPC_TLS_CERT."""
    certificate = environ.get("CONDELL_GRPC_TLS_CERT", "").strip()
    key = environ.get("CONDELL_GRPC_TLS_KEY", "").strip()
    if not certificate and not key:
        return None
    if not certificate or not key:
        raise ValueError("CONDELL_GRPC_TLS_CERT and CONDELL_GRPC_TLS_KEY are both required")
    return Path(key).read_bytes(), Path(certificate).read_bytes()


def build_server(
    engine: RenderEngine,
    address: str,
    *,
    tls: tuple[bytes, bytes] | None = None,
    audit: Callable[[Mapping[str, object]], None] | None = None,
    server_factory: Callable[..., grpc.Server] = grpc.server,
) -> grpc.Server:
    server = server_factory(futures.ThreadPoolExecutor(max_workers=8))
    control_pb2_grpc.add_StreamControlServicer_to_server(
        StreamControlServicer(engine, tls=tls is not None, audit=audit), server
    )
    if tls is None:
        port = server.add_insecure_port(address)
    else:
        port = server.add_secure_port(address, grpc.ssl_server_credentials([tls]))
    if not port:
        raise RuntimeError("the condell gRPC address cannot be bound")
    return server


def serve(
    engine: RenderEngine,
    environ: Mapping[str, str],
    *,
    audit: Callable[[Mapping[str, object]], None] | None = None,
    build: Callable[..., grpc.Server] = build_server,
) -> grpc.Server:
    """Start the StreamControl listener from CONDELL_GRPC_ADDRESS (default 0.0.0.0:50051)."""
    address = environ.get("CONDELL_GRPC_ADDRESS", "").strip() or DEFAULT_ADDRESS
    server = build(engine, address, tls=tls_from_environ(environ), audit=audit)
    server.start()
    return server
