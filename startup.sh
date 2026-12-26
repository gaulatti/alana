#!/bin/bash
set -uo pipefail
shopt -s extglob

CHANNEL_BROWSER_URL="${CHANNEL_BROWSER_URL:-}"
PROGRAM_ID="${PROGRAM_ID:-}"
DISPLAY_NUM="${DISPLAY_NUM:-:98}"
# Render slot (condell_render.slot_environment): one per concurrent condell render. Slot 0, the
# default, keeps the single-render layout (/tmp, :98, stream_out, 9222); slot k moves every
# per-render file, the display, the audio sink, the DevTools port and the fan-out ports.
ALANA_SLOT="${ALANA_SLOT:-0}"
SLOT_DIR="${ALANA_SLOT_DIR:-/tmp}"
PULSE_SINK_NAME="${PULSE_SINK_NAME:-stream_out}"
CHROME_DEVTOOLS_PORT="${CHROME_DEVTOOLS_PORT:-9222}"
RESOLUTION="${RESOLUTION:-1920x1080}"
WINDOW_SIZE="${WINDOW_SIZE:-${RESOLUTION}}"
FPS="${FPS:-30}"
DRAW_MOUSE="${DRAW_MOUSE:-0}"
VIDEO_BITRATE="${VIDEO_BITRATE:-6000k}"
VIDEO_MAXRATE="${VIDEO_MAXRATE:-6000k}"
VIDEO_BUFSIZE="${VIDEO_BUFSIZE:-12000k}"
X264_PRESET="${X264_PRESET:-veryfast}"
GOP_SIZE="${GOP_SIZE:-60}"
AUDIO_BITRATE="${AUDIO_BITRATE:-128k}"
VIDEO_ENCODER="${VIDEO_ENCODER:-libx264}"
VAAPI_DEVICE="${VAAPI_DEVICE:-}"
VAAPI_DRIVER="${VAAPI_DRIVER:-}"
RTMP_OUTPUTS="${RTMP_OUTPUTS:-}"
# RTMP_FANOUT=1 (default): one program encoder feeds every RTMP output through
# loopback MPEG-TS, and each output is a stream copy (alana#42). 0 restores one
# full encoder per output.
RTMP_FANOUT="${RTMP_FANOUT:-1}"
RTMP_FANOUT_BASE_PORT="${RTMP_FANOUT_BASE_PORT:-23000}"
PROGRAM_ENCODER_PID_FILE=${SLOT_DIR}/program-encoder.pid
PROGRAM_ENCODER_PROGRESS=${SLOT_DIR}/program-encoder-progress.txt
# TAPE_MODE=1 runs the program output privately: no RTMP or LiveKit publishers.
TAPE_MODE="${TAPE_MODE:-0}"
YOUTUBE_RTMP_URL="rtmp://a.rtmp.youtube.com/live2"
LIVEKIT_ENABLED="${LIVEKIT_ENABLED:-0}"
LIVEKIT_URL="${LIVEKIT_URL:-}"
LIVEKIT_API_KEY="${LIVEKIT_API_KEY:-}"
LIVEKIT_API_SECRET="${LIVEKIT_API_SECRET:-}"
LIVEKIT_ROOM="${LIVEKIT_ROOM:-}"
LIVEKIT_IDENTITY="${LIVEKIT_IDENTITY:-program-feed-${PROGRAM_ID}}"
LIVEKIT_METADATA="${LIVEKIT_METADATA:-{\"role\":\"program-feed\",\"programId\":\"${PROGRAM_ID}\"}}"
STALL_TIMEOUT="${STALL_TIMEOUT:-30}"
RESTART_BACKOFF="${RESTART_BACKOFF:-5}"
MAX_BACKOFF="${MAX_BACKOFF:-60}"
HEALTHY_RESET_SECONDS="${HEALTHY_RESET_SECONDS:-60}"
ALLOW_SOFTWARE_FALLBACK="${ALLOW_SOFTWARE_FALLBACK:-0}"
BROWSER_WAIT_FOR_URL="${BROWSER_WAIT_FOR_URL:-1}"
BROWSER_PID_FILE=${SLOT_DIR}/channel-browser.pid
LIVEKIT_PID_FILE=${SLOT_DIR}/livekit.pid
# The LiveKit encoder and publisher pids, so a supervisor can stop them even when
# livekit_once itself was killed (SIGKILL skips its trap).
LIVEKIT_CHILDREN_FILE=${SLOT_DIR}/livekit-children.pids
LIVEKIT_PROGRESS=${SLOT_DIR}/livekit-progress.txt
LIVEKIT_VIDEO_SOCKET=${SLOT_DIR}/alana-program-video.sock
LIVEKIT_AUDIO_SOCKET=${SLOT_DIR}/alana-program-audio.sock
# ALANA_PROCESSED_AUDIO=on (default): every encoder applies audio_chain.py's one
# 48 kHz loudness chain to its own input. off is the kill switch to raw audio.
ALANA_PROCESSED_AUDIO="${ALANA_PROCESSED_AUDIO:-on}"
LOUDNESS_DIR="$(dirname "${ALANA_RUNTIME_METRICS_FILE:-/run/alana/runtime-metrics.json}")/loudness"
[ "${ALANA_SLOT}" = 0 ] || LOUDNESS_DIR="${LOUDNESS_DIR}/slot-${ALANA_SLOT}"

