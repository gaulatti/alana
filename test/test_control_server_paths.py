"""control-server.py paths the contract tests do not reach, with every dependency mocked.

Croccante is reached only through a mocked urlopen, processes through mocked os and
subprocess calls, and the HTTP handler through an in-memory socket: nothing binds a
port, starts a process, or calls a network service.
"""

import io
import json
import os
import runpy
import signal
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

import test_control_server as fixtures

control = fixtures.control
CONTROL_SERVER = Path(__file__).resolve().parents[1] / "control-server.py"


def selection(destination_id="primary", version="destinations-v1"):
    return {"version": version, "destinations": [{"id": destination_id, "secretId": "broadcast/test/primary", "versionId": "version-1"}]}


class FakeSocket:
    """A connected socket holding one raw request; it records what the handler sends."""

    def __init__(self, raw: bytes):
        self.reader = io.BytesIO(raw)
        self.sent = bytearray()

    def makefile(self, mode, *_args, **_kwargs):
        assert "r" in mode
        return self.reader

    def sendall(self, data):
        self.sent.extend(data)


class Response:
    """What urlopen returns, as a context manager."""

    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return self.body


def http_error(code, body=b""):
    return HTTPError("http://croccante.invalid/", code, "error", {}, io.BytesIO(body))


class ModuleHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_unreadable_text_is_empty(self):
        self.assertEqual(control.read_text(self.root / "missing"), "")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            self.assertEqual(control.read_text(self.root / "denied"), "")

    def test_a_destination_secret_version_must_be_an_identifier(self):
        payload = selection()
        payload["destinations"][0]["versionId"] = "-not a version"
        with self.assertRaisesRegex(ValueError, "invalid destination secret version"):
            control.parse_destination_selection(payload)

    def test_pid_files_name_live_processes_only(self):
        pid_file = self.root / "process.pid"
        pid_file.write_text("4242\n")
        with mock.patch.object(control.os, "kill") as kill:
            self.assertTrue(control.pid_alive(pid_file))
        kill.assert_called_once_with(4242, 0)
        with mock.patch.object(control.os, "kill", side_effect=ProcessLookupError):
            self.assertFalse(control.pid_alive(pid_file))
        pid_file.write_text("not-a-pid")
        self.assertFalse(control.pid_alive(pid_file))

    def test_sigterm_interrupts_the_server_loop(self):
        with self.assertRaises(KeyboardInterrupt):
            control.interrupt_for_shutdown(signal.SIGTERM, None)

    def test_accessors_require_initialization(self):
        with mock.patch.object(control, "MANAGER", None), self.assertRaisesRegex(RuntimeError, "lifecycle manager"):
            control.manager()
        with mock.patch.object(control, "RECORDER", None), self.assertRaisesRegex(RuntimeError, "recording controller"):
            control.recorder()

    def test_the_script_entry_point_runs_main(self):
        refused = subprocess.CalledProcessError(1, ["/usr/local/bin/validate-config.sh"])
        with mock.patch.object(subprocess, "run", side_effect=refused) as run, self.assertRaises(subprocess.CalledProcessError):
            runpy.run_path(str(CONTROL_SERVER), run_name="__main__")
        self.assertEqual(run.call_args.args[0], ["/usr/local/bin/validate-config.sh"])


class SubprocessPipelineTests(unittest.TestCase):
    def pipeline(self, outputs="rtmp://a rtmp://b", livekit="1"):
        with mock.patch.dict(os.environ, {"RTMP_OUTPUTS": outputs, "LIVEKIT_ENABLED": livekit}):
            pipeline = control.SubprocessPipeline()
        pipeline.process = mock.Mock(pid=77)
        pipeline.process.poll.return_value = None
        return pipeline

    def test_readiness_needs_every_publisher_and_livekit_progressing(self):
        progress = {
            "/tmp/rtmp-progress-1.txt": "frame=0\nframe=12",
            "/tmp/rtmp-progress-2.txt": "frame=4",
            "/tmp/livekit-progress.txt": "frame=9",
        }
        with mock.patch.object(control, "pid_alive", return_value=True), mock.patch.object(
            control, "read_text", side_effect=lambda path: progress.get(str(path), "")
        ):
            pipeline = self.pipeline()
            self.assertTrue(pipeline.ready())
            status = pipeline.status()
            self.assertEqual([item["progressing"] for item in status["rtmpHealth"]], [True, True])
            self.assertTrue(status["livekitHealthy"])
            progress["/tmp/livekit-progress.txt"] = "frame=0"
            self.assertFalse(pipeline.ready())
            self.assertTrue(self.pipeline(outputs="rtmp://a", livekit="0").ready())
            self.assertIsNone(self.pipeline(outputs="rtmp://a", livekit="0").status()["livekitHealthy"])

    def test_stop_kills_a_process_group_that_will_not_terminate(self):
        pipeline = self.pipeline()
        process = pipeline.process
        process.wait.side_effect = [subprocess.TimeoutExpired("startup.sh", 15), 0]
        with mock.patch.object(control.os, "killpg") as killpg:
            pipeline.stop()
        self.assertEqual([call.args for call in killpg.call_args_list], [(77, signal.SIGTERM), (77, signal.SIGKILL)])
        self.assertIsNone(pipeline.process)

        pipeline = self.pipeline()
        process = pipeline.process
        with mock.patch.object(control.os, "killpg", side_effect=ProcessLookupError):
            pipeline.stop()
        process.wait.assert_called_once_with(timeout=5)
        self.assertIsNone(pipeline.process)


class CroccanteClientPathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.token = self.root / "token"
        self.token.write_text("croccante-secret\n")
        metrics = mock.patch.object(control, "METRICS", control.Metrics(self.root / "runtime.json"))
        metrics.start()
        self.addCleanup(metrics.stop)
        with mock.patch.dict(os.environ, {"CROCCANTE_CONTROL_URL": "http://croccante.invalid/", "CROCCANTE_CONTROL_TOKEN_FILE": str(self.token)}):
            self.client = control.CroccanteClient()

    def calls(self, call):
        """Run call() against each failure urlopen can raise or return; return the results."""
        results = {}
        for name, effect in (
            ("http", http_error(500)),
            ("json", Response(b"not json")),
            ("unavailable", URLError("refused")),
        ):
            side_effect = effect if isinstance(effect, Exception) else None
            with mock.patch.object(control, "urlopen", side_effect=side_effect, return_value=effect):
                results[name] = call()
        return results

    def test_every_call_refuses_without_a_token(self):
        self.token.unlink()
        with mock.patch.object(control, "urlopen") as urlopen:
            self.assertEqual(self.client.command("stop", "k", 1)["error"], "control-token-unavailable")
            self.assertEqual(self.client.reload_destinations("destinations-v1", "k", selection())[0], 503)
            self.assertEqual(self.client.status()[0], 503)
            self.assertEqual(self.client.prepare("filler-v1", "k", {})[0], 503)
            self.assertEqual(self.client.filler_status("filler-v1")[0], 503)
        urlopen.assert_not_called()

    def test_commands_report_http_invalid_and_unavailable_answers(self):
        results = self.calls(lambda: self.client.command("stop", "k", 1))
        self.assertEqual(results["http"], {"accepted": False, "error": "http-500"})
        self.assertEqual(results["json"]["error"], "unavailable-or-invalid-response")
        self.assertEqual(results["unavailable"]["error"], "unavailable-or-invalid-response")

    def test_a_stop_needs_no_destination_states(self):
        answer = {"requestedState": "stopped", "actualState": "stopped"}
        with mock.patch.object(control, "urlopen", return_value=Response(json.dumps(answer).encode())):
            result = self.client.command("stop", "k", 1)
        self.assertTrue(result["accepted"])
        self.assertNotIn("destinations", result)

    def test_start_keeps_only_well_formed_destination_states(self):
        chosen = selection()
        metadata = control.destination_metadata(chosen)
        answer = {
            "requestedState": "started",
            "actualState": "started",
            "filler": {"version": "filler-v1", "ready": True},
            "destinationConfiguration": metadata,
            "destinations": ["noise", {"id": "-bad"}, {"id": "primary", "mode": "relaying"}],
        }
        with mock.patch.object(control, "urlopen", return_value=Response(json.dumps(answer).encode())):
            result = self.client.command("start", "k", 1, "filler-v1", chosen)
        self.assertFalse(result["accepted"], "three states for one destination are not the selection")
        answer["destinations"] = [{"id": "primary", "mode": "relaying"}]
        with mock.patch.object(control, "urlopen", return_value=Response(json.dumps(answer).encode())):
            result = self.client.command("start", "k", 1, "filler-v1", chosen)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["destinations"][0]["mode"], "relaying")

    def test_reload_and_status_report_http_invalid_and_unavailable_answers(self):
        reloads = self.calls(lambda: self.client.reload_destinations("destinations-v1", "k", selection()))
        statuses = self.calls(self.client.status)
        for results in (reloads, statuses):
            self.assertEqual(results["http"], (500, {"accepted": False, "error": "http-500"}))
            self.assertEqual(results["json"], (502, {"accepted": False, "error": "unavailable-or-invalid-response"}))
            self.assertEqual(results["unavailable"], (502, {"accepted": False, "error": "unavailable-or-invalid-response"}))

    def test_status_drops_a_malformed_destination_configuration(self):
        answer = {"requestedState": "started", "actualState": "started", "destinationConfiguration": {"version": "v1", "selectionHash": "short", "count": 1}}
        with mock.patch.object(control, "urlopen", return_value=Response(json.dumps(answer).encode())):
            status, payload = self.client.status()
        self.assertEqual((status, payload["destinationConfiguration"]), (200, None))

    def test_preparation_reports_failures_with_bounded_reasons(self):
        reason = json.dumps({"reason": "probe-failed"}).encode()
        with mock.patch.object(control, "urlopen", side_effect=http_error(422, reason)):
            status, payload = self.client.prepare("filler-v1", "k", {})
        self.assertEqual((status, payload["status"], payload["error"], payload["reason"]), (422, "failed", "http-422", "probe-failed"))
        for body in (b"not json", json.dumps(["list"]).encode(), json.dumps({"reason": "made-up"}).encode()):
            with self.subTest(body=body), mock.patch.object(control, "urlopen", side_effect=http_error(500, body)):
                status, payload = self.client.prepare("filler-v1", "k", {})
            self.assertEqual((status, payload["error"]), (500, "http-500"))
            self.assertNotIn("reason", payload)
        results = self.calls(lambda: self.client.prepare("filler-v1", "k", {}))
        self.assertEqual(results["json"], (502, {"accepted": False, "error": "unavailable-or-invalid-response"}))
        self.assertEqual(results["unavailable"], (502, {"accepted": False, "error": "unavailable-or-invalid-response"}))

    def test_filler_status_reports_unprepared_failed_invalid_and_unavailable(self):
        with mock.patch.object(control, "urlopen", side_effect=http_error(404)):
            self.assertEqual(self.client.filler_status("filler-v1"), (404, {"version": "filler-v1", "status": "unprepared", "ready": False}))
        results = self.calls(lambda: self.client.filler_status("filler-v1"))
        self.assertEqual(results["http"], (500, {"version": "filler-v1", "status": "failed", "ready": False, "accepted": False, "error": "http-500"}))
        self.assertEqual(results["json"], (502, {"accepted": False, "error": "unavailable-or-invalid-response"}))
        self.assertEqual(results["unavailable"], (502, {"accepted": False, "error": "unavailable-or-invalid-response"}))

    def test_public_filler_keeps_only_bounded_reasons_errors_and_times(self):
        profile = dict(fixtures.FILLER_PROFILE)
        ready = {"ready": True, "sourceId": "source-one", "sourceSha256": "a" * 64, "artifactSha256": "b" * 64, "profile": profile}
        self.assertNotIn("preparedAt", control.CroccanteClient._public_filler({**ready, "preparedAt": "x" * 65}, "filler-v1"))
        self.assertNotIn("preparedAt", control.CroccanteClient._public_filler({**ready, "preparedAt": 5}, "filler-v1"))
        failed = control.CroccanteClient._public_filler({"status": "failed", "reason": "probe-failed", "error": "http-503"}, "filler-v1")
        self.assertEqual((failed["reason"], failed["error"]), ("probe-failed", "http-503"))
        hidden = control.CroccanteClient._public_filler({"status": "failed", "reason": "secret text", "error": "http://private"}, "filler-v1")
        self.assertNotIn("reason", hidden)
        self.assertNotIn("error", hidden)


class LifecyclePathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        metrics = mock.patch.object(control, "METRICS", control.Metrics(self.root / "runtime.json"))
        metrics.start()
        self.addCleanup(metrics.stop)
        self.events = []
        self.pipeline = fixtures.FakePipeline(self.events)
        self.croccante = fixtures.FakeCroccante(self.events)
        self.clock = iter(range(0, 10**6, 1))
        self.manager = control.LifecycleManager(
            control.StateStore(self.root), self.pipeline, self.croccante, sleep=lambda _: None,
            monotonic=lambda: next(self.clock), ready_timeout=3, start_monitor=False, live_profile=fixtures.LIVE_PROFILE,
        )
        self.manager.state["pendingFiller"] = fixtures.ready_filler()
        self.manager._save()

    def test_destination_reload_conflicts_and_failures(self):
        status, _ = self.manager.reload_destinations("destinations-v1", "reload-1", selection())
        self.assertEqual(status, 200)
        status, payload = self.manager.reload_destinations("destinations-v2", "reload-1", selection(version="destinations-v2"))
        self.assertEqual(status, 409)
        self.assertIn("idempotency key was already used", payload["error"])
        status, payload = self.manager.reload_destinations("destinations-v1", "reload-2", selection("backup"))
        self.assertEqual(status, 409)
        self.assertIn("already bound to another selection", payload["error"])
        self.croccante.reload_destinations = lambda version, key, chosen: (502, {"accepted": False})
        status, record = self.manager.reload_destinations("destinations-v3", "reload-3", selection(version="destinations-v3"))
        self.assertEqual((status, record["result"]), (502, "rejected"))

    def test_a_preparation_refused_downstream_is_a_failure(self):
        self.manager.state["pendingFiller"] = None
        self.croccante.prepare_answers = [(400, {"status": "failed", "ready": False})]
        status, payload = self.manager.prepare_filler("filler-v9", "prepare-9", fixtures.LifecycleTests.filler_payload("prepare-9"))
        self.assertEqual((status, payload["status"]), (400, "failed"))
        self.assertEqual(control.METRICS.counters[("alana_filler_preparations_total", (("result", "failure"),))], 1)

    def test_wait_ready_stops_when_the_pipeline_exits_or_never_readies(self):
        self.assertFalse(self.manager._wait_ready())
        self.pipeline.is_running = True
        self.pipeline.is_ready = False
        self.assertFalse(self.manager._wait_ready())

    def test_a_start_is_refused_while_a_render_order_is_live(self):
        render = mock.Mock()
        render.busy.return_value = True
        with mock.patch.object(control, "RENDER", render):
            status, payload = self.manager.command("start", "render-live", 4, selection())
        self.assertEqual((status, payload["error"]), (409, "a render order is live"))
        self.assertEqual(self.manager.state.get("transition"), None)
        render.busy.return_value = False
        with mock.patch.object(control, "RENDER", render):
            self.assertFalse(control.render_busy())

    def test_commands_refused_before_any_side_effect(self):
        self.manager.state["transition"] = "starting"
        status, payload = self.manager.command("start", "busy", 1, selection())
        self.assertEqual((status, payload["error"]), (409, "a lifecycle transition is already active"))
        self.manager.state["transition"] = None
        status, payload = self.manager.command("start", "bare", 2)
        self.assertEqual((status, payload["commandResult"]["result"]), (400, "destinations-required"))
        status, payload = self.manager.command("stop", "stop-with-body", 3, selection())
        self.assertEqual((status, payload["commandResult"]["result"]), (400, "destinations-not-allowed"))
        status, payload = self.manager.command("stop", "stop-stopped", 4)
        self.assertEqual((status, payload["commandResult"]["result"]), (200, "already-stopped"))
        self.assertEqual(self.events, [])

    def test_start_against_a_running_or_pending_selection(self):
        chosen = selection()
        self.manager.state.update(requestedState="running", actualState="running", activeDestinations=None)
        status, payload = self.manager.command("start", "start-1", 1, chosen)
        self.assertEqual((status, payload["commandResult"]["result"]), (409, "active-destinations-conflict"))
        self.manager.state["activeDestinations"] = control.destination_metadata(chosen)
        status, payload = self.manager.command("start", "start-2", 2, chosen)
        self.assertEqual((status, payload["commandResult"]["result"]), (200, "already-running"))
        self.manager.state.update(requestedState="stopped", actualState="stopped", pendingDestinations=control.destination_metadata(selection("backup")))
        status, payload = self.manager.command("start", "start-3", 3, chosen)
        self.assertEqual((status, payload["commandResult"]["result"]), (409, "pending-destinations-conflict"))
        self.manager.state["pendingDestinations"] = None
        self.manager.state["pendingFiller"] = fixtures.ready_filler(version="-not-an-identifier")
        status, payload = self.manager.command("start", "start-4", 4, chosen)
        self.assertEqual((status, payload["commandResult"]["result"]), (409, "filler-not-ready"))
        self.assertEqual(self.events, [])

    def test_start_reports_a_pipeline_that_never_readies(self):
        self.pipeline.is_ready = False
        status, payload = self.manager.command("start", "start-unready", 1, selection())
        self.assertEqual((status, payload["commandResult"]["result"]), (503, "pipeline-not-ready"))
        self.assertEqual(self.manager.state["actualState"], "failed")
        self.assertNotIn("croccante:start", self.events)

    def test_reconcile_skips_an_unnamed_pending_filler(self):
        self.manager.state["pendingFiller"] = {"version": "-bad", "ready": False}
        self.manager.reconcile_once()
        self.assertNotIn("croccante:status:-bad", self.events)

    def test_reconcile_fails_or_degrades_a_requested_broadcast_that_is_not_ready(self):
        self.manager.state.update(requestedState="running", actualState="running")
        self.pipeline.is_ready = False
        self.manager.reconcile_once()
        self.assertEqual(self.manager.state["actualState"], "failed")
        self.manager.reconcile_once()
        self.assertEqual(self.manager.state["actualState"], "degraded")
        self.assertFalse(self.manager.state["readiness"])

    def test_reconcile_acknowledges_a_pending_start_with_the_transient_selection(self):
        chosen = selection()
        metadata = control.destination_metadata(chosen)
        self.manager.transient_destination_selections[metadata["selectionHash"]] = chosen
        self.pipeline.is_running = True
        self.manager.state.update(
            requestedState="running", actualState="transitioning",
            pendingCroccante={"action": "start", "key": "downstream", "sequence": 1, "fillerVersion": "filler-v1",
                              "destinationVersion": metadata["version"], "destinationSelectionHash": metadata["selectionHash"],
                              "destinationCount": 1, "destinationIds": ["primary"]},
        )
        self.manager.reconcile_once()
        self.assertEqual(self.events, ["croccante:start"])
        self.assertEqual(self.manager.state["actualState"], "running")

    def test_reconcile_keeps_a_degraded_broadcast_until_downstream_matches(self):
        self.pipeline.is_running = True
        self.manager.state.update(requestedState="running", actualState="degraded", pendingCroccante=None,
                                  activeDestinations=control.destination_metadata(selection("backup")))
        self.manager.reconcile_once()
        self.assertEqual(self.manager.state["actualState"], "degraded")
        self.manager.state["activeDestinations"] = None
        self.manager.reconcile_once()
        self.assertEqual(self.manager.state["actualState"], "running")

    def test_reconcile_leaves_a_ready_running_broadcast_running(self):
        self.pipeline.is_running = True
        self.manager.state.update(requestedState="running", actualState="running", pendingCroccante=None)
        self.manager.reconcile_once()
        self.assertEqual((self.manager.state["actualState"], self.manager.state["readiness"]), ("running", True))
        self.assertEqual(self.events, [])

    def test_reconcile_degrades_when_the_stop_is_not_acknowledged(self):
        self.pipeline.is_running = True
        self.croccante.answers = [{"accepted": False, "error": "http-500"}]
        self.manager.state.update(requestedState="stopped", actualState="stopping", pendingCroccante={"action": "stop", "key": "downstream", "sequence": 2})
        self.manager.reconcile_once()
        self.assertEqual(self.manager.state["actualState"], "degraded")
        self.assertTrue(self.pipeline.is_running)

    def test_the_monitor_counts_reconcile_failures_without_logging_messages(self):
        output = io.StringIO()
        with mock.patch.object(self.manager.closed, "wait", side_effect=[False, False, True]), mock.patch.object(
            self.manager, "reconcile_once", side_effect=[None, RuntimeError("http://private?token=x")]
        ), redirect_stdout(output):
            self.manager._monitor()
        self.assertEqual(output.getvalue(), "[lifecycle] reconcile failed type=RuntimeError\n")
        self.assertNotIn("token", output.getvalue())
        self.assertEqual(control.METRICS.counters[("alana_reconcile_cycles_total", (("result", "success"),))], 1)
        self.assertEqual(control.METRICS.counters[("alana_reconcile_cycles_total", (("result", "failure"),))], 1)


