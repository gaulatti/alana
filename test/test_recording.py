import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from recording import (
    RecordingController,
    RecordingStore,
    capture_command,
    cleanup_retention,
    disk_snapshot,
    harvest_segments,
    manifest_records,
    next_sequence,
    run_supervisor,
    synthetic_smoke,
)


# FFmpeg 7.1 checks for SIGINT and SIGTERM only inside its keyboard handling,
# which -nostdin turns off: such an ffmpeg ignores the recorder's graceful stop
# until it is killed, and the killed segment is quarantined. ffmpeg 5.1, which
# production ships (Debian bookworm), stops on SIGINT with -nostdin. On a host
# whose ffmpeg has the defect, a capture test that stops the recorder runs the
# real ffmpeg through a shim that drops -nostdin and reads stdin from /dev/null:
# the same capture, with no terminal input, and a stop that ffmpeg honours.
FFMPEG_SHIM = """#!/bin/sh
for argument do
    shift
    [ "$argument" = -nostdin ] || set -- "$@" "$argument"
done
exec {ffmpeg} "$@" </dev/null
"""


def ffmpeg_ignores_signals_without_stdin(ffmpeg: str | None = None, *, settle: float = 1.0, timeout: float = 3.0) -> bool:
    """True when this host's ffmpeg keeps running after SIGINT under -nostdin."""
    command = [ffmpeg or shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin",
               "-f", "lavfi", "-i", "anullsrc", "-f", "null", "-"]
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(settle)
        process.send_signal(signal.SIGINT)
        process.wait(timeout=timeout)
        return False
    except subprocess.TimeoutExpired:
        return True
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def ffmpeg_stop_environment(directory: Path, ignores_signals=ffmpeg_ignores_signals_without_stdin) -> dict[str, str]:
    """Environment for a capture the recorder must stop: the real ffmpeg, or the shim above when it ignores the stop."""
    if not ignores_signals():
        return {}
    shim = directory / "ffmpeg"
    shim.write_text(FFMPEG_SHIM.format(ffmpeg=shutil.which("ffmpeg")))
    shim.chmod(0o755)
    return {"PATH": f"{directory}{os.pathsep}{os.environ.get('PATH', '')}"}


class FfmpegStopEnvironmentTests(unittest.TestCase):
    def test_a_host_ffmpeg_that_stops_on_sigint_runs_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(ffmpeg_stop_environment(Path(directory), lambda: False), {})
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_a_host_ffmpeg_that_ignores_sigint_runs_through_the_shim(self):
        with tempfile.TemporaryDirectory() as directory, patch("shutil.which", return_value="/usr/bin/ffmpeg"):
            environment = ffmpeg_stop_environment(Path(directory), lambda: True)
            shim = Path(directory) / "ffmpeg"
            self.assertTrue(environment["PATH"].startswith(f"{directory}{os.pathsep}"))
            self.assertTrue(os.access(shim, os.X_OK))
            self.assertIn("exec /usr/bin/ffmpeg \"$@\" </dev/null", shim.read_text())

    def test_the_shim_drops_only_nostdin_and_keeps_every_other_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            shim = Path(directory) / "ffmpeg"
            shim.write_text(FFMPEG_SHIM.format(ffmpeg="printf '%s\\n'"))
            shim.chmod(0o755)
            result = subprocess.run([str(shim), "-y", "-nostdin", "-i", "a b", "-nostdin", "out"], capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ["-y", "-i", "a b", "out"])

    @patch("subprocess.Popen")
    def test_the_probe_reports_whether_ffmpeg_stopped_on_sigint(self, popen):
        process = popen.return_value
        process.wait.return_value = 255
        process.poll.return_value = 255
        self.assertFalse(ffmpeg_ignores_signals_without_stdin("ffmpeg", settle=0))
        self.assertIn("-nostdin", popen.call_args.args[0])
        process.send_signal.assert_called_once_with(signal.SIGINT)
        process.kill.assert_not_called()

        process.reset_mock()
        process.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 3), 0]
        process.poll.return_value = None
        self.assertTrue(ffmpeg_ignores_signals_without_stdin("ffmpeg", settle=0))
        process.kill.assert_called_once_with()


class RecordingContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_capture_uses_shared_composed_inputs_and_crash_tolerant_segments(self):
        command = capture_command(self.root, 7, 5)
        rendered = " ".join(command)
        self.assertIn("-f x11grab", rendered)
        self.assertIn("-i :98", rendered)
        self.assertIn("-f pulse", rendered)
        self.assertIn("-i stream_out.monitor", rendered)
        self.assertIn("-f segment", rendered)
        self.assertIn("-segment_format matroska", rendered)
        self.assertIn("-segment_start_number 7", rendered)
        self.assertNotIn("rtmp://", rendered)
        self.assertNotIn("livekit", rendered.lower())

    def test_bounded_capture_bounds_every_input_as_well_as_the_output(self):
        # The loudness meter branch ends in a sink no output -t reaches; on
        # ffmpeg 5.1 only input limits let a bounded capture end.
        for synthetic in (False, True):
            with self.subTest(synthetic=synthetic):
                command = capture_command(self.root, 0, 5, synthetic=synthetic, duration=9)
                inputs = [index for index, value in enumerate(command) if value == "-i"]
                self.assertEqual(len(inputs), 2)
                previous = 0
                for index in inputs:
                    options = command[previous:index]
                    self.assertIn("-t", options)
                    self.assertEqual(options[options.index("-t") + 1], "9")
                    previous = index + 2
                output = command[inputs[-1] + 2:]
                self.assertEqual(output[output.index("-t") + 1], "9")

    def test_unbounded_capture_sets_no_duration(self):
        for synthetic in (False, True):
            with self.subTest(synthetic=synthetic):
                self.assertNotIn("-t", capture_command(self.root, 0, 5, synthetic=synthetic))

    def test_capture_calculates_gop_for_fractional_frame_rate(self):
        with patch.dict(os.environ, {"FPS": "30000/1001"}, clear=False):
            command = capture_command(self.root, 0, 5)

        self.assertEqual(command[command.index("-g") + 1], "150")

    def test_recording_quota_counts_all_retained_state(self):
        store = RecordingStore(self.root)
        (store.operations_dir / "retained").write_bytes(b"operation")
        (store.command_dir / "retained.json").write_bytes(b"command")
        store.state_file.write_bytes(b"state")

        snapshot = disk_snapshot(self.root, quota_bytes=10, min_free_bytes=1)

        self.assertEqual(snapshot["usageBytes"], 21)
        self.assertFalse(snapshot["healthy"])

    def test_capture_progress_does_not_overwrite_stop_transition(self):
        store = RecordingStore(self.root)
        operation_id = "a" * 16
        store.operation_dir(operation_id).mkdir()
        active = {
            "enabled": True,
            "state": "active",
            "operationId": operation_id,
            "segmentCount": 0,
            "bytes": 0,
            "durationSeconds": 0.0,
        }
        store.save(active)
        stale_capture_state = dict(active)
        finalizing = {**active, "state": "finalizing", "finalizationState": "pending"}
        store.save(finalizing)

        harvest_segments(store, stale_capture_state, include_latest=True)

        self.assertEqual(stale_capture_state["state"], "finalizing")
        self.assertEqual(store.load()["state"], "finalizing")

    def test_post_capture_manifest_corruption_persists_failed_state(self):
        store = RecordingStore(self.root)
        operation_id = "b" * 16
        store.operation_dir(operation_id).mkdir()
        store.save(
            {
                "enabled": True,
                "state": "requested",
                "operationId": operation_id,
                "segmentCount": 0,
                "bytes": 0,
                "durationSeconds": 0.0,
                "droppedFrames": 0,
                "errors": 0,
                "restarts": 0,
                "finalizationState": "not-requested",
            }
        )
        process = Mock()
        process.pid = 123
        process.poll.return_value = 1
        environment = {
            "PULSE_SERVER": "test",
            "RECORDING_QUOTA_BYTES": str(2**63 - 1),
            "RECORDING_MIN_FREE_BYTES": "1",
        }

        with (
            patch.dict(os.environ, environment, clear=False),
            patch("recording.harvest_segments", side_effect=[[], ValueError("corrupt")]),
            patch("recording.subprocess.Popen", return_value=process),
        ):
            result = run_supervisor(self.root, operation_id)

        state = store.load()
        self.assertEqual(result, 1)
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["error"], "manifest-corrupt")
        self.assertEqual(state["finalizationState"], "failed")

    def test_public_state_omits_processes_and_paths(self):
        state = {
            "enabled": True,
            "state": "failed",
            "operationId": "a" * 16,
            "workerPid": 123,
            "supervisorPid": 456,
            "path": "/private/recording",
            "error": "secret-bearing-free-form-error",
            "disk": {
                "healthy": False,
                "freeBytes": 1,
                "usageBytes": 2,
                "quotaBytes": 3,
                "minFreeBytes": 4,
                "path": "/private/recording",
            },
        }
        public = RecordingStore.public(state)
        serialized = json.dumps(public)
        self.assertNotIn("Pid", serialized)
        self.assertNotIn("/private/recording", serialized)
        self.assertNotIn("secret-bearing", serialized)
        self.assertNotIn("error", public)
        self.assertEqual(public["disk"]["freeBytes"], 1)

    def test_corrupt_open_segment_is_not_overwritten_after_restart(self):
        (self.root / "segment-000004.mkv.corrupt").write_bytes(b"partial")
        (self.root / "segment-000003.mkv").write_bytes(b"closed")
        self.assertEqual(next_sequence(self.root), 5)

    def test_state_persisted_as_disabled_by_the_previous_release_loads_as_idle(self):
        store = RecordingStore(self.root)
        store.state_file.write_text(
            json.dumps({"enabled": False, "state": "disabled", "operationId": None}),
            encoding="utf-8",
        )
        controller = RecordingController(
            self.root,
            ready=lambda: True,
            start_monitor=False,
        )
        try:
            self.assertEqual(controller.status()["state"], "idle")
            self.assertEqual(
                json.loads(store.state_file.read_text(encoding="utf-8"))["state"],
                "idle",
            )
            status, state = controller.start("after-disabled")
            self.assertNotEqual(status, 500)
            self.assertNotEqual(state.get("error"), "manifest-corrupt")
        finally:
            controller.close()

    def _save_state(self, state: str, operation_id: str = "c" * 16, **extra):
        store = RecordingStore(self.root)
        store.operation_dir(operation_id).mkdir(exist_ok=True)
        store.save(
            {
                "enabled": True,
                "state": state,
                "operationId": operation_id,
                "segmentCount": 0,
                "bytes": 0,
                "durationSeconds": 0.0,
                "droppedFrames": 0,
                "errors": 0,
                "restarts": 0,
                "finalizationState": "not-requested",
                **extra,
            }
        )
        return store

    def test_supervisor_polls_a_running_capture_then_exhausts_restarts(self):
        operation_id = "d" * 16
        store = self._save_state("requested", operation_id, restarts=5)
        process = Mock()
        process.pid = 321
        process.poll.side_effect = [None, 1, 1]
        environment = {
            "PULSE_SERVER": "test",
            "RECORDING_QUOTA_BYTES": str(2**63 - 1),
            "RECORDING_MIN_FREE_BYTES": "1",
            "RECORDING_MAX_RESTARTS": "5",
        }
        with (
            patch.dict(os.environ, environment, clear=False),
            patch("recording.start_capture", return_value=process),
        ):
            result = run_supervisor(self.root, operation_id)

        state = store.load()
        self.assertEqual(result, 1)
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["error"], "restart-exhausted")
        self.assertEqual(state["restarts"], 6)

    def test_stop_of_a_finished_recording_reports_its_state(self):
        self._save_state("complete")
        controller = RecordingController(self.root, ready=lambda: True, start_monitor=False)
        try:
            status, state = controller.stop("stop-complete")
            self.assertEqual(status, 200)
            self.assertEqual(state["commandResult"]["result"], "complete")
        finally:
            controller.close()

    def test_stop_waits_for_finalization_to_complete(self):
        store = self._save_state("active")
        controller = RecordingController(self.root, ready=lambda: True, start_monitor=False)

        def finish():
            state = store.load()
            state.update(state="complete", finalizationState="verified")
            store.save(state)

        try:
            with patch.object(controller, "_spawn", side_effect=finish):
                status, state = controller.stop("stop-active")
            self.assertEqual(status, 200)
            self.assertEqual(state["state"], "complete")
        finally:
            controller.close()

    def test_a_controller_with_nothing_to_record_does_not_spawn_a_supervisor(self):
        self._save_state("idle")
        controller = RecordingController(self.root, ready=lambda: True, start_monitor=False)
        try:
            with patch("recording.subprocess.Popen") as popen:
                controller._spawn()
            popen.assert_not_called()
            self.assertIsNone(controller.process)
        finally:
            controller.close()

    def test_the_monitor_reads_the_state_each_second_until_closed(self):
        self._save_state("idle")
        controller = RecordingController(self.root, ready=lambda: True, start_monitor=False)
        try:
            with patch.object(controller.closed, "wait", side_effect=[False, True]) as wait:
                controller._monitor()
            self.assertEqual(wait.call_count, 2)
        finally:
            controller.close()

    def test_synthetic_smoke_reports_the_finalized_recording(self):
        completed = Mock(returncode=0)
        with (
            patch("recording.capture_environment", return_value={}),
            patch("recording.subprocess.run", return_value=completed),
            patch("recording.harvest_segments", return_value=[]),
            patch("recording.finalize_recording", return_value=True),
        ):
            state = synthetic_smoke(self.root, 1, 1)
        self.assertEqual(state["state"], "active")

    def test_corrupt_state_fails_closed_instead_of_resetting(self):
        store = RecordingStore(self.root)
        store.state_file.write_text("{not-json", encoding="utf-8")
        controller = RecordingController(
            self.root,
            ready=lambda: True,
            start_monitor=False,
        )
        try:
            self.assertEqual(controller.status()["error"], "manifest-corrupt")
            status, state = controller.start("blocked-by-corruption")
            self.assertEqual(status, 500)
            self.assertEqual(state["state"], "failed")
            self.assertEqual(state["error"], "manifest-corrupt")
            self.assertIsNone(controller.process)
        finally:
            controller.close()

    def test_retention_removes_only_expired_inactive_operations(self):
        store = RecordingStore(self.root)
        old = store.operations_dir / ("a" * 16)
        current = store.operations_dir / ("b" * 16)
        recent = store.operations_dir / ("c" * 16)
        for directory in (old, current, recent):
            directory.mkdir()
            (directory / "data").write_bytes(b"fixture")
        expired = time.time() - 7200
        os.utime(old, (expired, expired))
        os.utime(current, (expired, expired))

        removed = cleanup_retention(store, 1, current.name)

        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())
        self.assertTrue(recent.exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg tools are required")
    def test_synthetic_program_creates_verified_manifest_and_playable_mp4(self):
        with patch.dict(
            os.environ,
            {
                "RECORDING_VIDEO_BITRATE": "500k",
                "RECORDING_AUDIO_BITRATE": "64k",
                "RECORDING_FINALIZE_TIMEOUT": "30",
            },
            clear=False,
        ):
            state = synthetic_smoke(self.root, 3, 1)

        self.assertEqual(state["state"], "complete")
        self.assertEqual(state["finalizationState"], "verified")
        self.assertGreaterEqual(state["segmentCount"], 2)
        self.assertEqual(state["videoCodec"], "h264")
        self.assertEqual(state["audioCodec"], "aac")
        self.assertEqual(len(state["finalSha256"]), 64)
        operation = self.root / "operations" / state["operationId"]
        records = manifest_records(operation / "manifest.jsonl")
        self.assertEqual([item["sequence"] for item in records], list(range(len(records))))
        for record in records:
            self.assertEqual(len(record["sha256"]), 64)
            self.assertGreater(record["bytes"], 0)
            self.assertGreater(record["durationSeconds"], 0)
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,duration",
                "-of",
                "json",
                str(operation / "program.mp4"),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        streams = json.loads(probe.stdout)["streams"]
        self.assertEqual({item["codec_type"] for item in streams}, {"video", "audio"})
        durations = [float(item["duration"]) for item in streams]
        self.assertLess(abs(durations[0] - durations[1]), 0.15)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg tools are required")
    def test_forced_capture_exit_restarts_without_stopping_publication(self):
        environment = {
            "RECORDING_SEGMENT_SECONDS": "1",
            "RECORDING_QUOTA_BYTES": str(1024 * 1024 * 1024),
            "RECORDING_MIN_FREE_BYTES": "1",
            "RECORDING_RETENTION_HOURS": "1",
            "RECORDING_MAX_RESTARTS": "3",
            "RECORDING_RESTART_BACKOFF_SECONDS": "1",
            "RECORDING_START_TIMEOUT": "10",
            "RECORDING_FINALIZE_TIMEOUT": "30",
            "RECORDING_VIDEO_BITRATE": "500k",
            "RECORDING_AUDIO_BITRATE": "64k",
        }
        shims = tempfile.TemporaryDirectory()
        self.addCleanup(shims.cleanup)
        environment.update(ffmpeg_stop_environment(Path(shims.name)))
        publication = subprocess.Popen(["sleep", "60"])
        controller = None
        try:
            with patch.dict(os.environ, environment, clear=False):
                controller = RecordingController(
                    self.root, ready=lambda: True, synthetic=True
                )
                status, started = controller.start("recording-start")
                self.assertEqual(status, 202)
                self.assertIn(started["state"], {"requested", "active"})
                deadline = time.time() + 10
                first_pid = None
                while time.time() < deadline:
                    internal = controller.store.load()
                    if internal.get("workerPid") and int(internal.get("segmentCount", 0)) >= 1:
                        first_pid = int(internal["workerPid"])
                        first_segment_count = int(internal["segmentCount"])
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(first_pid)
                os.kill(first_pid, signal.SIGKILL)

                deadline = time.time() + 15
                recovered = None
                while time.time() < deadline:
                    recovered = controller.store.load()
                    if (
                        int(recovered.get("restarts", 0)) >= 1
                        and recovered.get("workerPid")
                        and int(recovered["workerPid"]) != first_pid
                        and int(recovered.get("segmentCount", 0)) > first_segment_count
                    ):
                        break
                    time.sleep(0.1)
                self.assertIsNotNone(recovered)
                self.assertGreaterEqual(int(recovered.get("restarts", 0)), 1)
                self.assertNotEqual(int(recovered["workerPid"]), first_pid)
                self.assertIsNone(publication.poll())

                status, stopped = controller.stop("recording-stop")
                self.assertEqual(status, 200)
                self.assertEqual(stopped["state"], "complete")
                self.assertEqual(stopped["finalizationState"], "verified")
                self.assertGreaterEqual(stopped["segmentCount"], 1)
                operation = self.root / "operations" / stopped["operationId"]
                self.assertLessEqual(len(list(operation.glob("*.corrupt"))), 1)
                self.assertIsNone(publication.poll())
                duplicate_status, duplicate = controller.stop("recording-stop")
                self.assertEqual(duplicate_status, 200)
                self.assertTrue(duplicate["commandResult"]["duplicate"])
        finally:
            if controller is not None:
                controller.close()
            publication.terminate()
            publication.wait(timeout=5)

    def test_disk_preflight_fails_recording_without_touching_publication(self):
        publication = subprocess.Popen(["sleep", "60"])
        controller = None
        try:
            with patch.dict(
                os.environ,
                {
                    "RECORDING_QUOTA_BYTES": str(2**63 - 1),
                    "RECORDING_MIN_FREE_BYTES": str(2**63 - 2),
                    "RECORDING_RETENTION_HOURS": "1",
                },
                clear=False,
            ):
                controller = RecordingController(
                    self.root,
                    ready=lambda: True,
                    start_monitor=False,
                )
                status, state = controller.start("no-space")
            self.assertEqual(status, 507)
            self.assertEqual(state["state"], "failed")
            self.assertEqual(state["error"], "disk-exhausted")
            self.assertIsNone(publication.poll())
        finally:
            if controller is not None:
                controller.close()
            publication.terminate()
            publication.wait(timeout=5)

    def test_final_artifact_requires_a_verified_complete_recording(self):
        controller = RecordingController(
            self.root, ready=lambda: True, start_monitor=False
        )
        state = controller.store.load()
        self.assertIsNone(controller.final_artifact())

        operation_id = "a" * 16
        operation_dir = controller.store.operation_dir(operation_id)
        operation_dir.mkdir(parents=True)
        complete = {**state, "state": "complete", "operationId": operation_id,
                    "finalizationState": "pending"}
        controller.store.save(complete)
        self.assertIsNone(controller.final_artifact())

        controller.store.save({**complete, "finalizationState": "verified",
                               "operationId": "not-a-valid-operation"})
        self.assertIsNone(controller.final_artifact())

        controller.store.save({**complete, "finalizationState": "verified"})
        self.assertIsNone(controller.final_artifact())  # no program.mp4 yet

        (operation_dir / "program.mp4").write_bytes(b"mp4")
        path, public = controller.final_artifact()
        self.assertEqual(path, operation_dir / "program.mp4")
        self.assertEqual(public["state"], "complete")


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg tools are required")
class RecordingDriftTests(unittest.TestCase):
    """The finalized program keeps audio and video in sync for its whole length (#32)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def capture_flash_and_beep(self, seconds: int) -> tuple["RecordingStore", dict]:
        """Run the recorder's own encode and segment arguments on an in-sync flash and beep."""
        from recording import RecordingStore, capture_command, harvest_segments, now

        store = RecordingStore(self.root)
        state = {
            "enabled": True, "state": "active", "operationId": "0123456789abcdef", "requestedAt": now(), "startedAt": now(),
            "segmentCount": 0, "bytes": 0, "durationSeconds": 0.0, "droppedFrames": 0, "errors": 0, "restarts": 0,
            "finalizationState": "not-requested",
        }
        operation = store.operation_dir("0123456789abcdef")
        operation.mkdir(parents=True, exist_ok=True)
        store.save(state)
        with patch.dict(os.environ, {"RECORDING_TEST_RESOLUTION": "160x90", "RECORDING_X264_PRESET": "ultrafast"}, clear=False):
            command = capture_command(operation, 0, 5, synthetic=True, duration=seconds)
        beep = "if(between(mod(t\\,10)\\,5\\,5.3)\\,0.1*sin(2*PI*1000*t)\\,0)"
        inputs = [index for index, value in enumerate(command) if value == "-i"]
        command[inputs[0] + 1] = "color=c=black:s=160x90:r=30,drawbox=c=white:t=fill:enable='between(mod(t,10),5,5.3)'"
        command[inputs[1] + 1] = f"aevalsrc={beep}|{beep}:s=48000"
        command = [value for value in command if value != "-re"]  # the inputs are synthetic; no need for real time
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=seconds + 60)
        harvest_segments(store, state, include_latest=True)
        return store, state

    @staticmethod
    def offsets(path: Path) -> list[float]:
        """Audio minus video onset per flash/beep event, in the program's own timeline (ms)."""
        stats = subprocess.run(
            ["ffmpeg", "-hide_banner", "-i", str(path), "-map", "0:v:0", "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"],
            capture_output=True, text=True, check=True,
        ).stdout
        flashes, moment, last = [], 0.0, -10.0
        for line in stats.splitlines():
            if line.startswith("frame:"):
                moment = float(line.split("pts_time:")[1])
            elif "YAVG" in line and float(line.split("=")[1]) > 128:
                if moment - last > 1:
                    flashes.append(moment)
                last = moment
        start = float(json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=start_time", "-of", "json", str(path)],
            capture_output=True, text=True, check=True,
        ).stdout)["streams"][0]["start_time"])
        pcm = path.with_suffix(".wav")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path), "-ac", "1", "-c:a", "pcm_s16le", str(pcm)], check=True)
        import array
        import wave

        with wave.open(str(pcm)) as handle:
            rate, samples = handle.getframerate(), array.array("h", handle.readframes(handle.getnframes()))
        beeps, last = [], -10.0
        for index, sample in enumerate(samples):
            if abs(sample) > 1500:
                moment = start + index / rate
                if moment - last > 1:
                    beeps.append(moment)
                last = moment
        return [(beep - min(flashes, key=lambda flash: abs(flash - beep))) * 1000 for beep in beeps]

    def test_finalized_program_does_not_drift_over_a_minute(self):
        from recording import finalize_recording

        store, state = self.capture_flash_and_beep(62)
        self.assertTrue(finalize_recording(store, state))
        offsets = self.offsets(store.operation_dir("0123456789abcdef") / "program.mp4")
        self.assertEqual(len(offsets), 6, offsets)
        self.assertLessEqual(max(offsets) - min(offsets), 10, f"drift across the program: {offsets}")
        self.assertLessEqual(max(abs(offset) for offset in offsets), 40, offsets)

    def test_unmeasurable_segments_still_finalize_by_the_previous_join(self):
        from recording import finalize_recording

        real_run = subprocess.run
        aac = [{"codec_name": "aac", "sample_rate": "48000"}]
        for name, answer in (("no audio packets", {"streams": aac, "packets": []}), ("unreadable timing", {"streams": aac, "packets": [{"pts_time": "x"}]}), ("probe failure", None)):
            with self.subTest(case=name):
                self.temp.cleanup()
                self.temp = tempfile.TemporaryDirectory()
                self.root = Path(self.temp.name)
                store, state = self.capture_flash_and_beep(11)

                def span_probe_breaks(command, *args, _answer=answer, **kwargs):
                    if "format=start_time:stream=codec_name,sample_rate:packet=pts_time" in command:
                        if _answer is None:
                            raise subprocess.CalledProcessError(1, command)
                        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(_answer), stderr="")
                    return real_run(command, *args, **kwargs)

                with patch("recording.subprocess.run", side_effect=span_probe_breaks), patch("recording.log_event") as events:
                    self.assertTrue(finalize_recording(store, state))
                operation = store.operation_dir("0123456789abcdef")
                self.assertTrue((operation / "program.mp4").stat().st_size > 0)
                saved = store.load()
                self.assertEqual((saved["state"], saved["finalizationState"], saved["finalizationMethod"]), ("complete", "verified", "fallback"))
                self.assertEqual(json.loads((operation / "manifest.json").read_text(encoding="utf-8"))["finalizationMethod"], "fallback")
                self.assertGreaterEqual(len(list(operation.glob("segment-*.mkv"))), 3, "every segment is kept")
                self.assertNotIn("duration", (operation / "concat.txt").read_text(encoding="utf-8"))
                events.assert_any_call("finalize", "finalizing", "span-unavailable", saved["segmentCount"])

    def test_a_changed_segment_still_fails_finalization(self):
        from recording import finalize_recording

        store, state = self.capture_flash_and_beep(6)
        segment = sorted(store.operation_dir("0123456789abcdef").glob("segment-*.mkv"))[0]
        with segment.open("ab") as handle:
            handle.write(b"\x00")
        self.assertFalse(finalize_recording(store, state))
        self.assertEqual(store.load()["finalizationState"], "failed")

    def test_measurable_segments_finalize_by_the_exact_join(self):
        from recording import finalize_recording

        store, state = self.capture_flash_and_beep(11)
        self.assertTrue(finalize_recording(store, state))
        operation = store.operation_dir("0123456789abcdef")
        self.assertEqual(store.load()["finalizationMethod"], "exact")
        # Every segment but the last is placed by a duration; the last needs none.
        self.assertEqual((operation / "concat.txt").read_text(encoding="utf-8").count("duration "), store.load()["segmentCount"] - 1)


