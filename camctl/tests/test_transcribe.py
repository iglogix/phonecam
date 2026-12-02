"""Unit tests for transcribe.py (live call text)."""
import array
import email
import email.policy
import io
import json
import math
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
import threading
import time
import unittest
import wave
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import transcribe  # noqa: E402

RATE = 16000
FRAME = 640                      # 20 ms of 16-bit mono


def tone(seconds, amp=6000, freq=440):
    n = int(seconds * RATE)
    return array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / RATE))
                             for i in range(n))).tobytes()


def silence(seconds, amp=30):
    """Low noise rather than digital zero, like a real quiet room."""
    n = int(seconds * RATE)
    return array.array("h", ((amp if i % 2 else -amp) for i in range(n))).tobytes()


def frames(pcm):
    return [pcm[i:i + FRAME] for i in range(0, len(pcm) - FRAME + 1, FRAME)]


def run(pcm, flush=False):
    det = transcribe.PhraseDetector()
    out = []
    for f in frames(pcm):
        out.extend(det.push(f))
    if flush:
        out.extend(det.flush())
    return det, out


def finals(phrases):
    return [p for p in phrases if p.kind == "final"]


def seconds(pcm):
    return len(pcm) / 2 / RATE


class FrameRmsTests(unittest.TestCase):
    def test_rms_of_silence_and_tone(self):
        self.assertAlmostEqual(transcribe.frame_rms(silence(0.02, amp=30)), 30, delta=1)
        self.assertAlmostEqual(transcribe.frame_rms(tone(0.02, amp=6000)), 6000 / math.sqrt(2),
                               delta=150)


class PhraseDetectorTests(unittest.TestCase):
    def test_silence_gives_nothing(self):
        _, out = run(silence(5))
        self.assertEqual(out, [])

    def test_one_phrase(self):
        _, out = run(silence(1) + tone(2) + silence(1))
        f = finals(out)
        self.assertEqual(len(f), 1)
        self.assertAlmostEqual(f[0].start_s, 1.0 - 0.3, delta=0.05)
        self.assertAlmostEqual(f[0].end_s, 3.0 + transcribe.END_SILENCE_MS / 1000, delta=0.05)
        self.assertAlmostEqual(seconds(f[0].pcm), f[0].end_s - f[0].start_s, delta=0.021)

    def test_drafts_while_speaking(self):
        _, out = run(silence(1) + tone(3.5) + silence(1))
        drafts = [p for p in out if p.kind == "draft"]
        final = finals(out)[0]
        self.assertGreaterEqual(len(drafts), 3)
        lengths = [seconds(d.pcm) for d in drafts]
        self.assertEqual(lengths, sorted(lengths))
        self.assertAlmostEqual(lengths[0], 1.0, delta=0.15)
        for d in drafts:
            self.assertTrue(final.pcm.startswith(d.pcm))
            self.assertEqual(d.start_s, final.start_s)

    def test_click_discarded(self):
        _, out = run(silence(1) + tone(0.1) + silence(2))
        self.assertEqual(out, [])

    def test_short_gap_does_not_split(self):
        _, out = run(silence(1) + tone(1) + silence(0.3) + tone(1) + silence(1))
        self.assertEqual(len(finals(out)), 1)

    def test_long_speech_is_cut(self):
        dip = silence(0.15)
        pcm = tone(9.0) + dip + tone(9.35) + dip + tone(6.5) + silence(1)
        _, out = run(pcm)
        f = finals(out)
        self.assertEqual(len(f), 3)
        self.assertGreaterEqual(f[0].end_s, 8.9)
        self.assertLessEqual(f[0].end_s, 9.2)
        for p in f:
            self.assertLessEqual(p.end_s - p.start_s, transcribe.MAX_PHRASE_S + 0.01)
        for a, b in zip(f, f[1:]):
            self.assertAlmostEqual(a.end_s, b.start_s, delta=0.001)

    def test_flush_finalises_open_phrase(self):
        _, out = run(silence(1) + tone(2), flush=True)
        self.assertEqual(len(finals(out)), 1)

    def test_flush_with_nothing_open(self):
        _, out = run(silence(1), flush=True)
        self.assertEqual(out, [])

    def test_noise_floor_adapts(self):
        noise = tone(3, amp=800, freq=97)
        _, out = run(noise + tone(2, amp=6000) + noise)
        f = finals(out)
        self.assertEqual(len(f), 1)
        self.assertAlmostEqual(f[0].start_s, 3.0 - 0.3, delta=0.1)

    def test_last_voice_s(self):
        det, _ = run(silence(2))
        self.assertIsNone(det.last_voice_s)
        det, _ = run(silence(1) + tone(2) + silence(1))
        self.assertAlmostEqual(det.last_voice_s, 3.0, delta=0.05)