# shellcheck source=validate-config.sh
source /usr/local/bin/validate-config.sh
# validate-config.sh is also executable on its own and enables errexit there.
# Supervisors must inspect child exit codes instead of inheriting that option.
set +e

background_pids=()
metric_event() { /usr/local/bin/metrics-event.py "$@" >/dev/null 2>&1 || true; }
stop_pid_file() {
    [ -s "$1" ] || return 0
    pid=$(cat "$1" 2>/dev/null || true)
    if [ -n "${pid}" ]; then kill "${pid}" 2>/dev/null || true; fi
    unlink "$1" 2>/dev/null || true
}
# SIGKILL also ends a stopped process, so a frozen encoder cannot outlive its leg
# and keep the sockets that the next attempt must listen on.
stop_livekit_children() {
    local child
    [ -s "${LIVEKIT_CHILDREN_FILE}" ] || return 0
    while read -r child; do [ -n "${child}" ] && kill -9 "${child}" 2>/dev/null; done <"${LIVEKIT_CHILDREN_FILE}"
    unlink "${LIVEKIT_CHILDREN_FILE}" 2>/dev/null || true
    rm -f -- "${LIVEKIT_VIDEO_SOCKET}" "${LIVEKIT_AUDIO_SOCKET}"
}
cleanup() {
    trap - EXIT INT TERM
    for pid in "${background_pids[@]:-}"; do kill "${pid}" 2>/dev/null || true; done
    stop_pid_file "${BROWSER_PID_FILE}"
    stop_pid_file "${LIVEKIT_PID_FILE}"
    stop_pid_file "${PROGRAM_ENCODER_PID_FILE}"
    stop_livekit_children
    for path in "${SLOT_DIR}"/rtmp-*.pid; do [ -e "${path}" ] && stop_pid_file "${path}"; done
    kill "${XVFB_PID:-}" 2>/dev/null || true
    wait 2>/dev/null || true
    rm -f -- "${LIVEKIT_VIDEO_SOCKET}" "${LIVEKIT_AUDIO_SOCKET}"
    [ "${ALANA_PROCESSED_AUDIO}" = off ] || rm -f "${LOUDNESS_DIR}"/rtmp-*.json "${LOUDNESS_DIR}/livekit.json" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

get_pulse_socket() { pactl info 2>/dev/null | sed -n 's/Server String: //p'; }
get_rtmp_outputs() {
    if [ -n "${RTMP_OUTPUTS}" ]; then
        printf '%s\n' "${RTMP_OUTPUTS}" | tr ',[:space:]' '\n' | sed '/^$/d'
    else
        printf '%s/%s\n' "${YOUTUBE_RTMP_URL}" "${YOUTUBE_STREAM_KEY}"
    fi
}

# Idle: a render runtime started without an order, a program or a source serves
# its control API only (condell render role); control-server.py starts this
# script again with the order's environment.
if [ -z "${PROGRAM_ID}" ] && [ -z "${CHANNEL_BROWSER_URL}" ] && [ -z "${RTMP_OUTPUTS}" ]; then
    echo "[startup] idle: no order and no program" >&2
    while true; do sleep 60; done
fi

mkdir -p /run/dbus /tmp/runtime-root "${SLOT_DIR}"
chmod 700 /tmp/runtime-root
export XDG_RUNTIME_DIR=/tmp/runtime-root
dbus-daemon --system --fork 2>/dev/null || true
pulseaudio --start --exit-idle-time=-1 --log-target=file:/tmp/pulseaudio.log 2>/dev/null || true
for _ in 1 2 3 4 5; do pactl info >/dev/null 2>&1 && break; sleep 1; done
# One PulseAudio daemon serves every slot; each slot plays into and captures its own null sink.
ensure_sink() {
    grep -qx "${PULSE_SINK_NAME}" < <(pactl list short sinks 2>/dev/null | cut -f2) \
        || pactl load-module module-null-sink sink_name="${PULSE_SINK_NAME}" sink_properties=device.description="${PULSE_SINK_NAME}" >/dev/null 2>&1 || true
    [ "${ALANA_SLOT}" != 0 ] || pactl set-default-sink "${PULSE_SINK_NAME}" 2>/dev/null || true
}
ensure_sink

Xvfb "${DISPLAY_NUM}" -screen 0 "${RESOLUTION}x24" +extension RANDR +extension MIT-SHM +extension XINERAMA >"${SLOT_DIR}/xvfb.log" 2>&1 &
XVFB_PID=$!
export DISPLAY="${DISPLAY_NUM}"
until xdpyinfo >/dev/null 2>&1; do sleep 0.2; done

launch_browser() {
    local browser_binary
    local -a flags chrome_env extra_flags
    browser_binary="${BROWSER_BINARY:-}"
    [ -n "${browser_binary}" ] || browser_binary=$(command -v chromium || command -v chromium-browser || command -v google-chrome || true)
    [ -n "${browser_binary}" ] || { echo "[browser] Chromium unavailable" >&2; return 1; }
    stop_pid_file "${BROWSER_PID_FILE}"
    [ "${BROWSER_WAIT_FOR_URL}" != 1 ] || until curl -fsS --max-time 3 -o /dev/null "${CHANNEL_BROWSER_URL}" >/dev/null 2>&1; do sleep 2; done
    flags=(--no-sandbox --disable-background-networking --disable-default-apps --disable-renderer-backgrounding --disable-sync --hide-scrollbars --incognito --kiosk --no-first-run --test-type --autoplay-policy=no-user-gesture-required)
    chrome_env=(DISPLAY="${DISPLAY_NUM}" GTK_A11Y=none PULSE_SINK="${PULSE_SINK_NAME}")
    [ "${DISABLE_CHROME_GPU:-0}" = 1 ] && flags+=(--disable-gpu)
    [ "${CHROME_DISABLE_DEV_SHM_USAGE:-0}" = 1 ] && flags+=(--disable-dev-shm-usage)
    [ "${CHROME_SOFTWARE_GL:-0}" = 1 ] && chrome_env+=(LIBGL_ALWAYS_SOFTWARE=1)
    if [ "${CHROME_ENABLE_PERF_FLAGS:-0}" = 1 ]; then
        flags+=(--disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-frame-rate-limit --disable-gpu-vsync --enable-gpu-rasterization --enable-zero-copy --ignore-gpu-blocklist)
    fi
    # CHROME_GPU_RENDER=virtualgl draws the page on the GPU. Xvfb has no GPU, so Chromium on it
    # composites with llvmpipe on one thread, which a full-screen transition at 1080p outruns
    # (helix, 2026-12-25: that thread at 73% of a core on a static scene). VirtualGL sends
    # Chromium's GL to the card through EGL and copies each frame back to the X window, which
    # x11grab captures as before. Measured in this image on helix's RTX 4060 with an animated
    # 1080p page: 34 fps with the compositor thread at 82% in software, a steady 60 fps at half
    # the CPU through VirtualGL. Chromium's own ANGLE-on-Vulkan path reached the card too but
    # presented to Xvfb at 8 to 12 fps. With no usable EGL device the page is drawn in software.
    local -a launcher=()
    if [ "${CHROME_GPU_RENDER:-off}" = virtualgl ] && [ "${DISABLE_CHROME_GPU:-0}" != 1 ]; then
        if "${VGL_EGLINFO:-/opt/VirtualGL/bin/eglinfo}" "${CHROME_GPU_DEVICE:-egl0}" >/dev/null 2>&1; then
            launcher=(vglrun -d "${CHROME_GPU_DEVICE:-egl0}")
            flags+=(--use-gl=angle --use-angle=gl --ignore-gpu-blocklist --enable-gpu-rasterization --disable-gpu-sandbox)
            echo "[browser] drawing on the GPU (${CHROME_GPU_DEVICE:-egl0}) through VirtualGL" >&2
        else
            echo "[browser] no usable GPU for drawing (${CHROME_GPU_DEVICE:-egl0}); drawing in software" >&2
            metric_event fallback browser
        fi
    fi
    if [ -n "${CHROME_EXTRA_FLAGS:-}" ]; then
        # shellcheck disable=SC2206
        extra_flags=(${CHROME_EXTRA_FLAGS//--remote-debugging-port=+([0-9])/--remote-debugging-port=${CHROME_DEVTOOLS_PORT}})
        flags+=("${extra_flags[@]}")
    fi
    # A page with a renderer key (CHANNEL_BROWSER_KEY, an Alcántara program page: its guests on a call) is
    # opened through an owner-only local file that redirects to `<url>#key=<key>`, so the key is never in
    # Chromium's argv (/proc/<pid>/cmdline is world-readable). The page moves it to its session storage.
    local target="${CHANNEL_BROWSER_URL}"
    if [ -n "${CHANNEL_BROWSER_KEY:-}" ]; then
        if (umask 077; python3 -c 'import json, os, sys
target = os.environ["CHANNEL_BROWSER_URL"] + "#key=" + os.environ["CHANNEL_BROWSER_KEY"]
sys.stdout.write("<!doctype html><meta charset=\"utf-8\"><script>location.replace(" + json.dumps(target).replace("<", "\\u003c") + ")</script>\n")' >"${SLOT_DIR}/open.html"); then
            target="file://${SLOT_DIR}/open.html"
        else
            echo "[browser] the keyed page could not be prepared; opening it without its key" >&2
        fi
    fi
    # With no window manager Chromium opens at +10,+10 unless placed, which would
    # shift the captured page and lose its right and bottom edges (alana#41).
    # Chromium diagnostics can repeat a renderer URL that contains credentials.
    env "${chrome_env[@]}" "${launcher[@]}" "${browser_binary}" "${flags[@]}" --window-position=0,0 --window-size="${WINDOW_SIZE/x/,}" --user-data-dir="${SLOT_DIR}/chrome-profile" "${target}" >/dev/null 2>&1 &
    echo $! >"${BROWSER_PID_FILE}"
}
launch_browser
sleep 5

stall_watchdog() {
    pid=$1 progress=$2 label=$3 last=0 advanced=$(date +%s)
    while kill -0 "${pid}" 2>/dev/null; do
        sleep 5
        frame=$(grep '^frame=' "${progress}" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '[:space:]')
        if [ -n "${frame}" ] && [ "${frame}" != "${last}" ]; then last="${frame}"; advanced=$(date +%s); fi
        if [ $(( $(date +%s) - advanced )) -ge "${STALL_TIMEOUT}" ]; then
            echo "[${label}] stalled; restarting" >&2
            metric_event stall "${label%%-*}"
            kill -9 "${pid}" 2>/dev/null || true
            return
        fi
    done
}

# Sets AUDIO_IN for one encoder: the raw PulseAudio map with the kill switch off,
# otherwise the shared chain from input 1 to [aout]. Its meter writes ebur128
# metadata to stderr, which loudness_monitor turns into that output's metric.
audio_input_args() {
    if [ "${ALANA_PROCESSED_AUDIO}" = off ]; then
        AUDIO_IN=(-map 1:a:0); AUDIO_RATE=44100
    else
        AUDIO_IN=(-filter_complex "$(python3 /usr/local/bin/audio_chain.py filter 1:a:0 aout)" -map '[aout]'); AUDIO_RATE=48000
    fi
}
loudness_monitor() { python3 /usr/local/bin/alana_metrics.py loudness-monitor "${LOUDNESS_DIR}/$1.json" >/dev/null 2>&1; }

video_args() {
    local selected_encoder=$1 render_node
    case "${selected_encoder}" in
        h264_nvenc) VIDEO_ARGS=(-c:v h264_nvenc -preset p4 -tune ll -b:v "${VIDEO_BITRATE}" -maxrate "${VIDEO_MAXRATE}" -bufsize "${VIDEO_BUFSIZE}" -g "${GOP_SIZE}") ;;
        h264_vaapi)
            render_node="${VAAPI_DEVICE:-$(find /dev/dri -maxdepth 1 -name 'renderD*' -print -quit 2>/dev/null || true)}"
            [ -n "${render_node}" ] || return 1
            VIDEO_ARGS=(-vaapi_device "${render_node}" -vf "format=nv12,hwupload" -c:v h264_vaapi -b:v "${VIDEO_BITRATE}" -maxrate "${VIDEO_MAXRATE}" -bufsize "${VIDEO_BUFSIZE}" -g "${GOP_SIZE}")
            ;;
        libx264) VIDEO_ARGS=(-c:v libx264 -preset "${X264_PRESET}" -tune zerolatency -b:v "${VIDEO_BITRATE}" -maxrate "${VIDEO_MAXRATE}" -bufsize "${VIDEO_BUFSIZE}" -g "${GOP_SIZE}" -sc_threshold 0) ;;
        *) return 1 ;;
    esac
}

