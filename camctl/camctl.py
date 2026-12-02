#!/usr/bin/env python3
"""camctl — local web page to control the phone webcam and the call recorder.

Serves http://127.0.0.1:8787. It holds no state of its own: the camera state
is read from the running scrcpy process, the recorder state from
`callrec info`, so the page stays correct when `phonecam` or `callrec` are
also used from a terminal.

Underneath it runs scripts/phonecam.sh (scrcpy -> /dev/video10) and
scripts/callrec.sh. Standard library only.

Phones older than Android 12 (scrcpy cannot read their camera) use the
browser path instead: camctl tunnels this port to the phone over USB
(`adb reverse`) and opens http://localhost:<port>/phone in its Chrome. That
page sends JPEG frames to /api/frame, and ffmpeg writes them to /dev/video10.
"""
import argparse
import collections
import glob
import json
import math
import os
import re
import signal
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import transcribe

PORT = 8787
ADB = "/usr/bin/adb"
LOOPBACK_DEV = "/dev/video10"
CAPTURE_W, CAPTURE_H = 1920, 1080
ZOOM_MIN, ZOOM_MAX = 1.0, 4.0
SINK_READY = "v4l2 sink started"
WATCH_SECONDS = 3          # how often a dropped camera stream is checked for
SCRCPY_MIN_ANDROID = 12    # scrcpy --video-source=camera needs Android 12
WEB_STALE_SECONDS = 3      # no frame from the phone page for this long = not live
MAX_FRAME_BYTES = 4 << 20
CHROME = "com.android.chrome"
STT_URL = "http://127.0.0.1:8000/v1"
STT_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2"
LANGUAGES = ("auto", "en", "ru", "uk", "de", "fr", "es", "it", "pl", "pt")
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_RECORDING_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.mp3$")


# ---------------------------------------------------------------- pure logic

def parse_adb_devices(text):
    """`adb devices -l` output -> [{serial, state, model}]."""
    devices = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        model = ""
        for part in parts[2:]:
            if part.startswith("model:"):
                model = " ".join(part[len("model:"):].replace("_", " ").split())
        devices.append({"serial": parts[0], "state": parts[1], "model": model})
    return devices


def crop_for_zoom(zoom):
    """Centre crop of the 1920x1080 capture as (w, h, x, y). Mirrors phonecam.sh."""
    w = int(CAPTURE_W / zoom) // 8 * 8
    h = int(CAPTURE_H / zoom) // 8 * 8
    return w, h, (CAPTURE_W - w) // 2 // 2 * 2, (CAPTURE_H - h) // 2 // 2 * 2


def _zoom_from_width(width):
    for tenths in range(int(ZOOM_MIN * 10), int(ZOOM_MAX * 10) + 1):
        if crop_for_zoom(tenths / 10)[0] == width:
            return tenths / 10
    return round(CAPTURE_W / width, 1)


def parse_stream(argv):
    """scrcpy command line -> {facing, zoom, width, height, mic}."""
    facing, width, height = "front", CAPTURE_W, CAPTURE_H
    for arg in argv:
        if arg.startswith("--camera-facing="):
            facing = arg.split("=", 1)[1]
        elif arg.startswith("--crop="):
            try:
                width, height = (int(v) for v in arg.split("=", 1)[1].split(":")[:2])
            except ValueError:
                pass
    return {"facing": facing, "zoom": _zoom_from_width(width),
            "width": width, "height": height, "mic": "--audio-source=mic" in argv}


def validate_stream_request(body):
    """-> (facing, zoom, serial, mic). Raises ValueError with a readable message."""
    facing = body.get("facing", "front")
    if facing not in ("front", "back"):
        raise ValueError("facing must be front or back")
    try:
        zoom = float(body.get("zoom", 1))
    except (TypeError, ValueError):
        raise ValueError("zoom must be a number") from None
    if math.isnan(zoom) or not ZOOM_MIN <= zoom <= ZOOM_MAX:
        raise ValueError("zoom must be between 1 and 4")
    serial = body.get("serial") or None
    if serial is not None and not (isinstance(serial, str) and _SERIAL_RE.match(serial)):
        raise ValueError("serial is not a valid device id")
    mic = body.get("mic", False)
    if not isinstance(mic, bool):
        raise ValueError("mic must be true or false")
    return facing, round(zoom, 1), serial, mic


