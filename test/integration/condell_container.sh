#!/bin/bash
# Promotion check (#45-5), never run by CI or deploy: the built image starts with no PROGRAM_ID,
# CHANNEL_BROWSER_URL, RTMP_OUTPUTS or YOUTUBE_*, idles, and serves the render role over gRPC.
# Needs docker, python3 with grpcio and protobuf (requirements-condell.txt) and ALANA_IMAGE.
set -euo pipefail

image="${ALANA_IMAGE:?set ALANA_IMAGE to the image built from this revision}"
repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
name="alana-condell-promotion-$$"
token_dir=$(mktemp -d)
trap 'docker rm -f "${name}" >/dev/null 2>&1 || true; rm -rf "${token_dir}"' EXIT
printf 'test-token\n' >"${token_dir}/alana"
printf 'test-token\n' >"${token_dir}/croccante"

docker run -d --name "${name}" -p 127.0.0.1:50051:50051 \
    -e CROCCANTE_CONTROL_URL=http://croccante.test:8081 \
    -e ALANA_CONTROL_TOKEN_FILE=/run/secrets/alana-control-token \
    -e CROCCANTE_CONTROL_TOKEN_FILE=/run/secrets/croccante-control-token \
    -e STALL_TIMEOUT=30 -e RESTART_BACKOFF=5 -e MAX_BACKOFF=60 -e HEALTHY_RESET_SECONDS=60 \
    -e PIPELINE_READY_TIMEOUT=90 -e CONTROL_RETRY_SECONDS=5 -e ALLOW_SOFTWARE_FALLBACK=0 \
    -v "${token_dir}/alana:/run/secrets/alana-control-token:ro" \
    -v "${token_dir}/croccante:/run/secrets/croccante-control-token:ro" \
    "${image}" >/dev/null

# The render role answers Capabilities with no token; the lifecycle routes are not mounted (no PROGRAM_ID).
python3 - "${repo_root}" <<'PY'
import sys
import time

import grpc

sys.path.insert(0, sys.argv[1] + "/proto_gen")
from condell.v1 import control_pb2, control_pb2_grpc  # noqa: E402

stub = control_pb2_grpc.StreamControlStub(grpc.insecure_channel("127.0.0.1:50051"))
deadline = time.time() + 90
while True:
    try:
        caps = stub.Capabilities(control_pb2.CapabilitiesRequest(), timeout=5)
        break
    except grpc.RpcError:
        if time.time() > deadline:
            raise
        time.sleep(1)
assert list(caps.roles) == [control_pb2.RENDER], caps
assert caps.max_streams == 1, caps
print("[promotion] idle render role serving", caps.contract)
PY

# With no PROGRAM_ID the lifecycle adapter answers 404 (#45-4).
status=$(docker exec "${name}" python3 -c \
    'import urllib.request,urllib.error
try:
    urllib.request.urlopen("http://127.0.0.1:8080/v1/programs/x/lifecycle")
    print(200)
except urllib.error.HTTPError as error:
    print(error.code)')
[ "${status}" = 404 ] || { echo "lifecycle route answered ${status}, expected 404" >&2; exit 1; }
echo "[promotion] container idles with no order and the lifecycle adapter is off"
