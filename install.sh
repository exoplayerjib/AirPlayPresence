#!/usr/bin/env bash
# End-user installer for AirPlayPresence.
#
# Installs system dependencies (uxplay, GStreamer plugins, Avahi, cloudflared),
# opens AirPlay firewall ports if ufw or firewalld is active, sets up the
# Python virtual environment and package, saves your Discord Application ID to
# .client-id (mode 600), and optionally installs a systemd user service.
#
# Usage:
#   ./install.sh                  # interactive install
#   ./install.sh --yes            # non-interactive install with defaults
#   ./install.sh --client-id ID   # store Discord Application ID during install
#   ./install.sh --systemd        # install and enable the systemd user service
#   ./install.sh --help           # show all options
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [[ ! -f pyproject.toml || ! -f run.sh ]]; then
    echo "error: run install.sh from inside the AirPlayPresence repository." >&2
    exit 1
fi

TOKEN_FILE=".client-id"
VENV_DIR=".venv"
MIN_PY_MAJOR=3
MIN_PY_MINOR=10
TMP_DIR=""

ASSUME_YES=0
SKIP_SYSTEM=0
SKIP_TUNNEL=0
SKIP_FIREWALL=0
SYSTEMD_MODE="ask"   # ask | yes | no
CLI_CLIENT_ID=""

# Summary / outcome tracking
SUM_UXPLAY="unknown"
SUM_AVAHI="unknown"
SUM_CLOUDFLARED="unknown"
SUM_FIREWALL="unknown"
SUM_VENV="unknown"
SUM_CLIENT_ID="unknown"
SUM_DISCORD="unknown"
SUM_SYSTEMD="skipped"
HARD_FAILURES=0

# Colors (disabled when stdout is not a tty or NO_COLOR is set)
if [[ -t 1 && -z ${NO_COLOR:-} ]]; then
    C_RESET=$'\033[0m'
    C_BOLD=$'\033[1m'
    C_BLUE=$'\033[34m'
    C_GREEN=$'\033[32m'
    C_YELLOW=$'\033[33m'
    C_RED=$'\033[31m'
    C_DIM=$'\033[2m'
else
    C_RESET=""
    C_BOLD=""
    C_BLUE=""
    C_GREEN=""
    C_YELLOW=""
    C_RED=""
    C_DIM=""
fi

cleanup() {
    if [[ -n $TMP_DIR && -d $TMP_DIR ]]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT

step() { printf '\n%s==>%s %s%s%s\n' "$C_BLUE" "$C_RESET" "$C_BOLD" "$1" "$C_RESET"; }
info() { printf '    %s\n' "$1"; }
ok()   { printf '  %s[ok]%s   %s\n' "$C_GREEN" "$C_RESET" "$1"; }
warn() { printf '  %s[warn]%s %s\n' "$C_YELLOW" "$C_RESET" "$1" >&2; }
err()  { printf '  %s[err]%s  %s\n' "$C_RED" "$C_RESET" "$1" >&2; }

usage() {
    cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --client-id ID    Save the Discord Application ID to .client-id (mode 600)
  -y, --yes         Accept default answers without prompting (does not launch
                    the app or enable the systemd service unless --systemd is set)
  --skip-system     Skip installing OS packages (uxplay, GStreamer, Avahi)
  --skip-tunnel     Skip installing cloudflared (cover-art quick tunnel)
  --skip-firewall   Skip configuring ufw / firewalld ports
  --systemd         Install the systemd user service (airplaypresence.service)
  --no-systemd      Skip the systemd user service prompt
  -h, --help        Show this help message
EOF
}

trim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

valid_client_id() {
    [[ "$1" =~ ^[0-9]+$ ]]
}

# ask_yn "Prompt text" "Y"|"N"  -> returns 0 for yes, 1 for no
ask_yn() {
    local prompt="$1"
    local default="${2:-Y}"
    local hint answer

    if [[ $ASSUME_YES -eq 1 || ! -t 0 ]]; then
        [[ $default == "Y" ]]
        return
    fi

    if [[ $default == "Y" ]]; then
        hint="[Y/n]"
    else
        hint="[y/N]"
    fi

    while true; do
        printf '  %s %s ' "$prompt" "$hint"
        if ! read -r answer; then
            printf '\n'
            answer=""
        fi
        answer="$(trim "$answer")"
        if [[ -z $answer ]]; then
            [[ $default == "Y" ]]
            return
        fi
        case "$answer" in
            [Yy]|[Yy][Ee][Ss]) return 0 ;;
            [Nn]|[Nn][Oo])     return 1 ;;
            *) info "Please answer y or n." ;;
        esac
    done
}