class FakeSpeaches:
    """A speaches stand-in on a real socket. Queue answers with answer();
    each request's form fields are kept in .requests (file as bytes)."""

    def __init__(self):
        self.requests = []
        self.answers = queue.Queue()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                msg = email.message_from_bytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body,
                    policy=email.policy.HTTP)
                fields = {}
                for part in msg.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    data = part.get_payload(decode=True)
                    fields[name] = data if part.get_filename() else data.decode()
                fields["_path"] = self.path
                outer.requests.append(fields)
                try:
                    status, payload, delay = outer.answers.get_nowait()
                except queue.Empty:
                    status, payload, delay = 200, {"text": "", "segments": []}, 0
                time.sleep(delay)
                raw = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass                # the client gave up (timeout test)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, payload=None, status=200, delay=0):
        self.answers.put((status, payload if payload is not None else {"text": "", "segments": []},
                          delay))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def said(text, no_speech=0.1):
    return {"text": text, "language": "en", "segments": [{"no_speech_prob": no_speech}]}


class SttClientTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSpeaches()
        self.addCleanup(self.fake.close)
        self.stt = transcribe.SttClient(self.fake.url, "test-model", timeout=2)

    def test_wav_bytes_header(self):
        pcm = tone(0.5)
        with wave.open(io.BytesIO(transcribe.wav_bytes(pcm))) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 16000))
            self.assertEqual(w.readframes(w.getnframes()), pcm)

    def test_transcribe_sends_form(self):
        self.fake.answer(said("hello"))
        self.fake.answer(said("привет"))
        self.stt.transcribe(tone(0.5), None)
        self.stt.transcribe(tone(0.5), "ru")
        first, second = self.fake.requests
        self.assertEqual(first["_path"], "/v1/audio/transcriptions")
        self.assertEqual(first["model"], "test-model")
        self.assertEqual(first["response_format"], "verbose_json")
        self.assertEqual(first["vad_filter"], "true")
        self.assertEqual(first["temperature"], "0")
        self.assertNotIn("language", first)
        self.assertEqual(second["language"], "ru")
        with wave.open(io.BytesIO(first["file"])) as w:
            self.assertEqual(w.getframerate(), 16000)

    def test_transcribe_returns_json(self):
        self.fake.answer(said("hello"))
        self.assertEqual(self.stt.transcribe(tone(0.5), None)["text"], "hello")

    def test_server_down(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        stt = transcribe.SttClient(f"http://127.0.0.1:{port}/v1", "m", timeout=2)
        with self.assertRaises(transcribe.SttError):
            stt.transcribe(tone(0.2), None)

    def test_http_500(self):
        self.fake.answer({"detail": "boom"}, status=500)
        with self.assertRaisesRegex(transcribe.SttError, "500"):
            self.stt.transcribe(tone(0.2), None)

    def test_timeout(self):
        self.fake.answer(said("late"), delay=1.0)
        stt = transcribe.SttClient(self.fake.url, "m", timeout=0.3)
        with self.assertRaises(transcribe.SttError):
            stt.transcribe(tone(0.2), None)

    def test_warm_sends_one_second_of_silence(self):
        self.stt.warm()
        with wave.open(io.BytesIO(self.fake.requests[0]["file"])) as w:
            self.assertEqual(w.getnframes(), 16000)

    def test_truncated_response_is_stt_error(self):
        """A broken reply raises http.client exceptions that are not OSError."""
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)

        def serve():
            conn, _ = srv.accept()
            conn.recv(65536)
            conn.sendall(b"garbage instead of a status line\r\n\r\n")
            conn.shutdown(socket.SHUT_WR)
            time.sleep(0.5)
            conn.close()
        threading.Thread(target=serve, daemon=True).start()
        stt = transcribe.SttClient(f"http://127.0.0.1:{srv.getsockname()[1]}/v1", "m", timeout=3)
        with self.assertRaises(transcribe.SttError):
            stt.transcribe(tone(0.2), None)

    def test_clean_text(self):
        clean = transcribe.clean_text
        self.assertIsNone(clean({"text": "", "segments": []}))
        self.assertIsNone(clean({"text": "   "}))
        self.assertEqual(clean({"text": " Hi ", "segments": [{"no_speech_prob": 0.1}]}), "Hi")
        self.assertIsNone(clean({"text": "Hi", "segments": [{"no_speech_prob": 0.9},
                                                           {"no_speech_prob": 0.8}]}))
        self.assertEqual(clean({"text": "Hi there", "segments": [{"no_speech_prob": 0.9},
                                                                 {"no_speech_prob": 0.1}]}),
                         "Hi there")
        self.assertIsNone(clean({"text": "Thank you for watching."}))
        self.assertIsNone(clean({"text": "Продолжение следует..."}))


