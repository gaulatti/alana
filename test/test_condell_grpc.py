"""condell_grpc: the StreamControl servicer with a fake context and a fake Authorizer.

The launcher, clock, Authorizer, server factory and TLS reader are all fakes: no port is
bound and no file is read. The vendored vectors are test/fixtures/vectors/pat.json."""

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
KEY = "grpc-secret-KEY"
KEY_B = "grpc-secret-second-KEY"


class FakeAbort(Exception):
    """Raised by FakeContext.abort_with_status, as grpc raises after an abort."""

    def __init__(self, status):
        super().__init__(status.details)
        self.status = status


class FakeContext:
    def __init__(self, token=None, extra=()):
        self.token = token
        self.extra = tuple(extra)

    def invocation_metadata(self):
        items = list(self.extra)
        if self.token is not None:
            items.append(("authorization", f"Bearer {self.token}"))
        return tuple(items)

    def abort_with_status(self, status):
        raise FakeAbort(status)


def reason_of(status):
    """The google.rpc.ErrorInfo reason carried in the trailing metadata of a status, or ''."""
    for key, value in status.trailing_metadata:
        if key == "grpc-status-details-bin":
            for detail in status_pb2.Status.FromString(value).details:
                info = error_details_pb2.ErrorInfo()
                if detail.Unpack(info):
                    return info.reason
    return ""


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
    now = 100.0

    def __call__(self):
        return self.now


def proto_order(stream_id="s1", generation=1, lease=60, outputs=None, **changes):
    """An ApplyRequest for a web render. ``changes`` may set width, role, or spec_kind."""
    order = control_pb2.Order(stream_id=stream_id, generation=generation, lease_seconds=lease,
                              role=changes.get("role", control_pb2.RENDER))
    spec_kind = changes.get("spec_kind", "render")
    if spec_kind == "render":
        if changes.get("source", "web") == "web":
            order.render.web.url = "http://page.test/a"
        elif changes.get("source") == "radio":
            order.render.radio_automation.ref = "radio-1"
        order.render.width = changes.get("width", 1280)
        order.render.height = 720
        order.render.fps = 25
        order.render.video_kbps = 3000
        order.render.audio_kbps = 96
    elif spec_kind == "deliver":
        order.deliver.kind = control_pb2.TV
    if outputs is None:
        outputs = [("sink", "rtmp://sink.test/live", KEY)]
    for target_id, url, key in outputs:
        target = order.outputs.add(id=target_id, url=url)
        if key is not None:
            target.key = key
    return control_pb2.ApplyRequest(order=order)


class ServicerCase(unittest.TestCase):
    secure = True

    def setUp(self):
        self.clock = Clock()
        self.authorizer = condell_auth.FakeAuthorizer(VECTORS["fixtures"])
        self.handles = []

        def launch(env):
            handle = FakeHandle(env)
            self.handles.append(handle)
            return handle

        self.engine = condell_render.RenderEngine(self.authorizer, launch, self.clock,
                                                  lambda: 1_800_000_000.0)
        self.servicer = condell_grpc.StreamControlServicer(self.engine, service_version="9.9",
                                                           secure=self.secure)

    def refused(self, call, *args):
        with self.assertRaises(FakeAbort) as caught:
            call(*args)
        return caught.exception.status