has_priv() {
    [[ $EUID -eq 0 ]] || command -v sudo >/dev/null 2>&1
}

run_priv() {
    if [[ $EUID -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

have_systemd() {
    command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]
}

ensure_tmp_dir() {
    if [[ -z $TMP_DIR ]]; then
        TMP_DIR="$(mktemp -d)"
        chmod 755 "$TMP_DIR"
    fi
}

download_file() {
    local url="$1"
    local dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fSL --retry 3 --retry-delay 2 -o "$dest" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$dest" "$url"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' "$url" "$dest"
    else
        err "Neither curl, wget, nor python3 is available to download $url"
        return 1
    fi
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --client-id)
                [[ $# -ge 2 ]] || { echo "error: --client-id needs a value" >&2; exit 1; }
                CLI_CLIENT_ID="$(trim "$2")"
                if ! valid_client_id "$CLI_CLIENT_ID"; then
                    echo "error: --client-id must be a numeric Discord Application ID" >&2
                    exit 1
                fi
                shift 2 ;;
            --client-id=*)
                CLI_CLIENT_ID="$(trim "${1#*=}")"
                if ! valid_client_id "$CLI_CLIENT_ID"; then
                    echo "error: --client-id must be a numeric Discord Application ID" >&2
                    exit 1
                fi
                shift ;;
            -y|--yes)
                ASSUME_YES=1; shift ;;
            --skip-system)
                SKIP_SYSTEM=1; shift ;;
            --skip-tunnel)
                SKIP_TUNNEL=1; shift ;;
            --skip-firewall)
                SKIP_FIREWALL=1; shift ;;
            --systemd)
                SYSTEMD_MODE="yes"; shift ;;
            --no-systemd)
                SYSTEMD_MODE="no"; shift ;;
            -h|--help)
                usage; exit 0 ;;
            *)
                echo "error: unknown option: $1" >&2
                usage >&2
                exit 1 ;;
        esac
    done
}

# Avoid root-owned .venv / .client-id / broken systemctl --user when run via sudo.
check_user() {
    if [[ $EUID -eq 0 && -n ${SUDO_USER:-} ]]; then
        err "Run ./install.sh as your normal user, not with sudo."
        info "The script will ask for sudo only when installing system packages or updating firewall rules."
        exit 1
    fi
}

DISTRO_NAME="Linux"
PKG_MGR="unknown"
CF_BIN_ARCH=""
CF_DEB_ARCH=""
CF_RPM_ARCH=""

detect_platform() {
    step "Checking platform"
    if [[ "$(uname -s)" != "Linux" ]]; then
        err "AirPlayPresence currently supports Linux only (detected: $(uname -s))."
        exit 1
    fi

    if [[ -r /etc/os-release ]]; then
        local k v
        while IFS='=' read -r k v; do
            case "$k" in
                PRETTY_NAME)
                    v="${v#\"}"; v="${v%\"}"
                    DISTRO_NAME="$v" ;;
            esac
        done < /etc/os-release
    fi

    if command -v apt-get >/dev/null 2>&1; then
        PKG_MGR="apt"
    elif command -v dnf >/dev/null 2>&1; then
        PKG_MGR="dnf"
    elif command -v pacman >/dev/null 2>&1; then
        PKG_MGR="pacman"
    else
        PKG_MGR="unknown"
    fi

    local arch
    arch="$(uname -m)"
    case "$arch" in
        x86_64|amd64)
            CF_BIN_ARCH="amd64"
            CF_DEB_ARCH="amd64"
            CF_RPM_ARCH="x86_64" ;;
        aarch64|arm64)
            CF_BIN_ARCH="arm64"
            CF_DEB_ARCH="arm64"
            CF_RPM_ARCH="aarch64" ;;
        armv7l)
            CF_BIN_ARCH="armhf"
            CF_DEB_ARCH="armhf"
            CF_RPM_ARCH="" ;;
        armv6l)
            CF_BIN_ARCH="arm"
            CF_DEB_ARCH=""
            CF_RPM_ARCH="" ;;
        i386|i686)
            CF_BIN_ARCH="386"
            CF_DEB_ARCH=""
            CF_RPM_ARCH="" ;;
        *)
            CF_BIN_ARCH=""
            CF_DEB_ARCH=""
            CF_RPM_ARCH="" ;;
    esac

    ok "$DISTRO_NAME ($arch, package manager: $PKG_MGR)"
}

