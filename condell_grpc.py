"""condell.v1.StreamControl over gRPC for the render role (gaulatti/condell#1).

The servicer translates protobuf orders into the RenderEngine's normalized form
and maps engine refusals onto the pinned error table: a gRPC code plus a
google.rpc.ErrorInfo detail (domain "condell") carrying the stable reason.
The gRPC server factory and the certificate reader are injected.
"""

from __future__ import annotations

from concurrent import futures
from pathlib import Path
from typing import Callable, Mapping

import grpc
from google.protobuf import any_pb2
from google.rpc import code_pb2, error_details_pb2, status_pb2
from grpc_status import rpc_status

import condell_auth
import condell_render
from condell_proto import control_pb2, control_pb2_grpc

ERROR_DOMAIN = "condell"
# The pinned error table: engine reason -> (status code, ErrorInfo reason or "" for "—").
ERRORS: Mapping[str, tuple[int, str]] = {
    "unauthenticated": (code_pb2.UNAUTHENTICATED, ""),
    "permission-denied": (code_pb2.PERMISSION_DENIED, ""),
    "stream-claimed": (code_pb2.FAILED_PRECONDITION, "stream-claimed"),
    "stale-generation": (code_pb2.FAILED_PRECONDITION, "stale-generation"),
    "generation-conflict": (code_pb2.FAILED_PRECONDITION, "generation-conflict"),
    "capacity": (code_pb2.RESOURCE_EXHAUSTED, "capacity"),
    "invalid-argument": (code_pb2.INVALID_ARGUMENT, ""),
    "authorizer-unavailable": (code_pb2.UNAVAILABLE, "authorizer-unavailable"),
    "not-found": (code_pb2.NOT_FOUND, ""),
}
STATES = {
    "ACCEPTED": control_pb2.ACCEPTED,
    "WAITING_FOR_SIGNAL": control_pb2.WAITING_FOR_SIGNAL,
    "LIVE": control_pb2.LIVE,
    "FAILED": control_pb2.FAILED,
    "EXPIRED": control_pb2.EXPIRED,
}


def error_status(reason: str, message: str) -> grpc.Status:
    """The rich status for one engine reason: code, message and ErrorInfo when pinned."""
    code, pinned = ERRORS[reason]
    status = status_pb2.Status(code=code, message=message)
    if pinned:
        detail = any_pb2.Any()
        detail.Pack(error_details_pb2.ErrorInfo(reason=pinned, domain=ERROR_DOMAIN))
        status.details.append(detail)
    return rpc_status.to_status(status)


def metadata_token(context: grpc.ServicerContext) -> str:
    """The token of the ``authorization: Bearer <token>`` metadata entry, or ''."""
    for name, value in context.invocation_metadata() or ():
        if name.lower() == "authorization":
            return condell_auth.bearer_token(str(value))
    return ""


def order_body(order: control_pb2.Order) -> dict[str, object]:
    """A protobuf Order in the engine's form.

    Nothing is refused here: the engine authorizes first (rule 1) and then refuses
    anything but a web render (no render spec, or another source kind) as INVALID_ARGUMENT.
    """
    render = order.render
    source = render.WhichOneof("source")
    outputs: list[dict[str, object]] = []
    for target in order.outputs:
        item: dict[str, object] = {"id": target.id, "url": target.url}
        credential = target.WhichOneof("credential")
        if credential == "key":
            item["key"] = target.key
        elif credential == "key_ref":
            item["keyRef"] = {"provider": target.key_ref.provider}
        outputs.append(item)
    is_render = order.role == control_pb2.RENDER and order.WhichOneof("spec") == "render"
    return {
        "generation": order.generation,
        "leaseSeconds": order.lease_seconds,
        "render": None if not is_render else {
            "source": {"kind": "web" if source == "web" else str(source or ""), "url": render.web.url},
            "width": render.width,
            "height": render.height,
            "fps": render.fps,
            "videoKbps": render.video_kbps,
            "audioKbps": render.audio_kbps,
        },
        "outputs": outputs,
    }


