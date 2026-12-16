"""Bounded Prometheus instrumentation for the Alana runtime."""

from __future__ import annotations

import fcntl
import io
import json
import math
import os
import re
import resource
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator


HISTOGRAM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "OTHER"})
HTTP_ROUTES = frozenset(
    {"metrics", "lifecycle", "filler", "live_profile", "destinations", "recording", "tape", "mcp", "oauth", "unknown"}
)
# MCP endpoint and sign-in proxy: closed label sets; anything else is recorded as "other".
MCP_AUTH_RESULTS = frozenset(
    {"allowed", "denied", "unauthenticated", "malformed", "undecidable", "rate_limited", "other"}
)
MCP_TOOL_NAMES = frozenset({"get_program", "list_destinations", "get_health", "other"})
MCP_TOOL_RESULTS = frozenset({"success", "failure", "other"})
MCP_OAUTH_STEPS = frozenset({"discovery", "register", "authorize", "callback", "token", "other"})
MCP_OAUTH_RESULTS = frozenset({"success", "refused", "unavailable", "other"})
STATUS_CLASSES = frozenset({"1xx", "2xx", "3xx", "4xx", "5xx", "unknown"})
DEPENDENCY_OPERATIONS = frozenset(
    {"start", "stop", "prepare", "filler_status", "destination_reload", "status"}
)
DEPENDENCY_RESULTS = frozenset({"success", "http_error", "unavailable", "invalid_response", "unexpected_state", "token_unavailable"})
COMMAND_ACTIONS = frozenset({"start", "stop"})
COMMAND_RESULTS = frozenset({"success", "conflict", "dependency_failure", "not_ready", "failure"})
RECORDING_COMMAND_ACTIONS = frozenset({"start", "stop"})
RECORDING_COMMAND_RESULTS = frozenset(
    {"success", "conflict", "insufficient_storage", "failure"}
)
RECONCILE_RESULTS = frozenset({"success", "failure"})
PREPARATION_RESULTS = frozenset(
    {"success", "failure", "conflict", "unavailable", "duplicate", "reconciled", "not_ready"}
)
PROFILE_BINDING_OPERATIONS = frozenset({"prepare", "status", "reconcile", "start"})
PROFILE_BINDING_RESULTS = frozenset(
    {"bound", "caller_mismatch", "profile_mismatch", "source_mismatch", "unavailable"}
)
LIVE_PROFILE_STATES = ("published", "unqualified")
DESTINATION_ACTIONS = frozenset({"reload"})
DESTINATION_RESULTS = frozenset(
    {"success", "failure", "conflict", "duplicate", "active"}
)
LIFECYCLE_STATES = ("stopped", "starting", "running", "stopping", "degraded", "failed", "transitioning", "unknown")
UNRECOGNIZED_BOUNDARIES = frozenset(
    {"filler_profile", "filler_status", "destinations_start", "destinations_reload", "command_body"}
)
UNRECOGNIZED_KINDS = frozenset({"unknown_field", "unknown_value", "unexpected_body"})
RECORDING_STATES = (
    "idle",
    "requested",
    "active",
    "finalizing",
    "complete",
    "failed",
    "unknown",
)
RUNTIME_LEGS = frozenset({"browser", "audio", "rtmp", "livekit"})
RESTART_REASONS = frozenset({"watchdog", "exit", "stall", "encoder_unavailable"})
RUNTIME_EVENTS = frozenset({"restart", "stall", "fallback"})
LOUDNESS_WINDOWS = ("momentary", "short_term", "integrated")
LOUDNESS_WRITE_INTERVAL_SECONDS = 1.0
# ebur128 frame metadata keys, as ffmpeg's ametadata filter prints them.
EBUR128_KEYS = {"lavfi.r128.M": "momentary", "lavfi.r128.S": "short_term", "lavfi.r128.I": "integrated"}
EBUR128_TRUE_PEAK = "lavfi.r128.true_peak"
# One loudness file per output: RTMP legs by index, LiveKit and the recorder.
LOUDNESS_OUTPUT = re.compile(r"(?:rtmp-[1-9][0-9]?|livekit|recording)")


