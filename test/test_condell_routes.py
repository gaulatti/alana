"""Condell routes and the PROGRAM_ID lifecycle gate through the real Handler.

In-memory socket only: nothing binds a port. The engine uses a fake launcher,
clock and Authorizer."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import test_control_server as fixtures
from test_control_server_paths import FakeSocket

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import condell_auth  # noqa: E402
import condell_render  # noqa: E402

control = fixtures.control
VECTORS = condell_auth.load_vectors(ROOT / "test" / "fixtures" / "vectors" / "pat.json")
KEY = "pat-secret-route-KEY"


class Handle:
    def stop(self):
        pass

    def ready(self):
        return True

    def targets(self):
        return {1: {"running": False, "progressing": False, "code": 1}}


def body(generation=1):
    return {"generation": generation, "leaseSeconds": 60,
            "render": {"source": {"kind": "web", "url": "http://page.test/"}, "width": 640, "height": 360,
                       "fps": 30, "videoKbps": 1000, "audioKbps": 64},
            "outputs": [{"id": "t", "url": "rtmp://sink.test/live", "key": KEY}]}


class RouteTests(unittest.TestCase):
    def setUp(self):
        engine = condell_render.RenderEngine(condell_auth.FakeAuthorizer(VECTORS["fixtures"]),
                                             lambda env: Handle(), lambda: 0.0)
        patcher = mock.patch.object(control, "RENDER", engine)
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, method, path, token="fixture-pat-controller", payload=None):
        raw_body = json.dumps(payload).encode() if payload is not None else b""
        headers = [f"{method} {path} HTTP/1.0", f"Content-Length: {len(raw_body)}"]
        if token:
            headers.append(f"Authorization: Bearer {token}")
        sock = FakeSocket("\r\n".join(headers).encode() + b"\r\n\r\n" + raw_body)
        with redirect_stdout(io.StringIO()):
            control.Handler(sock, ("127.0.0.1", 40000), mock.Mock())
        head, _, data = bytes(sock.sent).partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), json.loads(data)

    def test_capabilities_need_no_token(self):
        status, payload = self.send("GET", "/condell/v1/capabilities", token="")
        self.assertEqual((status, payload["roles"], payload["maxStreams"]), (200, ["render"], 1))

    def test_apply_get_delete_and_errors(self):
        self.assertEqual(self.send("PUT", "/condell/v1/streams/s1", payload=body(), token="")[0], 401)
        self.assertEqual(self.send("PUT", "/condell/v1/streams/s1", payload=body(), token="fixture-pat-publish")[0], 403)
        status, applied = self.send("PUT", "/condell/v1/streams/s1", payload=body())
        self.assertEqual((status, applied["holderPrincipalId"]), (200, "principal-controller"))
        self.assertEqual(self.send("PUT", "/condell/v1/streams/s2", payload=body())[0], 429)
        self.assertEqual(self.send("PUT", "/condell/v1/streams/s1", payload=body(), token="fixture-pat-other")[1]["reason"], "stream-claimed")
        status, got = self.send("GET", "/condell/v1/streams/s1")
        self.assertEqual((status, got["outputs"][0]["lastError"]), (200, "exited code=1"))
        self.assertNotIn(KEY, json.dumps([applied, got]))
        self.assertEqual(self.send("GET", "/condell/v1/streams")[1]["streams"][0]["streamId"], "s1")
        self.assertEqual(self.send("DELETE", "/condell/v1/streams/s1?generation=1")[1]["state"], "EXPIRED")
        self.assertEqual(self.send("GET", "/condell/v1/streams/s1")[0], 404)
        self.assertEqual(self.send("DELETE", "/condell/v1/streams/s1")[0], 400)

    def test_unavailable_authorizer_fails_closed(self):
        with mock.patch.object(control, "RENDER", control.build_render_engine()), \
                mock.patch.object(control, "MANAGER", mock.Mock()):
            self.assertEqual(self.send("PUT", "/condell/v1/streams/s1", payload=body())[0], 503)

    def test_malformed_body_is_a_400(self):
        sock = FakeSocket(b"PUT /condell/v1/streams/s1 HTTP/1.0\r\nContent-Length: 3\r\nAuthorization: Bearer fixture-pat-controller\r\n\r\n{{{")
        with redirect_stdout(io.StringIO()):
            control.Handler(sock, ("127.0.0.1", 40000), mock.Mock())
        self.assertEqual(bytes(sock.sent).split(b" ")[1], b"400")


class LifecycleGateTests(unittest.TestCase):
    def send(self, path):
        sock = FakeSocket(f"GET {path} HTTP/1.0\r\nAuthorization: Bearer secret\r\n\r\n".encode())
        with redirect_stdout(io.StringIO()):
            control.Handler(sock, ("127.0.0.1", 40000), mock.Mock())
        return int(bytes(sock.sent).split(b" ")[1])

    def test_lifecycle_routes_are_404_without_program_id(self):
        with mock.patch.object(control, "PROGRAM_ID", ""), \
                mock.patch.object(control, "read_text", return_value="secret"):
            self.assertEqual(self.send("/v1/programs//lifecycle"), 404)
            self.assertEqual(self.send("/v1/programs/test-program/lifecycle"), 404)


class RenderGateTests(unittest.TestCase):
    """Lifecycle start is refused while a render order holds the encoder (one pipeline at a time)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.events = []
        self.manager = control.LifecycleManager(
            control.StateStore(root),
            fixtures.FakePipeline(self.events),
            fixtures.FakeCroccante(self.events),
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=fixtures.LIVE_PROFILE,
        )
        self.manager.state["pendingFiller"] = fixtures.ready_filler()
        self.manager._save()
        metrics = mock.patch.object(control, "METRICS", mock.Mock())
        metrics.start()
        self.addCleanup(metrics.stop)

    def test_start_is_refused_while_a_render_is_live(self):
        self.manager.render_active = lambda: True
        selection = json.loads(json.dumps(fixtures.TEST_DESTINATION_SELECTION))
        status, payload = self.manager.command("start", "live-1", 1, selection)
        self.assertEqual(status, 409)
        self.assertEqual(payload["commandResult"]["result"], "render-live")
        self.assertEqual(self.events, [])

    def test_start_is_not_refused_as_render_live_when_no_render_is_live(self):
        self.manager.render_active = lambda: False
        selection = json.loads(json.dumps(fixtures.TEST_DESTINATION_SELECTION))
        _, payload = self.manager.command("start", "live-2", 1, selection)
        self.assertNotEqual(payload["commandResult"]["result"], "render-live")


if __name__ == "__main__":
    unittest.main()
