"""Unit tests for transcribe.py (live call text)."""
import array
import email
import email.policy
import io
import json
import math
import os
import queue
import socket
import sys
import threading
import time
import unittest
import wave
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
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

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


if __name__ == "__main__":
    unittest.main()