fanout_port() { echo $((RTMP_FANOUT_BASE_PORT + $1)); }

# One capture, one audio chain and one H.264 + AAC encode for every RTMP output,
# written as MPEG-TS to one loopback UDP port per output. Unconnected UDP sends
# never block or fail when an output's reader is gone, so one dead output
# cannot stall the encoder or the others.
program_encoder_supervisor() (
    local count=$1 selected_encoder=$2 backoff="${RESTART_BACKOFF}"
    local encoder_child encoder_watcher started code duration index slaves loudness_paths
    trap 'kill "${encoder_child:-}" "${encoder_watcher:-}" 2>/dev/null || true; unlink "${PROGRAM_ENCODER_PID_FILE}" 2>/dev/null || true' EXIT INT TERM
    while true; do
        if ! video_args "${selected_encoder}"; then
            if [ "${ALLOW_SOFTWARE_FALLBACK}" = 1 ] && [ "${selected_encoder}" != libx264 ]; then
                echo "[program-encoder] explicit software fallback" >&2; metric_event fallback rtmp; selected_encoder=libx264; continue
            fi
            metric_event restart rtmp encoder_unavailable "${MAX_BACKOFF}"
            echo "[program-encoder] encoder unavailable" >&2; sleep "${MAX_BACKOFF}"; continue
        fi
        unlink "${PROGRAM_ENCODER_PROGRESS}" 2>/dev/null || true
        started=$(date +%s)
        audio_input_args
        slaves=""; loudness_paths=()
        for index in $(seq 1 "${count}"); do
            slaves+="${slaves:+|}[f=mpegts:onfail=ignore]udp://127.0.0.1:$(fanout_port "${index}")?pkt_size=1316"
            loudness_paths+=("${LOUDNESS_DIR}/rtmp-${index}.json")
        done
        # Same shared-wallclock timestamps as the per-output encoder below.
        encoder_command=(ffmpeg -hide_banner -loglevel quiet -copyts -thread_queue_size 1024
            -f x11grab -draw_mouse "${DRAW_MOUSE}" -video_size "${RESOLUTION}" -framerate "${FPS}" -i "${DISPLAY_NUM}"
            -thread_queue_size 1024 -f pulse -i "${PULSE_SINK_NAME}.monitor" -map 0:v:0 "${AUDIO_IN[@]}" "${VIDEO_ARGS[@]}"
            -c:a aac -b:a "${AUDIO_BITRATE}" -ar "${AUDIO_RATE}" -ac 2 -avoid_negative_ts make_zero -f tee -progress "${PROGRAM_ENCODER_PROGRESS}" "${slaves}")
        if [ "${ALANA_PROCESSED_AUDIO}" = off ]; then
            env PULSE_SERVER="$(get_pulse_socket)" LIBVA_DRIVER_NAME="${VAAPI_DRIVER}" "${encoder_command[@]}" >/dev/null 2>&1 &
        else
            # Metered once here; every rtmp-N output reports the same programme loudness.
            env PULSE_SERVER="$(get_pulse_socket)" LIBVA_DRIVER_NAME="${VAAPI_DRIVER}" "${encoder_command[@]}" >/dev/null 2> >(python3 /usr/local/bin/alana_metrics.py loudness-monitor "${loudness_paths[@]}" >/dev/null 2>&1) &
        fi
        encoder_child=$!; echo "${encoder_child}" >"${PROGRAM_ENCODER_PID_FILE}"
        stall_watchdog "${encoder_child}" "${PROGRAM_ENCODER_PROGRESS}" "rtmp-encoder" & encoder_watcher=$!
        wait "${encoder_child}" 2>/dev/null; code=$?; kill "${encoder_watcher}" 2>/dev/null || true; unlink "${PROGRAM_ENCODER_PID_FILE}" 2>/dev/null || true
        duration=$(( $(date +%s) - started ))
        metric_event restart rtmp exit "${backoff}"
        echo "[program-encoder] exited code=${code} duration=${duration}s retry=${backoff}s" >&2
        if [ "${ALLOW_SOFTWARE_FALLBACK}" = 1 ] && [ "${selected_encoder}" != libx264 ] && [ "${duration}" -lt "${HEALTHY_RESET_SECONDS}" ]; then
            echo "[program-encoder] explicit software fallback after encoder failure" >&2
            metric_event fallback rtmp
            selected_encoder=libx264
        fi
        [ "${duration}" -ge "${HEALTHY_RESET_SECONDS}" ] && backoff="${RESTART_BACKOFF}"
        sleep "${backoff}"; backoff=$((backoff * 2)); [ "${backoff}" -gt "${MAX_BACKOFF}" ] && backoff="${MAX_BACKOFF}"
    done
)

