"""Socket-free live-profile tests: control.Handler is served through an in-memory connection.

The loopback-socket variants live in test/integration/live_profile_http.py.
"""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from inprocess_transport import HTTPError, InProcessServer, Request, open_url
import test_control_server_handler as croccante
import test_control_server as base
from test_live_profile import DEFAULT_PROFILE, MATCHING

control = base.control


class LiveProfileHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        control.METRICS = control.Metrics(Path(self.temp.name) / "runtime-metrics.json")
        token_file = Path(self.temp.name) / "control-token"
        token_file.write_text("api-secret\n")
        self.previous_token = control.CONTROL_TOKEN_FILE
        control.CONTROL_TOKEN_FILE = token_file
        self.previous_manager = control.MANAGER
        self.previous_recorder = control.RECORDER
        control.RECORDER = base.FakeRecording()
        self.server = InProcessServer(control.Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        control.CONTROL_TOKEN_FILE = self.previous_token
        control.MANAGER = self.previous_manager
        control.RECORDER = self.previous_recorder
        self.temp.cleanup()

    def use(self, live):
        control.MANAGER = control.LifecycleManager(
            control.StateStore(Path(self.temp.name)),
            base.FakePipeline([]),
            base.FakeCroccante([]),
            start_monitor=False,
            live_profile=live,
        )

    def get(self, path, token="api-secret"):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            with open_url(Request(f"{self.origin}{path}", headers=headers)) as response:
                return response.status, response.read().decode()
        except HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def test_published_profile_is_authenticated_program_scoped_and_self_consistent(self):
        self.use(control.configured_live_profile({}))
        self.assertEqual(self.get(control.LIVE_PROFILE_PATH, token="")[0], 401)
        self.assertEqual(self.get(control.LIVE_PROFILE_PATH, token="wrong")[0], 401)
        self.assertEqual(self.get("/v1/programs/other-program/live-profile")[0], 404)
        status, text = self.get(control.LIVE_PROFILE_PATH)
        self.assertEqual(status, 200)
        document = json.loads(text)
        self.assertEqual(
            document,
            {
                "contractVersion": 1,
                "programId": "test-program",
                "profile": DEFAULT_PROFILE,
                "checksum": control.profile_checksum(DEFAULT_PROFILE),
            },
        )
        self.assertRegex(document["checksum"], r"^[0-9a-f]{64}$")
        _, metrics = self.get(control.METRICS_PATH)
        self.assertIn('alana_live_profile_state{state="published"} 1', metrics)
        self.assertIn('alana_http_requests_total{method="GET",route="live_profile",status_class="2xx"} 1', metrics)
        self.assertIn('alana_http_requests_total{method="GET",route="live_profile",status_class="4xx"} 3', metrics)

    def test_answers_200_on_software_and_404_on_nvenc_and_vaapi(self):
        self.use(control.configured_live_profile({}))
        status, text = self.get(control.LIVE_PROFILE_PATH)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text)["profile"], DEFAULT_PROFILE)
        for gpu in ({"GPU_TYPE": "NVIDIA"}, {"GPU_TYPE": "INTEL"}, {"VIDEO_ENCODER": "h264_nvenc"}, {"VIDEO_ENCODER": "h264_vaapi"}):
            with self.subTest(gpu=gpu):
                self.use(control.configured_live_profile(gpu))
                self.assertEqual(self.get(control.LIVE_PROFILE_PATH)[0], 404)

    def test_unqualified_answers_404(self):
        self.use(control.configured_live_profile({"VIDEO_ENCODER": "h264_vaapi"}))
        self.assertEqual(self.get(control.LIVE_PROFILE_PATH)[0], 404)
        _, metrics = self.get(control.METRICS_PATH)
        self.assertIn('alana_live_profile_state{state="unqualified"} 1', metrics)

    def test_bound_preparation_over_http_carries_the_checksum(self):
        live = control.configured_live_profile(MATCHING)
        self.use(live)
        body = json.dumps(base.LifecycleTests.filler_payload()).encode()
        request = Request(
            f"{self.origin}{control.FILLER_PATH}filler-v2",
            method="PUT",
            data=body,
            headers={"Authorization": "Bearer api-secret", "Idempotency-Key": "prepare-one", "Content-Type": "application/json"},
        )
        with open_url(request) as response:
            prepared = json.loads(response.read())
        self.assertEqual(prepared["profileChecksum"], live["checksum"])
        status, text = self.get(control.PROGRAM_PATH)
        self.assertEqual(json.loads(text)["pendingFiller"]["profileChecksum"], live["checksum"])
        self.assertNotIn("never-store", text)
        _, metrics = self.get(control.METRICS_PATH)
        self.assertIn('alana_filler_profile_bindings_total{operation="prepare",result="bound"} 1', metrics)


class BoundCroccanteContractTests(unittest.TestCase):
    """A real local HTTP Croccante whose acknowledgement carries an unknown profile key."""

    def setUp(self):
        croccante.CroccanteClientContractTests.setUp(self)

    def tearDown(self):
        croccante.CroccanteClientContractTests.tearDown(self)

    def test_unknown_acknowledged_profile_key_still_binds_on_the_nine_known_keys(self):
        self.overrides["profile"] = {"pixelFormat": "yuv420p"}
        live = control.configured_live_profile(MATCHING)
        manager = control.LifecycleManager(
            control.StateStore(Path(self.temp.name)),
            base.FakePipeline([]),
            self.client,
            start_monitor=False,
            live_profile=live,
        )
        payload = base.LifecycleTests.filler_payload(command="prepare-nine")
        with redirect_stdout(StringIO()):
            status, prepared = manager.prepare_filler("filler-v9", "prepare-nine", payload)
        self.assertEqual(status, 200)
        self.assertTrue(prepared["ready"])
        self.assertEqual(prepared["profileChecksum"], live["checksum"])
        self.assertEqual(base.unrecognized_count("filler_profile", "unknown_field"), 1)
        self.assertEqual(self.requests[0][3], payload)

if __name__ == "__main__":
    unittest.main()
