#!/bin/bash
# Promotion check only (leonardo:docs/ci-cd-standard.md): no workflow runs this, and it needs Docker.
# Builds the image, starts it with no order and none of PROGRAM_ID, CHANNEL_BROWSER_URL, RTMP_OUTPUTS or
# YOUTUBE_*, and asks the StreamControl service inside the container for its capabilities over gRPC.
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
image="${CONDELL_PROMOTION_IMAGE:-alana:condell-promotion}"
name="condell-promotion-$$"
tokens=$(mktemp -d)
trap 'docker rm -f "${name}" >/dev/null 2>&1 || true; rm -rf "${tokens}"' EXIT

printf 'promotion-token\n' >"${tokens}/alana"
printf 'promotion-token\n' >"${tokens}/croccante"

docker build --quiet -t "${image}" "${repo_root}" >/dev/null

docker run -d --name "${name}" \
    -e CROCCANTE_CONTROL_URL=http://croccante.test:8081 \
    -e ALANA_CONTROL_TOKEN_FILE=/run/secrets/alana \
    -e CROCCANTE_CONTROL_TOKEN_FILE=/run/secrets/croccante \
    -v "${tokens}:/run/secrets:ro" \
    "${image}" >/dev/null

for _ in $(seq 1 60); do
    if docker exec "${name}" python3 -c 'import socket,sys; socket.create_connection(("127.0.0.1", 50051), 1).close()' 2>/dev/null; then
        break
    fi
    sleep 1
done

docker exec "${name}" python3 -c '
import sys
sys.path.insert(0, "/usr/local/bin/proto_gen")
import grpc
from condell.v1 import control_pb2, control_pb2_grpc
stub = control_pb2_grpc.StreamControlStub(grpc.insecure_channel("127.0.0.1:50051"))
reply = stub.Capabilities(control_pb2.CapabilitiesRequest(), timeout=10)
assert list(reply.roles) == [control_pb2.RENDER], reply
assert reply.max_streams == 1, reply
print("[condell-promotion] capabilities ok")
'
echo "[condell-promotion] idle container with no order: ok"
