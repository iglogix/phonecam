#!/usr/bin/env bash
# callrec.sh — record both sides of a call (Teams, Meet, ...) to one MP3.
#
# Mixes one microphone with the monitor of every output device, so the other
# side is captured whether the call plays through the speakers or a headset.
# Works for any app; nothing is visible to the other participants.
#
# Usage:
#   callrec            start recording, or stop it if it is already running
#   callrec status     say whether it is recording
#   callrec start [name] | callrec stop     explicit forms
#   callrec info       machine-readable state (key=value lines, used by camctl)
#   callrec sources    the mic and output devices a recording would use (camctl)
#
# Recording runs in the background; the terminal can be closed.
# Files go to ~/Recordings/calls (override: CALLREC_DIR).
# Microphone: the phone's mic ("Phone Mic") while `phonecam ... mic` streams it,
# else a connected Bluetooth headset mic, else the system default
# (override: CALLREC_MIC=<source node.name>).
set -euo pipefail

OUT_DIR="${CALLREC_DIR:-$HOME/Recordings/calls}"
STATE_DIR="${XDG_RUNTIME_DIR:-/tmp}/callrec"
PID_FILE="$STATE_DIR/pid"
OUT_FILE="$STATE_DIR/out"
LOG_FILE="$STATE_DIR/log"
mkdir -p "$STATE_DIR"

say() {
  echo "$1"
  notify-send -a callrec "Call recorder" "$1" 2>/dev/null || true
}

running() {
  [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null \
    && grep -q ffmpeg "/proc/$(cat "$PID_FILE")/comm" 2>/dev/null
}

# Prints "<node.name>\t<description>\t<yes|no muted>" lines for the given media.class.
nodes() {
  pw-dump | python3 -c '
import json, sys
for o in json.load(sys.stdin):
    p = (o.get("info") or {}).get("props") or {}
    if p.get("media.class") == sys.argv[1] and p.get("node.name"):
        props = ((o["info"].get("params") or {}).get("Props") or [{}])[0]
        print("\t".join([p["node.name"], p.get("node.description") or p["node.name"],
                         "yes" if props.get("mute") else "no"]))
' "$1"
}

# True while a scrcpy stream sends the phone's mic to "Phone Mic" (phonecam mic).
phone_mic_live() {
  local pid
  for pid in $(pgrep -x scrcpy); do
    tr '\0' '\n' <"/proc/$pid/cmdline" 2>/dev/null | grep -qx -- '--audio-source=mic' && return 0
  done
  return 1
}

# Sets mic (ffmpeg pulse source), mic_label and mic_muted (yes|no).
pick_mic() {
  local bt pm
  if [[ -n "${CALLREC_MIC:-}" ]]; then
    mic="$CALLREC_MIC"; mic_label="$CALLREC_MIC"; mic_muted=no
  elif phone_mic_live && pm=$(nodes Audio/Source | grep -m1 $'^phone_mic\t'); then
    IFS=$'\t' read -r mic mic_label mic_muted <<<"$pm"
  elif bt=$(nodes Audio/Source | grep -m1 '^bluez_input'); then
    IFS=$'\t' read -r mic mic_label mic_muted <<<"$bt"
  else
    mic="@DEFAULT_SOURCE@"
    mic_label="$(wpctl inspect @DEFAULT_AUDIO_SOURCE@ 2>/dev/null | sed -n 's/.*node.description = "\(.*\)"/\1/p')"
    mic_muted=no
    wpctl get-volume @DEFAULT_AUDIO_SOURCE@ 2>/dev/null | grep -q MUTED && mic_muted=yes
  fi
  return 0
}

# Sets the array `sinks`: every output device. phone_mic_feed is the Phone
# Mic's internal input, not something heard.
sinks() {
  mapfile -t sinks < <(nodes Audio/Sink | cut -f1 | grep -vx phone_mic_feed || true)
  if (( ${#sinks[@]} == 0 )); then
    echo "No output devices found (is PipeWire running?)." >&2; return 1
  fi
}

# What a recording started now would hear, one per line (used by camctl's
# live text): "mic<TAB><source>", then "output<TAB><sink>.monitor" lines.
sources() {
  local mic mic_label mic_muted s
  sinks || return 1
  pick_mic
  printf 'mic\t%s\n' "$mic"
  for s in "${sinks[@]}"; do printf 'output\t%s.monitor\n' "$s"; done
}

info() {
  local mic mic_label mic_muted
  pick_mic
  if running; then
    echo "state=recording"
    echo "file=$(cat "$OUT_FILE")"
    echo "started=$(stat -c %Y "$PID_FILE")"
  else
    echo "state=idle"
  fi
  echo "mic=$mic_label"
  echo "mic_muted=$mic_muted"
}

start() {
  if running; then
    echo "Already recording to $(cat "$OUT_FILE")"; return 0
  fi
  local name="${1:-call}" out mic mic_label mic_muted n
  mkdir -p "$OUT_DIR"
  out="$OUT_DIR/$(date +%F_%H%M%S)_${name// /_}.mp3"

  sinks || return 1

  pick_mic
  if [[ "$mic_muted" == yes ]]; then
    echo "WARNING: microphone \"$mic_label\" is muted; your own voice will not be recorded." >&2
    echo "         Unmute it with: wpctl set-mute @DEFAULT_AUDIO_SOURCE@ 0" >&2
  fi

  local args=(-f pulse -thread_queue_size 1024 -i "$mic")
  for s in "${sinks[@]}"; do
    args+=(-f pulse -thread_queue_size 1024 -i "$s.monitor")
  done
  n=$(( ${#sinks[@]} + 1 ))

  setsid nohup ffmpeg -hide_banner -loglevel warning -nostdin "${args[@]}" \
    -filter_complex "amix=inputs=$n:duration=longest:dropout_transition=0:normalize=0,aresample=async=1" \
    -ac 1 -c:a libmp3lame -b:a 64k -flush_packets 1 "$out" >"$LOG_FILE" 2>&1 &
  echo $! >"$PID_FILE"
  echo "$out" >"$OUT_FILE"

  # Wait until audio is actually being written (the devices take a second or
  # two to open), so "started" is only announced once nothing is being missed.
  local i
  for i in $(seq 1 40); do
    [[ -f "$out" ]] && (( $(stat -c %s "$out") > 4000 )) && break
    running || break
    read -r -t 0.3 <> <(:) || true
  done
  if ! running; then
    echo "Recording failed to start:" >&2; tail -5 "$LOG_FILE" >&2; return 1
  fi
  say "RECORDING STARTED (mic: $mic_label). Run callrec again to stop."
  echo "File: $out"
}

stop() {
  if ! running; then
    echo "Not recording."; return 0
  fi
  local pid out i
  pid="$(cat "$PID_FILE")"; out="$(cat "$OUT_FILE")"
  kill -INT "$pid"
  for i in $(seq 1 50); do
    kill -0 "$pid" 2>/dev/null || break
    read -r -t 0.1 <> <(:) || true
  done
  kill -0 "$pid" 2>/dev/null && kill -TERM "$pid"
  rm -f "$PID_FILE"
  say "RECORDING STOPPED. Saved: $out"
}

case "${1:-toggle}" in
  toggle) if running; then stop; else start; fi ;;
  start)  start "${2:-}" ;;
  stop)   stop ;;
  info)   info ;;
  sources) sources ;;
  status) if running; then echo "Recording to $(cat "$OUT_FILE")"; else echo "Not recording."; fi ;;
  *) echo "usage: callrec [start [name] | stop | status | info | sources]" >&2; exit 2 ;;
esac
