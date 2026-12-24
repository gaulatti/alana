"""SubprocessRender, route edge cases and lease expiry; Popen, os, files and clocks are mocked."""

import io
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import test_control_server as fixtures
from test_control_server_paths import FakeSocket

control = fixtures.control
ENV = {"RTMP_OUTPUTS": "rtmp://a/x/k1,rtmp://b/y/k2"}


def make_render(process=None):
    process = process or mock.Mock(pid=4321)
    with mock.patch.object(control.subprocess, "Popen", return_value=process) as popen, \
            mock.patch.object(Path, "unlink") as unlink:
        render = control.SubprocessRender(ENV)
    return render, process, popen, unlink


class SubprocessRenderTests(unittest.TestCase):
    def test_start_clears_exit_files_and_launches_startup(self):
        render, _, popen, unlink = make_render()
        self.assertEqual(render.count, 2)
        self.assertEqual(unlink.call_count, 2)
        args, kwargs = popen.call_args
        self.assertEqual(args[0], ["/usr/local/bin/startup.sh"])
        self.assertEqual(kwargs["env"]["RTMP_OUTPUTS"], ENV["RTMP_OUTPUTS"])
        self.assertEqual((kwargs["env"]["TAPE_MODE"], kwargs["env"]["LIVEKIT_ENABLED"]), ("0", "0"))

    def test_ready_needs_a_live_process_and_browser(self):
        render, process, _, _ = make_render()
        process.poll.return_value = None
        with mock.patch.object(control, "pid_alive", return_value=True):
            self.assertTrue(render.ready())
        with mock.patch.object(control, "pid_alive", return_value=False):
            self.assertFalse(render.ready())
        process.poll.return_value = 1
        self.assertFalse(render.ready())

    def test_targets_report_running_progress_and_exit_code(self):
        render, process, _, _ = make_render()
        process.poll.return_value = None
        exits = {"/tmp/rtmp-exit-1.txt": "", "/tmp/rtmp-exit-2.txt": "7"}
        with mock.patch.object(control, "pid_alive", return_value=True), \
                mock.patch.object(control.SubprocessPipeline, "_progress_file", return_value=True), \
                mock.patch.object(control, "read_text", side_effect=lambda path: exits[str(path)]):
            targets = render.targets()
        self.assertEqual(targets[1], {"running": True, "progressing": True, "code": None})
        self.assertEqual(targets[2]["code"], 7)

    def test_targets_when_process_exited(self):
        render, process, _, _ = make_render()
        process.poll.return_value = 1
        with mock.patch.object(control, "pid_alive", return_value=True), \
                mock.patch.object(control, "read_text", return_value="1"):
            targets = render.targets()
        self.assertEqual(targets[1], {"running": False, "progressing": False, "code": 1})

    def test_a_slot_reads_and_clears_only_its_own_files(self):
        env = {**ENV, "ALANA_SLOT": "1", "ALANA_SLOT_DIR": "/tmp/alana-slot-1"}
        process = mock.Mock(pid=4321)
        removed = []
        with mock.patch.object(control.subprocess, "Popen", return_value=process) as popen, \
                mock.patch.object(Path, "unlink", autospec=True, side_effect=lambda p, **_: removed.append(str(p))):
            render = control.SubprocessRender(env)
        self.assertEqual(removed, ["/tmp/alana-slot-1/rtmp-exit-1.txt", "/tmp/alana-slot-1/rtmp-exit-2.txt"])
        self.assertEqual(popen.call_args.kwargs["env"]["ALANA_SLOT_DIR"], "/tmp/alana-slot-1")
        process.poll.return_value = None
        seen = []
        alive = lambda path: seen.append(str(path)) or True  # noqa: E731
        exits = {"/tmp/alana-slot-1/rtmp-exit-1.txt": "", "/tmp/alana-slot-1/rtmp-exit-2.txt": "3"}
        with mock.patch.object(control, "pid_alive", side_effect=alive), \
                mock.patch.object(control.SubprocessPipeline, "_progress_file",
                                  side_effect=lambda path: seen.append(str(path)) or True), \
                mock.patch.object(control, "read_text", side_effect=lambda path: exits[str(path)]):
            self.assertTrue(render.ready())
            targets = render.targets()
        self.assertEqual(targets[2]["code"], 3)
        self.assertTrue(seen)
        self.assertTrue(all(path.startswith("/tmp/alana-slot-1/") for path in seen), seen)

    def test_the_default_slot_keeps_the_single_render_paths(self):
        render, _, _, _ = make_render()
        self.assertEqual(render.slot_dir, Path("/tmp"))

    def test_stop_is_a_noop_when_already_exited(self):
        render, process, _, _ = make_render()
        process.poll.return_value = 0
        with mock.patch.object(control.os, "killpg") as killpg:
            render.stop()
        killpg.assert_not_called()

    def test_stop_terminates_the_group(self):
        render, process, _, _ = make_render()
        process.poll.return_value = None
        with mock.patch.object(control.os, "killpg") as killpg:
            render.stop()
        killpg.assert_called_once_with(4321, control.signal.SIGTERM)
        process.wait.assert_called_once_with(timeout=15)

    def test_stop_kills_after_a_timeout(self):
        render, process, _, _ = make_render()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("x", 15), None]
        with mock.patch.object(control.os, "killpg") as killpg:
            render.stop()
        self.assertEqual([c.args[1] for c in killpg.call_args_list],
                         [control.signal.SIGTERM, control.signal.SIGKILL])

    def test_stop_tolerates_a_vanished_group(self):
        render, process, _, _ = make_render()
        process.poll.return_value = None
        with mock.patch.object(control.os, "killpg", side_effect=ProcessLookupError):
            render.stop()
        process.wait.assert_called_once_with(timeout=5)