apt_pkg_exists() {
    apt-cache show "$1" >/dev/null 2>&1
}

install_system_apt() {
    local pkgs=()
    local optional_missing=()
    local core=(
        avahi-daemon
        gstreamer1.0-plugins-base
        gstreamer1.0-plugins-good
        gstreamer1.0-plugins-bad
        gstreamer1.0-libav
        python3
        python3-venv
        python3-pip
    )

    if ! has_priv; then
        warn "sudo not found; cannot run apt-get. Install packages manually."
        return 1
    fi

    info "Updating apt package lists..."
    if ! run_priv apt-get update; then
        warn "apt-get update reported errors; continuing with available package cache."
    fi

    if command -v uxplay >/dev/null 2>&1; then
        info "uxplay is already installed ($(command -v uxplay))."
    elif apt_pkg_exists uxplay; then
        pkgs+=(uxplay)
    else
        optional_missing+=(uxplay)
    fi

    local pkg
    for pkg in "${core[@]}"; do
        if apt_pkg_exists "$pkg"; then
            pkgs+=("$pkg")
        else
            warn "Package '$pkg' not found in apt repositories."
        fi
    done

    # Match the GStreamer audio sink to the desktop's active audio server.
    if (have_systemd && systemctl --user is-active --quiet pipewire 2>/dev/null) || command -v pipewire >/dev/null 2>&1; then
        if apt_pkg_exists gstreamer1.0-pipewire; then
            pkgs+=(gstreamer1.0-pipewire)
        fi
    elif command -v pulseaudio >/dev/null 2>&1; then
        if apt_pkg_exists gstreamer1.0-pulseaudio; then
            pkgs+=(gstreamer1.0-pulseaudio)
        fi
    elif apt_pkg_exists gstreamer1.0-alsa; then
        pkgs+=(gstreamer1.0-alsa)
    fi

    if [[ ${#pkgs[@]} -gt 0 ]]; then
        info "Installing: ${pkgs[*]}"
        if ! run_priv env DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkgs[@]}"; then
            err "apt-get install failed."
            return 1
        fi
    fi

    if [[ ${#optional_missing[@]} -gt 0 ]]; then
        warn "uxplay is not available in your configured apt repositories."
        info "You can build it from https://github.com/FDH2/UxPlay or upgrade to a newer release."
    fi
}

install_system_dnf() {
    local core=(
        avahi
        gstreamer1-plugins-base
        gstreamer1-plugins-good
        gstreamer1-plugins-bad
        python3
        python3-pip
    )

    if ! command -v uxplay >/dev/null 2>&1; then
        core=(uxplay "${core[@]}")
    else
        info "uxplay is already installed ($(command -v uxplay))."
    fi

    if ! has_priv; then
        warn "sudo not found; cannot run dnf. Install packages manually."
        return 1
    fi

    info "Installing: ${core[*]}"
    if ! run_priv dnf install -y "${core[@]}"; then
        warn "One or more core packages failed to install via dnf."
    fi

    # On Fedora, gstreamer1-libav often comes from RPM Fusion Free.
    info "Installing: gstreamer1-libav"
    if ! run_priv dnf install -y gstreamer1-libav; then
        warn "Could not install gstreamer1-libav (often requires RPM Fusion Free on Fedora)."
        info "Enable RPM Fusion Free and run: sudo dnf install gstreamer1-libav"
    fi
}

install_system_arch() {
    local pkgs=(
        avahi
        gst-plugins-base
        gst-plugins-good
        gst-plugins-bad
        gst-libav
        python
    )

    if ! has_priv; then
        warn "sudo not found; cannot run pacman. Install packages manually."
        return 1
    fi

    if ! command -v uxplay >/dev/null 2>&1 && pacman -Si uxplay >/dev/null 2>&1; then
        pkgs+=(uxplay)
    fi

    info "Installing official packages: ${pkgs[*]}"
    if ! run_priv pacman -S --needed --noconfirm "${pkgs[@]}"; then
        err "pacman install failed."
        return 1
    fi

    if ! command -v uxplay >/dev/null 2>&1; then
        local aur_helper=""
        if command -v paru >/dev/null 2>&1; then
            aur_helper="paru"
        elif command -v yay >/dev/null 2>&1; then
            aur_helper="yay"
        fi

        if [[ -n $aur_helper && $EUID -ne 0 && ( $ASSUME_YES -eq 1 || -t 0 ) ]]; then
            local aur_flags=(--needed)
            if [[ $ASSUME_YES -eq 1 ]]; then
                aur_flags+=(--noconfirm)
            fi
            if ask_yn "uxplay is in the AUR. Install it using $aur_helper?" "Y"; then
                if ! "$aur_helper" -S "${aur_flags[@]}" uxplay; then
                    warn "$aur_helper failed to install uxplay."
                fi
            fi
        elif [[ -n $aur_helper && $EUID -ne 0 ]]; then
            warn "uxplay is in the AUR; run '$aur_helper -S uxplay' interactively to install it."
        elif [[ -n $aur_helper ]]; then
            warn "uxplay is in the AUR; run '$aur_helper -S uxplay' as a non-root user."
        else
            warn "uxplay is not in Arch's official repositories (it lives in the AUR)."
            info "Install an AUR helper (e.g. yay or paru) and run: yay -S uxplay"
            info "Or build from source: https://github.com/FDH2/UxPlay"
        fi
    fi
}

configure_avahi() {
    if have_systemd; then
        if systemctl cat avahi-daemon.service >/dev/null 2>&1; then
            if systemctl is-active --quiet avahi-daemon; then
                if systemctl is-enabled --quiet avahi-daemon 2>/dev/null \
                    || systemctl is-enabled --quiet avahi-daemon.socket 2>/dev/null \
                    || systemctl is-active --quiet avahi-daemon.socket 2>/dev/null; then
                    ok "avahi-daemon is enabled and running"
                    SUM_AVAHI="ok (running)"
                    return
                fi
            fi
            if has_priv && ask_yn "Enable and start avahi-daemon (required for AirPlay discovery)?" "Y"; then
                if run_priv systemctl enable --now avahi-daemon; then
                    ok "avahi-daemon enabled and started"
                    SUM_AVAHI="ok (enabled & started)"
                else
                    warn "Failed to enable/start avahi-daemon."
                    SUM_AVAHI="warn (failed to start)"
                fi
            else
                warn "avahi-daemon is not enabled/running; AirPlay devices may not discover this PC."
                SUM_AVAHI="warn (not running)"
            fi
        else
            warn "avahi-daemon.service not found; install Avahi for AirPlay discovery."
            SUM_AVAHI="warn (not installed)"
        fi
    elif pgrep -x avahi-daemon >/dev/null 2>&1; then
        ok "avahi-daemon is running"
        SUM_AVAHI="ok (running)"
    else
        warn "avahi-daemon does not appear to be running; enable it with your init system."
        SUM_AVAHI="warn (not running)"
    fi
}

step_system_packages() {
    step "System dependencies (uxplay, GStreamer, Avahi)"
    if [[ $SKIP_SYSTEM -eq 1 ]]; then
        info "Skipped (--skip-system)."
    else
        case "$PKG_MGR" in
            apt)    install_system_apt || true ;;
            dnf)    install_system_dnf || true ;;
            pacman) install_system_arch || true ;;
            *)
                warn "Unsupported package manager; please install manually:"
                info "  uxplay, Avahi (avahi-daemon), GStreamer plugins (base, good, bad, libav), Python 3.10+"
                ;;
        esac
    fi

    if command -v uxplay >/dev/null 2>&1; then
        ok "uxplay found ($(command -v uxplay))"
        SUM_UXPLAY="ok"
    else
        if [[ $SKIP_SYSTEM -eq 1 ]]; then
            warn "uxplay not found on PATH (--skip-system was set)."
            SUM_UXPLAY="missing (skipped)"
        else
            err "uxplay not found on PATH. Install it from your package manager or https://github.com/FDH2/UxPlay"
            SUM_UXPLAY="missing"
            HARD_FAILURES=$((HARD_FAILURES + 1))
        fi
    fi

    if [[ $SKIP_SYSTEM -eq 0 ]]; then
        configure_avahi
    else
        if (have_systemd && systemctl is-active --quiet avahi-daemon 2>/dev/null) || pgrep -x avahi-daemon >/dev/null 2>&1; then
            SUM_AVAHI="ok (running)"
        else
            SUM_AVAHI="skipped"
        fi
    fi
}

install_cloudflared_binary() {
    local url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_BIN_ARCH}"
    ensure_tmp_dir
    local tmp_bin="$TMP_DIR/cloudflared"

    info "Downloading cloudflared binary ($CF_BIN_ARCH)..."
    download_file "$url" "$tmp_bin" || return 1
    chmod 755 "$tmp_bin"

    if [[ $EUID -eq 0 ]]; then
        install -m 755 "$tmp_bin" /usr/local/bin/cloudflared
    elif has_priv; then
        run_priv install -m 755 "$tmp_bin" /usr/local/bin/cloudflared
    else
        mkdir -p "$HOME/.local/bin"
        install -m 755 "$tmp_bin" "$HOME/.local/bin/cloudflared"
        if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
            warn "$HOME/.local/bin is not on your PATH; add it so cloudflared can be found."
        fi
    fi
}

