"""Anti-seizure cases for the condell v1 render role, run in-process against the servicer.

Each case is one rule or threat row of spec/condell-v1.md, driven through the gRPC servicer with a
fake context and the vendored PAT fixtures (test/fixtures/vectors/pat.json). Rules 4 and 5 (publish)
have no case: the render role serves no publish RPC. The container run is a promotion check only
(test/integration/condell_container.sh)."""

import sys
import unittest
from pathlib import Path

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
from condell.v1 import control_pb2  # noqa: E402


class Conformance(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.launcher = Launcher()
        self.authorizer = condell_auth.FakeAuthorizer(VECTORS["fixtures"])
        self.records: list[dict] = []
        self.engine = engine(self.clock, authorizer=self.authorizer, launcher=self.launcher,
                             audit=self.records.append)
        self.servicer = condell_grpc.StreamControlServicer(self.engine, tls=True, audit=self.records.append)

    def rpc(self, method, request, token):
        context = FakeContext(token)
        try:
            return getattr(self.servicer, method)(request, context), None
        except FakeAbort:
            return None, (context.code, context.reason())

    def apply(self, order, token=CTRL):
        return self.rpc("Apply", control_pb2.ApplyRequest(order=order), token)

    def assertRefused(self, outcome, code, reason=""):
        reply, refusal = outcome
        self.assertIsNone(reply)
        self.assertEqual(refusal, (code, reason))


class Rule1NoPermissionNoAction(Conformance):
    def test_random_actor_cannot_send_an_order(self):
        for token in ("", "fixture-unknown"):
            with self.subTest(token=token or "<empty>"):
                self.assertRefused(self.apply(make_order(), token), grpc.StatusCode.UNAUTHENTICATED)
        self.assertRefused(self.apply(make_order(), OBS), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.launcher.handles, [])

    def test_a_stream_key_pat_cannot_stop_or_read_a_stream(self):
        self.assertIsNone(self.apply(make_order())[1])
        self.assertRefused(
            self.rpc("Stop", control_pb2.StopRequest(stream_id="s1", generation=1), OBS),
            grpc.StatusCode.PERMISSION_DENIED,
        )
        self.assertRefused(
            self.rpc("Get", control_pb2.GetRequest(stream_id="s1"), OBS), grpc.StatusCode.PERMISSION_DENIED
        )
        self.assertFalse(self.launcher.handles[0].stopped)

    def test_pompeii_down_fails_closed_and_the_live_stream_keeps_flowing(self):
        self.assertIsNone(self.apply(make_order())[1])
        self.authorizer.unavailable = True
        self.assertRefused(self.apply(make_order("s2")), grpc.StatusCode.UNAVAILABLE, "authorizer-unavailable")
        self.assertRefused(
            self.rpc("Get", control_pb2.GetRequest(stream_id="s1"), CTRL),
            grpc.StatusCode.UNAVAILABLE, "authorizer-unavailable",
        )
        self.assertFalse(self.launcher.handles[0].stopped)
        self.authorizer.unavailable = False
        status, _ = self.rpc("Get", control_pb2.GetRequest(stream_id="s1"), CTRL)
        self.assertEqual(status.stream_id, "s1")

    def test_a_revoked_pat_is_refused_only_after_the_thirty_second_cache(self):
        cached = condell_auth.CachedAuthorizer(self.authorizer, self.clock)
        self.engine.authorizer = cached
        self.assertIsNone(self.apply(make_order())[1])  # warms the decision cache
        self.authorizer.by_token.pop(CTRL)  # the PAT is revoked in Pompeii
        self.clock.now += 29
        self.assertIsNone(self.apply(make_order(generation=2))[1])
        self.clock.now += 1
        self.assertRefused(self.apply(make_order(generation=3)), grpc.StatusCode.UNAUTHENTICATED)

    def test_a_key_over_plaintext_is_refused_before_it_is_stored(self):
        plaintext = condell_grpc.StreamControlServicer(engine(self.clock, launcher=Launcher()), tls=False)
        context = FakeContext(CTRL)
        with self.assertRaises(FakeAbort):
            plaintext.Apply(control_pb2.ApplyRequest(order=make_order()), context)
        self.assertEqual(context.code, grpc.StatusCode.INVALID_ARGUMENT)


class Rule2Holder(Conformance):
    def test_a_second_principal_cannot_hijack_a_live_stream(self):
        self.assertIsNone(self.apply(make_order())[1])
        self.assertRefused(self.apply(make_order(generation=9), OTHER), grpc.StatusCode.FAILED_PRECONDITION,
                           "stream-claimed")
        self.assertRefused(
            self.rpc("Stop", control_pb2.StopRequest(stream_id="s1", generation=9), OTHER),
            grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed",
        )
        status, _ = self.rpc("Get", control_pb2.GetRequest(stream_id="s1"), CTRL)
        self.assertEqual(status.holder_principal_id, "principal-controller")

    def test_only_takeover_displaces_the_holder_and_the_takeover_is_audited(self):
        self.assertIsNone(self.apply(make_order())[1])
        status, refusal = self.apply(make_order(), OP)
        self.assertIsNone(refusal)
        self.assertEqual(status.holder_principal_id, "principal-operator")
        takeovers = [r for r in self.records if r.get("event") == "takeover"]
        self.assertEqual([(r["principal"], r["stream"]) for r in takeovers], [("principal-operator", "s1")])


class Rule3Fencing(Conformance):
    def test_a_replayed_apply_with_a_lower_generation_is_stale(self):
        self.assertIsNone(self.apply(make_order(generation=7))[1])
        self.assertRefused(self.apply(make_order(generation=6)), grpc.StatusCode.FAILED_PRECONDITION,
                           "stale-generation")

    def test_the_same_generation_is_idempotent_only_for_an_identical_order(self):
        self.assertIsNone(self.apply(make_order(generation=7))[1])
        self.assertIsNone(self.apply(make_order(generation=7))[1])
        self.assertRefused(self.apply(make_order(generation=7, url="http://page.test/other")),
                           grpc.StatusCode.FAILED_PRECONDITION, "generation-conflict")
        self.assertEqual(len(self.launcher.handles), 1)


class Rule6OutputsGuard(Conformance):
    def test_an_output_outside_the_configured_hosts_is_refused(self):
        guarded = condell_grpc.StreamControlServicer(
            engine(self.clock, authorizer=self.authorizer, launcher=self.launcher,
                   allowed={"croccante.test"}),
            tls=True,
        )
        context = FakeContext(CTRL)
        with self.assertRaises(FakeAbort):
            guarded.Apply(control_pb2.ApplyRequest(order=make_order()), context)
        self.assertEqual(context.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.launcher.handles, [])
        self.assertNotIn(KEY_B, repr(self.records))


class Rule7Audit(Conformance):
    def test_every_refusal_and_grant_is_recorded_with_principal_and_reason(self):
        self.assertIsNone(self.apply(make_order())[1])
        self.assertRefused(self.apply(make_order(generation=0), OTHER), grpc.StatusCode.INVALID_ARGUMENT)
        decisions = [r for r in self.records if r.get("event") == "authorize"]
        self.assertEqual([(r["principal"], r["reason"]) for r in decisions],
                         [("principal-controller", "allowed"), ("principal-other", "allowed")])
        outcomes = [r["outcome"] for r in self.records if r.get("event") == "rpc"]
        self.assertEqual(outcomes, ["allowed", "invalid-argument"])
        flat = repr(self.records)
        for secret in (CTRL, OTHER, KEY_A, KEY_B):
            self.assertNotIn(secret, flat)


class LeaseAndCapacity(Conformance):
    def test_capacity_is_one_stream_until_the_lease_lapses(self):
        self.assertIsNone(self.apply(make_order("s1", lease=30))[1])
        self.assertRefused(self.apply(make_order("s2")), grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity")
        self.clock.now += 31
        self.assertIsNone(self.apply(make_order("s2"))[1])
        self.assertTrue(self.launcher.handles[0].stopped)

    def test_an_unordered_runtime_advertises_the_render_role_with_no_auth(self):
        reply, refusal = self.rpc("Capabilities", control_pb2.CapabilitiesRequest(), "")
        self.assertIsNone(refusal)
        self.assertEqual((list(reply.roles), reply.max_streams), ([control_pb2.RENDER], 1))


if __name__ == "__main__":
    unittest.main()
