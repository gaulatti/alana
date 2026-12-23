#!/bin/bash
# Promotion check (never run by CI or a deploy workflow; leonardo:docs/ci-cd-standard.md):
# build the image, start it with none of PROGRAM_ID, CHANNEL_BROWSER_URL, RTMP_OUTPUTS or
# YOUTUBE_*, check it idles serving condell Capabilities over gRPC with the lifecycle routes
# answering 404, then run the in-process anti-seizure cases inside the built image.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
image="${ALANA_IMAGE:-alana:condell-promotion}"
name="alana-condell-promotion-$$"
secrets="$(mktemp -d)"
trap 'docker rm -f "${name}" >/dev/null 2>&1 || true; rm -rf "${secrets}"' EXIT
printf 'alana-token' >"${secrets}/alana"
printf 'croccante-token' >"${secrets}/croccante"

docker build -t "${image}" "${root}"
docker run -d --name "${name}" \
    -e CROCCANTE_CONTROL_URL=http://croccante.invalid:8081 \
    -e ALANA_CONTROL_TOKEN_FILE=/run/secrets/alana -e CROCCANTE_CONTROL_TOKEN_FILE=/run/secrets/croccante \
    -e STALL_TIMEOUT=30 -e RESTART_BACKOFF=5 -e MAX_BACKOFF=60 -e HEALTHY_RESET_SECONDS=60 \
    -e PIPELINE_READY_TIMEOUT=90 -e CONTROL_RETRY_SECONDS=5 \
    -v "${secrets}:/run/secrets:ro" -v "${root}/test:/opt/alana/test:ro" "${image}"

for _ in $(seq 1 30); do
    if docker exec "${name}" python3 -c '
import sys; sys.path.insert(0, "/usr/local/bin")
import grpc
from condell_proto import control_pb2, control_pb2_grpc
stub = control_pb2_grpc.StreamControlStub(grpc.insecure_channel("127.0.0.1:50051"))
caps = stub.Capabilities(control_pb2.CapabilitiesRequest(), timeout=2)
assert caps.contract == "condell/v1" and list(caps.roles) == [control_pb2.RENDER] and caps.max_streams == 1
' 2>/dev/null; then
        break
    fi
    sleep 2
done
docker exec "${name}" python3 -c '
import sys; sys.path.insert(0, "/usr/local/bin")
import grpc
from condell_proto import control_pb2, control_pb2_grpc
stub = control_pb2_grpc.StreamControlStub(grpc.insecure_channel("127.0.0.1:50051"))
print(stub.Capabilities(control_pb2.CapabilitiesRequest(), timeout=2))
'
# Idle: no browser or encoder runs without an order.
if docker exec "${name}" test -s /tmp/channel-browser.pid; then
    echo "the runtime started a browser without an order" >&2
    exit 1
fi
status=$(docker exec "${name}" python3 -c '
import urllib.request, urllib.error
request = urllib.request.Request("http://127.0.0.1:8080/v1/programs/any/lifecycle", headers={"Authorization": "Bearer alana-token"})
try:
    urllib.request.urlopen(request)
    print(200)
except urllib.error.HTTPError as error:
    print(error.code)
')
[ "${status}" = 404 ] || { echo "lifecycle route answered ${status} without PROGRAM_ID" >&2; exit 1; }

# The anti-seizure cases, against the servicer as installed in the image.
docker exec -w /opt/alana/test "${name}" env PYTHONPATH=/usr/local/bin \
    python3 -m unittest -v test_condell_conformance test_condell_grpc
echo "condell container promotion check passed"
