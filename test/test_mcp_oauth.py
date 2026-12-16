import base64
import hashlib
import json
import re
import unittest
from unittest import mock
from urllib.parse import parse_qs

import alana_mcp_oauth
from alana_metrics import Metrics
from alana_mcp_http import Request
from alana_mcp_oauth import (
    BINDING_COOKIE,
    CODE_TTL_SECONDS,
    PENDING_TTL_SECONDS,
    OAuthProxy,
    SignInRefused,
    SignInUnavailable,
    callback_allowed,
)

REDIRECT = "http://127.0.0.1:8123/callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
HOST = {"host": "api.example.test"}


def request(method, path, query="", body=b"", headers=None):
    return Request(method, path, query, dict(headers or {}), body, len(body), "127.0.0.1")


def query_string(**values):
    from urllib.parse import urlencode

    return urlencode(values)


def counter(metrics, step, result):
    return metrics.counters.get(("alana_mcp_oauth_total", (("result", result), ("step", step))), 0)


DEFAULT = object()


class Harness:
    """An OAuth proxy with an injectable clock and mocked Cognito seams."""

    def __init__(self, exchange=DEFAULT, sign_in_url=True):
        self.now = [1000.0]
        self.metrics = Metrics()
        self.exchange = mock.Mock(return_value="access-token-1") if exchange is DEFAULT else exchange
        self.proxy = OAuthProxy(
            metrics=self.metrics,
            sign_in_url=(lambda pending: f"https://login.example.test/authorize?state={pending}") if sign_in_url else None,
            exchange=self.exchange,
            clock=lambda: self.now[0],
        )

    def register(self, uris=(REDIRECT,)):
        return self.proxy.handle(request("POST", "/oauth/register", body=json.dumps({"redirect_uris": list(uris)}).encode()))

    def client_id(self, uris=(REDIRECT,)):
        return json.loads(self.register(uris).body)["client_id"]

    def authorize_query(self, client_id, redirect=REDIRECT, state="client-state", challenge=CHALLENGE):
        return query_string(
            client_id=client_id,
            redirect_uri=redirect,
            response_type="code",
            code_challenge=challenge,
            code_challenge_method="S256",
            state=state,
        )

    def consent(self, client_id, **overrides):
        query = self.authorize_query(client_id, **overrides)
        return self.proxy.handle(request("GET", "/oauth/authorize", query=query, headers=HOST))

    @staticmethod
    def pending_and_cookie(response):
        pending = re.search(r'name="pending" value="([^"]+)"', response.body.decode()).group(1)
        set_cookie = dict(response.headers)["Set-Cookie"]
        return pending, set_cookie.split(";")[0]

    def approve(self, pending, cookie):
        headers = {"cookie": cookie} if cookie else {}
        return self.proxy.handle(request("POST", "/oauth/authorize", body=f"pending={pending}".encode(), headers=headers))

    def callback(self, state, cookie, code="cognito-code"):
        headers = {"cookie": cookie} if cookie else {}
        return self.proxy.handle(request("GET", "/oauth/callback", query=query_string(code=code, state=state), headers=headers))

    def token(self, code, **overrides):
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "client_id": overrides.pop("client_id"),
            "redirect_uri": REDIRECT,
        }
        form.update(overrides)
        return self.proxy.handle(request("POST", "/oauth/token", body=query_string(**form).encode()))

    def signed_in(self, client_id=None, redirect=REDIRECT, state="client-state"):
        """Run consent, approval, and callback; return (client_id, code) from the redirect."""
        client_id = client_id or self.client_id(uris=(redirect,))
        pending, cookie = self.pending_and_cookie(self.consent(client_id, redirect=redirect, state=state))
        self.approve(pending, cookie)
        response = self.callback(pending, cookie)
        location = dict(response.headers)["Location"]
        return client_id, parse_qs(location.split("?", 1)[1])["code"][0], response


