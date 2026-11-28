#!/usr/bin/env bash
# camctl.sh — open the Camera Control page (phone webcam + call recorder).
#
# Starts the local control program (camctl/camctl.py, http://127.0.0.1:8787)
# in the background if it is not already running, then opens the page.
#
# Usage: camctl          open the page (starting the program if needed)
#        camctl stop     stop the control program (camera and recorder keep running)
#        camctl status
set -euo pipefail

PORT=8787
URL="http://127.0.0.1:$PORT/"
REPO="$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")"
STATE_DIR="${XDG_RUNTIME_DIR:-/tmp}/camctl"
mkdir -p "$STATE_DIR"

up() { curl -fs -o /dev/null --max-time 2 "${URL}api/state"; }

case "${1:-open}" in
  open)
    if ! up; then
      setsid nohup python3 "$REPO/camctl/camctl.py" --port "$PORT" \
        >"$STATE_DIR/server.log" 2>&1 </dev/null &
      for _ in $(seq 1 30); do
        up && break
        read -r -t 0.2 <> <(:) || true
      done
      if ! up; then
        echo "The control program did not start:" >&2
        tail -5 "$STATE_DIR/server.log" >&2
        exit 1
      fi
    fi
    echo "Camera Control: $URL"
    xdg-open "$URL" >/dev/null 2>&1 || true
    ;;
  stop)
    pkill -f "^python3 (.*/)?camctl\.py( |$)" && echo "Stopped." || echo "Not running."
    ;;
  status)
    if up; then echo "Running at $URL"; else echo "Not running."; fi
    ;;
  *) echo "usage: camctl [stop|status]" >&2; exit 2 ;;
esac
