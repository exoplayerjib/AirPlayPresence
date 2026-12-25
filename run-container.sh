#!/usr/bin/env bash
# Build and run AirPlayPresence inside a Podman or Docker container.
#
# Usage:
#   ./run-container.sh                      - use stored .client-id / $DISCORD_CLIENT_ID
#   ./run-container.sh <CLIENT_ID>          - store client ID in .client-id and run
#   ./run-container.sh --client-id <ID>     - same as above
#   ./run-container.sh --build              - force rebuild of the container image before running
#   ./run-container.sh --no-build           - skip auto-rebuild check and reuse existing image
#   ./run-container.sh --build-only         - build the container image and exit
#   ./run-container.sh -d                   - run detached in the background (--no-tui)
#   ./run-container.sh -- <app args>        - pass extra flags to airplay_presence
#
# Wrapper options (must appear before --):
#   --runtime podman|docker   Choose container runtime (default: auto-detect, podman first)
#   --image NAME              Container image tag (default: airplay-presence:local)
#   --container-name NAME     Container name (default: airplay-presence)
#   --build                   Force rebuild even if no container build inputs changed
#   --no-build                Skip automatic rebuild check and run the existing image
#   --build-only              Build image and exit without starting the container
#   --use-avahi               Force host Avahi mDNS (USE_DNS_SD=ON)
#   --use-mdnsd               Force UxPlay's built-in mdnsd (USE_DNS_SD=OFF)
#   --no-cloudflared          Build without bundling cloudflared
#   --skip-firewall           Skip checking/prompting to open AirPlay ports in ufw/firewalld
#   --check-firewall          Re-run the host firewall check even if already completed
#   -d, --detach              Run container in the background (implies --no-tui)
#   --no-mpris-bus            Do not mount/expose the host session D-Bus for MPRIS
#   --client-id ID            Store Discord Application ID in .client-id (mode 600)
#   -h, --help                Show this help text
set -euo pipefail
cd "$(dirname "$0")"

TOKEN_FILE=".client-id"
PID_DIR=".run"
FIREWALL_MARKER="$PID_DIR/.firewall-checked"
RUNTIME="${CONTAINER_RUNTIME:-}"
IMAGE="${AIRPLAY_IMAGE:-airplay-presence:local}"
CONTAINER_NAME="airplay-presence"
FORCE_BUILD=0
NO_BUILD=0
BUILD_ONLY=0
BUILD_HASH_LABEL="org.airplay-presence.build-hash"
DNS_SD_MODE="auto"    # auto | avahi | mdnsd
AUTO_MDNSD_NOTE=0
INCLUDE_CLOUDFLARED="1"
SKIP_FIREWALL=0
FORCE_FIREWALL_CHECK=0
DETACH=0
MOUNT_MPRIS_BUS=1

usage() {
    sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'
}

