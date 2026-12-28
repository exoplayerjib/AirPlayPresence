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
#
# The runtime image is kept small on purpose. The Debian packages that hold the
# GStreamer plugins depend on GTK, Mesa/LLVM, every video codec, ... (~600 MB) for
# plugins this app never loads, so the plugins are picked one by one instead of
# being installed. A new element in a pipeline needs its plugin in the
# "gst-plugins" stage, and has to be added to the check at the end of the file.
#
# None of that code is in the image's package database, so scanners do not see it and
# apt does not upgrade it: `airplaypresence build --no-cache` fetches the fixed versions.

# ---------------------------------------------------------------------------
# gst-libav (avdec_alac, avdec_aac) with an FFmpeg reduced to those two decoders,
# linked statically into the plugin. Debian's own sources, so its security patches
# are in and the plugin matches the packaged GStreamer.
FROM python:3.12-slim-bookworm AS gst-libav

ENV DEBIAN_FRONTEND=noninteractive

RUN sed 's/^Types: deb$/Types: deb-src/' /etc/apt/sources.list.d/debian.sources \
        > /etc/apt/sources.list.d/debian-src.sources \
    && apt-get update && apt-get install -y --no-install-recommends \
        dpkg-dev \
        gcc \
        libc6-dev \
        libgstreamer-plugins-base1.0-dev \
        libgstreamer1.0-dev \
        make \
        meson \
        pkg-config

WORKDIR /build

# With its own update: Debian deletes replaced source versions, so the package index
# of an older cached layer would point at files that are gone.
RUN apt-get update && apt-get source ffmpeg gst-libav1.0

RUN cd /build/ffmpeg-*/ \
    && ./configure \
        --prefix=/opt/ffmpeg \
        --enable-static --disable-shared --enable-pic \
        --disable-everything --disable-autodetect --disable-network \
        --disable-programs --disable-doc --disable-debug --disable-x86asm \
        --enable-decoder=alac,aac \
    && make -j"$(nproc)" install

# FFMPEG_LIBDIR comes from a Debian patch (a folder to watch for library updates).
RUN cd /build/gst-libav1.0-*/ \
    && PKG_CONFIG_PATH=/opt/ffmpeg/lib/pkgconfig meson setup _build \
        --buildtype=release --strip -Ddoc=disabled -Dtests=disabled \
        '-Dc_args=-DFFMPEG_LIBDIR=\"/opt/ffmpeg/lib\"' -Dc_link_args=-Wl,-Bsymbolic \
    && ninja -C _build \
    && mkdir -p /out \
    && strip --strip-unneeded -o /out/libgstlibav.so _build/ext/libav/libgstlibav.so

# ---------------------------------------------------------------------------
# The other plugins, unpacked without installing what their packages depend on.
FROM python:3.12-slim-bookworm AS gst-plugins

WORKDIR /build

# UxPlay refuses to start without app, libav, playback, autodetect and
# videoparsersbad, even for audio only. PipeWire is reached through its PulseAudio
# socket: autoaudiosink never picks pipewiresink, whose rank is 0.
RUN apt-get update \
    && apt-get download \
        gstreamer1.0-alsa \
        gstreamer1.0-plugins-bad \
        gstreamer1.0-plugins-base \
        gstreamer1.0-plugins-good \
        gstreamer1.0-pulseaudio \
        libgstreamer-plugins-bad1.0-0 \
    && for deb in *.deb; do dpkg-deb -x "$deb" root; done \
    && libdir="$(echo root/usr/lib/*-linux-gnu*)" \
    && mkdir -p /out/plugins /out/lib \
    && for plugin in \
        alsa app audioconvert audioresample autodetect level playback pulseaudio \
        videoparsersbad volume; \
    do \
        cp "$libdir/gstreamer-1.0/libgst$plugin.so" /out/plugins/ || exit 1; \
    done \
    && cp -P "$libdir"/libgstcodecparsers-1.0.so.* /out/lib/
