"""Socket-free tests of control.Handler and the outbound Croccante client.

Requests are served by the real handler through test/inprocess_transport.py, an in-memory
connection, so no network server, client or thread is created. The loopback-socket variants of
these tests live in test/integration/control_server_http.py.
"""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler
from io import StringIO
from pathlib import Path
from unittest import mock

from inprocess_transport import (
    HTTPError,
    InProcessConnection,
    InProcessServer,
    IncompleteRead,
    Request,
    open_url,
)

import test_control_server as base

control = base.control


class LifecycleHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.events = []
        self.store = control.StateStore(Path(self.temp.name))
        control.METRICS = control.Metrics(Path(self.temp.name) / "runtime-metrics.json")
        self.pipeline = base.FakePipeline(self.events)
        self.croccante = base.FakeCroccante(self.events)
        self.manager = control.LifecycleManager(
            self.store,
            self.pipeline,
            self.croccante,
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=base.LIVE_PROFILE,
        )
        self.manager.state["pendingFiller"] = base.ready_filler()
        self.manager._save()

    def tearDown(self):
        self.temp.cleanup()

    def test_http_api_requires_authentication_and_program_scope(self):
        token_file = Path(self.temp.name) / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = base.FakeRecording()
        server = InProcessServer(control.Handler)
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            with self.assertRaises(HTTPError) as unauthorized:
                open_url(f"{origin}{control.PROGRAM_PATH}")
            self.assertEqual(unauthorized.exception.code, 401)
            unauthorized.exception.close()

            request = Request(
                f"{origin}{control.PROGRAM_PATH}",
                headers={"Authorization": "Bearer api-secret"},
            )
            with open_url(request) as response:
                self.assertEqual(response.status, 200)

            recording_status = Request(
                f"{origin}{control.RECORDING_PATH}",
                headers={"Authorization": "Bearer api-secret"},
            )
            with open_url(recording_status) as response:
                self.assertEqual(json.loads(response.read())["state"], "idle")

            recording_start = Request(
                f"{origin}{control.RECORDING_PATH}/start",
                method="POST",
                headers={
                    "Authorization": "Bearer api-secret",
                    "Idempotency-Key": "record-http",
                },
            )
            with open_url(recording_start) as response:
                self.assertEqual(response.status, 202)
                recording = json.loads(response.read())
            self.assertEqual(recording["state"], "active")
            self.assertNotIn("path", json.dumps(recording))

            recording_stop = Request(
                f"{origin}{control.RECORDING_PATH}/stop",
                method="POST",
                headers={
                    "Authorization": "Bearer api-secret",
                    "Idempotency-Key": "record-stop-http",
                },
            )
            with open_url(recording_stop) as response:
                recording = json.loads(response.read())
            self.assertEqual(recording["state"], "complete")
            self.assertEqual(recording["finalizationState"], "verified")

            with open_url(recording_stop) as response:
                duplicate_recording = json.loads(response.read())
            self.assertTrue(duplicate_recording["commandResult"]["duplicate"])

            filler_body = json.dumps(base.LifecycleTests.filler_payload()).encode()
            unauthorized_filler = Request(
                f"{origin}{control.FILLER_PATH}filler-v2",
                method="PUT",
                data=filler_body,
                headers={"Idempotency-Key": "prepare-one"},
            )
            with self.assertRaises(HTTPError) as unauthorized:
                open_url(unauthorized_filler)
            self.assertEqual(unauthorized.exception.code, 401)
            unauthorized.exception.close()

            prepare = Request(
                f"{origin}{control.FILLER_PATH}filler-v2",
                method="PUT",
                data=filler_body,
                headers={
                    "Authorization": "Bearer api-secret",
                    "Content-Type": "application/json",
                    "Idempotency-Key": "prepare-one",
                },
            )
            with open_url(prepare) as response:
                prepared = json.loads(response.read())
            self.assertTrue(prepared["ready"])
            self.assertNotIn("downloadUrl", json.dumps(prepared))

            selection = base.LifecycleTests.destination_selection()
            reload_body = json.dumps(
                {"commandId": "reload-http", **selection}
            ).encode()
            reload_request = Request(
                f"{origin}{control.DESTINATION_PATH}{selection['version']}",
                method="PUT",
                data=reload_body,
                headers={
                    "Authorization": "Bearer api-secret",
                    "Content-Type": "application/json",
                    "Idempotency-Key": "reload-http",
                },
            )
            with open_url(reload_request) as response:
                reloaded = json.loads(response.read())
            self.assertEqual(reloaded["destinationIds"], ["primary"])
            self.assertNotIn("secretId", json.dumps(reloaded))

            start_request = Request(
                f"{origin}{control.PROGRAM_PATH}/start",
                method="POST",
                data=json.dumps(selection).encode(),
                headers={
                    "Authorization": "Bearer api-secret",
                    "Content-Type": "application/json",
                    "Idempotency-Key": "start-http",
                    "X-Command-Sequence": "1",
                },
            )
            with open_url(start_request) as response:
                started = json.loads(response.read())
            self.assertEqual(started["actualState"], "running")
            self.assertEqual(
                started["activeDestinations"]["destinationIds"], ["primary"]
            )
            self.assertNotIn("secretId", json.dumps(started))

            filler_status = Request(
                f"{origin}{control.FILLER_PATH}filler-v2",
                headers={"Authorization": "Bearer api-secret"},
            )
            with open_url(filler_status) as response:
                self.assertTrue(json.loads(response.read())["ready"])

            with self.assertRaises(HTTPError) as unauthorized_metrics:
                open_url(f"{origin}{control.METRICS_PATH}")
            self.assertEqual(unauthorized_metrics.exception.code, 401)
            unauthorized_metrics.exception.close()

            metrics_request = Request(
                f"{origin}{control.METRICS_PATH}",
                headers={"Authorization": "Bearer api-secret"},
            )
            with open_url(metrics_request) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    response.headers["Content-Type"],
                    "text/plain; version=0.0.4; charset=utf-8",
                )
                metrics = response.read().decode()
            self.assertIn("alana_service_info", metrics)
            self.assertIn("alana_lifecycle_state", metrics)
            self.assertIn("alana_recording_state", metrics)
            self.assertNotIn("test-program", metrics)
            self.assertNotIn("api-secret", metrics)

            wrong = Request(
                f"{origin}/v1/programs/not-this-program/lifecycle",
                headers={"Authorization": "Bearer api-secret"},
            )
            with self.assertRaises(HTTPError) as not_found:
                open_url(wrong)
            self.assertEqual(not_found.exception.code, 404)
            not_found.exception.close()

            wrong_filler = Request(
                f"{origin}/v1/programs/not-this-program/fillers/filler-v3",
                method="PUT",
                data=filler_body,
                headers={
                    "Authorization": "Bearer api-secret",
                    "Content-Type": "application/json",
                    "Idempotency-Key": "prepare-one",
                },
            )
            with self.assertRaises(HTTPError) as not_found:
                open_url(wrong_filler)
            self.assertEqual(not_found.exception.code, 404)
            not_found.exception.close()
        finally:
            server.shutdown()
            server.server_close()


