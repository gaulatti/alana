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


class GrpcAuthorizerTests(unittest.TestCase):
    def test_the_authorize_call_maps_the_decision(self):
        stub = mock.Mock()
        stub.Authorize.return_value = mock.Mock(authenticated=True, allowed=True, reason="allowed",
                                                principal_id="principal-x")
        decision = condell_auth.GrpcAuthorizer(stub, timeout=2).authorize("tok", "condell:stream:apply")
        self.assertEqual(decision, condell_auth.Decision(True, True, "allowed", "principal-x"))
        request = stub.Authorize.call_args.args[0]
        self.assertEqual((request.bearer_token, request.permission), ("tok", "condell:stream:apply"))
        self.assertEqual(stub.Authorize.call_args.kwargs, {"timeout": 2})

    def test_a_transport_failure_is_unavailable_and_fails_closed(self):
        stub = mock.Mock()
        stub.Authorize.side_effect = grpc.RpcError()
        with self.assertRaises(condell_auth.AuthorizerUnavailable):
            condell_auth.GrpcAuthorizer(stub).authorize("tok", "condell:stream:apply")

    def test_the_environment_names_the_authorizer_and_its_transport(self):
        insecure = mock.Mock(return_value=mock.Mock(name="plain-channel"))
        secure = mock.Mock(return_value=mock.Mock(name="tls-channel"))
        ssl = mock.Mock(return_value="creds")
        factories = {"insecure": insecure, "secure": secure, "ssl_credentials": ssl}
        self.assertIsInstance(condell_auth.authorizer_from_environ({}, **factories),
                              condell_auth.UnavailableAuthorizer)
        insecure.assert_not_called()
        plain = condell_auth.authorizer_from_environ({"CONDELL_AUTHORIZER_URL": "grpc://auth.test:50051"}, **factories)
        insecure.assert_called_once_with("auth.test:50051")
        self.assertIsInstance(plain, condell_auth.GrpcAuthorizer)
        condell_auth.authorizer_from_environ({"CONDELL_AUTHORIZER_URL": "grpcs://auth.test:443"}, **factories)
        secure.assert_called_once_with("auth.test:443", "creds")


if __name__ == "__main__":
    unittest.main()