step_cloudflared() {
    step "Cover-art tunnel (cloudflared)"
    if command -v cloudflared >/dev/null 2>&1; then
        ok "cloudflared found ($(command -v cloudflared))"
        SUM_CLOUDFLARED="ok"
        return
    fi

    if [[ $SKIP_TUNNEL -eq 1 ]]; then
        info "Skipped (--skip-tunnel)."
        SUM_CLOUDFLARED="skipped"
        return
    fi

    if ! ask_yn "Install cloudflared so Discord can fetch local cover art?" "Y"; then
        info "Skipped. You can run with --no-tunnel --itunes-art / --deezer-art instead."
        SUM_CLOUDFLARED="skipped"
        return
    fi

    local installed=0
    if [[ $PKG_MGR == "pacman" ]] && has_priv; then
        if run_priv pacman -S --needed --noconfirm cloudflared; then
            installed=1
        fi
    elif [[ $PKG_MGR == "apt" && -n $CF_DEB_ARCH ]] && has_priv; then
        ensure_tmp_dir
        local tmp_deb="$TMP_DIR/cloudflared.deb"
        local url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_DEB_ARCH}.deb"
        info "Downloading $url ..."
        if download_file "$url" "$tmp_deb"; then
            chmod 644 "$tmp_deb"
            if run_priv env DEBIAN_FRONTEND=noninteractive apt-get install -y "$tmp_deb"; then
                installed=1
            fi
        fi
    elif [[ $PKG_MGR == "dnf" && -n $CF_RPM_ARCH ]] && has_priv; then
        ensure_tmp_dir
        local tmp_rpm="$TMP_DIR/cloudflared.rpm"
        local url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_RPM_ARCH}.rpm"
        info "Downloading $url ..."
        if download_file "$url" "$tmp_rpm"; then
            chmod 644 "$tmp_rpm"
            if run_priv dnf install -y "$tmp_rpm"; then
                installed=1
            fi
        fi
    fi

    if [[ $installed -eq 0 && -n $CF_BIN_ARCH ]]; then
        if install_cloudflared_binary; then
            installed=1
        fi
    fi

    if [[ $installed -eq 1 ]] && command -v cloudflared >/dev/null 2>&1; then
        ok "cloudflared installed ($(cloudflared --version 2>/dev/null | head -n 1 || echo 'ok'))"
        SUM_CLOUDFLARED="ok (installed)"
    elif [[ $installed -eq 1 ]]; then
        warn "cloudflared was installed but is not on PATH."
        SUM_CLOUDFLARED="warn (not on PATH)"
    else
        warn "Could not install cloudflared automatically."
        info "Download it manually from https://github.com/cloudflare/cloudflared/releases/latest"
        info "Without it, start with --allow-no-tunnel (and optionally --itunes-art / --deezer-art)."
        SUM_CLOUDFLARED="warn (not installed)"
    fi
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

