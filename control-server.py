#!/usr/bin/env python3
"""Authenticated lifecycle authority for one Alana program runtime."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen

import audio_chain
import condell_auth
import condell_render
from alana_metrics import Metrics
from recording import RecordingController


PROGRAM_ID = os.environ.get("PROGRAM_ID", "")
STATE_DIR = Path(os.environ.get("ALANA_STATE_DIR", "/var/lib/alana"))
CONTROL_TOKEN_FILE = Path(
    os.environ.get("ALANA_CONTROL_TOKEN_FILE", "/run/secrets/alana-control-token")
)
CONTROL_BIND = os.environ.get("ALANA_CONTROL_BIND", "0.0.0.0")
CONTROL_PORT = int(os.environ.get("ALANA_CONTROL_PORT", "8080"))
PIPELINE_READY_TIMEOUT = int(os.environ.get("PIPELINE_READY_TIMEOUT", "90"))
CONTROL_RETRY_SECONDS = int(os.environ.get("CONTROL_RETRY_SECONDS", "5"))
PROGRAM_PATH = f"/v1/programs/{quote(PROGRAM_ID, safe='')}/lifecycle"
FILLER_PATH = f"/v1/programs/{quote(PROGRAM_ID, safe='')}/fillers/"
DESTINATION_PATH = f"/v1/programs/{quote(PROGRAM_ID, safe='')}/destinations/"
RECORDING_PATH = f"/v1/programs/{quote(PROGRAM_ID, safe='')}/recording"
RECORDING_FILE_PATH = f"{RECORDING_PATH}/file"
TAPE_PATH = f"/v1/programs/{quote(PROGRAM_ID, safe='')}/tape"
METRICS_PATH = "/metrics"
METRICS = Metrics()
FILLER_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
DESTINATION_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DESTINATION_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
DESTINATION_SECRET_ID = re.compile(r"^[A-Za-z0-9/_+=,.@:-]{1,512}$")
MAX_DESTINATIONS = 20
FILLER_FAILURE_REASONS = frozenset(
    {
        "checksum-mismatch",
        "download-failed",
        "download-too-large",
        "invalid-download",
        "invalid-profile",
        "invalid-source",
        "invalid-version",
        "missing-video",
        "probe-failed",
        "profile-mismatch",
        "transcode-failed",
        "version-conflict",
    }
)


UNRECOGNIZED_LOG_KEYS = 8
UNRECOGNIZED_LOG_KEY_LENGTH = 40
FILLER_STATUSES = frozenset({"failed", "unprepared", "preparing"})

# The effective live profile (pinned contract on gaulatti/alcantara#126).
LIVE_PROFILE_PATH = f"/v1/programs/{quote(PROGRAM_ID, safe='')}/live-profile"
LIVE_PROFILE_CONTRACT_VERSION = 1
# startup.sh's own defaults for the settings its RTMP encoder reads; an empty
# value means the default there too (``${NAME:-default}``).
STARTUP_DEFAULTS = {
    "RESOLUTION": "1920x1080",
    "FPS": "30",
    "VIDEO_BITRATE": "6000k",
    "GOP_SIZE": "60",
    "AUDIO_BITRATE": "128k",
    "VIDEO_ENCODER": "libx264",
}
# Only the software encoder is qualified: its arguments fix the GOP exactly
# (-sc_threshold 0). The GPU encoders need a hardware qualification first.
QUALIFIED_ENCODERS = frozenset({"libx264"})
# startup.sh always encodes stereo AAC (-ac 2).
LIVE_AUDIO_CHANNELS = 2
# Alana has no renderer setting for the filler loop; this is Croccante's own default.
FILLER_LOOP_SECONDS = 10
LIVE_BITRATE = re.compile(r"^[1-9][0-9]{0,6}k$")
LIVE_INTEGER = re.compile(r"^[1-9][0-9]{0,5}$")
LIVE_RESOLUTION = re.compile(r"^([1-9][0-9]{0,5})x([1-9][0-9]{0,5})$")
# The nine keys Alana accepts and acknowledges for a filler profile.
LIVE_PROFILE_KEYS = frozenset(
    {"width", "height", "fps", "videoBitrate", "audioRate", "audioChannels", "audioBitrate", "gop", "loopSeconds"}
)


def profile_checksum(profile: dict[str, object]) -> str:
    """SHA-256 of the canonical JSON: sorted keys, no whitespace."""
    return hashlib.sha256(
        json.dumps(profile, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def effective_live_profile(
    environ: Mapping[str, str] = os.environ,
) -> dict[str, object] | None:
    """The RTMP output profile startup.sh builds from these same settings.

    None when the configuration is not a qualified one: a GPU or unknown
    encoder, a non-integer frame rate, or a value the contract cannot carry
    exactly. Alana never publishes a profile it cannot vouch for."""

    def setting(name: str) -> str:
        return environ.get(name, "") or STARTUP_DEFAULTS[name]

    gpu = environ.get("GPU_TYPE", "")
    encoder = (
        "h264_nvenc" if gpu == "NVIDIA" else "h264_vaapi" if gpu == "INTEL" else setting("VIDEO_ENCODER")
    )
    resolution = LIVE_RESOLUTION.fullmatch(setting("RESOLUTION"))
    try:
        processed = audio_chain.enabled(environ)
    except ValueError:
        return None
    if (
        encoder not in QUALIFIED_ENCODERS
        or resolution is None
        or not LIVE_INTEGER.fullmatch(setting("FPS"))
        or not LIVE_INTEGER.fullmatch(setting("GOP_SIZE"))
        or not LIVE_BITRATE.fullmatch(setting("VIDEO_BITRATE"))
        or not LIVE_BITRATE.fullmatch(setting("AUDIO_BITRATE"))
    ):
        return None
    return {
        "width": int(resolution.group(1)),
        "height": int(resolution.group(2)),
        "fps": int(setting("FPS")),
        "videoBitrate": setting("VIDEO_BITRATE"),
        # startup.sh's audio_input_args: the chain resamples to 48 kHz; off keeps 44.1 kHz.
        "audioRate": audio_chain.SAMPLE_RATE if processed else 44100,
        "audioChannels": LIVE_AUDIO_CHANNELS,
        "audioBitrate": setting("AUDIO_BITRATE"),
        "gop": int(setting("GOP_SIZE")),
        "loopSeconds": FILLER_LOOP_SECONDS,
    }


def configured_live_profile(
    environ: Mapping[str, str] = os.environ,
) -> dict[str, object]:
    """The live-profile document.

    With an unqualified configuration, ``profile`` is None: nothing is
    published and no filler can become ready."""
    profile = effective_live_profile(environ)
    return {
        "profile": profile,
        "checksum": profile_checksum(profile) if profile is not None else None,
    }


def note_unrecognized(boundary: str, kind: str, names: Iterable[object] = ()) -> None:
    """Count and log input Alana ignores: key names only, never values."""
    METRICS.observe_unrecognized(boundary, kind)
    shown = sorted(
        re.sub(r"[^A-Za-z0-9._-]", "?", str(name))[:UNRECOGNIZED_LOG_KEY_LENGTH]
        for name in names
    )
    more = len(shown) - UNRECOGNIZED_LOG_KEYS
    keys = ",".join(shown[:UNRECOGNIZED_LOG_KEYS]) + (f",+{more}" if more > 0 else "")
    print(
        f"[control] ignored unrecognized input boundary={boundary} kind={kind}"
        + (f" keys={keys}" if keys else ""),
        flush=True,
    )


def ignore_unknown_keys(
    payload: dict[object, object], known: set[str], boundary: str
) -> None:
    unknown = [key for key in payload if key not in known]
    if unknown:
        note_unrecognized(boundary, "unknown_field", unknown)


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError):
        return ""


def atomic_json(path: Path, payload: dict[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def parse_destination_selection(
    payload: object,
    *,
    expected_version: str | None = None,
    boundary: str = "destinations_start",
) -> dict[str, object]:
    """Validate the transport-only Croccante selection without resolving it.

    Required fields must be present and valid; fields Alana does not recognize
    are ignored, counted, and never forwarded."""
    if not isinstance(payload, dict) or not {"version", "destinations"} <= set(payload):
        raise ValueError("invalid destination selection")
    version = payload.get("version")
    destinations = payload.get("destinations")
    if not isinstance(version, str) or not DESTINATION_VERSION.fullmatch(version):
        raise ValueError("invalid destination version")
    if expected_version is not None and version != expected_version:
        raise ValueError("destination version mismatch")
    if not isinstance(destinations, list) or not 1 <= len(destinations) <= MAX_DESTINATIONS:
        raise ValueError("invalid destination count")

    item_keys = {"id", "secretId", "versionId"}
    if not all(isinstance(item, dict) and item_keys <= set(item) for item in destinations):
        raise ValueError("invalid destination reference")
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in destinations:
        destination_id = item.get("id")
        secret_id = item.get("secretId")
        version_id = item.get("versionId")
        if (
            not isinstance(destination_id, str)
            or not DESTINATION_IDENTIFIER.fullmatch(destination_id)
            or destination_id in seen
        ):
            raise ValueError("invalid or duplicate destination id")
        if not isinstance(secret_id, str) or not DESTINATION_SECRET_ID.fullmatch(secret_id):
            raise ValueError("invalid destination secret reference")
        if not isinstance(version_id, str) or not DESTINATION_VERSION.fullmatch(version_id):
            raise ValueError("invalid destination secret version")
        seen.add(destination_id)
        normalized.append(
            {"id": destination_id, "secretId": secret_id, "versionId": version_id}
        )
    ignore_unknown_keys(payload, {"version", "destinations"}, boundary)
    unknown_item_keys = {key for item in destinations for key in item if key not in item_keys}
    if unknown_item_keys:
        note_unrecognized(boundary, "unknown_field", unknown_item_keys)
    return {"version": version, "destinations": normalized}


def destination_metadata(selection: dict[str, object]) -> dict[str, object]:
    canonical = json.dumps(selection, separators=(",", ":"), sort_keys=True).encode()
    destinations = selection["destinations"]
    assert isinstance(destinations, list)
    return {
        "version": selection["version"],
        "selectionHash": hashlib.sha256(canonical).hexdigest(),
        "count": len(destinations),
        "destinationIds": [item["id"] for item in destinations if isinstance(item, dict)],
    }


def pid_alive(path: Path) -> bool:
    try:
        os.kill(int(read_text(path)), 0)
        return True
    except (ValueError, ProcessLookupError, PermissionError, OSError):
        return False


def interrupt_for_shutdown(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


class StateStore:
    def __init__(self, root: Path = STATE_DIR):
        self.root = root
        self.state_file = root / "lifecycle.json"
        self.command_dir = root / "commands"
        self.destination_command_dir = root / "destination-commands"
        self.root.mkdir(parents=True, exist_ok=True)
        self.command_dir.mkdir(exist_ok=True)
        self.destination_command_dir.mkdir(exist_ok=True)

    def initial(self) -> dict[str, object]:
        stamp = now()
        return {
            "programId": PROGRAM_ID,
            "requestedState": "stopped",
            "actualState": "stopped",
            "transition": None,
            "readiness": False,
            "activeProgram": None,
            "lastSequence": 0,
            "lastCommand": None,
            "croccanteAcknowledgement": None,
            "pendingCroccante": None,
            "activeFiller": None,
            "pendingFiller": None,
            "activeDestinations": None,
            "pendingDestinations": None,
            "timestamps": {
                "requestedAt": stamp,
                "transitionStartedAt": None,
                "runningAt": None,
                "stoppedAt": stamp,
                "updatedAt": stamp,
            },
        }

    def load(self) -> dict[str, object]:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            state = self.initial()
            self.save(state)
            return state

    def save(self, state: dict[str, object]) -> None:
        timestamps = dict(state.get("timestamps") or {})
        timestamps["updatedAt"] = now()
        state["timestamps"] = timestamps
        atomic_json(self.state_file, state)

    @staticmethod
    def command_digest(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def command_path(self, key: str) -> Path:
        return self.command_dir / f"{self.command_digest(key)}.json"

    def prior_command(self, key: str) -> dict[str, object] | None:
        try:
            return json.loads(self.command_path(key).read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None

    def record_command(self, key: str, record: dict[str, object]) -> None:
        atomic_json(self.command_path(key), record)

    def destination_command_path(self, key: str) -> Path:
        return self.destination_command_dir / f"{self.command_digest(key)}.json"

    def prior_destination_command(self, key: str) -> dict[str, object] | None:
        try:
            return json.loads(self.destination_command_path(key).read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None

    def record_destination_command(self, key: str, record: dict[str, object]) -> None:
        atomic_json(self.destination_command_path(key), record)


class SubprocessPipeline:
    def __init__(self):
        self.process: subprocess.Popen[bytes] | None = None
        outputs = os.environ.get("RTMP_OUTPUTS", "")
        self.expected_rtmp = len([value for value in re.split(r"[,\s]+", outputs) if value]) or 1
        self.livekit_required = os.environ.get("LIVEKIT_ENABLED", "0") == "1"
        self.tape = False

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self, tape: bool = False) -> None:
        if self.running():
            return
        self.tape = tape
        self.process = subprocess.Popen(
            ["/usr/local/bin/startup.sh"],
            start_new_session=True,
            env={**os.environ, "TAPE_MODE": "1"} if tape else None,
        )

    @staticmethod
    def _progress_file(path: Path) -> bool:
        progress = read_text(path)
        return any(
            line.startswith("frame=") and line.split("=", 1)[1].strip() not in ("", "0")
            for line in progress.splitlines()
        )

    @classmethod
    def _progressing(cls, index: int) -> bool:
        return cls._progress_file(Path(f"/tmp/rtmp-progress-{index}.txt"))

    def ready(self) -> bool:
        if not self.running() or not pid_alive(Path("/tmp/channel-browser.pid")):
            return False
        if self.tape:
            # A private tape has no publishers: the composed display is the output.
            return True
        for index in range(1, self.expected_rtmp + 1):
            if not pid_alive(Path(f"/tmp/rtmp-{index}.pid")) or not self._progressing(index):
                return False
        if self.livekit_required:
            if not pid_alive(Path("/tmp/livekit.pid")) or not self._progress_file(
                Path("/tmp/livekit-progress.txt")
            ):
                return False
        return True

    def status(self) -> dict[str, object]:
        return {
            "pipelineProcessHealthy": self.running(),
            "browserHealthy": pid_alive(Path("/tmp/channel-browser.pid")),
            "rtmpHealth": [
                {
                    "index": index,
                    "processHealthy": pid_alive(Path(f"/tmp/rtmp-{index}.pid")),
                    "progressing": self._progressing(index),
                }
                for index in range(1, self.expected_rtmp + 1)
            ],
            "livekitEnabled": self.livekit_required,
            "livekitHealthy": (
                pid_alive(Path("/tmp/livekit.pid"))
                and self._progress_file(Path("/tmp/livekit-progress.txt"))
                if self.livekit_required
                else None
            ),
        }

    def stop(self) -> None:
        self.tape = False
        if not self.running() or self.process is None:
            self.process = None
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=15)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait(timeout=5)
        finally:
            self.process = None


class CroccanteClient:
    def __init__(self):
        self.base_url = os.environ["CROCCANTE_CONTROL_URL"].rstrip("/")
        self.token_file = Path(
            os.environ.get(
                "CROCCANTE_CONTROL_TOKEN_FILE",
                "/run/secrets/croccante-control-token",
            )
        )

    def _token(self, operation: str, started: float) -> tuple[str, dict[str, object] | None]:
        token = read_text(self.token_file)
        if token:
            return token, None
        METRICS.observe_dependency(operation, "token_unavailable", time.monotonic() - started)
        return "", {"accepted": False, "error": "control-token-unavailable"}

    @staticmethod
    def _failure(exc: HTTPError, operation: str, started: float) -> dict[str, object]:
        reason = ""
        try:
            payload = json.loads(exc.read())
            candidate = payload.get("reason") if isinstance(payload, dict) else None
            if candidate in FILLER_FAILURE_REASONS:
                reason = str(candidate)
        except (json.JSONDecodeError, OSError):
            pass
        METRICS.observe_dependency(operation, "http_error", time.monotonic() - started)
        return {
            "accepted": False,
            "error": f"http-{exc.code}",
            **({"reason": reason} if reason else {}),
        }

    def command(
        self,
        action: str,
        key: str,
        sequence: int,
        filler_version: str | None = None,
        destination_selection: dict[str, object] | None = None,
    ) -> dict[str, object]:
        started = time.monotonic()

        def finish(payload: dict[str, object], result: str) -> dict[str, object]:
            METRICS.observe_dependency(action, result, time.monotonic() - started)
            return payload

        token, failure = self._token(action, started)
        if failure:
            return failure
        url = (
            f"{self.base_url}/v1/programs/{quote(PROGRAM_ID, safe='')}/session/{action}"
        )
        request_body = (
            json.dumps(destination_selection, separators=(",", ":"), sort_keys=True).encode()
            if action == "start" and destination_selection is not None
            else b""
        )
        request = Request(
            url,
            method="POST",
            data=request_body,
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": key,
                "X-Command-Sequence": str(sequence),
                **({"X-Filler-Version": filler_version} if action == "start" and filler_version else {}),
                **({"Content-Type": "application/json"} if request_body else {}),
            },
        )
        try:
            with urlopen(request, timeout=5) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            return finish({"accepted": False, "error": f"http-{exc.code}"}, "http_error")
        except json.JSONDecodeError:
            return finish({"accepted": False, "error": "unavailable-or-invalid-response"}, "invalid_response")
        except (URLError, TimeoutError, OSError):
            return finish({"accepted": False, "error": "unavailable-or-invalid-response"}, "unavailable")

        expected = "started" if action == "start" else "stopped"
        filler = payload.get("filler") if isinstance(payload.get("filler"), dict) else None
        filler_matches = action != "start" or bool(
            filler_version
            and filler
            and filler.get("version") == filler_version
            and filler.get("ready") is True
        )
        expected_destinations = (
            destination_metadata(destination_selection)
            if action == "start" and destination_selection is not None
            else None
        )
        configuration = payload.get("destinationConfiguration")
        destination_states = payload.get("destinations")
        safe_destinations: list[dict[str, object]] = []
        if isinstance(destination_states, list):
            for item in destination_states[:MAX_DESTINATIONS]:
                if not isinstance(item, dict):
                    continue
                destination_id = item.get("id")
                if not isinstance(destination_id, str) or not DESTINATION_IDENTIFIER.fullmatch(destination_id):
                    continue
                safe_destinations.append(
                    {
                        "id": destination_id,
                        "mode": item.get("mode")
                        if item.get("mode") in {"idle", "waiting-for-publisher", "relaying", "filler", "backoff", "stopping", "failed"}
                        else "unknown",
                        "supervisorHealthy": item.get("supervisorHealthy") is True,
                        "publisherProcessHealthy": item.get("publisherProcessHealthy") is True,
                    }
                )
        destinations_match = action != "start" or bool(
            expected_destinations
            and isinstance(configuration, dict)
            and configuration.get("version") == expected_destinations["version"]
            and configuration.get("selectionHash") == expected_destinations["selectionHash"]
            and configuration.get("count") == expected_destinations["count"]
            and isinstance(destination_states, list)
            and len(destination_states) == expected_destinations["count"]
            and [item["id"] for item in safe_destinations]
            == expected_destinations["destinationIds"]
        )
        accepted = (
            payload.get("requestedState") == expected
            and (action != "start" or payload.get("actualState") == "started")
            and filler_matches
            and destinations_match
        )
        return finish({
            "accepted": accepted,
            "requestedState": payload.get("requestedState"),
            "actualState": payload.get("actualState"),
            "sessionId": payload.get("sessionId"),
            **({"fillerVersion": filler_version} if accepted and action == "start" else {}),
            **(
                {
                    "destinationConfiguration": expected_destinations,
                    "destinations": safe_destinations,
                }
                if accepted and expected_destinations
                else {}
            ),
            **({} if accepted else {"error": "unexpected-state"}),
        }, "success" if accepted else "unexpected_state")

    def reload_destinations(
        self,
        version: str,
        key: str,
        selection: dict[str, object],
    ) -> tuple[int, dict[str, object]]:
        started = time.monotonic()
        token, failure = self._token("destination_reload", started)
        if failure:
            return 503, failure
        request_payload = {"commandId": key, **selection}
        request = Request(
            f"{self.base_url}/v1/programs/{quote(PROGRAM_ID, safe='')}/destinations/{quote(version, safe='')}",
            method="PUT",
            data=json.dumps(request_payload, separators=(",", ":"), sort_keys=True).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Idempotency-Key": key,
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            METRICS.observe_dependency("destination_reload", "http_error", time.monotonic() - started)
            return exc.code, {"accepted": False, "error": f"http-{exc.code}"}
        except json.JSONDecodeError:
            METRICS.observe_dependency("destination_reload", "invalid_response", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        except (URLError, TimeoutError, OSError):
            METRICS.observe_dependency("destination_reload", "unavailable", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        expected = destination_metadata(selection)
        accepted = bool(
            isinstance(payload, dict)
            and payload.get("version") == expected["version"]
            and payload.get("selectionHash") == expected["selectionHash"]
            and payload.get("destinationCount") == expected["count"]
            and payload.get("result") == "validated"
        )
        METRICS.observe_dependency(
            "destination_reload",
            "success" if accepted else "unexpected_state",
            time.monotonic() - started,
        )
        return (200 if accepted else 502), {
            "accepted": accepted,
            **expected,
            "result": "validated" if accepted else "unexpected-state",
        }

    def status(self) -> tuple[int, dict[str, object]]:
        started = time.monotonic()
        token, failure = self._token("status", started)
        if failure:
            return 503, failure
        request = Request(
            f"{self.base_url}/v1/programs/{quote(PROGRAM_ID, safe='')}/session",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urlopen(request, timeout=5) as response:
                payload = json.loads(response.read())
        except HTTPError as exc:
            METRICS.observe_dependency("status", "http_error", time.monotonic() - started)
            return exc.code, {"accepted": False, "error": f"http-{exc.code}"}
        except json.JSONDecodeError:
            METRICS.observe_dependency("status", "invalid_response", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        except (URLError, TimeoutError, OSError):
            METRICS.observe_dependency("status", "unavailable", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        configuration = payload.get("destinationConfiguration")
        safe_configuration = None
        if (
            isinstance(configuration, dict)
            and isinstance(configuration.get("version"), str)
            and DESTINATION_VERSION.fullmatch(configuration["version"])
            and isinstance(configuration.get("selectionHash"), str)
            and re.fullmatch(r"[0-9a-f]{64}", configuration["selectionHash"])
            and isinstance(configuration.get("count"), int)
            and 1 <= configuration["count"] <= MAX_DESTINATIONS
        ):
            safe_configuration = {
                "version": configuration["version"],
                "selectionHash": configuration["selectionHash"],
                "count": configuration["count"],
            }
        safe = {
            "requestedState": payload.get("requestedState"),
            "actualState": payload.get("actualState"),
            "destinationConfiguration": safe_configuration,
        }
        METRICS.observe_dependency("status", "success", time.monotonic() - started)
        return 200, safe

    def prepare(
        self,
        version: str,
        key: str,
        payload: dict[str, object],
    ) -> tuple[int, dict[str, object]]:
        started = time.monotonic()
        token, failure = self._token("prepare", started)
        if failure:
            return 503, failure
        request = Request(
            f"{self.base_url}/v1/programs/{quote(PROGRAM_ID, safe='')}/fillers/{quote(version, safe='')}",
            method="PUT",
            data=json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Idempotency-Key": key,
            },
        )
        try:
            with urlopen(request, timeout=120) as response:
                result = json.loads(response.read())
        except HTTPError as exc:
            failure = self._failure(exc, "prepare", started)
            return exc.code, {
                "version": version,
                "status": "failed",
                "ready": False,
                **failure,
            }
        except json.JSONDecodeError:
            METRICS.observe_dependency("prepare", "invalid_response", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        except (URLError, TimeoutError, OSError):
            METRICS.observe_dependency("prepare", "unavailable", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        public = self._public_filler(result, version)
        ready = isinstance(result, dict) and result.get("version") == version and public.get("ready") is True
        METRICS.observe_dependency(
            "prepare",
            "success" if ready else "unexpected_state",
            time.monotonic() - started,
        )
        return (200 if ready else 502), public

    def filler_status(self, version: str) -> tuple[int, dict[str, object]]:
        started = time.monotonic()
        token, failure = self._token("filler_status", started)
        if failure:
            return 503, failure
        request = Request(
            f"{self.base_url}/v1/programs/{quote(PROGRAM_ID, safe='')}/fillers/{quote(version, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urlopen(request, timeout=5) as response:
                result = json.loads(response.read())
        except HTTPError as exc:
            failure = self._failure(exc, "filler_status", started)
            if exc.code == 404:
                return 404, {
                    "version": version,
                    "status": "unprepared",
                    "ready": False,
                }
            return exc.code, {
                "version": version,
                "status": "failed",
                "ready": False,
                **failure,
            }
        except json.JSONDecodeError:
            METRICS.observe_dependency("filler_status", "invalid_response", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        except (URLError, TimeoutError, OSError):
            METRICS.observe_dependency("filler_status", "unavailable", time.monotonic() - started)
            return 502, {"accepted": False, "error": "unavailable-or-invalid-response"}
        public = self._public_filler(result, version)
        ready = isinstance(result, dict) and result.get("version") == version and public.get("ready") is True
        METRICS.observe_dependency(
            "filler_status",
            "success" if ready else "unexpected_state",
            time.monotonic() - started,
        )
        return (200 if ready else 404), public

    @staticmethod
    def _public_filler(payload: object, version: str) -> dict[str, object]:
        source = payload if isinstance(payload, dict) else {}
        source_id = source.get("sourceId")
        source_sha = source.get("sourceSha256")
        artifact_sha = source.get("artifactSha256")
        profile = source.get("profile")
        profile_keys = set(LIVE_PROFILE_KEYS)
        safe_profile = (
            {key: profile[key] for key in profile_keys}
            if isinstance(profile, dict)
            and profile_keys <= set(profile)
            and all(isinstance(profile[key], (int, str)) for key in profile_keys)
            else None
        )
        if safe_profile is not None:
            assert isinstance(profile, dict)
            ignore_unknown_keys(profile, profile_keys, "filler_profile")
        ready_fields_valid = bool(
            isinstance(source_id, str)
            and FILLER_IDENTIFIER.fullmatch(source_id)
            and isinstance(source_sha, str)
            and re.fullmatch(r"[0-9a-f]{64}", source_sha)
            and isinstance(artifact_sha, str)
            and re.fullmatch(r"[0-9a-f]{64}", artifact_sha)
            and safe_profile is not None
        )
        ready = source.get("ready") is True and ready_fields_valid
        reported = source.get("status")
        if ready:
            status = "ready"
        elif reported in FILLER_STATUSES:
            status = str(reported)
        elif isinstance(reported, str) and reported != "ready":
            # A status Alana does not recognize is never readiness and never a failure.
            note_unrecognized("filler_status", "unknown_value")
            status = "unknown"
        else:
            status = "failed"
        result: dict[str, object] = {
            "version": version,
            "status": status,
            "ready": ready,
        }
        if ready:
            result.update(
                sourceId=source_id,
                sourceSha256=source_sha,
                artifactSha256=artifact_sha,
                profile=safe_profile,
            )
            prepared_at = source.get("preparedAt")
            if isinstance(prepared_at, str) and len(prepared_at) <= 64:
                result["preparedAt"] = prepared_at
        reason = source.get("reason")
        if reason in FILLER_FAILURE_REASONS:
            result["reason"] = reason
        error = source.get("error")
        if error in {
            "control-token-unavailable",
            "unavailable-or-invalid-response",
            "unexpected-state",
        } or (isinstance(error, str) and re.fullmatch(r"http-[0-9]{3}", error)):
            result["error"] = error
        if source.get("ready") is True and not ready_fields_valid:
            result["error"] = "unexpected-state"
        return result


class LifecycleManager:
    def __init__(
        self,
        store: StateStore,
        pipeline: SubprocessPipeline,
        croccante: CroccanteClient,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        ready_timeout: int = PIPELINE_READY_TIMEOUT,
        start_monitor: bool = True,
        live_profile: dict[str, object],
    ):
        self.store = store
        self.pipeline = pipeline
        self.croccante = croccante
        self.live_profile = live_profile
        self.sleep = sleep
        self.monotonic = monotonic
        self.ready_timeout = ready_timeout
        self.lock = threading.RLock()
        self.preparation_lock = threading.Lock()
        self.state = store.load()
        self.transient_destination_selections: dict[str, dict[str, object]] = {}
        self.tape_active: Callable[[], bool] = lambda: False
        self.closed = threading.Event()
        if start_monitor:
            threading.Thread(target=self._monitor, daemon=True).start()

    def _save(self) -> None:
        self.store.save(self.state)

    def view(self) -> dict[str, object]:
        # Reads remain available while a serialized Start/Stop is waiting on
        # real publisher readiness or a downstream acknowledgement.
        public = {**self.state}
        pending = public.get("pendingCroccante")
        if isinstance(pending, dict):
            public["pendingCroccante"] = {
                "action": pending.get("action"),
                "sequence": pending.get("sequence"),
                **(
                    {"fillerVersion": pending.get("fillerVersion")}
                    if pending.get("action") == "start" and pending.get("fillerVersion")
                    else {}
                ),
                **(
                    {
                        "destinationVersion": pending.get("destinationVersion"),
                        "destinationSelectionHash": pending.get(
                            "destinationSelectionHash"
                        ),
                        "destinationCount": pending.get("destinationCount"),
                        "destinationIds": pending.get("destinationIds"),
                    }
                    if pending.get("action") == "start"
                    and pending.get("destinationSelectionHash")
                    else {}
                ),
            }
        public["activeFiller"] = self._public_filler(self.state.get("activeFiller"))
        public["pendingFiller"] = self._public_filler(
            self._bind(self.state.get("pendingFiller"))[0]
        )
        public["activeDestinations"] = self._public_destinations(
            self.state.get("activeDestinations")
        )
        public["pendingDestinations"] = self._public_destinations(
            self.state.get("pendingDestinations")
        )
        return {**public, **self.pipeline.status()}

    def _public_filler(self, value: object) -> dict[str, object] | None:
        if not isinstance(value, dict):
            return None
        allowed = {
            "version",
            "status",
            "ready",
            "sourceId",
            "sourceSha256",
            "artifactSha256",
            "profile",
            "preparedAt",
            "reason",
            "error",
            "profileChecksum",
        }
        return {key: item for key, item in value.items() if key in allowed}

    def live_profile_state(self) -> str:
        return "unqualified" if self.live_profile.get("profile") is None else "published"

    @staticmethod
    def _internal(existing: dict[str, object]) -> dict[str, object]:
        """Private bookkeeping a refreshed filler record keeps: never public."""
        return {
            key: existing[key]
            for key in ("configurationDigest", "requestedSource")
            if existing.get(key)
        }

    def _bind(self, filler: object) -> tuple[object, str]:
        """Readiness under the live-profile contract (gaulatti/alcantara#126).

        Ready only when Croccante acknowledged the complete profile, its
        checksum equals the effective live profile's, and the source identity
        equals the request. Anything else is a bounded failure. A filler that
        is not ready is left as it is."""
        if not isinstance(filler, dict) or filler.get("ready") is not True:
            return filler, "not_bound"
        live = self.live_profile.get("checksum")
        profile = filler.get("profile")
        acknowledged = (
            profile_checksum({key: profile.get(key) for key in LIVE_PROFILE_KEYS})
            if isinstance(profile, dict)
            else None
        )
        requested = filler.get("requestedSource")
        if live is None:
            result = "unavailable"
        elif acknowledged != live:
            result = "profile_mismatch"
        elif not (
            isinstance(requested, list)
            and requested == [filler.get("sourceId"), filler.get("sourceSha256")]
        ):
            result = "source_mismatch"
        else:
            return {**filler, "profileChecksum": acknowledged}, "bound"
        return {
            "version": filler.get("version"),
            "status": "failed",
            "ready": False,
            **(
                {"error": "unexpected-state"}
                if result == "source_mismatch"
                else {"reason": "profile-mismatch"}
            ),
            **self._internal(filler),
        }, result

    @staticmethod
    def _public_destinations(value: object) -> dict[str, object] | None:
        if not isinstance(value, dict):
            return None
        allowed = {"version", "selectionHash", "count", "destinationIds"}
        return {key: item for key, item in value.items() if key in allowed}

    def reload_destinations(
        self,
        version: str,
        key: str,
        selection: dict[str, object],
    ) -> tuple[int, dict[str, object]]:
        metadata = destination_metadata(selection)
        with self.lock:
            if (
                self.state.get("requestedState") != "stopped"
                or self.state.get("actualState") != "stopped"
                or self.pipeline.running()
            ):
                METRICS.observe_destination("reload", "active")
                return 409, {
                    **self.view(),
                    "error": "destination reconfiguration requires a stopped broadcast",
                }
            prior = self.store.prior_destination_command(key)
            if prior:
                if (
                    prior.get("version") != version
                    or prior.get("selectionHash") != metadata["selectionHash"]
                ):
                    METRICS.observe_destination("reload", "conflict")
                    return 409, {
                        **self.view(),
                        "error": "idempotency key was already used for another destination selection",
                    }
                METRICS.observe_destination("reload", "duplicate")
                return int(prior["status"]), {**prior, "duplicate": True}
            for slot in ("activeDestinations", "pendingDestinations"):
                existing = self.state.get(slot)
                if (
                    isinstance(existing, dict)
                    and existing.get("version") == version
                    and existing.get("selectionHash") != metadata["selectionHash"]
                ):
                    METRICS.observe_destination("reload", "conflict")
                    return 409, {
                        **self.view(),
                        "error": "destination version is already bound to another selection",
                    }

            status, acknowledgement = self.croccante.reload_destinations(
                version, self._downstream_key(key), selection
            )
            record = {
                "id": self.store.command_digest(key)[:16],
                **metadata,
                "result": "validated" if status < 300 and acknowledgement.get("accepted") else "rejected",
                "status": status,
                "acceptedAt": now(),
            }
            self.store.record_destination_command(key, record)
            if status < 300 and acknowledgement.get("accepted"):
                self.state["pendingDestinations"] = metadata
                self.transient_destination_selections[str(metadata["selectionHash"])] = selection
                self._save()
                METRICS.observe_destination("reload", "success")
            else:
                METRICS.observe_destination("reload", "failure")
            return status, record

    @staticmethod
    def _filler_digest(payload: dict[str, object]) -> str:
        source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
        semantic = {
            "commandId": payload.get("commandId"),
            "source": {
                "id": source.get("id"),
                "sha256": source.get("sha256"),
            },
            "profile": payload.get("profile"),
        }
        return hashlib.sha256(
            json.dumps(semantic, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()

    def prepare_filler(
        self,
        version: str,
        key: str,
        payload: dict[str, object],
    ) -> tuple[int, dict[str, object]]:
        digest = self._filler_digest(payload)
        refusal = self._refuse_unbindable(version, payload)
        if refusal is not None:
            return refusal
        source = payload.get("source") if isinstance(payload.get("source"), dict) else {}
        bound: dict[str, object] = {"requestedSource": [source.get("id"), source.get("sha256")]}
        with self.preparation_lock:
            with self.lock:
                for slot in ("activeFiller", "pendingFiller"):
                    existing = self.state.get(slot)
                    if not isinstance(existing, dict) or existing.get("version") != version:
                        continue
                    if existing.get("configurationDigest") != digest:
                        METRICS.observe_preparation("conflict")
                        return 409, {
                            "version": version,
                            "status": "failed",
                            "ready": False,
                            "reason": "version-conflict",
                        }
                    if existing.get("ready") is True:
                        existing, binding = self._bind({**existing, **bound})
                        METRICS.observe_profile_binding("prepare", binding)
                        if slot == "pendingFiller":
                            self.state[slot] = existing
                            self._save()
                        if existing.get("ready") is True:
                            METRICS.observe_preparation("duplicate")
                            return 200, {**(self._public_filler(existing) or {}), "duplicate": True}
                        if slot == "activeFiller":
                            # The active session's version is immutable; a replacement needs a new version.
                            METRICS.observe_preparation("conflict")
                            return 409, self._public_filler(existing) or {}
                self.state["pendingFiller"] = {
                    "version": version,
                    "status": "preparing",
                    "ready": False,
                    "configurationDigest": digest,
                    **bound,
                }
                self._save()

            status, result = self.croccante.prepare(version, key, payload)
            with self.lock:
                filler = {
                    **result,
                    "version": version,
                    "configurationDigest": digest,
                    **bound,
                }
                filler, binding = self._bind(filler)
                if binding != "not_bound":
                    METRICS.observe_profile_binding("prepare", binding)
                if status < 300 and filler.get("ready") is not True:
                    status = 409
                self.state["pendingFiller"] = filler
                self._save()
                if status < 300 and filler.get("ready") is True:
                    outcome = "success"
                elif status == 409:
                    outcome = "conflict"
                elif status in (502, 503):
                    outcome = "unavailable"
                else:
                    outcome = "failure"
                METRICS.observe_preparation(outcome)
                return status, self._public_filler(filler) or {}

    def _refuse_unbindable(
        self, version: str, payload: dict[str, object]
    ) -> tuple[int, dict[str, object]] | None:
        """Refuse, before any state or downstream change, a preparation that can
        never bind: no qualified live profile, or a caller profile that differs."""
        live = self.live_profile.get("profile")
        requested = payload.get("profile")
        if live is None:
            METRICS.observe_profile_binding("prepare", "unavailable")
            METRICS.observe_preparation("failure")
            return 503, {"version": version, "status": "failed", "ready": False, "reason": "invalid-profile"}
        if isinstance(requested, dict):
            ignore_unknown_keys(requested, set(LIVE_PROFILE_KEYS), "filler_profile")
        if not isinstance(requested, dict) or profile_checksum(
            {key: requested.get(key) for key in LIVE_PROFILE_KEYS}
        ) != self.live_profile.get("checksum"):
            METRICS.observe_profile_binding("prepare", "caller_mismatch")
            METRICS.observe_preparation("conflict")
            return 409, {"version": version, "status": "failed", "ready": False, "reason": "profile-mismatch"}
        return None

    def filler_status(self, version: str) -> tuple[int, dict[str, object]]:
        status, result = self.croccante.filler_status(version)
        public = result
        with self.lock:
            for slot in ("activeFiller", "pendingFiller"):
                existing = self.state.get(slot)
                if isinstance(existing, dict) and existing.get("version") == version:
                    refreshed = {**result, **self._internal(existing)}
                    refreshed, binding = self._bind(refreshed)
                    if binding != "not_bound":
                        METRICS.observe_profile_binding("status", binding)
                    public = refreshed
                    self.state[slot] = refreshed
            self._save()
        if public is result:
            # A version Alana holds no request for can never prove its source.
            public, binding = self._bind(result)
            if binding != "not_bound":
                METRICS.observe_profile_binding("status", binding)
        if status < 300 and public.get("ready") is not True:
            status = 409
        return status, self._public_filler(public) or {}

    def _set_transition(self, requested: str, actual: str, transition: str) -> None:
        timestamps = dict(self.state.get("timestamps") or {})
        timestamps["requestedAt"] = now()
        timestamps["transitionStartedAt"] = now()
        self.state.update(
            requestedState=requested,
            actualState=actual,
            transition=transition,
            readiness=False,
            activeProgram=PROGRAM_ID if requested == "running" else self.state.get("activeProgram"),
            timestamps=timestamps,
        )
        self._save()

    @staticmethod
    def _downstream_key(key: str) -> str:
        return f"alana-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:40]}"

    def _wait_ready(self) -> bool:
        deadline = self.monotonic() + self.ready_timeout
        while self.monotonic() < deadline:
            if not self.pipeline.running():
                return False
            if self.pipeline.ready():
                return True
            self.sleep(0.2)
        return False

    @staticmethod
    def _downstream_matches(
        payload: dict[str, object], destination: dict[str, object]
    ) -> bool:
        configuration = payload.get("destinationConfiguration")
        return bool(
            payload.get("requestedState") == "started"
            and payload.get("actualState") == "started"
            and isinstance(configuration, dict)
            and configuration.get("version") == destination.get("version")
            and configuration.get("selectionHash") == destination.get("selectionHash")
            and configuration.get("count") == destination.get("count")
        )

    def _acknowledge(
        self,
        action: str,
        key: str,
        sequence: int,
        filler_version: str | None = None,
        destination_selection: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return self.croccante.command(
            action, key, sequence, filler_version, destination_selection
        )

    def _finish_command(
        self,
        original_key: str,
        action: str,
        sequence: int,
        result: str,
        status: int,
        destination: dict[str, object] | None = None,
    ) -> tuple[int, dict[str, object]]:
        record = {
            "id": self.store.command_digest(original_key)[:16],
            "sequence": sequence,
            "action": action,
            "result": result,
            "acceptedAt": now(),
            "status": status,
            **(
                {
                    "destinationVersion": destination["version"],
                    "destinationSelectionHash": destination["selectionHash"],
                    "destinationCount": destination["count"],
                }
                if destination
                else {}
            ),
        }
        self.state["lastSequence"] = sequence
        self.state["lastCommand"] = record
        self.store.record_command(original_key, record)
        self._save()
        return status, {**self.view(), "commandResult": record}

    def command(
        self,
        action: str,
        key: str,
        sequence: int,
        destination_selection: dict[str, object] | None = None,
    ) -> tuple[int, dict[str, object]]:
        with self.lock:
            destination = (
                destination_metadata(destination_selection)
                if destination_selection is not None
                else None
            )
            prior = self.store.prior_command(key)
            retry_recoverable = False
            if prior:
                if (
                    prior.get("action") != action
                    or int(prior["sequence"]) != sequence
                    or prior.get("destinationSelectionHash")
                    != (destination["selectionHash"] if destination else None)
                ):
                    return 409, {
                        **self.view(),
                        "error": "idempotency key was already used for another command",
                    }
                pending = self.state.get("pendingCroccante")
                retry_recoverable = bool(
                    int(prior["status"]) in (502, 503)
                    and isinstance(pending, dict)
                    and pending.get("action") == action
                    and int(pending.get("sequence") or 0) == sequence
                )
                if not retry_recoverable:
                    return int(prior["status"]), {
                        **self.view(),
                        "commandResult": {**prior, "duplicate": True},
                    }

            if not retry_recoverable and sequence <= int(self.state.get("lastSequence") or 0):
                return 409, {
                    **self.view(),
                    "error": "command sequence is not newer than the last accepted command",
                    "lastAcceptedSequence": self.state.get("lastSequence"),
                }
            if self.state.get("transition") in ("starting", "stopping"):
                return 409, {**self.view(), "error": "a lifecycle transition is already active"}

            if action == "start":
                if destination_selection is None or destination is None:
                    return self._finish_command(
                        key, "start", sequence, "destinations-required", 400
                    )
                self.transient_destination_selections[
                    str(destination["selectionHash"])
                ] = destination_selection
                return self._start(key, sequence, destination_selection, destination)
            if destination_selection is not None:
                return self._finish_command(
                    key, "stop", sequence, "destinations-not-allowed", 400
                )
            return self._stop(key, sequence)

    def _start(
        self,
        key: str,
        sequence: int,
        destination_selection: dict[str, object],
        destination: dict[str, object],
    ) -> tuple[int, dict[str, object]]:
        if self.tape_active():
            return self._finish_command(
                key, "start", sequence, "tape-active", 409, destination
            )
        if (
            self.state.get("requestedState") == "running"
            and self.state.get("actualState") == "running"
        ):
            active_destination = self.state.get("activeDestinations")
            if (
                not isinstance(active_destination, dict)
                or active_destination.get("selectionHash") != destination["selectionHash"]
            ):
                return self._finish_command(
                    key, "start", sequence, "active-destinations-conflict", 409, destination
                )
            return self._finish_command(
                key, "start", sequence, "already-running", 200, destination
            )

        pending_destination = self.state.get("pendingDestinations")
        if (
            isinstance(pending_destination, dict)
            and pending_destination.get("selectionHash") != destination["selectionHash"]
        ):
            return self._finish_command(
                key, "start", sequence, "pending-destinations-conflict", 409, destination
            )

        pending_filler = self.state.get("pendingFiller")
        # A stale or changed live profile fails closed here, before any side effect.
        pending_filler, binding = self._bind(pending_filler)
        if binding != "not_bound":
            METRICS.observe_profile_binding("start", binding)
        if not isinstance(pending_filler, dict) or pending_filler.get("ready") is not True:
            return self._finish_command(
                key, "start", sequence, "filler-not-ready", 409, destination
            )
        filler_version = str(pending_filler.get("version") or "")
        if not FILLER_IDENTIFIER.fullmatch(filler_version):
            return self._finish_command(
                key, "start", sequence, "filler-not-ready", 409, destination
            )

        self._set_transition("running", "transitioning", "starting")
        downstream_key = self._downstream_key(key)
        self.state["pendingCroccante"] = {
            "action": "start",
            "key": downstream_key,
            "sequence": sequence,
            "fillerVersion": filler_version,
            "destinationVersion": destination["version"],
            "destinationSelectionHash": destination["selectionHash"],
            "destinationCount": destination["count"],
            "destinationIds": destination["destinationIds"],
        }
        self._save()
        self.pipeline.start()
        if not self._wait_ready():
            self.state.update(actualState="failed", transition=None, readiness=False)
            return self._finish_command(
                key, "start", sequence, "pipeline-not-ready", 503, destination
            )

        self.state["readiness"] = True
        acknowledgement = self._acknowledge(
            "start",
            downstream_key,
            sequence,
            filler_version,
            destination_selection,
        )
        self.state["croccanteAcknowledgement"] = acknowledgement
        if not acknowledgement.get("accepted"):
            self.state.update(actualState="degraded", transition=None)
            return self._finish_command(
                key, "start", sequence, "croccante-start-unacknowledged", 502
                , destination
            )

        timestamps = dict(self.state.get("timestamps") or {})
        timestamps["runningAt"] = now()
        self.state.update(
            actualState="running",
            transition=None,
            activeProgram=PROGRAM_ID,
            pendingCroccante=None,
            activeFiller=pending_filler,
            pendingFiller=None,
            activeDestinations=destination,
            pendingDestinations=None,
            timestamps=timestamps,
        )
        return self._finish_command(
            key, "start", sequence, "running", 200, destination
        )

    def _stop(self, key: str, sequence: int) -> tuple[int, dict[str, object]]:
        if (
            self.state.get("requestedState") == "stopped"
            and self.state.get("actualState") == "stopped"
            and not self.pipeline.running()
        ):
            return self._finish_command(key, "stop", sequence, "already-stopped", 200)

        self._set_transition("stopped", "stopping", "stopping")
        downstream_key = self._downstream_key(key)
        pending = {"action": "stop", "key": downstream_key, "sequence": sequence}
        self.state["pendingCroccante"] = pending
        self._save()
        acknowledgement = self._acknowledge("stop", downstream_key, sequence)
        self.state["croccanteAcknowledgement"] = acknowledgement
        if not acknowledgement.get("accepted"):
            self.state.update(actualState="degraded", transition=None, readiness=self.pipeline.ready())
            return self._finish_command(
                key, "stop", sequence, "croccante-stop-unacknowledged", 502
            )

        self.pipeline.stop()
        active_filler = self.state.get("activeFiller")
        pending_filler = self.state.get("pendingFiller")
        active_destinations = self.state.get("activeDestinations")
        pending_destinations = self.state.get("pendingDestinations")
        timestamps = dict(self.state.get("timestamps") or {})
        timestamps["stoppedAt"] = now()
        self.state.update(
            actualState="stopped",
            transition=None,
            readiness=False,
            activeProgram=None,
            pendingCroccante=None,
            activeFiller=None,
            pendingFiller=(
                pending_filler
                if isinstance(pending_filler, dict)
                else active_filler
                if isinstance(active_filler, dict)
                else None
            ),
            activeDestinations=None,
            pendingDestinations=(
                pending_destinations
                if isinstance(pending_destinations, dict)
                else active_destinations
                if isinstance(active_destinations, dict)
                else None
            ),
            timestamps=timestamps,
        )
        return self._finish_command(key, "stop", sequence, "stopped", 200)

    def reconcile_once(self) -> None:
        with self.lock:
            pending_filler = self.state.get("pendingFiller")
            if isinstance(pending_filler, dict) and pending_filler.get("ready") is not True:
                version = str(pending_filler.get("version") or "")
                if FILLER_IDENTIFIER.fullmatch(version):
                    status, result = self.croccante.filler_status(version)
                    refreshed = {**result, **self._internal(pending_filler)}
                    refreshed, binding = self._bind(refreshed)
                    if binding != "not_bound":
                        METRICS.observe_profile_binding("reconcile", binding)
                    self.state["pendingFiller"] = refreshed
                    METRICS.observe_preparation(
                        "reconciled" if status < 300 and refreshed.get("ready") is True else "not_ready"
                    )
                    self._save()
            requested = self.state.get("requestedState")
            pending = self.state.get("pendingCroccante")
            if requested == "running":
                if not self.pipeline.running():
                    self.state.update(actualState="degraded", readiness=False)
                    self._save()
                    self.pipeline.start()
                    if not self._wait_ready():
                        self.state.update(actualState="failed", readiness=False)
                        self._save()
                        return
                ready = self.pipeline.ready()
                self.state["readiness"] = ready
                if not ready:
                    self.state["actualState"] = "degraded"
                    self._save()
                    return
                if isinstance(pending, dict) and pending.get("action") == "start":
                    filler_version = str(pending.get("fillerVersion") or "")
                    destination = {
                        "version": pending.get("destinationVersion"),
                        "selectionHash": pending.get("destinationSelectionHash"),
                        "count": pending.get("destinationCount"),
                        "destinationIds": pending.get("destinationIds"),
                    }
                    selection = self.transient_destination_selections.get(
                        str(destination["selectionHash"])
                    )
                    if selection is not None:
                        ack = self._acknowledge(
                            "start",
                            str(pending["key"]),
                            int(pending["sequence"]),
                            filler_version,
                            selection,
                        )
                    else:
                        _, downstream = self.croccante.status()
                        ack = {
                            "accepted": self._downstream_matches(
                                downstream, destination
                            ),
                            **downstream,
                        }
                    self.state["croccanteAcknowledgement"] = ack
                    if ack.get("accepted"):
                        prepared = self.state.get("pendingFiller")
                        self.state.update(
                            actualState="running",
                            pendingCroccante=None,
                            transition=None,
                            activeFiller=(
                                prepared
                                if isinstance(prepared, dict)
                                and prepared.get("version") == filler_version
                                else self.state.get("activeFiller")
                            ),
                            pendingFiller=(
                                None
                                if isinstance(prepared, dict)
                                and prepared.get("version") == filler_version
                                else prepared
                            ),
                            activeDestinations=destination,
                            pendingDestinations=None,
                        )
                    else:
                        self.state.update(actualState="degraded", transition=None)
                elif self.state.get("actualState") == "degraded":
                    active_destination = self.state.get("activeDestinations")
                    if isinstance(active_destination, dict):
                        _, downstream = self.croccante.status()
                        if not self._downstream_matches(
                            downstream, active_destination
                        ):
                            self._save()
                            return
                    self.state["actualState"] = "running"
                self._save()
                return

            if isinstance(pending, dict) and pending.get("action") == "stop":
                ack = self._acknowledge(
                    "stop", str(pending["key"]), int(pending["sequence"])
                )
                self.state["croccanteAcknowledgement"] = ack
                if not ack.get("accepted"):
                    self.state.update(
                        actualState="degraded", readiness=self.pipeline.ready()
                    )
                    self._save()
                    return
            # A private tape keeps the pipeline running until TapeController stops it (gaulatti/alana#33).
            if self.pipeline.running() and not self.pipeline.tape:
                self.pipeline.stop()
            active_filler = self.state.get("activeFiller")
            pending_filler = self.state.get("pendingFiller")
            active_destinations = self.state.get("activeDestinations")
            pending_destinations = self.state.get("pendingDestinations")
            timestamps = dict(self.state.get("timestamps") or {})
            timestamps["stoppedAt"] = now()
            self.state.update(
                actualState="stopped",
                transition=None,
                readiness=False,
                activeProgram=None,
                pendingCroccante=None,
                activeFiller=None,
                pendingFiller=(
                    pending_filler
                    if isinstance(pending_filler, dict)
                    else active_filler
                    if isinstance(active_filler, dict)
                    else None
                ),
                activeDestinations=None,
                pendingDestinations=(
                    pending_destinations
                    if isinstance(pending_destinations, dict)
                    else active_destinations
                    if isinstance(active_destinations, dict)
                    else None
                ),
                timestamps=timestamps,
            )
            self._save()

    def _monitor(self) -> None:
        while not self.closed.wait(CONTROL_RETRY_SECONDS):
            try:
                self.reconcile_once()
                METRICS.observe_reconcile("success")
            except Exception as exc:
                METRICS.observe_reconcile("failure")
                # Exception types are safe to log; messages may contain URLs.
                print(f"[lifecycle] reconcile failed type={type(exc).__name__}", flush=True)


class TapeController:
    """Private, real-time taping of the composed program.

    A tape runs the same browser/audio output as a broadcast with no RTMP,
    LiveKit, filler or Croccante involvement, and records it with the existing
    crash-tolerant recorder. It never runs while the program is live.
    """

    def __init__(
        self,
        get_manager: Callable[[], LifecycleManager],
        get_recorder: Callable[[], RecordingController],
        root: Path,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        ready_timeout: int = PIPELINE_READY_TIMEOUT,
    ):
        self.get_manager = get_manager
        self.get_recorder = get_recorder
        self.root = root
        self.sleep = sleep
        self.monotonic = monotonic
        self.ready_timeout = ready_timeout
        self.lock = threading.RLock()
        self.state_path = root / "tape.json"
        self.command_dir = root / "tape-commands"
        self.command_dir.mkdir(parents=True, exist_ok=True)
        persisted = {}
        try:
            persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            pass
        self.active = persisted.get("active") is True
        self.starting = False

    def is_active(self) -> bool:
        return self.active

    def _save(self) -> None:
        atomic_json(self.state_path, {"active": self.active})

    def _command_path(self, key: str) -> Path:
        return self.command_dir / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    def _derived_key(self, action: str, key: str) -> str:
        return f"tape-{action}-{hashlib.sha256(key.encode()).hexdigest()[:32]}"

    def view(self) -> dict[str, object]:
        manager = self.get_manager()
        recording = self.get_recorder().status()
        if (
            self.active
            and not self.starting
            and recording.get("state") in ("complete", "failed", "idle")
        ):
            # The recorder ended on its own (for example disk exhausted): never
            # leave a private pipeline running with nothing capturing it.
            manager.pipeline.stop()
            self.active = False
            self._save()
        return {
            "tape": {
                "enabled": True,
                "active": self.active,
                "pipelineHealthy": bool(self.active and manager.pipeline.ready()),
            },
            "recording": recording,
        }

    def _record(self, key: str, action: str, status: int, result: str):
        record = {"action": action, "status": status, "result": result}
        atomic_json(self._command_path(key), record)
        return status, {**self.view(), "commandResult": record}

    def _prior(self, key: str, action: str):
        try:
            prior = json.loads(self._command_path(key).read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        if prior.get("action") != action:
            return 409, {**self.view(), "error": "idempotency key was already used"}
        return int(prior["status"]), {
            **self.view(),
            "commandResult": {**prior, "duplicate": True},
        }

    def command(self, action: str, key: str) -> tuple[int, dict[str, object]]:
        with self.lock:
            prior = self._prior(key, action)
            if prior:
                return prior
            return self._start(key) if action == "start" else self._stop(key)

    def _start(self, key: str) -> tuple[int, dict[str, object]]:
        self.starting = True
        try:
            return self._start_locked(key)
        finally:
            self.starting = False

    def _start_locked(self, key: str) -> tuple[int, dict[str, object]]:
        manager = self.get_manager()
        with manager.lock:
            if self.active:
                return self._record(key, "start", 409, "already-active")
            if (
                manager.state.get("requestedState") == "running"
                or manager.state.get("transition") in ("starting", "stopping")
                or manager.pipeline.running()
            ):
                return self._record(key, "start", 409, "program-live")
            self.active = True
            self._save()
            manager.pipeline.start(tape=True)
            deadline = self.monotonic() + self.ready_timeout
            while self.monotonic() < deadline and not manager.pipeline.ready():
                self.sleep(0.5)
            ready = manager.pipeline.ready()
        if not ready:
            return self._abort_start(key, 503, "pipeline-not-ready")
        status, payload = self.get_recorder().command(
            "start", self._derived_key("start", key)
        )
        if status >= 300:
            result = (payload.get("commandResult") or {}).get("result") or "capture-failed"
            return self._abort_start(key, status, str(result))
        return self._record(key, "start", 202, "accepted")

    def _abort_start(self, key: str, status: int, result: str):
        manager = self.get_manager()
        with manager.lock:
            manager.pipeline.stop()
            self.active = False
            self._save()
        return self._record(key, "start", status, result)

    def _stop(self, key: str) -> tuple[int, dict[str, object]]:
        recording = self.get_recorder().status()
        if not self.active and recording.get("state") not in (
            "requested",
            "active",
            "finalizing",
        ):
            return self._record(key, "stop", 409, "not-active")
        status, payload = self.get_recorder().command(
            "stop", self._derived_key("stop", key)
        )
        manager = self.get_manager()
        with manager.lock:
            manager.pipeline.stop()
            self.active = False
            self._save()
        result = (payload.get("commandResult") or {}).get("result") or (
            "complete" if status < 300 else "finalize-failed"
        )
        return self._record(key, "stop", status, str(result))


MANAGER: LifecycleManager | None = None
RECORDER: RecordingController | None = None
TAPE: TapeController | None = None
# McpEndpoint and OAuthProxy annotations are strings only: their modules load lazily.
MCP_ENDPOINT: McpEndpoint | None = None
OAUTH_PROXY: OAuthProxy | None = None
MCP_PATH = "/mcp"
# The MCP and sign-in modules and the mcp SDK are optional at runtime (the image may not
# ship them), so their routes are named here and answer 503 when the surface is absent.
SIGN_IN_PATHS = frozenset(
    {
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/oauth/register",
        "/oauth/authorize",
        "/oauth/callback",
        "/oauth/token",
    }
)
PUBLIC_PATHS = frozenset({MCP_PATH}) | SIGN_IN_PATHS
PUBLIC_UNAVAILABLE_RETRY_SECONDS = "5"


class SubprocessRender:
    """One startup.sh run for a render order; the environment carries the keys and the slot.

    Every per-render file lives in the slot's directory (ALANA_SLOT_DIR, condell_render.slot_environment):
    /tmp for slot 0, as before, and /tmp/alana-slot-<k> for slot k.
    """

    def __init__(self, environment: Mapping[str, str]):
        self.count = len([v for v in environment["RTMP_OUTPUTS"].split(",") if v])
        self.slot_dir = Path(environment.get("ALANA_SLOT_DIR") or "/tmp")
        for index in range(1, self.count + 1):
            (self.slot_dir / f"rtmp-exit-{index}.txt").unlink(missing_ok=True)
        self.process = subprocess.Popen(
            ["/usr/local/bin/startup.sh"],
            start_new_session=True,
            env={**os.environ, **environment, "TAPE_MODE": "0", "LIVEKIT_ENABLED": "0"},
        )

    def ready(self) -> bool:
        return self.process.poll() is None and pid_alive(self.slot_dir / "channel-browser.pid")

    def targets(self) -> dict[int, dict[str, object]]:
        result: dict[int, dict[str, object]] = {}
        for index in range(1, self.count + 1):
            running = self.process.poll() is None and pid_alive(self.slot_dir / f"rtmp-{index}.pid")
            code_text = read_text(self.slot_dir / f"rtmp-exit-{index}.txt").strip()
            result[index] = {
                "running": running,
                "progressing": running
                and SubprocessPipeline._progress_file(self.slot_dir / f"rtmp-progress-{index}.txt"),
                "code": int(code_text) if code_text.isdigit() else None,
            }
        return result

    def stop(self) -> None:
        if self.process.poll() is not None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=15)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait(timeout=5)


CONDELL_PREFIX = "/condell/v1/"
CONDELL_STREAMS = CONDELL_PREFIX + "streams"
RENDER: condell_render.RenderEngine | None = None


def render_engine() -> condell_render.RenderEngine:
    if RENDER is None:
        raise RuntimeError("render engine is not initialized")
    return RENDER


def condell_authorizer() -> object:
    """Pompeii's Authorize when CONDELL_AUTHORIZER_URL is set; otherwise every action fails closed (503)."""
    if not os.environ.get("CONDELL_AUTHORIZER_URL", "").strip():
        return condell_auth.UnavailableAuthorizer()
    import condell_grpc

    return condell_grpc.authorizer_from_environment()


def build_render_engine() -> condell_render.RenderEngine:
    return condell_render.RenderEngine(
        condell_auth.CachedAuthorizer(condell_authorizer(), time.monotonic),
        SubprocessRender,
        time.monotonic,
        time.time,
        blocked=lambda: manager().pipeline.running(),
        max_streams=condell_render.configured_max_streams(),
    )


CONDELL_SERVER: object | None = None


def serve_condell() -> object | None:
    """condell.v1.StreamControl over gRPC (alana#45-6). A failure is logged; the HTTP API keeps serving."""
    bind = os.environ.get("CONDELL_GRPC_BIND", "0.0.0.0:50051").strip()
    try:
        import condell_grpc

        service = condell_grpc.StreamControlService(
            render_engine(),
            condell_grpc.SecretsManagerKeys(),
            os.environ.get("ALANA_BUILD_VERSION", "development"),
        )
        server = condell_grpc.serve(service, bind)
    except (ImportError, OSError) as error:
        print(f"[control] condell StreamControl unavailable: {type(error).__name__}: {error}", flush=True)
        return None
    print(f"[control] condell StreamControl listening on {bind}", flush=True)
    return server


def manager() -> LifecycleManager:
    if MANAGER is None:
        raise RuntimeError("lifecycle manager is not initialized")
    return MANAGER


def tape() -> TapeController:
    if TAPE is None:
        raise RuntimeError("tape controller is not initialized")
    return TAPE


def recorder() -> RecordingController:
    if RECORDER is None:
        raise RuntimeError("recording controller is not initialized")
    return RECORDER


def build_mcp_endpoint() -> McpEndpoint:
    # Imported here, not at module load, so the control server starts without the MCP
    # modules or the SDK (the image ships neither yet) and the other control tests run too.
    from alana_mcp import McpEndpoint as SdkMcpEndpoint
    from alana_pompeii import Authorizer

    return SdkMcpEndpoint(
        program_id=PROGRAM_ID,
        lifecycle=lambda: manager().view(),
        live_profile=lambda: manager().live_profile,
        authorizer=Authorizer(),
        metrics=METRICS,
    )


def build_oauth_proxy() -> OAuthProxy:
    from alana_mcp_oauth import OAuthProxy

    return OAuthProxy(metrics=METRICS)


def build_optional_surface(name: str, build: Callable[[], object]) -> object | None:
    """Build one public surface; a missing module or SDK leaves it absent (503), not a crash."""
    try:
        return build()
    except ImportError as error:
        print(f"[control] {name} unavailable: missing module {error.name or 'unknown'}", flush=True)
        return None


def mcp_endpoint() -> McpEndpoint | None:
    return MCP_ENDPOINT


def oauth_proxy() -> OAuthProxy | None:
    return OAUTH_PROXY


class Handler(BaseHTTPRequestHandler):
    server_version = "alana-control"
    sys_version = ""

    def log_message(self, format_string: str, *args: object) -> None:
        status = args[1] if len(args) > 1 else "-"
        path = urlsplit(self.path).path
        route = (
            "metrics"
            if path == METRICS_PATH
            else "recording"
            if "/recording" in path
            else "destinations"
            if "/destinations/" in path
            else "filler"
            if "/fillers/" in path
            else "live_profile"
            if path.endswith("/live-profile")
            else "lifecycle"
            if path.startswith("/v1/programs/")
            else "unknown"
        )
        print(f"[control] {self.command} route={route} status={status}", flush=True)

    def discard_unexpected_body(self, length: int) -> None:
        """A command takes no body: ignore one, count it, never parse or log it."""
        note_unrecognized("command_body", "unexpected_body")
        if 0 < length <= 65536:
            self.rfile.read(length)

    def send_json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        self.send_response(status)
        self.response_status = status
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_recording_file(self) -> None:
        artifact = recorder().final_artifact()
        if artifact is None:
            self.send_json(404, {"error": "no verified recording is available"})
            return
        path, state = artifact
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range", "").strip()
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
            if not match or (not match.group(1) and not match.group(2)):
                self.send_json(416, {"error": "unsatisfiable range"})
                return
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else size - 1
            else:
                start = max(0, size - int(match.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.response_status = 416
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        stamp = re.sub(r"[^0-9A-Za-z]", "", str(state.get("finalizedAt") or ""))[:15]
        self.send_response(status)
        self.response_status = status
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header(
            "Content-Disposition", f'attachment; filename="program-{stamp or "tape"}.mp4"'
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        remaining = end - start + 1
        with path.open("rb") as handle:
            handle.seek(start)
            while remaining > 0:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def send_metrics(self, payload: str) -> None:
        body = payload.encode()
        self.send_response(200)
        self.response_status = 200
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_public(self, method: str) -> bool:
        """Serve /mcp and the sign-in proxy; False leaves the path to the lifecycle routes."""
        path = urlsplit(self.path).path
        if path not in PUBLIC_PATHS:
            return False
        started = time.monotonic()
        route = "mcp" if path == MCP_PATH else "oauth"
        surface = mcp_endpoint() if path == MCP_PATH else oauth_proxy()
        if surface is None:
            # Fail closed: the module or SDK is not installed, so nothing is decided or served.
            status = 503
            body = json.dumps({"error": f"{route} unavailable"}).encode()
            headers: Iterable[tuple[str, str]] = (
                ("Content-Type", "application/json"),
                ("Cache-Control", "no-store"),
                ("Retry-After", PUBLIC_UNAVAILABLE_RETRY_SECONDS),
            )
        else:
            from alana_mcp_http import MAX_BODY_BYTES, Request as PublicRequest

            try:
                declared = max(0, int(self.headers.get("Content-Length", "0")))
            except ValueError:
                declared = 0
            request = PublicRequest(
                method=method,
                path=path,
                query=urlsplit(self.path).query,
                headers={name.lower(): value for name, value in self.headers.items()},
                body=self.rfile.read(declared) if 0 < declared <= MAX_BODY_BYTES else b"",
                declared_length=declared,
                client=self.client_address[0],
            )
            response = surface.handle(request)
            status, body, headers = response.status, response.body, response.headers
        self.response_status = status
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        METRICS.observe_http(method, route, status, time.monotonic() - started)
        return True

    def authorize(self) -> bool:
        expected = read_text(CONTROL_TOKEN_FILE)
        supplied = self.headers.get("Authorization", "")
        if not expected or not hmac.compare_digest(supplied, f"Bearer {expected}"):
            self.send_json(401, {"error": "unauthorized"})
            return False
        return True

    def serve_condell(self, method: str) -> bool:
        """The condell v1 render routes; False leaves the path to the other routes."""
        split = urlsplit(self.path)
        path = split.path
        if not path.startswith(CONDELL_PREFIX):
            return False
        started = time.monotonic()
        status, payload = 404, {"error": "not found"}
        try:
            try:
                length = max(0, int(self.headers.get("Content-Length", "0")))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if 0 < length <= 65536 else b""
            if length > 65536:
                self.discard_unexpected_body(length)
            token = condell_auth.bearer_token(self.headers.get("Authorization", ""))
            engine = render_engine()
            stream_id = unquote(path[len(CONDELL_STREAMS) + 1 :]) if path.startswith(CONDELL_STREAMS + "/") else ""
            query = dict(part.split("=", 1) for part in split.query.split("&") if "=" in part)
            try:
                if path == CONDELL_PREFIX + "capabilities" and method == "GET":
                    status, payload = 200, engine.capabilities()
                elif path == CONDELL_STREAMS and method == "GET":
                    status, payload = 200, engine.list(token, query.get("allHolders") == "true")
                elif stream_id and "/" not in stream_id and method == "PUT":
                    try:
                        body = json.loads(raw or b"null")
                    except ValueError:
                        body = None
                    status, payload = 200, engine.apply(token, stream_id, body)
                elif stream_id and "/" not in stream_id and method == "GET":
                    found = engine.get(token, stream_id)
                    status, payload = (404, {"error": "not found"}) if found is None else (200, found)
                elif stream_id and "/" not in stream_id and method == "DELETE":
                    generation = int(query["generation"]) if query.get("generation", "").isdigit() else None
                    status, payload = 200, engine.stop(token, stream_id, generation)
            except condell_render.CondellError as error:
                status, payload = error.status, error.body()
        finally:
            self.response_status = status
        self.send_json(status, payload)
        METRICS.observe_http(method, "condell", status, time.monotonic() - started)
        return True

    def authorize_and_scope(self) -> bool:
        if not condell_render.lifecycle_adapter_enabled(PROGRAM_ID):
            self.send_json(404, {"error": "not found"})
            return False
        if not self.authorize():
            return False
        path = urlsplit(self.path).path
        prefix = "/v1/programs/"
        if not path.startswith(prefix):
            self.send_json(404, {"error": "not found"})
            return False
        if unquote(path[len(prefix) :].split("/", 1)[0]) != PROGRAM_ID:
            self.send_json(404, {"error": "program not found"})
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        if self.serve_public("GET") or self.serve_condell("GET"):
            return
        started = time.monotonic()
        self.response_status = 500
        path = urlsplit(self.path).path
        route = "metrics" if path == METRICS_PATH else "tape" if path.startswith(TAPE_PATH) else "recording" if "/recording" in path else "destinations" if "/destinations/" in path else "filler" if "/fillers/" in path else "live_profile" if path.endswith("/live-profile") else "lifecycle" if path.startswith("/v1/programs/") else "unknown"
        try:
            if path == METRICS_PATH:
                if self.authorize():
                    self.send_metrics(
                        METRICS.render(
                            {
                                **manager().view(),
                                "recording": recorder().status(),
                                "liveProfileState": manager().live_profile_state(),
                            }
                        )
                    )
                return
            if not self.authorize_and_scope():
                return
            if path == RECORDING_PATH:
                self.send_json(200, recorder().status())
                return
            if path == TAPE_PATH:
                self.send_json(200, tape().view())
                return
            if path == RECORDING_FILE_PATH:
                self.send_recording_file()
                return
            if path.startswith(FILLER_PATH):
                version = unquote(path[len(FILLER_PATH) :])
                if not FILLER_IDENTIFIER.fullmatch(version):
                    self.send_json(404, {"error": "not found"})
                    return
                status, payload = manager().filler_status(version)
                self.send_json(status, payload)
                return
            if path == LIVE_PROFILE_PATH:
                document = manager().live_profile
                if document.get("profile") is None:
                    # A configuration Alana cannot vouch for: absent, never guessed.
                    self.send_json(404, {"error": "not found"})
                    return
                self.send_json(
                    200,
                    {
                        "contractVersion": LIVE_PROFILE_CONTRACT_VERSION,
                        "programId": PROGRAM_ID,
                        "profile": document["profile"],
                        "checksum": document["checksum"],
                    },
                )
                return
            if path != PROGRAM_PATH:
                self.send_json(404, {"error": "not found"})
                return
            self.send_json(200, manager().view())
        finally:
            METRICS.observe_http("GET", route, self.response_status, time.monotonic() - started)

    def do_PUT(self) -> None:  # noqa: N802
        if self.serve_condell("PUT"):
            return
        started = time.monotonic()
        self.response_status = 500
        path = urlsplit(self.path).path
        route = "destinations" if "/destinations/" in path else "filler" if "/fillers/" in path else "unknown"
        try:
            if not self.authorize_and_scope():
                return
            if path.startswith(DESTINATION_PATH):
                version = unquote(path[len(DESTINATION_PATH) :])
                if not DESTINATION_VERSION.fullmatch(version):
                    self.send_json(404, {"error": "not found"})
                    return
                key = self.headers.get("Idempotency-Key", "").strip()
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if not key or len(key) > 200 or length < 2 or length > 65536:
                    self.send_json(
                        400,
                        {"error": "bounded body and Idempotency-Key are required"},
                    )
                    return
                try:
                    payload = json.loads(self.rfile.read(length))
                    if (
                        not isinstance(payload, dict)
                        or not {"commandId", "version", "destinations"} <= set(payload)
                        or payload.get("commandId") != key
                    ):
                        raise ValueError
                    selection = parse_destination_selection(
                        {
                            "version": payload["version"],
                            "destinations": payload["destinations"],
                        },
                        expected_version=version,
                        boundary="destinations_reload",
                    )
                    ignore_unknown_keys(
                        payload,
                        {"commandId", "version", "destinations"},
                        "destinations_reload",
                    )
                except (json.JSONDecodeError, ValueError):
                    self.send_json(400, {"error": "invalid destination selection"})
                    return
                status, result = manager().reload_destinations(
                    version, key, selection
                )
                self.send_json(status, result)
                return
            if not path.startswith(FILLER_PATH):
                self.send_json(404, {"error": "not found"})
                return
            version = unquote(path[len(FILLER_PATH) :])
            if not FILLER_IDENTIFIER.fullmatch(version):
                self.send_json(404, {"error": "not found"})
                return
            key = self.headers.get("Idempotency-Key", "").strip()
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if not key or len(key) > 200 or length < 2 or length > 65536:
                self.send_json(400, {"error": "bounded body and Idempotency-Key are required"})
                return
            try:
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or payload.get("commandId") != key:
                    raise ValueError
            except (json.JSONDecodeError, ValueError):
                self.send_json(400, {"error": "invalid preparation request"})
                return
            status, result = manager().prepare_filler(version, key, payload)
            self.send_json(status, result)
        finally:
            METRICS.observe_http("PUT", route, self.response_status, time.monotonic() - started)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self.serve_public("DELETE") and not self.serve_condell("DELETE"):
            self.send_error(501, "Unsupported method ('DELETE')")

    def do_POST(self) -> None:  # noqa: N802
        if self.serve_public("POST"):
            return
        started = time.monotonic()
        self.response_status = 500
        path = urlsplit(self.path).path
        route = "tape" if path.startswith(TAPE_PATH) else "recording" if "/recording" in path else "lifecycle" if path.startswith("/v1/programs/") else "unknown"
        try:
            if not self.authorize_and_scope():
                return
            if path in (f"{TAPE_PATH}/start", f"{TAPE_PATH}/stop"):
                key = self.headers.get("Idempotency-Key", "").strip()
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if not key or len(key) > 200:
                    self.send_json(
                        400, {"error": "a bounded Idempotency-Key is required"}
                    )
                    return
                if length < 0:
                    self.send_json(400, {"error": "a valid Content-Length is required"})
                    return
                if length != 0:
                    self.discard_unexpected_body(length)
                status, payload = tape().command(path.rsplit("/", 1)[1], key)
                self.send_json(status, payload)
                return
            if path in (f"{RECORDING_PATH}/start", f"{RECORDING_PATH}/stop"):
                key = self.headers.get("Idempotency-Key", "").strip()
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if not key or len(key) > 200:
                    self.send_json(
                        400, {"error": "a bounded Idempotency-Key is required"}
                    )
                    return
                if length != 0:
                    self.discard_unexpected_body(length)
                action = path.rsplit("/", 1)[1]
                status, payload = recorder().command(action, key)
                result = (
                    "success"
                    if status < 300
                    else "conflict"
                    if status == 409
                    else "insufficient_storage"
                    if status == 507
                    else "failure"
                )
                METRICS.observe_recording_command(action, result)
                self.send_json(status, payload)
                return
            if path not in (f"{PROGRAM_PATH}/start", f"{PROGRAM_PATH}/stop"):
                self.send_json(404, {"error": "not found"})
                return
            key = self.headers.get("Idempotency-Key", "").strip()
            sequence_text = self.headers.get("X-Command-Sequence", "").strip()
            if not key or len(key) > 200:
                self.send_json(400, {"error": "a bounded Idempotency-Key is required"})
                return
            try:
                sequence = int(sequence_text)
                if sequence < 1:
                    raise ValueError
            except ValueError:
                self.send_json(400, {"error": "X-Command-Sequence must be a positive integer"})
                return
            action = path.rsplit("/", 1)[1]
            selection = None
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if action == "start":
                if length < 2 or length > 65536:
                    self.send_json(
                        400, {"error": "a bounded destination selection is required"}
                    )
                    return
                try:
                    selection = parse_destination_selection(
                        json.loads(self.rfile.read(length))
                    )
                except (json.JSONDecodeError, ValueError):
                    self.send_json(400, {"error": "invalid destination selection"})
                    return
            elif length:
                self.discard_unexpected_body(length)
            status, payload = manager().command(
                action, key, sequence, selection
            )
            command_result = "success" if status < 300 else "conflict" if status == 409 else "dependency_failure" if status == 502 else "not_ready" if status == 503 else "failure"
            METRICS.observe_command(action, command_result)
            self.send_json(status, payload)
        finally:
            METRICS.observe_http("POST", route, self.response_status, time.monotonic() - started)


def expire_leases() -> None:
    while not manager().closed.wait(1.0):
        render_engine().expire()


def main() -> None:
    global MANAGER, RECORDER, TAPE, MCP_ENDPOINT, OAUTH_PROXY, RENDER, CONDELL_SERVER
    subprocess.run(["/usr/local/bin/validate-config.sh"], check=True)
    MANAGER = LifecycleManager(
        StateStore(),
        SubprocessPipeline(),
        CroccanteClient(),
        live_profile=configured_live_profile(),
    )
    print(
        f"[control] live profile {MANAGER.live_profile_state()}",
        flush=True,
    )
    RECORDER = RecordingController(
        STATE_DIR / "recordings",
        ready=lambda: manager().pipeline.ready(),
    )
    TAPE = TapeController(
        manager,
        recorder,
        STATE_DIR / "recordings",
    )
    manager().tape_active = TAPE.is_active
    RENDER = build_render_engine()
    threading.Thread(target=expire_leases, daemon=True).start()
    # Held for the life of the process: grpcio stops a server that is garbage-collected.
    CONDELL_SERVER = serve_condell()
    # Without a Pompeii client every MCP decision is undecidable (503), and the sign-in
    # proxy has no Cognito seams, so both fail closed until the owner items are settled.
    # Without the modules or the mcp SDK in the image, both are absent and answer 503.
    MCP_ENDPOINT = build_optional_surface("mcp", build_mcp_endpoint)
    OAUTH_PROXY = build_optional_surface("oauth", build_oauth_proxy)
    server = ThreadingHTTPServer((CONTROL_BIND, CONTROL_PORT), Handler)
    signal.signal(signal.SIGTERM, interrupt_for_shutdown)
    print(
        f"[control] listening on {CONTROL_BIND}:{CONTROL_PORT} for program={PROGRAM_ID}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager().closed.set()
        render_engine().expire_all() if RENDER is not None else None
        recorder().close()
        manager().pipeline.stop()
        server.server_close()


if __name__ == "__main__":
    main()
