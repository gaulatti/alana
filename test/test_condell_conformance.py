"""Anti-seizure conformance cases (#45-5) for the render role, run in-process.

Each case is authored from condell#1's rules 1-3 and 6-7 and its threat table, and runs against
the StreamControl servicer with a fake context and the vendored vectors (test/fixtures/vectors/pat.json).
No port is bound. The container run of the same cases is a promotion check
(test/integration/condell_container.sh), never run in CI. Rules 4 and 5 have no case: the render
role exposes no publish RPC.
"""

import sys
import unittest
from pathlib import Path

import grpc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import condell_auth  # noqa: E402
import condell_grpc  # noqa: E402
import condell_render  # noqa: E402
from condell_proto import control_pb2  # noqa: E402
from test_condell_grpc import (  # noqa: E402
    CTRL,
    KEY,
    OBS,
    OP,
    OTHER,
    VECTORS,
    Clock,
    FakeAbort,
    FakeContext,
    FakeHandle,
    proto_order,
    reason_of,
)

NO_TOKEN_CONTEXT = FakeContext()


class ConformanceCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.authorizer = condell_auth.FakeAuthorizer(VECTORS["fixtures"])
        self.handles = []

        def launch(env):
            handle = FakeHandle(env)
            self.handles.append(handle)
            return handle

        self.engine = condell_render.RenderEngine(self.authorizer, launch, self.clock, lambda: 1_800_000_000.0)
        self.servicer = condell_grpc.StreamControlServicer(self.engine, secure=True)

    def refusal(self, call, *args):
        """The (code, reason) of a refused RPC; the test fails if the RPC was accepted."""
        with self.assertRaises(FakeAbort) as caught:
            call(*args)
        status = caught.exception.status
        return status.code, reason_of(status)

    def hold(self, token=CTRL, stream_id="s1", generation=1):
        return self.servicer.Apply(proto_order(stream_id, generation), FakeContext(token))


class RuleOneNoPermissionNoAction(ConformanceCase):
    def test_a_random_actor_without_a_token_cannot_send_an_order(self):
        code, reason = self.refusal(self.servicer.Apply, proto_order(), NO_TOKEN_CONTEXT)
        self.assertEqual((code, reason), (grpc.StatusCode.UNAUTHENTICATED, ""))
        self.assertEqual(self.handles, [])

    def test_an_unknown_or_empty_token_is_unauthenticated(self):
        for token in ("fixture-unknown", ""):
            with self.subTest(token=token):
                code, _ = self.refusal(self.servicer.Apply, proto_order(), FakeContext(token))
                self.assertEqual(code, grpc.StatusCode.UNAUTHENTICATED)

    def test_a_leaked_stream_key_cannot_send_orders_or_read_them(self):
        """Threat: a stream-key PAT (condell:stream:publish only) is used as a controller."""
        self.assertEqual(self.refusal(self.servicer.Apply, proto_order(), FakeContext(OBS))[0],
                         grpc.StatusCode.PERMISSION_DENIED)
        self.hold()
        self.assertEqual(self.refusal(self.servicer.Stop, control_pb2.StopRequest(stream_id="s1", generation=1),
                                      FakeContext(OBS))[0], grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.refusal(self.servicer.List, control_pb2.ListRequest(), FakeContext(OBS))[0],
                         grpc.StatusCode.PERMISSION_DENIED)

    def test_a_revoked_token_replayed_is_refused(self):
        """Threat: a captured Apply replayed after its PAT is revoked (absent from the Authorizer now)."""
        fixtures = [f for f in VECTORS["fixtures"] if f["token"] != CTRL]
        self.servicer.engine.authorizer = condell_auth.FakeAuthorizer(fixtures)
        code, _ = self.refusal(self.servicer.Apply, proto_order(), FakeContext(CTRL))
        self.assertEqual(code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self.handles, [])

    def test_pompeii_down_fails_new_actions_closed_and_leaves_the_live_stream(self):
        self.hold()
        self.authorizer.unavailable = True
        self.assertEqual(self.refusal(self.servicer.Apply, proto_order("s9"), FakeContext(OTHER)),
                         (grpc.StatusCode.UNAVAILABLE, "authorizer-unavailable"))
        self.assertEqual(self.refusal(self.servicer.Stop, control_pb2.StopRequest(stream_id="s1", generation=1),
                                      FakeContext(CTRL))[0], grpc.StatusCode.UNAVAILABLE)
        self.assertFalse(self.handles[0].stopped)
        self.authorizer.unavailable = False
        self.assertEqual(self.servicer.Get(control_pb2.GetRequest(stream_id="s1"), FakeContext(CTRL)).state,
                         control_pb2.ACCEPTED)


