"""condell_grpc: the StreamControl servicer with a fake context and fake Authorizer,
the Authorize client over a mocked stub, and server construction with a fake server.
No port is bound, no channel is opened and no file is read."""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import grpc

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

from condell_support import (  # noqa: E402
    CTRL,
    KEY_A,
    KEY_B,
    OBS,
    OP,
    OTHER,
    VECTORS,
    Clock,
    FakeAbort,
    FakeContext,
    Launcher,
    engine,
    make_order,
)
import condell_auth  # noqa: E402
import condell_grpc  # noqa: E402
import condell_render  # noqa: E402
from condell.v1 import control_pb2  # noqa: E402
from pompeii.authorization.v1 import authorization_pb2  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.launcher = Launcher()
        self.records: list[dict] = []
        self.engine = engine(self.clock, launcher=self.launcher, audit=self.records.append)
        # The listener under test is TLS, so orders may carry raw keys (see test_raw_keys_need_a_tls_listener).
        self.servicer = condell_grpc.StreamControlServicer(self.engine, tls=True, audit=self.records.append)

    def call(self, method, request, token=CTRL):
        """A successful RPC: (reply, context)."""
        context = FakeContext(token)
        return getattr(self.servicer, method)(request, context), context

    def refused(self, method, request, token, code, reason=""):
        """A refused RPC: the context ends with the pinned code and reason."""
        context = FakeContext(token)
        with self.assertRaises(FakeAbort):
            getattr(self.servicer, method)(request, context)
        self.assertEqual(context.code, code)
        self.assertEqual(context.reason(), reason)

    def apply(self, order, token=CTRL):
        return self.call("Apply", control_pb2.ApplyRequest(order=order), token)[0]


class CapabilitiesTests(Base):
    def test_capabilities_need_no_token(self):
        reply, _ = self.call("Capabilities", control_pb2.CapabilitiesRequest(), token="")
        self.assertEqual(reply.contract, "condell/v1")
        self.assertEqual(list(reply.roles), [control_pb2.RENDER])
        self.assertEqual(reply.max_streams, 1)
        self.assertEqual(list(reply.output_schemes), ["rtmp", "rtmps"])


