import asyncio
import contextlib
import email
import importlib.util
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import mcp  # noqa: F401
except ImportError:  # the SDK comes from requirements-mcp.txt, which CI installs
    raise unittest.SkipTest("mcp SDK not installed")

os.environ.setdefault("PROGRAM_ID", "test-program")
ROOT = Path(__file__).parents[1]

import alana_mcp  # noqa: E402  (the SDK must be installed; see requirements-mcp.txt)
from alana_metrics import Metrics  # noqa: E402
from alana_mcp import CONNECT_PAGE, MCP_PATH, McpEndpoint  # noqa: E402
from alana_mcp_auth import FAILURE_LIMIT, PROGRAMS_READ_KEY, FailureLimiter  # noqa: E402
from alana_mcp_http import MAX_BODY_BYTES, Request  # noqa: E402
from alana_pompeii import Authorizer  # noqa: E402

spec = importlib.util.spec_from_file_location("alana_control_mcp", ROOT / "control-server.py")
control = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(control)

SAMPLE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>[^}]*)\})? (?P<value>[-+]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?)$"
)
JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJvcGVyYXRvciJ9.SECRETSIGNATURE123"
PAT = "pmp_pat_" + "Q" * 43
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
TOOLS_CALL = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "get_health", "arguments": {}},
}
VIEW = {"actualState": "stopped", "activeDestinations": [{"id": "primary", "label": "stream destination"}]}


def post_request(body, authorization="Bearer " + JWT, client="203.0.113.7"):
    data = json.dumps(body).encode()
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    if authorization is not None:
        headers["authorization"] = authorization
    return Request("POST", MCP_PATH, "", headers, data, len(data), client)


def get_request(accept="application/json", path=MCP_PATH, method="GET"):
    return Request(method, path, "", {"accept": accept}, b"", 0, "203.0.113.7")


def counter(metrics, name, **labels):
    key = (name, tuple(sorted(labels.items())))
    return metrics.counters.get(key, 0)


class EndpointTestCase(unittest.TestCase):
    def build(self, transport=None, lifecycle=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.metrics = Metrics(Path(temp.name) / "runtime-metrics.json")
        self.transport = transport if transport is not None else mock.Mock(return_value="allow")
        self.endpoint = McpEndpoint(
            program_id="test-program",
            lifecycle=lifecycle or (lambda: dict(VIEW)),
            live_profile=lambda: {"profile": None, "checksum": None},
            authorizer=Authorizer(self.transport),
            metrics=self.metrics,
        )
        return self.endpoint


class RouteTests(EndpointTestCase):
    def setUp(self):
        self.build()

    def test_get_without_a_browser_accept_is_405(self):
        response = self.endpoint.handle(get_request("application/json"))
        self.assertEqual(response.status, 405)
        self.assertIn(("Allow", "POST"), response.headers)
        self.transport.assert_not_called()

    def test_delete_is_405(self):
        response = self.endpoint.handle(get_request(method="DELETE"))
        self.assertEqual(response.status, 405)

    def test_browser_get_gets_the_no_store_connect_page_without_authorization(self):
        response = self.endpoint.handle(get_request("text/html,application/xhtml+xml"))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body.decode(), CONNECT_PAGE)
        self.assertIn(("Cache-Control", "no-store"), response.headers)
        self.assertIn(("Content-Type", "text/html; charset=utf-8"), response.headers)
        self.transport.assert_not_called()

    def test_other_path_is_404(self):
        response = self.endpoint.handle(get_request(path="/elsewhere"))
        self.assertEqual(response.status, 404)

    def test_request_body_above_the_limit_is_413_after_a_permitted_decision(self):
        request = Request("POST", MCP_PATH, "", {"authorization": "Bearer " + JWT}, b"", MAX_BODY_BYTES + 1, "203.0.113.7")
        response = self.endpoint.handle(request)
        self.assertEqual(response.status, 413)
        self.transport.assert_called_once()


