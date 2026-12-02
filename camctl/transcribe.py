"""Live call text: capture each side of a call, cut it into phrases at pauses,
transcribe them with a local speaches server, and publish the text.

Standard library only. Audio everywhere is 16 kHz mono signed 16-bit
little-endian, in frames of 20 ms.
"""
import array
import collections
import http.client
import io
import itertools
import json
import math
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from datetime import datetime, timedelta

RATE = 16000
FRAME_MS = 20
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2      # 640

# Phrase detection (see the design doc; tuned on recorded calls).
START_SPEECH_MS = 100      # this much speech opens a phrase
PREROLL_MS = 300           # audio kept from before the opening, for first syllables
END_SILENCE_MS = 500       # this much non-speech closes a phrase (600 left 12% of phrases
                           # running into MAX_PHRASE_S on recorded calls; 400 split sentences)
MAX_PHRASE_S = 10          # longer phrases are cut ...
CUT_SEARCH_S = 2           # ... at the quietest moment of their last 2 s
CUT_WINDOW_MS = 100
MIN_SPEECH_MS = 300        # phrases with less speech than this are dropped
DRAFT_EVERY_S = 1.0        # a draft of an open phrase this often
ABS_MIN_RMS = 300          # never speech below this loudness
SPEECH_RATIO = 3.0         # speech = this many times the noise floor

# Session behaviour.
FINAL_MAX_WAIT_S = 5
SOURCES_EVERY_S = 3
KEEPWARM_S = 240
SILENT_SIDE_WARN_S = 60
NO_SPEECH_MAX = 0.6        # a segment above this is probably not speech
REPLAY_EVENTS = 2000
SSE_KEEPALIVE_S = 15


