from unittest import mock
import importlib.util
import json
import os
import ast
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch
from pathlib import Path


os.environ.setdefault("PROGRAM_ID", "test-program")
spec = importlib.util.spec_from_file_location(
    "alana_control", Path(__file__).parents[1] / "control-server.py"
)
control = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(control)

TEST_DESTINATION_SELECTION = {
    "version": "destinations-v1",
    "destinations": [
        {
            "id": "primary",
            "secretId": "broadcast/test/primary",
            "versionId": "version-1",
        }
    ],
}


def unrecognized_count(boundary, kind):
    key = (
        "alana_unrecognized_input_total",
        (("boundary", boundary), ("kind", kind)),
    )
    return control.METRICS.counters.get(key, 0)


# The live profile these tests run under; it equals LifecycleTests.filler_payload()'s profile.
LIVE_PROFILE = control.configured_live_profile({"AUDIO_BITRATE": "160k"})
FILLER_PROFILE = {
    "width": 1920,
    "height": 1080,
    "fps": 30,
    "videoBitrate": "6000k",
    "audioRate": 48000,
    "audioChannels": 2,
    "audioBitrate": "160k",
    "gop": 60,
    "loopSeconds": 10,
}


def ready_filler(version="filler-v1", source="source-one", **changes):
    """A prepared filler as Alana stores it once Croccante's acknowledgement is bound to the live profile."""
    return {
        "version": version,
        "status": "ready",
        "ready": True,
        "configurationDigest": "fixture",
        "sourceId": source,
        "sourceSha256": "a" * 64,
        "artifactSha256": "b" * 64,
        "profile": dict(FILLER_PROFILE),
        "preparedAt": "2026-08-24T00:00:00Z",
        "requestedSource": [source, "a" * 64],
        **changes,
    }


class FakePipeline:
    def __init__(self, events, *, running=False, ready=True):
        self.events = events
        self.is_running = running
        self.is_ready = ready
        self.tape = False

    def running(self):
        return self.is_running

    def start(self, tape=False):
        if self.is_running:
            return
        self.events.append("pipeline:start-tape" if tape else "pipeline:start")
        self.is_running = True
        self.tape = tape

    def ready(self):
        return self.is_running and self.is_ready

    def status(self):
        return {"pipelineProcessHealthy": self.is_running}

    def stop(self):
        self.events.append("pipeline:stop")
        self.is_running = False
        self.tape = False


class FakeRecording:
    def __init__(self):
        self.state = {"enabled": True, "state": "idle", "operationId": None}
        self.commands = {}

    def status(self):
        return dict(self.state)

    def final_artifact(self):
        path = getattr(self, "artifact_path", None)
        if path is None or self.state.get("state") != "complete":
            return None
        return path, {"finalizedAt": "2026-11-12T10:00:00Z"}

    def command(self, action, key):
        prior = self.commands.get(key)
        if prior:
            return prior[0], {**self.state, "commandResult": {**prior[1], "duplicate": True}}
        if action == "start":
            self.state = {
                "enabled": True,
                "state": "active",
                "operationId": "a" * 16,
                "segmentCount": 0,
                "bytes": 0,
                "droppedFrames": 0,
                "errors": 0,
                "restarts": 0,
                "finalizationState": "not-requested",
            }
            status, result = 202, "accepted"
        else:
            self.state = {
                **self.state,
                "state": "complete",
                "finalizationState": "verified",
                "finalSha256": "b" * 64,
            }
            status, result = 200, "complete"
        record = {"action": action, "status": status, "result": result}
        self.commands[key] = (status, record)
        return status, {**self.state, "commandResult": record}


