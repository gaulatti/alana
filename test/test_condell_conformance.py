"""condell v1 anti-seizure cases for the render role (tier 3), in process.

Authored from spec/condell-v1.md (gaulatti/condell#1): rules 1, 2, 3, 6 and 7 and
the threat table. Every case drives the StreamControl servicer through a fake
context, with a fake Authorizer loaded from the vendored vectors/pat.json, a fake
launcher and a fake clock. Rules 4 and 5 (one publisher, publish matches holder)
have no case: the render role exposes no publish RPC. The same scenarios against a
built container are a promotion check only (test/integration/condell_container.sh).
"""

import unittest

import grpc

import condell_auth
import condell_render
from test_condell_grpc import CTRL, KEY_A, KEY_B, OBS, OP, OTHER, ServicerCase, proto_order, target

UNAUTHENTICATED = (grpc.StatusCode.UNAUTHENTICATED, None, None)
DENIED = (grpc.StatusCode.PERMISSION_DENIED, None, None)
CLAIMED = (grpc.StatusCode.FAILED_PRECONDITION, "stream-claimed", "condell")
STALE = (grpc.StatusCode.FAILED_PRECONDITION, "stale-generation", "condell")
CONFLICT = (grpc.StatusCode.FAILED_PRECONDITION, "generation-conflict", "condell")
CAPACITY = (grpc.StatusCode.RESOURCE_EXHAUSTED, "capacity", "condell")
UNAVAILABLE = (grpc.StatusCode.UNAVAILABLE, "authorizer-unavailable", "condell")


class Rule1NoPermissionNoAction(ServicerCase):
    """Threat: a random actor sends an order. Rule 1."""

    def test_missing_unknown_or_empty_token_is_refused(self):
        for token in (None, "", "fixture-unknown", "Bearer"):
            with self.subTest(token):
                self.assertEqual(self.refused(self.apply, token), UNAUTHENTICATED)
                self.assertEqual(self.refused(self.stop, token), UNAUTHENTICATED)
                self.assertEqual(self.refused(self.get, token), UNAUTHENTICATED)
                self.assertEqual(self.refused(self.list, token), UNAUTHENTICATED)
        self.assertEqual(self.handles, [])

    def test_stream_key_pat_cannot_send_orders(self):
        """Threat: a stolen stream key; apply is a separate permission from publish."""
        self.assertEqual(self.refused(self.apply, OBS), DENIED)
        self.apply(CTRL)
        self.assertEqual(self.refused(self.stop, OBS), DENIED)
        self.assertEqual(self.refused(self.get, OBS), DENIED)
        self.assertFalse(self.handles[0].stopped)

    def test_listing_every_holder_needs_admin(self):
        self.apply(CTRL)
        self.assertEqual(self.refused(self.list, CTRL, True), DENIED)
        self.assertEqual(len(self.list(OP, True).streams), 1)

    def test_authorizer_down_fails_closed_and_live_streams_keep_flowing(self):
        """Threat: Pompeii is down."""
        self.apply(CTRL)
        self.authorizer.unavailable = True
        self.assertEqual(self.refused(self.apply, CTRL, proto_order(generation=2)), UNAVAILABLE)
        self.assertEqual(self.refused(self.stop, CTRL), UNAVAILABLE)
        self.assertEqual(self.refused(self.apply, OTHER, proto_order("s2")), UNAVAILABLE)
        self.assertFalse(self.handles[0].stopped)
        self.assertEqual(len(self.handles), 1)

    def test_revoked_token_is_refused_once_the_cache_expires(self):
        """Threat: a leaked key is reused; revocation takes at most 30 s."""
        fixtures = [dict(item) for item in self.authorizer.by_token.values()]
        source = condell_auth.FakeAuthorizer(fixtures)
        self.engine.authorizer = condell_auth.CachedAuthorizer(source, self.clock)
        self.apply(CTRL, proto_order(lease=600))
        del source.by_token[CTRL]  # revoked in the Authorizer
        self.clock.now += 29
        # The cached apply decision still renews, under 30 s.
        self.assertEqual(self.apply(CTRL, proto_order(lease=600)).holder_principal_id, "principal-controller")
        self.clock.now += 1
        self.assertEqual(self.refused(self.apply, CTRL, proto_order(generation=2, lease=600)), UNAUTHENTICATED)
        self.assertEqual(self.refused(self.stop, CTRL), UNAUTHENTICATED)
        self.assertEqual(len(self.handles), 1)