step_firewall() {
    step "Firewall rules for AirPlay"
    if [[ $SKIP_FIREWALL -eq 1 ]]; then
        info "Skipped (--skip-firewall)."
        SUM_FIREWALL="skipped"
        return
    fi

    if ufw_enabled; then
        if ! has_priv; then
            warn "ufw is enabled but sudo is unavailable; allow UDP 5353, TCP 7100/7000/7001, UDP 6000/6001/7011 manually."
            SUM_FIREWALL="warn (manual)"
            return
        fi
        info "Detected active ufw firewall."
        info "Required ports: 5353/udp (mDNS), 7100,7000,7001/tcp, 6000,6001,7011/udp"
        if ask_yn "Allow AirPlay ports in ufw?" "Y"; then
            if run_priv ufw allow 5353/udp \
                && run_priv ufw allow 7100,7000,7001/tcp \
                && run_priv ufw allow 6000,6001,7011/udp; then
                ok "ufw rules added"
                SUM_FIREWALL="ok (ufw configured)"
            else
                warn "Failed to apply one or more ufw rules."
                SUM_FIREWALL="warn (ufw failed)"
            fi
        else
            info "Skipped ufw changes."
            SUM_FIREWALL="skipped (ufw)"
        fi
    elif firewalld_active; then
        if ! has_priv; then
            warn "firewalld is active but sudo is unavailable; allow UDP 5353, TCP 7100/7000/7001, UDP 6000/6001/7011 manually."
            SUM_FIREWALL="warn (manual)"
            return
        fi
        info "Detected active firewalld."
        info "Required ports: 5353/udp (mDNS), 7100,7000,7001/tcp, 6000,6001,7011/udp"
        if ask_yn "Allow AirPlay ports in firewalld?" "Y"; then
            if run_priv firewall-cmd --permanent \
                    --add-port=5353/udp \
                    --add-port=7100/tcp --add-port=7000/tcp --add-port=7001/tcp \
                    --add-port=6000/udp --add-port=6001/udp --add-port=7011/udp \
                && run_priv firewall-cmd --reload; then
                ok "firewalld rules added and reloaded"
                SUM_FIREWALL="ok (firewalld configured)"
            else
                warn "Failed to apply firewalld rules."
                SUM_FIREWALL="warn (firewalld failed)"
            fi
        else
            info "Skipped firewalld changes."
            SUM_FIREWALL="skipped (firewalld)"
        fi
    elif have_systemd && (systemctl is-active --quiet nftables 2>/dev/null || systemctl is-active --quiet iptables 2>/dev/null); then
        warn "nftables/iptables appears active; if your phone cannot see this PC, open:"
        info "  UDP 5353 | TCP 7100, 7000, 7001 | UDP 6000, 6001, 7011"
        SUM_FIREWALL="warn (manual)"
    else
        ok "No active ufw/firewalld detected (no changes needed)"
        SUM_FIREWALL="ok (none active)"
    fi
}