class AuthorizationTests(EndpointTestCase):
    def setUp(self):
        self.build(transport=mock.Mock(return_value="allow"))

    def test_no_bearer_is_401_with_zero_pompeii_calls(self):
        response = self.endpoint.handle(post_request(TOOLS_LIST, authorization=None))
        self.assertEqual(response.status, 401)
        self.assertEqual(json.loads(response.body), {"error": "unauthorized"})
        self.assertIn(("WWW-Authenticate", "Bearer"), response.headers)
        self.transport.assert_not_called()

    def test_malformed_pat_is_401_with_zero_pompeii_calls(self):
        response = self.endpoint.handle(post_request(TOOLS_LIST, authorization="Bearer pmp_pat_nope"))
        self.assertEqual(response.status, 401)
        self.transport.assert_not_called()

    def test_allowed_tools_list_returns_the_three_read_tools(self):
        response = self.endpoint.handle(post_request(TOOLS_LIST))
        self.assertEqual(response.status, 200)
        payload = json.loads(response.body)
        names = sorted(tool["name"] for tool in payload["result"]["tools"])
        self.assertEqual(names, ["get_health", "get_program", "list_destinations"])
        self.transport.assert_called_once_with(JWT, PROGRAMS_READ_KEY)

    def test_allowed_pat_is_forwarded_to_pompeii_for_the_read_key(self):
        self.endpoint.handle(post_request(TOOLS_LIST, authorization="Bearer " + PAT))
        self.transport.assert_called_once_with(PAT, PROGRAMS_READ_KEY)

    def test_tools_call_without_the_key_is_403_naming_the_key(self):
        self.transport.return_value = "deny"
        response = self.endpoint.handle(post_request(TOOLS_CALL))
        self.assertEqual(response.status, 403)
        self.assertEqual(json.loads(response.body), {"error": "forbidden", "key": PROGRAMS_READ_KEY})

    def test_undecidable_is_503_with_retry_after_five(self):
        self.transport.side_effect = OSError("pompeii unreachable")
        response = self.endpoint.handle(post_request(TOOLS_LIST))
        self.assertEqual(response.status, 503)
        self.assertIn(("Retry-After", "5"), response.headers)

    def test_unwired_pompeii_is_fail_closed_503(self):
        endpoint = McpEndpoint(
            program_id="p",
            lifecycle=lambda: {},
            live_profile=lambda: {},
            authorizer=Authorizer(),
            metrics=Metrics(),
        )
        response = endpoint.handle(post_request(TOOLS_LIST))
        self.assertEqual(response.status, 503)

    def test_repeated_refusals_are_429_with_retry_after(self):
        self.transport.return_value = "deny"
        for _ in range(FAILURE_LIMIT):
            self.assertEqual(self.endpoint.handle(post_request(TOOLS_LIST)).status, 403)
        blocked = self.endpoint.handle(post_request(TOOLS_LIST))
        self.assertEqual(blocked.status, 429)
        self.assertTrue(any(name == "Retry-After" for name, _ in blocked.headers))
        self.assertEqual(self.transport.call_count, FAILURE_LIMIT)


class CredentialHygieneTests(EndpointTestCase):
    def setUp(self):
        self.build(transport=mock.Mock(return_value="allow"))

    def test_credential_never_appears_in_logs_or_metric_output(self):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            self.endpoint.handle(post_request(TOOLS_LIST))
            self.endpoint.handle(post_request(TOOLS_LIST, authorization="Bearer " + PAT))
        self.assertNotIn("SECRETSIGNATURE123", captured.getvalue())
        self.assertNotIn(PAT, captured.getvalue())
        rendered = self.metrics.render({})
        self.assertNotIn("SECRETSIGNATURE123", rendered)
        self.assertNotIn("QQQQQ", rendered)


