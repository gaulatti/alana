"""Fail-closed paths of alana_metrics.py and the metrics-event.py command, read from real /metrics output."""

import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alana_metrics import Metrics, record_runtime_event

METRICS_EVENT = Path(__file__).resolve().parents[1] / "metrics-event.py"


def samples(output: str) -> dict[str, str]:
    """The exposition's samples, by series, without HELP and TYPE lines."""
    series = {}
    for line in output.splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            series[name] = value
    return series


class MetricsFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime_path = Path(self.temp.name) / "runtime.json"
        self.metrics = Metrics(self.runtime_path)

    def test_an_unknown_restart_reason_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown restart reason"):
            record_runtime_event(self.runtime_path, "restart", "rtmp", "bogus")
        self.assertFalse(self.runtime_path.exists())

    def test_an_out_of_range_restart_backoff_is_refused(self):
        for backoff in (-1.0, 3601.0, float("nan"), float("inf")):
            with self.subTest(backoff=backoff), self.assertRaisesRegex(ValueError, "invalid restart backoff"):
                record_runtime_event(self.runtime_path, "restart", "rtmp", "exit", backoff)
        self.assertFalse(self.runtime_path.exists())

    def test_labels_must_name_exactly_the_closed_schema(self):
        with self.assertRaisesRegex(ValueError, "do not match"):
            Metrics._validate({"other": "x"}, {"result": frozenset({"x"})})

    def test_resident_memory_falls_back_when_proc_is_unreadable(self):
        real_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if str(path) == "/proc/self/statm":
                raise OSError("no procfs")
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", autospec=True, side_effect=read_text):
            output = self.metrics.render({})
        self.assertGreater(float(samples(output)["alana_process_resident_memory_bytes"]), 0)

    def test_unknown_and_malformed_recording_values_render_as_unknown_or_zero(self):
        snapshot = {
            "recording": {
                "state": "exploded",
                "bytes": "many",
                "durationSeconds": None,
                "errors": "several",
                "restarts": None,
                "disk": {"freeBytes": "lots", "usageBytes": None},
            }
        }
        series = samples(self.metrics.render(snapshot))
        self.assertEqual(series['alana_recording_state{state="unknown"}'], "1")
        self.assertEqual(series['alana_recording_state{state="active"}'], "0")
        self.assertEqual(float(series["alana_recording_bytes"]), 0)
        self.assertEqual(float(series["alana_recording_duration_seconds"]), 0)
        self.assertEqual(series["alana_recording_errors_total"], "0")
        self.assertEqual(series["alana_recording_restarts_total"], "0")
        self.assertEqual(series["alana_recording_disk_free_bytes"], "0")
        self.assertEqual(series["alana_recording_disk_usage_bytes"], "0")

    def test_runtime_counters_outside_the_closed_sets_are_dropped(self):
        self.runtime_path.write_text(
            json.dumps(
                {
                    "restarts": {"rtmp|exit": 2, "no-separator": 1, "moon|exit": 1, "rtmp|meteor": 1, "audio|stall": "x"},
                    "stalls": {"rtmp": 3, "moon": 1, "audio": "x"},
                    "fallbacks": {"livekit": 1, "moon": 1, "audio": None},
                    "backoff": {"moon": {"count": 1}, "rtmp": "not-a-histogram"},
                }
            ),
            encoding="utf-8",
        )
        output = self.metrics.render({})
        series = samples(output)
        self.assertEqual(series['alana_stream_restarts_total{leg="rtmp",reason="exit"}'], "2")
        self.assertEqual(series['alana_stream_stalls_total{leg="rtmp"}'], "3")
        self.assertEqual(series['alana_software_fallbacks_total{leg="livekit"}'], "1")
        self.assertEqual([name for name in series if name.startswith("alana_stream_restarts_total")], ['alana_stream_restarts_total{leg="rtmp",reason="exit"}'])
        self.assertEqual([name for name in series if name.startswith("alana_stream_stalls_total")], ['alana_stream_stalls_total{leg="rtmp"}'])
        self.assertEqual([name for name in series if name.startswith("alana_software_fallbacks_total")], ['alana_software_fallbacks_total{leg="livekit"}'])
        self.assertNotIn("alana_restart_backoff_seconds", output)
        for unknown in ("moon", "meteor", "no-separator"):
            self.assertNotIn(unknown, output)


class MetricsEventCommandTests(unittest.TestCase):
    """metrics-event.py, run as the streaming supervisor runs it, against a temporary runtime file."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime_path = Path(self.temp.name) / "runtime.json"
        environment = mock.patch.dict(os.environ, {"ALANA_RUNTIME_METRICS_FILE": str(self.runtime_path)})
        environment.start()
        self.addCleanup(environment.stop)

    def run_command(self, *arguments):
        with mock.patch("sys.argv", ["metrics-event.py", *arguments]):
            runpy.run_path(str(METRICS_EVENT), run_name="__main__")

    def test_events_are_recorded_with_and_without_a_reason(self):
        self.run_command("stall", "rtmp")
        self.run_command("restart", "audio", "exit", "2.5")
        state = json.loads(self.runtime_path.read_text(encoding="utf-8"))
        self.assertEqual(state["stalls"], {"rtmp": 1})
        self.assertEqual(state["restarts"], {"audio|exit": 1})
        self.assertEqual(state["backoff"]["audio"]["count"], 1)

    def test_importing_the_command_records_nothing(self):
        namespace = runpy.run_path(str(METRICS_EVENT), run_name="metrics_event")
        self.assertTrue(callable(namespace["main"]))
        self.assertFalse(self.runtime_path.exists())

    def test_wrong_arguments_and_unknown_values_exit_without_recording(self):
        for arguments, message in (
            (("stall",), "usage: metrics-event.py EVENT LEG [REASON BACKOFF_SECONDS]"),
            (("restart", "rtmp", "bogus", "1"), "unknown restart reason"),
            (("restart", "rtmp", "exit", "soon"), "could not convert string to float: 'soon'"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit) as exited:
                self.run_command(*arguments)
            self.assertEqual(exited.exception.code, message)
        self.assertFalse(self.runtime_path.exists())


if __name__ == "__main__":
    unittest.main()
