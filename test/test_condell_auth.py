"""condell_auth with the vendored Condell #1 vectors; every dependency is injected."""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

import grpc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import condell_auth  # noqa: E402

VECTORS = condell_auth.load_vectors(ROOT / "test" / "fixtures" / "vectors" / "pat.json")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class VectorTests(unittest.TestCase):
    def test_every_shared_vector(self):
        for case in VECTORS["cases"]:
            with self.subTest(case["case"]):
                fake = condell_auth.FakeAuthorizer(VECTORS["fixtures"], unavailable=bool(case.get("source_fails")))
                expect = case["expect"]
                if expect.get("error") == "authorizer-unavailable":
                    with self.assertRaises(condell_auth.AuthorizerUnavailable):
                        fake.authorize(case["token"], case["permission"])
                    continue
                decision = fake.authorize(case["token"], case["permission"])
                self.assertEqual(decision.authenticated, expect["authenticated"])
                self.assertEqual(decision.allowed, expect["allowed"])
                self.assertEqual(decision.reason, expect["reason"])
                self.assertEqual(decision.principal_id, expect.get("principal_id", ""))

    def test_version_is_checked(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v.json"
            path.write_text(json.dumps({"version": "other"}))
            with self.assertRaises(ValueError):
                condell_auth.load_vectors(path)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.source = condell_auth.FakeAuthorizer(VECTORS["fixtures"])
        self.cache = condell_auth.CachedAuthorizer(self.source, self.clock, ttl=999)

    def test_decisions_are_cached_up_to_thirty_seconds(self):
        self.cache.authorize("fixture-pat-publish", "condell:stream:publish")
        self.cache.authorize("fixture-pat-publish", "condell:stream:publish")
        self.assertEqual(len(self.source.calls), 1)
        self.clock.now += 29
        self.cache.authorize("fixture-pat-publish", "condell:stream:publish")
        self.assertEqual(len(self.source.calls), 1)
        self.clock.now += 1
        self.cache.authorize("fixture-pat-publish", "condell:stream:publish")
        self.assertEqual(len(self.source.calls), 2)

    def test_cache_is_keyed_by_permission_and_never_holds_the_token(self):
        self.cache.authorize("fixture-pat-publish", "condell:stream:publish")
        self.cache.authorize("fixture-pat-publish", "condell:stream:apply")
        self.assertEqual(len(self.source.calls), 2)
        self.assertNotIn("fixture-pat-publish", repr(list(self.cache.cache)))

    def test_unavailable_is_not_cached(self):
        self.source.unavailable = True
        with self.assertRaises(condell_auth.AuthorizerUnavailable):
            self.cache.authorize("fixture-pat-publish", "condell:stream:publish")
        self.source.unavailable = False
        self.assertTrue(self.cache.authorize("fixture-pat-publish", "condell:stream:publish").allowed)

    def test_bearer_token_and_unconfigured_authorizer(self):
        self.assertEqual(condell_auth.bearer_token("Bearer abc"), "abc")
        self.assertEqual(condell_auth.bearer_token("Basic abc"), "")
        self.assertEqual(condell_auth.bearer_token(""), "")
        with self.assertRaises(condell_auth.AuthorizerUnavailable):
            condell_auth.UnavailableAuthorizer().authorize("t", "p")


class FakeStub:
    """Stands in for AuthorizationServiceStub: answers from the vendored fixtures, no channel."""

    def __init__(self, fixtures, fail=False):
        self.fake = condell_auth.FakeAuthorizer(fixtures)
        self.fail = fail
        self.requests = []

    def Authorize(self, request, timeout):  # noqa: N802
        self.requests.append((request, timeout))
        if self.fail:
            raise FakeRpcError()
        decision = self.fake.authorize(request.bearer_token, request.permission)
        return condell_auth.authorization_pb2.AuthorizeResponse(
            authenticated=decision.authenticated, allowed=decision.allowed,
            reason=decision.reason, principal_id=decision.principal_id,
        )


class FakeRpcError(grpc.RpcError):
    pass


class GrpcAuthorizerTests(unittest.TestCase):
    def test_every_shared_vector_through_the_authorize_wire_shape(self):
        for case in VECTORS["cases"]:
            with self.subTest(case["case"]):
                stub = FakeStub(VECTORS["fixtures"], fail=bool(case.get("source_fails")))
                authorizer = condell_auth.GrpcAuthorizer(stub, team_id="team-1", timeout=1.5)
                expect = case["expect"]
                if expect.get("error") == "authorizer-unavailable":
                    with self.assertRaises(condell_auth.AuthorizerUnavailable):
                        authorizer.authorize(case["token"], case["permission"])
                    continue
                decision = authorizer.authorize(case["token"], case["permission"])
                self.assertEqual(
                    (decision.authenticated, decision.allowed, decision.reason, decision.principal_id),
                    (expect["authenticated"], expect["allowed"], expect["reason"], expect.get("principal_id", "")),
                )
                request, timeout = stub.requests[0]
                self.assertEqual((request.permission, request.team_id, timeout), (case["permission"], "team-1", 1.5))

    def test_unavailable_authorizer_is_never_cached(self):
        stub = FakeStub(VECTORS["fixtures"], fail=True)
        cached = condell_auth.CachedAuthorizer(condell_auth.GrpcAuthorizer(stub), Clock())
        for _ in range(2):
            with self.assertRaises(condell_auth.AuthorizerUnavailable):
                cached.authorize("fixture-pat-controller", "condell:stream:apply")
        self.assertEqual(len(stub.requests), 2)
        self.assertEqual(cached.cache, {})


class BuildAuthorizerTests(unittest.TestCase):
    def build(self, url):
        insecure, secure, credentials = mock.Mock(), mock.Mock(), mock.Mock()
        with mock.patch.object(condell_auth.authorization_pb2_grpc, "AuthorizationServiceStub") as stub:
            built = condell_auth.build_authorizer(url, Clock(), "team-1", insecure, secure, credentials)
        return built, insecure, secure, credentials, stub

    def test_no_url_fails_closed(self):
        built, insecure, secure, _, _ = self.build("  ")
        self.assertIsInstance(built.source, condell_auth.UnavailableAuthorizer)
        insecure.assert_not_called()
        secure.assert_not_called()

    def test_plain_and_grpc_urls_use_an_insecure_channel(self):
        for url in ("authorizer.test:50052", "grpc://authorizer.test:50052"):
            with self.subTest(url):
                built, insecure, secure, _, stub = self.build(url)
                insecure.assert_called_once_with("authorizer.test:50052")
                secure.assert_not_called()
                stub.assert_called_once_with(insecure.return_value)
                self.assertIsInstance(built, condell_auth.CachedAuthorizer)
                self.assertEqual(built.ttl, condell_auth.DECISION_TTL_SECONDS)
                self.assertIs(built.source.stub, stub.return_value)
                self.assertEqual(built.source.team_id, "team-1")

    def test_grpcs_url_uses_tls(self):
        _, insecure, secure, credentials, stub = self.build("grpcs://pompeii.test:443")
        secure.assert_called_once_with("pompeii.test:443", credentials.return_value)
        insecure.assert_not_called()
        stub.assert_called_once_with(secure.return_value)


if __name__ == "__main__":
    unittest.main()