def _labels(values: dict[str, str]) -> str:
    if not values:
        return ""
    escaped = []
    for key, value in sorted(values.items()):
        safe = value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
        escaped.append(f'{key}="{safe}"')
    return "{" + ",".join(escaped) + "}"


def _status_class(status: int) -> str:
    return f"{status // 100}xx" if 100 <= status <= 599 else "unknown"


def _histogram() -> dict[str, object]:
    return {"count": 0, "sum": 0.0, "buckets": {str(value): 0 for value in HISTOGRAM_BUCKETS}}


def _observe_histogram(histogram: dict[str, object], value: float) -> None:
    histogram["count"] = int(histogram.get("count", 0)) + 1
    histogram["sum"] = float(histogram.get("sum", 0.0)) + value
    buckets = histogram.setdefault("buckets", {})
    assert isinstance(buckets, dict)
    for boundary in HISTOGRAM_BUCKETS:
        if value <= boundary:
            key = str(boundary)
            buckets[key] = int(buckets.get(key, 0)) + 1


@contextmanager
def _runtime_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _empty_runtime_state() -> dict[str, object]:
    return {"restarts": {}, "stalls": {}, "fallbacks": {}, "backoff": {}}


def _read_runtime_state(path: Path) -> dict[str, object]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else _empty_runtime_state()
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return _empty_runtime_state()


def _mapping(value: object) -> dict[object, object]:
    """Treat a corrupt persisted section as empty instead of failing a scrape."""
    return value if isinstance(value, dict) else {}


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def record_loudness(path: Path, values: dict[str, float], updated: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps({"values": values, "updated": updated}), encoding="utf-8")
    os.replace(temporary, path)


def monitor_loudness(
    lines: Iterable[str],
    path: Path | tuple[Path, ...],
    interval: float = LOUDNESS_WRITE_INTERVAL_SECONDS,
    clock=time.monotonic,
    wallclock=time.time,
) -> int:
    """Persist ebur128 frame metadata at most once per interval; return the write count.

    Loudness values are the latest finite reading; true peak is the highest
    since the output started, in dBTP. A tuple of paths records the same
    reading under each one (one shared encoder metered for several outputs).
    """
    paths = path if isinstance(path, tuple) else (path,)
    values: dict[str, float] = {}
    peak: float | None = None
    written_at: float | None = None
    unwritten = False
    writes = 0
    for line in lines:
        key, _, text = line.strip().partition("=")
        value = _finite(text)
        if value is None:
            continue
        if key in EBUR128_KEYS:
            values[EBUR128_KEYS[key]] = value
        elif key == EBUR128_TRUE_PEAK and value > 0:
            peak = max(peak if peak is not None else value, value)
            values["true_peak"] = round(20 * math.log10(peak), 2)
        else:
            continue
        unwritten = True
        now = clock()
        if written_at is None or now - written_at >= interval:
            updated = wallclock()
            for target in paths:
                record_loudness(target, dict(values), updated)
            written_at, unwritten, writes = now, False, writes + 1
    if unwritten:
        updated = wallclock()
        for target in paths:
            record_loudness(target, dict(values), updated)
        writes += 1
    return writes


def _read_loudness_state(path: Path) -> dict[object, object]:
    try:
        return _mapping(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return {}


def record_runtime_event(path: Path, event: str, leg: str, reason: str = "", backoff: float = 0.0) -> None:
    if event not in RUNTIME_EVENTS or leg not in RUNTIME_LEGS:
        raise ValueError("unknown runtime metric event")
    if event == "restart" and reason not in RESTART_REASONS:
        raise ValueError("unknown restart reason")
    if not math.isfinite(backoff) or backoff < 0 or backoff > 3600:
        raise ValueError("invalid restart backoff")

    with _runtime_lock(path):
        state = _read_runtime_state(path)
        if event == "restart":
            restarts = state.setdefault("restarts", {})
            assert isinstance(restarts, dict)
            key = f"{leg}|{reason}"
            restarts[key] = int(restarts.get(key, 0)) + 1
            backoffs = state.setdefault("backoff", {})
            assert isinstance(backoffs, dict)
            histogram = backoffs.setdefault(leg, _histogram())
            assert isinstance(histogram, dict)
            _observe_histogram(histogram, backoff)
        elif event == "stall":
            stalls = state.setdefault("stalls", {})
            assert isinstance(stalls, dict)
            stalls[leg] = int(stalls.get(leg, 0)) + 1
        else:
            fallbacks = state.setdefault("fallbacks", {})
            assert isinstance(fallbacks, dict)
            fallbacks[leg] = int(fallbacks.get(leg, 0)) + 1

        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, path)


