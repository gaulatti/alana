"""Promotion check (never run by CI): render through gRPC StreamControl and probe the output.

Covers #45-1 (ffprobe of the ordered profile) and #45-2 (render -> Croccante and
Copacabana stand-ins, one failing target leaving the others running, no key in
status or logs). Needs a running Alana container with TLS on its gRPC listener,
an Authorizer that knows CONDELL_TOKEN, ffprobe, and RTMP stand-in sinks.

    CONDELL_ADDR=host:50051 CONDELL_CA=ca.pem CONDELL_TOKEN=... PAGE_URL=http://page/ \
    SINK_URLS=rtmp://croccante-standin/live,rtmp://copacabana-standin/live \
    SINK_KEYS=<PAT narrowed to condell:stream:publish>,<PAT ...> \
    BROKEN_URL=rtmp://127.0.0.1:9/live CONTAINER_LOGS=/path/to/docker.log \
    python3 test/integration/condell_render_live.py

The file name keeps unittest discovery (test_*.py) away from it.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import grpc

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from condell_proto import control_pb2, control_pb2_grpc  # noqa: E402

WIDTH, HEIGHT, FPS = 1280, 720, 25
env = os.environ
channel = grpc.secure_channel(env["CONDELL_ADDR"], grpc.ssl_channel_credentials(Path(env["CONDELL_CA"]).read_bytes()))
stub = control_pb2_grpc.StreamControlStub(channel)
metadata = (("authorization", f"Bearer {env['CONDELL_TOKEN']}"),)
urls, keys = env["SINK_URLS"].split(","), env["SINK_KEYS"].split(",")

order = control_pb2.Order(stream_id="promotion", role=control_pb2.RENDER, generation=int(time.time()), lease_seconds=120)
order.render.web.url = env["PAGE_URL"]
order.render.width, order.render.height, order.render.fps = WIDTH, HEIGHT, FPS
order.render.video_kbps, order.render.audio_kbps = 3000, 96
for index, (url, key) in enumerate(zip(urls, keys)):
    order.outputs.add(id=f"standin-{index}", url=url, key=key)
order.outputs.add(id="broken", url=env["BROKEN_URL"], key="broken-target-key")
stub.Apply(control_pb2.ApplyRequest(order=order), metadata=metadata)
time.sleep(30)

for url, key in zip(urls, keys):
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,r_frame_rate", "-of", "json", f"{url}/{key}"],
                           capture_output=True, text=True, check=True)
    stream = json.loads(probe.stdout)["streams"][0]
    assert (stream["width"], stream["height"], stream["r_frame_rate"]) == (WIDTH, HEIGHT, f"{FPS}/1"), stream

status = stub.Get(control_pb2.GetRequest(stream_id="promotion"), metadata=metadata)
by_id = {o.id: o for o in status.outputs}
assert by_id["broken"].state == control_pb2.FAILED and by_id["broken"].last_error.startswith("exited code="), by_id["broken"]
assert all(by_id[f"standin-{i}"].state == control_pb2.LIVE for i in range(len(urls))), status
wire = status.SerializeToString()
logs = Path(env["CONTAINER_LOGS"]).read_text(errors="replace")
for key in keys + ["broken-target-key"]:
    assert key.encode() not in wire and key not in logs, "a target key leaked"
stub.Stop(control_pb2.StopRequest(stream_id="promotion", generation=order.generation), metadata=metadata)
print("condell render promotion check passed")
