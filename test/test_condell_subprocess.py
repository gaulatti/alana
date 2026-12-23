"""SubprocessRender, route edge cases and lease expiry; Popen, os, files and clocks are mocked."""

import io
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import test_control_server as fixtures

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


class CondellServerWiringTests(unittest.TestCase):
    """The gRPC listener and Authorizer wiring; the server factory and channel are mocked."""

    def test_authorizer_url_and_output_allowlist_come_from_the_environment(self):
        with mock.patch.object(control, "CONDELL_AUTHORIZER_URL", "authorizer.test:50052"), \
                mock.patch.object(control, "CONDELL_TEAM_ID", "team-1"), \
                mock.patch.object(control, "CONDELL_OUTPUT_HOST_ALLOWLIST", "Croccante.test, copacabana.test"), \
                mock.patch.object(control.condell_auth, "build_authorizer") as build:
            engine = control.build_render_engine()
        self.assertEqual(build.call_args.args[0], "authorizer.test:50052")
        self.assertEqual(build.call_args.args[2], "team-1")
        self.assertIs(engine.authorizer, build.return_value)
        self.assertEqual(engine.allowed_hosts, {"croccante.test", "copacabana.test"})

    def test_plaintext_listener_refuses_keys(self):
        engine = mock.Mock()
        with mock.patch.object(control, "CONDELL_TLS_CERT", ""), \
                mock.patch.object(control, "CONDELL_TLS_KEY", ""), \
                mock.patch.object(control.condell_grpc, "build_server") as build, \
                redirect_stdout(io.StringIO()) as output:
            server = control.start_condell_server(engine)
        servicer, address, cert, key = build.call_args.args
        self.assertIs(server, build.return_value)
        self.assertIs(servicer.engine, engine)
        self.assertFalse(servicer.keys_over_tls)
        self.assertEqual((address, cert, key), (control.CONDELL_GRPC_ADDRESS, "", ""))
        self.assertIn("tls=0", output.getvalue())

    def test_tls_listener_accepts_keys(self):
        with mock.patch.object(control, "CONDELL_TLS_CERT", "/run/secrets/cert"), \
                mock.patch.object(control, "CONDELL_TLS_KEY", "/run/secrets/key"), \
                mock.patch.object(control.condell_grpc, "build_server") as build, \
                redirect_stdout(io.StringIO()):
            control.start_condell_server(mock.Mock())
        self.assertTrue(build.call_args.args[0].keys_over_tls)
        self.assertEqual(build.call_args.args[2:], ("/run/secrets/cert", "/run/secrets/key"))


if __name__ == "__main__":
    unittest.main()