def parse_sources(text):
    """`callrec sources` output -> {"mic": str, "outputs": [str]}."""
    mic, outputs = None, []
    for line in text.splitlines():
        kind, _, value = line.partition("\t")
        if kind == "mic" and value:
            mic = value
        elif kind == "output" and value:
            outputs.append(value)
    if mic is None:
        raise ValueError("callrec named no microphone")
    return {"mic": mic, "outputs": outputs}


def validate_transcript_request(body):
    """-> (name, language or None). Raises ValueError with a readable message."""
    name = body.get("name") or ""
    if not isinstance(name, str):
        raise ValueError("name must be text")
    language = body.get("language") or "auto"
    if language not in LANGUAGES:
        raise ValueError(f"language must be one of {', '.join(LANGUAGES)}")
    return name, None if language == "auto" else language


def android_major(text):
    """`getprop ro.build.version.release` output -> major version, or None."""
    m = re.match(r"^\s*(\d+)", text or "")
    return int(m.group(1)) if m else None


def jpeg_size(data):
    """(width, height) from a JPEG's frame header, or None if it is not a
    usable JPEG. Even sizes only: the yuv420p output needs them."""
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:                       # fill byte
            i += 1
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                      0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 9 > len(data):
                return None
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            if not (2 <= w <= 4096 and 2 <= h <= 4096) or w % 2 or h % 2:
                return None
            return w, h
        if length < 2:
            return None
        i += 2 + length
    return None


def safe_recording_name(name):
    return bool(_RECORDING_RE.match(name))


