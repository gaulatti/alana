"""deploy/k8s/live_gate.py: the on-air answer the deploy workflow defers on (alana#46-2).

The control API is a fake opener keyed by path; no socket is opened.
"""

import importlib.util
import io
import json
import runpy
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
# deploy/k8s is not a package: the deploy runs the file as a script, so the test loads it by path.
SPEC = importlib.util.spec_from_file_location("live_gate", ROOT / "deploy" / "k8s" / "live_gate.py")
live_gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(live_gate)

STOPPED = {"requestedState": "stopped", "actualState": "stopped"}
IDLE_TAPE = {"tape": {"enabled": True, "active": False, "pipelineHealthy": False}}


class FakeControlApi:
    def __init__(self, answers):
        self.answers = answers
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append((request.full_url, request.get_header("Authorization"), timeout))
        answer = self.answers[request.full_url.split("127.0.0.1:", 1)[1].split("/", 1)[1]]
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer if isinstance(answer, bytes) else json.dumps(answer).encode())


class LiveGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.token = Path(self.directory.name) / "alana-control-token"
        self.token.write_text("secret-token\n")
        self.environ = {"PROGRAM_ID": "modoitaliano.tv", "ALANA_CONTROL_TOKEN_FILE": str(self.token)}

    def answer(self, lifecycle=STOPPED, tape=IDLE_TAPE, environ=None):
        api = FakeControlApi(
            {
                "v1/programs/modoitaliano.tv/lifecycle": lifecycle,
                "v1/programs/modoitaliano.tv/tape": tape,
            }
        )
        return live_gate.verdict(environ or self.environ, api), api

    def test_a_stopped_lifecycle_without_a_tape_is_idle(self):
        verdict, api = self.answer()
        self.assertEqual(verdict, "idle")
        self.assertEqual(
            api.requests,
            [
                ("http://127.0.0.1:8080/v1/programs/modoitaliano.tv/lifecycle", "Bearer secret-token", 5),
                ("http://127.0.0.1:8080/v1/programs/modoitaliano.tv/tape", "Bearer secret-token", 5),
            ],
        )

    def test_every_lifecycle_state_but_stopped_is_live(self):
        for requested, actual in (
            ("running", "running"),
            ("running", "starting"),
            ("stopped", "stopping"),
            ("running", "degraded"),
            ("running", "failed"),
            ("stopped", "failed"),
        ):
            with self.subTest(requested=requested, actual=actual):
                verdict, _ = self.answer(lifecycle={"requestedState": requested, "actualState": actual})
                self.assertEqual(verdict, "live:lifecycle")

    def test_an_active_or_unreported_tape_is_live(self):
        for tape in ({"tape": {"active": True}}, {"tape": {}}):
            with self.subTest(tape=tape):
                self.assertEqual(self.answer(tape=tape)[0], "live:tape")

    def test_the_configured_control_port_is_used(self):
        verdict, api = self.answer(environ={**self.environ, "ALANA_CONTROL_PORT": "9090"})
        self.assertEqual(verdict, "idle")
        self.assertTrue(api.requests[0][0].startswith("http://127.0.0.1:9090/"))

    def test_the_program_id_is_quoted_into_the_path(self):
        api = FakeControlApi({"v1/programs/a%2Fb/lifecycle": STOPPED, "v1/programs/a%2Fb/tape": IDLE_TAPE})
        self.assertEqual(live_gate.verdict({**self.environ, "PROGRAM_ID": "a/b"}, api), "idle")

    def test_without_a_program_the_render_role_answers_from_the_process_table(self):
        # alana#45: with no PROGRAM_ID, startup.sh runs only while a condell render order is on air.
        api = FakeControlApi({})
        with tempfile.TemporaryDirectory() as root:
            proc = Path(root)
            (proc / "1").mkdir()
            (proc / "1" / "cmdline").write_bytes(b"python3\0/usr/local/bin/control-server.py\0")
            (proc / "self").mkdir()
            (proc / "77").mkdir()  # a process that ended between the listing and the read
            self.assertEqual(live_gate.verdict({**self.environ, "PROGRAM_ID": " "}, api, proc), "idle")
            (proc / "42").mkdir()
            (proc / "42" / "cmdline").write_bytes(b"/bin/bash\0/usr/local/bin/startup.sh\0")
            self.assertEqual(live_gate.verdict({**self.environ, "PROGRAM_ID": ""}, api, proc), "live:render")
            self.assertEqual(live_gate.verdict({}, api, proc / "missing"), "unknown:no-proc")

    def test_any_render_slot_on_air_is_live(self):
        # ALANA_MAX_STREAMS > 1: one startup.sh per slot; the pod stays live until the last one ends.
        api = FakeControlApi({})
        with tempfile.TemporaryDirectory() as root:
            proc = Path(root)
            for pid in ("42", "43"):
                (proc / pid).mkdir()
                (proc / pid / "cmdline").write_bytes(b"/bin/bash\0/usr/local/bin/startup.sh\0")
            self.assertEqual(live_gate.verdict({"PROGRAM_ID": ""}, api, proc), "live:render")
            (proc / "42" / "cmdline").unlink()
            (proc / "42").rmdir()
            self.assertEqual(live_gate.verdict({"PROGRAM_ID": ""}, api, proc), "live:render")
            (proc / "43" / "cmdline").write_bytes(b"python3\0/usr/local/bin/control-server.py\0")
            self.assertEqual(live_gate.verdict({"PROGRAM_ID": ""}, api, proc), "idle")
        self.assertEqual(api.requests, [])

    def test_a_missing_or_empty_token_refuses(self):
        self.assertEqual(
            live_gate.verdict({**self.environ, "ALANA_CONTROL_TOKEN_FILE": str(self.token) + ".absent"}, FakeControlApi({})),
            "unknown:no-token",
        )
        self.token.write_text("\n")
        self.assertEqual(live_gate.verdict(self.environ, FakeControlApi({})), "unknown:no-token")

    def test_an_unreadable_control_api_refuses(self):
        for lifecycle in (
            HTTPError("http://127.0.0.1:8080/", 401, "unauthorized", {}, None),
            URLError("connection refused"),
            ConnectionResetError(),
            b"not json",
        ):
            with self.subTest(lifecycle=type(lifecycle).__name__):
                self.assertEqual(self.answer(lifecycle=lifecycle)[0], "unknown:control-api")

    def test_an_unexpected_answer_refuses(self):
        for lifecycle, tape in (([], IDLE_TAPE), (STOPPED, []), (STOPPED, {"tape": True})):
            with self.subTest(lifecycle=lifecycle, tape=tape):
                self.assertEqual(self.answer(lifecycle=lifecycle, tape=tape)[0], "unknown:unexpected-answer")

    def test_main_prints_one_line_and_exits_zero(self):
        api = FakeControlApi(
            {
                "v1/programs/modoitaliano.tv/lifecycle": {"requestedState": "running", "actualState": "running"},
                "v1/programs/modoitaliano.tv/tape": IDLE_TAPE,
            }
        )
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(live_gate.main(self.environ, api), 0)
        self.assertEqual(output.getvalue(), "live:lifecycle\n")

    def test_the_script_runs_as_the_workflow_runs_it(self):
        output = io.StringIO()
        with unittest.mock.patch.dict("os.environ", {"PROGRAM_ID": ""}), redirect_stdout(output):
            with self.assertRaises(SystemExit) as exit_:
                runpy.run_path(str(ROOT / "deploy" / "k8s" / "live_gate.py"), run_name="__main__")
        self.assertEqual(exit_.exception.code, 0)
        self.assertIn(output.getvalue(), ("idle\n", "unknown:no-proc\n"))


if __name__ == "__main__":
    unittest.main()