def _frames(ms):
    return max(1, ms // FRAME_MS)


def frame_rms(frame):
    """Root-mean-square loudness of 16-bit samples."""
    samples = array.array("h")
    samples.frombytes(frame[:len(frame) - len(frame) % 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


Phrase = collections.namedtuple("Phrase", "kind pcm start_s end_s")


class PhraseDetector:
    """Feed 20 ms frames; get drafts of the open phrase and finished phrases.

    Times are seconds of audio since the detector started.
    """

    def __init__(self):
        self._n = 0                       # frames seen
        self._floor = None                # noise floor (RMS)
        self._recent = collections.deque(maxlen=_frames(PREROLL_MS) + _frames(START_SPEECH_MS))
        self._run = 0                     # consecutive speech frames while idle
        self._phrase = None               # list of (frame, rms, is_speech) while open
        self._start = 0                   # frame index where the open phrase starts
        self._silence = 0                 # consecutive non-speech frames in the phrase
        self._next_draft = 0
        self.last_voice_s = None

    def _is_speech(self, rms):
        if self._floor is None:
            # Capped, so audio that starts mid-sentence is not taken as noise.
            self._floor = min(rms, ABS_MIN_RMS)
        speech = rms > max(ABS_MIN_RMS, self._floor * SPEECH_RATIO)
        if not speech:
            weight = 0.3 if rms < self._floor else 0.005    # fast down, slow up
            self._floor += (rms - self._floor) * weight
        return speech

    def push(self, frame):
        rms = frame_rms(frame)
        speech = self._is_speech(rms)
        index = self._n
        self._n += 1
        if speech:
            self.last_voice_s = self._n * FRAME_MS / 1000
        if self._phrase is None:
            return self._idle(frame, rms, speech, index)
        return self._open(frame, rms, speech)

    def flush(self):
        """Finish an open phrase now (end of audio, or stop)."""
        out = []
        if self._phrase is not None:
            out = self._finish(len(self._phrase))
        self._recent.clear()
        self._run = 0
        return out

    # -- states

    def _idle(self, frame, rms, speech, index):
        self._recent.append((frame, rms, speech))
        self._run = self._run + 1 if speech else 0
        if self._run < _frames(START_SPEECH_MS):
            return []
        keep = min(len(self._recent), _frames(PREROLL_MS) + self._run)
        self._phrase = list(self._recent)[-keep:]
        self._start = index + 1 - keep
        self._silence = 0
        self._next_draft = _frames(int(DRAFT_EVERY_S * 1000))
        self._recent.clear()
        self._run = 0
        return []

    def _open(self, frame, rms, speech):
        self._phrase.append((frame, rms, speech))
        self._silence = 0 if speech else self._silence + 1
        if self._silence >= _frames(END_SILENCE_MS):
            return self._finish(len(self._phrase))
        if len(self._phrase) >= _frames(MAX_PHRASE_S * 1000):
            return self._finish(self._cut_point(), carry_on=True)
        if len(self._phrase) >= self._next_draft:
            self._next_draft += _frames(int(DRAFT_EVERY_S * 1000))
            return [self._make("draft", len(self._phrase))]
        return []

    # -- helpers

    def _cut_point(self):
        """Frame count to keep: the middle of the quietest window near the end."""
        window = _frames(CUT_WINDOW_MS)
        first = len(self._phrase) - _frames(CUT_SEARCH_S * 1000)
        loud = [rms for _, rms, _ in self._phrase]
        best = min(range(first, len(loud) - window + 1),
                   key=lambda i: sum(loud[i:i + window]))
        return best + window // 2

    def _make(self, kind, count):
        pcm = b"".join(f for f, _, _ in self._phrase[:count])
        start = self._start * FRAME_MS / 1000
        return Phrase(kind, pcm, start, start + count * FRAME_MS / 1000)

    def _finish(self, count, carry_on=False):
        speech = sum(1 for _, _, s in self._phrase[:count] if s)
        out = []
        if speech >= _frames(MIN_SPEECH_MS):
            out.append(self._make("final", count))
        rest = self._phrase[count:]
        if carry_on:
            self._start += count
            self._phrase = rest
            self._silence = 0
            for _, _, s in rest:
                self._silence = 0 if s else self._silence + 1
            self._next_draft = _frames(int(DRAFT_EVERY_S * 1000))
            while self._next_draft <= len(rest):
                self._next_draft += _frames(int(DRAFT_EVERY_S * 1000))
        else:
            self._phrase = None
        return out


# ------------------------------------------------------- speech recogniser

# Whisper invents these during silence or music; never show them.
# Only subtitle/video sign-offs: "Thank you." or "Bye." are real call speech.
SILENCE_PHRASES = {
    "thanks for watching!", "thanks for watching.", "thank you for watching.",
    "thank you for watching!", "thank you for watching", "please subscribe.",
    "subscribe to the channel.",
    "продолжение следует...", "продолжение следует…", "продолжение следует",
    "спасибо за внимание.", "спасибо за просмотр!", "спасибо за просмотр.",
    "субтитры сделал dimatorzok", "субтитры создавал dimatorzok",
    "редактор субтитров а.семкин корректор а.егорова",
}


def wav_bytes(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def clean_text(result):
    """The text worth showing from a verbose_json result, or None."""
    text = (result.get("text") or "").strip()
    if not text or text.lower() in SILENCE_PHRASES:
        return None
    segments = result.get("segments") or []
    if segments and all((s.get("no_speech_prob") or 0) > NO_SPEECH_MAX for s in segments):
        return None
    return text


class SttError(Exception):
    pass


class SttClient:
    """OpenAI-style /audio/transcriptions on a speaches server."""

    def __init__(self, base_url, model, timeout=15):
        self.url = base_url.rstrip("/") + "/audio/transcriptions"
        self.model = model
        self.timeout = timeout

    def transcribe(self, pcm, language):
        fields = {"model": self.model, "response_format": "verbose_json",
                  "vad_filter": "true", "temperature": "0"}
        if language:
            fields["language"] = language
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
                         f"\r\n\r\n{value}\r\n".encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                     f'filename="audio.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
                     + wav_bytes(pcm) + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(
            self.url, data=b"".join(parts), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            e.close()
            raise SttError(f"the speech recogniser answered {e.code}") from e
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", e)
            raise SttError(f"the speech recogniser is unreachable ({reason})") from e

    def warm(self):
        """Load the model (speaches unloads it after 5 idle minutes)."""
        self.transcribe(b"\0\0" * RATE, None)


# ------------------------------------------------------------- publishing

class Subscription:
    """One reader of the hub. Replayed events first, then live ones."""

    MAX_QUEUED = 1000

    def __init__(self, hub, replay):
        self._hub = hub
        self._replay = collections.deque(replay)
        self._queue = queue.Queue(maxsize=self.MAX_QUEUED)
        self.lost = False       # fell too far behind; reconnect with Last-Event-ID

    def _offer(self, item):
        if self.lost:
            return
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self.lost = True

    def get(self, timeout):
        """(id, event), or None on timeout or once lost."""
        if self._replay:
            return self._replay.popleft()
        if self.lost:
            return None
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        self._hub._unsubscribe(self)


class Hub:
    """Numbers events, keeps recent ones for resuming, fans them out."""

    def __init__(self, replay=REPLAY_EVENTS):
        self._lock = threading.Lock()
        self._next = 1
        self._recent = collections.deque(maxlen=replay)
        self._session = None
        self._lines = []            # (id, event) of the current session's lines and gaps
        self._subs = []

    def begin_session(self, session):
        with self._lock:
            self._session = session
            self._lines = []

    def publish(self, event):
        with self._lock:
            event_id = self._next
            self._next += 1
            item = (event_id, event)
            self._recent.append(item)
            if event.get("type") in ("line", "gap") and event.get("session") == self._session:
                self._lines.append(item)
            for sub in self._subs:
                sub._offer(item)
        return event_id

    def lines(self):
        with self._lock:
            return [e for _, e in self._lines]

    def subscribe(self, last_id):
        with self._lock:
            newest = self._next - 1
            oldest = self._recent[0][0] if self._recent else self._next
            if last_id is not None and oldest - 1 <= last_id <= newest:
                replay = [item for item in self._recent if item[0] > last_id]
            else:
                replay = list(self._lines)
            sub = Subscription(self, replay)
            self._subs.append(sub)
        return sub

    def subscribers(self):
        with self._lock:
            return len(self._subs)

    def _unsubscribe(self, sub):
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)


def session_name(started, name):
    clean = re.sub(r"[^A-Za-z0-9]+", "_", name or "").strip("_")[:60] or "call"
    return f"{started:%Y-%m-%d_%H%M%S}_{clean}"


class TranscriptFiles:
    """<session>.transcript.jsonl and .txt, plus current.transcript.* (same files)."""

    def __init__(self, folder, session):
        os.makedirs(folder, exist_ok=True)
        # current.transcript.* and <session>.transcript.* are two names for
        # the same file (a hard link), and lines are written through the
        # current.* name: uutils `tail -f` (Ubuntu 25.10's default tail) only
        # sees appends made through the very name it follows. The current.*
        # names are swapped atomically at each session start.
        handles = []
        for ext in ("jsonl", "txt"):
            own = os.path.join(folder, f"{session}.transcript.{ext}")
            current = os.path.join(folder, f"current.transcript.{ext}")
            open(own, "a").close()
            tmp = current + ".new"
            if os.path.lexists(tmp):
                os.remove(tmp)
            os.link(own, tmp)
            os.replace(tmp, current)
            handles.append(open(current, "a", encoding="utf-8"))
        self._jsonl, self._txt = handles

    def write(self, event):
        kind = event.get("type")
        if kind not in ("line", "gap"):
            return
        self._jsonl.write(json.dumps(event, ensure_ascii=False) + "\n")
        self._jsonl.flush()
        hms = (event.get("start") or "")[11:19]
        if kind == "line":
            label = "Me" if event.get("speaker") == "me" else "Them"
            text = f"{hms}  {label:<4}  {event.get('text', '')}"
        else:
            text = f"{hms}  --- gap: {round(event.get('seconds') or 0)} s of audio skipped ---"
        self._txt.write(text + "\n")
        self._txt.flush()

    def close(self):
        self._jsonl.close()
        self._txt.close()


# ---------------------------------------------------------------- one side

def capture_argv(sources):
    """ffmpeg reading PipeWire (Pulse API) and writing 16 kHz mono s16le to stdout."""
    argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    for src in sources:
        argv += ["-f", "pulse", "-fragment_size", "1280", "-i", src]
    if len(sources) > 1:
        argv += ["-filter_complex",
                 f"amix=inputs={len(sources)}:duration=longest:dropout_transition=0:normalize=0"]
    return argv + ["-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]


class FfmpegCapture:
    def __init__(self, sources, log_path):
        self.sources = list(sources)
        with open(log_path, "ab") as log:
            self.proc = subprocess.Popen(capture_argv(self.sources), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=log,
                                         start_new_session=True)

    def read(self, n):
        try:
            return self.proc.stdout.read(n) or b""
        except (OSError, ValueError):
            return b""

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()


class Side:
    """One side of the call: audio -> phrases -> speaches -> events.

    A reader thread turns audio into phrase jobs; a worker thread sends them
    to the recogniser. Finals go first and are dropped (with a gap event) once
    they have waited FINAL_MAX_WAIT_S; a draft is only sent when no final
    waits, and only the newest draft is kept, so delay never builds up.
    """

    def __init__(self, speaker, capture, stt, emit, next_id, language, wall_start,
                 clock=time.monotonic):
        self.speaker = speaker
        self.capture = capture
        self.stt = stt
        self._emit = emit
        self._next_id = next_id
        self.language = language
        self.wall_start = wall_start
        self.clock = clock
        self._det = PhraseDetector()
        self._cond = threading.Condition()
        self._finals = collections.deque()      # (id, phrase, queued_at)
        self._draft = None                      # (id, phrase)
        self._open_id = None                    # id of the phrase being spoken
        self._drafted = set()                   # ids with a draft shown
        self._stopping = False
        self._ended = False
        self._failing = False
        self._last_request = clock()
        self._threads = []
        self._worker_done = False

    # -- public

    def start(self):
        for target in (self._read, self._work):
            t = threading.Thread(target=target, daemon=True,
                                 name=f"transcribe-{self.speaker}-{target.__name__}")
            t.start()
            self._threads.append(t)

    def stop(self):
        with self._cond:
            if self._stopping:
                return
            self._stopping = True
            self._cond.notify_all()
        self.capture.close()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(2)

    def alive(self):
        return not self._ended

    def drain(self):
        """End the capture but let queued and in-flight phrases finish."""
        self.capture.close()

    def finished(self):
        """Capture ended and every phrase it produced has been dealt with."""
        with self._cond:
            return self._ended and self._worker_done

    def pending_finals(self):
        with self._cond:
            return len(self._finals)

    def last_request_at(self):
        return self._last_request

    @property
    def last_voice_s(self):
        return self._det.last_voice_s

    # -- reader

    def _read(self):
        buf = b""
        while not self._stopping:
            data = self.capture.read(FRAME_BYTES * 5)
            if not data:
                break
            buf += data
            while len(buf) >= FRAME_BYTES:
                frame, buf = buf[:FRAME_BYTES], buf[FRAME_BYTES:]
                self._queue(self._det.push(frame))
        if not self._stopping:
            self._queue(self._det.flush())
        with self._cond:
            self._ended = True
            self._cond.notify_all()

    def _queue(self, phrases):
        if not phrases:
            return
        with self._cond:
            for p in phrases:
                if self._open_id is None:
                    self._open_id = self._next_id()
                if p.kind == "draft":
                    self._draft = (self._open_id, p)
                else:
                    self._finals.append((self._open_id, p, self.clock()))
                    if self._draft and self._draft[0] == self._open_id:
                        self._draft = None
                    self._open_id = None
            self._cond.notify_all()

    # -- worker

    def _next_job(self):
        """("final"|"draft"|"gap", id, phrase), or None when finished."""
        with self._cond:
            while True:
                if self._stopping:
                    return None
                if self._finals:
                    pid, phrase, queued = self._finals.popleft()
                    if self.clock() - queued > FINAL_MAX_WAIT_S:
                        return ("gap", pid, phrase)
                    return ("final", pid, phrase)
                if self._draft:
                    pid, phrase = self._draft
                    self._draft = None
                    return ("draft", pid, phrase)
                if self._ended:
                    return None
                self._cond.wait()

    def _work(self):
        try:
            self._work_loop()
        finally:
            with self._cond:
                self._worker_done = True

    def _work_loop(self):
        while True:
            job = self._next_job()
            if job is None:
                return
            kind, pid, phrase = job
            if kind == "gap":
                self._publish({"type": "gap", "seconds": round(phrase.end_s - phrase.start_s, 2),
                               **self._times(phrase)})
                if pid in self._drafted:
                    self._publish({"type": "drop", "id": pid})
                continue
            self._last_request = self.clock()
            try:
                result = self.stt.transcribe(phrase.pcm, self.language)
            except Exception as e:            # SttError, or anything unexpected
                message = str(e) if isinstance(e, SttError) else f"the speech recogniser failed ({e})"
                if not self._failing:
                    self._failing = True
                    self._publish({"type": "status", "state": "error", "message": message})
                if kind == "final":
                    self._publish({"type": "gap",
                                   "seconds": round(phrase.end_s - phrase.start_s, 2),
                                   **self._times(phrase)})
                    if pid in self._drafted:
                        self._publish({"type": "drop", "id": pid})
                continue
            if self._failing:
                self._failing = False
                self._publish({"type": "status", "state": "live"})
            text = clean_text(result)
            lang = result.get("language")
            if kind == "draft":
                if text:
                    self._drafted.add(pid)
                    self._publish({"type": "draft", "id": pid, "text": text, "lang": lang,
                                   **self._times(phrase)})
            elif text:
                self._publish({"type": "line", "id": pid, "text": text, "lang": lang,
                               **self._times(phrase)})
            elif pid in self._drafted:
                self._publish({"type": "drop", "id": pid})

    def _times(self, phrase):
        start = self.wall_start + timedelta(seconds=phrase.start_s)
        end = self.wall_start + timedelta(seconds=phrase.end_s)
        return {"start": start.isoformat(timespec="milliseconds"),
                "end": end.isoformat(timespec="milliseconds")}

    def _publish(self, event):
        # Checked under our lock, emitted outside it, so a worker never holds
        # our lock while waiting for the session's. stop() joins this thread,
        # so nothing is emitted once stop() has returned.
        with self._cond:
            if self._stopping:
                return
        self._emit({"speaker": self.speaker, **event})


# ----------------------------------------------------------------- session

def _local_now():
    return datetime.now().astimezone()


class Session:
    """One live-text session: both sides, files, warnings, keep-warm.

    sources() -> {"mic": str, "outputs": [str]}; open_capture(list) -> capture.
    camctl calls tick() every SOURCES_EVERY_S seconds.
    """

    SPEAKERS = ("me", "them")

    def __init__(self, name, language, sources, open_capture, stt, hub, folder,
                 clock=time.monotonic, now=_local_now):
        self.name = name or ""
        self.language = language
        self._sources = sources
        self._open_capture = open_capture
        self.stt = stt
        self.hub = hub
        self.folder = folder
        self.clock = clock
        self.now = now
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._sides = {}             # speaker -> Side
        self._side_srcs = {}         # speaker -> [sources]
        self._side_started = {}      # speaker -> clock() when the side started
        self._draining = []          # replaced sides finishing their last phrases
        self._running = False
        self._files = None
        self.session = None
        self.started = None
        self._loading = False
        self._warming = False
        self._warm_failed = False
        self._last_warm = clock()
        self._stt_error = None       # speaches unreachable or failing
        self._device_error = None    # no audio devices / capture failed
        self._warning = None

    # -- public

    def start(self):
        with self._lock:
            started = self.now()
            self.started = started.isoformat(timespec="seconds")
            self.session = session_name(started, self.name)
            self.hub.begin_session(self.session)
            self._files = TranscriptFiles(self.folder, self.session)
            self._running = True
            self._loading = True
            self._emit({"type": "status", "state": "loading", "message": "loading the speech model…"})
        self._follow_sources()
        self._warm()

    def stop(self):
        with self._lock:
            if not self._running:
                return
            self._running = False
            sides = list(self._sides.values()) + self._draining
            self._draining = []
        for side in sides:
            side.stop()
        with self._lock:
            self._publish({"type": "status", "state": "stopped", "session": self.session})
            self._files.close()

    def tick(self):
        """Never holds the session lock while stopping a side or running
        callrec: a side's worker may be waiting for that lock to publish."""
        with self._lock:
            if not self._running:
                return
            retry = self._warm_failed and not self._warming
        if retry:
            self._warm()
        self._follow_sources()
        with self._lock:
            if not self._running:
                return
            self._check_silence()
            busy = max([self._last_warm] + [s.last_request_at() for s in self._sides.values()])
            idle = self.clock() - busy >= KEEPWARM_S and not self._warming
        if idle:
            self._warm()

    def state(self):
        with self._lock:
            return {"running": self._running, "session": self.session, "name": self.name,
                    "language": self.language or "auto", "started": self.started,
                    "loading": self._loading, "error": self._device_error or self._stt_error,
                    "warning": self._warning}

    # -- internals

    def _emit(self, event):
        """From the sides (any thread) and from here."""
        with self._lock:
            if not self._running:
                return
            if event.get("type") == "status" and event.get("speaker"):
                if event.get("state") == "error":       # a side's recogniser failure
                    self._stt_error = event.get("message")
                elif event.get("state") == "live":
                    self._stt_error = None
            self._publish({**event, "session": self.session})

    def _publish(self, event):
        self.hub.publish(event)
        self._files.write(event)

    def _warm(self):
        with self._lock:
            self._warming = True
            self._last_warm = self.clock()

        def run():
            try:
                self.stt.warm()
                error = None
            except Exception as e:            # SttError, or anything unexpected
                error = str(e) if isinstance(e, SttError) else f"the speech recogniser failed ({e})"
            with self._lock:
                self._warming = False
                self._last_warm = self.clock()
                self._warm_failed = error is not None
                was_loading = self._loading
                self._loading = False
                if error:
                    if error != self._stt_error:
                        self._emit({"type": "status", "state": "error", "message": error})
                    self._stt_error = error
                elif was_loading or self._stt_error:
                    self._stt_error = None
                    self._emit({"type": "status", "state": "live"})
        threading.Thread(target=run, daemon=True, name="transcribe-warm").start()

    def _follow_sources(self):
        try:
            srcs = self._sources()            # runs callrec: outside the lock
        except Exception as e:                # callrec failed: no devices
            message = f"no audio devices: {e}"
            with self._lock:
                if message != self._device_error:
                    self._emit({"type": "status", "state": "error", "message": message})
                self._device_error = message
            return
        wanted = {"me": [srcs["mic"]], "them": list(srcs["outputs"])}
        restarts = []                         # (speaker, old side or None, message or None)
        with self._lock:
            if not self._running:
                return
            self._device_error = None
            for speaker in self.SPEAKERS:
                side = self._sides.get(speaker)
                label = "Me" if speaker == "me" else "Them"
                if side is None:
                    restarts.append((speaker, None, None))
                elif wanted[speaker] != self._side_srcs[speaker]:
                    restarts.append((speaker, side,
                                     f"{label} now hears {', '.join(wanted[speaker])}"))
                elif not side.alive():
                    restarts.append((speaker, side, f"{label}: audio capture restarted"))
        # A replaced side is drained, not stopped: its capture ends, and the
        # phrase being spoken (or already at speaches) still becomes a line.
        for _, old, _ in restarts:
            if old is not None:
                old.drain()                   # may wait for ffmpeg: outside the lock
        with self._lock:
            if not self._running:
                for _, old, _ in restarts:
                    if old is not None and old not in self._draining:
                        self._draining.append(old)
                return
            self._draining = [d for d in self._draining if not d.finished()]
            for speaker, old, message in restarts:
                if self._sides.get(speaker) is not old:
                    continue                  # an overlapping check already did it
                if old is not None:
                    self._draining.append(old)
                self._start_side(speaker, wanted[speaker])
                if message:
                    self._emit({"type": "status", "state": "device", "speaker": speaker,
                                "message": message})

    def _start_side(self, speaker, srcs):
        try:
            capture = self._open_capture(srcs)
        except OSError as e:
            self._device_error = f"cannot capture audio: {e}"
            self._sides.pop(speaker, None)
            return
        side = Side(speaker, capture, self.stt, self._emit, lambda: next(self._ids),
                    self.language, self.now(), self.clock)
        self._sides[speaker] = side
        self._side_srcs[speaker] = list(srcs)
        self._side_started[speaker] = self.clock()
        side.start()

    def _voice_at(self, speaker):
        """clock() time of the side's last speech, else when it started."""
        side = self._sides.get(speaker)
        if side is None:
            return None, None
        start = self._side_started[speaker]
        heard = side.last_voice_s
        return (start + heard if heard is not None else None), start

    def _check_silence(self):
        warning = None
        for speaker, other in (("me", "them"), ("them", "me")):
            heard, start = self._voice_at(speaker)
            other_heard, _ = self._voice_at(other)
            if start is None or other_heard is None:
                continue
            last = heard if heard is not None else start
            if self.clock() - last >= SILENT_SIDE_WARN_S and other_heard > last:
                warning = ("No sound from your microphone for a minute: muted?" if speaker == "me"
                           else "No sound from the call for a minute.")
                break
        if warning != self._warning:
            self._warning = warning
            self._emit({"type": "status", "state": "warning", "message": warning})