rtmp_supervisor() (
    local index=$1 output=$2 selected_encoder=$3 backoff="${RESTART_BACKOFF}"
    local pid_file progress rtmp_child rtmp_watcher started code duration placeholder
    pid_file="${SLOT_DIR}/rtmp-${index}.pid"; progress="${SLOT_DIR}/rtmp-progress-${index}.txt"
    # condell v1: no key in a process argv (/proc/<pid>/cmdline is world-readable). ffmpeg gets a loopback
    # placeholder; destination_url_shim.so swaps in ALANA_DESTINATION_URL, which lives only in ffmpeg's
    # environment (readable by its owner and root), at libavformat's I/O boundary.
    placeholder="rtmp://127.0.0.1:1/alana-destination/${index}"
    export ALANA_DESTINATION_URL="${output}" LD_PRELOAD="${ALANA_DESTINATION_SHIM:-/usr/local/lib/alana-destination-shim.so}"
    trap 'kill "${rtmp_child:-}" "${rtmp_watcher:-}" 2>/dev/null || true; unlink "${pid_file}" 2>/dev/null || true' EXIT INT TERM
    while true; do
        if [ "${RTMP_FANOUT}" != 0 ]; then
            unlink "${progress}" 2>/dev/null || true
            started=$(date +%s)
            # A restarted copy rejoins at the next keyframe. The UDP read timeout
            # (microseconds) ends the copy when the encoder stops sending.
            rtmp_command=(ffmpeg -hide_banner -loglevel quiet
                -i "udp://127.0.0.1:$(fanout_port "${index}")?fifo_size=1000000&overrun_nonfatal=1&buffer_size=8388608&timeout=10000000"
                -map 0:v:0 -map 0:a:0 -c copy -bsf:a aac_adtstoasc -f flv -progress "${progress}" "${placeholder}")
            "${rtmp_command[@]}" >/dev/null 2>&1 &
            rtmp_child=$!; echo "${rtmp_child}" >"${pid_file}"
            stall_watchdog "${rtmp_child}" "${progress}" "rtmp-${index}" & rtmp_watcher=$!
            wait "${rtmp_child}" 2>/dev/null; code=$?; kill "${rtmp_watcher}" 2>/dev/null || true; unlink "${pid_file}" 2>/dev/null || true; echo "${code}" >"${SLOT_DIR}/rtmp-exit-${index}.txt"
            duration=$(( $(date +%s) - started ))
            metric_event restart rtmp exit "${backoff}"
            echo "[rtmp-${index}] copy exited code=${code} duration=${duration}s retry=${backoff}s" >&2
            [ "${duration}" -ge "${HEALTHY_RESET_SECONDS}" ] && backoff="${RESTART_BACKOFF}"
            sleep "${backoff}"; backoff=$((backoff * 2)); [ "${backoff}" -gt "${MAX_BACKOFF}" ] && backoff="${MAX_BACKOFF}"
            continue
        fi
        if ! video_args "${selected_encoder}"; then
            if [ "${ALLOW_SOFTWARE_FALLBACK}" = 1 ] && [ "${selected_encoder}" != libx264 ]; then
                echo "[rtmp-${index}] explicit software fallback" >&2; metric_event fallback rtmp; selected_encoder=libx264; continue
            fi
            metric_event restart rtmp encoder_unavailable "${MAX_BACKOFF}"
            echo "[rtmp-${index}] encoder unavailable" >&2; sleep "${MAX_BACKOFF}"; continue
        fi
        unlink "${progress}" 2>/dev/null || true
        started=$(date +%s)
        audio_input_args
        # Never retain ffmpeg diagnostics: connection errors can repeat stream keys.
        # -copyts keeps both inputs on their shared wallclock (PulseAudio opens about
        # 2 s after x11grab, so zeroing each input put audio that far ahead);
        # make_zero then shifts every stream by one common offset to start at 0.
        rtmp_command=(ffmpeg -hide_banner -loglevel quiet -copyts -thread_queue_size 1024
            -f x11grab -draw_mouse "${DRAW_MOUSE}" -video_size "${RESOLUTION}" -framerate "${FPS}" -i "${DISPLAY_NUM}"
            -thread_queue_size 1024 -f pulse -i "${PULSE_SINK_NAME}.monitor" -map 0:v:0 "${AUDIO_IN[@]}" "${VIDEO_ARGS[@]}"
            -c:a aac -b:a "${AUDIO_BITRATE}" -ar "${AUDIO_RATE}" -ac 2 -avoid_negative_ts make_zero -f flv -progress "${progress}" "${placeholder}")
        if [ "${ALANA_PROCESSED_AUDIO}" = off ]; then
            env PULSE_SERVER="$(get_pulse_socket)" LIBVA_DRIVER_NAME="${VAAPI_DRIVER}" "${rtmp_command[@]}" >/dev/null 2>&1 &
        else
            # -loglevel quiet keeps every diagnostic out; stderr carries only the meter's metadata.
            env PULSE_SERVER="$(get_pulse_socket)" LIBVA_DRIVER_NAME="${VAAPI_DRIVER}" "${rtmp_command[@]}" >/dev/null 2> >(loudness_monitor "rtmp-${index}") &
        fi
        rtmp_child=$!; echo "${rtmp_child}" >"${pid_file}"
        stall_watchdog "${rtmp_child}" "${progress}" "rtmp-${index}" & rtmp_watcher=$!
        wait "${rtmp_child}" 2>/dev/null; code=$?; kill "${rtmp_watcher}" 2>/dev/null || true; unlink "${pid_file}" 2>/dev/null || true; echo "${code}" >"${SLOT_DIR}/rtmp-exit-${index}.txt"
        duration=$(( $(date +%s) - started ))
        metric_event restart rtmp exit "${backoff}"
        echo "[rtmp-${index}] exited code=${code} duration=${duration}s retry=${backoff}s" >&2
        if [ "${ALLOW_SOFTWARE_FALLBACK}" = 1 ] && [ "${selected_encoder}" != libx264 ] && [ "${duration}" -lt "${HEALTHY_RESET_SECONDS}" ]; then
            echo "[rtmp-${index}] explicit software fallback after encoder failure" >&2
            metric_event fallback rtmp
            selected_encoder=libx264
        fi
        [ "${duration}" -ge "${HEALTHY_RESET_SECONDS}" ] && backoff="${RESTART_BACKOFF}"
        sleep "${backoff}"; backoff=$((backoff * 2)); [ "${backoff}" -gt "${MAX_BACKOFF}" ] && backoff="${MAX_BACKOFF}"
    done
)