class FakeCroccante:
    def __init__(self, events, answers=None, prepare_answers=None, status_answers=None):
        self.events = events
        self.answers = list(answers or [])
        self.prepare_answers = list(prepare_answers or [])
        self.status_answers = list(status_answers or [])

    def command(
        self,
        action,
        key,
        sequence,
        filler_version=None,
        destination_selection=None,
    ):
        self.events.append(f"croccante:{action}")
        if self.answers:
            return self.answers.pop(0)
        metadata = (
            control.destination_metadata(destination_selection)
            if destination_selection is not None
            else None
        )
        return {
            "accepted": True,
            "requestedState": f"{action}ed",
            "actualState": f"{action}ed",
            **({"fillerVersion": filler_version} if action == "start" else {}),
            **(
                {
                    "destinationConfiguration": metadata,
                    "destinations": [
                        {
                            "id": item["id"],
                            "mode": "waiting-for-publisher",
                            "supervisorHealthy": True,
                            "publisherProcessHealthy": False,
                        }
                        for item in destination_selection["destinations"]
                    ],
                }
                if metadata and destination_selection
                else {}
            ),
        }

    def reload_destinations(self, version, key, selection):
        self.events.append(f"croccante:reload:{version}")
        return 200, {
            "accepted": True,
            **control.destination_metadata(selection),
            "result": "validated",
        }

    def status(self):
        if self.status_answers:
            return self.status_answers.pop(0)
        return 200, {
            "requestedState": "started",
            "actualState": "started",
            "destinationConfiguration": control.destination_metadata(
                TEST_DESTINATION_SELECTION
            ),
        }

    def prepare(self, version, key, payload):
        self.events.append(f"croccante:prepare:{version}")
        if self.prepare_answers:
            return self.prepare_answers.pop(0)
        return 200, {
            "version": version,
            "status": "ready",
            "ready": True,
            "sourceId": payload["source"]["id"],
            "sourceSha256": payload["source"]["sha256"],
            "artifactSha256": "b" * 64,
            "profile": payload["profile"],
            "preparedAt": "2026-08-24T00:00:00Z",
        }

    def filler_status(self, version):
        self.events.append(f"croccante:status:{version}")
        if self.status_answers:
            return self.status_answers.pop(0)
        return 200, {
            "version": version,
            "status": "ready",
            "ready": True,
            "sourceId": "source-one",
            "sourceSha256": "a" * 64,
            "artifactSha256": "b" * 64,
            "profile": dict(FILLER_PROFILE),
            "preparedAt": "2026-08-24T00:00:00Z",
        }


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.events = []
        self.store = control.StateStore(Path(self.temp.name))
        control.METRICS = control.Metrics(Path(self.temp.name) / "runtime-metrics.json")
        self.pipeline = FakePipeline(self.events)
        self.croccante = FakeCroccante(self.events)
        self.manager = control.LifecycleManager(
            self.store,
            self.pipeline,
            self.croccante,
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        self.manager.state["pendingFiller"] = ready_filler()
        self.manager._save()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def destination_selection():
        return json.loads(json.dumps(TEST_DESTINATION_SELECTION))

    @staticmethod
    def filler_payload(command="prepare-one", source="source-one"):
        return {
            "commandId": command,
            "source": {
                "id": source,
                "sha256": "a" * 64,
                "downloadUrl": "https://signed.example/private?token=never-store",
            },
            "profile": {
                "width": 1920,
                "height": 1080,
                "fps": 30,
                "videoBitrate": "6000k",
                "audioRate": 48000,
                "audioChannels": 2,
                "audioBitrate": "160k",
                "gop": 60,
                "loopSeconds": 10,
            },
        }

    def test_start_waits_for_pipeline_before_croccante(self):
        status, body = self.manager.command(
            "start", "start-one", 1, self.destination_selection()
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.events, ["pipeline:start", "croccante:start"])
        self.assertEqual(body["actualState"], "running")
        self.assertTrue(body["readiness"])
        self.assertEqual(body["activeFiller"]["version"], "filler-v1")
        self.assertIsNone(body["pendingFiller"])

    def test_stop_acknowledgement_precedes_pipeline_teardown(self):
        self.manager.command("start", "start-one", 1, self.destination_selection())
        self.events.clear()
        status, body = self.manager.command("stop", "stop-one", 2)
        self.assertEqual(status, 200)
        self.assertEqual(self.events, ["croccante:stop", "pipeline:stop"])
        self.assertEqual(body["actualState"], "stopped")

    def test_duplicate_command_is_idempotent(self):
        first = self.manager.command("start", "same-key", 1, self.destination_selection())
        duplicate = self.manager.command(
            "start", "same-key", 1, self.destination_selection()
        )
        self.assertEqual(first[0], 200)
        self.assertEqual(duplicate[0], 200)
        self.assertTrue(duplicate[1]["commandResult"]["duplicate"])
        self.assertEqual(self.events.count("pipeline:start"), 1)
        self.assertEqual(self.events.count("croccante:start"), 1)

    def test_start_fails_closed_until_exact_filler_is_ready(self):
        self.manager.state["pendingFiller"] = {
            "version": "filler-v2",
            "status": "preparing",
            "ready": False,
        }
        status, body = self.manager.command(
            "start", "start-unready", 1, self.destination_selection()
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["commandResult"]["result"], "filler-not-ready")
        self.assertEqual(self.events, [])

    def test_prepare_is_idempotent_and_precedes_bound_start(self):
        self.manager.state["pendingFiller"] = None
        payload = self.filler_payload()
        first = self.manager.prepare_filler("filler-v2", "prepare-one", payload)
        duplicate = self.manager.prepare_filler("filler-v2", "prepare-one", payload)
        self.assertEqual(first[0], 200)
        self.assertEqual(duplicate[0], 200)
        self.assertTrue(duplicate[1]["duplicate"])
        self.assertEqual(self.events, ["croccante:prepare:filler-v2"])
        status, body = self.manager.command(
            "start", "start-two", 1, self.destination_selection()
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            self.events,
            ["croccante:prepare:filler-v2", "pipeline:start", "croccante:start"],
        )
        self.assertEqual(body["croccanteAcknowledgement"]["fillerVersion"], "filler-v2")

    def test_version_conflict_is_rejected_without_downstream_side_effect(self):
        self.manager.state["pendingFiller"] = None
        self.manager.prepare_filler("filler-v2", "prepare-one", self.filler_payload())
        changed = self.filler_payload(command="prepare-two", source="source-two")
        status, body = self.manager.prepare_filler("filler-v2", "prepare-two", changed)
        self.assertEqual(status, 409)
        self.assertEqual(body["reason"], "version-conflict")
        self.assertEqual(self.events.count("croccante:prepare:filler-v2"), 1)

    def test_active_filler_is_immutable_while_next_version_prepares(self):
        self.manager.command("start", "start-one", 1, self.destination_selection())
        payload = self.filler_payload(command="prepare-two", source="source-two")
        status, _ = self.manager.prepare_filler("filler-v2", "prepare-two", payload)
        self.assertEqual(status, 200)
        view = self.manager.view()
        self.assertEqual(view["activeFiller"]["version"], "filler-v1")
        self.assertEqual(view["pendingFiller"]["version"], "filler-v2")
        self.manager.command("stop", "stop-one", 2)
        view = self.manager.view()
        self.assertIsNone(view["activeFiller"])
        self.assertEqual(view["pendingFiller"]["version"], "filler-v2")

    def test_failed_preparation_is_visible_and_retryable(self):
        self.manager.state["pendingFiller"] = None
        self.croccante.prepare_answers = [
            (502, {"version": "filler-v2", "status": "failed", "ready": False, "error": "unavailable-or-invalid-response"}),
            (
                200,
                {
                    "version": "filler-v2",
                    "status": "ready",
                    "ready": True,
                    "sourceId": "source-one",
                    "sourceSha256": "a" * 64,
                    "artifactSha256": "b" * 64,
                    "profile": dict(FILLER_PROFILE),
                    "preparedAt": "2026-08-24T00:00:00Z",
                },
            ),
        ]
        payload = self.filler_payload()
        first = self.manager.prepare_filler("filler-v2", "prepare-one", payload)
        second = self.manager.prepare_filler("filler-v2", "prepare-one", payload)
        self.assertEqual(first[0], 502)
        self.assertEqual(second[0], 200)
        self.assertEqual(self.events.count("croccante:prepare:filler-v2"), 2)

    def test_restart_reconciles_pending_preparation_without_download_material(self):
        self.manager.state["pendingFiller"] = {
            "version": "filler-v2",
            "status": "failed",
            "ready": False,
            "configurationDigest": "safe-digest",
            "requestedSource": ["source-one", "a" * 64],
        }
        self.manager._save()
        recovered_events = []
        recovered = control.LifecycleManager(
            self.store,
            FakePipeline(recovered_events),
            FakeCroccante(recovered_events),
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        recovered.reconcile_once()
        self.assertEqual(recovered_events, ["croccante:status:filler-v2"])
        self.assertTrue(recovered.view()["pendingFiller"]["ready"])

    def test_reused_key_for_different_command_is_rejected(self):
        self.manager.command("start", "same-key", 1, self.destination_selection())
        status, body = self.manager.command("stop", "same-key", 2)
        self.assertEqual(status, 409)
        self.assertIn("already used", body["error"])

    def test_old_sequence_is_rejected(self):
        self.manager.command("start", "one", 5, self.destination_selection())
        status, _ = self.manager.command("stop", "two", 4)
        self.assertEqual(status, 409)

    def test_failed_stop_keeps_pipeline_and_retries_before_teardown(self):
        self.manager.command("start", "start", 1, self.destination_selection())
        self.croccante.answers = [
            {"accepted": False, "error": "unavailable"},
            {"accepted": True, "requestedState": "stopped"},
        ]
        self.events.clear()
        status, body = self.manager.command("stop", "stop", 2)
        self.assertEqual(status, 502)
        self.assertTrue(self.pipeline.running())
        self.assertEqual(body["actualState"], "degraded")
        self.assertEqual(self.events, ["croccante:stop"])
        self.manager.reconcile_once()
        self.assertEqual(self.events, ["croccante:stop", "croccante:stop", "pipeline:stop"])
        self.assertEqual(self.manager.view()["actualState"], "stopped")

    def test_running_tape_survives_reconcile_ticks_while_stop_is_requested(self):
        # gaulatti/alana#33: the normal state while taping is requestedState "stopped".
        self.pipeline.start(tape=True)
        self.assertEqual(self.manager.state.get("requestedState"), "stopped")
        self.events.clear()
        for _ in range(5):
            self.manager.reconcile_once()
        self.assertTrue(self.pipeline.running())
        self.assertNotIn("pipeline:stop", self.events)

    def test_stop_without_tape_still_stops_the_pipeline_on_reconcile(self):
        self.pipeline.start(tape=False)
        self.events.clear()
        self.manager.reconcile_once()
        self.assertFalse(self.pipeline.running())
        self.assertEqual(self.events, ["pipeline:stop"])

    def test_publisher_drop_recovers_without_stop_command(self):
        self.manager.command("start", "start", 1, self.destination_selection())
        self.events.clear()
        self.pipeline.is_running = False
        self.manager.reconcile_once()
        self.assertEqual(self.events, ["pipeline:start"])
        self.assertEqual(self.manager.view()["actualState"], "running")

    def test_restart_recovers_persisted_running_request(self):
        self.manager.command("start", "start", 1, self.destination_selection())
        recovered_events = []
        recovered = control.LifecycleManager(
            self.store,
            FakePipeline(recovered_events, running=False),
            FakeCroccante(recovered_events),
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        recovered.reconcile_once()
        self.assertEqual(recovered_events, ["pipeline:start"])
        self.assertEqual(recovered.view()["actualState"], "running")

    def test_restart_retries_persisted_stop_before_marking_stopped(self):
        self.manager.command("start", "start", 1, self.destination_selection())
        self.croccante.answers = [{"accepted": False, "error": "unavailable"}]
        self.manager.command("stop", "stop", 2)
        recovered_events = []
        recovered = control.LifecycleManager(
            self.store,
            FakePipeline(recovered_events, running=False),
            FakeCroccante(recovered_events),
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        recovered.reconcile_once()
        self.assertEqual(recovered_events, ["croccante:stop"])
        self.assertEqual(recovered.view()["actualState"], "stopped")

    def test_state_and_command_records_never_store_key_or_token(self):
        secret = "never-persist-this-secret"
        self.manager.command("start", secret, 1, self.destination_selection())
        self.manager.prepare_filler("filler-v2", "prepare-two", self.filler_payload(command="prepare-two"))
        persisted = "".join(
            path.read_text() for path in Path(self.temp.name).rglob("*.json")
        )
        self.assertNotIn(secret, persisted)
        self.assertNotIn(secret, json.dumps(self.manager.view()))
        self.assertNotIn("token=never-store", persisted)
        self.assertNotIn("downloadUrl", persisted)

    def test_public_state_redacts_pending_downstream_key(self):
        self.croccante.answers = [{"accepted": False, "error": "unavailable"}]
        self.manager.command(
            "start", "start-secret", 1, self.destination_selection()
        )
        pending = self.manager.view()["pendingCroccante"]
        self.assertEqual(pending["action"], "start")
        self.assertEqual(pending["sequence"], 1)
        self.assertEqual(pending["fillerVersion"], "filler-v1")
        self.assertEqual(pending["destinationVersion"], "destinations-v1")
        self.assertEqual(pending["destinationCount"], 1)
        self.assertEqual(pending["destinationIds"], ["primary"])
        self.assertNotIn("key", pending)
        self.assertNotIn("secretId", json.dumps(pending))

    def test_destination_selection_validation_is_bounded_and_exact(self):
        one = self.destination_selection()
        self.assertEqual(control.parse_destination_selection(one), one)
        many = {
            "version": "destinations-v20",
            "destinations": [
                {
                    "id": f"destination-{index}",
                    "secretId": f"broadcast/test/{index}",
                    "versionId": f"version-{index}",
                }
                for index in range(20)
            ],
        }
        self.assertEqual(
            len(control.parse_destination_selection(many)["destinations"]), 20
        )
        for invalid in (
            {"version": "destinations-empty", "destinations": []},
            {"version": "destinations-many", "destinations": many["destinations"] * 2},
            {
                "version": "destinations-duplicate",
                "destinations": one["destinations"] * 2,
            },
            {"version": "destinations-missing-secret", "destinations": [{"id": "primary", "versionId": "v1"}]},
            {"destinations": one["destinations"]},
            {**one, "version": "bad version"},
            {"version": "destinations-bad-secret", "destinations": [{**one["destinations"][0], "secretId": "no spaces"}]},
        ):
            with self.assertRaises(ValueError):
                control.parse_destination_selection(invalid)
        with self.assertRaises(ValueError):
            control.parse_destination_selection(one, expected_version="destinations-v2")

    def test_destination_selection_ignores_and_counts_unknown_fields(self):
        one = self.destination_selection()
        extended = {
            **one,
            "label": "never-forwarded",
            "destinations": [{**one["destinations"][0], "url": "rtmp://secret"}],
        }
        with patch("builtins.print") as printed:
            self.assertEqual(control.parse_destination_selection(extended), one)
        self.assertEqual(
            unrecognized_count("destinations_start", "unknown_field"), 2
        )
        logged = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("boundary=destinations_start kind=unknown_field keys=label", logged)
        self.assertIn("keys=url", logged)
        self.assertNotIn("rtmp://secret", logged)
        self.assertNotIn("never-forwarded", logged)

    def test_unknown_key_log_is_truncated_and_capped(self):
        names = [f"field{index:02d}" for index in range(12)] + ["x" * 90, "bad key!"]
        with patch("builtins.print") as printed:
            control.note_unrecognized("filler_profile", "unknown_field", names)
        line = printed.call_args.args[0]
        self.assertIn("keys=bad?key?,field00,", line)
        self.assertTrue(line.endswith(",+6"))
        self.assertNotIn("x" * 41, line)
        self.assertNotIn("field11", line)

    def test_reload_is_idempotent_and_active_mutation_is_rejected(self):
        selection = self.destination_selection()
        first = self.manager.reload_destinations(
            selection["version"], "reload-one", selection
        )
        duplicate = self.manager.reload_destinations(
            selection["version"], "reload-one", selection
        )
        self.assertEqual(first[0], 200)
        self.assertEqual(duplicate[0], 200)
        self.assertTrue(duplicate[1]["duplicate"])
        self.assertEqual(self.events.count("croccante:reload:destinations-v1"), 1)
        self.manager.command("start", "start-one", 1, selection)
        status, body = self.manager.reload_destinations(
            selection["version"], "reload-two", selection
        )
        self.assertEqual(status, 409)
        self.assertIn("stopped", body["error"])

    def test_changed_selection_on_lifecycle_replay_is_rejected(self):
        selection = self.destination_selection()
        self.manager.command("start", "start-one", 1, selection)
        changed = self.destination_selection()
        changed["destinations"][0]["id"] = "secondary"
        status, body = self.manager.command("start", "start-one", 1, changed)
        self.assertEqual(status, 409)
        self.assertIn("already used", body["error"])

    def test_partial_downstream_rejection_never_reports_running(self):
        self.croccante.answers = [
            {
                "accepted": False,
                "requestedState": "started",
                "actualState": "failed",
                "error": "unexpected-state",
                "destinations": [
                    {
                        "id": "primary",
                        "mode": "failed",
                        "supervisorHealthy": False,
                        "publisherProcessHealthy": False,
                    }
                ],
            }
        ]
        status, body = self.manager.command(
            "start", "start-partial", 1, self.destination_selection()
        )
        self.assertEqual(status, 502)
        self.assertEqual(body["actualState"], "degraded")
        self.assertNotEqual(body["actualState"], "running")

    def test_restart_reconciles_pending_start_without_persisting_references(self):
        self.croccante.answers = [{"accepted": False, "error": "unavailable"}]
        self.manager.command(
            "start", "start-reconcile", 1, self.destination_selection()
        )
        persisted = "".join(
            path.read_text() for path in Path(self.temp.name).rglob("*.json")
        )
        self.assertNotIn("secretId", persisted)
        self.assertNotIn("broadcast/test/primary", persisted)
        recovered = control.LifecycleManager(
            self.store,
            FakePipeline([], running=True),
            FakeCroccante([]),
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        recovered.reconcile_once()
        self.assertEqual(recovered.view()["actualState"], "running")
        self.assertEqual(
            recovered.view()["activeDestinations"]["destinationIds"], ["primary"]
        )

    def test_exact_replay_after_restart_resupplies_unpersisted_references(self):
        self.croccante.answers = [{"accepted": False, "error": "unavailable"}]
        selection = self.destination_selection()
        self.manager.command("start", "start-replay", 1, selection)
        recovered_events = []
        downstream = FakeCroccante(
            recovered_events,
            status_answers=[
                (
                    200,
                    {
                        "requestedState": "stopped",
                        "actualState": "stopped",
                        "destinationConfiguration": None,
                    },
                )
            ],
        )
        recovered = control.LifecycleManager(
            self.store,
            FakePipeline(recovered_events, running=True),
            downstream,
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        recovered.reconcile_once()
        self.assertEqual(recovered.view()["actualState"], "degraded")
        status, body = recovered.command("start", "start-replay", 1, selection)
        self.assertEqual(status, 200)
        self.assertEqual(body["actualState"], "running")
        self.assertEqual(recovered_events, ["croccante:start"])


class TapeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = []
        control.METRICS = control.Metrics(self.root / "runtime-metrics.json")
        self.pipeline = FakePipeline(self.events)
        self.croccante = FakeCroccante(self.events)
        self.manager = control.LifecycleManager(
            control.StateStore(self.root),
            self.pipeline,
            self.croccante,
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        self.manager.state["pendingFiller"] = ready_filler()
        self.manager._save()
        self.recording = FakeRecording()
        self.tape = self.make_tape()

    def make_tape(self):
        tape = control.TapeController(
            lambda: self.manager,
            lambda: self.recording,
            self.root,
            sleep=lambda _: None,
            ready_timeout=1,
        )
        self.manager.tape_active = tape.is_active
        return tape

    def tearDown(self):
        self.temp.cleanup()

    def test_start_is_private_and_records(self):
        status, payload = self.tape.command("start", "tape-1")
        self.assertEqual(status, 202)
        self.assertEqual(self.events, ["pipeline:start-tape"])
        self.assertTrue(payload["tape"]["active"])
        self.assertEqual(payload["recording"]["state"], "active")
        self.assertNotIn("croccante", json.dumps(self.events))

    def test_start_is_refused_while_the_program_is_live(self):
        self.manager.state["requestedState"] = "running"
        status, payload = self.tape.command("start", "tape-1")
        self.assertEqual(status, 409)
        self.assertEqual(payload["commandResult"]["result"], "program-live")
        self.assertEqual(self.events, [])
        self.assertFalse(self.tape.active)

    def test_live_start_is_refused_while_taping(self):
        self.tape.command("start", "tape-1")
        self.events.clear()
        status, payload = self.manager.command(
            "start", "live-1", 1, json.loads(json.dumps(TEST_DESTINATION_SELECTION))
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["commandResult"]["result"], "tape-active")
        self.assertEqual(self.events, [])

    def test_live_start_is_refused_while_a_render_order_holds_the_runtime(self):
        self.manager.render_active = lambda: True
        status, payload = self.manager.command(
            "start", "live-1", 1, json.loads(json.dumps(TEST_DESTINATION_SELECTION))
        )
        self.assertEqual(status, 409)
        self.assertEqual(payload["commandResult"]["result"], "render-active")
        self.assertEqual(self.events, [])

    def test_stop_finalizes_then_tears_the_pipeline_down(self):
        self.tape.command("start", "tape-1")
        status, payload = self.tape.command("stop", "tape-stop-1")
        self.assertEqual(status, 200)
        self.assertEqual(payload["recording"]["state"], "complete")
        self.assertFalse(payload["tape"]["active"])
        self.assertEqual(self.events, ["pipeline:start-tape", "pipeline:stop"])

    def test_commands_are_idempotent_and_keys_not_reusable_across_actions(self):
        first = self.tape.command("start", "tape-1")
        self.events.clear()
        replay = self.tape.command("start", "tape-1")
        self.assertEqual(replay[0], first[0])
        self.assertTrue(replay[1]["commandResult"]["duplicate"])
        self.assertEqual(self.events, [])
        self.assertEqual(self.tape.command("stop", "tape-1")[0], 409)

    def test_stop_without_a_tape_is_rejected(self):
        status, payload = self.tape.command("stop", "tape-stop-1")
        self.assertEqual(status, 409)
        self.assertEqual(payload["commandResult"]["result"], "not-active")

    def test_unready_pipeline_is_torn_down_and_reported(self):
        self.pipeline.is_ready = False
        status, payload = self.tape.command("start", "tape-1")
        self.assertEqual(status, 503)
        self.assertEqual(payload["commandResult"]["result"], "pipeline-not-ready")
        self.assertFalse(payload["tape"]["active"])
        self.assertEqual(self.events, ["pipeline:start-tape", "pipeline:stop"])

    def test_recorder_failure_never_leaves_a_private_pipeline_running(self):
        self.tape.command("start", "tape-1")
        self.recording.state = {**self.recording.state, "state": "failed", "error": "disk-exhausted"}
        view = self.tape.view()
        self.assertFalse(view["tape"]["active"])
        self.assertEqual(self.events[-1], "pipeline:stop")

    def test_active_flag_survives_a_restart(self):
        self.tape.command("start", "tape-1")
        self.assertTrue(self.make_tape().active)


class TapePipelineTests(unittest.TestCase):
    def test_tape_mode_is_private_and_ready_without_publishers(self):
        pipeline = control.SubprocessPipeline()
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(control.subprocess, "Popen", return_value=process) as popen:
            pipeline.start(tape=True)
        self.assertTrue(pipeline.tape)
        self.assertEqual(popen.call_args.kwargs["env"]["TAPE_MODE"], "1")
        with mock.patch.object(control, "pid_alive", return_value=True):
            self.assertTrue(pipeline.ready())
        with mock.patch.object(control, "pid_alive", return_value=False):
            self.assertFalse(pipeline.ready())
        process.pid = 4242
        with mock.patch.object(control.os, "killpg") as killpg:
            pipeline.stop()
        killpg.assert_called_once()
        self.assertFalse(pipeline.tape)

    def test_live_start_keeps_the_environment_and_requires_publishers(self):
        pipeline = control.SubprocessPipeline()
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(control.subprocess, "Popen", return_value=process) as popen:
            pipeline.start()
            pipeline.start()  # already running: no second launch
        self.assertEqual(popen.call_count, 1)
        self.assertIsNone(popen.call_args.kwargs["env"])
        self.assertFalse(pipeline.tape)
        with mock.patch.object(control, "pid_alive", return_value=True), \
                mock.patch.object(control.SubprocessPipeline, "_progressing", return_value=False):
            self.assertFalse(pipeline.ready())


class TapeControllerEdgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = []
        control.METRICS = control.Metrics(self.root / "runtime-metrics.json")
        self.manager = control.LifecycleManager(
            control.StateStore(self.root),
            FakePipeline(self.events),
            FakeCroccante(self.events),
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=LIVE_PROFILE,
        )
        self.recording = FakeRecording()
        self.tape = control.TapeController(
            lambda: self.manager, lambda: self.recording, self.root,
            sleep=lambda _: None, ready_timeout=1,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_second_start_is_rejected_while_a_tape_runs(self):
        self.tape.command("start", "tape-1")
        status, payload = self.tape.command("start", "tape-2")
        self.assertEqual(status, 409)
        self.assertEqual(payload["commandResult"]["result"], "already-active")

    def test_tape_stop_still_tears_the_pipeline_down_after_reconcile_ticks(self):
        # gaulatti/alana#33: the guard leaves the pipeline to the tape, so Tape Stop must still stop it.
        self.tape.command("start", "tape-1")
        self.assertTrue(self.manager.pipeline.running())
        for _ in range(3):
            self.manager.reconcile_once()
        self.assertTrue(self.manager.pipeline.running())
        status, payload = self.tape.command("stop", "tape-2")
        self.assertFalse(self.manager.pipeline.running())
        self.assertIn("pipeline:stop", self.events)
        self.assertFalse(self.tape.active)

    def test_recorder_rejection_tears_down_and_reports_its_reason(self):
        self.recording.command = lambda action, key: (
            507, {**self.recording.state, "commandResult": {"result": "disk-exhausted"}}
        )
        status, payload = self.tape.command("start", "tape-1")
        self.assertEqual(status, 507)
        self.assertEqual(payload["commandResult"]["result"], "disk-exhausted")
        self.assertFalse(self.tape.active)
        self.assertEqual(self.events[-1], "pipeline:stop")

    def test_recorder_rejection_without_a_reason_defaults_to_capture_failed(self):
        self.recording.command = lambda action, key: (503, dict(self.recording.state))
        status, payload = self.tape.command("start", "tape-1")
        self.assertEqual(payload["commandResult"]["result"], "capture-failed")

    def test_tape_accessor_requires_initialization(self):
        control.TAPE = None
        with self.assertRaises(RuntimeError):
            control.tape()


class MainWiringTests(unittest.TestCase):
    def test_main_wires_tape_into_the_lifecycle_and_shuts_down_cleanly(self):
        server = mock.Mock()
        server.serve_forever.side_effect = KeyboardInterrupt
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(control, "STATE_DIR", Path(temp)), \
                mock.patch.object(control.subprocess, "run"), \
                mock.patch.object(control, "StateStore"), \
                mock.patch.object(control, "SubprocessPipeline"), \
                mock.patch.object(control, "CroccanteClient"), \
                mock.patch.object(control, "LifecycleManager") as manager_class, \
                mock.patch.object(control, "RecordingController") as recorder_class, \
                mock.patch.object(control, "build_mcp_endpoint"), \
                mock.patch.object(control, "ThreadingHTTPServer", return_value=server), \
                mock.patch.object(control, "start_condell_server") as condell_server, \
                mock.patch.object(control.signal, "signal"):
            control.main()
            condell_server.assert_called_once_with(control.RENDER)
            self.assertEqual(manager_class.return_value.render_active, control.RENDER.live)
            condell_server.return_value.stop.assert_called_once()
            wired = control.TAPE
            self.assertIs(manager_class.return_value.tape_active.__self__, wired)
            self.assertFalse(wired.is_active())
        recorder_class.return_value.close.assert_called_once()
        server.server_close.assert_called_once()


# The runtime image (Dockerfile, restricted) copies none of these and installs no pip packages.
MCP_RUNTIME_MODULES = (
    "alana_mcp",
    "alana_mcp_auth",
    "alana_mcp_http",
    "alana_mcp_oauth",
    "alana_mcp_tools",
    "alana_pompeii",
    "mcp",
)
ROOT = Path(__file__).parents[1]


def without_modules(*names):
    """Make each named module (and its submodules) fail to import, as in the image."""
    patcher = mock.patch.dict(sys.modules)
    patcher.start()
    for key in list(sys.modules):
        if key.split(".")[0] in names:
            sys.modules[key] = None
    for name in names:
        sys.modules[name] = None
    return patcher


class ImageLayoutTests(unittest.TestCase):
    """The control server must start in the image as built, without the MCP modules or SDK."""

    def run_main(self):
        server = mock.Mock()
        server.serve_forever.side_effect = KeyboardInterrupt
        output = StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(control, "STATE_DIR", Path(temp)), \
                mock.patch.object(control, "METRICS", mock.Mock()), \
                mock.patch.object(control, "MCP_ENDPOINT", "unset"), \
                mock.patch.object(control, "OAUTH_PROXY", "unset"), \
                mock.patch.object(control.subprocess, "run"), \
                mock.patch.object(control, "StateStore"), \
                mock.patch.object(control, "SubprocessPipeline"), \
                mock.patch.object(control, "CroccanteClient"), \
                mock.patch.object(control, "LifecycleManager"), \
                mock.patch.object(control, "RecordingController"), \
                mock.patch.object(control, "ThreadingHTTPServer", return_value=server), \
                mock.patch.object(control, "start_condell_server"), \
                mock.patch.object(control.signal, "signal"), \
                redirect_stdout(output):
            control.main()
            surfaces = (control.MCP_ENDPOINT, control.OAUTH_PROXY)
        server.serve_forever.assert_called_once()
        server.server_close.assert_called_once()
        return surfaces, output.getvalue()

    def test_control_server_imports_with_only_the_image_files(self):
        patcher = without_modules(*MCP_RUNTIME_MODULES)
        self.addCleanup(patcher.stop)
        fresh_spec = importlib.util.spec_from_file_location("alana_control_image", ROOT / "control-server.py")
        fresh = importlib.util.module_from_spec(fresh_spec)
        fresh_spec.loader.exec_module(fresh)
        self.assertIsNone(fresh.MCP_ENDPOINT)
        self.assertIsNone(fresh.OAUTH_PROXY)
        self.assertIn("/mcp", fresh.PUBLIC_PATHS)

    def test_main_starts_without_the_mcp_modules_and_leaves_both_surfaces_absent(self):
        patcher = without_modules(*MCP_RUNTIME_MODULES)
        self.addCleanup(patcher.stop)
        (endpoint, proxy), output = self.run_main()
        self.assertEqual((endpoint, proxy), (None, None))
        self.assertIn("[control] mcp unavailable: missing module alana_mcp", output)
        self.assertIn("[control] oauth unavailable: missing module alana_mcp_oauth", output)

    def test_main_starts_without_the_mcp_sdk_and_keeps_the_sign_in_proxy(self):
        patcher = without_modules("mcp")
        self.addCleanup(patcher.stop)
        (endpoint, proxy), output = self.run_main()
        self.assertIsNone(endpoint)
        self.assertIsNotNone(proxy)
        self.assertEqual(type(proxy).__name__, "OAuthProxy")
        self.assertIn("[control] mcp unavailable: missing module mcp", output)
        self.assertNotIn("oauth unavailable", output)

    def test_optional_surface_errors_other_than_imports_still_raise(self):
        def broken():
            raise RuntimeError("boom")

        with self.assertRaisesRegex(RuntimeError, "boom"):
            control.build_optional_surface("mcp", broken)

    def test_missing_module_without_a_name_is_reported_as_unknown(self):
        def missing():
            raise ImportError("no name")

        with redirect_stdout(StringIO()) as output:
            self.assertIsNone(control.build_optional_surface("oauth", missing))
        self.assertIn("oauth unavailable: missing module unknown", output.getvalue())

    def test_every_module_imported_at_load_is_copied_into_the_image(self):
        copy = next(
            line for line in (ROOT / "Dockerfile").read_text().splitlines()
            if line.startswith("COPY ") and " control-server.py " in line
        )
        shipped = {Path(name).stem for name in copy.split()[1:-1] if name.endswith(".py")}
        tree = ast.parse((ROOT / "control-server.py").read_text())
        loaded = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                loaded.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                loaded.add(node.module.split(".")[0])
        local = {name for name in loaded if (ROOT / f"{name}.py").exists()}
        self.assertTrue(local)
        self.assertLessEqual(local, shipped)
        self.assertFalse(local & set(MCP_RUNTIME_MODULES))


if __name__ == "__main__":
    unittest.main()