def stream_status(status: Mapping[str, object]) -> control_pb2.StreamStatus:
    message = control_pb2.StreamStatus(
        stream_id=str(status["streamId"]),
        generation=int(status.get("generation") or 0),  # type: ignore[call-overload]
        state=STATES[str(status["state"])],
        holder_principal_id=str(status.get("holderPrincipalId", "")),
        lease_expires_at=str(status.get("leaseExpiresAt", "")),
    )
    for target in status.get("outputs", ()):  # type: ignore[attr-defined]
        message.outputs.add(id=target["id"], state=STATES[target["state"]], last_error=target["lastError"])
    return message


class StreamControlServicer(control_pb2_grpc.StreamControlServicer):
    """The render role: one web-source render, held, leased and fenced by the engine."""

    def __init__(self, engine: condell_render.RenderEngine, keys_over_tls: bool, service_version: str = ""):
        self.engine = engine
        self.keys_over_tls = keys_over_tls
        self.service_version = service_version

    def _call(self, context: grpc.ServicerContext, action: Callable[[str], object]) -> object:
        try:
            return action(metadata_token(context))
        except condell_render.CondellError as error:
            # abort_with_status raises, so the RPC ends here with the mapped status.
            context.abort_with_status(error_status(error.reason, error.message))

    def Capabilities(self, request, context):  # noqa: N802
        capabilities = self.engine.capabilities()
        return control_pb2.Capabilities(
            contract=str(capabilities["contract"]),
            roles=[control_pb2.RENDER],
            service_name=str(capabilities["serviceName"]),
            service_version=self.service_version,
            max_streams=int(capabilities["maxStreams"]),  # type: ignore[call-overload]
            ingest_rtmp_url="",
            output_schemes=list(capabilities["outputSchemes"]),  # type: ignore[call-overload]
        )

    def Apply(self, request, context):  # noqa: N802
        def apply(token: str) -> control_pb2.StreamStatus:
            # The contract sends a Target.key only over TLS.
            body = order_body(request.order)
            return stream_status(
                self.engine.apply(token, request.order.stream_id, body, keys_allowed=self.keys_over_tls)
            )

        return self._call(context, apply)

    def Get(self, request, context):  # noqa: N802
        def get(token: str) -> control_pb2.StreamStatus:
            found = self.engine.get(token, request.stream_id)
            if found is None:
                raise condell_render.CondellError("not-found", "stream not found")
            return stream_status(found)

        return self._call(context, get)

    def List(self, request, context):  # noqa: N802
        def list_streams(token: str) -> control_pb2.ListResponse:
            listed = self.engine.list(token, request.all_holders)
            return control_pb2.ListResponse(streams=[stream_status(s) for s in listed["streams"]])  # type: ignore[attr-defined]

        return self._call(context, list_streams)

    def Stop(self, request, context):  # noqa: N802
        return self._call(
            context,
            lambda token: stream_status(self.engine.stop(token, request.stream_id, request.generation)),
        )


def build_server(
    servicer: StreamControlServicer,
    address: str,
    cert_file: str = "",
    key_file: str = "",
    server_factory: Callable[..., grpc.Server] = grpc.server,
    credentials: Callable[..., object] = grpc.ssl_server_credentials,
    read: Callable[[str], bytes] = lambda path: Path(path).read_bytes(),
) -> grpc.Server:
    """Start StreamControl at ``address``; TLS when both a certificate and a key are set."""
    server = server_factory(futures.ThreadPoolExecutor(max_workers=8))
    control_pb2_grpc.add_StreamControlServicer_to_server(servicer, server)
    if cert_file and key_file:
        server.add_secure_port(address, credentials([(read(key_file), read(cert_file))]))
    else:
        server.add_insecure_port(address)
    server.start()
    return server
