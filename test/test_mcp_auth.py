import unittest
from unittest import mock

from alana_mcp_auth import (
    FAILURE_LIMIT,
    PROGRAMS_READ_KEY,
    RETRY_AFTER_SECONDS,
    FailureLimiter,
    authenticate,
    bearer_credential,
    credential_kind,
)
from alana_pompeii import Authorizer, Decision, Undecidable

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl"
PAT = "pmp_pat_" + "A" * 43
WRITE_KEY = "alana:programs:write"


def allowing():
    return mock.Mock(return_value="allow")


class BearerRoutingTests(unittest.TestCase):
    def test_no_authorization_header_is_no_credential(self):
        self.assertIsNone(bearer_credential(None))

    def test_non_bearer_scheme_is_no_credential(self):
        self.assertIsNone(bearer_credential("Basic abc"))

    def test_bearer_credential_is_stripped(self):
        self.assertEqual(bearer_credential("Bearer  " + JWT + " "), JWT)

    def test_shapes_route_by_prefix_and_pattern(self):
        self.assertEqual(credential_kind(JWT), "jwt")
        self.assertEqual(credential_kind(PAT), "pat")
        self.assertIsNone(credential_kind("pmp_pat_" + "A" * 42))
        self.assertIsNone(credential_kind("pmp_pat_" + "A" * 44))
        self.assertIsNone(credential_kind("pmp_pat_" + "A" * 42 + "."))
        self.assertIsNone(credential_kind("opaque-token"))
        self.assertIsNone(credential_kind("a.b"))
        self.assertIsNone(credential_kind(""))


class AuthenticateTests(unittest.TestCase):
    def setUp(self):
        self.limiter = FailureLimiter()

    def run_auth(self, authorization, transport, key=PROGRAMS_READ_KEY, now=100.0, client="10.0.0.1"):
        return authenticate(
            authorization,
            key,
            client,
            authorizer=Authorizer(transport),
            limiter=self.limiter,
            now=now,
        )

    def test_no_bearer_is_401_and_never_calls_pompeii(self):
        transport = allowing()
        outcome = self.run_auth(None, transport)
        self.assertEqual((outcome.status, outcome.result), (401, "unauthenticated"))
        transport.assert_not_called()

    def test_jwt_allowed_by_pompeii(self):
        transport = allowing()
        outcome = self.run_auth("Bearer " + JWT, transport)
        self.assertEqual((outcome.status, outcome.result, outcome.key), (200, "allowed", PROGRAMS_READ_KEY))
        transport.assert_called_once_with(JWT, PROGRAMS_READ_KEY)

    def test_pat_allowed_for_read_key(self):
        transport = allowing()
        outcome = self.run_auth("Bearer " + PAT, transport)
        self.assertEqual(outcome.status, 200)
        transport.assert_called_once_with(PAT, PROGRAMS_READ_KEY)

    def test_deny_is_403_naming_the_key(self):
        transport = mock.Mock(return_value="deny")
        outcome = self.run_auth("Bearer " + JWT, transport)
        self.assertEqual((outcome.status, outcome.result, outcome.key), (403, "denied", PROGRAMS_READ_KEY))
        self.assertIsNone(outcome.retry_after)

    def test_undecidable_is_503_with_retry_after_five(self):
        transport = mock.Mock(side_effect=RuntimeError("unreachable"))
        outcome = self.run_auth("Bearer " + JWT, transport)
        self.assertEqual((outcome.status, outcome.result, outcome.retry_after), (503, "undecidable", RETRY_AFTER_SECONDS))
        self.assertEqual(RETRY_AFTER_SECONDS, 5)

    def test_unconfigured_seam_is_undecidable_not_allowed(self):
        outcome = authenticate(
            "Bearer " + JWT,
            PROGRAMS_READ_KEY,
            "10.0.0.1",
            authorizer=Authorizer(),
            limiter=self.limiter,
            now=1.0,
        )
        self.assertEqual(outcome.status, 503)

    def test_malformed_pat_is_401_with_zero_pompeii_calls(self):
        transport = allowing()
        outcome = self.run_auth("Bearer pmp_pat_short", transport)
        self.assertEqual((outcome.status, outcome.result), (401, "malformed"))
        transport.assert_not_called()

    def test_other_shape_is_401_with_zero_pompeii_calls(self):
        transport = allowing()
        outcome = self.run_auth("Bearer opaque", transport)
        self.assertEqual((outcome.status, outcome.result), (401, "malformed"))
        transport.assert_not_called()

    def test_pat_on_a_non_read_key_is_refused_without_a_call(self):
        transport = allowing()
        outcome = self.run_auth("Bearer " + PAT, transport, key=WRITE_KEY)
        self.assertEqual((outcome.status, outcome.result, outcome.key), (403, "denied", WRITE_KEY))
        transport.assert_not_called()

    def test_jwt_on_a_non_read_key_still_asks_pompeii(self):
        transport = allowing()
        outcome = self.run_auth("Bearer " + JWT, transport, key=WRITE_KEY)
        self.assertEqual(outcome.status, 200)
        transport.assert_called_once_with(JWT, WRITE_KEY)

    def test_repeated_refusals_return_429_until_the_window_clears(self):
        transport = mock.Mock(return_value="deny")
        for attempt in range(FAILURE_LIMIT):
            self.assertEqual(self.run_auth("Bearer " + JWT, transport, now=100.0 + attempt).status, 403)
        blocked = self.run_auth("Bearer " + JWT, transport, now=110.0)
        self.assertEqual((blocked.status, blocked.result), (429, "rate_limited"))
        self.assertEqual(blocked.retry_after, 50)
        self.assertEqual(transport.call_count, FAILURE_LIMIT)
        self.assertEqual(self.run_auth("Bearer " + JWT, transport, now=160.5).status, 403)

    def test_rate_limited_request_is_not_sent_to_pompeii(self):
        transport = mock.Mock(return_value="deny")
        for attempt in range(FAILURE_LIMIT):
            self.run_auth(None, transport, now=float(attempt))
        blocked = self.run_auth("Bearer " + JWT, transport, now=20.0)
        self.assertEqual(blocked.status, 429)
        transport.assert_not_called()

    def test_success_clears_recorded_failures(self):
        self.run_auth(None, allowing(), now=1.0)
        self.run_auth("Bearer " + JWT, allowing(), now=2.0)
        self.assertIsNone(self.limiter.retry_after("10.0.0.1", 3.0))
        self.assertEqual(self.limiter._failures, {})

    def test_undecidable_does_not_count_as_a_client_failure(self):
        transport = mock.Mock(side_effect=RuntimeError("down"))
        for attempt in range(FAILURE_LIMIT + 2):
            self.assertEqual(self.run_auth("Bearer " + JWT, transport, now=float(attempt)).status, 503)
        self.assertIsNone(self.limiter.retry_after("10.0.0.1", 50.0))

    def test_limits_are_per_client(self):
        for attempt in range(FAILURE_LIMIT):
            self.run_auth(None, allowing(), now=float(attempt), client="10.0.0.1")
        self.assertEqual(self.run_auth("Bearer " + JWT, allowing(), now=20.0, client="10.0.0.2").status, 200)