token=""
passthrough=()
while [[ $# -gt 0 ]]; do
    case $1 in
        --runtime)
            [[ $# -ge 2 ]] || { echo "error: --runtime needs a value (podman or docker)" >&2; exit 1; }
            RUNTIME=$2; shift 2 ;;
        --runtime=*)
            RUNTIME=${1#*=}; shift ;;
        --image)
            [[ $# -ge 2 ]] || { echo "error: --image needs a value" >&2; exit 1; }
            IMAGE=$2; shift 2 ;;
        --image=*)
            IMAGE=${1#*=}; shift ;;
        --container-name)
            [[ $# -ge 2 ]] || { echo "error: --container-name needs a value" >&2; exit 1; }
            CONTAINER_NAME=$2; shift 2 ;;
        --container-name=*)
            CONTAINER_NAME=${1#*=}; shift ;;
        --build)
            FORCE_BUILD=1; shift ;;
        --no-build)
            NO_BUILD=1; shift ;;
        --build-only)
            FORCE_BUILD=1; BUILD_ONLY=1; shift ;;
        --use-avahi)
            DNS_SD_MODE="avahi"; shift ;;
        --use-mdnsd)
            DNS_SD_MODE="mdnsd"; shift ;;
        --no-cloudflared)
            INCLUDE_CLOUDFLARED="0"; shift ;;
        --skip-firewall)
            SKIP_FIREWALL=1; shift ;;
        --check-firewall)
            FORCE_FIREWALL_CHECK=1; shift ;;
        -d|--detach)
            DETACH=1; shift ;;
        --no-mpris-bus)
            MOUNT_MPRIS_BUS=0; shift ;;
        --client-id)
            [[ $# -ge 2 ]] || { echo "error: --client-id needs a value" >&2; exit 1; }
            token=$2; shift 2 ;;
        --client-id=*)
            token=${1#*=}; shift ;;
        -h|--help)
            usage; exit 0 ;;
        --)
            shift
            passthrough+=("$@")
            break ;;
        *)
            if [[ -z $token && ${#passthrough[@]} -eq 0 && $1 =~ ^[0-9]+$ ]]; then
                token=$1
            else
                passthrough+=("$1")
            fi
            shift ;;
    esac
done

if [[ $FORCE_BUILD -eq 1 && $NO_BUILD -eq 1 ]]; then
    echo "error: --build/--build-only and --no-build cannot be combined" >&2
    exit 1
fi

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "error: AirPlayPresence containers require Linux (host networking, audio, and Discord IPC)." >&2
    exit 1
fi

if [[ -z $RUNTIME ]]; then
    if command -v podman >/dev/null 2>&1; then
        RUNTIME="podman"
    elif command -v docker >/dev/null 2>&1; then
        RUNTIME="docker"
    else
        echo "error: neither podman nor docker was found on PATH" >&2
        exit 1
    fi
elif ! command -v "$RUNTIME" >/dev/null 2>&1; then
    echo "error: container runtime '$RUNTIME' not found on PATH" >&2
    exit 1
fi

resolve_use_dns_sd() {
    AUTO_MDNSD_NOTE=0
    case "$DNS_SD_MODE" in
        avahi)
            USE_DNS_SD="ON" ;;
        mdnsd)
            USE_DNS_SD="OFF" ;;
        auto)
            if [[ -S /run/avahi-daemon/socket ]]; then
                USE_DNS_SD="ON"
            else
                USE_DNS_SD="OFF"
                AUTO_MDNSD_NOTE=1
            fi ;;
    esac
}

ensure_submodule() {
    if [[ -f third_party/uxplay/lib/raop.h ]]; then
        return 0
    fi
    if [[ -e .git ]] && command -v git >/dev/null 2>&1; then
        echo "initializing third_party/uxplay git submodule ..."
        if git submodule update --init --recursive && [[ -f third_party/uxplay/lib/raop.h ]]; then
            return 0
        fi
    fi
    echo "error: third_party/uxplay submodule is missing." >&2
    echo "  run: git submodule update --init --recursive" >&2
    exit 1
}