class HandlerPathTests(unittest.TestCase):
    """The control Handler, driven through an in-memory socket."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        token = root / "control-token"
        token.write_text("api-secret\n")
        self.manager = mock.Mock()
        self.manager.command.return_value = (200, {"state": "ok"})
        for name, value in (
            ("CONTROL_TOKEN_FILE", token), ("MANAGER", self.manager), ("RECORDER", mock.Mock()), ("TAPE", mock.Mock()),
            ("METRICS", control.Metrics(root / "runtime.json")), ("MCP_ENDPOINT", None), ("OAUTH_PROXY", None),
        ):
            patcher = mock.patch.object(control, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def send(self, method, path, headers=None, body=b"", authorized=True):
        headers = {**({"Authorization": "Bearer api-secret"} if authorized else {}), **(headers or {})}
        raw = "\r\n".join([f"{method} {path} HTTP/1.0", *(f"{name}: {value}" for name, value in headers.items())])
        sock = FakeSocket(raw.encode() + b"\r\n\r\n" + body)
        with redirect_stdout(io.StringIO()):
            control.Handler(sock, ("127.0.0.1", 40000), mock.Mock())
        head, _, payload = bytes(sock.sent).partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), json.loads(payload)

    def test_get_refuses_unscoped_and_unknown_paths(self):
        self.assertEqual(self.send("GET", "/elsewhere"), (404, {"error": "not found"}))
        self.assertEqual(self.send("GET", f"{control.FILLER_PATH}-bad"), (404, {"error": "not found"}))
        self.assertEqual(self.send("GET", f"{control.PROGRAM_PATH}/unknown"), (404, {"error": "not found"}))
        self.manager.filler_status.assert_not_called()

    def test_put_refuses_malformed_destination_and_filler_requests(self):
        bad_length = {"Idempotency-Key": "k", "Content-Length": "abc"}
        self.assertEqual(self.send("PUT", f"{control.DESTINATION_PATH}-bad")[0], 404)
        self.assertEqual(self.send("PUT", f"{control.DESTINATION_PATH}destinations-v1", bad_length)[0], 400)
        self.assertEqual(self.send("PUT", f"{control.DESTINATION_PATH}destinations-v1", {"Content-Length": "2"}, b"{}")[0], 400)
        self.assertEqual(self.send("PUT", control.PROGRAM_PATH)[0], 404)
        self.assertEqual(self.send("PUT", f"{control.FILLER_PATH}-bad")[0], 404)
        self.assertEqual(self.send("PUT", f"{control.FILLER_PATH}filler-v1", bad_length)[0], 400)
        for body in (b"[1]", json.dumps({"commandId": "other"}).encode(), b"{not json"):
            with self.subTest(body=body):
                status, payload = self.send("PUT", f"{control.FILLER_PATH}filler-v1", {"Idempotency-Key": "k", "Content-Length": str(len(body))}, body)
                self.assertEqual((status, payload), (400, {"error": "invalid preparation request"}))
        self.manager.reload_destinations.assert_not_called()
        self.manager.prepare_filler.assert_not_called()

    def test_post_refuses_unauthorized_unknown_and_malformed_commands(self):
        self.assertEqual(self.send("POST", f"{control.PROGRAM_PATH}/stop", authorized=False)[0], 401)
        self.assertEqual(self.send("POST", f"{control.RECORDING_PATH}/start")[0], 400)
        self.assertEqual(self.send("POST", f"{control.PROGRAM_PATH}/pause", {"Idempotency-Key": "k"})[0], 404)
        self.assertEqual(self.send("POST", f"{control.PROGRAM_PATH}/stop", {"X-Command-Sequence": "1"})[0], 400)
        for sequence in ("0", "abc"):
            with self.subTest(sequence=sequence):
                status, payload = self.send("POST", f"{control.PROGRAM_PATH}/stop", {"Idempotency-Key": "k", "X-Command-Sequence": sequence})
                self.assertEqual((status, payload), (400, {"error": "X-Command-Sequence must be a positive integer"}))
        start = {"Idempotency-Key": "k", "X-Command-Sequence": "1"}
        status, payload = self.send("POST", f"{control.PROGRAM_PATH}/start", {**start, "Content-Length": "abc"})
        self.assertEqual((status, payload), (400, {"error": "a bounded destination selection is required"}))
        status, payload = self.send("POST", f"{control.PROGRAM_PATH}/start", {**start, "Content-Length": "9"}, b"{not json")
        self.assertEqual((status, payload), (400, {"error": "invalid destination selection"}))
        self.manager.command.assert_not_called()

    def test_a_bodiless_stop_reaches_the_lifecycle(self):
        status, payload = self.send("POST", f"{control.PROGRAM_PATH}/stop", {"Idempotency-Key": "k", "X-Command-Sequence": "3"})
        self.assertEqual((status, payload), (200, {"state": "ok"}))
        self.manager.command.assert_called_once_with("stop", "k", 3, None)


if __name__ == "__main__":
    unittest.main()