COPY --from=gst-libav /out/libgstlibav.so /out/plugins/

# ---------------------------------------------------------------------------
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
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${cf_arch}" \
        && chmod 0755 /opt/bin/cloudflared \
        && /opt/bin/cloudflared --version; \
    fi

WORKDIR /src

# The build tools get their own virtualenv, so that /opt/venv (the one that ships)
# holds the app and its dependencies only, without even pip.
RUN python -m venv /opt/build-venv \
    && /opt/build-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/build-venv/bin/pip install --no-cache-dir "scikit-build-core>=0.10" "pybind11>=2.13" \
    && python -m venv --without-pip /opt/venv

# Copy build configuration and source trees (submodule must be initialized on host).
COPY pyproject.toml CMakeLists.txt README.md LICENSE ./
COPY native/ ./native/
COPY src/ ./src/
COPY third_party/uxplay/ ./third_party/uxplay/

RUN PATH="/opt/build-venv/bin:${PATH}" pip wheel --no-cache-dir --no-build-isolation --no-deps \
        --config-settings="cmake.define.USE_DNS_SD=${USE_DNS_SD}" \
        --config-settings="cmake.define.NO_MARCH_NATIVE=${NO_MARCH_NATIVE}" \
        --wheel-dir /tmp/wheel . \
    && /opt/build-venv/bin/pip --python /opt/venv/bin/python install --no-cache-dir /tmp/wheel/*.whl

# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

ENV DEBIAN_FRONTEND=noninteractive

# Only libraries that something in the image links to. iso-codes (language names) is
# a hard dependency of libgstreamer-plugins-base that nothing here reads.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        libasound2 \
        libavahi-compat-libdnssd1 \
        libglib2.0-0 \
        libgstreamer-plugins-base1.0-0 \
        libgstreamer1.0-0 \
        libplist3 \
        libpulse0 \
        libssl3 \
    && rm -rf /var/lib/apt/lists/* /usr/share/iso-codes /usr/share/xml/iso-codes

COPY --from=gst-plugins /out/plugins/ /opt/gstreamer/plugins/
COPY --from=gst-plugins /out/lib/ /opt/gstreamer/lib/
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/bin/ /usr/local/bin/

ENV GST_PLUGIN_PATH="/opt/gstreamer/plugins"

# Fail the build immediately if a shared library does not resolve, a plugin UxPlay
# insists on is missing, or an element of the pipeline below is. That pipeline is a
# hand-made copy of the one in UxPlay's audio_renderer_init(): after a submodule
# update, compare the two.
RUN echo /opt/gstreamer/lib > /etc/ld.so.conf.d/airplay-gstreamer.conf && ldconfig \
    && ! ldd /opt/gstreamer/plugins/*.so | grep "not found" \
    && for decoder in avdec_alac avdec_aac; do \
        for sink in autoaudiosink pulsesink alsasink; do \
            GST_REGISTRY=/tmp/build-check.bin /opt/venv/bin/python -c "import sys; \
from airplay_presence import _airplay; \
_airplay._run_pipeline(sys.argv[1], 0)" \
                "appsrc ! queue ! $decoder ! audioconvert ! audioresample ! volume ! level ! $sink" \
                || exit 1; \
        done; \
    done \
    && rm -f /tmp/build-check.bin

# Prepare writable directories for arbitrary non-root UIDs (Podman keep-id / Docker --user).
RUN mkdir -p /home/airplay/.config/airplay-presence /app/.run \
    && chmod -R 0777 /home/airplay /app/.run

ENV PATH="/opt/venv/bin:${PATH}" \
    HOME="/home/airplay" \
    XDG_CACHE_HOME="/tmp/.cache" \
    PYTHONUNBUFFERED="1"

WORKDIR /app

ENTRYPOINT ["/opt/venv/bin/python", "-m", "airplay_presence"]