livekit_once() (
    local lk_encoder publisher
    trap 'kill "${lk_encoder:-}" "${publisher:-}" 2>/dev/null || true; rm -f -- "${LIVEKIT_VIDEO_SOCKET}" "${LIVEKIT_AUDIO_SOCKET}"' EXIT INT TERM
    # unlink(1) takes one operand; with more it removes nothing, and a stale socket
    # path makes the next encoder fail with "Address already in use".
    rm -f -- "${LIVEKIT_PROGRESS}" "${LIVEKIT_VIDEO_SOCKET}" "${LIVEKIT_AUDIO_SOCKET}"
    audio_input_args
    # Same shared-wallclock timestamps as the RTMP encoder.
    livekit_command=(ffmpeg -hide_banner -loglevel quiet -copyts -thread_queue_size 1024
        -f x11grab -draw_mouse "${DRAW_MOUSE}" -video_size "${RESOLUTION}" -framerate "${FPS}" -i "${DISPLAY_NUM}"
        -thread_queue_size 1024 -f pulse -i "${PULSE_SINK_NAME}.monitor" -map 0:v:0 -an -c:v libx264 -preset "${X264_PRESET}"
        -tune zerolatency -profile:v baseline -pix_fmt yuv420p -bf 0 -b:v "${VIDEO_BITRATE}" -g "${GOP_SIZE}"
        -bsf:v h264_mp4toannexb -listen 1 -avoid_negative_ts make_zero -f h264 -progress "${LIVEKIT_PROGRESS}" "unix:${LIVEKIT_VIDEO_SOCKET}"
        "${AUDIO_IN[@]}" -vn -c:a libopus -ar 48000 -ac 2 -application lowdelay -listen 1 -avoid_negative_ts make_zero -f opus "unix:${LIVEKIT_AUDIO_SOCKET}")
    if [ "${ALANA_PROCESSED_AUDIO}" = off ]; then
        env PULSE_SERVER="$(get_pulse_socket)" "${livekit_command[@]}" >/dev/null 2>&1 &
    else
        env PULSE_SERVER="$(get_pulse_socket)" "${livekit_command[@]}" >/dev/null 2> >(loudness_monitor livekit) &
    fi
    lk_encoder=$!; echo "${lk_encoder}" >"${LIVEKIT_CHILDREN_FILE}"
    for _ in $(seq 1 300); do [ -S "${LIVEKIT_VIDEO_SOCKET}" ] && break; kill -0 "${lk_encoder}" 2>/dev/null || exit 1; sleep 0.1; done
    [ -S "${LIVEKIT_VIDEO_SOCKET}" ] || exit 1
    # Credentials stay in the environment instead of the process argument list.
    lk room join --identity "${LIVEKIT_IDENTITY}" --metadata "${LIVEKIT_METADATA}" \
        --publish "h264://${LIVEKIT_VIDEO_SOCKET}" --publish "opus://${LIVEKIT_AUDIO_SOCKET}" \
        --fps "${FPS}" --auto-subscribe=false "${LIVEKIT_ROOM}" >/dev/null 2>&1 &
    publisher=$!; echo "${publisher}" >>"${LIVEKIT_CHILDREN_FILE}"
    wait -n "${lk_encoder}" "${publisher}"
)