compute_build_hash() {
    command -v sha256sum >/dev/null 2>&1 || return 1
    local inputs=()
    local p
    for p in Dockerfile pyproject.toml CMakeLists.txt README.md LICENSE native src third_party/uxplay; do
        if [[ -e $p ]]; then
            inputs+=("$p")
        fi
    done
    {
        printf 'USE_DNS_SD=%s\nINCLUDE_CLOUDFLARED=%s\n' "$USE_DNS_SD" "$INCLUDE_CLOUDFLARED"
        if [[ ${#inputs[@]} -gt 0 ]]; then
            find "${inputs[@]}" \
                \( \( -name '__pycache__' -o -name '.git' -o -name '.github' -o -name '*.egg-info' \) -prune \) -o \
                \( -type f ! -name '*.pyc' ! -name '*.pyo' ! -name '*.so' -print0 \) \
                | LC_ALL=C sort -z \
                | xargs -0 -r sha256sum
        fi
    } | sha256sum | awk '{print $1}'
}

image_build_hash() {
    "$RUNTIME" image inspect \
        --format "{{if and .Config .Config.Labels}}{{index .Config.Labels \"$BUILD_HASH_LABEL\"}}{{end}}" \
        "$IMAGE" 2>/dev/null || true
}

build_image() {
    ensure_submodule
    resolve_use_dns_sd
    if [[ $AUTO_MDNSD_NOTE -eq 1 ]]; then
        echo "host avahi-daemon socket not detected; building with built-in mdnsd (--use-avahi to override)"
    fi
    local build_hash=""
    build_hash="$(compute_build_hash || true)"
    local label_args=()
    if [[ -n $build_hash ]]; then
        label_args=(--label "${BUILD_HASH_LABEL}=${build_hash}")
    fi
    echo "building $IMAGE with $RUNTIME (USE_DNS_SD=$USE_DNS_SD, INCLUDE_CLOUDFLARED=$INCLUDE_CLOUDFLARED) ..."
    "$RUNTIME" build \
        --build-arg "USE_DNS_SD=$USE_DNS_SD" \
        --build-arg "INCLUDE_CLOUDFLARED=$INCLUDE_CLOUDFLARED" \
        "${label_args[@]}" \
        -t "$IMAGE" \
        -f Dockerfile \
        .
}

resolve_use_dns_sd

image_exists=0
if "$RUNTIME" image inspect "$IMAGE" >/dev/null 2>&1; then
    image_exists=1
fi

if [[ $NO_BUILD -eq 1 ]]; then
    if [[ $image_exists -eq 0 ]]; then
        echo "error: image '$IMAGE' does not exist and --no-build was specified" >&2
        echo "  build it first: ./run-container.sh --build-only" >&2
        exit 1
    fi
elif [[ $FORCE_BUILD -eq 1 || $image_exists -eq 0 ]]; then
    build_image
else
    current_hash="$(compute_build_hash || true)"
    stored_hash="$(image_build_hash)"
    if [[ -n $current_hash && $current_hash != "$stored_hash" ]]; then
        if [[ -z $stored_hash || $stored_hash == "<no value>" ]]; then
            echo "image $IMAGE has no build fingerprint; rebuilding (pass --no-build to skip) ..."
        else
            echo "changes detected in container build inputs; rebuilding $IMAGE (pass --no-build to skip) ..."
        fi
        build_image
    fi
fi

if [[ $BUILD_ONLY -eq 1 ]]; then
    exit 0
fi

if [[ -n $token ]]; then
    umask 077
    printf '%s\n' "$token" > "$TOKEN_FILE"
    chmod 600 "$TOKEN_FILE"
    echo "stored Discord client ID in $PWD/$TOKEN_FILE"
fi

if [[ -z ${DISCORD_CLIENT_ID:-} && -f $TOKEN_FILE ]]; then
    stored=$(< "$TOKEN_FILE")
    if [[ -n $stored ]]; then
        export DISCORD_CLIENT_ID="$stored"
    fi
fi

needs_client_id=1
is_help_or_dry=0
have_log=0
have_no_browser=0
have_no_ui=0
have_no_tui=0
airplay_port=""
i=0
while [[ $i -lt ${#passthrough[@]} ]]; do
    arg="${passthrough[$i]}"
    case $arg in
        --dry-run|-h|--help)
            needs_client_id=0
            is_help_or_dry=1 ;;
        --log|--log=*)
            have_log=1 ;;
        --no-browser)
            have_no_browser=1 ;;
        --no-ui)
            have_no_ui=1 ;;
        --no-tui)
            have_no_tui=1 ;;
        --port)
            if [[ $((i + 1)) -lt ${#passthrough[@]} ]]; then
                airplay_port="${passthrough[$((i + 1))]}"
                i=$((i + 1))
            fi ;;
        --port=*)
            airplay_port="${arg#*=}" ;;
    esac
    i=$((i + 1))
done

if [[ $needs_client_id -eq 1 && -z ${DISCORD_CLIENT_ID:-} ]]; then
    echo "error: no Discord client ID" >&2
    echo "  pass one:   ./run-container.sh <CLIENT_ID>" >&2
    echo "  or set env: DISCORD_CLIENT_ID=<CLIENT_ID> ./run-container.sh" >&2
    echo "  or store:   echo <CLIENT_ID> > $PWD/$TOKEN_FILE" >&2
    exit 1
fi

config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/airplay-presence"
mkdir -p "$config_dir" "$PID_DIR"

# ---- Optional host firewall check (prompts for sudo only when needed) ----
have_systemd() {
    command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]
}

ufw_enabled() {
    command -v ufw >/dev/null 2>&1 || return 1
    [[ -r /etc/ufw/ufw.conf ]] && grep -q '^ENABLED=yes' /etc/ufw/ufw.conf
}

firewalld_active() {
    command -v firewall-cmd >/dev/null 2>&1 || return 1
    if have_systemd; then
        systemctl is-active --quiet firewalld
    else
        firewall-cmd --state >/dev/null 2>&1
    fi
}

run_priv() {
    if [[ $EUID -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

marker_has_profile() {
    local profile="$1"
    [[ -f $FIREWALL_MARKER ]] && grep -Fxq "$profile" "$FIREWALL_MARKER"
}

record_firewall_profile() {
    local profile="$1"
    if ! marker_has_profile "$profile"; then
        printf '%s\n' "$profile" >> "$FIREWALL_MARKER"
    fi
}

ensure_firewall() {
    [[ $SKIP_FIREWALL -eq 0 && $is_help_or_dry -eq 0 ]] || return 0

    local profile="legacy"
    local tcp_ports="7100,7000,7001"
    local udp_ports="6000,6001,7011"
    local fw_ports=(5353/udp 7100/tcp 7000/tcp 7001/tcp 6000/udp 6001/udp 7011/udp)

    if [[ -n $airplay_port && $airplay_port =~ ^[0-9]+$ ]]; then
        local p1=$((airplay_port + 1))
        local p2=$((airplay_port + 2))
        profile="port-${airplay_port}"
        tcp_ports="${airplay_port},${p1},${p2}"
        udp_ports="${airplay_port},${p1},${p2}"
        fw_ports=(
            5353/udp
            "${airplay_port}/tcp" "${p1}/tcp" "${p2}/tcp"
            "${airplay_port}/udp" "${p1}/udp" "${p2}/udp"
        )
    fi

    if [[ $FORCE_FIREWALL_CHECK -eq 0 ]] && marker_has_profile "$profile"; then
        return 0
    fi

    local fw=""
    if ufw_enabled; then
        fw="ufw"
    elif firewalld_active; then
        fw="firewalld"
    else
        return 0
    fi

    # If firewalld lets us inspect open ports without sudo and all are open, nothing to do.
    if [[ $fw == "firewalld" ]]; then
        local open_ports=""
        if open_ports="$(firewall-cmd --list-ports 2>/dev/null)"; then
            local all_open=1 port
            for port in "${fw_ports[@]}"; do
                if [[ " $open_ports " != *" $port "* ]]; then
                    all_open=0
                    break
                fi
            done
            if [[ $all_open -eq 1 ]]; then
                record_firewall_profile "$profile"
                return 0
            fi
        fi
    fi

    local port_desc="5353/udp, ${tcp_ports}/tcp, ${udp_ports}/udp"

    if [[ $DETACH -eq 1 || ! -t 0 ]]; then
        echo "warning: active $fw firewall detected; ensure AirPlay ports are open ($port_desc)" >&2
        echo "  re-run interactively with --check-firewall to open them automatically." >&2
        return 0
    fi

    if [[ $EUID -ne 0 ]] && ! command -v sudo >/dev/null 2>&1; then
        echo "warning: active $fw firewall detected, but sudo is unavailable; allow $port_desc manually." >&2
        return 0
    fi

    echo "Active $fw firewall detected. AirPlay requires: $port_desc"
    local answer=""
    printf 'Allow AirPlay ports in %s now (uses sudo)? [Y/n] ' "$fw"
    if ! read -r answer; then
        answer="n"
    fi
    case "${answer:-Y}" in
        [Yy]|[Yy][Ee][Ss])
            if [[ $fw == "ufw" ]]; then
                if run_priv ufw allow 5353/udp \
                    && run_priv ufw allow "${tcp_ports}/tcp" \
                    && run_priv ufw allow "${udp_ports}/udp"; then
                    echo "ufw rules added."
                    record_firewall_profile "$profile"
                else
                    echo "warning: failed to apply one or more ufw rules; continuing." >&2
                fi
            else
                local add_args=() port
                for port in "${fw_ports[@]}"; do
                    add_args+=("--add-port=${port}")
                done
                if run_priv firewall-cmd --permanent "${add_args[@]}" \
                    && run_priv firewall-cmd --reload; then
                    echo "firewalld rules added and reloaded."
                    record_firewall_profile "$profile"
                else
                    echo "warning: failed to apply firewalld rules; continuing." >&2
                fi
            fi ;;
        *)
            echo "Skipped $fw changes (pass --check-firewall to prompt again later)."
            record_firewall_profile "$profile" ;;
    esac
}

ensure_firewall

runtime_dir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

run_args=(
    --rm
    --init
    --name "$CONTAINER_NAME"
    --network=host
    --security-opt label=disable
)

if [[ $RUNTIME == "podman" ]]; then
    if [[ $EUID -ne 0 ]]; then
        run_args+=(--userns=keep-id)
    fi
else
    run_args+=(--user "$(id -u):$(id -g)")
fi

if [[ $DETACH -eq 1 ]]; then
    run_args+=(-d)
    if [[ $have_no_tui -eq 0 ]]; then
        passthrough+=(--no-tui)
    fi
elif [[ -t 0 && -t 1 ]]; then
    run_args+=(-it -e "TERM=${TERM:-xterm-256color}")
    if [[ -n ${COLORTERM:-} ]]; then
        run_args+=(-e "COLORTERM=${COLORTERM}")
    fi
else
    run_args+=(-i)
fi

if [[ -n ${DISCORD_CLIENT_ID:-} ]]; then
    run_args+=(-e "DISCORD_CLIENT_ID=${DISCORD_CLIENT_ID}")
fi

# Config & DEBUG log persistence
run_args+=(
    -v "${config_dir}:/home/airplay/.config/airplay-presence"
    -v "${PWD}/${PID_DIR}:/app/.run"
)

# Host user runtime directory: PipeWire, PulseAudio, Discord IPC (native/Flatpak/Snap), session D-Bus
have_audio_socket=0
if [[ -d $runtime_dir ]]; then
    run_args+=(-v "${runtime_dir}:${runtime_dir}" -e "XDG_RUNTIME_DIR=${runtime_dir}")
    if [[ -S "${runtime_dir}/pipewire-0" ]]; then
        run_args+=(-e "PIPEWIRE_RUNTIME_DIR=${runtime_dir}")
        have_audio_socket=1
    fi
    if [[ -n ${PULSE_SERVER:-} ]]; then
        run_args+=(-e "PULSE_SERVER=${PULSE_SERVER}")
        have_audio_socket=1
    elif [[ -S "${runtime_dir}/pulse/native" ]]; then
        run_args+=(-e "PULSE_SERVER=unix:${runtime_dir}/pulse/native")
        have_audio_socket=1
    fi
    if [[ $MOUNT_MPRIS_BUS -eq 1 ]]; then
        if [[ -n ${DBUS_SESSION_BUS_ADDRESS:-} ]]; then
            run_args+=(-e "DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS}")
        elif [[ -S "${runtime_dir}/bus" ]]; then
            run_args+=(-e "DBUS_SESSION_BUS_ADDRESS=unix:path=${runtime_dir}/bus")
        fi
    fi
fi

# Fallback: direct ALSA device if neither PipeWire nor PulseAudio socket is present
if [[ $have_audio_socket -eq 0 && -d /dev/snd ]]; then
    run_args+=(--device /dev/snd)
    if [[ $RUNTIME != "podman" && -e /dev/snd/timer ]]; then
        snd_gid="$(stat -c '%g' /dev/snd/timer 2>/dev/null || true)"
        if [[ -n $snd_gid && $snd_gid != "0" && $snd_gid != "65534" ]]; then
            run_args+=(--group-add "$snd_gid")
        fi
    fi
fi

# Fallback: legacy /tmp/discord-ipc-0 socket if not found in XDG_RUNTIME_DIR
if [[ -S /tmp/discord-ipc-0 && ! -S "${runtime_dir}/discord-ipc-0" ]]; then
    run_args+=(-v /tmp/discord-ipc-0:/tmp/discord-ipc-0)
fi

# Host Avahi / system D-Bus for mDNS registration (when built with USE_DNS_SD=ON)
if [[ -S /run/avahi-daemon/socket ]]; then
    run_args+=(-v /run/avahi-daemon/socket:/run/avahi-daemon/socket)
fi
if [[ -S /run/dbus/system_bus_socket ]]; then
    run_args+=(-v /run/dbus/system_bus_socket:/run/dbus/system_bus_socket)
fi

if [[ $have_log -eq 0 ]]; then
    passthrough+=(--log /app/.run/airplay-presence.log)
fi
if [[ $have_no_browser -eq 0 && $have_no_ui -eq 0 ]]; then
    passthrough+=(--no-browser)
fi

exec "$RUNTIME" run "${run_args[@]}" "$IMAGE" "${passthrough[@]}"