class RuleTwoHolder(ConformanceCase):
    def test_a_second_principal_cannot_hijack_a_live_stream(self):
        self.hold()
        code, reason = self.refusal(self.servicer.Apply, proto_order("s1", 9), FakeContext(OTHER))
        self.assertEqual((code, reason), (grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed"))
        self.assertEqual(self.refusal(self.servicer.Stop, control_pb2.StopRequest(stream_id="s1", generation=9),
                                      FakeContext(OTHER)), (grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed"))
        self.assertFalse(self.handles[0].stopped)
        status = self.servicer.Get(control_pb2.GetRequest(stream_id="s1"), FakeContext(CTRL))
        self.assertEqual(status.holder_principal_id, "principal-controller")

    def test_only_takeover_displaces_the_holder_and_the_takeover_is_audited(self):
        self.hold()
        with self.assertLogs("condell.audit", level="INFO") as logs:
            status = self.servicer.Apply(proto_order("s1", 1), FakeContext(OP))
        self.assertEqual(status.holder_principal_id, "principal-operator")
        self.assertTrue(self.handles[0].stopped)
        self.assertIn('"event": "takeover"', "\n".join(logs.output))


class RuleThreeFencing(ConformanceCase):
    def test_a_lower_generation_is_stale(self):
        self.hold(generation=5)
        self.assertEqual(self.refusal(self.servicer.Apply, proto_order("s1", 4), FakeContext(CTRL)),
                         (grpc.StatusCode.FAILED_PRECONDITION, "stale-generation"))

    def test_the_same_generation_with_a_different_order_is_a_conflict(self):
        self.hold(generation=5)
        self.assertEqual(self.refusal(self.servicer.Apply, proto_order("s1", 5, lease=90), FakeContext(CTRL)),
                         (grpc.StatusCode.FAILED_PRECONDITION, "generation-conflict"))

    def test_an_identical_resend_is_idempotent_and_a_higher_generation_replaces(self):
        self.hold(generation=5)
        self.hold(generation=5)
        self.assertEqual(len(self.handles), 1)
        self.hold(generation=6)
        self.assertEqual(len(self.handles), 2)
        self.assertTrue(self.handles[0].stopped)


class RuleSixOutputsGuard(ConformanceCase):
    def test_an_output_outside_the_configured_hosts_is_refused_and_launches_nothing(self):
        self.engine.output_hosts = frozenset({"sink.test"})
        code, reason = self.refusal(self.servicer.Apply, proto_order(outputs=[
            ("evil", "rtmp://attacker.test/live", KEY)]), FakeContext(CTRL))
        self.assertEqual((code, reason), (grpc.StatusCode.PERMISSION_DENIED, ""))
        self.assertEqual(self.handles, [])
        self.hold()
        self.assertEqual(self.handles[0].env["RTMP_OUTPUTS"], f"rtmp://sink.test/live/{KEY}")


class RuleSevenAudit(ConformanceCase):
    def test_every_decision_is_audited_with_its_reason_and_no_token_or_key(self):
        with self.assertLogs("condell.audit", level="INFO") as logs:
            self.hold()
            self.refusal(self.servicer.Apply, proto_order(), FakeContext(OBS))
            self.refusal(self.servicer.Apply, proto_order(), NO_TOKEN_CONTEXT)
        text = "\n".join(logs.output)
        for expected in ('"outcome": "allowed"', '"outcome": "permission-denied"', '"outcome": "unauthenticated"',
                         '"permission": "condell:stream:apply"', '"stream_id": "s1"', '"generation": 1'):
            self.assertIn(expected, text)
        for secret in (CTRL, OBS, KEY):
            self.assertNotIn(secret, text)


class OutputsAndLeases(ConformanceCase):
    def test_one_failing_target_leaves_the_others_running_and_its_error_holds_no_key(self):
        self.servicer.Apply(proto_order(outputs=[("croccante", "rtmp://c.test/live", KEY),
                                                 ("copacabana", "rtmp://k.test/live", "second-KEY")]),
                            FakeContext(CTRL))
        self.handles[0].states = {1: {"running": False, "progressing": False, "code": 1},
                                  2: {"running": True, "progressing": True, "code": None}}
        status = self.servicer.Get(control_pb2.GetRequest(stream_id="s1"), FakeContext(CTRL))
        by_id = {output.id: output for output in status.outputs}
        self.assertEqual(by_id["croccante"].state, control_pb2.FAILED)
        self.assertEqual(by_id["copacabana"].state, control_pb2.LIVE)
        self.assertEqual(status.state, control_pb2.LIVE)
        self.assertEqual(by_id["croccante"].last_error, "exited code=1")
        self.assertNotIn(KEY.encode(), status.SerializeToString())

    def test_a_second_stream_gets_capacity_and_an_expired_lease_stops_the_render(self):
        self.hold()
        self.assertEqual(self.refusal(self.servicer.Apply, proto_order("s2"), FakeContext(OTHER)),
                         (grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity"))
        self.clock.now += 61
        status = self.servicer.Get(control_pb2.GetRequest(stream_id="s1"), FakeContext(CTRL))
        self.assertEqual(status.state, control_pb2.EXPIRED)
        self.assertTrue(self.handles[0].stopped)


if __name__ == "__main__":
    unittest.main()