livekit_supervisor() (
    local backoff="${RESTART_BACKOFF}" lk_child lk_watcher started code duration
    trap 'kill "${lk_child:-}" "${lk_watcher:-}" 2>/dev/null || true; unlink "${LIVEKIT_PID_FILE}" 2>/dev/null || true' EXIT INT TERM
    while true; do
        started=$(date +%s); livekit_once & lk_child=$!; echo "${lk_child}" >"${LIVEKIT_PID_FILE}"
        stall_watchdog "${lk_child}" "${LIVEKIT_PROGRESS}" livekit & lk_watcher=$!
        wait "${lk_child}" 2>/dev/null; code=$?; kill "${lk_watcher}" 2>/dev/null || true; unlink "${LIVEKIT_PID_FILE}" 2>/dev/null || true
        # The stall watchdog kills livekit_once with SIGKILL, which skips its trap.
        stop_livekit_children
        metric_event restart livekit exit "${backoff}"
        duration=$(( $(date +%s) - started )); echo "[livekit] exited code=${code} duration=${duration}s retry=${backoff}s" >&2
        [ "${duration}" -ge "${HEALTHY_RESET_SECONDS}" ] && backoff="${RESTART_BACKOFF}"
        sleep "${backoff}"; backoff=$((backoff * 2)); [ "${backoff}" -gt "${MAX_BACKOFF}" ] && backoff="${MAX_BACKOFF}"
    done
)

