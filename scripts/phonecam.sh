#!/usr/bin/env bash
# phonecam.sh — use the Android phone's camera as a webcam ("Phone Camera").
#
# Streams the phone camera over USB (scrcpy) into the v4l2loopback device
# /dev/video10, which Chrome/Teams list as "Phone Camera".
#
# Needs: phone plugged in with USB debugging on (Android 12+), scrcpy,
# and the v4l2loopback module loaded with video_nr=10 exclusive_caps=1
# (loaded at boot by /etc/modules-load.d/v4l2loopback.conf).
#
# Usage: phonecam [front|back] [zoom]   (default: front 1; Ctrl+C stops)
#   zoom is a factor from 1 to 4, e.g. "phonecam front 1.5". It is a centre
#   crop of the 1920x1080 capture, so the picture gets smaller as zoom grows
#   (1 = 1920x1080, 1.5 = 1280x720, 2 = 960x540). It cannot be changed while
#   streaming: stop and start again.
set -euo pipefail

FACING="${1:-front}"
ZOOM="${2:-1}"
DEV=/dev/video10

case "$FACING" in
  front|back) ;;
  *) echo "usage: phonecam [front|back] [zoom 1-4]" >&2; exit 2 ;;
esac

# Centre crop of the 1920x1080 capture, as width:height:x:y (even numbers).
if ! CROP=$(python3 -c '
import sys
z = float(sys.argv[1])
if not 1 <= z <= 4: raise SystemExit(1)
w = int(1920 / z) // 8 * 8
h = int(1080 / z) // 8 * 8
print(f"{w}:{h}:{(1920 - w) // 2 // 2 * 2}:{(1080 - h) // 2 // 2 * 2}")
' "$ZOOM" 2>/dev/null); then
  echo "zoom must be a number from 1 to 4 (got \"$ZOOM\")" >&2; exit 2
fi

# Pin one adb so the SDK copy and the distro copy do not kill each other's server.
export ADB="${ADB:-/usr/bin/adb}"

if [[ ! -e "$DEV" ]]; then
  echo "$DEV is missing: the virtual camera driver is not loaded. Load it with:" >&2
  echo "  sudo modprobe v4l2loopback video_nr=10 card_label=\"Phone Camera\" exclusive_caps=1" >&2
  exit 1
fi

if ! "$ADB" get-state >/dev/null 2>&1; then
  echo "No phone found. Plug it in, unlock it, and check that USB debugging is on" >&2
  echo "(accept the \"Allow USB debugging?\" prompt on the phone if it appears)." >&2
  exit 1
fi

echo "Zoom ${ZOOM}x."
echo "Streaming the $FACING camera to \"Phone Camera\" ($DEV). Ctrl+C to stop."
# stdbuf: scrcpy block-buffers its output when it is not a terminal, which
# hides the "v4l2 sink started" line that camctl waits for.
exec stdbuf -oL -eL scrcpy --video-source=camera --camera-facing="$FACING" \
  --camera-size=1920x1080 --crop="$CROP" --camera-fps=30 \
  --no-audio --no-window --v4l2-sink="$DEV"
