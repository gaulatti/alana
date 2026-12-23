"""The PROGRAM_ID lifecycle gate through the real Handler (in-memory socket only).

The condell render role is served over gRPC (test_condell_grpc.py); no HTTP
condell route exists, so /condell/v1/ paths are unknown here."""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import test_control_server as fixtures
from test_control_server_paths import FakeSocket

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

control = fixtures.control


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

    def test_lifecycle_routes_are_served_with_program_id(self):
        manager = mock.Mock()
        manager.view.return_value = {"actualState": "stopped"}
        with mock.patch.object(control, "PROGRAM_ID", "test-program"), \
                mock.patch.object(control, "PROGRAM_PATH", "/v1/programs/test-program/lifecycle"), \
                mock.patch.object(control, "MANAGER", manager), \
                mock.patch.object(control, "read_text", return_value="secret"):
            self.assertEqual(self.send("/v1/programs/test-program/lifecycle"), 200)

    def test_no_http_condell_routes_remain(self):
        with mock.patch.object(control, "PROGRAM_ID", ""), \
                mock.patch.object(control, "read_text", return_value="secret"):
            self.assertEqual(self.send("/condell/v1/capabilities"), 404)


if __name__ == "__main__":
    unittest.main()
