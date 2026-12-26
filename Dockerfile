# The destination shim (condell v1: no key in a process argv), built against the runtime's glibc.
FROM debian:bookworm-slim AS destination-shim-builder
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY destination_url_shim.c /tmp/destination_url_shim.c
RUN cc -shared -fPIC -O2 -Wall -Wextra -Werror \
        -o /tmp/alana-destination-shim.so /tmp/destination_url_shim.c -ldl

# Debian ships native Chromium builds for amd64 production hosts and arm64
# developer machines. Native execution is required for realtime capture.
FROM debian:bookworm-slim

# Set environment variables
ENV DEBIAN_FRONTEND=noninteractive
ARG ALANA_BUILD_VERSION=dev
ENV ALANA_BUILD_VERSION=${ALANA_BUILD_VERSION}
ENV HOME=/config
WORKDIR /config

# 1. Install core dependencies: X server, PulseAudio, ffmpeg, and Chrome runtime deps
RUN architecture="$(dpkg --print-architecture)" \
    && case "${architecture}" in amd64) architecture_packages="intel-media-va-driver" ;; arm64) architecture_packages="" ;; *) echo "Unsupported architecture: ${architecture}" >&2; exit 1 ;; esac \
    && apt-get update && \
    apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    xvfb \
    x11-xserver-utils \
    xserver-xorg-core \
    dbus \
    dbus-x11 \
    pulseaudio \
    pulseaudio-utils \
    python3 \
    python3-grpcio \
    python3-boto3 \
    ffmpeg \
    vainfo \
    libva2 \
    libva-drm2 \
    mesa-va-drivers \
    chromium \
    libnss3 \
    libnspr4 \
    libgbm1 \
    libdrm2 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxext6 \
    libxrandr2 \
    libx11-6 \
    libgl1 \
    libegl1 \
    libxkbcommon-x11-0 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libatspi2.0-0 \
    libcups2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libcairo2 \
    libcairo-gobject2 \
    libgdk-pixbuf-2.0-0 \
    libgtk-3-0 \
    libasound2 \
    fonts-noto-core \
    fonts-noto-cjk \
    fontconfig \
    ${architecture_packages} \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Used by the optional LiveKit leg to publish ffmpeg's H.264/Opus socket outputs
# directly to a LiveKit room as a normal WebRTC participant.
ARG LIVEKIT_CLI_VERSION=2.18.2
RUN architecture="$(dpkg --print-architecture)" \
    && case "${architecture}" in amd64) lk_arch=amd64 ;; arm64) lk_arch=arm64 ;; *) echo "Unsupported architecture: ${architecture}" >&2; exit 1 ;; esac \
    && archive="lk_${LIVEKIT_CLI_VERSION}_linux_${lk_arch}.tar.gz" \
    && release="https://github.com/livekit/livekit-cli/releases/download/v${LIVEKIT_CLI_VERSION}" \
    && curl --http1.1 --retry 5 --retry-all-errors -fsSL "${release}/${archive}" -o "/tmp/${archive}" \
    && curl --http1.1 --retry 5 --retry-all-errors -fsSL "${release}/checksums.txt" -o /tmp/livekit-checksums.txt \
    && expected="$(awk -v archive="${archive}" '$2 == archive {print $1}' /tmp/livekit-checksums.txt)" \
    && [ -n "${expected}" ] \
    && echo "${expected}  /tmp/${archive}" | sha256sum -c - \
    && tar -xzf "/tmp/${archive}" -C /usr/local/bin lk \
    && chmod +x /usr/local/bin/lk \
    && rm -f "/tmp/${archive}" /tmp/livekit-checksums.txt

# VirtualGL sends Chromium's GL to the GPU through EGL when CHROME_GPU_RENDER=virtualgl (startup.sh:
# Xvfb has no GPU, so without it the page is composited in software). amd64 only: the production
# hosts with a GPU. The package is pinned by version and checksum.
ARG VIRTUALGL_VERSION=3.1.5
ARG VIRTUALGL_SHA256=df3f7788ce41b182a47c0d298e5cd6d2d63579522cb41825970b7726e825485e
RUN if [ "$(dpkg --print-architecture)" = amd64 ]; then \
        curl --http1.1 --retry 5 --retry-all-errors -fsSL \
            "https://github.com/VirtualGL/virtualgl/releases/download/${VIRTUALGL_VERSION}/virtualgl_${VIRTUALGL_VERSION}_amd64.deb" -o /tmp/virtualgl.deb \
        && echo "${VIRTUALGL_SHA256}  /tmp/virtualgl.deb" | sha256sum -c - \
        && apt-get update && apt-get install -y --no-install-recommends /tmp/virtualgl.deb \
        && rm -rf /tmp/virtualgl.deb /var/lib/apt/lists/* \
        && test -x /opt/VirtualGL/bin/vglrun && test -x /opt/VirtualGL/bin/eglinfo && command -v vglrun >/dev/null; \
    fi

# Add runtime scripts
COPY startup.sh validate-config.sh healthcheck.sh control-server.py condell_auth.py condell_render.py condell_grpc.py condell_wire.py pompeii_client.py alana_metrics.py audio_chain.py metrics-event.py recording.py /usr/local/bin/
RUN chmod +x /usr/local/bin/startup.sh /usr/local/bin/validate-config.sh /usr/local/bin/healthcheck.sh /usr/local/bin/control-server.py /usr/local/bin/metrics-event.py /usr/local/bin/recording.py /usr/local/bin/audio_chain.py /usr/local/bin/condell_auth.py /usr/local/bin/condell_render.py

# Expose Chrome DevTools remote debugging port
EXPOSE 8080 9222

COPY --from=destination-shim-builder /tmp/alana-destination-shim.so /usr/local/lib/alana-destination-shim.so
HEALTHCHECK --interval=15s --timeout=5s --start-period=45s --retries=3 CMD ["/usr/local/bin/healthcheck.sh"]

# The control server owns the publisher subprocess and its lifecycle.
ENTRYPOINT ["/usr/local/bin/control-server.py"]
