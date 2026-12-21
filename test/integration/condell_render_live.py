"""Promotion check (never run by CI): render a static page and verify the profile.

Needs ffmpeg/ffprobe, a running container and an RTMP sink. Set CONDELL_URL,
CONDELL_TOKEN and SINK_URL; the file name keeps unittest discovery away from it.
"""
import json
import os
import subprocess
import urllib.request

url, token, sink = os.environ["CONDELL_URL"], os.environ["CONDELL_TOKEN"], os.environ["SINK_URL"]
order = {"generation": 1, "leaseSeconds": 60,
         "render": {"source": {"kind": "web", "url": os.environ["PAGE_URL"]}, "width": 1280, "height": 720,
                    "fps": 25, "videoKbps": 3000, "audioKbps": 96},
         "outputs": [{"id": "sink", "url": sink, "key": "live"}]}
request = urllib.request.Request(f"{url}/condell/v1/streams/promotion", method="PUT",
                                 data=json.dumps(order).encode(),
                                 headers={"Authorization": f"Bearer {token}"})
urllib.request.urlopen(request).read()
probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,r_frame_rate", "-of", "json", f"{sink}/live"],
                       capture_output=True, text=True, check=True)
stream = json.loads(probe.stdout)["streams"][0]
assert (stream["width"], stream["height"], stream["r_frame_rate"]) == (1280, 720, "25/1"), stream