class CapabilityAndApplyTests(ServicerCase):
    def test_capabilities_need_no_token(self):
        caps = self.servicer.Capabilities(control_pb2.CapabilitiesRequest(), FakeContext())
        self.assertEqual(list(caps.roles), [control_pb2.RENDER])
        self.assertEqual((caps.contract, caps.max_streams, caps.service_version), ("condell/v1", 1, "9.9"))
        self.assertEqual(list(caps.output_schemes), ["rtmp", "rtmps"])

    def test_apply_maps_the_order_to_the_render_and_returns_its_status(self):
        status = self.servicer.Apply(proto_order(), FakeContext(CTRL))
        env = self.handles[0].env
        self.assertEqual((env["CHANNEL_BROWSER_URL"], env["RESOLUTION"]), ("http://page.test/a", "1280x720"))
        self.assertEqual(env["RTMP_OUTPUTS"], f"rtmp://sink.test/live/{KEY}")
        self.assertEqual((status.stream_id, status.generation), ("s1", 1))
        self.assertEqual(status.state, control_pb2.ACCEPTED)
        self.assertEqual(status.holder_principal_id, "principal-controller")
        self.assertEqual([o.id for o in status.outputs], ["sink"])
        self.assertNotIn(KEY.encode(), status.SerializeToString())

    def test_a_key_is_refused_without_tls_as_invalid_argument(self):
        plain = condell_grpc.StreamControlServicer(self.engine, secure=False)
        status = self.refused(plain.Apply, proto_order(), FakeContext(CTRL))
        self.assertEqual(status.code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(self.handles, [])

    def test_refusals_before_validation_carry_the_pinned_code(self):
        cases = [
            (FakeContext(), grpc.StatusCode.UNAUTHENTICATED, ""),
            (FakeContext(OBS), grpc.StatusCode.PERMISSION_DENIED, ""),
            (FakeContext("fixture-unknown"), grpc.StatusCode.UNAUTHENTICATED, ""),
        ]
        for context, code, reason in cases:
            with self.subTest(code=code.name):
                status = self.refused(self.servicer.Apply, proto_order(), context)
                self.assertEqual((status.code, reason_of(status)), (code, reason))

    def test_an_unreachable_authorizer_is_unavailable_with_its_reason(self):
        self.authorizer.unavailable = True
        status = self.refused(self.servicer.Apply, proto_order(), FakeContext(CTRL))
        self.assertEqual((status.code, reason_of(status)), (grpc.StatusCode.UNAVAILABLE, "authorizer-unavailable"))

    def test_an_invalid_order_is_refused_only_after_authorization(self):
        bad_orders = [
            proto_order(role=control_pb2.DELIVER),
            proto_order(spec_kind="deliver"),
            proto_order(source="radio"),
            proto_order(outputs=[]),
            proto_order(outputs=[("sink", "rtmp://sink.test/live", None)]),
        ]
        for request in bad_orders:
            with self.subTest():
                status = self.refused(self.servicer.Apply, request, FakeContext(CTRL))
                self.assertEqual(status.code, grpc.StatusCode.INVALID_ARGUMENT)
        # An unauthenticated caller learns nothing about the order: authorization comes first.
        status = self.refused(self.servicer.Apply, bad_orders[0], FakeContext())
        self.assertEqual(status.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self.handles, [])

    def test_a_key_ref_is_refused_as_invalid_argument(self):
        request = proto_order()
        target = request.order.outputs[0]
        target.key_ref.provider = "aws-secretsmanager"
        target.key_ref.secret_id = "id"
        target.key_ref.field = "key"
        status = self.refused(self.servicer.Apply, request, FakeContext(CTRL))
        self.assertEqual(status.code, grpc.StatusCode.INVALID_ARGUMENT)


class LifecycleReasonTests(ServicerCase):
    def test_capacity_stream_claimed_and_fencing_carry_their_reasons(self):
        self.servicer.Apply(proto_order("s1", 3), FakeContext(CTRL))
        cases = [
            (FakeContext(OTHER), proto_order("s2", 1), grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity"),
            (FakeContext(OTHER), proto_order("s1", 9), grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed"),
            (FakeContext(CTRL), proto_order("s1", 2), grpc.StatusCode.FAILED_PRECONDITION, "stale-generation"),
            (FakeContext(CTRL), proto_order("s1", 3, width=640), grpc.StatusCode.FAILED_PRECONDITION,
             "generation-conflict"),
        ]
        for context, request, code, reason in cases:
            with self.subTest(reason=reason):
                status = self.refused(self.servicer.Apply, request, context)
                self.assertEqual((status.code, reason_of(status)), (code, reason))

    def test_get_and_list_follow_the_holder(self):
        self.servicer.Apply(proto_order(), FakeContext(CTRL))
        found = self.servicer.Get(control_pb2.GetRequest(stream_id="s1"), FakeContext(CTRL))
        self.assertEqual(found.holder_principal_id, "principal-controller")
        missing = self.servicer.Get(control_pb2.GetRequest(stream_id="nope"), FakeContext(CTRL))
        self.assertEqual(missing.state, control_pb2.EXPIRED)
        self.assertEqual(self.refused(self.servicer.Get, control_pb2.GetRequest(stream_id="s1"),
                                      FakeContext(OBS)).code, grpc.StatusCode.PERMISSION_DENIED)
        mine = self.servicer.List(control_pb2.ListRequest(), FakeContext(CTRL))
        self.assertEqual([s.stream_id for s in mine.streams], ["s1"])
        self.assertEqual(list(self.servicer.List(control_pb2.ListRequest(), FakeContext(OTHER)).streams), [])
        status = self.refused(self.servicer.List, control_pb2.ListRequest(all_holders=True), FakeContext(CTRL))
        self.assertEqual(status.code, grpc.StatusCode.PERMISSION_DENIED)
        everyone = self.servicer.List(control_pb2.ListRequest(all_holders=True), FakeContext(OP))
        self.assertEqual([s.stream_id for s in everyone.streams], ["s1"])

    def test_stop_releases_the_render_and_is_idempotent(self):
        self.servicer.Apply(proto_order(generation=5), FakeContext(CTRL))
        stale = self.refused(self.servicer.Stop, control_pb2.StopRequest(stream_id="s1", generation=4),
                             FakeContext(CTRL))
        self.assertEqual(reason_of(stale), "stale-generation")
        other = self.refused(self.servicer.Stop, control_pb2.StopRequest(stream_id="s1", generation=5),
                             FakeContext(OTHER))
        self.assertEqual(reason_of(other), "stream-claimed")
        zero = self.refused(self.servicer.Stop, control_pb2.StopRequest(stream_id="s1", generation=0),
                            FakeContext(CTRL))
        self.assertEqual(zero.code, grpc.StatusCode.INVALID_ARGUMENT)
        stopped = self.servicer.Stop(control_pb2.StopRequest(stream_id="s1", generation=5), FakeContext(CTRL))
        self.assertEqual(stopped.state, control_pb2.EXPIRED)
        self.assertTrue(self.handles[0].stopped)
        again = self.servicer.Stop(control_pb2.StopRequest(stream_id="s1", generation=5), FakeContext(CTRL))
        self.assertEqual((again.state, again.stream_id), (control_pb2.EXPIRED, "s1"))

    def test_status_names_each_output_and_never_carries_a_key(self):
        request = proto_order(outputs=[("croccante", "rtmp://c.test/live", KEY),
                                       ("copacabana", "rtmp://k.test/live", KEY_B)])
        status = self.servicer.Apply(request, FakeContext(CTRL))
        self.handles[0].states = {1: {"running": False, "progressing": False, "code": 3},
                                  2: {"running": True, "progressing": True, "code": None}}
        status = self.servicer.Get(control_pb2.GetRequest(stream_id="s1"), FakeContext(CTRL))
        by_id = {o.id: o for o in status.outputs}
        self.assertEqual((by_id["croccante"].state, by_id["croccante"].last_error),
                         (control_pb2.FAILED, "exited code=3"))
        self.assertEqual(by_id["copacabana"].state, control_pb2.LIVE)
        self.assertEqual(status.state, control_pb2.LIVE)
        wire = status.SerializeToString()
        self.assertNotIn(KEY.encode(), wire)
        self.assertNotIn(KEY_B.encode(), wire)


class AuditTests(ServicerCase):
    def test_every_decision_is_audited_without_a_token_or_a_key(self):
        with self.assertLogs("condell.audit", level="INFO") as logs:
            self.servicer.Apply(proto_order(), FakeContext(CTRL))
            self.refused(self.servicer.Apply, proto_order(), FakeContext(OBS))
        text = "\n".join(logs.output)
        self.assertIn('"outcome": "allowed"', text)
        self.assertIn('"outcome": "permission-denied"', text)
        self.assertIn('"permission": "condell:stream:apply"', text)
        self.assertIn('"principal": "principal-controller"', text)
        self.assertNotIn(CTRL, text)
        self.assertNotIn(KEY, text)

    def test_a_takeover_is_audited_as_one(self):
        self.servicer.Apply(proto_order(), FakeContext(CTRL))
        with self.assertLogs("condell.audit", level="INFO") as logs:
            status = self.servicer.Apply(proto_order(), FakeContext(OP))
        self.assertEqual(status.holder_principal_id, "principal-operator")
        self.assertIn('"event": "takeover"', "\n".join(logs.output))


class MappingTests(unittest.TestCase):
    def test_order_from_proto_keeps_the_key_only_over_tls(self):
        request = proto_order()
        secure = condell_grpc.order_from_proto(request.order, True)
        self.assertEqual(secure["outputs"], [{"id": "sink", "url": "rtmp://sink.test/live", "key": KEY}])
        self.assertEqual((secure["generation"], secure["leaseSeconds"]), (1, 60))
        self.assertEqual(secure["render"]["source"], {"kind": "web", "url": "http://page.test/a"})
        plain = condell_grpc.order_from_proto(request.order, False)
        self.assertEqual(plain["outputs"][0].get("keyRef"), "key")
        self.assertNotIn("key", plain["outputs"][0])

    def test_order_from_proto_leaves_refusals_to_validation(self):
        deliver = condell_grpc.order_from_proto(proto_order(spec_kind="deliver").order, True)
        self.assertIsNone(deliver["render"])
        radio = condell_grpc.order_from_proto(proto_order(source="radio").order, True)
        self.assertEqual(radio["render"]["source"], {"kind": "radio_automation"})
        bare = proto_order().order
        bare.ClearField("render")
        bare.render.width = 1
        no_source = condell_grpc.order_from_proto(bare, True)
        self.assertEqual(no_source["render"]["source"], {"kind": "none"})
        no_credential = condell_grpc.order_from_proto(proto_order(outputs=[("s", "rtmp://x.test/y", None)]).order,
                                                      True)
        self.assertNotIn("key", no_credential["outputs"][0])
        self.assertNotIn("keyRef", no_credential["outputs"][0])

    def test_status_to_proto_defaults_for_a_stop_reply(self):
        status = condell_grpc.status_to_proto({"streamId": "s1", "generation": 2, "state": "EXPIRED"})
        self.assertEqual((status.stream_id, status.generation, status.state), ("s1", 2, control_pb2.EXPIRED))
        self.assertEqual((status.holder_principal_id, list(status.outputs)), ("", []))

    def test_every_reason_maps_to_its_grpc_code(self):
        for reason, code in condell_grpc.GRPC_CODES.items():
            with self.subTest(reason=reason):
                status = condell_grpc.status_for(condell_render.CondellError(reason, "msg"))
                self.assertEqual(status.code, code)
                self.assertEqual(reason_of(status) != "", reason in condell_grpc.PINNED_REASONS)

    def test_token_is_read_from_the_authorization_metadata(self):
        self.assertEqual(condell_grpc.token_from(FakeContext()), "")
        context = FakeContext("abc", extra=[("x-other", "1")])
        self.assertEqual(condell_grpc.token_from(context), "abc")
        self.assertEqual(condell_grpc.token_from(FakeContext(extra=[("Authorization", "Bearer xyz")])), "xyz")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.engine = mock.Mock()
        self.servicer = condell_grpc.StreamControlServicer(self.engine)

    def test_build_server_binds_only_the_given_insecure_address(self):
        factory = mock.Mock()
        server = condell_grpc.build_server(self.servicer, "127.0.0.1:1", server_factory=factory)
        self.assertIs(server, factory.return_value)
        server.add_insecure_port.assert_called_once_with("127.0.0.1:1")
        server.add_secure_port.assert_not_called()
        server.add_generic_rpc_handlers.assert_called_once()

    def test_build_server_with_credentials_uses_a_secure_port(self):
        factory = mock.Mock()
        server = condell_grpc.build_server(self.servicer, "127.0.0.1:2", "creds", server_factory=factory)
        server.add_secure_port.assert_called_once_with("127.0.0.1:2", "creds")
        server.add_insecure_port.assert_not_called()

    def test_the_default_reader_reads_the_named_file_only(self):
        with mock.patch.object(condell_grpc.Path, "read_bytes", return_value=b"pem") as reader:
            self.assertEqual(condell_grpc._read("server.pem"), b"pem")
        reader.assert_called_once_with()

    def test_tls_needs_both_files_or_neither(self):
        self.assertIsNone(condell_grpc.tls_credentials({}))
        ssl = mock.Mock(return_value="creds")
        read = lambda path: path.encode()  # noqa: E731
        environ = {"CONDELL_TLS_CERT_FILE": "cert.pem", "CONDELL_TLS_KEY_FILE": "key.pem"}
        self.assertEqual(condell_grpc.tls_credentials(environ, read=read, ssl_server=ssl), "creds")
        ssl.assert_called_once_with([(b"key.pem", b"cert.pem")])
        with self.assertRaises(ValueError):
            condell_grpc.tls_credentials({"CONDELL_TLS_CERT_FILE": "cert.pem"}, read=read, ssl_server=ssl)

    def test_serve_is_off_unless_an_address_is_configured(self):
        build = mock.Mock()
        self.assertIsNone(condell_grpc.serve_from_environ(self.engine, {}, build=build))
        self.assertIsNone(condell_grpc.serve_from_environ(self.engine, {"CONDELL_GRPC_ADDRESS": " "}, build=build))
        build.assert_not_called()

    def test_serve_starts_the_server_with_the_configured_address(self):
        build = mock.Mock()
        server = condell_grpc.serve_from_environ(
            self.engine, {"CONDELL_GRPC_ADDRESS": "0.0.0.0:50051", "ALANA_BUILD_VERSION": "1.2"},
            build=build, tls=lambda environ: None,
        )
        self.assertIs(server, build.return_value)
        servicer, address, credentials = build.call_args.args
        self.assertEqual((address, credentials, servicer.secure, servicer.service_version),
                         ("0.0.0.0:50051", None, False, "1.2"))
        server.start.assert_called_once_with()

    def test_serve_with_tls_accepts_keys(self):
        build = mock.Mock()
        condell_grpc.serve_from_environ(self.engine, {"CONDELL_GRPC_ADDRESS": "0.0.0.0:50051"},
                                        build=build, tls=lambda environ: "creds")
        self.assertTrue(build.call_args.args[0].secure)
        self.assertEqual(build.call_args.args[2], "creds")

    def test_stop_server_tolerates_no_server(self):
        condell_grpc.stop_server(None)
        server = mock.Mock()
        condell_grpc.stop_server(server)
        server.stop.assert_called_once_with(grace=5)


if __name__ == "__main__":
    unittest.main()
