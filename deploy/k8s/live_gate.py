"""Deploy gate (alana#46-2): is the running Alana on air?

deploy.yml runs this inside the live Alana container (kubectl exec, script on stdin)
before it replaces the pod. It asks the pod's own control API on loopback, with the
pod's own PROGRAM_ID and bearer token, so the token never leaves the pod.

It prints exactly one line and always exits 0:
- ``idle``: the lifecycle is stopped and no tape runs; replacing the pod is safe;
- ``live:lifecycle``, ``live:tape`` or ``live:render``: a session is on air; the deploy defers
  (without PROGRAM_ID, the render role: startup.sh runs only while a render order is on air);
- ``unknown:<reason>``: the answer could not be read; the deploy refuses.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, Mapping
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def _get(opener: Callable, port: str, token: str, path: str) -> object:
    request = Request(f"http://127.0.0.1:{port}{path}", headers={"Authorization": f"Bearer {token}"})
    with opener(request, timeout=5) as response:
        return json.load(response)


def render_verdict(proc: Path = Path("/proc")) -> str:
    """Render role (no PROGRAM_ID, alana#45): one startup.sh per render slot runs while its order is on air.

    With ALANA_MAX_STREAMS > 1 several run at once; any one of them makes the pod live.
    """
    try:
        entries = [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return "unknown:no-proc"
    for entry in entries:
        try:
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if b"startup.sh" in command:
            return "live:render"
    return "idle"


def verdict(environ: Mapping[str, str], opener: Callable = urlopen, proc: Path = Path("/proc")) -> str:
    program = environ.get("PROGRAM_ID", "").strip()
    if not program:
        return render_verdict(proc)
    try:
        token = Path(environ.get("ALANA_CONTROL_TOKEN_FILE", "/run/secrets/alana-control-token")).read_text().strip()
    except OSError:
        return "unknown:no-token"
    if not token:
        return "unknown:no-token"
    port = environ.get("ALANA_CONTROL_PORT", "") or "8080"
    base = f"/v1/programs/{quote(program, safe='')}"
    try:
        lifecycle = _get(opener, port, token, f"{base}/lifecycle")
        tape = _get(opener, port, token, f"{base}/tape")
    except (URLError, OSError, ValueError):
        # URLError covers HTTPError (401, 404, 5xx); ValueError covers a body that is not JSON.
        return "unknown:control-api"
    if not isinstance(lifecycle, dict) or not isinstance(tape, dict) or not isinstance(tape.get("tape"), dict):
        return "unknown:unexpected-answer"
    if lifecycle.get("requestedState") != "stopped" or lifecycle.get("actualState") != "stopped":
        return "live:lifecycle"
    if tape["tape"].get("active") is not False:
        return "live:tape"
    return "idle"


def main(environ: Mapping[str, str] = os.environ, opener: Callable = urlopen) -> int:
    sys.stdout.write(verdict(environ, opener) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