venv_is_healthy() {
    [[ -x "$VENV_DIR/bin/python" && -x "$VENV_DIR/bin/pip" ]] || return 1
    "$VENV_DIR/bin/python" -c "import sys; raise SystemExit(0 if sys.version_info >= (${MIN_PY_MAJOR}, ${MIN_PY_MINOR}) else 1)" >/dev/null 2>&1 || return 1
    "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1 || return 1
    "$VENV_DIR/bin/pip" --version >/dev/null 2>&1 || return 1
}

step_venv() {
    step "Python environment and AirPlayPresence package"

    if ! command -v python3 >/dev/null 2>&1; then
        err "python3 not found. Install Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ and re-run ./install.sh."
        SUM_VENV="failed (no python3)"
        HARD_FAILURES=$((HARD_FAILURES + 1))
        return
    fi

    local py_ver
    py_ver="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
    if ! python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (${MIN_PY_MAJOR}, ${MIN_PY_MINOR}) else 1)"; then
        err "Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ is required (found ${py_ver})."
        SUM_VENV="failed (python ${py_ver})"
        HARD_FAILURES=$((HARD_FAILURES + 1))
        return
    fi
    info "Using python3 ${py_ver} ($(command -v python3))"

    if ! venv_is_healthy; then
        if ! python3 -c 'import venv, ensurepip' >/dev/null 2>&1; then
            err "python3's venv/ensurepip module is missing."
            if [[ $PKG_MGR == "apt" ]]; then
                info "Install it with: sudo apt install python3-venv"
            fi
            SUM_VENV="failed (missing venv module)"
            HARD_FAILURES=$((HARD_FAILURES + 1))
            return
        fi

        if [[ -d "$VENV_DIR" ]]; then
            info "Existing $VENV_DIR is invalid or moved; recreating it..."
            rm -rf "$VENV_DIR"
        else
            info "Creating virtual environment in $VENV_DIR ..."
        fi

        if ! python3 -m venv "$VENV_DIR"; then
            err "Failed to create virtual environment."
            SUM_VENV="failed (venv create)"
            HARD_FAILURES=$((HARD_FAILURES + 1))
            return
        fi
    else
        ok "Existing $VENV_DIR is healthy"
    fi

    info "Upgrading pip..."
    if ! "$VENV_DIR/bin/python" -m pip install --upgrade pip; then
        warn "Could not upgrade pip; continuing with current version."
    fi

    info "Installing AirPlayPresence and pinned dependencies..."
    if ! "$VENV_DIR/bin/python" -m pip install -e .; then
        err "pip install -e . failed."
        SUM_VENV="failed (pip install)"
        HARD_FAILURES=$((HARD_FAILURES + 1))
        return
    fi

    if "$VENV_DIR/bin/python" -c 'import airplay_presence, pypresence, watchdog, dbus_next, textual' >/dev/null 2>&1 \
        && "$VENV_DIR/bin/python" -m airplay_presence --help >/dev/null 2>&1; then
        ok "AirPlayPresence installed and import check passed"
        SUM_VENV="ok"
    else
        err "Package installation verification failed."
        SUM_VENV="failed (verify)"
        HARD_FAILURES=$((HARD_FAILURES + 1))
    fi

    if [[ ! -x run.sh ]]; then
        chmod +x run.sh
    fi
}