class SegmentAudioTimingTests(unittest.TestCase):
    AAC = [{"codec_name": "aac", "sample_rate": "48000"}]
    START = {"start_time": "0.000000"}

    def probe(self, payload):
        from recording import segment_audio_timing

        answer = subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")
        with patch("recording.subprocess.run", return_value=answer):
            return segment_audio_timing(Path("segment-000000.mkv"))

    def test_timing_is_the_first_packet_from_the_file_start_and_the_sample_count(self):
        packets = [{"pts_time": "0.042000"}, {"pts_time": "0.021000"}, {"pts_time": "0.064000"}]
        first, length = self.probe({"format": {"start_time": "0.000000"}, "streams": self.AAC, "packets": packets})
        self.assertAlmostEqual(first, 0.021, places=6)
        # A first segment whose file starts at its priming delay: the concat demuxer removes it.
        first, _ = self.probe({"format": {"start_time": "0.021000"}, "streams": self.AAC, "packets": packets})
        self.assertAlmostEqual(first, 0.0, places=6)
        self.assertAlmostEqual(length, 3 * 1024 / 48000, places=9)

    def test_a_segment_without_usable_audio_timing_is_refused(self):
        for payload in (
            {"streams": self.AAC, "packets": []}, {"packets": [{"pts_time": "0"}]}, {}, ["packets"],
            {"streams": self.AAC, "packets": [{"pts_time": "0"}]}, {"format": {}, "streams": self.AAC, "packets": [{"pts_time": "0"}]},
            {"format": {"start_time": "x"}, "streams": self.AAC, "packets": [{"pts_time": "0"}]},
            {"format": self.START, "streams": [{"codec_name": "opus", "sample_rate": "48000"}], "packets": [{"pts_time": "0"}]},
            {"format": self.START, "streams": [{"codec_name": "aac", "sample_rate": "0"}], "packets": [{"pts_time": "0"}]},
            {"format": self.START, "streams": [{"codec_name": "aac"}], "packets": [{"pts_time": "0"}]},
            {"format": self.START, "streams": self.AAC, "packets": [{"pts_time": "nan"}]},
            {"format": self.START, "streams": self.AAC, "packets": [{"pts_time": "x"}]},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.probe(payload)


class AudioAnchoredDurationTests(unittest.TestCase):
    def test_each_segment_starts_where_the_previous_audio_ends(self):
        from recording import audio_anchored_durations

        # Audio of 5 s starting at 0.021 in the first segment and at 0.000 in the next.
        durations, fallbacks = audio_anchored_durations([(0.021, 5.0), (0.0, 5.0), (0.013, 4.5)])
        self.assertEqual([round(value, 6) for value in durations], [5.021, 4.987])
        self.assertEqual(fallbacks, 0)
        self.assertEqual(audio_anchored_durations([(0.0, 5.0)]), ([], 0))

    def test_positions_telescope_so_rounding_never_accumulates(self):
        from recording import audio_anchored_durations

        timings = [(0.001 * (index % 3), 234 * 1024 / 48000) for index in range(120)]
        durations, fallbacks = audio_anchored_durations(timings)
        self.assertEqual(fallbacks, 0)
        # Segment k starts at the sum of the earlier durations; its audio then starts at
        # k audio lengths exactly, whatever each segment's own first timestamp was.
        start = sum(durations[:119]) + timings[119][0]
        self.assertAlmostEqual(start - timings[0][0], 119 * 234 * 1024 / 48000, places=9)

    def test_one_unmeasurable_middle_segment_costs_only_its_own_placement(self):
        from recording import audio_anchored_durations

        # gaulatti/alana#38: the fifth of ten segments cannot be measured.
        length = 234 * 1024 / 48000
        timings = [(0.002, length)] * 10
        timings[4] = None
        durations, fallbacks = audio_anchored_durations(timings)
        self.assertEqual(fallbacks, 1)
        # Every other segment keeps its audio anchor.
        for index, duration in enumerate(durations):
            with self.subTest(segment=index):
                if index == 4:
                    self.assertIsNone(duration, "placed by its container duration")
                elif index == 3:
                    # Ends at its own audio end; the unmeasured next segment's lead is unknown.
                    self.assertAlmostEqual(duration, 0.002 + length, places=9)
                else:
                    self.assertAlmostEqual(duration, length, places=9)

    def test_audio_that_does_not_continue_falls_back_for_that_segment_only(self):
        from recording import audio_anchored_durations

        for timings, expected in (
            ([(0.0, 1.0), (1.0, 1.0)], [None]),
            ([(0.0, 1.0), (2.0, 1.0)], [None]),
            ([(0.0, float("nan")), (0.0, 1.0)], [None]),
            ([(0.0, 1.0), (2.0, 1.0), (0.0, 1.0)], [None, 3.0]),
        ):
            with self.subTest(timings=timings):
                durations, fallbacks = audio_anchored_durations(timings)
                self.assertEqual(durations, expected)
                self.assertEqual(fallbacks, 1)

    def test_every_segment_unmeasurable_is_the_join_before_32(self):
        from recording import audio_anchored_durations

        self.assertEqual(audio_anchored_durations([None, None, None]), ([None, None], 3))


class FinalizeJoinTests(unittest.TestCase):
    """finalize_recording's join, with ffmpeg and ffprobe faked at the subprocess boundary (#32)."""

    OPERATION = "0123456789abcdef"

    def setUp(self):
        import hashlib

        self.temp = tempfile.TemporaryDirectory()
        self.store = RecordingStore(Path(self.temp.name))
        self.operation = self.store.operation_dir(self.OPERATION)
        self.operation.mkdir(parents=True)
        self.records = []
        for sequence in range(3):
            segment = self.operation / f"segment-{sequence:06d}.mkv"
            segment.write_bytes(b"fictional segment %d" % sequence)
            self.records.append({"sequence": sequence, "file": segment.name, "sha256": hashlib.sha256(segment.read_bytes()).hexdigest()})
        self.state = {
            "enabled": True, "state": "active", "operationId": self.OPERATION, "segmentCount": 3,
            "errors": 0, "restarts": 0, "finalizationState": "not-requested",
        }
        self.store.save(self.state)
        self.remuxes = []

    def tearDown(self):
        self.temp.cleanup()

    def run_finalize(self, span_answer):
        """span_answer(segment_name) returns the ffprobe packet JSON, or raises."""
        from recording import finalize_recording

        def fake_run(command, *args, **kwargs):
            if command[0] == "ffprobe" and "format=start_time:stream=codec_name,sample_rate:packet=pts_time" in command:
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(span_answer(Path(command[-1]).name)), stderr="")
            if command[0] == "ffmpeg":
                self.remuxes.append((self.operation / "concat.txt").read_text(encoding="utf-8"))
                (Path(kwargs["cwd"]) / command[-1]).write_bytes(b"fictional mp4")
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected command {command[0]}")

        metadata = {
            "bytes": 13, "durationSeconds": 15.0, "videoCodec": "h264", "audioCodec": "aac", "width": 160,
            "height": 90, "fps": "30/1", "audioRate": 48000, "audioChannels": 2,
        }
        with patch("recording.harvest_segments", return_value=self.records), patch("recording.subprocess.run", side_effect=fake_run), \
                patch("recording.probe_media", return_value=metadata), patch("recording.log_event") as events:
            result = finalize_recording(self.store, self.state)
        return result, events

    @staticmethod
    def packets(first, count=234, step=1024 / 48000):
        return {"format": {"start_time": "0.000000"}, "streams": [{"codec_name": "aac", "sample_rate": "48000"}],
                "packets": [{"pts_time": f"{first + index * step:.6f}"} for index in range(count)]}

    def saved(self):
        return self.store.load()

    def test_readable_segments_join_exactly_by_their_audio(self):
        result, events = self.run_finalize(lambda name: self.packets(0.021))
        self.assertTrue(result)
        self.assertEqual(self.saved()["finalizationMethod"], "exact")
        self.assertEqual(self.saved()["finalizationState"], "verified")
        concat = self.remuxes[0]
        # 234 AAC packets of 1024 samples at 48 kHz: 4.992 s each, the last segment unplaced.
        self.assertEqual(concat.count("duration 4.992000\n"), 2)
        self.assertEqual(concat.count("duration "), 2)
        self.assertEqual([line for line in concat.splitlines() if line.startswith("file ")], [f"file '{r['file']}'" for r in self.records])
        self.assertEqual(json.loads((self.operation / "manifest.json").read_text(encoding="utf-8"))["finalizationMethod"], "exact")
        self.assertEqual(self.saved()["fallbackSegments"], 0)
        self.assertFalse([call for call in events.mock_calls if call.args[2:3] == ("span-unavailable",)])

    def test_one_unmeasurable_segment_keeps_every_other_anchor_and_the_recording(self):
        # gaulatti/alana#38: a fallback costs only the failing segment's own placement.
        length = 234 * 1024 / 48000
        failures = {
            # segment 1 of 0..2 has no audio: segment 0 ends at its audio end, segment 1 by its container.
            "no audio packets": (
                lambda name: {**self.packets(0.0), "packets": []} if name.endswith("1.mkv") else self.packets(0.0),
                [f"duration {length:.6f}", None],
            ),
            # the last segment is unreadable: segment 0 anchored to segment 1, segment 1 to its own audio end.
            "unreadable timing": (
                lambda name: {**self.packets(0.0), "packets": [{"pts_time": "x"}]} if name.endswith("2.mkv") else self.packets(0.0),
                [f"duration {length:.6f}", f"duration {length:.6f}"],
            ),
            # segment 1's audio starts after segment 0's ends: only segment 0 falls back.
            "audio that does not continue": (
                lambda name: self.packets(9.0) if name.endswith("1.mkv") else self.packets(0.0),
                [None, f"duration {9.0 + length:.6f}"],
            ),
        }
        for case, (answer, expected) in failures.items():
            with self.subTest(case=case):
                self.remuxes.clear()
                self.state.update(state="active", finalizationState="not-requested")
                self.state.pop("finalizationMethod", None)
                result, events = self.run_finalize(answer)
                self.assertTrue(result)
                saved = self.saved()
                self.assertEqual((saved["state"], saved["finalizationMethod"], saved["fallbackSegments"]), ("complete", "fallback", 1))
                manifest = json.loads((self.operation / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual((manifest["finalizationMethod"], manifest["fallbackSegments"]), ("fallback", 1))
                lines = self.remuxes[0].splitlines()
                placed = []
                for index, record in enumerate(self.records[:-1]):
                    position = lines.index(f"file '{record['file']}'")
                    following = lines[position + 1] if position + 1 < len(lines) else ""
                    placed.append(following if following.startswith("duration ") else None)
                self.assertEqual(placed, expected)
                events.assert_any_call("finalize", "finalizing", "span-unavailable", 1)

    def test_every_segment_unmeasurable_is_the_join_before_32_and_keeps_the_recording(self):
        failures = {
            "probe failure": lambda name: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["ffprobe"])),
            "not json": lambda name: (_ for _ in ()).throw(json.JSONDecodeError("bad", "", 0)),
        }
        for case, answer in failures.items():
            with self.subTest(case=case):
                self.remuxes.clear()
                self.state.update(state="active", finalizationState="not-requested")
                self.state.pop("finalizationMethod", None)
                result, events = self.run_finalize(answer)
                self.assertTrue(result)
                saved = self.saved()
                self.assertEqual((saved["state"], saved["finalizationState"], saved["finalizationMethod"]), ("complete", "verified", "fallback"))
                self.assertEqual(json.loads((self.operation / "manifest.json").read_text(encoding="utf-8"))["finalizationMethod"], "fallback")
                self.assertEqual(saved["fallbackSegments"], 3)
                self.assertEqual(self.remuxes, ["".join(f"file '{r['file']}'\n" for r in self.records)], "the join before #32, every segment kept")
                events.assert_any_call("finalize", "finalizing", "span-unavailable", 3)
                self.assertTrue((self.operation / "program.mp4").exists())

    def test_a_changed_segment_still_fails_before_any_join(self):
        (self.operation / "segment-000001.mkv").write_bytes(b"changed")
        result, _ = self.run_finalize(lambda name: self.packets(0.0))
        self.assertFalse(result)
        self.assertEqual(self.saved()["finalizationState"], "failed")
        self.assertEqual(self.remuxes, [])


class RecordingAudioChainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        environment = patch.dict(os.environ, {"ALANA_RUNTIME_METRICS_FILE": str(self.root / "runtime-metrics.json")})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("ALANA_PROCESSED_AUDIO", "ALANA_LOUDNESS_TARGET", "ALANA_TRUE_PEAK_CEILING"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.temp.cleanup()

    def test_recorder_applies_the_same_chain_as_the_broadcast_encoders(self):
        import audio_chain

        # The switch defaults on: unset in this environment.
        self.assertNotIn("ALANA_PROCESSED_AUDIO", os.environ)
        command = capture_command(self.root, 0, 5)
        graph = command[command.index("-filter_complex") + 1]
        self.assertEqual(graph, audio_chain.filter_graph("1:a:0", "aout", -16.0, -1.0))
        self.assertEqual(command[command.index("-filter_complex") + 2 : command.index("-filter_complex") + 4], ["-map", "[aout]"])
        self.assertNotIn("1:a:0", command[command.index("-filter_complex") + 2 :])
        self.assertEqual(command[command.index("-ar") + 1], "48000")

    def test_kill_switch_restores_todays_recorder_command(self):
        os.environ["ALANA_PROCESSED_AUDIO"] = "off"
        command = capture_command(self.root, 0, 5)
        self.assertNotIn("-filter_complex", command)
        self.assertEqual(command[command.index("-map") : command.index("-map") + 4], ["-map", "0:v:0", "-map", "1:a:0"])

    def test_metered_capture_feeds_the_recording_loudness_metric(self):
        frames = b"frame:0 pts:0\nlavfi.r128.I=-16.200\nlavfi.r128.true_peak=0.5\n"
        process = subprocess.Popen(["sh", "-c", 'printf "$0" >&2', frames.decode()], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        with patch("recording.subprocess.Popen", return_value=process) as popen, patch("recording.capture_environment", return_value={}):
            from recording import start_capture

            self.assertIs(start_capture(["ffmpeg"]), process)
        process.wait()
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.PIPE)
        path = self.root / "loudness" / "recording.json"
        expected = {"integrated": -16.2, "true_peak": -6.02}
        values = None
        deadline = time.monotonic() + 5
        # The meter thread writes the first frame at once and the rest at end of stream.
        while values != expected and time.monotonic() < deadline:
            try:
                values = json.loads(path.read_text(encoding="utf-8"))["values"]
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            time.sleep(0.05)
        self.assertEqual(values, expected)

    def test_unmetered_capture_discards_stderr_with_the_kill_switch(self):
        os.environ["ALANA_PROCESSED_AUDIO"] = "off"
        with patch("recording.subprocess.Popen") as popen, patch("recording.capture_environment", return_value={}):
            from recording import start_capture

            start_capture(["ffmpeg"])
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertFalse((self.root / "loudness").exists())

    def test_meter_keeps_draining_when_the_metric_cannot_be_written(self):
        from recording import meter

        lines = iter(["lavfi.r128.I=-16.0\n", "lavfi.r128.I=-15.0\n", "lavfi.r128.I=-14.0\n"])
        with patch("recording.monitor_loudness", side_effect=lambda stream, path: (next(stream), (_ for _ in ()).throw(OSError("read-only")))):
            meter(lines, self.root / "loudness" / "recording.json")
        self.assertEqual(list(lines), [])


class ScriptedEvent:
    """threading.Event stand-in for run_supervisor: every wait returns at once, as scripted.

    A scripted wait is True (shutdown requested), False (keep going), "stop" (return
    False, then report shutdown), or a callable run before returning False.
    """

    def __init__(self, waits=(), preset=False):
        self.flag = preset
        self.waits = list(waits)

    def set(self):
        self.flag = True

    def is_set(self):
        return self.flag

    def wait(self, _timeout=None):
        if not self.waits:
            return self.flag
        step = self.waits.pop(0)
        if callable(step):
            step()
            return False
        if step == "stop":
            self.flag = True
            return False
        self.flag = self.flag or step
        return step


class RecordingHelperUnitTests(unittest.TestCase):
    """recording.py helpers with the filesystem in a temporary directory and every process mocked."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_json_lines_are_appended_one_per_record(self):
        from recording import append_json_line

        path = self.root / "nested" / "manifest.jsonl"
        append_json_line(path, {"sequence": 1})
        append_json_line(path, {"sequence": 2})
        self.assertEqual([json.loads(line)["sequence"] for line in path.read_text().splitlines()], [1, 2])

    def test_positive_settings_refuse_zero_and_text(self):
        from recording import parse_positive

        for value in ("0", "x", "-1"):
            with self.subTest(value=value), patch.dict(os.environ, {"RECORDING_TEST_VALUE": value}):
                with self.assertRaises(ValueError):
                    parse_positive("RECORDING_TEST_VALUE", 5)
        self.assertEqual(parse_positive("RECORDING_UNSET_TEST_VALUE", 5), 5)

    def test_tree_size_skips_unreadable_entries_and_survives_an_unreadable_tree(self):
        from recording import tree_size

        unreadable = Mock()
        unreadable.is_file.side_effect = OSError("gone")
        readable = Mock()
        readable.is_file.return_value = True
        readable.is_symlink.return_value = False
        readable.stat.return_value.st_size = 7
        root = Mock()
        root.rglob.return_value = [unreadable, readable]
        self.assertEqual(tree_size(root), 7)
        root.rglob.side_effect = OSError("unreadable")
        self.assertEqual(tree_size(root), 0)

    def test_an_invalid_operation_has_no_directory(self):
        with self.assertRaises(ValueError):
            RecordingStore(self.root).operation_dir("../escape")

    def test_an_unknown_persisted_state_loads_as_a_corrupt_manifest(self):
        store = RecordingStore(self.root)
        store.state_file.write_text(json.dumps({"state": "exploded", "operationId": None}), encoding="utf-8")
        state = store.load()
        self.assertEqual((state["state"], state["error"]), ("failed", "manifest-corrupt"))

    def test_retention_reads_finish_times_and_skips_unstattable_directories(self):
        class Directory:
            def __init__(self, name, mtime=None):
                self.name = name
                self.mtime = mtime

            def __lt__(self, other):
                return self.name < other.name

            def __truediv__(self, child):
                return (self.name, child)

            def is_dir(self):
                return True

            def stat(self):
                if self.mtime is None:
                    raise OSError("vanished")
                return Mock(st_mtime=self.mtime)

        recent = time.time()
        old = time.time() - 7200
        directories = [
            Directory("a-unstattable"),
            Directory("b-finished-long-ago", recent),
            Directory("c-unparseable-finish", old),
            Directory("d-no-finish-time", recent),
            Directory("e-finished-just-now", old),
        ]
        summaries = {
            ("b-finished-long-ago", "manifest.json"): {"finalizedAt": "2000-01-01T00:00:00Z"},
            ("c-unparseable-finish", "manifest.json"): {"stoppedAt": "not-a-time"},
            ("d-no-finish-time", "manifest.json"): {"stoppedAt": 5},
            ("e-finished-just-now", "manifest.json"): {"finalizedAt": datetime_now_z()},
        }
        store = Mock()
        store.operations_dir.iterdir.return_value = directories
        with patch("recording.read_json", side_effect=summaries.get), patch("recording.shutil.rmtree") as rmtree:
            removed = cleanup_retention(store, 1, None)
        self.assertEqual(removed, 2)
        self.assertEqual([call.args[0].name for call in rmtree.call_args_list], ["b-finished-long-ago", "c-unparseable-finish"])

    def test_frame_rates_are_closed_text(self):
        from recording import frame_rate

        self.assertEqual(frame_rate("30000/1001"), "30000/1001")
        self.assertEqual(frame_rate("30/0"), "unknown")
        self.assertEqual(frame_rate(30), "unknown")

    def probe(self, payload, path=None):
        from recording import probe_media

        if path is None:
            path = Mock()
            path.stat.return_value.st_size = 1
        answer = subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")
        with patch("recording.subprocess.run", return_value=answer) as run:
            result = probe_media(path)
        self.assertEqual(run.call_args.args[0][0], "ffprobe")
        return result

    def test_probe_media_reads_bounded_metadata(self):
        path = Mock()
        path.stat.return_value.st_size = 99
        path.__str__ = Mock(return_value="segment-000000.mkv")
        payload = {
            "format": {"duration": "2.5"},
            "streams": ["noise", {"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360, "r_frame_rate": "30/1"},
                        {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2}],
        }
        self.assertEqual(
            self.probe(payload, path),
            {"durationSeconds": 2.5, "bytes": 99, "videoCodec": "h264", "audioCodec": "aac", "width": 640, "height": 360,
             "fps": "30/1", "audioRate": 48000, "audioChannels": 2},
        )
        sparse = {"format": {"duration": "1", "size": "5"}, "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
        self.assertEqual(self.probe(sparse)["videoCodec"], "unknown")

    def test_probe_media_refuses_incomplete_or_empty_media(self):
        video = {"codec_type": "video"}
        audio = {"codec_type": "audio"}
        for payload in (
            ["streams"],
            {"streams": [video, audio]},
            {"format": {"duration": "1", "size": "1"}, "streams": [video]},
            {"format": {"duration": "0", "size": "1"}, "streams": [video, audio]},
            {"format": {"duration": "1", "size": "0"}, "streams": [video, audio]},
            {"format": {"duration": "1", "size": "1"}, "streams": [audio, "noise"]},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.probe(payload)

    def test_segment_sequences_come_only_from_segment_names(self):
        from recording import segment_sequence

        self.assertEqual(segment_sequence(Path("segment-000012.mkv")), 12)
        with self.assertRaises(ValueError):
            segment_sequence(Path("segment-12.mkv"))

    def test_manifest_records_refuse_corrupt_lines(self):
        path = self.root / "manifest.jsonl"
        path.write_text('{"sequence": 0}\n{"sequence": 1}\n', encoding="utf-8")
        self.assertEqual([item["sequence"] for item in manifest_records(path)], [0, 1])
        for text in ("{not json\n", "[1]\n", '{"sequence": "1"}\n'):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    manifest_records(path)

    def test_a_finished_summary_is_saved_with_the_latest_segment_metadata(self):
        from recording import refresh_summary

        store = Mock()
        state = {"state": "complete"}
        records = [{"bytes": 2, "durationSeconds": 1.0, "videoCodec": "old"},
                   {"bytes": 3, "durationSeconds": 2.0, "videoCodec": "h264", "width": 640}]
        refresh_summary(store, state, records)
        store.save.assert_called_once_with(state)
        store.save_active_progress.assert_not_called()
        self.assertEqual((state["segmentCount"], state["bytes"], state["durationSeconds"]), (2, 5, 3.0))
        self.assertEqual((state["videoCodec"], state["width"], state["height"]), ("h264", 640, None))

    def test_harvest_records_new_segments_and_quarantines_unreadable_ones(self):
        store = RecordingStore(self.root)
        operation = store.operation_dir("f" * 16)
        operation.mkdir()
        for sequence in range(4):
            (operation / f"segment-{sequence:06d}.mkv").write_bytes(b"segment %d" % sequence)
        (operation / "segment-x.mkv").write_bytes(b"not a segment")
        (operation / "manifest.jsonl").write_text('{"sequence": 0, "file": "segment-000000.mkv"}\n', encoding="utf-8")
        state = {"state": "complete", "operationId": "f" * 16, "errors": 0}
        metadata = {"durationSeconds": 1.0, "bytes": 9, "videoCodec": "h264", "audioCodec": "aac", "width": 640,
                    "height": 360, "fps": "30/1", "audioRate": 48000, "audioChannels": 2}

        def probe(path):
            if path.name == "segment-000001.mkv":
                return metadata
            raise ValueError("unreadable")

        real_replace = os.replace

        def replace(source, target):
            if str(target).endswith("segment-000003.mkv.corrupt"):
                raise OSError("read-only")
            return real_replace(source, target)

        with patch("recording.probe_media", side_effect=probe), patch("recording.os.replace", side_effect=replace):
            records = harvest_segments(store, state, include_latest=True)
        self.assertEqual([item["sequence"] for item in records], [0, 1])
        self.assertEqual(len(records[1]["sha256"]), 64)
        self.assertEqual(state["errors"], 2)
        self.assertTrue((operation / "segment-000002.mkv.corrupt").exists())
        self.assertTrue((operation / "segment-000003.mkv").exists(), "a quarantine that cannot be renamed leaves the file")
        self.assertEqual(len(manifest_records(operation / "manifest.jsonl")), 2)

    def test_capture_refuses_an_unusable_frame_rate(self):
        for fps in ("abc", "1/0", "0"):
            with self.subTest(fps=fps), patch.dict(os.environ, {"FPS": fps}), self.assertRaises(ValueError):
                capture_command(self.root, 0, 5)

    def test_capture_environment_finds_the_pulse_server(self):
        from recording import capture_environment

        base = {"XDG_RUNTIME_DIR": str(self.root)}
        info = subprocess.CompletedProcess([], 0, stdout="Server Name: pulse\nServer String: unix:/run/pulse\nOther: x\n", stderr="")
        with patch.dict(os.environ, base, clear=True), patch("recording.subprocess.run", return_value=info):
            self.assertEqual(capture_environment()["PULSE_SERVER"], "unix:/run/pulse")
        silent = subprocess.CompletedProcess([], 0, stdout="Server Name: pulse\n", stderr="")
        with patch.dict(os.environ, base, clear=True), patch("recording.subprocess.run", return_value=silent):
            self.assertNotIn("PULSE_SERVER", capture_environment())
        with patch.dict(os.environ, base, clear=True), patch("recording.subprocess.run", side_effect=OSError("no pactl")):
            self.assertNotIn("PULSE_SERVER", capture_environment())
            (self.root / "pulse").mkdir()
            (self.root / "pulse" / "native").write_bytes(b"")
            self.assertEqual(capture_environment()["PULSE_SERVER"], f"unix:{self.root / 'pulse' / 'native'}")

    def test_next_sequence_ignores_files_that_only_look_like_segments(self):
        (self.root / "segment-000002.mkv").write_bytes(b"closed")
        (self.root / "segment-notes.txt").write_bytes(b"other")
        self.assertEqual(next_sequence(self.root), 3)

    def test_a_controller_starts_its_monitor_thread_by_default(self):
        with patch("recording.threading.Thread") as thread:
            RecordingController(self.root, ready=lambda: True)
        self.assertTrue(thread.call_args.kwargs["daemon"])
        thread.return_value.start.assert_called_once_with()

    def test_dropped_frames_are_the_highest_reported(self):
        from recording import read_dropped_frames

        progress = self.root / "capture-progress.txt"
        progress.write_text("drop_frames=2\nframe=9\ndrop_frames=5\ndrop_frames=x\n", encoding="utf-8")
        self.assertEqual(read_dropped_frames(progress), 5)
        self.assertEqual(read_dropped_frames(self.root / "missing.txt"), 0)

    def test_terminate_stops_gracefully_then_kills(self):
        from recording import terminate_process

        finished = Mock()
        finished.poll.return_value = 0
        terminate_process(finished)
        finished.send_signal.assert_not_called()

        graceful = Mock()
        graceful.poll.return_value = None
        terminate_process(graceful, timeout=1)
        graceful.send_signal.assert_called_once_with(signal.SIGINT)
        graceful.kill.assert_not_called()

        stubborn = Mock()
        stubborn.poll.return_value = None
        stubborn.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 1), 0]
        terminate_process(stubborn, timeout=1)
        stubborn.kill.assert_called_once_with()

    def test_finalization_without_segments_fails_even_when_no_manifest_can_be_written(self):
        from recording import finalize_recording

        store = RecordingStore(self.root)
        state = {"state": "active", "operationId": "not-an-operation", "errors": 0}
        with patch("recording.harvest_segments", return_value=[]), patch("recording.log_event"):
            self.assertFalse(finalize_recording(store, state))
        self.assertEqual((state["state"], state["error"]), ("failed", "finalize-failed"))


def datetime_now_z():
    from recording import now

    return now()


class SupervisorPathTests(unittest.TestCase):
    """run_supervisor's lifecycle paths, with capture, disk, harvest and finalization mocked."""

    OPERATION = "e" * 16
    HEALTHY = {"healthy": True, "freeBytes": 100, "usageBytes": 1, "quotaBytes": 1000, "minFreeBytes": 10}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = RecordingStore(self.root)
        self.store.operation_dir(self.OPERATION).mkdir()
        self.handlers = {}
        environment = patch.dict(os.environ, {"RECORDING_QUOTA_BYTES": "1000", "RECORDING_MIN_FREE_BYTES": "10", "RECORDING_MAX_RESTARTS": "2"})
        environment.start()
        self.addCleanup(environment.stop)

    def save(self, state="requested", operation_id=None, **extra):
        self.store.save({
            "enabled": True, "state": state, "operationId": operation_id or self.OPERATION, "segmentCount": 0, "bytes": 0,
            "durationSeconds": 0.0, "droppedFrames": 0, "errors": 0, "restarts": 0, "finalizationState": "not-requested", **extra,
        })

    def supervise(self, *, event=None, disks=(), harvest=None, polls=(), on_start=None, finalize=True, operation=None):
        process = Mock(pid=4321)
        polls = list(polls)
        process.poll.side_effect = lambda: polls.pop(0) if polls else 0
        disks = list(disks)
        event = event or ScriptedEvent()

        def start_capture(_command):
            if on_start:
                on_start()
            return process

        with (
            patch("recording.threading.Event", return_value=event),
            patch("recording.signal.signal", side_effect=lambda signum, handler: self.handlers.__setitem__(signum, handler)),
            patch("recording.disk_snapshot", side_effect=lambda *_: disks.pop(0) if disks else dict(self.HEALTHY)),
            patch("recording.harvest_segments", side_effect=harvest or (lambda store, state, include_latest: [])),
            patch("recording.capture_command", return_value=["ffmpeg"]),
            patch("recording.start_capture", side_effect=start_capture),
            patch("recording.terminate_process") as terminate,
            patch("recording.read_dropped_frames", return_value=0),
            patch("recording.finalize_recording", return_value=finalize) as finalized,
            patch("recording.log_event"),
        ):
            result = run_supervisor(self.root, operation or self.OPERATION)
        return result, terminate, finalized

    def test_only_the_current_live_operation_is_supervised(self):
        self.save("idle")
        self.assertEqual(self.supervise()[0], 2)
        self.save("requested")
        self.assertEqual(self.supervise(operation="f" * 16)[0], 2)

    def test_a_finalizing_operation_is_finalized_and_signals_request_shutdown(self):
        event = ScriptedEvent()
        for finalize, expected in ((True, 0), (False, 1)):
            with self.subTest(finalize=finalize):
                self.save("finalizing")
                result, _, finalized = self.supervise(event=event, finalize=finalize)
                self.assertEqual(result, expected)
                finalized.assert_called_once()
        self.assertEqual(set(self.handlers), {signal.SIGTERM, signal.SIGINT})
        self.handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.assertTrue(event.is_set())

    def test_preflight_refuses_exhausted_disk_and_quota_and_a_corrupt_manifest(self):
        for disk, error in (({"freeBytes": 1, "usageBytes": 0}, "disk-exhausted"), ({"freeBytes": 100, "usageBytes": 1000}, "quota-exhausted")):
            with self.subTest(error=error):
                self.save()
                self.assertEqual(self.supervise(disks=[disk])[0], 1)
                self.assertEqual((self.store.load()["state"], self.store.load()["error"]), ("failed", error))
        self.save()

        def corrupt(store, state, include_latest):
            raise ValueError("manifest-corrupt")

        self.assertEqual(self.supervise(harvest=corrupt)[0], 1)
        self.assertEqual(self.store.load()["error"], "manifest-corrupt")

    def test_a_lifecycle_change_before_capture_starts_is_honoured(self):
        self.save()
        result, terminate, finalized = self.supervise(on_start=lambda: self.save("finalizing"))
        self.assertEqual(result, 0)
        terminate.assert_called_once()
        self.assertTrue(finalized.call_args.args[1]["stoppedAt"])
        self.save()
        result, _, finalized = self.supervise(on_start=lambda: self.save("complete"))
        self.assertEqual(result, 2)
        finalized.assert_not_called()

    def test_another_operation_taking_over_shuts_the_capture_down(self):
        self.save()
        event = ScriptedEvent([lambda: self.save("active", operation_id="f" * 16)])
        result, terminate, _ = self.supervise(event=event, polls=[None, None])
        self.assertEqual(result, 0)
        terminate.assert_called_once()
        self.assertIsNone(self.store.load()["supervisorPid"])

    def test_a_stop_seen_while_capturing_finalizes(self):
        self.save()
        result, terminate, finalized = self.supervise(event=ScriptedEvent([lambda: self.save("finalizing")]), polls=[None])
        self.assertEqual(result, 0)
        terminate.assert_called_once()
        finalized.assert_called_once()

    def test_a_corrupt_manifest_while_capturing_fails_once_capture_ends(self):
        self.save()

        def harvest(store, state, include_latest):
            if not include_latest and state.get("state") == "active":
                raise ValueError("manifest-corrupt")
            return []

        result, terminate, _ = self.supervise(event=ScriptedEvent([False]), harvest=harvest, polls=[None])
        self.assertEqual(result, 1)
        terminate.assert_called_once()
        self.assertEqual(self.store.load()["error"], "manifest-corrupt")

    def test_a_stop_found_by_the_harvest_ends_capture_then_restart_backoff_honours_shutdown(self):
        self.save()

        def harvest(store, state, include_latest):
            if not include_latest:
                state["state"] = "finalizing"
            return []

        result, terminate, _ = self.supervise(event=ScriptedEvent([False, True]), harvest=harvest, polls=[None])
        self.assertEqual(result, 0)
        terminate.assert_called_once()
        self.assertEqual(self.store.load()["restarts"], 1)

    def test_disk_and_quota_exhaustion_while_capturing_fail_the_recording(self):
        for disk, error in (({"freeBytes": 1, "usageBytes": 0}, "disk-exhausted"), ({"freeBytes": 100, "usageBytes": 1000}, "quota-exhausted")):
            with self.subTest(error=error):
                self.save()
                result, terminate, _ = self.supervise(event=ScriptedEvent([False]), disks=[dict(self.HEALTHY), disk], polls=[None])
                self.assertEqual(result, 1)
                terminate.assert_called_once()
                self.assertEqual(self.store.load()["error"], error)

    def test_a_refused_progress_save_while_capturing_stops_the_capture(self):
        self.save()
        with patch.object(RecordingStore, "save_active_progress", side_effect=[True, False, True]):
            result, terminate, _ = self.supervise(event=ScriptedEvent([False, True]), polls=[None])
        self.assertEqual(result, 0)
        terminate.assert_called_once()

    def test_a_shutdown_during_restart_backoff_ends_supervision(self):
        self.save()
        result, _, _ = self.supervise(event=ScriptedEvent(["stop"]), polls=[0])
        self.assertEqual(result, 0)
        self.assertEqual(self.store.load()["restarts"], 1)
        self.save()
        self.assertEqual(self.supervise(event=ScriptedEvent(preset=True))[0], 0)


class RecordingControllerPathTests(unittest.TestCase):
    """RecordingController commands and supervision, with the supervisor process and disk mocked."""

    OPERATION = "a" * 16
    HEALTHY = {"healthy": True, "freeBytes": 100, "usageBytes": 1, "quotaBytes": 1000, "minFreeBytes": 10}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = patch.dict(os.environ, {"RECORDING_QUOTA_BYTES": "1000", "RECORDING_MIN_FREE_BYTES": "10", "RECORDING_MAX_RESTARTS": "2"})
        environment.start()
        self.addCleanup(environment.stop)
        for target in ("recording.log_event",):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def controller(self, ready=True, **options):
        controller = RecordingController(self.root, ready=lambda: ready, start_monitor=False, **options)
        self.addCleanup(controller.close)
        return controller

    def save(self, controller, state, operation_id=None, **extra):
        controller.store.save({"enabled": True, "state": state, "operationId": operation_id or self.OPERATION,
                               "errors": 0, "restarts": 0, "finalizationState": "not-requested", **extra})

    def test_spawn_waits_for_readiness_and_for_a_running_supervisor(self):
        controller = self.controller(ready=False)
        self.save(controller, "requested")
        with patch("recording.subprocess.Popen") as popen:
            controller._spawn()
            popen.assert_not_called()
            ready = self.controller()
            ready.process = Mock()
            ready.process.poll.return_value = None
            ready._spawn()
            popen.assert_not_called()

    def test_spawn_fails_closed_on_an_invalid_operation(self):
        controller = self.controller()
        self.save(controller, "requested", operation_id="not-an-operation")
        with patch("recording.subprocess.Popen") as popen:
            controller._spawn()
        popen.assert_not_called()
        self.assertEqual(controller.store.load()["error"], "manifest-corrupt")

    def test_a_synthetic_controller_spawns_a_synthetic_supervisor(self):
        controller = self.controller(synthetic=True)
        self.save(controller, "requested")
        with patch("recording.subprocess.Popen") as popen:
            controller._spawn()
        command = popen.call_args.args[0]
        self.assertEqual(command[2:], ["supervise", "--root", str(self.root), "--operation", self.OPERATION, "--synthetic"])

    def becomes(self, controller, state, **extra):
        def spawn():
            current = controller.store.load()
            current.update(state=state, **extra)
            controller.store.save(current)
        return patch.object(controller, "_spawn", side_effect=spawn)

    def test_start_reports_activity_failure_and_replays(self):
        controller = self.controller()
        with patch("recording.disk_snapshot", return_value=dict(self.HEALTHY)), self.becomes(controller, "active"):
            status, state = controller.command("start", "start-1")
        self.assertEqual((status, state["commandResult"]["result"]), (202, "accepted"))
        duplicate_status, duplicate = controller.command("start", "start-1")
        self.assertEqual(duplicate_status, 202)
        self.assertTrue(duplicate["commandResult"]["duplicate"])
        conflict_status, conflict = controller.command("stop", "start-1")
        self.assertEqual(conflict_status, 409)
        self.assertEqual(conflict["error"], "idempotency key was already used")
        status, state = controller.command("start", "start-2")
        self.assertEqual((status, state["commandResult"]["result"]), (409, "already-active"))

        failing = self.controller()
        self.save(failing, "idle")
        with patch("recording.disk_snapshot", return_value=dict(self.HEALTHY)), self.becomes(failing, "failed", error="capture-failed"):
            status, state = failing.start("start-3")
        self.assertEqual((status, state["commandResult"]["result"]), (503, "capture-failed"))
        self.save(failing, "idle")
        with patch("recording.disk_snapshot", return_value=dict(self.HEALTHY)), self.becomes(failing, "failed"):
            status, state = failing.start("start-4")
        self.assertEqual((status, state["commandResult"]["result"]), (503, "capture-failed"))

    def test_start_refuses_an_unready_pipeline_and_an_exhausted_quota(self):
        status, state = self.controller(ready=False).start("start-unready")
        self.assertEqual((status, state["commandResult"]["result"]), (409, "pipeline-not-ready"))
        controller = self.controller()
        with patch("recording.disk_snapshot", return_value={**self.HEALTHY, "usageBytes": 1000}):
            status, state = controller.start("start-quota")
        self.assertEqual((status, state["error"]), (507, "quota-exhausted"))

    def test_stop_refuses_an_idle_recorder_and_replays(self):
        controller = self.controller()
        status, state = controller.command("stop", "stop-idle")
        self.assertEqual((status, state["commandResult"]["result"]), (409, "not-active"))
        status, state = controller.command("stop", "stop-idle")
        self.assertTrue(state["commandResult"]["duplicate"])

    def test_stop_signals_the_supervisor_and_reports_a_failed_finalization(self):
        controller = self.controller()
        self.save(controller, "active")
        running = Mock()
        running.poll.return_value = None
        controller.process = running
        with self.becomes(controller, "failed", error="finalize-failed"):
            status, state = controller.stop("stop-failed")
        running.send_signal.assert_called_once_with(signal.SIGTERM)
        self.assertEqual((status, state["commandResult"]["result"]), (500, "finalize-failed"))
        self.save(controller, "active")
        with self.becomes(controller, "failed"):
            status, state = controller.stop("stop-failed-without-reason")
        self.assertEqual((status, state["commandResult"]["result"]), (500, "finalize-failed"))

    def test_stop_that_never_finishes_times_out_as_failed(self):
        controller = self.controller()
        self.save(controller, "active")
        with patch.object(controller, "_spawn"), patch("recording.time.monotonic", side_effect=[0, 1, 10**6]), patch("recording.time.sleep") as sleep:
            status, state = controller.stop("stop-timeout")
        sleep.assert_called_once()
        self.assertEqual((status, state["error"], state["finalizationState"]), (500, "finalize-failed", "failed"))

    def test_the_monitor_restarts_an_exited_supervisor_until_exhausted(self):
        controller = self.controller()
        exited = Mock()
        exited.poll.return_value = 1
        for state, restarts, expected in (("active", 0, ("active", 1)), ("active", 2, ("failed", 3)), ("finalizing", 0, ("finalizing", 0))):
            with self.subTest(state=state, restarts=restarts):
                self.save(controller, state, restarts=restarts)
                controller.process = exited
                with patch.object(controller.closed, "wait", side_effect=[False, True]), patch.object(controller, "_spawn") as spawn:
                    controller._monitor()
                spawn.assert_called_once()
                self.assertIsNone(controller.process)
                saved = controller.store.load()
                self.assertEqual((saved["state"], saved["restarts"]), expected)
        self.save(controller, "active")
        with patch.object(controller.closed, "wait", side_effect=[False, True]), patch.object(controller, "_spawn") as spawn:
            controller._monitor()
        spawn.assert_called_once()

    def test_close_kills_a_supervisor_that_ignores_sigterm(self):
        controller = self.controller()
        stubborn = Mock()
        stubborn.poll.side_effect = [None, 0]
        stubborn.wait.side_effect = [subprocess.TimeoutExpired("supervisor", 20), 0]
        controller.process = stubborn
        controller.close()
        stubborn.send_signal.assert_called_once_with(signal.SIGTERM)
        stubborn.kill.assert_called_once_with()

    def test_synthetic_smoke_reports_capture_and_finalization_failures(self):
        for returncode, finalized, message in ((1, True, "synthetic capture failed"), (0, False, "synthetic finalization failed")):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory, (
                patch("recording.capture_environment", return_value={})
            ), patch("recording.subprocess.run", return_value=Mock(returncode=returncode)), (
                patch("recording.harvest_segments", return_value=[])
            ), patch("recording.finalize_recording", return_value=finalized):
                with self.assertRaisesRegex(RuntimeError, message):
                    synthetic_smoke(Path(directory), 2, 1)

    def test_main_runs_the_supervisor_or_a_bounded_smoke(self):
        import recording

        with patch("sys.argv", ["recording.py", "supervise", "--root", str(self.root), "--operation", self.OPERATION, "--synthetic"]), \
                patch("recording.run_supervisor", return_value=3) as supervise, self.assertRaises(SystemExit) as exited:
            recording.main()
        self.assertEqual(exited.exception.code, 3)
        self.assertTrue(supervise.call_args.kwargs["synthetic"])
        for arguments in (["--seconds", "1"], ["--seconds", "4", "--segment-seconds", "0"], ["--seconds", "4", "--segment-seconds", "4"]):
            with self.subTest(arguments=arguments), patch("sys.argv", ["recording.py", "smoke", "--root", str(self.root), *arguments]), \
                    self.assertRaises(SystemExit) as refused:
                recording.main()
            self.assertEqual(refused.exception.code, "invalid synthetic smoke duration")
        output = io.StringIO()
        with patch("sys.argv", ["recording.py", "smoke", "--root", str(self.root)]), \
                patch("recording.synthetic_smoke", return_value={"state": "complete"}) as smoke, redirect_stdout(output):
            recording.main()
        smoke.assert_called_once_with(self.root, 4, 1)
        self.assertEqual(json.loads(output.getvalue()), {"state": "complete"})

    def test_the_script_entry_point_runs_main(self):
        import runpy

        with patch("sys.argv", ["recording.py", "smoke", "--root", str(self.root), "--seconds", "1"]), self.assertRaises(SystemExit) as refused:
            runpy.run_path(str(Path(__file__).resolve().parents[1] / "recording.py"), run_name="__main__")
        self.assertEqual(refused.exception.code, "invalid synthetic smoke duration")
