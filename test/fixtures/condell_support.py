"""Shared fakes for the condell unit tests: a fake gRPC context, launcher, clock and Authorizer.

Not a test module (no test_ prefix), so discovery skips it. Nothing here opens a socket,
starts a process or reads a file except the vendored vectors."""

import sys
from pathlib import Path

import grpc
from google.rpc import error_details_pb2, status_pb2

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import condell_auth  # noqa: E402
import condell_grpc  # noqa: E402  (puts proto_gen/ on sys.path)
import condell_render  # noqa: E402
from condell.v1 import control_pb2  # noqa: E402

VECTORS = condell_auth.load_vectors(ROOT / "test" / "fixtures" / "vectors" / "pat.json")
CTRL, OTHER, OP, OBS = "fixture-pat-controller", "fixture-pat-other", "fixture-pat-operator", "fixture-pat-publish"
KEY_A, KEY_B = "pat-secret-croccante-KEY", "pat-secret-copacabana-KEY"


class FakeAbort(Exception):
    """Raised by the fake context where grpc would end the RPC."""


class FakeContext:
    def __init__(self, token: str = ""):
        self.metadata = (("authorization", f"Bearer {token}"),) if token else ()
        self.status = None
        self.code = None

    def invocation_metadata(self):
        return self.metadata

    def abort_with_status(self, status):
        self.status = status
        self.code = status.code
        raise FakeAbort(status.code)

    def abort(self, code, details):
        self.code = code
        raise FakeAbort(code)

    def reason(self) -> str:
        """The ErrorInfo.reason the RPC ended with, or '' when none was attached."""
        if self.status is None:
            return ""
        for name, value in self.status.trailing_metadata or ():
            if name == "grpc-status-details-bin":
                parsed = status_pb2.Status()
                parsed.ParseFromString(value)
                for detail in parsed.details:
                    info = error_details_pb2.ErrorInfo()
                    detail.Unpack(info)
                    return info.reason
        return ""


class Clock:
    def __init__(self, now: float = 100.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Handle:
    def __init__(self, env):
        self.env = dict(env)
        self.stopped = False
        self.states: dict[int, dict[str, object]] = {}

    def stop(self):
        self.stopped = True

    def ready(self):
        return True

    def targets(self):
        return self.states


class Launcher:
    def __init__(self):
        self.handles: list[Handle] = []

    def __call__(self, env):
        handle = Handle(env)
        self.handles.append(handle)
        return handle


def engine(clock=None, authorizer=None, launcher=None, allowed=None, audit=None):
    return condell_render.RenderEngine(
        authorizer or condell_auth.FakeAuthorizer(VECTORS["fixtures"]),
        launcher or Launcher(),
        clock or Clock(),
        allowed_output_hosts=allowed,
        audit=audit,
    )


def make_order(
    stream_id="s1",
    generation=1,
    lease=60,
    outputs=None,
    role=control_pb2.RENDER,
    url="http://page.test/a",
):
    """A valid render Order; the outputs default to two targets with raw keys."""
    order = control_pb2.Order(stream_id=stream_id, role=role, generation=generation, lease_seconds=lease)
    order.render.CopyFrom(
        control_pb2.RenderSpec(
            web=control_pb2.WebSource(url=url), width=1280, height=720, fps=25, video_kbps=3000, audio_kbps=96
        )
    )
    if outputs is None:
        order.outputs.add(id="croccante", url="rtmp://croccante.test/live", key=KEY_A)
        order.outputs.add(id="copacabana", url="rtmp://copacabana.test/live", key=KEY_B)
    else:
        for item in outputs:
            order.outputs.add(**item)
    return order
