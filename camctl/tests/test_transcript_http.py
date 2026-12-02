"""Live text through the real camctl HTTP server (real sockets); audio
capture and speaches are faked (FakeCapture, FakeStt)."""
import http.client
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import camctl  # noqa: E402
import transcribe  # noqa: E402
import test_camctl as tc  # noqa: E402
import test_transcribe as tt  # noqa: E402


class SseReader:
    """Reads /api/transcript/stream on a background thread."""

    def __init__(self, port, last_id=None, origin=None):
        self.events = []             # (id, event)
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {}
        if last_id is not None:
            headers["Last-Event-ID"] = str(last_id)
        if origin:
            headers["Origin"] = origin
        self.conn.request("GET", "/api/transcript/stream", headers=headers)
        self.resp = self.conn.getresponse()
        self.status = self.resp.status
        self.headers = dict(self.resp.getheaders())
        if self.status == 200:
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        event_id = None
        try:
            for raw in self.resp.fp:
                line = raw.decode().rstrip("\n")
                if line.startswith("id: "):
                    event_id = int(line[4:])
                elif line.startswith("data: "):
                    self.events.append((event_id, json.loads(line[6:])))
        except (OSError, ValueError):
            pass

    def kinds(self):
        return [e["type"] for _, e in self.events]

    def close(self):
        try:
            self.resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass
        self.conn.close()


class TranscriptPureTests(unittest.TestCase):
    def test_parse_sources(self):
        self.assertEqual(camctl.parse_sources("mic\tm1\noutput\ta.monitor\noutput\tb.monitor\n"),
                         {"mic": "m1", "outputs": ["a.monitor", "b.monitor"]})
        with self.assertRaises(ValueError):
            camctl.parse_sources("output\ta.monitor\n")

    def test_validate_transcript_request(self):
        v = camctl.validate_transcript_request
        self.assertEqual(v({"name": "acme", "language": "auto"}), ("acme", None))
        self.assertEqual(v({"language": "ru"}), ("", "ru"))
        self.assertEqual(v({}), ("", None))
        with self.assertRaises(ValueError):
            v({"language": "xx"})
        with self.assertRaises(ValueError):
            v({"name": 5})