class FailureLimiterTests(unittest.TestCase):
    def test_window_expiry_releases_the_client(self):
        limiter = FailureLimiter(limit=2, window=10.0)
        limiter.record_failure("c", 0.0)
        limiter.record_failure("c", 1.0)
        self.assertEqual(limiter.retry_after("c", 2.0), 8)
        self.assertIsNone(limiter.retry_after("c", 10.5))

    def test_retry_after_is_at_least_one_second(self):
        limiter = FailureLimiter(limit=1, window=10.0)
        limiter.record_failure("c", 0.0)
        self.assertEqual(limiter.retry_after("c", 9.9999), 1)

    def test_memory_is_bounded_by_evicting_the_longest_tracked_client(self):
        limiter = FailureLimiter(limit=5, window=60.0, max_clients=2)
        limiter.record_failure("a", 0.0)
        limiter.record_failure("b", 1.0)
        limiter.record_failure("c", 2.0)
        self.assertEqual(set(limiter._failures), {"b", "c"})

    def test_a_tracked_client_is_not_evicted_by_its_own_failure(self):
        limiter = FailureLimiter(limit=5, window=60.0, max_clients=2)
        limiter.record_failure("a", 0.0)
        limiter.record_failure("b", 1.0)
        limiter.record_failure("a", 2.0)
        self.assertEqual(set(limiter._failures), {"a", "b"})
        self.assertEqual(len(limiter._failures["a"]), 2)

    def test_success_for_an_unknown_client_is_harmless(self):
        limiter = FailureLimiter()
        limiter.record_success("nobody")
        self.assertEqual(limiter._failures, {})


class AuthorizerSeamTests(unittest.TestCase):
    def test_allow_and_deny_answers(self):
        self.assertIs(Authorizer(lambda c, k: "allow").authorize("x", "k"), Decision.ALLOW)
        self.assertIs(Authorizer(lambda c, k: "deny").authorize("x", "k"), Decision.DENY)

    def test_unknown_answer_is_undecidable(self):
        with self.assertRaises(Undecidable):
            Authorizer(lambda c, k: "maybe").authorize("x", "k")

    def test_transport_failure_is_undecidable_not_allowed(self):
        def broken(credential, key):
            raise OSError("reset")

        with self.assertRaises(Undecidable):
            Authorizer(broken).authorize("x", "k")

    def test_no_client_is_undecidable(self):
        with self.assertRaises(Undecidable):
            Authorizer().authorize("x", "k")


if __name__ == "__main__":
    unittest.main()