class ApplyTests(Base):
    def test_order_maps_to_the_startup_environment_and_reports_holder(self):
        status = self.apply(make_order())
        self.assertEqual(status.stream_id, "s1")
        self.assertEqual(status.generation, 1)
        self.assertEqual(status.holder_principal_id, "principal-controller")
        self.assertEqual(status.state, control_pb2.ACCEPTED)
        self.assertTrue(status.lease_expires_at.endswith("Z"))
        env = self.launcher.handles[0].env
        self.assertEqual(env["CHANNEL_BROWSER_URL"], "http://page.test/a")
        self.assertEqual(env["RESOLUTION"], "1280x720")
        self.assertEqual(env["FPS"], "25")
        self.assertEqual(env["AUDIO_BITRATE"], "96k")
        self.assertEqual(env["RTMP_OUTPUTS"], f"rtmp://croccante.test/live/{KEY_A},rtmp://copacabana.test/live/{KEY_B}")

    def test_no_token_and_publish_pat_are_refused(self):
        self.refused("Apply", control_pb2.ApplyRequest(order=make_order()), "", grpc.StatusCode.UNAUTHENTICATED)
        self.refused(
            "Apply", control_pb2.ApplyRequest(order=make_order()), OBS,
            grpc.StatusCode.PERMISSION_DENIED,
        )
        self.assertEqual(self.launcher.handles, [])

    def test_a_second_live_order_gets_capacity(self):
        self.apply(make_order("s1"))
        self.refused(
            "Apply", control_pb2.ApplyRequest(order=make_order("s2")), CTRL,
            grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity",
        )

    def test_higher_generation_from_the_same_holder_replaces(self):
        self.apply(make_order(generation=1))
        status = self.apply(make_order(generation=2, url="http://page.test/b"))
        self.assertEqual(status.generation, 2)
        self.assertTrue(self.launcher.handles[0].stopped)
        self.assertEqual(self.launcher.handles[1].env["CHANNEL_BROWSER_URL"], "http://page.test/b")

    def test_fencing_stale_and_conflicting_generations(self):
        self.apply(make_order(generation=5))
        self.refused(
            "Apply", control_pb2.ApplyRequest(order=make_order(generation=4)), CTRL,
            grpc.StatusCode.FAILED_PRECONDITION, "stale-generation",
        )
        self.refused(
            "Apply", control_pb2.ApplyRequest(order=make_order(generation=5, url="http://page.test/x")), CTRL,
            grpc.StatusCode.FAILED_PRECONDITION, "generation-conflict",
        )
        self.apply(make_order(generation=5))  # identical order is idempotent: no new launch
        self.assertEqual(len(self.launcher.handles), 1)

    def test_another_principal_gets_stream_claimed(self):
        self.apply(make_order())
        self.refused(
            "Apply", control_pb2.ApplyRequest(order=make_order(generation=9)), OTHER,
            grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed",
        )

    def test_takeover_permission_displaces_and_is_audited(self):
        self.apply(make_order())
        status = self.apply(make_order(generation=1), token=OP)
        self.assertEqual(status.holder_principal_id, "principal-operator")
        self.assertIn("takeover", [r.get("event") for r in self.records])

    def test_raw_keys_need_a_tls_listener(self):
        plaintext = condell_grpc.StreamControlServicer(engine(self.clock, launcher=Launcher()), tls=False)
        context = FakeContext(CTRL)
        with self.assertRaises(FakeAbort):
            plaintext.Apply(control_pb2.ApplyRequest(order=make_order()), context)
        self.assertEqual(context.code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(self.launcher.handles, [])
        self.assertEqual(self.apply(make_order()).stream_id, "s1")  # TLS listener: accepted

    def test_malformed_orders_are_invalid_arguments(self):
        cases = {
            "wrong role": make_order(role=control_pb2.DISTRIBUTE),
            "invalid stream id": make_order(stream_id="bad id"),
            "no outputs": make_order(outputs=[]),
            "key_ref": make_order(outputs=[{"id": "t", "url": "rtmp://a.test/live",
                                            "key_ref": control_pb2.SecretRef(provider="aws-secretsmanager")}]),
            "non-http source": make_order(url="file:///etc/passwd"),
        }
        for name, order in cases.items():
            with self.subTest(name):
                self.refused("Apply", control_pb2.ApplyRequest(order=order), CTRL, grpc.StatusCode.INVALID_ARGUMENT)

    def test_unsupported_spec_or_source_or_fallback_are_refused(self):
        deliver = control_pb2.Order(stream_id="s1", role=control_pb2.RENDER, generation=1, lease_seconds=60)
        deliver.deliver.CopyFrom(control_pb2.DeliverSpec(kind=control_pb2.TV))
        radio = make_order()
        radio.render.ClearField("web")
        radio.render.radio_automation.ref = "playlist"
        fallback = make_order()
        fallback.fallback.url = "https://fallback.test/a"
        for name, order in {"deliver spec": deliver, "radio source": radio, "fallback": fallback}.items():
            with self.subTest(name):
                self.refused("Apply", control_pb2.ApplyRequest(order=order), CTRL, grpc.StatusCode.INVALID_ARGUMENT)

    def test_order_without_a_render_spec_is_refused(self):
        order = control_pb2.Order(stream_id="s1", role=control_pb2.RENDER, generation=1, lease_seconds=60)
        self.refused("Apply", control_pb2.ApplyRequest(order=order), CTRL, grpc.StatusCode.INVALID_ARGUMENT)

    def test_an_output_without_a_credential_is_refused(self):
        order = make_order(outputs=[{"id": "t", "url": "rtmp://a.test/live"}])
        self.refused("Apply", control_pb2.ApplyRequest(order=order), CTRL, grpc.StatusCode.INVALID_ARGUMENT)

    def test_outputs_inside_the_configured_hosts_are_accepted(self):
        servicer = condell_grpc.StreamControlServicer(
            engine(self.clock, launcher=Launcher(), allowed={"croccante.test", "copacabana.test"}), tls=True
        )
        reply = servicer.Apply(control_pb2.ApplyRequest(order=make_order()), FakeContext(CTRL))
        self.assertEqual(reply.stream_id, "s1")

    def test_unavailable_authorizer_fails_closed(self):
        servicer = condell_grpc.StreamControlServicer(
            engine(self.clock, authorizer=condell_auth.FakeAuthorizer(VECTORS["fixtures"], unavailable=True)),
            tls=True,
        )
        context = FakeContext(CTRL)
        with self.assertRaises(FakeAbort):
            servicer.Apply(control_pb2.ApplyRequest(order=make_order()), context)
        self.assertEqual(context.code, grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(context.reason(), "authorizer-unavailable")

    def test_output_host_outside_the_configured_set_is_permission_denied(self):
        servicer = condell_grpc.StreamControlServicer(
            engine(self.clock, launcher=Launcher(), allowed={"croccante.test"}), tls=True
        )
        context = FakeContext(CTRL)
        with self.assertRaises(FakeAbort):
            servicer.Apply(control_pb2.ApplyRequest(order=make_order()), context)
        self.assertEqual(context.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(context.reason(), "")


class ReadAndStopTests(Base):
    def test_get_list_and_stop_follow_the_lease_rules(self):
        self.apply(make_order())
        reply, _ = self.call("Get", control_pb2.GetRequest(stream_id="s1"))
        self.assertEqual(reply.holder_principal_id, "principal-controller")
        listing, _ = self.call("List", control_pb2.ListRequest(all_holders=False))
        self.assertEqual([s.stream_id for s in listing.streams], ["s1"])
        self.refused("List", control_pb2.ListRequest(all_holders=True), CTRL, grpc.StatusCode.PERMISSION_DENIED)
        everything, _ = self.call("List", control_pb2.ListRequest(all_holders=True), OP)
        self.assertEqual(len(everything.streams), 1)
        stopped, _ = self.call("Stop", control_pb2.StopRequest(stream_id="s1", generation=1))
        self.assertEqual(stopped.state, control_pb2.EXPIRED)
        self.assertTrue(self.launcher.handles[0].stopped)

    def test_stop_with_a_stale_generation_is_refused(self):
        self.apply(make_order(generation=3))
        self.refused(
            "Stop", control_pb2.StopRequest(stream_id="s1", generation=2), CTRL,
            grpc.StatusCode.FAILED_PRECONDITION, "stale-generation",
        )

    def test_stop_without_a_claim_is_an_idempotent_no_op(self):
        reply, _ = self.call("Stop", control_pb2.StopRequest(stream_id="none", generation=1))
        self.assertEqual((reply.stream_id, reply.generation, reply.state), ("none", 1, control_pb2.EXPIRED))

    def test_get_by_another_principal_is_denied_and_unknown_is_not_found(self):
        self.apply(make_order())
        self.refused("Get", control_pb2.GetRequest(stream_id="s1"), OTHER, grpc.StatusCode.PERMISSION_DENIED)
        self.refused("Get", control_pb2.GetRequest(stream_id="nope"), CTRL, grpc.StatusCode.NOT_FOUND)

    def test_expired_lease_stops_the_render(self):
        self.apply(make_order(lease=30))
        self.clock.now += 31
        self.refused("Get", control_pb2.GetRequest(stream_id="s1"), CTRL, grpc.StatusCode.NOT_FOUND)
        self.assertTrue(self.launcher.handles[0].stopped)

    def test_status_never_carries_a_key_and_last_error_is_a_classification(self):
        self.apply(make_order())
        self.launcher.handles[0].states = {1: {"running": False, "progressing": False, "code": 1}}
        reply, _ = self.call("Get", control_pb2.GetRequest(stream_id="s1"))
        self.assertEqual(reply.outputs[0].last_error, "exited code=1")
        self.assertEqual(reply.outputs[0].state, control_pb2.FAILED)
        self.assertNotIn(KEY_A, str(reply))
        self.assertNotIn(KEY_B, str(reply))

    def test_audit_records_each_outcome_without_token_or_key(self):
        self.apply(make_order())
        self.refused("Apply", control_pb2.ApplyRequest(order=make_order()), OBS, grpc.StatusCode.PERMISSION_DENIED)
        rpc = [r for r in self.records if r.get("event") == "rpc"]
        self.assertEqual([r["outcome"] for r in rpc], ["allowed", "permission-denied"])
        flat = repr(self.records)
        for secret in (CTRL, OBS, KEY_A, KEY_B):
            self.assertNotIn(secret, flat)
        authorize = [r for r in self.records if r.get("event") == "authorize"]
        self.assertEqual(authorize[0]["principal"], "principal-controller")
        self.assertEqual(authorize[1]["reason"], "permission-denied")


class AdapterTests(unittest.TestCase):
    def test_busy_follows_the_live_claim(self):
        clock = Clock()
        render = engine(clock, launcher=Launcher())
        self.assertFalse(render.busy())
        render.apply(CTRL, "s1", {"generation": 1, "leaseSeconds": 30,
                                  "render": {"source": {"kind": "web", "url": "http://p.test/"}, "width": 16,
                                             "height": 16, "fps": 1, "videoKbps": 100, "audioKbps": 16},
                                  "outputs": [{"id": "t", "url": "rtmp://a.test/live", "key": "k"}]})
        self.assertTrue(render.busy())
        clock.now += 31
        self.assertFalse(render.busy())

    def test_output_hosts_parse_and_default(self):
        self.assertIsNone(condell_render.output_hosts_from_environ({}))
        self.assertEqual(
            condell_render.output_hosts_from_environ({"CONDELL_OUTPUT_HOSTS": " A.test, b.test ,"}),
            frozenset({"a.test", "b.test"}),
        )

    def test_print_audit_writes_key_value_pairs(self):
        out = io.StringIO()
        with redirect_stdout(out):
            condell_render.print_audit({"event": "authorize", "reason": "allowed"})
        self.assertEqual(out.getvalue(), "[condell] audit event=authorize reason=allowed\n")

    def test_a_call_without_authorization_metadata_is_unauthenticated(self):
        context = FakeContext()
        context.metadata = (("x-other", "value"), ("authorization", "Basic abc"))
        self.assertEqual(condell_grpc.bearer_from_context(context), "")

    def test_grpc_authorizer_maps_the_reply(self):
        stub = mock.Mock()
        stub.Authorize.return_value = authorization_pb2.AuthorizeResponse(
            authenticated=True, allowed=True, reason="allowed", principal_id="principal-obs"
        )
        decision = condell_grpc.GrpcAuthorizer(stub).authorize(OBS, "condell:stream:publish")
        self.assertEqual(decision, condell_auth.Decision(True, True, "allowed", "principal-obs"))
        request = stub.Authorize.call_args.args[0]
        self.assertEqual((request.bearer_token, request.permission), (OBS, "condell:stream:publish"))
        self.assertEqual(stub.Authorize.call_args.kwargs["timeout"], condell_grpc.AUTHORIZE_TIMEOUT_SECONDS)

    def test_grpc_authorizer_refuses_an_empty_token_without_calling(self):
        stub = mock.Mock()
        decision = condell_grpc.GrpcAuthorizer(stub).authorize("", "condell:stream:read")
        self.assertEqual(decision.reason, "invalid-token")
        stub.Authorize.assert_not_called()

    def test_grpc_authorizer_failure_is_unavailable(self):
        stub = mock.Mock()
        stub.Authorize.side_effect = grpc.RpcError()
        with self.assertRaises(condell_auth.AuthorizerUnavailable):
            condell_grpc.GrpcAuthorizer(stub).authorize(CTRL, "condell:stream:apply")

    def test_authorizer_from_target_chooses_the_channel_by_scheme(self):
        with mock.patch.object(condell_grpc.grpc, "insecure_channel") as insecure, \
                mock.patch.object(condell_grpc.grpc, "secure_channel") as secure, \
                mock.patch.object(condell_grpc.grpc, "ssl_channel_credentials") as creds:
            condell_grpc.authorizer_from_target("pompeii.test:50051/")
            insecure.assert_called_once_with("pompeii.test:50051")
            condell_grpc.authorizer_from_target("https://pompeii.test:443")
            secure.assert_called_once_with("pompeii.test:443", creds.return_value)

    def test_authorizer_from_environ_without_url_fails_closed(self):
        self.assertIsInstance(condell_grpc.authorizer_from_environ({}), condell_auth.UnavailableAuthorizer)
        with mock.patch.object(condell_grpc.grpc, "insecure_channel"):
            self.assertIsInstance(
                condell_grpc.authorizer_from_environ({"CONDELL_AUTHORIZER_URL": "p.test:1"}),
                condell_grpc.GrpcAuthorizer,
            )

    def test_tls_pair_is_read_only_when_both_paths_are_set(self):
        self.assertIsNone(condell_grpc.tls_from_environ({}))
        with self.assertRaises(ValueError):
            condell_grpc.tls_from_environ({"CONDELL_GRPC_TLS_CERT": "/c.pem"})
        contents = {"/k.pem": b"KEY", "/c.pem": b"CERT"}
        with mock.patch.object(Path, "read_bytes", autospec=True,
                               side_effect=lambda path: contents[str(path)]):
            self.assertEqual(
                condell_grpc.tls_from_environ({"CONDELL_GRPC_TLS_CERT": "/c.pem", "CONDELL_GRPC_TLS_KEY": "/k.pem"}),
                (b"KEY", b"CERT"),
            )

    def test_build_server_binds_insecure_or_secure_and_rejects_a_failed_bind(self):
        factory = mock.Mock()
        server = factory.return_value
        server.add_insecure_port.return_value = 50051
        condell_grpc.build_server(engine(), "0.0.0.0:50051", server_factory=factory)
        server.add_insecure_port.assert_called_once_with("0.0.0.0:50051")
        server.add_generic_rpc_handlers.assert_called_once()
        with mock.patch.object(condell_grpc.grpc, "ssl_server_credentials") as creds:
            server.add_secure_port.return_value = 50052
            condell_grpc.build_server(engine(), "0.0.0.0:50052", tls=(b"k", b"c"), server_factory=factory)
            creds.assert_called_once_with([(b"k", b"c")])
            server.add_secure_port.assert_called_once()
        server.add_insecure_port.return_value = 0
        with self.assertRaises(RuntimeError):
            condell_grpc.build_server(engine(), "bad", server_factory=factory)

    def test_serve_uses_the_default_address_and_starts_the_server(self):
        built = mock.Mock()
        build = mock.Mock(return_value=built)
        server = condell_grpc.serve(engine(), {}, build=build)
        self.assertIs(server, built)
        self.assertEqual(build.call_args.args[1], condell_grpc.DEFAULT_ADDRESS)
        built.start.assert_called_once()
        condell_grpc.serve(engine(), {"CONDELL_GRPC_ADDRESS": "127.0.0.1:6000"}, build=build)
        self.assertEqual(build.call_args.args[1], "127.0.0.1:6000")

    def test_abort_attaches_the_reason_only_where_the_table_lists_one(self):
        for error_reason, expected in (("capacity", "capacity"), ("permission-denied", "")):
            context = FakeContext(CTRL)
            with self.assertRaises(FakeAbort):
                condell_grpc.abort(context, condell_render.CondellError(error_reason, "x"))
            self.assertEqual(context.reason(), expected)


if __name__ == "__main__":
    unittest.main()