class EngineWiringTests(unittest.TestCase):
    def test_build_render_engine_blocks_while_the_pipeline_runs(self):
        manager = mock.Mock()
        manager.pipeline.running.return_value = True
        with mock.patch.object(control, "MANAGER", manager):
            engine = control.build_render_engine()
            self.assertTrue(engine.blocked())
        manager.pipeline.running.assert_called_once()

    def test_render_engine_requires_initialization(self):
        with mock.patch.object(control, "RENDER", None):
            with self.assertRaises(RuntimeError):
                control.render_engine()

    def test_expire_leases_expires_until_closed(self):
        manager = mock.Mock()
        manager.closed.wait.side_effect = [False, True]
        engine = mock.Mock()
        with mock.patch.object(control, "MANAGER", manager), mock.patch.object(control, "RENDER", engine):
            control.expire_leases()
        engine.expire.assert_called_once_with()


class RouteEdgeTests(unittest.TestCase):
    def send(self, request):
        sock = FakeSocket(request)
        engine = mock.Mock()
        engine.capabilities.return_value = {}
        with redirect_stdout(io.StringIO()), mock.patch.object(control, "RENDER", engine):
            control.Handler(sock, ("127.0.0.1", 40000), mock.Mock())
        return int(bytes(sock.sent).split(b" ")[1])

    def test_invalid_content_length_is_treated_as_empty(self):
        self.assertEqual(self.send(b"GET /condell/v1/capabilities HTTP/1.0\r\nContent-Length: x\r\n\r\n"), 200)

    def test_oversized_body_is_discarded(self):
        request = b"GET /condell/v1/capabilities HTTP/1.0\r\nContent-Length: 70000\r\n\r\n"
        self.assertEqual(self.send(request), 200)

    def test_unmatched_method_is_404(self):
        self.assertEqual(self.send(b"GET /condell/v1/other HTTP/1.0\r\n\r\n"), 404)


if __name__ == "__main__":
    unittest.main()