write_client_id() {
    local token="$1"
    (
        umask 077
        printf '%s\n' "$token" > "$TOKEN_FILE"
    )
    chmod 600 "$TOKEN_FILE"
}

step_client_id() {
    step "Discord Application ID"

    if [[ -n $CLI_CLIENT_ID ]]; then
        write_client_id "$CLI_CLIENT_ID"
        ok "Saved Discord Application ID to $TOKEN_FILE (mode 600)"
        SUM_CLIENT_ID="ok (saved)"
        return
    fi

    if [[ -n ${DISCORD_CLIENT_ID:-} ]]; then
        ok "Using DISCORD_CLIENT_ID from environment"
        SUM_CLIENT_ID="ok (env)"
        return
    fi

    if [[ -f "$TOKEN_FILE" && -r "$TOKEN_FILE" ]]; then
        local existing
        existing="$(< "$TOKEN_FILE")" || existing=""
        existing="$(trim "$existing")"
        if [[ -n $existing ]]; then
            chmod 600 "$TOKEN_FILE" 2>/dev/null || true
            ok "Existing $TOKEN_FILE found (kept, mode 600)"
            SUM_CLIENT_ID="ok (existing)"
            return
        fi
    fi

    if [[ $ASSUME_YES -eq 1 || ! -t 0 ]]; then
        warn "No Discord Application ID configured yet."
        info "Pass it later with: ./run.sh <APPLICATION_ID>"
        SUM_CLIENT_ID="pending"
        return
    fi

    info "One-time setup (no bot, no OAuth, no secret token):"
    info "  1. Open https://discord.com/developers/applications -> New Application"
    info "  2. Name it (used as a fallback label when the first line is empty)"
    info "  3. Copy the Application ID from General Information"
    printf '\n'

    local entered
    while true; do
        printf '  Paste Application ID (or press Enter to skip for now): '
        if ! read -r entered; then
            printf '\n'
            entered=""
        fi
        entered="$(trim "$entered")"
        if [[ -z $entered ]]; then
            warn "Skipped. Run ./run.sh <APPLICATION_ID> when ready."
            SUM_CLIENT_ID="pending"
            return
        fi
        if valid_client_id "$entered"; then
            write_client_id "$entered"
            ok "Saved Discord Application ID to $TOKEN_FILE (mode 600)"
            SUM_CLIENT_ID="ok (saved)"
            return
        fi
        warn "That doesn't look like a Discord Application ID (expected digits only)."
    done
}

systemd_escape_arg() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//%/%%}"
    s="${s//\"/\\\"}"
    printf '"%s"' "$s"
}

systemd_escape_path() {
    local s="$1"
    s="${s//%/%%}"
    printf '%s' "$s"
}

