"""condell_render: holder, lease, fencing, capacity, redaction and the lifecycle gate.

The launcher, clock and Authorizer are fakes; nothing starts a process or touches
the network or filesystem (the vectors are read through condell_auth)."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import condell_auth  # noqa: E402
import condell_render as cr  # noqa: E402

VECTORS = condell_auth.load_vectors(ROOT / "test" / "fixtures" / "condell-pat-vectors.json")
CTRL, OTHER, OP, OBS = "fixture-pat-controller", "fixture-pat-other", "fixture-pat-operator", "fixture-pat-publish"
KEY_A, KEY_B = "pat-secret-croccante-KEY", "pat-secret-copacabana-KEY"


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


def order(generation=1, lease=60, outputs=None, **render):
    spec = {"source": {"kind": "web", "url": "http://page.test/a"}, "width": 1280, "height": 720,
            "fps": 25, "videoKbps": 3000, "audioKbps": 96}
    spec.update(render)
    return {
        "generation": generation,
        "leaseSeconds": lease,
        "render": spec,
        "outputs": outputs
        if outputs is not None
        else [
            {"id": "croccante", "url": "rtmp://croccante.test/live", "key": KEY_A},
            {"id": "copacabana", "url": "rtmp://copacabana.test/live", "key": KEY_B},
        ],
    }


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.clock.now = 100.0
        self.authorizer = condell_auth.FakeAuthorizer(VECTORS["fixtures"])
        self.handles = []
        self.blocked = False

        def launch(env):
            handle = FakeHandle(env)
            self.handles.append(handle)
            return handle

        self.engine = cr.RenderEngine(self.authorizer, launch, self.clock, lambda: 1_800_000_000.0,
                                      blocked=lambda: self.blocked)

    def reason(self, call, *args):
        with self.assertRaises(cr.CondellError) as caught:
            call(*args)
        return caught.exception


class ApplyTests(EngineCase):
    def test_capabilities_without_auth(self):
        caps = self.engine.capabilities()
        self.assertEqual((caps["roles"], caps["maxStreams"], caps["sourceKinds"]), (["render"], 1, ["web"]))

    def test_order_drives_source_profile_and_targets(self):
        status = self.engine.apply(CTRL, "s1", order())
        env = self.handles[0].env
        self.assertEqual(env["CHANNEL_BROWSER_URL"], "http://page.test/a")
        self.assertEqual((env["RESOLUTION"], env["FPS"]), ("1280x720", "25"))
        self.assertEqual((env["VIDEO_BITRATE"], env["AUDIO_BITRATE"]), ("3000k", "96k"))
        self.assertEqual(env["RTMP_OUTPUTS"],
                         f"rtmp://croccante.test/live/{KEY_A},rtmp://copacabana.test/live/{KEY_B}")
        self.assertEqual(status["holderPrincipalId"], "principal-controller")
        self.assertEqual(status["generation"], 1)

    def test_second_stream_gets_capacity_429(self):
        self.engine.apply(CTRL, "s1", order())
        error = self.reason(self.engine.apply, OTHER, "s2", order())
        self.assertEqual((error.status, error.reason), (429, "capacity"))
        error = self.reason(self.engine.apply, CTRL, "s2", order(2))
        self.assertEqual(error.status, 429)

    def test_lifecycle_pipeline_blocks_render(self):
        self.blocked = True
        self.assertEqual(self.reason(self.engine.apply, CTRL, "s1", order()).status, 429)

    def test_higher_generation_same_principal_replaces(self):
        self.engine.apply(CTRL, "s1", order(1))
        status = self.engine.apply(CTRL, "s1", order(2, videoKbps=4000))
        self.assertTrue(self.handles[0].stopped)
        self.assertEqual(len(self.handles), 2)
        self.assertEqual(status["generation"], 2)
        self.assertEqual(self.handles[1].env["VIDEO_BITRATE"], "4000k")

    def test_fencing(self):
        self.engine.apply(CTRL, "s1", order(5))
        self.assertEqual(self.reason(self.engine.apply, CTRL, "s1", order(4)).reason, "stale-generation")
        self.assertEqual(self.reason(self.engine.apply, CTRL, "s1", order(5, width=640)).reason, "generation-conflict")
        self.engine.apply(CTRL, "s1", order(5))  # identical: idempotent renewal
        self.assertEqual(len(self.handles), 1)
        self.assertFalse(self.handles[0].stopped)

    def test_other_principal_cannot_seize(self):
        self.engine.apply(CTRL, "s1", order(1))
        error = self.reason(self.engine.apply, OTHER, "s1", order(9))
        self.assertEqual((error.status, error.reason), (409, "stream-claimed"))
        self.assertFalse(self.handles[0].stopped)

    def test_takeover_permission_displaces_and_becomes_holder(self):
        self.engine.apply(CTRL, "s1", order(1))
        status = self.engine.apply(OP, "s1", order(1))
        self.assertEqual(status["holderPrincipalId"], "principal-operator")
        self.assertTrue(self.handles[0].stopped)

    def test_publish_pat_cannot_apply(self):
        error = self.reason(self.engine.apply, OBS, "s1", order())
        self.assertEqual((error.status, error.reason), (403, "permission-denied"))
        self.assertEqual(self.handles, [])

    def test_bad_tokens_and_unavailable_authorizer_fail_closed(self):
        self.assertEqual(self.reason(self.engine.apply, "nope", "s1", order()).status, 401)
        self.assertEqual(self.reason(self.engine.apply, "", "s1", order()).status, 401)
        self.authorizer.unavailable = True
        self.assertEqual(self.reason(self.engine.apply, CTRL, "s1", order()).status, 503)
        self.assertEqual(self.handles, [])

    def test_invalid_orders(self):
        bad = [order(0), order(1, lease=5), order(1, lease=4000), order(1, outputs=[]),
               order(1, source={"kind": "radio"}), order(1, width=0), order(1, fps=True),
               order(1, outputs=[{"id": "a", "url": "rtmp://h/l?k=1", "key": "k"}]),
               order(1, outputs=[{"id": "a", "url": "http://h/l", "key": "k"}]),
               order(1, outputs=[{"id": "a", "url": "rtmp://h/l", "key": "k,x"}]),
               order(1, outputs=[{"id": "a", "url": "rtmp://h/l", "keyRef": {"provider": "p"}}]),
               order(1, outputs=[{"id": "a", "url": "rtmp://h/l", "key": "k"}] * 2),
               order(1, outputs=[{"id": "a", "url": "rtmp://h/l", "key": "k"}] * 0 + [
                   {"id": f"o{i}", "url": "rtmp://h/l", "key": "k"} for i in range(21)]),
               "text", {**order(1), "render": "x"},
               order(1, source={"kind": "web", "url": "ftp://x"}),
               order(1, outputs=["x"]),
               order(1, outputs=[{"id": "-bad", "url": "rtmp://h/l", "key": "k"}]),
               ]
        for item in bad:
            with self.subTest(str(item)[:60]):
                self.assertEqual(self.reason(self.engine.apply, CTRL, "s1", item).status, 400)
        self.assertEqual(self.reason(self.engine.apply, CTRL, "-bad", order()).status, 400)
        self.assertEqual(self.handles, [])


class LifeCycleTests(EngineCase):
    def test_lease_expiry_stops_render(self):
        self.engine.apply(CTRL, "s1", order(lease=30))
        self.clock.now += 29
        self.engine.expire()
        self.assertFalse(self.handles[0].stopped)
        self.clock.now += 1
        self.engine.expire()
        self.assertTrue(self.handles[0].stopped)
        self.assertIsNone(self.engine.get(CTRL, "s1"))
        self.engine.apply(OTHER, "s2", order())  # the slot is free again

    def test_renewal_extends_lease(self):
        self.engine.apply(CTRL, "s1", order(lease=30))
        self.clock.now += 20
        self.engine.apply(CTRL, "s1", order(lease=30))
        self.clock.now += 20
        self.engine.expire()
        self.assertFalse(self.handles[0].stopped)

    def test_delete_with_fencing_and_holder(self):
        self.engine.apply(CTRL, "s1", order(3))
        self.assertEqual(self.reason(self.engine.stop, OTHER, "s1", 3).reason, "stream-claimed")
        self.assertEqual(self.reason(self.engine.stop, CTRL, "s1", 2).reason, "stale-generation")
        self.assertEqual(self.reason(self.engine.stop, CTRL, "s1", None).status, 400)
        self.assertEqual(self.engine.stop(CTRL, "s1", 3)["state"], "EXPIRED")
        self.assertTrue(self.handles[0].stopped)
        self.assertEqual(self.engine.stop(CTRL, "s1", 3)["state"], "EXPIRED")  # no claim: no-op

    def test_get_and_list_scope(self):
        self.engine.apply(CTRL, "s1", order())
        self.assertEqual(self.engine.get(CTRL, "s1")["streamId"], "s1")
        self.assertIsNone(self.engine.get(CTRL, "other"))
        self.assertEqual(self.reason(self.engine.get, OTHER, "s1").status, 403)
        self.assertEqual(len(self.engine.list(CTRL)["streams"]), 1)
        self.assertEqual(self.engine.list(OTHER)["streams"], [])
        self.assertEqual(self.reason(self.engine.list, OTHER, True).status, 403)
        self.assertEqual(len(self.engine.list(OP, True)["streams"]), 1)

    def test_expire_all_without_claim_and_empty_key_redaction(self):
        self.engine.expire_all()
        self.assertEqual(cr.redact("abc", ["", "b"]), "a[redacted]c")

    def test_takeover_check_fails_closed_when_authorizer_goes_down(self):
        self.engine.apply(CTRL, "s1", order(1))
        real = self.authorizer.authorize

        def flaky(token, permission):
            if permission == cr.TAKEOVER:
                raise condell_auth.AuthorizerUnavailable("down")
            return real(token, permission)

        self.authorizer.authorize = flaky
        error = self.reason(self.engine.apply, OTHER, "s1", order(2))
        self.assertEqual((error.status, error.reason), (503, "authorizer-unavailable"))
        self.assertFalse(self.handles[0].stopped)

    def test_expire_all(self):
        self.engine.apply(CTRL, "s1", order())
        self.engine.expire_all()
        self.assertTrue(self.handles[0].stopped)


class TargetIsolationTests(EngineCase):
    def test_one_failing_target_is_reported_without_the_key(self):
        self.engine.apply(CTRL, "s1", order())
        self.handles[0].states = {
            1: {"running": False, "progressing": False, "code": 1},
            2: {"running": True, "progressing": True, "code": None},
        }
        status = self.engine.get(CTRL, "s1")
        by_id = {o["id"]: o for o in status["outputs"]}
        self.assertEqual(by_id["croccante"], {"id": "croccante", "state": "FAILED", "lastError": "exited code=1"})
        self.assertEqual(by_id["copacabana"]["state"], "LIVE")
        self.assertEqual(status["state"], "LIVE")
        self.assertFalse(self.handles[0].stopped)
        rendered = repr(status) + repr(self.engine.list(CTRL))
        self.assertNotIn(KEY_A, rendered)
        self.assertNotIn(KEY_B, rendered)

    def test_all_failed_and_waiting_states(self):
        self.engine.apply(CTRL, "s1", order())
        self.assertEqual(self.engine.get(CTRL, "s1")["state"], "ACCEPTED")
        self.handles[0].states = {1: {"running": True, "progressing": False, "code": None},
                                  2: {"running": False, "progressing": False, "code": 2}}
        self.assertEqual(self.engine.get(CTRL, "s1")["state"], "WAITING_FOR_SIGNAL")
        self.handles[0].states[1] = {"running": False, "progressing": False, "code": 7}
        self.assertEqual(self.engine.get(CTRL, "s1")["state"], "FAILED")

    def test_redact(self):
        self.assertEqual(cr.redact(f"boom {KEY_A}", [KEY_A]), "boom [redacted]")


class GateTests(unittest.TestCase):
    def test_lifecycle_adapter_predicate(self):
        self.assertTrue(cr.lifecycle_adapter_enabled("prog"))
        for value in ("", "  ", None):
            self.assertFalse(cr.lifecycle_adapter_enabled(value))

    def test_launcher_environment_is_pure(self):
        source = cr.validate_order("s", order())
        before = copy.deepcopy(source)
        cr.launcher_environment(source)
        self.assertEqual(source, before)


if __name__ == "__main__":
    unittest.main()


class MultiStreamTests(EngineCase):
    """ALANA_MAX_STREAMS > 1: one claim and one isolated render slot per stream."""

    def setUp(self):
        super().setUp()
        self.engine.max_streams = 2

    def test_max_streams_is_read_from_the_environment(self):
        self.assertEqual(cr.configured_max_streams({}), 1)
        self.assertEqual(cr.configured_max_streams({"ALANA_MAX_STREAMS": "2"}), 2)
        for invalid in ("", "0", "-1", "two", "1.5"):
            self.assertEqual(cr.configured_max_streams({"ALANA_MAX_STREAMS": invalid}), 1, invalid)
        self.assertEqual(cr.configured_max_streams({"ALANA_MAX_STREAMS": "999"}), cr.MAX_STREAMS_CEILING)

    def test_capabilities_advertise_max_streams(self):
        self.assertEqual(self.engine.capabilities()["maxStreams"], 2)
        engine = cr.RenderEngine(self.authorizer, lambda env: FakeHandle(env), self.clock, max_streams=3)
        self.assertEqual(engine.capabilities()["maxStreams"], 3)

    def test_admits_n_streams_and_refuses_the_next_with_capacity(self):
        self.engine.apply(CTRL, "program-a", order())
        self.engine.apply(CTRL, "program-b", order())
        self.assertEqual(len(self.handles), 2)
        self.assertEqual(self.reason(self.engine.apply, CTRL, "program-c", order()).reason, "capacity")
        self.assertEqual(len(self.handles), 2)
        self.assertFalse(any(h.stopped for h in self.handles))
        # A held stream still renews at capacity.
        self.engine.apply(CTRL, "program-a", order())
        self.assertEqual(len(self.handles), 2)
        listed = self.engine.list(CTRL)["streams"]
        self.assertEqual([s["streamId"] for s in listed], ["program-a", "program-b"])

    def test_a_freed_slot_admits_the_next_stream(self):
        self.engine.apply(CTRL, "program-a", order())
        self.engine.apply(CTRL, "program-b", order())
        self.engine.stop(CTRL, "program-a", 1)
        self.assertTrue(self.handles[0].stopped)
        self.assertFalse(self.handles[1].stopped)
        self.engine.apply(CTRL, "program-c", order())
        self.assertEqual(self.handles[2].env["ALANA_SLOT"], "0")
        self.assertIsNone(self.engine.get(CTRL, "program-a"))
        self.assertEqual(self.engine.get(CTRL, "program-b")["streamId"], "program-b")

    def test_leases_expire_per_stream(self):
        self.engine.apply(CTRL, "program-a", order(lease=30))
        self.engine.apply(CTRL, "program-b", order(lease=120))
        self.clock.now += 60
        self.engine.expire()
        self.assertEqual([h.stopped for h in self.handles], [True, False])
        self.assertEqual([s["streamId"] for s in self.engine.list(CTRL)["streams"]], ["program-b"])
        self.engine.expire_all()
        self.assertTrue(self.handles[1].stopped)

    def test_slots_isolate_environment_and_paths(self):
        self.engine.apply(CTRL, "program-a", order())
        self.engine.apply(CTRL, "program-b", order())
        first, second = (h.env for h in self.handles)
        self.assertEqual(
            {k: first[k] for k in cr.slot_environment(0)},
            {"ALANA_SLOT": "0", "ALANA_SLOT_DIR": "/tmp", "DISPLAY_NUM": ":98", "PULSE_SINK_NAME": "stream_out",
             "CHROME_DEVTOOLS_PORT": "9222", "RTMP_FANOUT_BASE_PORT": "23000"},
        )
        self.assertEqual(
            {k: second[k] for k in cr.slot_environment(1)},
            {"ALANA_SLOT": "1", "ALANA_SLOT_DIR": "/tmp/alana-slot-1", "DISPLAY_NUM": ":99",
             "PULSE_SINK_NAME": "stream_out_1", "CHROME_DEVTOOLS_PORT": "9223", "RTMP_FANOUT_BASE_PORT": "23100"},
        )
        for key in cr.slot_environment(0):
            self.assertNotEqual(first[key], second[key], key)
        # Fan-out ports never overlap: each slot holds up to MAX_OUTPUTS ports above its base.
        self.assertGreater(cr.SLOT_FANOUT_STRIDE, cr.MAX_OUTPUTS)
        # The order's own environment is untouched by the slot.
        self.assertEqual(first["RTMP_OUTPUTS"], second["RTMP_OUTPUTS"].replace("program-b", "program-a"))

    def test_a_new_generation_keeps_one_slot_per_stream(self):
        self.engine.apply(CTRL, "program-a", order())
        self.engine.apply(CTRL, "program-b", order())
        self.engine.apply(CTRL, "program-b", order(generation=2, videoKbps=4000))
        self.assertTrue(self.handles[1].stopped)
        self.assertEqual(self.handles[2].env["ALANA_SLOT"], "1")

    def test_a_higher_generation_that_changes_nothing_keeps_the_render_running(self):
        # The controller raises the generation when another role's order changes (a destination added downstream).
        self.engine.apply(CTRL, "s1", order(1))
        status = self.engine.apply(CTRL, "s1", order(2, lease=90))
        self.assertEqual(status["generation"], 2)
        self.assertEqual(len(self.handles), 1)
        self.assertFalse(self.handles[0].stopped)
        # The new generation is the held one: the old is stale, and the same one renews.
        self.assertEqual(self.reason(self.engine.apply, CTRL, "s1", order(1)).reason, "stale-generation")
        self.engine.apply(CTRL, "s1", order(2, lease=90))
        self.assertEqual(len(self.handles), 1)

    def test_the_lifecycle_gate_still_refuses_a_new_stream(self):
        self.blocked = True
        self.assertEqual(self.reason(self.engine.apply, CTRL, "program-a", order()).reason, "capacity")