class Metrics:
    def __init__(self, runtime_path: Path | None = None):
        self.started_at = time.time()
        self.runtime_path = runtime_path or Path(os.environ.get("ALANA_RUNTIME_METRICS_FILE", "/run/alana/runtime-metrics.json"))
        # Each encoder's meter writes one file in a directory beside the runtime metrics.
        self.loudness_dir = self.runtime_path.with_name("loudness")
        self.lock = threading.Lock()
        self.counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = {}
        self.histograms: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, object]] = {}

    @staticmethod
    def _validate(labels: dict[str, str], schema: dict[str, frozenset[str]]) -> tuple[tuple[str, str], ...]:
        if set(labels) != set(schema):
            raise ValueError("metric labels do not match the closed schema")
        for key, value in labels.items():
            if value not in schema[key]:
                raise ValueError("metric label is outside the closed schema")
        return tuple(sorted(labels.items()))

    def _increment(self, name: str, labels: dict[str, str], schema: dict[str, frozenset[str]]) -> None:
        key = (name, self._validate(labels, schema))
        with self.lock:
            self.counters[key] = self.counters.get(key, 0) + 1

    def _observe(self, name: str, labels: dict[str, str], schema: dict[str, frozenset[str]], value: float) -> None:
        key = (name, self._validate(labels, schema))
        with self.lock:
            histogram = self.histograms.setdefault(key, _histogram())
            _observe_histogram(histogram, value)

    def observe_http(self, method: str, route: str, status: int, duration: float) -> None:
        normalized_method = method if method in HTTP_METHODS else "OTHER"
        normalized_route = route if route in HTTP_ROUTES else "unknown"
        status_class = _status_class(status)
        self._increment("alana_http_requests_total", {"method": normalized_method, "route": normalized_route, "status_class": status_class}, {"method": HTTP_METHODS, "route": HTTP_ROUTES, "status_class": STATUS_CLASSES})
        self._observe("alana_http_request_duration_seconds", {"method": normalized_method, "route": normalized_route}, {"method": HTTP_METHODS, "route": HTTP_ROUTES}, max(0.0, duration))

    def observe_dependency(self, operation: str, result: str, duration: float) -> None:
        labels = {"dependency": "croccante", "operation": operation, "result": result}
        self._increment("alana_dependency_operations_total", labels, {"dependency": frozenset({"croccante"}), "operation": DEPENDENCY_OPERATIONS, "result": DEPENDENCY_RESULTS})
        self._observe("alana_dependency_duration_seconds", {"dependency": "croccante", "operation": operation}, {"dependency": frozenset({"croccante"}), "operation": DEPENDENCY_OPERATIONS}, max(0.0, duration))

    def observe_command(self, action: str, result: str) -> None:
        self._increment("alana_lifecycle_commands_total", {"action": action, "result": result}, {"action": COMMAND_ACTIONS, "result": COMMAND_RESULTS})

    def observe_recording_command(self, action: str, result: str) -> None:
        self._increment(
            "alana_recording_commands_total",
            {"action": action, "result": result},
            {"action": RECORDING_COMMAND_ACTIONS, "result": RECORDING_COMMAND_RESULTS},
        )

    def observe_mcp_auth(self, result: str) -> None:
        normalized = result if result in MCP_AUTH_RESULTS else "other"
        self._increment("alana_mcp_auth_total", {"result": normalized}, {"result": MCP_AUTH_RESULTS})

    def observe_mcp_tool_call(self, tool: str, result: str) -> None:
        normalized_tool = tool if tool in MCP_TOOL_NAMES else "other"
        normalized_result = result if result in MCP_TOOL_RESULTS else "other"
        self._increment(
            "alana_mcp_tool_calls_total",
            {"tool": normalized_tool, "result": normalized_result},
            {"tool": MCP_TOOL_NAMES, "result": MCP_TOOL_RESULTS},
        )

    def observe_mcp_oauth(self, step: str, result: str) -> None:
        normalized_step = step if step in MCP_OAUTH_STEPS else "other"
        normalized_result = result if result in MCP_OAUTH_RESULTS else "other"
        self._increment(
            "alana_mcp_oauth_total",
            {"step": normalized_step, "result": normalized_result},
            {"step": MCP_OAUTH_STEPS, "result": MCP_OAUTH_RESULTS},
        )

    def observe_reconcile(self, result: str) -> None:
        self._increment("alana_reconcile_cycles_total", {"result": result}, {"result": RECONCILE_RESULTS})

    def observe_preparation(self, result: str) -> None:
        self._increment(
            "alana_filler_preparations_total",
            {"result": result},
            {"result": PREPARATION_RESULTS},
        )

    def observe_profile_binding(self, operation: str, result: str) -> None:
        self._increment(
            "alana_filler_profile_bindings_total",
            {"operation": operation, "result": result},
            {"operation": PROFILE_BINDING_OPERATIONS, "result": PROFILE_BINDING_RESULTS},
        )

    def observe_destination(self, action: str, result: str) -> None:
        self._increment(
            "alana_destination_operations_total",
            {"action": action, "result": result},
            {"action": DESTINATION_ACTIONS, "result": DESTINATION_RESULTS},
        )

    def observe_unrecognized(self, boundary: str, kind: str) -> None:
        self._increment(
            "alana_unrecognized_input_total",
            {"boundary": boundary, "kind": kind},
            {"boundary": UNRECOGNIZED_BOUNDARIES, "kind": UNRECOGNIZED_KINDS},
        )

    @staticmethod
    def _gauge(lines: list[str], name: str, help_text: str, value: float | int, labels: dict[str, str] | None = None) -> None:
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge", f"{name}{_labels(labels or {})} {value}"))

    @staticmethod
    def _render_histogram(lines: list[str], name: str, help_text: str, labels: dict[str, str], histogram: dict[str, object]) -> None:
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} histogram"))
        buckets = histogram.get("buckets", {})
        assert isinstance(buckets, dict)
        for boundary in HISTOGRAM_BUCKETS:
            lines.append(f'{name}_bucket{_labels({**labels, "le": str(boundary)})} {int(buckets.get(str(boundary), 0))}')
        lines.append(f'{name}_bucket{_labels({**labels, "le": "+Inf"})} {int(histogram.get("count", 0))}')
        lines.append(f'{name}_sum{_labels(labels)} {float(histogram.get("sum", 0.0)):.9g}')
        lines.append(f'{name}_count{_labels(labels)} {int(histogram.get("count", 0))}')

    def _render_loudness(self, lines: list[str]) -> None:
        enabled = os.environ.get("ALANA_PROCESSED_AUDIO", "on") != "off"
        self._gauge(lines, "alana_audio_processing_enabled", "Whether every encoder applies the 48 kHz loudness chain.", int(enabled))
        if not enabled:
            return
        for name, help_text, default in (
            ("ALANA_LOUDNESS_TARGET", "Configured programme loudness target in LUFS.", "-16"),
            ("ALANA_TRUE_PEAK_CEILING", "Configured true-peak ceiling in dBTP.", "-1"),
        ):
            value = _finite(os.environ.get(name, "") or default)
            if value is not None:
                metric = "alana_audio_loudness_target_lufs" if name == "ALANA_LOUDNESS_TARGET" else "alana_audio_true_peak_ceiling_dbtp"
                self._gauge(lines, metric, help_text, value)
        try:
            paths = sorted(self.loudness_dir.glob("*.json"))
        except OSError:
            paths = []
        for path in paths:
            output = path.stem
            if not LOUDNESS_OUTPUT.fullmatch(output):
                continue
            state = _read_loudness_state(path)
            values = _mapping(state.get("values"))
            for window in LOUDNESS_WINDOWS:
                value = _finite(values.get(window))
                if value is not None:
                    self._gauge(lines, "alana_audio_loudness_lufs", "Measured EBU R128 loudness of each output's processed audio by bounded window.", value, {"output": output, "window": window})
            true_peak = _finite(values.get("true_peak"))
            if true_peak is not None:
                self._gauge(lines, "alana_audio_true_peak_dbtp", "Highest true peak of each output's processed audio since it started.", true_peak, {"output": output})
            updated = _finite(state.get("updated"))
            if updated is not None:
                self._gauge(lines, "alana_audio_loudness_updated_timestamp_seconds", "Unix time of each output's latest loudness measurement.", f"{updated:.6f}", {"output": output})

    def render(self, snapshot: dict[str, object]) -> str:
        lines: list[str] = []
        version = os.environ.get("ALANA_BUILD_VERSION", "dev")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", version):
            version = "unknown"
        self._gauge(lines, "alana_service_info", "Alana service, runtime, and build identity.", 1, {"runtime": "python", "service": "alana", "version": version})
        self._gauge(lines, "alana_process_start_time_seconds", "Unix time when the Alana control process started.", f"{self.started_at:.6f}")
        try:
            resident_pages = int(Path("/proc/self/statm").read_text(encoding="utf-8").split()[1])
            resident = resident_pages * os.sysconf("SC_PAGE_SIZE")
        except (FileNotFoundError, OSError, ValueError, IndexError):
            resident = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1024 if os.uname().sysname != "Darwin" else 1)
        self._gauge(lines, "alana_process_resident_memory_bytes", "Resident memory used by the Alana control process.", resident)

        with self.lock:
            counters = dict(self.counters)
            histograms = {key: json.loads(json.dumps(value)) for key, value in self.histograms.items()}
        counter_help = {
            "alana_http_requests_total": "Control HTTP requests by bounded route and outcome.",
            "alana_dependency_operations_total": "Croccante control operations by bounded outcome.",
            "alana_lifecycle_commands_total": "Lifecycle commands by bounded action and result.",
            "alana_recording_commands_total": "Recording commands by bounded action and result.",
            "alana_mcp_auth_total": "MCP endpoint authorization decisions by bounded result.",
            "alana_mcp_tool_calls_total": "MCP read tool calls by bounded tool and result.",
            "alana_mcp_oauth_total": "MCP sign-in proxy steps by bounded step and result.",
            "alana_reconcile_cycles_total": "Lifecycle reconciliation cycles by result.",
            "alana_filler_preparations_total": "Filler preparation and reconciliation outcomes.",
            "alana_filler_profile_bindings_total": "Filler readiness checks against the effective live profile, by bounded operation and result.",
            "alana_destination_operations_total": "Destination validation and reload outcomes.",
            "alana_unrecognized_input_total": "Inputs ignored because Alana does not recognize them, by bounded boundary and kind.",
        }
        for (name, label_pairs), value in sorted(counters.items()):
            lines.extend((f"# HELP {name} {counter_help[name]}", f"# TYPE {name} counter", f"{name}{_labels(dict(label_pairs))} {value}"))
        histogram_help = {
            "alana_http_request_duration_seconds": "Control HTTP request duration.",
            "alana_dependency_duration_seconds": "Croccante control operation duration.",
        }
        for (name, label_pairs), histogram in sorted(histograms.items()):
            self._render_histogram(lines, name, histogram_help[name], dict(label_pairs), histogram)

        actual = str(snapshot.get("actualState") or "unknown")
        actual = actual if actual in LIFECYCLE_STATES else "unknown"
        for state in LIFECYCLE_STATES:
            self._gauge(lines, "alana_lifecycle_state", "Current lifecycle state as a bounded one-hot gauge.", int(state == actual), {"state": state})
        self._gauge(lines, "alana_pipeline_process_healthy", "Whether the supervised pipeline process is alive.", int(bool(snapshot.get("pipelineProcessHealthy"))))
        self._gauge(lines, "alana_browser_healthy", "Whether the Chromium capture process is alive.", int(bool(snapshot.get("browserHealthy"))))
        rtmp = snapshot.get("rtmpHealth") if isinstance(snapshot.get("rtmpHealth"), list) else []
        self._gauge(lines, "alana_rtmp_outputs_configured", "Configured RTMP output count.", len(rtmp))
        self._gauge(lines, "alana_rtmp_outputs_healthy", "RTMP outputs with a live encoder process.", sum(1 for leg in rtmp if isinstance(leg, dict) and leg.get("processHealthy")))
        self._gauge(lines, "alana_rtmp_outputs_progressing", "RTMP outputs reporting frame progress.", sum(1 for leg in rtmp if isinstance(leg, dict) and leg.get("progressing")))
        self._gauge(lines, "alana_livekit_enabled", "Whether the LiveKit output is configured.", int(bool(snapshot.get("livekitEnabled"))))
        livekit_healthy = snapshot.get("livekitHealthy")
        self._gauge(lines, "alana_livekit_healthy", "Whether the configured LiveKit output is healthy.", int(bool(livekit_healthy)))
        active_filler = snapshot.get("activeFiller")
        pending_filler = snapshot.get("pendingFiller")
        self._gauge(lines, "alana_filler_active", "Whether the current session is bound to a filler version.", int(isinstance(active_filler, dict)))
        self._gauge(lines, "alana_filler_pending", "Whether a next-session filler version is configured.", int(isinstance(pending_filler, dict)))
        self._gauge(
            lines,
            "alana_filler_pending_ready",
            "Whether the configured next-session filler version is acknowledged ready.",
            int(isinstance(pending_filler, dict) and pending_filler.get("ready") is True),
        )
        # An absent or unknown state reads as none of the two: nothing is invented for it.
        live_profile_state = str(snapshot.get("liveProfileState") or "")
        for state in LIVE_PROFILE_STATES:
            self._gauge(
                lines,
                "alana_live_profile_state",
                "Effective live-profile publication as a bounded one-hot gauge.",
                int(state == live_profile_state),
                {"state": state},
            )
        active_destinations = snapshot.get("activeDestinations")
        pending_destinations = snapshot.get("pendingDestinations")
        self._gauge(
            lines,
            "alana_destinations_active",
            "Opaque destinations bound to the active broadcast.",
            int(active_destinations.get("count", 0))
            if isinstance(active_destinations, dict)
            else 0,
        )
        self._gauge(
            lines,
            "alana_destinations_pending",
            "Opaque destinations in the validated next selection.",
            int(pending_destinations.get("count", 0))
            if isinstance(pending_destinations, dict)
            else 0,
        )

        recording = snapshot.get("recording")
        recording = recording if isinstance(recording, dict) else {}
        recording_state = str(recording.get("state") or "unknown")
        if recording_state not in RECORDING_STATES:
            recording_state = "unknown"
        for state in RECORDING_STATES:
            self._gauge(
                lines,
                "alana_recording_state",
                "Current recording lifecycle state as a bounded one-hot gauge.",
                int(state == recording_state),
                {"state": state},
            )
        for name, help_text, key in (
            ("alana_recording_segments", "Durable segments in the current recording manifest.", "segmentCount"),
            ("alana_recording_bytes", "Durable segment bytes in the current recording.", "bytes"),
            ("alana_recording_duration_seconds", "Verified media duration in the current recording.", "durationSeconds"),
            ("alana_recording_dropped_frames", "Dropped frames reported by the current recorder.", "droppedFrames"),
            ("alana_recording_final_bytes", "Bytes in the verified final artifact.", "finalBytes"),
        ):
            try:
                value = max(0.0, float(recording.get(key, 0)))
            except (TypeError, ValueError):
                value = 0
            self._gauge(lines, name, help_text, value)
        for name, help_text, key in (
            ("alana_recording_errors_total", "Bounded recorder errors in the current operation.", "errors"),
            ("alana_recording_restarts_total", "Recorder capture restarts in the current operation.", "restarts"),
        ):
            try:
                value = max(0, int(recording.get(key, 0)))
            except (TypeError, ValueError):
                value = 0
            lines.extend(
                (
                    f"# HELP {name} {help_text}",
                    f"# TYPE {name} counter",
                    f"{name} {value}",
                )
            )
        self._gauge(
            lines,
            "alana_recording_final_artifact_verified",
            "Whether finalization produced a verified playable MP4.",
            int(recording.get("finalizationState") == "verified"),
        )
        disk = recording.get("disk")
        disk = disk if isinstance(disk, dict) else {}
        for name, help_text, key in (
            ("alana_recording_disk_free_bytes", "Free bytes on the recording filesystem.", "freeBytes"),
            ("alana_recording_disk_usage_bytes", "Bytes retained under the recording root.", "usageBytes"),
            ("alana_recording_disk_quota_bytes", "Configured retained-recording byte quota.", "quotaBytes"),
            ("alana_recording_disk_minimum_free_bytes", "Configured minimum free-space reserve.", "minFreeBytes"),
        ):
            try:
                value = max(0, int(disk.get(key, 0)))
            except (TypeError, ValueError):
                value = 0
            self._gauge(lines, name, help_text, value)

        with _runtime_lock(self.runtime_path):
            runtime = _read_runtime_state(self.runtime_path)
        for key, value in sorted(_mapping(runtime.get("restarts")).items(), key=lambda item: str(item[0])):
            if not isinstance(key, str) or "|" not in key:
                continue
            leg, reason = key.split("|", 1)
            if leg not in RUNTIME_LEGS or reason not in RESTART_REASONS:
                continue
            try:
                count = max(0, int(value))
            except (TypeError, ValueError):
                continue
            lines.extend(("# HELP alana_stream_restarts_total Streaming supervisor restarts by bounded leg and reason.", "# TYPE alana_stream_restarts_total counter", f'alana_stream_restarts_total{_labels({"leg": leg, "reason": reason})} {count}'))
        for leg, value in sorted(_mapping(runtime.get("stalls")).items(), key=lambda item: str(item[0])):
            if leg not in RUNTIME_LEGS:
                continue
            try:
                count = max(0, int(value))
            except (TypeError, ValueError):
                continue
            lines.extend(("# HELP alana_stream_stalls_total Detected streaming stalls by bounded leg.", "# TYPE alana_stream_stalls_total counter", f'alana_stream_stalls_total{_labels({"leg": leg})} {count}'))
        for leg, value in sorted(_mapping(runtime.get("fallbacks")).items(), key=lambda item: str(item[0])):
            if leg not in RUNTIME_LEGS:
                continue
            try:
                count = max(0, int(value))
            except (TypeError, ValueError):
                continue
            lines.extend(("# HELP alana_software_fallbacks_total Explicit software encoder fallbacks by bounded leg.", "# TYPE alana_software_fallbacks_total counter", f'alana_software_fallbacks_total{_labels({"leg": leg})} {count}'))
        for leg, histogram in sorted(_mapping(runtime.get("backoff")).items(), key=lambda item: str(item[0])):
            if leg in RUNTIME_LEGS and isinstance(histogram, dict):
                self._render_histogram(lines, "alana_restart_backoff_seconds", "Configured restart backoff observed by bounded leg.", {"leg": leg}, histogram)
        self._render_loudness(lines)
        metadata: set[str] = set()
        output: list[str] = []
        for line in lines:
            if line.startswith(("# HELP ", "# TYPE ")):
                if line in metadata:
                    continue
                metadata.add(line)
            output.append(line)
        return "\n".join(output) + "\n"


def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[0] != "loudness-monitor":
        raise SystemExit("usage: alana_metrics.py loudness-monitor PATH [PATH ...]")
    paths = tuple(Path(value) for value in argv[1:])
    monitor_loudness(io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace"), paths if len(paths) > 1 else paths[0])


if __name__ == "__main__":
    main(sys.argv[1:])
