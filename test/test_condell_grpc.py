"""condell.v1 StreamControl over gRPC for the render role (alana#45-6), in process.

A fake gRPC context, the vendored PAT vectors as the Authorizer, a fake launcher and a fake
Secrets Manager client: no network, no grpc, no boto3.
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import condell_auth  # noqa: E402
import condell_grpc as cg  # noqa: E402
import condell_render as cr  # noqa: E402
import condell_wire as wire  # noqa: E402

VECTORS = condell_auth.load_vectors(ROOT / "test" / "fixtures" / "condell-pat-vectors.json")
TOKENS = {item["principal_id"]: item["token"] for item in VECTORS["fixtures"]}
CONTROLLER = TOKENS["principal-controller"]
OTHER = TOKENS["principal-other"]
OBS = TOKENS["principal-obs"]
PUBLISH_PAT = "pmp_pat_publishSecretValue"


class Aborted(Exception):
    pass


class Context:
    def __init__(self, token=""):
        self.metadata = (("authorization", f"Bearer {token}"),) if token else ()
        self.trailing = ()
        self.code = None

    def invocation_metadata(self):
        return self.metadata

    def set_trailing_metadata(self, trailing):
        self.trailing = trailing

    def abort(self, code, message):
        self.code = code
        raise Aborted(message)


class Handle:
    def __init__(self, env):
        self.env = dict(env)
        self.stopped = False

    def stop(self):
        self.stopped = True

    def ready(self):
        return True

    def targets(self):
        return {1: {"running": True, "progressing": True, "code": None}}


class SecretsClient:
    def __init__(self, values):
        self.values = values
        self.calls = 0

    def get_secret_value(self, SecretId):
        self.calls += 1
        if SecretId not in self.values:
            raise RuntimeError(f"AccessDenied on {SecretId} with secret text")
        return {"SecretString": self.values[SecretId]}


def render_spec(url="https://alcantara.test/program/modoitaliano.tv", width=1280, height=720):
    web = wire._message(1, wire._string(1, url))
    return web + b"".join(wire._integer(n, v) for n, v in ((3, width), (4, height), (5, 30), (6, 4500), (7, 160)))


def apply_request(stream_id="modoitaliano.tv", generation=7, role=wire.RENDER, spec=None, targets=None):
    order = wire.Order(
        stream_id=stream_id,
        role=role,
        generation=generation,
        lease_seconds=90,
        spec="",
        outputs=tuple(
            targets
            or (
                wire.Target(
                    "croccante",
                    "rtmp://192.168.0.99:31935/ingest",
                    key_ref=wire.SecretRef("aws-secretsmanager", "media/condell/publish-pat", "token"),
                ),
            )
        ),
    )
    body = wire.encode_order(order) + wire._message(12, render_spec() if spec is None else spec)
    return wire._message(1, body)


class GrpcCase(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.handles = []

        def launch(env):
            handle = Handle(env)
            self.handles.append(handle)
            return handle

        self.engine = cr.RenderEngine(
            condell_auth.FakeAuthorizer(VECTORS["fixtures"]), launch, lambda: self.now[0], lambda: 1_800_000_000.0
        )
        self.secrets = SecretsClient({"media/condell/publish-pat": json.dumps({"token": PUBLISH_PAT})})
        self.keys = cg.SecretsManagerKeys(lambda: self.secrets, clock=lambda: self.now[0])
        self.service = cg.StreamControlService(self.engine, self.keys, "test-version")

    def refused(self, method, request, token):
        context = Context(token)
        with self.assertRaises(Aborted):
            method(request, context)
        return context

    def test_capabilities_advertise_the_render_role(self):
        caps = wire.decode_capabilities(self.service.capabilities(b"", Context()))
        self.assertEqual(caps.roles, (wire.RENDER,))
        self.assertEqual((caps.contract, caps.service_name, caps.max_streams), ("condell/v1", "alana", 1))
        self.assertEqual(caps.service_version, "test-version")
        self.assertEqual(caps.output_schemes, ("rtmp", "rtmps"))
        self.assertEqual(caps.ingest_rtmp_url, "")

    def test_apply_renders_the_ordered_source_to_the_condell_stream_key(self):
        status = wire.decode_stream_status(self.service.apply(apply_request(), Context(CONTROLLER)))
        self.assertEqual((status.stream_id, status.generation, status.state), ("modoitaliano.tv", 7, wire.LIVE))
        self.assertEqual(status.holder_principal_id, "principal-controller")
        self.assertEqual(status.outputs, (wire.TargetStatus("croccante", wire.LIVE, ""),))
        env = self.handles[0].env
        self.assertEqual(env["CHANNEL_BROWSER_URL"], "https://alcantara.test/program/modoitaliano.tv")
        self.assertEqual((env["RESOLUTION"], env["FPS"], env["VIDEO_BITRATE"], env["AUDIO_BITRATE"]),
                         ("1280x720", "30", "4500k", "160k"))
        # condell#1: the next hop admits `<streamId>?key=<PAT>`.
        self.assertEqual(env["RTMP_OUTPUTS"], f"rtmp://192.168.0.99:31935/ingest/modoitaliano.tv?key={PUBLISH_PAT}")
        # A renewal re-sends the same order: one render, the key read once (cached).
        self.service.apply(apply_request(), Context(CONTROLLER))
        self.assertEqual(len(self.handles), 1)
        self.assertEqual(self.secrets.calls, 1)

    def test_a_platform_key_stays_a_path_segment(self):
        request = apply_request(targets=(wire.Target("youtube", "rtmp://a.rtmp.youtube.test/live2", key="abcd-efgh"),))
        self.service.apply(request, Context(CONTROLLER))
        self.assertEqual(self.handles[0].env["RTMP_OUTPUTS"], "rtmp://a.rtmp.youtube.test/live2/abcd-efgh")

    def test_get_list_and_stop(self):
        self.service.apply(apply_request(), Context(CONTROLLER))
        got = wire.decode_stream_status(self.service.get(wire.encode_get_request("modoitaliano.tv"), Context(CONTROLLER)))
        self.assertEqual(got.state, wire.LIVE)
        listed = wire.decode_list_response(self.service.list(wire.encode_list_request(False), Context(CONTROLLER)))
        self.assertEqual([s.stream_id for s in listed], ["modoitaliano.tv"])
        stopped = wire.decode_stream_status(self.service.stop(wire.encode_stop_request("modoitaliano.tv", 7), Context(CONTROLLER)))
        self.assertEqual(stopped.state, wire.EXPIRED)
        self.assertTrue(self.handles[0].stopped)
        context = self.refused(self.service.get, wire.encode_get_request("modoitaliano.tv"), CONTROLLER)
        self.assertEqual(context.code, "NOT_FOUND")

    def test_refusals_carry_the_contract_code_and_reason(self):
        self.assertEqual(self.refused(self.service.apply, apply_request(), "").code, "UNAUTHENTICATED")
        self.assertEqual(self.refused(self.service.apply, apply_request(), OBS).code, "PERMISSION_DENIED")
        self.service.apply(apply_request(), Context(CONTROLLER))
        claimed = self.refused(self.service.apply, apply_request(), OTHER)
        self.assertEqual(claimed.code, "FAILED_PRECONDITION")
        self.assertEqual(wire.decode_status_reason(claimed.trailing[0][1]), "stream-claimed")
        stale = self.refused(self.service.apply, apply_request(generation=6), CONTROLLER)
        self.assertEqual(wire.decode_status_reason(stale.trailing[0][1]), "stale-generation")
        busy = self.refused(self.service.apply, apply_request(stream_id="other.tv"), CONTROLLER)
        self.assertEqual((busy.code, wire.decode_status_reason(busy.trailing[0][1])), ("RESOURCE_EXHAUSTED", "capacity"))

    def test_only_web_render_orders_are_accepted(self):
        self.assertEqual(self.refused(self.service.apply, apply_request(role=wire.DISTRIBUTE), CONTROLLER).code,
                         "INVALID_ARGUMENT")
        radio = wire._message(2, wire._string(1, "modoitaliano.fm"))
        self.assertEqual(self.refused(self.service.apply, apply_request(spec=radio), CONTROLLER).code, "INVALID_ARGUMENT")
        self.assertEqual(self.refused(self.service.apply, b"\xff\xff", CONTROLLER).code, "INVALID_ARGUMENT")
        self.assertEqual(self.handles, [])

    def test_an_unreadable_key_ref_is_refused_without_its_text_and_never_read_for_strangers(self):
        missing = apply_request(targets=(wire.Target("x", "rtmp://h/ingest",
                                                     key_ref=wire.SecretRef("aws-secretsmanager", "media/none", "token")),))
        context = self.refused(self.service.apply, missing, CONTROLLER)
        self.assertEqual(context.code, "INVALID_ARGUMENT")
        self.assertNotIn(b"AccessDenied", context.trailing[0][1])
        calls = self.secrets.calls
        self.refused(self.service.apply, apply_request(), OBS)
        self.assertEqual(self.secrets.calls, calls)
        wrong = apply_request(targets=(wire.Target("x", "rtmp://h/ingest", key_ref=wire.SecretRef("vault", "s", "")),))
        self.assertEqual(self.refused(self.service.apply, wrong, CONTROLLER).code, "INVALID_ARGUMENT")


class AuthorizerCase(unittest.TestCase):
    def test_pompeii_decisions_map_and_fail_closed(self):
        from pompeii_client import AuthorizeResult, PompeiiUnavailable

        class Client:
            def __init__(self, fail=False):
                self.fail = fail

            def authorize(self, token, permission):
                if self.fail:
                    raise PompeiiUnavailable("down")
                return AuthorizeResult(True, True, "", "sub", "prn_x", (), (permission,))

        decision = cg.PompeiiDecisions(Client()).authorize("t", "condell:stream:apply")
        self.assertEqual(decision, condell_auth.Decision(True, True, "", "prn_x"))
        with self.assertRaises(condell_auth.AuthorizerUnavailable):
            cg.PompeiiDecisions(Client(fail=True)).authorize("t", "condell:stream:apply")

    def test_the_authorizer_url_accepts_host_port_and_https(self):
        for value, endpoint in (("", "api.pompeii.gaulatti.com:443"),
                                ("https://api.pompeii.gaulatti.com", "api.pompeii.gaulatti.com:443"),
                                ("https://api.pompeii.gaulatti.com:443/", "api.pompeii.gaulatti.com:443"),
                                ("http://pompeii:50051", "pompeii:50051")):
            self.assertEqual(cg.authorizer_from_environment({"CONDELL_AUTHORIZER_URL": value}).client.endpoint, endpoint)


if __name__ == "__main__":
    unittest.main()
