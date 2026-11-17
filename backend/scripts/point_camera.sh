#!/bin/sh
# Host-side helper: upload camera_point_backend.sh over UART and run it.
#
# Usage:
#   ./point_camera.sh 10.209.203.201
#   ./point_camera.sh                 # reads PUBLIC_HOST from ../.env
#   ./point_camera.sh --remove
#   CAMERA_PORT=/dev/ttyUSB1 ./point_camera.sh 10.209.203.201
#
# Close picocom/minicom first; camera_serial.py needs exclusive access to the
# UART.

set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BACKEND=$(CDPATH= cd -- "$HERE/.." && pwd)
SERIAL="$BACKEND/../aiwit_mitm/camera_serial.py"
PORT=${CAMERA_PORT:-/dev/ttyUSB0}
REMOTE_SCRIPT="$HERE/camera_point_backend.sh"

usage() {
    cat <<'EOF'
usage: point_camera.sh <backend-ip>
       point_camera.sh --remove
       point_camera.sh --print

The IP can also come from PUBLIC_HOST in backend/.env.
EOF
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    usage
    exit 0
fi

if [ ! -f "$SERIAL" ]; then
    echo "[-] missing $SERIAL" >&2
    exit 1
fi
if [ ! -f "$REMOTE_SCRIPT" ]; then
    echo "[-] missing $REMOTE_SCRIPT" >&2
    exit 1
fi

if [ "${1:-}" = "--remove" ] || [ "${1:-}" = "--print" ]; then
    ACTION="$1"
    shift || true
    exec python3 "$SERIAL" --port "$PORT" script "$REMOTE_SCRIPT" "$ACTION"
fi

IP=${1:-}
if [ -z "$IP" ] && [ -f "$BACKEND/.env" ]; then
    IP=$(sed -n 's/^PUBLIC_HOST=//p' "$BACKEND/.env" | head -n 1)
fi
if [ -z "$IP" ]; then
    usage >&2
    exit 1
fi

if command -v fuser >/dev/null 2>&1 && fuser "$PORT" >/dev/null 2>&1; then
    echo "[-] $PORT is busy; close picocom/minicom first" >&2
    fuser -v "$PORT" >&2 || true
    exit 1
fi

echo "[*] uploading camera_point_backend.sh to $PORT and pointing it at $IP"
exec python3 "$SERIAL" --port "$PORT" script "$REMOTE_SCRIPT" "$IP"