class TapeHttpTests(base.TapeTests):
    """Tape routes and recording downloads over a loopback HTTP server."""

    def test_http_routes_and_range_download(self):
        token_file = self.root / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = self.recording
        control.TAPE = self.tape
        server = InProcessServer(control.Handler)
        origin = f"http://127.0.0.1:{server.server_port}"
        auth = {"Authorization": "Bearer api-secret"}
        try:
            with open_url(Request(f"{origin}{control.TAPE_PATH}", headers=auth)) as response:
                self.assertFalse(json.loads(response.read())["tape"]["active"])
            with self.assertRaises(HTTPError) as missing_key:
                open_url(Request(f"{origin}{control.TAPE_PATH}/start", method="POST", headers=auth))
            self.assertEqual(missing_key.exception.code, 400)
            missing_key.exception.close()
            with open_url(
                Request(
                    f"{origin}{control.TAPE_PATH}/start",
                    method="POST",
                    headers={**auth, "Idempotency-Key": "http-tape"},
                )
            ) as response:
                self.assertEqual(response.status, 202)
            with self.assertRaises(HTTPError) as no_file:
                open_url(Request(f"{origin}{control.RECORDING_FILE_PATH}", headers=auth))
            self.assertEqual(no_file.exception.code, 404)
            no_file.exception.close()
            with open_url(
                Request(
                    f"{origin}{control.TAPE_PATH}/stop",
                    method="POST",
                    headers={**auth, "Idempotency-Key": "http-tape-stop"},
                )
            ) as response:
                self.assertEqual(response.status, 200)

            media = self.root / "program.mp4"
            media.write_bytes(bytes(range(256)) * 8)
            self.recording.artifact_path = media
            with open_url(Request(f"{origin}{control.RECORDING_FILE_PATH}", headers=auth)) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Type"], "video/mp4")
                self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertEqual(response.read(), media.read_bytes())
            with open_url(
                Request(f"{origin}{control.RECORDING_FILE_PATH}", headers={**auth, "Range": "bytes=10-19"})
            ) as response:
                self.assertEqual(response.status, 206)
                self.assertEqual(response.headers["Content-Range"], "bytes 10-19/2048")
                self.assertEqual(response.read(), media.read_bytes()[10:20])
            with self.assertRaises(HTTPError) as past_end:
                open_url(Request(f"{origin}{control.RECORDING_FILE_PATH}", headers={**auth, "Range": "bytes=9999-"}))
            self.assertEqual(past_end.exception.code, 416)
            past_end.exception.close()
        finally:
            server.shutdown()
            server.server_close()