class Rule2Holder(ServicerCase):
    """Threat: a second principal hijacks a live stream. Rule 2."""

    def test_first_accepted_apply_makes_the_caller_the_holder(self):
        self.assertEqual(self.apply(CTRL).holder_principal_id, "principal-controller")

    def test_another_principal_cannot_apply_stop_or_read(self):
        self.apply(CTRL, proto_order(generation=3))
        self.assertEqual(self.refused(self.apply, OTHER, proto_order(generation=99)), CLAIMED)
        self.assertEqual(self.refused(self.stop, OTHER, "s1", 99), CLAIMED)
        self.assertEqual(self.refused(self.get, OTHER), DENIED)
        self.assertEqual(list(self.list(OTHER).streams), [])
        self.assertFalse(self.handles[0].stopped)
        self.assertEqual(self.get(CTRL).holder_principal_id, "principal-controller")

    def test_hijack_cannot_redirect_the_outputs(self):
        self.apply(CTRL)
        stolen = proto_order(generation=5, outputs=[target("x", "rtmp://attacker.test/live", "k")])
        self.assertEqual(self.refused(self.apply, OTHER, stolen), CLAIMED)
        self.assertNotIn("attacker.test", self.handles[0].env["RTMP_OUTPUTS"])
        self.assertEqual(len(self.handles), 1)

    def test_only_takeover_displaces_the_holder_and_it_is_audited(self):
        self.apply(CTRL)
        status = self.apply(OP, proto_order(generation=1))
        self.assertEqual(status.holder_principal_id, "principal-operator")
        self.assertTrue(self.handles[0].stopped)
        self.assertEqual(self.audits[-1], ("principal-operator", condell_render.APPLY, "s1", 1, "takeover"))
        self.assertEqual(self.refused(self.apply, CTRL, proto_order(generation=9)), CLAIMED)

    def test_takeover_stop_is_audited(self):
        self.apply(CTRL)
        self.stop(OP, "s1", 1)
        self.assertTrue(self.handles[0].stopped)
        self.assertEqual(self.audits[-1], ("principal-operator", condell_render.STOP, "s1", 1, "takeover"))

    def test_the_claim_ends_with_the_lease(self):
        self.apply(CTRL, proto_order(lease=30))
        self.clock.now += 30
        self.assertEqual(self.apply(OTHER, proto_order("s1")).holder_principal_id, "principal-other")
        self.assertTrue(self.handles[0].stopped)

    def test_the_claim_ends_with_stop(self):
        self.apply(CTRL)
        self.stop(CTRL)
        self.assertEqual(self.apply(OTHER).holder_principal_id, "principal-other")


class Rule3Fencing(ServicerCase):
    """Threat: replay of a captured Apply. Rule 3."""

    def test_lower_generation_is_stale(self):
        self.apply(CTRL, proto_order(generation=5))
        self.assertEqual(self.refused(self.apply, CTRL, proto_order(generation=4)), STALE)
        self.assertEqual(self.refused(self.stop, CTRL, "s1", 4), STALE)
        self.assertFalse(self.handles[0].stopped)

    def test_replayed_identical_order_is_idempotent(self):
        self.apply(CTRL, proto_order(generation=5))
        again = self.apply(CTRL, proto_order(generation=5))
        self.assertEqual((again.generation, len(self.handles)), (5, 1))
        self.assertFalse(self.handles[0].stopped)

    def test_same_generation_with_a_different_order_conflicts(self):
        self.apply(CTRL, proto_order(generation=5))
        changed = proto_order(generation=5, outputs=[target("x", "rtmp://elsewhere.test/live", "k")])
        self.assertEqual(self.refused(self.apply, CTRL, changed), CONFLICT)
        self.assertEqual(self.refused(self.apply, CTRL, proto_order(generation=5, width=640)), CONFLICT)
        self.assertEqual(len(self.handles), 1)

    def test_higher_generation_from_the_holder_replaces(self):
        self.apply(CTRL, proto_order(generation=5))
        self.assertEqual(self.apply(CTRL, proto_order(generation=6)).generation, 6)
        self.assertTrue(self.handles[0].stopped)
        self.assertEqual(len(self.handles), 2)


class Rule6OutputsGuard(ServicerCase):
    """Threat: a stolen token redirects outputs. Rule 6."""

    def setUp(self):
        super().setUp()
        self.engine.allowed_hosts = condell_render.output_hosts("croccante.test,copacabana.test")

    def test_output_outside_the_allowlist_is_denied(self):
        order = proto_order(outputs=[target("croccante", "rtmp://croccante.test/live", KEY_A),
                                     target("x", "rtmp://attacker.test/live", "k")])
        self.assertEqual(self.refused(self.apply, CTRL, order), DENIED)
        self.assertEqual(self.handles, [])
        self.assertEqual(self.apply(CTRL).holder_principal_id, "principal-controller")


class CapacityAndKeys(ServicerCase):
    """One browser per runtime, and no key on the wire or in the audit."""

    def test_second_live_order_gets_capacity(self):
        self.apply(CTRL)
        self.assertEqual(self.refused(self.apply, CTRL, proto_order("s2")), CAPACITY)
        self.assertEqual(self.refused(self.apply, OP, proto_order("s2")), CAPACITY)

    def test_running_lifecycle_pipeline_is_capacity(self):
        self.blocked = True
        self.assertEqual(self.refused(self.apply, CTRL), CAPACITY)
        self.assertEqual(self.handles, [])

    def test_keys_never_leave_through_status_or_audit(self):
        self.apply(CTRL)
        self.handles[0].states = {1: {"running": False, "progressing": False, "code": 255}}
        wire = (self.get(CTRL).SerializeToString() + self.list(CTRL).SerializeToString()
                + self.stop(CTRL).SerializeToString())
        record = repr(self.audits)
        for secret in (KEY_A, KEY_B, CTRL):
            self.assertNotIn(secret.encode(), wire)
            self.assertNotIn(secret, record)


class Rule7Audit(ServicerCase):
    def test_accepted_and_refused_decisions_are_logged(self):
        self.apply(CTRL, proto_order(generation=2))
        self.refused(self.apply, OTHER, proto_order(generation=2))
        self.refused(self.apply, OBS, proto_order("s9"))
        self.assertEqual(self.audits, [
            ("principal-controller", condell_render.APPLY, "s1", 2, "accepted"),
            ("principal-other", condell_render.APPLY, "s1", 2, "stream-claimed"),
            ("principal-obs", condell_render.APPLY, "s9", 1, "permission-denied"),
        ])


if __name__ == "__main__":
    unittest.main()