class MetricsTests(EndpointTestCase):
    def setUp(self):
        self.build(transport=mock.Mock(return_value="allow"))

    def test_auth_results_are_counted_on_the_closed_label_set(self):
        self.endpoint.handle(post_request(TOOLS_LIST, authorization=None))
        self.endpoint.handle(post_request(TOOLS_LIST, authorization="Bearer nope"))
        self.endpoint.handle(post_request(TOOLS_LIST))
        self.assertEqual(counter(self.metrics, "alana_mcp_auth_total", result="unauthenticated"), 1)
        self.assertEqual(counter(self.metrics, "alana_mcp_auth_total", result="malformed"), 1)
        self.assertEqual(counter(self.metrics, "alana_mcp_auth_total", result="allowed"), 1)

    def test_rendered_metrics_parse_and_use_only_closed_auth_labels(self):
        self.endpoint.handle(post_request(TOOLS_LIST))
        self.endpoint.handle(post_request(TOOLS_LIST, authorization=None))
        samples = [SAMPLE.match(line) for line in self.metrics.render({}).splitlines() if line.startswith("alana_mcp_auth_total")]
        self.assertTrue(samples)
        results = {re.search(r'result="([^"]+)"', match.group("labels")).group(1) for match in samples}
        self.assertEqual(results, {"allowed", "unauthenticated"})
        self.assertLessEqual(results, alana_mcp_metric_results())

    def test_unknown_auth_result_is_normalized_to_other(self):
        self.metrics.observe_mcp_auth("novel-value")
        self.assertEqual(counter(self.metrics, "alana_mcp_auth_total", result="other"), 1)

    def test_tool_call_success_is_counted(self):
        self.endpoint.handle(post_request(TOOLS_CALL))
        self.assertEqual(counter(self.metrics, "alana_mcp_tool_calls_total", tool="get_health", result="success"), 1)

    def test_unknown_tool_and_result_are_normalized(self):
        self.metrics.observe_mcp_tool_call("write_thing", "weird")
        self.assertEqual(counter(self.metrics, "alana_mcp_tool_calls_total", tool="other", result="other"), 1)

    def test_oauth_labels_are_normalized(self):
        self.metrics.observe_mcp_oauth("unknown-step", "unknown-result")
        self.assertEqual(counter(self.metrics, "alana_mcp_oauth_total", step="other", result="other"), 1)


def alana_mcp_metric_results():
    from alana_metrics import MCP_AUTH_RESULTS

    return MCP_AUTH_RESULTS


class AsgiExchangeTests(unittest.TestCase):
    def test_body_is_delivered_once_and_disconnect_waits_for_the_response(self):
        async def scenario():
            exchange = alana_mcp._AsgiExchange(b"{}")
            first = await exchange.receive()
            self.assertEqual(first["body"], b"{}")
            waiter = asyncio.ensure_future(exchange.receive())
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            exchange.finish()
            self.assertEqual((await waiter)["type"], "http.disconnect")

        asyncio.run(scenario())

    def test_response_collects_start_and_chunks_and_ignores_other_messages(self):
        async def scenario():
            exchange = alana_mcp._AsgiExchange(b"")
            await exchange.send({"type": "http.response.start", "status": 202, "headers": [(b"x-a", b"1")]})
            await exchange.send({"type": "http.response.body", "body": b"a", "more_body": True})
            await exchange.send({"type": "http.response.trailers"})
            self.assertFalse(exchange._finished.is_set())
            await exchange.send({"type": "http.response.body", "body": b"b"})
            self.assertTrue(exchange._finished.is_set())
            return exchange

        exchange = asyncio.run(scenario())
        self.assertEqual((exchange.status, exchange.headers, exchange.body), (202, (("x-a", "1"),), b"ab"))


class ConstructionTests(unittest.TestCase):
    def test_endpoint_refuses_to_start_when_the_sdk_session_manager_never_starts(self):
        with mock.patch.object(alana_mcp, "threading") as threading_module, mock.patch.object(
            alana_mcp.asyncio, "new_event_loop"
        ):
            threading_module.Event.return_value.wait.return_value = False
            with self.assertRaisesRegex(RuntimeError, "did not start"):
                McpEndpoint(
                    program_id="p",
                    lifecycle=lambda: {},
                    live_profile=lambda: {},
                    authorizer=Authorizer(),
                    metrics=Metrics(),
                )