class CallbackRuleTests(unittest.TestCase):
    def test_loopback_on_any_port_is_allowed(self):
        self.assertTrue(callback_allowed("http://127.0.0.1:9/cb"))
        self.assertTrue(callback_allowed("http://localhost/cb"))
        self.assertTrue(callback_allowed("http://[::1]:5000/cb"))

    def test_listed_https_hosts_are_allowed(self):
        for host in ("chatgpt.com", "claude.ai", "claude.com", "www.cursor.com"):
            self.assertTrue(callback_allowed(f"https://{host}/oauth/callback"), host)

    def test_other_hosts_and_shapes_are_refused(self):
        refused = [
            "https://evil.example/cb",
            "https://claude.ai:8443/cb",
            "http://claude.ai/cb",
            "http://10.0.0.5/cb",
            "https://user:pw@claude.ai/cb",
            "https://claude.ai/cb#frag",
            "https://claude.ai:notaport/cb",
            "javascript:alert(1)",
        ]
        for uri in refused:
            self.assertFalse(callback_allowed(uri), uri)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def test_authorization_server_metadata_lists_the_four_endpoints(self):
        response = self.h.proxy.handle(request("GET", "/.well-known/oauth-authorization-server", headers=HOST))
        self.assertEqual(response.status, 200)
        metadata = json.loads(response.body)
        origin = "https://api.example.test"
        self.assertEqual(metadata["authorization_endpoint"], f"{origin}/oauth/authorize")
        self.assertEqual(metadata["token_endpoint"], f"{origin}/oauth/token")
        self.assertEqual(metadata["registration_endpoint"], f"{origin}/oauth/register")
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(counter(self.h.metrics, "discovery", "success"), 1)

    def test_protected_resource_metadata_names_the_mcp_resource(self):
        response = self.h.proxy.handle(request("GET", "/.well-known/oauth-protected-resource", headers=HOST))
        self.assertEqual(json.loads(response.body), {"resource": "https://api.example.test/mcp", "authorization_servers": ["https://api.example.test"]})

    def test_invalid_or_missing_host_is_refused(self):
        self.assertEqual(self.h.proxy.handle(request("GET", "/.well-known/oauth-protected-resource", headers={"host": "bad host"})).status, 400)
        self.assertEqual(self.h.proxy.handle(request("GET", "/.well-known/oauth-authorization-server")).status, 400)
        self.assertEqual(counter(self.h.metrics, "discovery", "refused"), 2)

    def test_discovery_is_get_only_and_unknown_paths_are_404(self):
        self.assertEqual(self.h.proxy.handle(request("POST", "/.well-known/oauth-authorization-server", headers=HOST)).status, 404)
        self.assertEqual(self.h.proxy.handle(request("GET", "/nope")).status, 404)
        self.assertEqual(counter(self.h.metrics, "other", "other"), 2)


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def test_allowlisted_callbacks_register(self):
        response = self.h.register([REDIRECT, "https://claude.ai/api/mcp/auth_callback"])
        self.assertEqual(response.status, 201)
        payload = json.loads(response.body)
        self.assertTrue(payload["client_id"])
        self.assertEqual(payload["token_endpoint_auth_method"], "none")
        self.assertEqual(counter(self.h.metrics, "register", "success"), 1)

    def test_unlisted_callback_is_400(self):
        self.assertEqual(self.h.register(["https://evil.example/cb"]).status, 400)
        self.assertEqual(counter(self.h.metrics, "register", "refused"), 1)

    def test_malformed_registration_bodies_are_400(self):
        bad = [b"not json", b"[]", b"{}", b'{"redirect_uris": []}', b'{"redirect_uris": [1]}', b'{"redirect_uris": "x"}']
        for body in bad:
            response = self.h.proxy.handle(request("POST", "/oauth/register", body=body))
            self.assertEqual(response.status, 400, body)
        self.assertEqual(self.h.proxy.handle(request("POST", "/oauth/register")).status, 400)

    def test_registration_is_capped_at_1000_clients(self):
        with mock.patch.object(alana_mcp_oauth, "MAX_ENTRIES", 1):
            self.h.register()
            self.assertEqual(self.h.register().status, 503)


class AuthorizeTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.client_id = self.h.client_id()

    def test_allowlisted_callback_gets_the_consent_page_with_a_strict_binding_cookie(self):
        response = self.h.consent(self.client_id)
        self.assertEqual(response.status, 200)
        headers = dict(response.headers)
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertIn(f"{BINDING_COOKIE}=", headers["Set-Cookie"])
        self.assertIn("127.0.0.1", response.body.decode())
        self.assertEqual(counter(self.h.metrics, "authorize", "success"), 1)

    def test_unlisted_callback_is_400(self):
        self.assertEqual(self.h.consent(self.client_id, redirect="http://localhost:1/unlisted").status, 400)

    def test_unknown_client_or_bad_parameters_are_400(self):
        self.assertEqual(self.h.consent("unknown-client").status, 400)
        self.assertEqual(self.h.consent(self.client_id, challenge="").status, 400)
        self.assertEqual(self.h.proxy.handle(request("GET", "/oauth/authorize", query="response_type=token")).status, 400)
        plain = query_string(
            client_id=self.client_id,
            redirect_uri=REDIRECT,
            response_type="code",
            code_challenge=CHALLENGE,
            code_challenge_method="plain",
        )
        self.assertEqual(self.h.proxy.handle(request("GET", "/oauth/authorize", query=plain)).status, 400)
        self.assertEqual(counter(self.h.metrics, "authorize", "refused"), 4)

    def test_pending_sign_ins_are_capped(self):
        with mock.patch.object(alana_mcp_oauth, "MAX_ENTRIES", 0):
            self.assertEqual(self.h.consent(self.client_id).status, 503)
        self.assertEqual(counter(self.h.metrics, "authorize", "unavailable"), 1)

    def test_approval_without_the_binding_cookie_is_unbound(self):
        pending, _ = self.h.pending_and_cookie(self.h.consent(self.client_id))
        self.assertEqual(self.h.approve(pending, None).status, 400)
        self.assertEqual(self.h.approve(pending, "alana_oauth_bind=garbage").status, 400)
        self.assertEqual(self.h.approve("", None).status, 400)

    def test_approval_with_a_forged_binding_is_unbound(self):
        pending, cookie = self.h.pending_and_cookie(self.h.consent(self.client_id))
        forged = cookie.rsplit(".", 1)[0] + "." + "0" * 64
        self.assertEqual(self.h.approve(pending, forged).status, 400)

    def test_approval_of_an_expired_pending_sign_in_is_refused(self):
        pending, cookie = self.h.pending_and_cookie(self.h.consent(self.client_id))
        self.h.now[0] += PENDING_TTL_SECONDS
        self.assertEqual(self.h.approve(pending, cookie).status, 400)

    def test_expired_pending_sign_ins_are_purged_before_admission(self):
        stale_id, _ = self.h.pending_and_cookie(self.h.consent(self.client_id))
        self.h.now[0] += PENDING_TTL_SECONDS
        fresh_id, _ = self.h.pending_and_cookie(self.h.consent(self.client_id))
        self.assertNotIn(stale_id, self.h.proxy._pending)
        self.assertIn(fresh_id, self.h.proxy._pending)

    def test_approval_redirects_to_the_sign_in_target(self):
        pending, cookie = self.h.pending_and_cookie(self.h.consent(self.client_id))
        response = self.h.approve(pending, cookie)
        self.assertEqual(response.status, 303)
        self.assertEqual(dict(response.headers)["Location"], f"https://login.example.test/authorize?state={pending}")
        # The consent page and the approval are both successful authorize steps.
        self.assertEqual(counter(self.h.metrics, "authorize", "success"), 2)

    def test_approval_without_a_sign_in_target_fails_closed_with_503(self):
        harness = Harness(sign_in_url=False)
        client_id = harness.client_id()
        pending, cookie = harness.pending_and_cookie(harness.consent(client_id))
        self.assertEqual(harness.approve(pending, cookie).status, 503)
        self.assertEqual(counter(harness.metrics, "authorize", "unavailable"), 1)


class CallbackAndTokenTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def test_full_sign_in_issues_a_single_use_code_that_yields_the_token(self):
        client_id, code, response = self.h.signed_in()
        self.assertEqual(response.status, 303)
        location = dict(response.headers)["Location"]
        self.assertTrue(location.startswith(REDIRECT + "?"))
        self.assertEqual(parse_qs(location.split("?", 1)[1])["state"], ["client-state"])
        self.assertIn("Max-Age=0", dict(response.headers)["Set-Cookie"])
        self.h.exchange.assert_called_once_with("cognito-code")

        token = self.h.token(code, client_id=client_id)
        self.assertEqual(token.status, 200)
        self.assertEqual(json.loads(token.body), {"access_token": "access-token-1", "token_type": "Bearer"})
        self.assertEqual(counter(self.h.metrics, "token", "success"), 1)

    def test_replayed_code_is_refused(self):
        client_id, code, _ = self.h.signed_in()
        self.assertEqual(self.h.token(code, client_id=client_id).status, 200)
        replay = self.h.token(code, client_id=client_id)
        self.assertEqual(replay.status, 400)
        self.assertEqual(json.loads(replay.body), {"error": "invalid_grant"})
        self.assertEqual(counter(self.h.metrics, "token", "refused"), 1)

    def test_expired_code_is_refused(self):
        client_id, code, _ = self.h.signed_in()
        self.h.now[0] += CODE_TTL_SECONDS
        self.assertEqual(self.h.token(code, client_id=client_id).status, 400)

    def test_wrong_verifier_client_or_redirect_is_refused_and_still_consumes_the_code(self):
        client_id, code, _ = self.h.signed_in()
        self.assertEqual(self.h.token(code, client_id=client_id, code_verifier="w" * 50).status, 400)
        self.assertEqual(self.h.token(code, client_id=client_id).status, 400)
        client_id, code, _ = self.h.signed_in()
        self.assertEqual(self.h.token(code, client_id="someone-else").status, 400)
        client_id, code, _ = self.h.signed_in()
        self.assertEqual(self.h.token(code, client_id=client_id, redirect_uri="http://127.0.0.1:1/x").status, 400)

    def test_unsupported_grant_and_unknown_code_are_refused(self):
        client_id, code, _ = self.h.signed_in()
        self.assertEqual(json.loads(self.h.token(code, client_id=client_id, grant_type="refresh_token").body)["error"], "unsupported_grant_type")
        self.assertEqual(self.h.token("never-issued", client_id=client_id).status, 400)
        self.assertEqual(counter(self.h.metrics, "token", "refused"), 2)

    def test_callback_without_state_or_with_another_browsers_binding_is_unbound(self):
        pending, cookie = self.h.pending_and_cookie(self.h.consent(self.h.client_id()))
        self.assertEqual(self.h.callback("", cookie).status, 400)
        self.assertEqual(self.h.callback(pending, None).status, 400)
        self.assertEqual(self.h.callback(pending, "alana_oauth_bind=nodot").status, 400)
        self.assertEqual(self.h.callback("someone-else", cookie).status, 400)

    def test_callback_for_an_expired_pending_sign_in_is_refused(self):
        pending, cookie = self.h.pending_and_cookie(self.h.consent(self.h.client_id()))
        self.h.now[0] += PENDING_TTL_SECONDS
        self.assertEqual(self.h.callback(pending, cookie).status, 400)

    def test_callback_without_a_cognito_exchange_fails_closed(self):
        harness = Harness(exchange=None)
        pending, cookie = harness.pending_and_cookie(harness.consent(harness.client_id()))
        self.assertEqual(harness.callback(pending, cookie).status, 503)

    def test_cognito_refusal_and_outage_map_to_400_and_503(self):
        refused = Harness(exchange=mock.Mock(side_effect=SignInRefused()))
        pending, cookie = refused.pending_and_cookie(refused.consent(refused.client_id()))
        self.assertEqual(refused.callback(pending, cookie).status, 400)
        down = Harness(exchange=mock.Mock(side_effect=SignInUnavailable()))
        pending, cookie = down.pending_and_cookie(down.consent(down.client_id()))
        self.assertEqual(down.callback(pending, cookie).status, 503)
        self.assertEqual(counter(down.metrics, "callback", "unavailable"), 1)

    def test_codes_are_capped_at_1000(self):
        pending, cookie = self.h.pending_and_cookie(self.h.consent(self.h.client_id()))
        self.h.proxy._codes["filler"] = {"expires": self.h.now[0] + 999}
        with mock.patch.object(alana_mcp_oauth, "MAX_ENTRIES", 1):
            self.assertEqual(self.h.callback(pending, cookie).status, 503)

    def test_redirect_with_an_existing_query_keeps_it(self):
        client_id, code, response = self.h.signed_in(redirect="http://localhost:7000/cb?flow=1")
        self.assertIn("/cb?flow=1&code=", dict(response.headers)["Location"])

    def test_token_for_an_unknown_request_without_a_body(self):
        self.assertEqual(self.h.proxy.handle(request("POST", "/oauth/token")).status, 400)

    def test_undecodable_form_bytes_are_tolerated(self):
        response = self.h.proxy.handle(request("POST", "/oauth/token", body=b"code=\xff\xfe"))
        self.assertEqual(response.status, 400)


class MetricsMappingTests(unittest.TestCase):
    def test_oauth_steps_and_results_stay_on_the_closed_label_set(self):
        h = Harness()
        h.register(["https://evil.example/cb"])
        h.proxy.handle(request("GET", "/oauth/callback"))
        counted = {key for key in h.metrics.counters if key[0] == "alana_mcp_oauth_total"}
        allowed_steps = {"discovery", "register", "authorize", "callback", "token", "other"}
        allowed_results = {"success", "refused", "unavailable", "other"}
        for _, labels in counted:
            values = dict(labels)
            self.assertIn(values["step"], allowed_steps)
            self.assertIn(values["result"], allowed_results)


if __name__ == "__main__":
    unittest.main()