case "${GPU_TYPE:-}" in NVIDIA) rtmp_encoder=h264_nvenc ;; INTEL) rtmp_encoder=h264_vaapi ;; *) rtmp_encoder="${VIDEO_ENCODER}" ;; esac
if [ "${TAPE_MODE}" = 1 ]; then
    outputs=()
    LIVEKIT_ENABLED=0
else
    mapfile -t outputs < <(get_rtmp_outputs)
fi
if [ "${RTMP_FANOUT}" != 0 ] && [ "${#outputs[@]}" -gt 0 ]; then
    program_encoder_supervisor "${#outputs[@]}" "${rtmp_encoder}" & background_pids+=($!)
fi
for index in "${!outputs[@]}"; do rtmp_supervisor "$((index + 1))" "${outputs[index]}" "${rtmp_encoder}" & background_pids+=($!); done
[ "${LIVEKIT_ENABLED}" != 1 ] || { livekit_supervisor & background_pids+=($!); }

( while true; do
    sleep 15
    if ! [ -s "${BROWSER_PID_FILE}" ] || ! kill -0 "$(cat "${BROWSER_PID_FILE}")" 2>/dev/null; then metric_event restart browser watchdog 0; launch_browser; fi
done ) & background_pids+=($!)
( while true; do sleep 15; pactl info >/dev/null 2>&1 || { metric_event restart audio watchdog 0; pulseaudio --start --exit-idle-time=-1 2>/dev/null || true; sleep 2; ensure_sink; }; done ) & background_pids+=($!)

echo "[startup] slot=${ALANA_SLOT} program=${PROGRAM_ID} tape_mode=${TAPE_MODE} rtmp_outputs=${#outputs[@]} livekit_enabled=${LIVEKIT_ENABLED}" >&2
while true; do
    sleep 60
done