class ControlWiringTests(unittest.TestCase):
    """The control server's stdlib handler, driven through in-memory streams (no sockets)."""

    def setUp(self):
        self.metrics = mock.Mock()
        self.endpoint = mock.Mock()
        self.oauth = mock.Mock()
        self.endpoint.handle.return_value = alana_mcp_response(200, b"mcp")
        self.oauth.handle.return_value = alana_mcp_response(200, b"oauth")
        patches = [
            mock.patch.object(control, "METRICS", self.metrics),
            mock.patch.object(control, "MCP_ENDPOINT", self.endpoint),
            mock.patch.object(control, "OAUTH_PROXY", self.oauth),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_handler(self, method, path, body=b"", headers=()):
        raw = "".join(f"{name}: {value}\r\n" for name, value in headers) + "\r\n"
        handler = control.Handler.__new__(control.Handler)
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.headers = email.message_from_string(raw)
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.client_address = ("198.51.100.4", 4242)
        with contextlib.redirect_stdout(io.StringIO()):
            getattr(handler, f"do_{method}")()
        return handler.wfile.getvalue()

    def test_mcp_post_is_handed_to_the_endpoint_with_its_request_view(self):
        raw = self.run_handler("POST", "/mcp", b'{"x":1}', [("Content-Length", "7"), ("Authorization", "Bearer t")])
        self.assertEqual(status_of(raw), 200)
        request = self.endpoint.handle.call_args.args[0]
        self.assertEqual((request.method, request.path, request.body), ("POST", "/mcp", b'{"x":1}'))
        self.assertEqual(request.declared_length, 7)
        self.assertEqual(request.headers["authorization"], "Bearer t")
        self.assertEqual(request.client, "198.51.100.4")
        self.metrics.observe_http.assert_called_once()
        self.assertEqual(self.metrics.observe_http.call_args.args[:2], ("POST", "mcp"))

    def test_mcp_get_and_delete_are_routed_to_the_endpoint(self):
        self.endpoint.handle.return_value = alana_mcp_response(405, b"")
        self.assertEqual(status_of(self.run_handler("GET", "/mcp", headers=[("Accept", "application/json")])), 405)
        self.assertEqual(status_of(self.run_handler("DELETE", "/mcp")), 405)
        self.assertEqual(self.endpoint.handle.call_args.args[0].method, "DELETE")

    def test_sign_in_paths_are_routed_to_the_proxy(self):
        raw = self.run_handler("GET", "/.well-known/oauth-authorization-server", headers=[("Host", "api.example")])
        self.assertTrue(raw.endswith(b"oauth"))
        self.oauth.handle.assert_called_once()
        self.assertEqual(self.metrics.observe_http.call_args.args[:2], ("GET", "oauth"))
        self.run_handler("POST", "/oauth/token", body=b"grant_type=x", headers=[("Content-Length", "12")])
        self.assertEqual(self.oauth.handle.call_args.args[0].body, b"grant_type=x")

    def test_bad_content_length_is_treated_as_zero(self):
        self.run_handler("POST", "/oauth/register", headers=[("Content-Length", "abc")])
        request = self.oauth.handle.call_args.args[0]
        self.assertEqual((request.declared_length, request.body), (0, b""))

    def test_oversized_body_is_declared_but_not_read(self):
        self.run_handler("POST", "/mcp", body=b"x" * 10, headers=[("Content-Length", str(MAX_BODY_BYTES + 1))])
        request = self.endpoint.handle.call_args.args[0]
        self.assertEqual((request.declared_length, request.body), (MAX_BODY_BYTES + 1, b""))

    def test_delete_on_a_lifecycle_path_stays_unsupported(self):
        raw = self.run_handler("DELETE", "/v1/programs/test-program/lifecycle")
        self.assertEqual(status_of(raw), 501)
        self.endpoint.handle.assert_not_called()

    def test_lifecycle_paths_are_left_to_the_existing_routes(self):
        self.assertFalse(control.Handler.serve_public(mock.Mock(path="/metrics", headers={}), "GET"))

    def test_absent_surfaces_fail_closed_with_503_and_read_no_body(self):
        with mock.patch.object(control, "MCP_ENDPOINT", None), mock.patch.object(control, "OAUTH_PROXY", None):
            mcp_raw = self.run_handler("POST", "/mcp", b'{"x":1}', [("Content-Length", "7"), ("Authorization", "Bearer t")])
            oauth_raw = self.run_handler("GET", "/.well-known/oauth-authorization-server")
        for raw, route in ((mcp_raw, b"mcp"), (oauth_raw, b"oauth")):
            self.assertEqual(status_of(raw), 503)
            self.assertIn(b"Retry-After: 5", raw)
            self.assertIn(b"Cache-Control: no-store", raw)
            self.assertTrue(raw.endswith(b'{"error": "' + route + b' unavailable"}'))
            self.assertNotIn(b"Bearer t", raw)
        self.endpoint.handle.assert_not_called()
        self.oauth.handle.assert_not_called()
        self.assertEqual(
            [call.args[:3] for call in self.metrics.observe_http.call_args_list],
            [("POST", "mcp", 503), ("GET", "oauth", 503)],
        )

    def test_control_server_routes_exactly_the_sign_in_proxy_paths(self):
        from alana_mcp_oauth import DISCOVERY_PATHS, OAUTH_PATHS

        self.assertEqual(control.SIGN_IN_PATHS, DISCOVERY_PATHS | OAUTH_PATHS)
        self.assertEqual(control.MCP_PATH, MCP_PATH)

    def test_build_oauth_proxy_returns_the_sign_in_proxy(self):
        from alana_mcp_oauth import OAuthProxy

        with mock.patch.object(control, "METRICS", Metrics()):
            self.assertIsInstance(control.build_oauth_proxy(), OAuthProxy)

    def test_main_builds_both_surfaces_when_the_sdk_is_installed(self):
        server = mock.Mock()
        server.serve_forever.side_effect = KeyboardInterrupt
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(control, "STATE_DIR", Path(temp)), \
                mock.patch.object(control.subprocess, "run"), \
                mock.patch.object(control, "StateStore"), \
                mock.patch.object(control, "SubprocessPipeline"), \
                mock.patch.object(control, "CroccanteClient"), \
                mock.patch.object(control, "LifecycleManager"), \
                mock.patch.object(control, "RecordingController"), \
                mock.patch.object(control, "ThreadingHTTPServer", return_value=server), \
                mock.patch.object(control, "start_condell_server"), \
                mock.patch.object(control.signal, "signal"), \
                contextlib.redirect_stdout(io.StringIO()):
            control.main()
        from alana_mcp_oauth import OAuthProxy

        self.assertIsInstance(control.MCP_ENDPOINT, McpEndpoint)
        self.assertIsInstance(control.OAUTH_PROXY, OAuthProxy)

    def test_build_mcp_endpoint_wires_the_sdk_endpoint_to_the_manager(self):
        manager = mock.Mock()
        manager.view.return_value = {"actualState": "stopped"}
        manager.live_profile = {"profile": None, "checksum": None}
        with mock.patch.object(control, "manager", return_value=manager), mock.patch.object(control, "METRICS", Metrics()):
            endpoint = control.build_mcp_endpoint()
        self.assertIsInstance(endpoint, McpEndpoint)
        self.assertEqual(endpoint.handle(post_request(TOOLS_LIST, authorization=None)).status, 401)


def status_of(raw):
    return int(re.match(rb"HTTP/1\.[01] (\d{3})", raw).group(1))


def alana_mcp_response(status, body):
    from alana_mcp_http import Response

    return Response(status, body, (("Content-Type", "text/plain"),))


if __name__ == "__main__":
    unittest.main()
