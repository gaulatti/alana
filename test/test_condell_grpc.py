"""condell.v1.StreamControl servicer with a fake gRPC context and a fake Authorizer.

Nothing opens a socket: the servicer methods are called in process, the launcher,
clock and audit sink are fakes, and build_server gets a mocked server factory.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

import grpc
from google.rpc import error_details_pb2, status_pb2

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import condell_auth  # noqa: E402
import condell_grpc  # noqa: E402
import condell_render  # noqa: E402
from condell_proto import control_pb2  # noqa: E402

VECTORS = condell_auth.load_vectors(ROOT / "test" / "fixtures" / "vectors" / "pat.json")
CTRL, OTHER, OP, OBS = "fixture-pat-controller", "fixture-pat-other", "fixture-pat-operator", "fixture-pat-publish"
KEY_A, KEY_B = "pat-narrowed-publish-croccante-KEY", "pat-narrowed-publish-copacabana-KEY"


class Aborted(Exception):
    """What a real ServicerContext.abort_with_status raises to end the RPC."""


class FakeContext:
    def __init__(self, token=None, metadata=None):
        if metadata is None:
            metadata = (("authorization", f"Bearer {token}"),) if token is not None else ()
        self.metadata = metadata
        self.status = None

    def invocation_metadata(self):
        return self.metadata

    def abort_with_status(self, status):
        self.status = status
        raise Aborted(status)


def error_info(status):
    """(code, ErrorInfo reason or None, domain or None) of an aborted status."""
    details = dict(status.trailing_metadata)["grpc-status-details-bin"]
    decoded = status_pb2.Status.FromString(details)
    if not decoded.details:
        return status.code, None, None
    info = error_details_pb2.ErrorInfo()
    decoded.details[0].Unpack(info)
    return status.code, info.reason, info.domain


class FakeHandle:
    def __init__(self, env):
        self.env = dict(env)
        self.stopped = False
        self.states = {}

    def stop(self):
        self.stopped = True

    def ready(self):
        return True

    def targets(self):
        return self.states


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def target(target_id, url, key=None, key_ref=None):
    message = control_pb2.Target(id=target_id, url=url)
    if key is not None:
        message.key = key
    if key_ref is not None:
        message.key_ref.provider = key_ref
    return message


def proto_order(stream_id="s1", generation=1, lease=60, outputs=None, role=control_pb2.RENDER, source="web",
                url="http://page.test/a", **profile):
    order = control_pb2.Order(stream_id=stream_id, role=role, generation=generation, lease_seconds=lease)
    spec = {"width": 1280, "height": 720, "fps": 25, "video_kbps": 3000, "audio_kbps": 96}
    spec.update(profile)
    order.render.CopyFrom(control_pb2.RenderSpec(**spec))
    if source == "web":
        order.render.web.url = url
    elif source == "radio_automation":
        order.render.radio_automation.ref = "automation-1"
    if outputs is None:
        outputs = [target("croccante", "rtmp://croccante.test/live", KEY_A),
                   target("copacabana", "rtmps://copacabana.test/live", KEY_B)]
    order.outputs.extend(outputs)
    return order


class ServicerCase(unittest.TestCase):
    keys_over_tls = True

    def setUp(self):
        self.clock = Clock()
        self.authorizer = condell_auth.FakeAuthorizer(VECTORS["fixtures"])
        self.handles = []
        self.audits = []
        self.blocked = False

        def launch(env):
            handle = FakeHandle(env)
            self.handles.append(handle)
            return handle

        self.engine = condell_render.RenderEngine(
            self.authorizer, launch, self.clock, lambda: 1_800_000_000.0,
            blocked=lambda: self.blocked, audit=lambda *line: self.audits.append(line),
        )
        self.servicer = condell_grpc.StreamControlServicer(self.engine, self.keys_over_tls, "1.2.3")

    def apply(self, token, order=None):
        return self.servicer.Apply(control_pb2.ApplyRequest(order=order or proto_order()), FakeContext(token))

    def get(self, token, stream_id="s1"):
        return self.servicer.Get(control_pb2.GetRequest(stream_id=stream_id), FakeContext(token))

    def list(self, token, all_holders=False):
        return self.servicer.List(control_pb2.ListRequest(all_holders=all_holders), FakeContext(token))

    def stop(self, token, stream_id="s1", generation=1):
        return self.servicer.Stop(control_pb2.StopRequest(stream_id=stream_id, generation=generation),
                                  FakeContext(token))

    def refused(self, call, *args):
        """(code, ErrorInfo reason, domain) of a refused call."""
        with self.assertRaises(Aborted) as caught:
            call(*args)
        return error_info(caught.exception.args[0])


class ServicerTests(ServicerCase):
    def test_capabilities_need_no_token(self):
        caps = self.servicer.Capabilities(control_pb2.CapabilitiesRequest(), FakeContext())
        self.assertEqual(caps.contract, "condell/v1")
        self.assertEqual(list(caps.roles), [control_pb2.RENDER])
        self.assertEqual((caps.max_streams, caps.service_name, caps.service_version), (1, "alana", "1.2.3"))
        self.assertEqual((list(caps.output_schemes), caps.ingest_rtmp_url), (["rtmp", "rtmps"], ""))
        self.assertEqual(self.authorizer.calls, [])

    def test_apply_maps_the_order_to_the_startup_environment(self):
        status = self.apply(CTRL, proto_order(width=640, height=360, fps=50, video_kbps=2500, audio_kbps=128))
        env = self.handles[0].env
        self.assertEqual(env["CHANNEL_BROWSER_URL"], "http://page.test/a")
        self.assertEqual((env["RESOLUTION"], env["WINDOW_SIZE"], env["FPS"]), ("640x360", "640x360", "50"))
        self.assertEqual((env["VIDEO_BITRATE"], env["VIDEO_MAXRATE"], env["VIDEO_BUFSIZE"]), ("2500k", "2500k", "5000k"))
        self.assertEqual(env["AUDIO_BITRATE"], "128k")
        self.assertEqual(env["RTMP_OUTPUTS"],
                         f"rtmp://croccante.test/live/{KEY_A},rtmps://copacabana.test/live/{KEY_B}")
        self.assertEqual((status.stream_id, status.generation, status.state), ("s1", 1, control_pb2.ACCEPTED))
        self.assertEqual(status.holder_principal_id, "principal-controller")
        self.assertEqual(status.lease_expires_at, "2027-01-15T08:01:00Z")
        self.assertEqual([o.id for o in status.outputs], ["croccante", "copacabana"])
        self.assertNotIn(KEY_A.encode(), status.SerializeToString())

    def test_one_failing_target_leaves_the_others_running_and_hides_the_key(self):
        self.apply(CTRL)
        self.handles[0].states = {1: {"running": False, "progressing": False, "code": 1},
                                  2: {"running": True, "progressing": True, "code": None}}
        status = self.get(CTRL)
        by_id = {o.id: o for o in status.outputs}
        self.assertEqual((by_id["croccante"].state, by_id["croccante"].last_error), (control_pb2.FAILED, "exited code=1"))
        self.assertEqual((by_id["copacabana"].state, by_id["copacabana"].last_error), (control_pb2.LIVE, ""))
        self.assertEqual(status.state, control_pb2.LIVE)
        self.assertFalse(self.handles[0].stopped)
        wire = status.SerializeToString() + self.list(CTRL).SerializeToString()
        self.assertNotIn(KEY_A.encode(), wire)
        self.assertNotIn(KEY_B.encode(), wire)

    def test_waiting_and_expired_states(self):
        self.apply(CTRL)
        self.handles[0].states = {1: {"running": True, "progressing": False, "code": None}}
        self.assertEqual(self.get(CTRL).state, control_pb2.WAITING_FOR_SIGNAL)
        stopped = self.stop(CTRL)
        self.assertEqual((stopped.state, stopped.generation), (control_pb2.EXPIRED, 1))
        absent = self.stop(CTRL)
        self.assertEqual((absent.stream_id, absent.state, absent.generation), ("s1", control_pb2.EXPIRED, 0))

    def test_get_unknown_stream_is_not_found(self):
        self.assertEqual(self.refused(self.get, CTRL, "absent"), (grpc.StatusCode.NOT_FOUND, None, None))

    def test_list_scope(self):
        self.apply(CTRL)
        self.assertEqual([s.stream_id for s in self.list(CTRL).streams], ["s1"])
        self.assertEqual(list(self.list(OTHER).streams), [])
        self.assertEqual(len(self.list(OP, True).streams), 1)

    def test_second_live_order_gets_capacity(self):
        self.apply(CTRL)
        self.assertEqual(self.refused(self.apply, OTHER, proto_order("s2")),
                         (grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity", "condell"))

    def test_higher_generation_from_the_holder_replaces_the_render(self):
        self.apply(CTRL, proto_order(generation=1))
        status = self.apply(CTRL, proto_order(generation=2, fps=30))
        self.assertTrue(self.handles[0].stopped)
        self.assertEqual((len(self.handles), self.handles[1].env["FPS"], status.generation), (2, "30", 2))

    def test_orders_other_than_a_web_render_are_invalid(self):
        deliver = proto_order()
        deliver.deliver.hls = True
        cases = [
            proto_order(role=control_pb2.DISTRIBUTE),
            deliver,
            proto_order(source="radio_automation"),
            proto_order(source=None),
            proto_order(outputs=[target("a", "rtmp://h/l", key_ref="aws-secretsmanager")]),
            proto_order(outputs=[target("a", "rtmp://h/l")]),
            proto_order(outputs=[]),
            proto_order(generation=0),
            proto_order(stream_id="-bad"),
        ]
        for order in cases:
            with self.subTest(str(order)[:80]):
                self.assertEqual(self.refused(self.apply, CTRL, order), (grpc.StatusCode.INVALID_ARGUMENT, None, None))
        self.assertEqual(self.handles, [])


class PlaintextListenerTests(ServicerCase):
    keys_over_tls = False

    def test_a_target_key_is_refused_without_tls(self):
        self.assertEqual(self.refused(self.apply, CTRL), (grpc.StatusCode.INVALID_ARGUMENT, None, None))
        self.assertEqual(self.refused(self.apply, ""), (grpc.StatusCode.UNAUTHENTICATED, None, None))
        self.assertEqual(self.handles, [])


class MappingTests(unittest.TestCase):
    def test_every_engine_reason_maps_to_the_pinned_table(self):
        expected = {
            "unauthenticated": (grpc.StatusCode.UNAUTHENTICATED, None),
            "permission-denied": (grpc.StatusCode.PERMISSION_DENIED, None),
            "stream-claimed": (grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed"),
            "stale-generation": (grpc.StatusCode.FAILED_PRECONDITION, "stale-generation"),
            "generation-conflict": (grpc.StatusCode.FAILED_PRECONDITION, "generation-conflict"),
            "capacity": (grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity"),
            "invalid-argument": (grpc.StatusCode.INVALID_ARGUMENT, None),
            "authorizer-unavailable": (grpc.StatusCode.UNAVAILABLE, "authorizer-unavailable"),
            "not-found": (grpc.StatusCode.NOT_FOUND, None),
        }
        self.assertEqual(set(expected), set(condell_grpc.ERRORS))
        self.assertLessEqual(set(condell_render.HTTP_STATUS), set(condell_grpc.ERRORS))
        for reason, (code, pinned) in expected.items():
            with self.subTest(reason):
                status = condell_grpc.error_status(reason, f"msg {reason}")
                self.assertEqual(status.details, f"msg {reason}")
                got_code, got_reason, domain = error_info(status)
                self.assertEqual((got_code, got_reason), (code, pinned))
                self.assertEqual(domain, "condell" if pinned else None)

    def test_metadata_token(self):
        self.assertEqual(condell_grpc.metadata_token(FakeContext(metadata=None)), "")
        self.assertEqual(condell_grpc.metadata_token(mock.Mock(invocation_metadata=lambda: None)), "")
        self.assertEqual(condell_grpc.metadata_token(FakeContext(metadata=(("x-other", "y"),))), "")
        self.assertEqual(condell_grpc.metadata_token(FakeContext(metadata=(("Authorization", "Bearer t"),))), "t")
        self.assertEqual(condell_grpc.metadata_token(FakeContext(metadata=(("authorization", "Basic t"),))), "")

    def test_stub_path_is_added_once(self):
        import importlib

        import condell_proto

        before = sys.path.count(condell_proto.PROTO_GEN)
        importlib.reload(condell_proto)
        self.assertEqual(sys.path.count(condell_proto.PROTO_GEN), before)
        self.assertEqual(before, 1)

    def test_stubs_are_the_vendored_contract(self):
        names = {m.name for m in control_pb2.DESCRIPTOR.services_by_name["StreamControl"].methods}
        self.assertEqual(names, {"Capabilities", "Apply", "Get", "List", "Stop"})
        self.assertEqual(control_pb2.DESCRIPTOR.package, "condell.v1")
        self.assertEqual(condell_auth.authorization_pb2.DESCRIPTOR.package, "pompeii.authorization.v1")


class BuildServerTests(unittest.TestCase):
    def build(self, cert="", key=""):
        server = mock.Mock()
        factory = mock.Mock(return_value=server)
        credentials = mock.Mock()
        files = {"/cert.pem": b"CERT", "/key.pem": b"KEY"}
        servicer = condell_grpc.StreamControlServicer(mock.Mock(), keys_over_tls=bool(cert))
        with mock.patch.object(condell_grpc.control_pb2_grpc, "add_StreamControlServicer_to_server") as add:
            built = condell_grpc.build_server(servicer, "127.0.0.1:50051", cert, key, factory, credentials, files.__getitem__)
        self.assertIs(built, server)
        add.assert_called_once_with(servicer, server)
        server.start.assert_called_once_with()
        return server, credentials

    def test_plaintext_listener(self):
        server, credentials = self.build()
        server.add_insecure_port.assert_called_once_with("127.0.0.1:50051")
        server.add_secure_port.assert_not_called()
        credentials.assert_not_called()

    def test_tls_listener(self):
        server, credentials = self.build("/cert.pem", "/key.pem")
        credentials.assert_called_once_with([(b"KEY", b"CERT")])
        server.add_secure_port.assert_called_once_with("127.0.0.1:50051", credentials.return_value)
        server.add_insecure_port.assert_not_called()

    def test_default_certificate_reader(self):
        with mock.patch.object(condell_grpc.Path, "read_bytes", return_value=b"PEM") as read, \
                mock.patch.object(condell_grpc.control_pb2_grpc, "add_StreamControlServicer_to_server"):
            credentials = mock.Mock()
            condell_grpc.build_server(mock.Mock(), "a:1", "/c", "/k", mock.Mock(), credentials)
        credentials.assert_called_once_with([(b"PEM", b"PEM")])
        self.assertEqual(read.call_count, 2)


if __name__ == "__main__":
    unittest.main()