def ev(kind, session="S1", text="hi", speaker="them", start="2026-12-02T14:03:12.410-05:00", **kw):
    return {"type": kind, "session": session, "id": kw.pop("id", 1), "speaker": speaker,
            "text": text, "start": start, "end": start, **kw}


class HubTests(unittest.TestCase):
    def test_ids_increase_across_sessions(self):
        hub = transcribe.Hub()
        hub.begin_session("A")
        a = hub.publish(ev("line", "A"))
        hub.begin_session("B")
        b = hub.publish(ev("line", "B"))
        self.assertGreater(b, a)

    def test_new_subscriber_gets_current_lines_then_live(self):
        hub = transcribe.Hub()
        hub.begin_session("A")
        hub.publish(ev("line", "A", text="one"))
        hub.publish(ev("draft", "A", text="dr"))
        hub.publish(ev("line", "A", text="two"))
        sub = hub.subscribe(None)
        self.addCleanup(sub.close)
        got = [sub.get(0.1)[1]["text"] for _ in range(2)]
        self.assertEqual(got, ["one", "two"])
        self.assertIsNone(sub.get(0.05))
        hub.publish(ev("draft", "A", text="live"))
        self.assertEqual(sub.get(1)[1]["text"], "live")

    def test_resume_from_last_id(self):
        hub = transcribe.Hub()
        hub.begin_session("A")
        ids = [hub.publish(ev(k, "A", text=str(i))) for i, k in enumerate(["line", "line", "draft", "line"])]
        sub = hub.subscribe(ids[1])
        self.addCleanup(sub.close)
        got = [sub.get(0.1) for _ in range(2)]
        self.assertEqual([g[0] for g in got], ids[2:])
        self.assertEqual(got[0][1]["type"], "draft")

    def test_resume_older_than_buffer_falls_back(self):
        hub = transcribe.Hub(replay=5)
        hub.begin_session("A")
        for i in range(20):
            hub.publish(ev("line", "A", text=str(i)))
        sub = hub.subscribe(1)
        self.addCleanup(sub.close)
        self.assertEqual(sub.get(0.1)[1]["text"], "0")    # all current lines, from the start

    def test_resume_from_unknown_future_id_falls_back(self):
        hub = transcribe.Hub()                 # e.g. camctl restarted, ids began again
        hub.begin_session("A")
        hub.publish(ev("line", "A", text="x"))
        sub = hub.subscribe(9999)
        self.addCleanup(sub.close)
        self.assertEqual(sub.get(0.1)[1]["text"], "x")

    def test_begin_session_resets_lines(self):
        hub = transcribe.Hub()
        hub.begin_session("A")
        hub.publish(ev("line", "A"))
        hub.publish(ev("gap", "A", seconds=3))
        self.assertEqual(len(hub.lines()), 2)
        hub.begin_session("B")
        self.assertEqual(hub.lines(), [])

    def test_slow_subscriber_does_not_block_publish(self):
        hub = transcribe.Hub()
        hub.begin_session("A")
        sub = hub.subscribe(None)
        self.addCleanup(sub.close)
        t0 = time.monotonic()
        for i in range(10000):
            hub.publish(ev("draft", "A", text=str(i)))
        self.assertLess(time.monotonic() - t0, 2)
        self.assertTrue(sub.lost)
        self.assertIsNone(sub.get(0.01))

    def test_closed_subscription_gets_nothing_more(self):
        hub = transcribe.Hub()
        sub = hub.subscribe(None)
        sub.close()
        hub.publish(ev("line"))
        self.assertEqual(hub.subscribers(), 0)


class TranscriptFilesTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def test_files_written_and_current_links(self):
        files = transcribe.TranscriptFiles(self.dir.name, "2026-12-02_140300_call")
        files.write(ev("line", text="Can you walk me through it?", speaker="them"))
        files.write(ev("draft", text="ignored"))
        files.write(ev("line", text="Yes.", speaker="me", start="2026-12-02T14:03:19.000-05:00"))
        files.write(ev("gap", seconds=4.2))
        files.close()
        base = os.path.join(self.dir.name, "2026-12-02_140300_call.transcript")
        with open(base + ".jsonl") as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([r["type"] for r in rows], ["line", "line", "gap"])
        with open(base + ".txt") as f:
            txt = f.read().splitlines()
        self.assertEqual(txt[0], "14:03:12  Them  Can you walk me through it?")
        self.assertEqual(txt[1], "14:03:19  Me    Yes.")
        self.assertIn("gap: 4 s of audio skipped", txt[2])
        current = os.path.join(self.dir.name, "current.transcript.txt")
        # A second name for the same file, not a symlink: uutils tail -f (Ubuntu
        # 25.10's default tail) never sees appends made through a symlink.
        self.assertFalse(os.path.islink(current))
        self.assertTrue(os.path.samefile(current, base + ".txt"))
        second = transcribe.TranscriptFiles(self.dir.name, "2026-12-02_150000_next")
        second.close()
        self.assertTrue(os.path.samefile(
            os.path.join(self.dir.name, "current.transcript.jsonl"),
            os.path.join(self.dir.name, "2026-12-02_150000_next.transcript.jsonl")))
        self.assertTrue(os.path.exists(base + ".jsonl"))     # the old session's file stays

    @unittest.skipUnless(shutil.which("tail"), "no tail")
    def test_tail_f_on_current_sees_new_lines(self):
        """What an agent runs. uutils tail (Ubuntu 25.10's default) only sees
        appends made through the very name it follows."""
        files = transcribe.TranscriptFiles(self.dir.name, "S")
        self.addCleanup(files.close)
        files.write(ev("line", text="before"))
        tail = subprocess.Popen(["tail", "-n", "+1", "-f", "current.transcript.txt"],
                                cwd=self.dir.name, stdout=subprocess.PIPE, text=True)
        time.sleep(0.5)
        for i in range(3):
            files.write(ev("line", text=f"after {i}"))
            time.sleep(0.2)
        time.sleep(1)
        tail.terminate()
        out = tail.communicate()[0]
        self.assertIn("before", out)
        self.assertEqual(sum(1 for line in out.splitlines() if "after" in line), 3, out)

    @unittest.skipUnless(shutil.which("tail"), "no tail")
    def test_tail_F_follows_into_the_next_session(self):
        """The README's command for agents: one tail across calls."""
        first = transcribe.TranscriptFiles(self.dir.name, "S1")
        first.write(ev("line", text="call one"))
        tail = subprocess.Popen(["tail", "-n", "+1", "-F", "current.transcript.txt"],
                                cwd=self.dir.name, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        time.sleep(0.5)
        first.close()
        second = transcribe.TranscriptFiles(self.dir.name, "S2")
        self.addCleanup(second.close)
        time.sleep(1.5)
        second.write(ev("line", text="call two"))
        time.sleep(1.5)
        tail.terminate()
        out = tail.communicate()[0]
        self.assertIn("call one", out)
        self.assertIn("call two", out)

    def test_lines_are_flushed_as_written(self):
        files = transcribe.TranscriptFiles(self.dir.name, "S")
        self.addCleanup(files.close)
        files.write(ev("line", text="now"))
        with open(os.path.join(self.dir.name, "current.transcript.txt")) as f:
            self.assertIn("now", f.read())

    def test_session_name_sanitised(self):
        start = datetime(2026, 12, 2, 14, 3, 0)
        self.assertEqual(transcribe.session_name(start, "../etc/pass wd"),
                         "2026-12-02_140300_etc_pass_wd")
        self.assertEqual(transcribe.session_name(start, ""), "2026-12-02_140300_call")
        self.assertEqual(len(transcribe.session_name(start, "x" * 200)), len("2026-12-02_140300_") + 60)


class FakeCapture:
    """Serves queued PCM; b"" (or close) ends it, like ffmpeg exiting."""

    def __init__(self, sources=None):
        self.sources = sources
        self.q = queue.Queue()
        self.closed = False

    def feed(self, pcm, chunk=3200, pace=0.0):
        def run():
            for i in range(0, len(pcm), chunk):
                self.q.put(pcm[i:i + chunk])
                if pace:
                    time.sleep(pace)
        if pace:
            threading.Thread(target=run, daemon=True).start()
        else:
            run()

    def end(self):
        self.q.put(b"")

    def read(self, n):
        data = self.q.get()
        if not data:
            self.q.put(b"")
        return data

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True
        self.q.put(b"")


class FakeStt:
    """respond(pcm, n) -> result dict, or raise. Records every call."""

    def __init__(self, respond=None, delay=0.0):
        self.respond = respond or (lambda pcm, n: said(f"text {n}"))
        self.delay = delay
        self.calls = []
        self.warms = 0
        self.lock = threading.Lock()

    def transcribe(self, pcm, language):
        with self.lock:
            n = len(self.calls)
            self.calls.append((len(pcm), language))
        time.sleep(self.delay)
        return self.respond(pcm, n)

    def warm(self):
        self.warms += 1


T0 = datetime(2026, 12, 2, 14, 3, 0, tzinfo=timezone(timedelta(hours=-5)))


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class SideTests(unittest.TestCase):
    def make(self, stt=None, speaker="me"):
        self.events = []
        self.cap = FakeCapture()
        self.stt = stt or FakeStt()
        counter = iter(range(1, 10**6))
        side = transcribe.Side(speaker, self.cap, self.stt, self.events.append,
                               lambda: next(counter), None, T0)
        self.addCleanup(side.stop)
        return side

    def kinds(self):
        return [e["type"] for e in self.events]

    def test_capture_argv_single_and_mixed(self):
        self.assertEqual(transcribe.capture_argv(["mic1"]),
                         ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                          "-f", "pulse", "-fragment_size", "1280", "-i", "mic1",
                          "-ac", "1", "-ar", "16000", "-f", "s16le", "-"])
        self.assertEqual(transcribe.capture_argv(["a.monitor", "b.monitor"]),
                         ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                          "-f", "pulse", "-fragment_size", "1280", "-i", "a.monitor",
                          "-f", "pulse", "-fragment_size", "1280", "-i", "b.monitor",
                          "-filter_complex",
                          "amix=inputs=2:duration=longest:dropout_transition=0:normalize=0",
                          "-ac", "1", "-ar", "16000", "-f", "s16le", "-"])

    def test_phrase_becomes_draft_then_line(self):
        side = self.make()
        side.start()
        self.cap.feed(silence(0.5) + tone(2.5) + silence(1), pace=0.02)
        self.assertTrue(wait_for(lambda: "line" in self.kinds()))
        drafts = [e for e in self.events if e["type"] == "draft"]
        line = [e for e in self.events if e["type"] == "line"][0]
        self.assertGreaterEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["id"], line["id"])
        self.assertEqual(line["speaker"], "me")
        self.assertLess(line["start"], line["end"])
        self.assertEqual(datetime.fromisoformat(line["start"]).utcoffset(), timedelta(hours=-5))
        self.assertTrue(line["start"].startswith("2026-12-02T14:03:00.2"))   # 0.5 s - 0.3 s pre-roll

    def test_empty_result_drops_shown_draft(self):
        stt = FakeStt(lambda pcm, n: said("partial") if pcm != self.final_pcm else said(""))
        self.final_pcm = None
        pcm = silence(0.5) + tone(2.5) + silence(1)
        det = transcribe.PhraseDetector()
        for f in frames(pcm):
            for p in det.push(f):
                if p.kind == "final":
                    self.final_pcm = p.pcm
        side = self.make(stt)
        side.start()
        self.cap.feed(pcm, pace=0.02)
        self.assertTrue(wait_for(lambda: "drop" in self.kinds()))
        self.assertNotIn("line", self.kinds())
        drop = [e for e in self.events if e["type"] == "drop"][0]
        self.assertIn(drop["id"], [e["id"] for e in self.events if e["type"] == "draft"])

    def test_slow_recogniser_drops_old_finals(self):
        with mock.patch.object(transcribe, "FINAL_MAX_WAIT_S", 1.0):
            side = self.make(FakeStt(delay=0.6))
            side.start()
            self.cap.feed((tone(1.5) + silence(1)) * 3)
            self.assertTrue(wait_for(lambda: side.pending_finals() == 0
                                     and len(self.stt.calls) >= 2 and "gap" in self.kinds(), 8))
        self.assertLessEqual(self.kinds().count("draft"), 1)
        gap = [e for e in self.events if e["type"] == "gap"][0]
        self.assertAlmostEqual(gap["seconds"], 1.5 + 0.3 + transcribe.END_SILENCE_MS / 1000, delta=0.3)

    def test_stt_error_emits_status_and_continues(self):
        def respond(pcm, n):
            if n == 0:
                raise transcribe.SttError("down")
            return said("back")
        side = self.make(FakeStt(respond))
        side.start()
        self.cap.feed(silence(0.5) + tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: "status" in self.kinds()))
        status = [e for e in self.events if e["type"] == "status"][0]
        self.assertEqual(status["state"], "error")
        self.assertIn("down", status["message"])
        self.cap.feed(tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: "line" in self.kinds()))

    def test_unexpected_recogniser_exception_does_not_kill_the_side(self):
        def respond(pcm, n):
            if n == 0:
                raise RuntimeError("surprise")
            return said("back")
        side = self.make(FakeStt(respond))
        side.start()
        self.cap.feed(silence(0.5) + tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: "status" in self.kinds()))
        self.cap.feed(tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: "line" in self.kinds()))

    def test_failed_final_drops_its_shown_draft(self):
        def respond(pcm, n):
            if len(pcm) == self.final_len:
                raise transcribe.SttError("down")
            return said("partial")
        pcm = silence(0.5) + tone(2.5) + silence(1)
        det = transcribe.PhraseDetector()
        self.final_len = [len(p.pcm) for f in frames(pcm) for p in det.push(f) if p.kind == "final"][0]
        side = self.make(FakeStt(respond))
        side.start()
        self.cap.feed(pcm, pace=0.02)
        self.assertTrue(wait_for(lambda: "gap" in self.kinds()))
        self.assertIn("draft", self.kinds())
        drafted = {e["id"] for e in self.events if e["type"] == "draft"}
        self.assertTrue(wait_for(lambda: any(e["type"] == "drop" and e["id"] in drafted
                                             for e in self.events)))

    def test_finished_after_eof_once_queue_drained(self):
        side = self.make(FakeStt(delay=0.4))
        side.start()
        self.cap.feed(silence(0.3) + tone(0.8))
        self.cap.end()
        self.assertTrue(wait_for(lambda: len(self.stt.calls) >= 1))
        self.assertFalse(side.finished())          # its last phrase is still at speaches
        self.assertTrue(wait_for(side.finished))
        self.assertIn("line", self.kinds())

    def test_eof_finalises_and_marks_dead(self):
        side = self.make()
        side.start()
        self.cap.feed(silence(0.5) + tone(1.5))
        self.cap.end()
        self.assertTrue(wait_for(lambda: "line" in self.kinds()))
        self.assertTrue(wait_for(lambda: not side.alive()))

    def test_stop_is_quiet(self):
        before = threading.active_count()
        side = self.make(FakeStt(delay=0.5))
        side.start()
        self.cap.feed(silence(0.5) + tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: len(self.stt.calls) >= 1))
        side.stop()
        n = len(self.events)
        time.sleep(0.8)
        self.assertEqual(len(self.events), n)
        self.assertTrue(wait_for(lambda: threading.active_count() <= before, 3))

    def test_last_voice_and_request_time(self):
        side = self.make()
        self.assertIsNone(side.last_voice_s)
        side.start()
        self.cap.feed(silence(0.5) + tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: "line" in self.kinds()))
        self.assertAlmostEqual(side.last_voice_s, 1.3, delta=0.05)
        self.assertGreater(side.last_request_at(), 0)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.srcs = {"mic": "mic1", "outputs": ["out1.monitor", "out2.monitor"]}
        self.captures = []
        self.hub = transcribe.Hub()
        self.sub = self.hub.subscribe(None)
        self.addCleanup(self.sub.close)
        self.events = []
        self.now = [1000.0]

    def open_capture(self, sources):
        cap = FakeCapture(list(sources))
        self.captures.append(cap)
        return cap

    def cap(self, sources):
        return [c for c in self.captures if c.sources == sources][-1]

    def make(self, stt=None, name="acme"):
        self.stt = stt or FakeStt()
        s = transcribe.Session(name, None, lambda: dict(self.srcs), self.open_capture, self.stt,
                               self.hub, self.dir.name, clock=lambda: self.now[0],
                               now=lambda: T0)
        self.addCleanup(s.stop)
        return s

    def drain(self):
        while True:
            item = self.sub.get(0.01)
            if item is None:
                return [e["type"] for e in self.events]
            self.events.append(item[1])

    def seen(self, cond, timeout=5.0):
        return wait_for(lambda: (self.drain(), cond())[1], timeout)

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]

    def test_start_loads_model_then_live(self):
        gate = threading.Event()
        stt = FakeStt()
        stt.warm = lambda: gate.wait(5)
        s = self.make(stt)
        s.start()
        st = s.state()
        self.assertTrue(st["running"])
        self.assertTrue(st["loading"])
        self.assertEqual(st["session"], "2026-12-02_140300_acme")
        gate.set()
        self.assertTrue(self.seen(lambda: any(e.get("state") == "live" for e in self.of("status"))))
        self.assertFalse(s.state()["loading"])
        self.assertEqual([c.sources for c in self.captures], [["mic1"], ["out1.monitor", "out2.monitor"]])

    def test_speaches_down_at_start(self):
        stt = FakeStt()
        calls = []

        def warm():
            calls.append(1)
            if len(calls) == 1:
                raise transcribe.SttError("the speech recogniser is unreachable (refused)")
        stt.warm = warm
        s = self.make(stt)
        s.start()
        self.assertTrue(wait_for(lambda: s.state()["error"]))
        self.assertIn("unreachable", s.state()["error"])
        s.tick()
        self.assertTrue(wait_for(lambda: s.state()["error"] is None))
        self.assertEqual(len(calls), 2)

    def test_lines_from_both_sides_carry_session_and_reach_files(self):
        s = self.make()
        s.start()
        self.cap(["mic1"]).feed(silence(0.3) + tone(0.8) + silence(1))
        self.cap(["out1.monitor", "out2.monitor"]).feed(silence(0.3) + tone(0.8) + silence(1))
        self.assertTrue(self.seen(lambda: len(self.of("line")) == 2))
        lines = self.of("line")
        self.assertEqual(sorted(e["speaker"] for e in lines), ["me", "them"])
        self.assertEqual({e["session"] for e in lines}, {"2026-12-02_140300_acme"})
        self.assertEqual(len({e["id"] for e in lines}), 2)
        s.stop()
        with open(os.path.join(self.dir.name, "2026-12-02_140300_acme.transcript.jsonl")) as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_source_change_restarts_only_that_side(self):
        s = self.make()
        s.start()
        self.srcs["mic"] = "headset_mic"
        s.tick()
        self.assertEqual([c.sources for c in self.captures],
                         [["mic1"], ["out1.monitor", "out2.monitor"], ["headset_mic"]])
        self.assertTrue(self.cap(["mic1"]).closed)
        self.assertFalse(self.cap(["out1.monitor", "out2.monitor"]).closed)
        self.assertTrue(self.seen(lambda: any("headset_mic" in (e.get("message") or "")
                                              for e in self.of("status"))))
        s.tick()
        self.assertEqual(len(self.captures), 3)

    def test_dead_capture_restarted_on_tick(self):
        s = self.make()
        s.start()
        mic = self.cap(["mic1"])
        mic.feed(silence(0.3) + tone(1.0))
        mic.end()
        self.assertTrue(self.seen(lambda: len(self.of("line")) == 1))
        self.assertTrue(wait_for(lambda: not s._sides["me"].alive()))
        s.tick()
        self.assertEqual(len([c for c in self.captures if c.sources == ["mic1"]]), 2)
        self.assertTrue(self.seen(lambda: any("restarted" in (e.get("message") or "")
                                              for e in self.of("status"))))

    def test_silent_side_warning(self):
        s = self.make()
        s.start()
        self.cap(["out1.monitor", "out2.monitor"]).feed(silence(0.3) + tone(0.8) + silence(1))
        self.assertTrue(self.seen(lambda: len(self.of("line")) == 1))
        self.now[0] += 61
        s.tick()
        s.tick()
        self.assertIn("microphone", s.state()["warning"])
        self.drain()
        self.assertEqual(len([e for e in self.of("status") if e.get("state") == "warning"]), 1)

    def test_no_warning_when_both_silent(self):
        s = self.make()
        s.start()
        self.now[0] += 120
        s.tick()
        self.assertIsNone(s.state()["warning"])

    def test_keepwarm(self):
        s = self.make()
        s.start()
        self.assertTrue(wait_for(lambda: self.stt.warms == 1))
        self.now[0] += 241
        s.tick()
        self.assertTrue(wait_for(lambda: self.stt.warms == 2))
        s.tick()
        time.sleep(0.1)
        self.assertEqual(self.stt.warms, 2)

    def test_device_change_while_a_line_is_published_does_not_hang(self):
        calls = [0]
        s = None

        def sources():
            calls[0] += 1
            if calls[0] > 1:               # inside tick(), under the session's lock
                self.cap(["mic1"]).feed(silence(0.3) + tone(0.8) + silence(1))
                time.sleep(0.5)             # the worker now tries to publish its line
                return {"mic": "other", "outputs": self.srcs["outputs"]}
            return dict(self.srcs)
        self.stt = FakeStt()
        s = transcribe.Session("x", None, sources, self.open_capture, self.stt, self.hub,
                               self.dir.name, clock=lambda: self.now[0], now=lambda: T0)
        self.addCleanup(s.stop)
        s.start()
        t = threading.Thread(target=s.tick, daemon=True)
        t.start()
        t.join(6)
        self.assertFalse(t.is_alive(), "tick() hung")
        self.assertTrue(wait_for(lambda: s.state()["running"] is True, 2))

    def test_unexpected_warm_exception_ends_loading(self):
        stt = FakeStt()

        def warm():
            raise RuntimeError("surprise")
        stt.warm = warm
        s = self.make(stt)
        s.start()
        self.assertTrue(wait_for(lambda: not s.state()["loading"]))
        self.assertIn("surprise", s.state()["error"])

    def test_dead_capture_keeps_its_last_phrase_while_at_speaches(self):
        s = self.make(FakeStt(delay=0.5))
        s.start()
        mic = self.cap(["mic1"])
        mic.feed(silence(0.3) + tone(1.0))
        mic.end()
        self.assertTrue(wait_for(lambda: len(self.stt.calls) >= 1))   # the final is in flight
        s.tick()                                                     # restarts the dead side
        self.assertTrue(self.seen(lambda: len(self.of("line")) == 1))

    def test_words_just_before_a_device_switch_are_kept(self):
        s = self.make()
        s.start()
        self.cap(["mic1"]).feed(silence(0.3) + tone(1.0))          # still talking, no pause
        time.sleep(0.3)
        self.srcs["mic"] = "headset_mic"
        s.tick()
        self.assertTrue(self.seen(lambda: len(self.of("line")) == 1))
        self.assertEqual(self.of("line")[0]["speaker"], "me")

    def test_recogniser_failure_mid_call_shows_in_state(self):
        calls = [0]

        def respond(pcm, n):
            calls[0] += 1
            if calls[0] == 1:
                raise transcribe.SttError("the speech recogniser is unreachable (refused)")
            return said("ok")
        s = self.make(FakeStt(respond))
        s.start()
        self.assertTrue(wait_for(lambda: not s.state()["loading"]))
        self.cap(["mic1"]).feed(silence(0.3) + tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: s.state()["error"] is not None))
        self.assertIn("unreachable", s.state()["error"])
        self.cap(["mic1"]).feed(tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: s.state()["error"] is None))

    def test_failed_warm_retries_do_not_repeat_the_error(self):
        stt = FakeStt()

        def warm():
            raise transcribe.SttError("down")
        stt.warm = warm
        s = self.make(stt)
        s.start()
        self.assertTrue(wait_for(lambda: s.state()["error"]))
        for _ in range(3):
            s.tick()
            time.sleep(0.05)
        self.drain()
        self.assertEqual(len([e for e in self.of("status") if e.get("state") == "error"]), 1)

    def test_overlapping_source_checks_start_one_side_each(self):
        s = self.make()
        s.start()
        self.srcs["mic"] = "headset_mic"
        threads = [threading.Thread(target=s.tick) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        s.stop()
        open_caps = [c for c in self.captures if not c.closed]
        self.assertEqual(open_caps, [])
        self.assertEqual(len([c for c in self.captures if c.sources == ["headset_mic"]]), 1)

    def test_stop_while_request_in_flight(self):
        before = threading.active_count()
        s = self.make(FakeStt(delay=0.5))
        s.start()
        self.cap(["mic1"]).feed(silence(0.3) + tone(0.8) + silence(1))
        self.assertTrue(wait_for(lambda: len(self.stt.calls) >= 1))
        s.stop()
        time.sleep(0.8)
        self.drain()
        kinds = [e["type"] for e in self.events]
        self.assertEqual(kinds[-1], "status")
        self.assertEqual(self.events[-1]["state"], "stopped")
        self.assertFalse(s.state()["running"])
        self.assertTrue(wait_for(lambda: threading.active_count() <= before, 3))


if __name__ == "__main__":
    unittest.main()