class UnrecognizedHttpInputTests(base.TapeTests):
    """Every Alana HTTP boundary ignores and counts what it does not recognize."""

    def setUp(self):
        super().setUp()
        token_file = self.root / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = self.recording
        control.TAPE = self.tape
        self.server = InProcessServer(control.Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def send(self, method, path, key, body=None):
        headers = {"Authorization": "Bearer api-secret", "Idempotency-Key": key}
        if path.startswith(control.PROGRAM_PATH):
            self.sequence = getattr(self, "sequence", 0) + 1
            headers["X-Command-Sequence"] = str(self.sequence)
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(f"{self.origin}{path}", method=method, data=data, headers=headers)
        try:
            with open_url(request) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_destination_reload_ignores_unknown_fields_and_keeps_strict_checks(self):
        selection = base.LifecycleTests.destination_selection()
        extended = {
            "commandId": "reload-extra",
            **selection,
            "requestedBy": "operator-name",
            "destinations": [{**selection["destinations"][0], "label": "Main"}],
        }
        path = f"{control.DESTINATION_PATH}{selection['version']}"
        status, reloaded = self.send("PUT", path, "reload-extra", extended)
        self.assertEqual(status, 200)
        self.assertEqual(
            reloaded["selectionHash"],
            control.destination_metadata(selection)["selectionHash"],
        )
        self.assertEqual(base.unrecognized_count("destinations_reload", "unknown_field"), 2)
        bad_secret = [{**selection["destinations"][0], "secretId": "bad secret"}]
        for key, invalid in (
            ("reload-mismatch", {**extended, "commandId": "another-command"}),
            ("reload-version", {**extended, "commandId": "reload-version", "version": "destinations-v2"}),
            ("reload-missing", {**extended, "commandId": "reload-missing", "destinations": [{"id": "primary"}]}),
            ("reload-secret", {**extended, "commandId": "reload-secret", "destinations": bad_secret}),
        ):
            status, _ = self.send("PUT", path, key, invalid)
            self.assertEqual(status, 400)

    def test_start_destinations_and_command_bodies_are_ignored_and_counted(self):
        selection = base.LifecycleTests.destination_selection()
        extended = {
            **selection,
            "schedule": "later",
            "destinations": [{**selection["destinations"][0], "label": "Main"}],
        }
        status, started = self.send("POST", f"{control.PROGRAM_PATH}/start", "start-extra", extended)
        self.assertLess(status, 300)
        self.assertEqual(started["actualState"], "running")
        self.assertEqual(
            started["activeDestinations"]["selectionHash"],
            control.destination_metadata(selection)["selectionHash"],
        )
        self.assertEqual(base.unrecognized_count("destinations_start", "unknown_field"), 2)

        status, stopped = self.send("POST", f"{control.PROGRAM_PATH}/stop", "stop-body", {"reason": "x"})
        self.assertLess(status, 300)
        self.assertEqual(stopped["actualState"], "stopped")
        status, _ = self.send("POST", f"{control.RECORDING_PATH}/start", "record-body", {"note": "x"})
        self.assertEqual(status, 202)
        status, _ = self.send("POST", f"{control.RECORDING_PATH}/stop", "record-stop-body", {})
        self.assertLess(status, 300)
        status, _ = self.send("POST", f"{control.TAPE_PATH}/start", "tape-body", {"note": "x"})
        self.assertEqual(status, 202)
        status, _ = self.send("POST", f"{control.TAPE_PATH}/stop", "tape-stop-body", {"note": "x"})
        self.assertEqual(status, 200)
        self.assertEqual(base.unrecognized_count("command_body", "unexpected_body"), 5)

        # A malformed length is never parsed or read as a body, and never refuses the command.
        connection = InProcessConnection("127.0.0.1", self.server.server_port)
        try:
            connection.putrequest("POST", f"{control.RECORDING_PATH}/stop")
            connection.putheader("Authorization", "Bearer api-secret")
            connection.putheader("Idempotency-Key", "record-stop-malformed")
            connection.putheader("Content-Length", "not-a-number")
            connection.endheaders()
            response = connection.getresponse()
            response.read()
            self.assertNotEqual(response.status, 400)
        finally:
            connection.close()
        self.assertEqual(base.unrecognized_count("command_body", "unexpected_body"), 6)


class TapeControllerHttpTests(unittest.TestCase):
    """Malformed and well-formed HTTP inputs, and range reads, through a loopback server."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = []
        control.METRICS = control.Metrics(self.root / "runtime-metrics.json")
        self.manager = control.LifecycleManager(
            control.StateStore(self.root),
            base.FakePipeline(self.events),
            base.FakeCroccante(self.events),
            sleep=lambda _: None,
            ready_timeout=1,
            start_monitor=False,
            live_profile=base.LIVE_PROFILE,
        )
        self.recording = base.FakeRecording()
        self.tape = control.TapeController(
            lambda: self.manager, lambda: self.recording, self.root,
            sleep=lambda _: None, ready_timeout=1,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_malformed_content_length_and_bodies_are_rejected(self):
        token_file = self.root / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = self.recording
        control.TAPE = self.tape
        server = InProcessServer(control.Handler)
        try:
            def post(headers, body=None):
                connection = InProcessConnection("127.0.0.1", server.server_port)
                connection.putrequest("POST", f"{control.TAPE_PATH}/start")
                connection.putheader("Authorization", "Bearer api-secret")
                for name, value in headers.items():
                    connection.putheader(name, value)
                connection.endheaders(body)
                response = connection.getresponse()
                response.read()
                connection.close()
                return response.status

            # A malformed Content-Length is a broken request: it is still refused.
            self.assertEqual(post({"Idempotency-Key": "k", "Content-Length": "abc"}), 400)
            self.assertEqual(post({"Idempotency-Key": "k" * 201, "Content-Length": "0"}), 400)
        finally:
            server.shutdown()
            server.server_close()

    def test_well_formed_unexpected_body_on_start_is_ignored_and_counted(self):
        token_file = self.root / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = self.recording
        control.TAPE = self.tape
        server = InProcessServer(control.Handler)
        try:
            before = base.unrecognized_count("command_body", "unexpected_body")
            connection = InProcessConnection("127.0.0.1", server.server_port)
            connection.putrequest("POST", f"{control.TAPE_PATH}/start")
            connection.putheader("Authorization", "Bearer api-secret")
            connection.putheader("Idempotency-Key", "k")
            connection.putheader("Content-Length", "1")
            connection.endheaders(b"x")
            response = connection.getresponse()
            response.read()
            connection.close()
            self.assertEqual(response.status, 202)
            self.assertEqual(base.unrecognized_count("command_body", "unexpected_body"), before + 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_recording_key_bounds_and_oversized_body_declarations(self):
        token_file = self.root / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = self.recording
        control.TAPE = self.tape
        server = InProcessServer(control.Handler)
        try:
            def post(path, headers):
                connection = InProcessConnection("127.0.0.1", server.server_port)
                connection.putrequest("POST", path)
                connection.putheader("Authorization", "Bearer api-secret")
                for name, value in headers.items():
                    connection.putheader(name, value)
                connection.endheaders()
                return connection.getresponse().status

            self.assertEqual(post(f"{control.RECORDING_PATH}/start", {}), 400)
            self.assertEqual(
                post(f"{control.RECORDING_PATH}/start", {"Idempotency-Key": "k" * 201}), 400
            )
            # A declared body beyond the bound is counted but never read.
            before = base.unrecognized_count("command_body", "unexpected_body")
            status = post(
                f"{control.TAPE_PATH}/start",
                {"Idempotency-Key": "big", "Content-Length": "70000"},
            )
            self.assertEqual(status, 202)
            self.assertEqual(base.unrecognized_count("command_body", "unexpected_body"), before + 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_range_variants_and_short_reads(self):
        class Artifact:
            def __init__(self, data, size):
                self.data, self.size = data, size

            def stat(self):
                return mock.Mock(st_size=self.size)

            def open(self, mode):
                return io.BytesIO(self.data)

        token_file = self.root / "control-token"
        token_file.write_text("api-secret\n")
        control.CONTROL_TOKEN_FILE = token_file
        control.MANAGER = self.manager
        control.RECORDER = self.recording
        control.TAPE = self.tape
        server = InProcessServer(control.Handler)
        origin = f"http://127.0.0.1:{server.server_port}"
        auth = {"Authorization": "Bearer api-secret"}

        def fetch(range_header=None):
            headers = dict(auth)
            if range_header:
                headers["Range"] = range_header
            try:
                with open_url(Request(f"{origin}{control.RECORDING_FILE_PATH}", headers=headers)) as response:
                    return response.status, response.headers, response.read()
            except HTTPError as error:
                error.close()
                return error.code, error.headers, b""

        try:
            data = bytes(range(100))
            self.recording.state = {**self.recording.state, "state": "complete"}
            self.recording.artifact_path = Artifact(data, 100)
            self.assertEqual(fetch("bytes=-10")[2], data[-10:])          # suffix range
            self.assertEqual(fetch("bytes=90-")[2], data[90:])           # open-ended range
            self.assertEqual(fetch("garbage")[0], 416)                   # malformed
            self.assertEqual(fetch("bytes=-")[0], 416)                   # empty range
            self.assertEqual(fetch("bytes=200-300")[0], 416)             # past the end
            # The file shrinks after stat: the stream stops instead of spinning.
            self.recording.artifact_path = Artifact(data[:10], 100)
            with self.assertRaises(IncompleteRead) as truncated:
                fetch()
            self.assertEqual(len(truncated.exception.partial), 10)
        finally:
            server.shutdown()
            server.server_close()


class CroccanteClientContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.token_file = Path(self.temp.name) / "croccante-token"
        self.token_file.write_text("outbound-secret\n")
        self.requests = []
        requests = self.requests
        self.overrides = {}
        overrides = self.overrides
        control.METRICS = control.Metrics(Path(self.temp.name) / "runtime-metrics.json")

        class DownstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def send_payload(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):
                length = int(self.headers["Content-Length"])
                payload = json.loads(self.rfile.read(length))
                requests.append(("PUT", self.path, dict(self.headers), payload))
                if "/destinations/" in self.path:
                    selection = {
                        "version": payload["version"],
                        "destinations": payload["destinations"],
                    }
                    metadata = control.destination_metadata(selection)
                    self.send_payload(
                        {
                            "version": metadata["version"],
                            "selectionHash": metadata["selectionHash"],
                            "destinationCount": metadata["count"],
                            "result": "validated",
                        }
                    )
                    return
                self.send_payload(
                    {
                        "version": "filler-v9",
                        "status": "ready",
                        "ready": True,
                        "sourceId": payload["source"]["id"],
                        "sourceSha256": payload["source"]["sha256"],
                        "artifactSha256": "b" * 64,
                        "profile": {**payload["profile"], **overrides.get("profile", {})},
                        "preparedAt": "2026-08-24T00:00:00Z",
                    }
                )

            def do_GET(self):
                requests.append(("GET", self.path, dict(self.headers), None))
                if "/fillers/" in self.path:
                    self.send_payload(overrides["filler"])
                    return
                metadata = control.destination_metadata(base.TEST_DESTINATION_SELECTION)
                self.send_payload(
                    {
                        "requestedState": "started",
                        "actualState": "started",
                        "destinationConfiguration": metadata,
                    }
                )

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                selection = json.loads(self.rfile.read(length)) if length else None
                requests.append(("POST", self.path, dict(self.headers), selection))
                version = self.headers.get("X-Filler-Version")
                metadata = control.destination_metadata(selection)
                self.send_payload(
                    {
                        "requestedState": "started",
                        "actualState": "started",
                        "sessionId": "safe-session",
                        "destinationConfiguration": metadata,
                        "destinations": [
                            {
                                "id": item["id"],
                                "mode": "waiting-for-publisher",
                                "supervisorHealthy": True,
                                "publisherProcessHealthy": False,
                            }
                            for item in selection["destinations"]
                        ],
                        "filler": {
                            "version": version,
                            "status": "ready",
                            "ready": True,
                        },
                    }
                )

        self.server = InProcessServer(DownstreamHandler)
        previous_url = os.environ.get("CROCCANTE_CONTROL_URL")
        previous_token = os.environ.get("CROCCANTE_CONTROL_TOKEN_FILE")
        self.previous_environment = (previous_url, previous_token)
        os.environ["CROCCANTE_CONTROL_URL"] = f"http://127.0.0.1:{self.server.server_port}"
        os.environ["CROCCANTE_CONTROL_TOKEN_FILE"] = str(self.token_file)
        self.opener = mock.patch.object(control, "urlopen", open_url)
        self.opener.start()
        self.client = control.CroccanteClient()

    def tearDown(self):
        self.opener.stop()
        self.server.shutdown()
        self.server.server_close()
        previous_url, previous_token = self.previous_environment
        if previous_url is None:
            os.environ.pop("CROCCANTE_CONTROL_URL", None)
        else:
            os.environ["CROCCANTE_CONTROL_URL"] = previous_url
        if previous_token is None:
            os.environ.pop("CROCCANTE_CONTROL_TOKEN_FILE", None)
        else:
            os.environ["CROCCANTE_CONTROL_TOKEN_FILE"] = previous_token
        self.temp.cleanup()

    def test_forwards_authenticated_preparation_and_exact_start_version(self):
        payload = base.LifecycleTests.filler_payload(command="prepare-nine")
        status, prepared = self.client.prepare("filler-v9", "prepare-nine", payload)
        self.assertEqual(status, 200)
        self.assertTrue(prepared["ready"])
        selection = json.loads(json.dumps(base.TEST_DESTINATION_SELECTION))
        acknowledgement = self.client.command(
            "start", "start-nine", 9, "filler-v9", selection
        )
        self.assertTrue(acknowledgement["accepted"])
        self.assertEqual(acknowledgement["fillerVersion"], "filler-v9")

        preparation = self.requests[0]
        self.assertEqual(preparation[0:2], ("PUT", "/v1/programs/test-program/fillers/filler-v9"))
        self.assertEqual(preparation[2]["Authorization"], "Bearer outbound-secret")
        self.assertEqual(preparation[2]["Idempotency-Key"], "prepare-nine")
        self.assertEqual(preparation[3], payload)
        start = self.requests[1]
        self.assertEqual(start[0:2], ("POST", "/v1/programs/test-program/session/start"))
        self.assertEqual(start[2]["X-Filler-Version"], "filler-v9")
        self.assertEqual(start[2]["X-Command-Sequence"], "9")
        self.assertEqual(start[3], selection)
        self.assertNotIn("downloadUrl", json.dumps(prepared))

    def test_unknown_profile_fields_are_ignored_so_the_filler_stays_ready(self):
        self.overrides["profile"] = {"pixelFormat": "yuv420p", "colorSpace": "bt709"}
        payload = base.LifecycleTests.filler_payload(command="prepare-extra")
        output = StringIO()
        with redirect_stdout(output):
            status, prepared = self.client.prepare("filler-v9", "prepare-extra", payload)
        self.assertEqual(status, 200)
        self.assertTrue(prepared["ready"])
        self.assertEqual(prepared["status"], "ready")
        self.assertEqual(prepared["profile"], payload["profile"])
        self.assertEqual(base.unrecognized_count("filler_profile", "unknown_field"), 1)
        self.assertIn(
            "boundary=filler_profile kind=unknown_field keys=colorSpace,pixelFormat",
            output.getvalue(),
        )
        self.assertNotIn("yuv420p", output.getvalue())

        self.overrides["profile"] = {"fps": None}
        status, broken = self.client.prepare("filler-v9", "prepare-broken", payload)
        self.assertEqual(status, 502)
        self.assertFalse(broken["ready"])
        self.assertEqual(broken["error"], "unexpected-state")

    def test_unknown_filler_status_is_not_ready_rather_than_failed(self):
        for reported, expected, counted in (
            ("warming", "unknown", 1),
            ("preparing", "preparing", 1),
            ("unprepared", "unprepared", 1),
            ("ready", "failed", 1),
            (None, "failed", 1),
        ):
            self.overrides["filler"] = {"version": "filler-v9", "status": reported, "ready": False}
            with redirect_stdout(StringIO()) as output:
                status, filler = self.client.filler_status("filler-v9")
            self.assertEqual(status, 404)
            self.assertFalse(filler["ready"])
            self.assertEqual(filler["status"], expected)
            self.assertEqual(base.unrecognized_count("filler_status", "unknown_value"), counted)
            self.assertNotIn("warming", output.getvalue())

    def test_forwards_stopped_reload_and_reads_redacted_status(self):
        selection = json.loads(json.dumps(base.TEST_DESTINATION_SELECTION))
        status, acknowledgement = self.client.reload_destinations(
            selection["version"], "reload-nine", selection
        )
        self.assertEqual(status, 200)
        self.assertTrue(acknowledgement["accepted"])
        request = self.requests[0]
        self.assertEqual(
            request[0:2],
            ("PUT", "/v1/programs/test-program/destinations/destinations-v1"),
        )
        self.assertEqual(request[2]["Authorization"], "Bearer outbound-secret")
        self.assertEqual(request[3], {"commandId": "reload-nine", **selection})

        status, state = self.client.status()
        self.assertEqual(status, 200)
        self.assertEqual(state["destinationConfiguration"]["count"], 1)
        self.assertNotIn("secretId", json.dumps(state))


# The inherited TapeTests already run in test_control_server.py; run only the new tests here.
for _name in dir(base.TapeTests):
    if _name.startswith("test_"):
        for _cls in (TapeHttpTests, UnrecognizedHttpInputTests):
            setattr(_cls, _name, None)


if __name__ == "__main__":
    unittest.main()
