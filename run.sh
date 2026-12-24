#!/usr/bin/env bash
# Launch AirPlayPresence with default parameters.
#
# Usage:
#   ./run.sh                 - use the token stored in .client-id (repo root)
#   ./run.sh <CLIENT_ID>     - store the token in .client-id and run
#   ./run.sh --client-id X   - same as above
#   ./run.sh -- <extra args> - extra args are passed to the program
# The full DEBUG log (exceptions, Discord payloads, timers, all uxplay
# output) is always written to .run/airplay-presence.log; pass --log FILE
# in the extra args to write it somewhere else instead.
# Useful extra args (see .venv/bin/python -m airplay_presence -h):
#   --itunes-art  look up cover art on iTunes before uploading
#
# Examples:
#   ./run.sh -- --log /tmp/dbg.log # log to a custom file instead of .run/
#   ./run.sh -- --itunes-art       # extra CLI flags go after --
set -euo pipefail
cd "$(dirname "$0")"

TOKEN_FILE=".client-id"
PID_DIR=".run"

token=""
passthrough=()
while [[ $# -gt 0 ]]; do
    case $1 in
        --client-id)
            [[ $# -ge 2 ]] || { echo "error: --client-id needs a value" >&2; exit 1; }
            token=$2; shift 2 ;;
        --)
            shift
            passthrough+=("$@")
            break ;;
        *)
            passthrough+=("$1")
            shift ;;
    esac
done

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

if [[ -z ${DISCORD_CLIENT_ID:-} && ! -f $TOKEN_FILE ]]; then
    echo "error: no Discord client ID" >&2
    echo "  pass one:   ./run.sh <CLIENT_ID>" >&2
    echo "  or set env: DISCORD_CLIENT_ID=<CLIENT_ID> ./run.sh" >&2
    echo "  or store:   echo <CLIENT_ID> > $PWD/$TOKEN_FILE" >&2
    exit 1
fi

if [[ ! -x .venv/bin/python ]]; then
    echo "creating virtualenv (.venv) ..."
    python3 -m venv .venv
    .venv/bin/pip install --quiet --upgrade pip scikit-build-core pybind11
    .venv/bin/pip install --quiet --no-build-isolation -e .
elif ! .venv/bin/python -c "import airplay_presence._airplay" >/dev/null 2>&1; then
    .venv/bin/pip install --quiet --no-build-isolation --no-deps -e .
fi

mkdir -p "$PID_DIR"
echo $$ > "$PID_DIR/launcher.pid"

# Always persist the full DEBUG log (default .run/airplay-presence.log) so a
# session stays diagnosable after the TUI and its ring buffer are gone —
# unless the caller passed their own --log/--log=FILE in the extra args.
have_log=0
for arg in "${passthrough[@]}"; do
    case $arg in
        --log|--log=*) have_log=1 ;;
    esac
done
if [[ $have_log -eq 0 ]]; then
    passthrough+=(--log)
fi

exec .venv/bin/python -m airplay_presence "${passthrough[@]}"