step_systemd() {
    if [[ $SYSTEMD_MODE == "no" ]]; then
        return
    fi

    if ! have_systemd || [[ $EUID -eq 0 ]]; then
        if [[ $SYSTEMD_MODE == "yes" ]]; then
            warn "systemd user services are unavailable in this environment; skipping."
            SUM_SYSTEMD="skipped (unavailable)"
        fi
        return
    fi

    step "Run at login (optional systemd user service)"

    local want=0
    if [[ $SYSTEMD_MODE == "yes" ]]; then
        want=1
    elif [[ $ASSUME_YES -eq 0 && -t 0 ]]; then
        if ask_yn "Install a systemd user service to run AirPlayPresence at login?" "N"; then
            want=1
        fi
    else
        info "Skipped (pass --systemd to install the user service)."
        return
    fi

    if [[ $want -eq 0 ]]; then
        info "Skipped."
        return
    fi

    local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    local unit_file="$unit_dir/airplaypresence.service"
    local exec_run work_dir
    exec_run="$(systemd_escape_arg "$SCRIPT_DIR/run.sh")"
    work_dir="$(systemd_escape_path "$SCRIPT_DIR")"

    mkdir -p "$unit_dir"
    cat > "$unit_file" <<EOF
[Unit]
Description=AirPlayPresence (AirPlay to Discord Rich Presence)
After=graphical-session.target network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${exec_run} --no-tui --web-ui --no-browser
WorkingDirectory=${work_dir}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

    if ! systemctl --user daemon-reload; then
        warn "systemctl --user daemon-reload failed (is a user session bus active?)."
        info "Unit written to $unit_file"
        SUM_SYSTEMD="warn (reload failed)"
        return
    fi

    if [[ $SUM_CLIENT_ID == ok* ]]; then
        if systemctl --user enable --now airplaypresence.service; then
            ok "Enabled and started airplaypresence.service"
            SUM_SYSTEMD="ok (enabled & started)"
        else
            warn "Unit written to $unit_file, but enabling/starting it failed."
            SUM_SYSTEMD="warn (enable failed)"
        fi
    else
        if systemctl --user enable airplaypresence.service; then
            ok "Enabled airplaypresence.service (not started yet — no Discord Application ID)"
            info "Run ./run.sh <APPLICATION_ID> once or write $TOKEN_FILE, then run:"
            info "  systemctl --user start airplaypresence.service"
            SUM_SYSTEMD="ok (enabled, awaiting ID)"
        else
            warn "Unit written to $unit_file, but enabling it failed."
            SUM_SYSTEMD="warn (enable failed)"
        fi
    fi
}

check_discord_app() {
    local found=""
    local bin
    for bin in discord discord-canary discord-ptb vesktop armcord webcord; do
        if command -v "$bin" >/dev/null 2>&1; then
            found="$bin"
            break
        fi
    done

    if [[ -z $found ]] && command -v flatpak >/dev/null 2>&1; then
        if flatpak list --app 2>/dev/null | grep -q 'com.discordapp.Discord'; then
            found="flatpak (com.discordapp.Discord)"
        fi
    fi

    if [[ -n $found ]]; then
        SUM_DISCORD="ok ($found)"
    else
        SUM_DISCORD="warn (not detected)"
    fi
}

print_summary() {
    check_discord_app

    step "Summary"
    printf '  %-20s %s\n' "uxplay:"            "$SUM_UXPLAY"
    printf '  %-20s %s\n' "avahi-daemon:"      "$SUM_AVAHI"
    printf '  %-20s %s\n' "cloudflared:"       "$SUM_CLOUDFLARED"
    printf '  %-20s %s\n' "firewall:"          "$SUM_FIREWALL"
    printf '  %-20s %s\n' "python venv:"       "$SUM_VENV"
    printf '  %-20s %s\n' "discord app id:"    "$SUM_CLIENT_ID"
    printf '  %-20s %s\n' "discord desktop:"   "$SUM_DISCORD"
    printf '  %-20s %s\n' "systemd service:"   "$SUM_SYSTEMD"
    printf '\n'

    if [[ $SUM_DISCORD == warn* ]]; then
        info "${C_DIM}Make sure the Discord desktop app is installed and running on this machine.${C_RESET}"
    fi

    if [[ $HARD_FAILURES -gt 0 ]]; then
        err "Installation finished with $HARD_FAILURES required item(s) missing or failed. Fix the errors above and re-run ./install.sh."
        exit 1
    fi

    ok "AirPlayPresence is ready!"
    if [[ $SUM_CLIENT_ID == pending ]]; then
        info "Next step: ./run.sh <YOUR_APPLICATION_ID>"
    elif [[ $SUM_SYSTEMD == "ok (enabled & started)" ]]; then
        info "Logs: journalctl --user -u airplaypresence.service -f"
        info "Web UI: http://127.0.0.1:8080"
    else
        info "Start it with: ./run.sh"
        if [[ $ASSUME_YES -eq 0 && -t 0 && -t 1 ]]; then
            printf '\n'
            if ask_yn "Launch AirPlayPresence now?" "N"; then
                exec "$SCRIPT_DIR/run.sh"
            fi
        fi
    fi
}

main() {
    parse_args "$@"
    check_user
    detect_platform
    step_system_packages
    step_cloudflared
    step_firewall
    step_venv
    step_client_id
    step_systemd
    print_summary
}

main "$@"