class TranscriptHttpTests(tc.HttpBase):
    def setUp(self):
        self.sys = tc.FakeSystem()
        self.dir = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.captures = []
        self.stt = tt.FakeStt(lambda pcm, n: tt.said(f"words {n}"))
        app = camctl.App(self.sys, recordings_dir=self.dir.name, phonecam="/x/phonecam",
                         callrec="/x/callrec", state_dir=self.dir.name, sink=tc.FakeSink(),
                         stt=self.stt, open_capture=self.open_capture)
        self.app = app
        self.server = camctl.make_server(app, port=0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(lambda: app.transcript and app.transcript.stop())

    def open_capture(self, sources):
        cap = tt.FakeCapture(list(sources))
        self.captures.append(cap)
        return cap

    def cap(self, sources):
        return [c for c in self.captures if c.sources == sources][-1]

    def speak(self, sources):
        self.cap(sources).feed(tt.silence(0.3) + tt.tone(0.8) + tt.silence(1))

    def reader(self, **kw):
        r = SseReader(self.port, **kw)
        self.addCleanup(r.close)
        return r

    def start(self, **body):
        return self.json("POST", "/api/transcript", {"action": "start", **body})

    def test_start_stream_stop(self):
        r = self.reader()
        status, body = self.start(name="acme", language="en")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["state"]["transcript"]["running"])
        _, st = self.json("GET", "/api/state")
        self.assertEqual(st["transcript"]["language"], "en")
        self.speak(["mic1"])
        self.speak(["out1.monitor", "out2.monitor"])
        self.assertTrue(tt.wait_for(lambda: r.kinds().count("line") == 2))
        lines = [e for _, e in r.events if e["type"] == "line"]
        self.assertEqual(sorted(e["speaker"] for e in lines), ["me", "them"])
        self.assertTrue(all(i is not None for i, _ in r.events))
        self.assertEqual(self.stt.calls[0][1], "en")
        _, got = self.json("GET", "/api/transcript")
        self.assertEqual(len(got["lines"]), 2)
        self.assertTrue(got["session"]["running"])
        status, body = self.json("POST", "/api/transcript", {"action": "stop"})
        self.assertEqual(status, 200)
        self.assertFalse(body["state"]["transcript"]["running"])
        self.assertTrue(tt.wait_for(lambda: any(e.get("state") == "stopped" for _, e in r.events)))
        names = os.listdir(self.dir.name)
        self.assertTrue(any(n.endswith("_acme.transcript.jsonl") for n in names))
        self.assertIn("current.transcript.txt", names)

    def test_stream_headers(self):
        r = self.reader()
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(r.headers["Cache-Control"], "no-store")

    def test_reconnect_with_last_event_id(self):
        r = self.reader()
        self.start()
        self.speak(["mic1"])
        self.assertTrue(tt.wait_for(lambda: "line" in r.kinds()))
        last = r.events[-1][0]
        r.close()
        self.speak(["out1.monitor", "out2.monitor"])
        self.assertTrue(tt.wait_for(lambda: len(self.app.hub.lines()) == 2))
        r2 = self.reader(last_id=last)
        self.assertTrue(tt.wait_for(lambda: "line" in r2.kinds()))
        self.assertTrue(all(i > last for i, _ in r2.events))
        self.assertEqual([e["speaker"] for _, e in r2.events if e["type"] == "line"], ["them"])

    def test_two_clients_one_disconnects(self):
        with mock.patch.object(transcribe, "SSE_KEEPALIVE_S", 0.2):
            a, b = self.reader(), self.reader()
            self.start()
            self.assertTrue(tt.wait_for(lambda: self.app.hub.subscribers() == 2))
            a.close()
            self.assertTrue(tt.wait_for(lambda: self.app.hub.subscribers() == 1, 3))
            self.speak(["mic1"])
            self.assertTrue(tt.wait_for(lambda: "line" in b.kinds()))

    def test_bad_requests(self):
        status, body = self.start(language="xx")
        self.assertEqual(status, 400)
        status, _ = self.json("POST", "/api/transcript", {"action": "x"})
        self.assertEqual(status, 400)
        status, _ = self.start(name="../etc/pass wd")
        self.assertEqual(status, 200)
        names = os.listdir(self.dir.name)
        self.assertTrue(any(n.endswith("_etc_pass_wd.transcript.txt") for n in names), names)

    def test_no_devices_is_reported(self):
        self.sys.sources_output = ""
        status, body = self.start()
        self.assertEqual(status, 200)
        self.assertIn("no audio devices", body["state"]["transcript"]["error"])

    def test_foreign_origin_rejected(self):
        r = self.reader(origin="http://evil.example")
        self.assertEqual(r.status, 403)

    def test_recordings_list_ignores_transcripts(self):
        self.start()
        with open(os.path.join(self.dir.name, "2026-12-01_100000_call.mp3"), "wb") as f:
            f.write(b"x")
        _, st = self.json("GET", "/api/state")
        self.assertEqual([r["name"] for r in st["recordings"]], ["2026-12-01_100000_call.mp3"])

    def test_concurrent_starts_leave_one_session(self):
        threads = [threading.Thread(target=self.start) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.json("POST", "/api/transcript", {"action": "stop"})
        self.assertEqual([c.sources for c in self.captures if not c.closed], [])

    def test_webcam_recovery_runs_before_live_text(self):
        order = []

        class SlowTranscript:
            def tick(self):
                order.append("text")

            def state(self):
                return {"running": True}

            def stop(self):
                pass
        spawn = self.sys.spawn

        def recording_spawn(*a, **kw):
            order.append("camera")
            return spawn(*a, **kw)
        self.sys.spawn = recording_spawn
        self.assertTrue(self.app.stream_start("back", 2.0, "MOTO0000001")["ok"])
        order.clear()
        self.sys.procs.clear()                      # the stream dropped
        self.app.transcript = SlowTranscript()
        self.app.watch_tick()
        self.assertEqual(order, ["camera", "text"])

    def test_watch_tick_follows_devices(self):
        self.start()
        self.sys.sources_output = "mic\theadset\noutput\tout1.monitor\noutput\tout2.monitor\n"
        self.app.watch_tick()
        self.assertEqual(self.captures[-1].sources, ["headset"])


if __name__ == "__main__":
    unittest.main()
