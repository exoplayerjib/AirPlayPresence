# Multi-stage container image for AirPlayPresence (Podman & Docker compatible).
#
# Build args:
#   USE_DNS_SD=ON         Use host Avahi via libavahi-compat-libdnssd (default).
#                         Set to OFF to compile UxPlay's built-in mdnsd instead.
#   NO_MARCH_NATIVE=ON    Build portable x86_64 binaries instead of -march=native.
#   INCLUDE_CLOUDFLARED=1 Bundle cloudflared for local cover-art quick tunnels.
#
# Example:
#   podman build -t airplay-presence:local .
#   docker build -t airplay-presence:local .

FROM python:3.12-slim-bookworm AS builder

ARG USE_DNS_SD=ON
ARG NO_MARCH_NATIVE=ON
ARG INCLUDE_CLOUDFLARED=1

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        cmake \
        curl \
        g++ \
        libavahi-compat-libdnssd-dev \
        libgstreamer-plugins-base1.0-dev \
        libgstreamer1.0-dev \
        libplist-dev \
        libssl-dev \
        make \
        ninja-build \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

# Optionally fetch the static cloudflared binary for the target architecture.
RUN mkdir -p /opt/bin \
    && if [ "${INCLUDE_CLOUDFLARED}" = "1" ]; then \
        arch="$(dpkg --print-architecture)"; \
        case "${arch}" in \
            amd64) cf_arch="amd64" ;; \
            arm64) cf_arch="arm64" ;; \
            armhf) cf_arch="armhf" ;; \
            armel) cf_arch="arm" ;; \
            i386)  cf_arch="386" ;; \
            *) echo "Unsupported architecture for cloudflared: ${arch}" >&2; exit 1 ;; \
        esac; \
        curl -fSL --retry 3 --retry-delay 2 \
            -o /opt/bin/cloudflared \
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${cf_arch}"; \
        chmod 0755 /opt/bin/cloudflared; \
    fi

WORKDIR /src

# Install Python build dependencies in a dedicated virtualenv.
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir "scikit-build-core>=0.10" "pybind11>=2.13"

# Copy build configuration and source trees (submodule must be initialized on host).
COPY pyproject.toml CMakeLists.txt README.md LICENSE ./
COPY native/ ./native/
COPY src/ ./src/
COPY third_party/uxplay/ ./third_party/uxplay/

RUN /opt/venv/bin/pip install --no-cache-dir --no-build-isolation \
        --config-settings="cmake.define.USE_DNS_SD=${USE_DNS_SD}" \
        --config-settings="cmake.define.NO_MARCH_NATIVE=${NO_MARCH_NATIVE}" \
        .


FROM python:3.12-slim-bookworm AS runtime

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        gstreamer1.0-alsa \
        gstreamer1.0-libav \
        gstreamer1.0-pipewire \
        gstreamer1.0-plugins-bad \
        gstreamer1.0-plugins-base \
        gstreamer1.0-plugins-good \
        gstreamer1.0-pulseaudio \
        libavahi-compat-libdnssd1 \
        libglib2.0-0 \
        libgstreamer-plugins-base1.0-0 \
        libgstreamer1.0-0 \
        libplist3 \
        libssl3 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/bin/ /usr/local/bin/

# Fail the build immediately if any native shared library failed to resolve.
RUN /opt/venv/bin/python -c "import airplay_presence._airplay"

# Prepare writable directories for arbitrary non-root UIDs (Podman keep-id / Docker --user).
RUN mkdir -p /home/airplay/.config/airplay-presence /app/.run \
    && chmod -R 0777 /home/airplay /app/.run

ENV PATH="/opt/venv/bin:${PATH}" \
    HOME="/home/airplay" \
    XDG_CACHE_HOME="/tmp/.cache" \
    PYTHONUNBUFFERED="1"

WORKDIR /app

ENTRYPOINT ["/opt/venv/bin/python", "-m", "airplay_presence"]