def origin_allowed(headers, port):
    """Only this page may call the API: blocks other websites and DNS rebinding."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if headers.get("Host") not in hosts:
        return False
    origin = headers.get("Origin")
    return origin is None or origin in {f"http://{h}" for h in hosts}


def parse_range(header, size):
    """HTTP Range header -> (start, end) inclusive, or None if unusable."""
    m = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if not m.group(1):                       # suffix form: last N bytes
        start, end = max(0, size - int(m.group(2))), size - 1
    else:
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    if start >= size or start > end:
        return None
    return start, end


# ------------------------------------------------------------------ outer I/O

class System:
    """Everything that touches processes or devices. Faked in the tests."""

    def __init__(self):
        self._children = {}

    def run(self, argv, timeout=10, env=None):
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                               env=env, stdin=subprocess.DEVNULL)
            return p.returncode, p.stdout + p.stderr
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)

    def spawn(self, argv, log_path, env=None):
        with open(log_path, "wb") as log:
            child = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True,
                                     env={**os.environ, **(env or {})})
        self._children[child.pid] = child
        return child.pid

    def _reap(self):
        """Collect exited streams we started, so they do not linger as zombies."""
        for pid, child in list(self._children.items()):
            if child.poll() is not None:
                del self._children[pid]

    def scrcpy_procs(self):
        self._reap()
        procs = []
        for path in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                with open(path, "rb") as f:
                    argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
            except OSError:
                continue
            if argv and os.path.basename(argv[0]) == "scrcpy" \
                    and "--video-source=camera" in argv:
                procs.append((int(path.split("/")[2]), argv))
        return sorted(procs)

    def alive(self, pid):
        child = self._children.get(pid)
        if child is not None:
            if child.poll() is None:
                return True
            del self._children[pid]
            return False
        return os.path.exists(f"/proc/{pid}")

    def kill(self, pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    def video_names(self):
        names = []
        for path in glob.glob("/sys/class/video4linux/*/name"):
            try:
                with open(path) as f:
                    names.append(f.read().strip())
            except OSError:
                pass
        return names

    def exists(self, path):
        return os.path.exists(path)

    def read_text(self, path):
        try:
            with open(path, errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def sleep(self, seconds):
        time.sleep(seconds)

    def now(self):
        return time.monotonic()


class FfmpegSink:
    """Feeds JPEG frames to ffmpeg, which writes them to the loopback camera.
    Restarted when the frame size changes (a v4l2 output cannot change size
    while open). Faked in the tests."""

    def __init__(self, device, log_path):
        self.device = device
        self.log_path = log_path
        self.proc = None
        self.size = None
        self.lock = threading.Lock()

    def _argv(self):
        return ["ffmpeg", "-hide_banner", "-loglevel", "error",
                "-fflags", "nobuffer", "-flags", "low_delay",
                "-probesize", "32", "-analyzeduration", "0",
                "-use_wallclock_as_timestamps", "1",
                "-f", "mjpeg", "-i", "pipe:0",
                "-fps_mode", "passthrough", "-vf", "format=yuv420p",
                "-f", "v4l2", self.device]

    def write(self, data, size):
        with self.lock:
            if self.proc is None or self.proc.poll() is not None or size != self.size:
                self._close()
                with open(self.log_path, "ab") as log:
                    self.proc = subprocess.Popen(self._argv(), stdin=subprocess.PIPE,
                                                 stdout=log, stderr=log,
                                                 start_new_session=True)
                self.size = size
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                return True
            except OSError:
                self._close()
                return False

    def close(self):
        with self.lock:
            self._close()

    def _close(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc, self.size = None, None


# ------------------------------------------------------------------------ app

class App:
    def __init__(self, system, recordings_dir, phonecam, callrec, state_dir,
                 sink=None, port=PORT, stt=None, open_capture=None):
        self.sys = system
        self.stt = stt                    # transcribe.SttClient, None = live text off
        self.open_capture = open_capture  # list of sources -> capture
        self.hub = transcribe.Hub()
        self.transcript = None            # the current or last transcribe.Session
        self.tx_lock = threading.Lock()   # one start/stop at a time: no orphaned sessions
        self.sink = sink
        self.port = port          # the phone reaches us on the same port number
        self.android = {}         # serial -> Android major version (or None)
        # {"facing", "zoom", "serial"} while the phone page should be streaming
        self.web = None
        self.web_frames = collections.deque()   # arrival times, last second or so
        self.web_size = None
        self.recordings_dir = recordings_dir
        self.phonecam = phonecam
        self.callrec = callrec
        self.log_path = os.path.join(state_dir, "phonecam.log")
        # (facing, zoom, serial, mic) of the stream the user asked for, None once
        # they stop it. watch_tick() brings a dropped stream back from this.
        self.wanted = None
        self.lock = threading.RLock()

    # -- state

    def state(self):
        phones = self._phones()
        procs = self.sys.scrcpy_procs()
        stream = {"running": False}
        if procs:
            stream = {"running": True, **parse_stream(procs[0][1])}
        elif self.web:
            stream = self._web_stream()
        elif self.wanted:
            stream["reconnecting"] = True
        return {
            "phones": phones,
            "loopback": self.sys.exists(LOOPBACK_DEV),
            "native_webcam": self._native_webcam(),
            "stream": stream,
            "recorder": self._recorder_state(),
            "recordings": self._recordings(),
            "transcript": self.transcript.state() if self.transcript else {"running": False},
        }

    def _phones(self):
        _, adb_out = self.sys.run([ADB, "devices", "-l"], timeout=5)
        phones = parse_adb_devices(adb_out)
        for p in phones:
            if p["state"] == "device":
                p["android"] = self._android(p["serial"])
        return phones

    def _android(self, serial):
        if serial not in self.android:
            rc, out = self.sys.run([ADB, "-s", serial, "shell", "getprop",
                                    "ro.build.version.release"], timeout=5)
            version = android_major(out) if rc == 0 else None
            if version is None:
                return None                      # ask again next time
            self.android[serial] = version
        return self.android[serial]

    def _recorder_state(self):
        _, out = self.sys.run([self.callrec, "info"], timeout=5)
        info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        started = info.get("started")
        return {
            "recording": info.get("state") == "recording",
            "file": info.get("file"),
            "started": int(started) if started and started.isdigit() else None,
            "mic": info.get("mic", ""),
            "mic_muted": info.get("mic_muted") == "yes",
        }

    def _recordings(self, limit=20):
        items = []
        try:
            names = os.listdir(self.recordings_dir)
        except OSError:
            return items
        for name in names:
            if not safe_recording_name(name):
                continue
            try:
                st = os.stat(os.path.join(self.recordings_dir, name))
            except OSError:
                continue
            items.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
        items.sort(key=lambda r: (r["mtime"], r["name"]), reverse=True)
        return items[:limit]

    # -- camera stream

    def stream_stop(self):
        with self.lock:
            self.wanted = None
            self._web_stop()
            return self._stop()

    def stream_start(self, facing, zoom, serial, mic=False):
        """mic: also send the phone's microphone to the "Phone Mic" device.
        Only the scrcpy path can; the browser path ignores it."""
        with self.lock:
            target = serial or self._first_ready()
            version = self._android(target) if target else None
            if version is not None and version < SCRCPY_MIN_ANDROID:
                self.wanted = None
                return self._web_start(facing, zoom, target)
            self.wanted = None
            self._web_stop()
            result = self._start(facing, zoom, serial, mic)
            if result["ok"]:
                self.wanted = (facing, zoom, serial, mic)
            return result

    def _first_ready(self):
        _, adb_out = self.sys.run([ADB, "devices", "-l"], timeout=5)
        ready = [p["serial"] for p in parse_adb_devices(adb_out) if p["state"] == "device"]
        return ready[0] if ready else None

    # -- browser camera (phones too old for scrcpy's camera mode)

    def _web_live(self):
        return bool(self.web_frames) and \
            self.sys.now() - self.web_frames[-1] < WEB_STALE_SECONDS

    def _web_stream(self):
        w = self.web
        if not self._web_live():
            return {"running": False, "waiting": True, "source": "browser",
                    "facing": w["facing"], "zoom": w["zoom"]}
        times = self.web_frames
        span = times[-1] - times[0]
        fps = round((len(times) - 1) / span) if span > 0 else len(times)
        return {"running": True, "source": "browser", "facing": w["facing"],
                "zoom": w["zoom"], "width": self.web_size[0],
                "height": self.web_size[1], "fps": fps}

    def _tunnel(self, serial):
        return self.sys.run([ADB, "-s", serial, "reverse",
                             f"tcp:{self.port}", f"tcp:{self.port}"], timeout=10)

    def _web_start(self, facing, zoom, serial):
        if self.web and self.web["serial"] == serial:
            # The page is already open: it picks the new settings up from
            # its next frame's reply. Reloading it would drop the picture.
            self.web.update(facing=facing, zoom=zoom)
            return {"ok": True}
        self._stop()
        self._web_stop()
        rc, out = self._tunnel(serial)
        if rc != 0:
            return {"ok": False, "error": "Could not connect the phone over USB: "
                    + (out.strip() or "adb reverse failed")}
        adb = [ADB, "-s", serial, "shell"]
        self.sys.run(adb + ["input", "keyevent", "KEYCODE_WAKEUP"], timeout=10)
        url = f"http://localhost:{self.port}/phone"
        # application_id: Chrome reuses one tab for all links from the same
        # app, so repeated starts do not pile up tabs that each send frames.
        rc, _ = self.sys.run(adb + ["am", "start", "-a", "android.intent.action.VIEW",
                                    "-d", url, "-p", CHROME, "--es",
                                    "com.android.browser.application_id", "camctl"],
                             timeout=10)
        if rc != 0:      # no Chrome: let Android pick a browser
            self.sys.run(adb + ["am", "start", "-a", "android.intent.action.VIEW",
                                "-d", url], timeout=10)
        self.web = {"facing": facing, "zoom": zoom, "serial": serial}
        return {"ok": True}

    def _web_stop(self):
        was_on = self.web is not None
        self.web = None
        self.web_frames.clear()
        self.web_size = None
        if was_on and self.sink is not None:
            self.sink.close()

    def web_config(self):
        """What the phone page should be doing; it asks for this, and gets it
        back with every frame it sends."""
        with self.lock:
            if not self.web:
                return {"run": False}
            return {"run": True, "facing": self.web["facing"], "zoom": self.web["zoom"]}

    def web_frame(self, data):
        size = jpeg_size(data)
        if size is None:
            raise ValueError("the frame is not a JPEG image")
        with self.lock:
            if not self.web or self.sink is None:
                return {"run": False}
            now = self.sys.now()
            self.web_frames.append(now)
            while now - self.web_frames[0] > 2:
                self.web_frames.popleft()
            self.web_size = size
            sink = self.sink
        sink.write(data, size)      # outside the lock: may block on ffmpeg
        return self.web_config()

    def watch_tick(self):
        """Called every few seconds: if the stream the user started has gone
        (phone unplugged, another app took the camera), start it again.
        Then live text follows device changes; it can take a few seconds, so
        it never delays the camera."""
        try:
            self._camera_watch()
        finally:
            if self.transcript:
                self.transcript.tick()

    def _camera_watch(self):
        with self.lock:
            if self.web:
                self._web_watch()
                return
            if not self.wanted or self.sys.scrcpy_procs():
                return
            facing, zoom, serial, mic = self.wanted
            _, adb_out = self.sys.run([ADB, "devices", "-l"], timeout=5)
            ready = [p["serial"] for p in parse_adb_devices(adb_out)
                     if p["state"] == "device"]
            if serial not in ready if serial else not ready:
                return
            self._start(facing, zoom, serial, mic)

    def _web_watch(self):
        """adb drops the tunnel when the phone is unplugged; put it back when
        the phone returns. The page keeps retrying by itself."""
        if self._web_live():
            return
        serial = self.web["serial"]
        _, adb_out = self.sys.run([ADB, "devices", "-l"], timeout=5)
        if any(p["serial"] == serial and p["state"] == "device"
               for p in parse_adb_devices(adb_out)):
            self._tunnel(serial)

    def _stop(self):
        deadline = self.sys.now() + 3
        while True:
            procs = self.sys.scrcpy_procs()
            if not procs:
                return {"ok": True}
            if self.sys.now() >= deadline:
                return {"ok": False, "error": "the camera stream did not stop"}
            for pid, _ in procs:
                self.sys.kill(pid)
            self.sys.sleep(0.2)

    def _start(self, facing, zoom, serial, mic=False):
        stopped = self._stop()
        if not stopped["ok"]:
            return stopped
        self._leave_native_webcam(serial)
        env = {"ANDROID_SERIAL": serial} if serial else {}
        argv = [self.phonecam, facing, str(zoom)] + (["mic"] if mic else [])
        pid = self.sys.spawn(argv, self.log_path, env)
        deadline = self.sys.now() + 12
        while self.sys.now() < deadline:
            log = self.sys.read_text(self.log_path)
            if SINK_READY in log:
                return {"ok": True}
            if not self.sys.alive(pid):
                return {"ok": False, "error": self._log_tail(log)}
            self.sys.sleep(0.25)
        self._stop()
        self.sys.kill(pid)
        return {"ok": False, "error": "the camera did not start in time. "
                + self._log_tail(self.sys.read_text(self.log_path))}

    def _native_webcam(self):
        return any("Android Webcam" in n for n in self.sys.video_names())

    def _leave_native_webcam(self, serial):
        """A phone in its built-in USB Webcam mode keeps the camera for itself,
        and scrcpy then fails with "limit for number of open cameras". Switch
        its USB mode to plain (adb stays up) and wait for it to come back."""
        if not self._native_webcam():
            return
        adb = [ADB] + (["-s", serial] if serial else [])
        self.sys.run(adb + ["shell", "svc", "usb", "setFunctions"], timeout=10)
        self.sys.run(adb + ["wait-for-device"], timeout=15)
        deadline = self.sys.now() + 5
        while self._native_webcam() and self.sys.now() < deadline:
            self.sys.sleep(0.25)

    @staticmethod
    def _log_tail(log, lines=4):
        if "limit for number of open cameras" in log:
            return ("The phone's camera is in use by another app on the phone "
                    "(or by its own Webcam mode). Close the camera app there and try again.")
        tail = [ln for ln in log.strip().splitlines() if ln.strip()][-lines:]
        return "\n".join(tail) or "the camera stream exited without a message"

    # -- recorder

    def recorder(self, action, name=None):
        if action == "start":
            argv = [self.callrec, "start"]
            clean = re.sub(r"[^A-Za-z0-9]+", "_", name or "").strip("_")[:60]
            if clean:
                argv.append(clean)
        elif action == "stop":
            argv = [self.callrec, "stop"]
        else:
            raise ValueError("action must be start or stop")
        rc, out = self.sys.run(argv, timeout=20)
        if rc != 0:
            return {"ok": False, "error": out.strip() or "the recorder command failed"}
        return {"ok": True}


    # -- live text

    def _audio_sources(self):
        rc, out = self.sys.run([self.callrec, "sources"], timeout=10)
        if rc != 0:
            raise RuntimeError(out.strip() or "callrec found no audio devices")
        return parse_sources(out)

    def transcript_start(self, name, language):
        if self.stt is None:
            return {"ok": False, "error": "live text is not set up"}
        with self.tx_lock:
            if self.transcript:
                self.transcript.stop()
            self.transcript = transcribe.Session(name, language, self._audio_sources,
                                                 self.open_capture, self.stt, self.hub,
                                                 self.recordings_dir)
            self.transcript.start()
        return {"ok": True}

    def transcript_stop(self):
        with self.tx_lock:
            if self.transcript:
                self.transcript.stop()
        return {"ok": True}


# ----------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "camctl"
    protocol_version = "HTTP/1.1"     # keep-alive: the phone page sends ~30 frames/s
    disable_nagle_algorithm = True    # else each reply waits ~40 ms for a delayed ACK

    def log_message(self, *args):
        pass

    @property
    def app(self):
        return self.server.app

    def _send(self, status, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self):
        if origin_allowed(self.headers, self.server.server_address[1]):
            return True
        self.close_connection = True      # the request body is left unread
        self._send(403, {"error": "forbidden"})
        return False

    def do_GET(self):
        if not self._allowed():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/phone"):
            page = "index.html" if path == "/" else "phone.html"
            with open(os.path.join(HERE, page), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif path == "/api/phone":
            self._send(200, self.app.web_config())
        elif path == "/api/state":
            self._send(200, self.app.state())
        elif path == "/api/transcript":
            t = self.app.transcript
            self._send(200, {"session": t.state() if t else {"running": False},
                             "lines": self.app.hub.lines()})
        elif path == "/api/transcript/stream":
            self._event_stream()
        elif path.startswith("/recordings/"):
            self._recording(urllib.parse.unquote(path[len("/recordings/"):]))
        else:
            self._send(404, {"error": "not found"})

    def _recording(self, name):
        full = os.path.join(self.app.recordings_dir, name)
        if not safe_recording_name(name) or not os.path.isfile(full):
            self._send(404, {"error": "not found"})
            return
        size = os.path.getsize(full)
        rng = parse_range(self.headers["Range"], size) if self.headers.get("Range") else None
        start, end = rng if rng else (0, size - 1)
        with open(full, "rb") as f:
            f.seek(start)
            data = f.read(max(0, end - start + 1))
        extra = {"Accept-Ranges": "bytes"}
        if rng:
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self._send(206 if rng else 200, data, "audio/mpeg", extra)

    def do_POST(self):
        if not self._allowed():
            return
        path = urllib.parse.urlsplit(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        limit = MAX_FRAME_BYTES if path == "/api/frame" else 65536
        if not 0 <= length <= limit:
            self.close_connection = True
            self._send(413 if length > limit else 400, {"error": "bad request size"})
            return
        raw = self.rfile.read(length)
        if path == "/api/frame":
            try:
                self._send(200, self.app.web_frame(raw))
            except ValueError as e:
                self._send(400, {"error": str(e)})
            return
        if path not in ("/api/stream", "/api/recorder", "/api/transcript"):
            self._send(404, {"error": "not found"})
            return
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                raise ValueError("the request body must be a JSON object")
            if path == "/api/stream":
                result = self._stream(body)
            elif path == "/api/transcript":
                result = self._transcript(body)
            else:
                result = self.app.recorder(body.get("action"), body.get("name"))
        except ValueError as e:                      # includes JSONDecodeError
            self._send(400, {"error": str(e)})
            return
        result["state"] = self.app.state()
        self._send(200, result)

    def _stream(self, body):
        action = body.get("action")
        if action == "stop":
            return self.app.stream_stop()
        if action != "start":
            raise ValueError("action must be start or stop")
        return self.app.stream_start(*validate_stream_request(body))


    def _transcript(self, body):
        action = body.get("action")
        if action == "stop":
            return self.app.transcript_stop()
        if action != "start":
            raise ValueError("action must be start or stop")
        return self.app.transcript_start(*validate_transcript_request(body))

    def _event_stream(self):
        """Server-Sent Events: the live text feed, until the client goes away."""
        try:
            last_id = int(self.headers.get("Last-Event-ID", ""))
        except ValueError:
            last_id = None
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sub = self.app.hub.subscribe(last_id)
        try:
            while True:
                item = sub.get(transcribe.SSE_KEEPALIVE_S)
                if item is None:
                    if sub.lost:
                        return          # too far behind; the client resumes by id
                    self.wfile.write(b": keepalive\n\n")
                    continue
                event_id, event = item
                data = json.dumps(event, ensure_ascii=False)
                self.wfile.write(f"id: {event_id}\ndata: {data}\n\n".encode())
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            sub.close()


def make_server(app, port=PORT):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.app = app
    app.port = server.server_address[1]
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    state_dir = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "camctl")
    os.makedirs(state_dir, exist_ok=True)
    app = App(System(),
              recordings_dir=os.environ.get("CALLREC_DIR",
                                            os.path.expanduser("~/Recordings/calls")),
              phonecam=os.path.join(REPO, "scripts", "phonecam.sh"),
              callrec=os.path.join(REPO, "scripts", "callrec.sh"),
              state_dir=state_dir,
              sink=FfmpegSink(LOOPBACK_DEV, os.path.join(state_dir, "ffmpeg.log")),
              stt=transcribe.SttClient(os.environ.get("CAMCTL_STT_URL", STT_URL),
                                       os.environ.get("CAMCTL_STT_MODEL", STT_MODEL)),
              open_capture=lambda srcs: transcribe.FfmpegCapture(
                  srcs, os.path.join(state_dir, "capture.log")))
    server = make_server(app, args.port)

    def watch():
        while True:
            time.sleep(WATCH_SECONDS)
            try:
                app.watch_tick()
            except Exception as exc:        # keep watching whatever happens
                print(f"camctl: watch failed: {exc}", flush=True)

    threading.Thread(target=watch, daemon=True).start()
    print(f"camctl: http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
