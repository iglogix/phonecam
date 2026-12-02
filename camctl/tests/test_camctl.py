"""Unit and integration tests for camctl.

Run from the camctl directory:  python3 -m unittest discover -s tests -v

The integration tests start the real HTTP server on an ephemeral port and
talk to it over a real socket; only the outer I/O (adb, scrcpy, callrec,
process table) is replaced by FakeSystem.
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import camctl  # noqa: E402

ADB_TWO = """List of devices attached
MOTO0000001             device usb:1-5.4 product:kansas_g_sys model:moto_g___2025 device:kansas transport_id:1
UNAUTH00001         unauthorized usb:1-5.3 transport_id:2

"""

SCRCPY_ARGV = [
    "scrcpy", "--video-source=camera", "--camera-facing=back",
    "--camera-size=1920x1080", "--crop=960:536:480:272", "--camera-fps=30",
    "--no-audio", "--no-window", "--v4l2-sink=/dev/video10",
]


S9 = "S9000000001"
ADB_S9 = f"""List of devices attached
{S9}       device usb:1-5.4 product:starqltesq model:SM_G960U device:starqltesq transport_id:10

"""


def make_jpeg(w, h, sof=0xC0):
    """Smallest byte string jpeg_size() accepts: SOI, APP0, SOFn, EOI."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sofn = bytes([0xFF, sof, 0x00, 0x11, 0x08]) + h.to_bytes(2, "big") + w.to_bytes(2, "big") \
        + b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    return b"\xff\xd8" + app0 + sofn + b"\xff\xd9"


class FakeSink:
    """Stands in for ffmpeg writing frames into /dev/video10."""

    def __init__(self):
        self.frames = []           # (size, data)
        self.closed = 0
        self.ok = True

    def write(self, data, size):
        self.frames.append((size, data))
        return self.ok

    def close(self):
        self.closed += 1


class FakeSystem:
    """Stands in for adb, scrcpy, callrec and the process table."""

    def __init__(self):
        self.adb_output = ADB_TWO
        self.procs = {}            # pid -> argv of running scrcpy camera streams
        self.next_pid = 100
        self.spawned = []          # (argv, env)
        self.spawn_log = "INFO: v4l2 sink started to device: /dev/video10\n"
        self.spawn_survives = True
        self.video = ["Phone Camera"]
        self.loopback = True
        self.rec = {"state": "idle", "mic": "USB Headset", "mic_muted": "no"}
        self.calls = []
        self.logs = {}
        self.clock = 1000.0
        self.android = {"MOTO0000001": "15", S9: "10"}   # serial -> getprop output
        self.reverse_ok = True
        self.sources_output = "mic\tmic1\noutput\tout1.monitor\noutput\tout2.monitor\n"

    def run(self, argv, timeout=10, env=None):
        self.calls.append(list(argv))
        if argv[0] == camctl.ADB and "getprop" in argv:
            serial = argv[argv.index("-s") + 1]
            return 0, self.android.get(serial, "") + "\n"
        if argv[0] == camctl.ADB and "reverse" in argv:
            return (0, "") if self.reverse_ok else (1, "error: no devices/emulators found")
        if argv[0] == camctl.ADB and ("am" in argv or "input" in argv):
            return 0, ""
        if argv[-2:] == ["devices", "-l"]:
            return 0, self.adb_output
        if "setFunctions" in argv:
            self.video = [v for v in self.video if "Android Webcam" not in v]
            return 255, "error: closed"       # the USB link drops while switching
        if argv[-1] == "wait-for-device":
            return 0, ""
        if argv[-1] == "sources":
            return (0, self.sources_output) if self.sources_output else (1, "No output devices found")
        if argv[-1] == "info":
            return 0, "".join(f"{k}={v}\n" for k, v in self.rec.items())
        if "start" in argv:
            self.rec.update(state="recording", file="/rec/x.mp3", started="990")
            return 0, "RECORDING STARTED\n"
        if argv[-1] == "stop":
            self.rec = {k: v for k, v in self.rec.items() if k in ("mic", "mic_muted")}
            self.rec["state"] = "idle"
            return 0, "RECORDING STOPPED\n"
        return 1, "unexpected"

    def spawn(self, argv, log_path, env=None):
        self.spawned.append((list(argv), dict(env or {})))
        pid = self.next_pid
        self.next_pid += 1
        self.logs[log_path] = self.spawn_log
        if self.spawn_survives:
            facing, zoom = argv[1], float(argv[2])
            w, h, x, y = camctl.crop_for_zoom(zoom)
            audio = "--audio-source=mic" if argv[3:4] == ["mic"] else "--no-audio"
            self.procs[pid] = ["scrcpy", "--video-source=camera",
                               f"--camera-facing={facing}", f"--crop={w}:{h}:{x}:{y}", audio]
        return pid

    def scrcpy_procs(self):
        return sorted(self.procs.items())

    def alive(self, pid):
        return pid in self.procs

    def kill(self, pid):
        self.procs.pop(pid, None)

    def video_names(self):
        return list(self.video)

    def exists(self, path):
        return self.loopback

    def read_text(self, path):
        return self.logs.get(path, "")

    def sleep(self, seconds):
        self.clock += seconds

    def now(self):
        return self.clock


class PureFunctionTests(unittest.TestCase):
    def test_parse_adb_devices(self):
        devs = camctl.parse_adb_devices(ADB_TWO)
        self.assertEqual(devs, [
            {"serial": "MOTO0000001", "state": "device", "model": "moto g 2025"},
            {"serial": "UNAUTH00001", "state": "unauthorized", "model": ""},
        ])

    def test_parse_adb_devices_empty(self):
        self.assertEqual(camctl.parse_adb_devices("List of devices attached\n\n"), [])

    def test_crop_matches_the_shell_script(self):
        # Same numbers phonecam.sh produced on the real phone.
        self.assertEqual(camctl.crop_for_zoom(1), (1920, 1080, 0, 0))
        self.assertEqual(camctl.crop_for_zoom(1.5), (1280, 720, 320, 180))
        self.assertEqual(camctl.crop_for_zoom(2), (960, 536, 480, 272))

    def test_zoom_round_trips_through_crop(self):
        for tenths in range(10, 41):
            zoom = tenths / 10
            w, h, x, y = camctl.crop_for_zoom(zoom)
            argv = ["scrcpy", "--video-source=camera", "--camera-facing=front",
                    f"--crop={w}:{h}:{x}:{y}"]
            self.assertEqual(camctl.parse_stream(argv)["zoom"], zoom)

    def test_parse_stream(self):
        self.assertEqual(camctl.parse_stream(SCRCPY_ARGV),
                         {"facing": "back", "zoom": 2.0, "width": 960, "height": 536,
                          "mic": False})

    def test_parse_stream_sees_the_phone_mic(self):
        argv = SCRCPY_ARGV[:6] + ["--audio-source=mic"] + SCRCPY_ARGV[7:]
        self.assertTrue(camctl.parse_stream(argv)["mic"])

    def test_parse_stream_without_crop_is_zoom_1(self):
        argv = ["scrcpy", "--video-source=camera", "--camera-facing=front"]
        self.assertEqual(camctl.parse_stream(argv)["zoom"], 1.0)

    def test_validate_stream_request(self):
        self.assertEqual(camctl.validate_stream_request({"facing": "back", "zoom": "2"}),
                         ("back", 2.0, None, False))
        self.assertEqual(camctl.validate_stream_request({}), ("front", 1.0, None, False))
        self.assertEqual(camctl.validate_stream_request({"mic": True}), ("front", 1.0, None, True))
        for bad in ({"facing": "side"}, {"zoom": 0.5}, {"zoom": 9}, {"zoom": "x"},
                    {"zoom": float("nan")}, {"serial": "a; rm -rf /"}, {"serial": "-s"},
                    {"mic": "yes"}, {"mic": 1}):
            with self.assertRaises(ValueError, msg=bad):
                camctl.validate_stream_request(bad)

    def test_safe_recording_name(self):
        self.assertTrue(camctl.safe_recording_name("2026-11-23_125051_call.mp3"))
        for bad in ("../secret.mp3", "a/b.mp3", ".hidden.mp3", "notes.txt", ""):
            self.assertFalse(camctl.safe_recording_name(bad), bad)

    def test_origin_allowed(self):
        ok = camctl.origin_allowed
        self.assertTrue(ok({"Host": "127.0.0.1:8787"}, 8787))
        self.assertTrue(ok({"Host": "localhost:8787", "Origin": "http://localhost:8787"}, 8787))
        self.assertFalse(ok({"Host": "127.0.0.1:8787", "Origin": "https://evil.example"}, 8787))
        self.assertFalse(ok({"Host": "evil.example"}, 8787))       # DNS rebinding
        self.assertFalse(ok({}, 8787))

    def test_parse_range(self):
        self.assertEqual(camctl.parse_range("bytes=0-", 100), (0, 99))
        self.assertEqual(camctl.parse_range("bytes=10-19", 100), (10, 19))
        self.assertEqual(camctl.parse_range("bytes=90-500", 100), (90, 99))
        self.assertEqual(camctl.parse_range("bytes=-10", 100), (90, 99))
        self.assertIsNone(camctl.parse_range("bytes=200-", 100))
        self.assertIsNone(camctl.parse_range("items=0-1", 100))


class AppTests(unittest.TestCase):
    def setUp(self):
        self.sys = FakeSystem()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.app = camctl.App(self.sys, recordings_dir=self.dir.name,
                              phonecam="/x/phonecam", callrec="/x/callrec",
                              state_dir=self.dir.name)

    def test_state_when_idle(self):
        st = self.app.state()
        self.assertEqual(len(st["phones"]), 2)
        self.assertFalse(st["stream"]["running"])
        self.assertTrue(st["loopback"])
        self.assertFalse(st["native_webcam"])
        self.assertEqual(st["recorder"], {"recording": False, "file": None, "started": None,
                                          "mic": "USB Headset", "mic_muted": False})
        self.assertEqual(st["recordings"], [])

    def test_state_reports_native_webcam_mode(self):
        self.sys.video.append("Pixel 8: Android Webcam")
        self.assertTrue(self.app.state()["native_webcam"])

    def test_stream_start_then_state(self):
        res = self.app.stream_start("back", 2.0, None)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(self.sys.spawned[0][0], ["/x/phonecam", "back", "2.0"])
        self.assertNotIn("ANDROID_SERIAL", self.sys.spawned[0][1])
        st = self.app.state()["stream"]
        self.assertEqual((st["running"], st["facing"], st["zoom"]), (True, "back", 2.0))

    def test_stream_start_with_the_phone_mic(self):
        self.assertEqual(self.app.stream_start("front", 1.0, None, mic=True), {"ok": True})
        self.assertEqual(self.sys.spawned[0][0], ["/x/phonecam", "front", "1.0", "mic"])
        self.assertTrue(self.app.state()["stream"]["mic"])
        self.app.stream_start("front", 1.0, None)          # turning the mic off again
        self.assertEqual(self.sys.spawned[1][0], ["/x/phonecam", "front", "1.0"])
        self.assertFalse(self.app.state()["stream"]["mic"])

    def test_stream_start_replaces_running_stream_and_passes_serial(self):
        self.app.stream_start("front", 1.0, None)
        self.app.stream_start("back", 1.5, "MOTO0000001")
        self.assertEqual(len(self.sys.procs), 1)
        self.assertEqual(self.sys.spawned[1][1]["ANDROID_SERIAL"], "MOTO0000001")
        self.assertEqual(self.app.state()["stream"]["facing"], "back")

    def test_stream_start_leaves_the_phones_own_webcam_mode_first(self):
        # In its built-in Webcam mode the phone holds the camera, so scrcpy
        # cannot open it; Start must switch the phone out of that mode.
        self.sys.video.append("Pixel 8: Android Webcam")
        res = self.app.stream_start("front", 1.0, "PIXEL000001")
        self.assertEqual(res, {"ok": True})
        adb = [c for c in self.sys.calls if c[0] == camctl.ADB and "devices" not in c
               and "getprop" not in c]
        self.assertEqual(adb, [
            [camctl.ADB, "-s", "PIXEL000001", "shell", "svc", "usb", "setFunctions"],
            [camctl.ADB, "-s", "PIXEL000001", "wait-for-device"],
        ])
        self.assertFalse(self.app.state()["native_webcam"])

    def test_stream_start_does_not_touch_usb_mode_otherwise(self):
        self.app.stream_start("front", 1.0, None)
        self.assertFalse(any("setFunctions" in c for c in self.sys.calls))

    def test_camera_in_use_error_is_explained(self):
        self.sys.spawn_survives = False
        self.sys.spawn_log = ("java.io.IOException: android.hardware.camera2.CameraAccessException: "
                              "The system-wide limit for number of open cameras has been reached\n"
                              "ERROR: Demuxer error\n")
        res = self.app.stream_start("front", 1.0, None)
        self.assertFalse(res["ok"])
        self.assertIn("another app on the phone", res["error"])

    def test_stream_start_failure_returns_the_log(self):
        self.sys.spawn_survives = False
        self.sys.spawn_log = "ERROR: Could not open camera\n"
        res = self.app.stream_start("front", 1.0, None)
        self.assertFalse(res["ok"])
        self.assertIn("Could not open camera", res["error"])

    def test_stream_start_times_out_if_sink_never_starts(self):
        self.sys.spawn_log = "INFO: waiting\n"
        res = self.app.stream_start("front", 1.0, None)
        self.assertFalse(res["ok"])
        self.assertEqual(self.sys.procs, {})     # the stuck stream was cleaned up

    def test_stream_stop(self):
        self.app.stream_start("front", 1.0, None)
        self.assertEqual(self.app.stream_stop(), {"ok": True})
        self.assertFalse(self.app.state()["stream"]["running"])

    def test_recorder_start_and_stop(self):
        self.assertTrue(self.app.recorder("start", "acme interview")["ok"])
        self.assertIn(["/x/callrec", "start", "acme_interview"], self.sys.calls)
        rec = self.app.state()["recorder"]
        self.assertEqual((rec["recording"], rec["file"], rec["started"]),
                         (True, "/rec/x.mp3", 990))
        self.assertTrue(self.app.recorder("stop")["ok"])
        self.assertFalse(self.app.state()["recorder"]["recording"])

    def test_recorder_rejects_unknown_action_and_strips_odd_names(self):
        with self.assertRaises(ValueError):
            self.app.recorder("erase")
        self.app.recorder("start", "../../etc/pass wd!")
        self.assertIn(["/x/callrec", "start", "etc_pass_wd"], self.sys.calls)

    def test_recordings_listed_newest_first(self):
        for i, name in enumerate(["a.mp3", "b.mp3", "notes.txt"]):
            path = os.path.join(self.dir.name, name)
            with open(path, "wb") as f:
                f.write(b"x" * (i + 1))
            os.utime(path, (100 + i, 100 + i))
        recs = self.app.state()["recordings"]
        self.assertEqual([r["name"] for r in recs], ["b.mp3", "a.mp3"])
        self.assertEqual(recs[0]["size"], 2)


class HttpBase(unittest.TestCase):
    """Real server, real sockets; only FakeSystem and FakeSink are fake."""

    def setUp(self):
        self.sys = FakeSystem()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sink = FakeSink()
        app = camctl.App(self.sys, recordings_dir=self.dir.name,
                         phonecam="/x/phonecam", callrec="/x/callrec",
                         state_dir=self.dir.name, sink=self.sink)
        self.server = camctl.make_server(app, port=0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        if isinstance(body, bytes):
            data = body
        else:
            data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     method=method, headers=headers or {})
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, dict(e.headers), e.read()

    def json(self, method, path, body=None, headers=None):
        status, _, raw = self.request(method, path, body, headers)
        return status, json.loads(raw)



class HttpIntegrationTests(HttpBase):
    def test_page_is_served(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"Camera", body)

    def test_full_cycle_twice(self):
        # Run the whole flow twice to catch state leaking between runs.
        for mic in (True, False):
            status, st = self.json("GET", "/api/state")
            self.assertEqual(status, 200)
            self.assertFalse(st["stream"]["running"])
            self.assertFalse(st["recorder"]["recording"])

            status, res = self.json("POST", "/api/stream",
                                    {"action": "start", "facing": "back", "zoom": 1.5,
                                     "mic": mic})
            self.assertEqual((status, res["ok"]), (200, True))
            self.assertEqual(res["state"]["stream"],
                             {"running": True, "facing": "back", "zoom": 1.5,
                              "width": 1280, "height": 720, "mic": mic})

            status, res = self.json("POST", "/api/recorder", {"action": "start"})
            self.assertEqual((status, res["ok"]), (200, True))
            self.assertTrue(res["state"]["recorder"]["recording"])

            self.json("POST", "/api/recorder", {"action": "stop"})
            status, res = self.json("POST", "/api/stream", {"action": "stop"})
            self.assertEqual(status, 200)
            self.assertFalse(res["state"]["stream"]["running"])

    def test_bad_input_is_a_400_and_starts_nothing(self):
        status, res = self.json("POST", "/api/stream", {"action": "start", "mic": "on"})
        self.assertEqual(status, 400)
        self.assertIn("mic", res["error"])
        status, res = self.json("POST", "/api/stream", {"action": "start", "zoom": 99})
        self.assertEqual(status, 400)
        self.assertIn("zoom", res["error"])
        self.assertEqual(self.sys.spawned, [])
        status, _ = self.json("POST", "/api/stream", {"action": "explode"})
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/stream", b"{not json")
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/stream", b"[1, 2]")
        self.assertEqual(status, 400)

    def test_stream_failure_is_reported_with_200_ok_false(self):
        self.sys.spawn_survives = False
        self.sys.spawn_log = "No phone found.\n"
        status, res = self.json("POST", "/api/stream", {"action": "start"})
        self.assertEqual(status, 200)
        self.assertFalse(res["ok"])
        self.assertIn("No phone found", res["error"])

    def test_cross_site_posts_are_refused(self):
        status, _ = self.json("POST", "/api/recorder", {"action": "start"},
                              headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.sys.rec["state"], "idle")

    def test_recording_download_with_range(self):
        with open(os.path.join(self.dir.name, "a.mp3"), "wb") as f:
            f.write(bytes(range(100)))
        status, headers, body = self.request("GET", "/recordings/a.mp3")
        self.assertEqual((status, len(body)), (200, 100))
        self.assertEqual(headers["Content-Type"], "audio/mpeg")
        status, headers, body = self.request("GET", "/recordings/a.mp3",
                                             headers={"Range": "bytes=10-19"})
        self.assertEqual((status, body), (206, bytes(range(10, 20))))
        self.assertEqual(headers["Content-Range"], "bytes 10-19/100")

    def test_recording_path_traversal_is_refused(self):
        for path in ("/recordings/..%2Fcamctl.log", "/recordings/missing.mp3",
                     "/recordings/a.txt"):
            status, _, _ = self.request("GET", path)
            self.assertEqual(status, 404, path)

    def test_unknown_paths_are_404(self):
        self.assertEqual(self.request("GET", "/nope")[0], 404)
        self.assertEqual(self.json("POST", "/api/nope", {})[0], 404)


class AutoRestartTests(unittest.TestCase):
    """The camera comes back by itself after a drop, unless the user stopped it."""

    def setUp(self):
        self.sys = FakeSystem()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.app = camctl.App(self.sys, recordings_dir=self.dir.name,
                              phonecam="/x/phonecam", callrec="/x/callrec",
                              state_dir=self.dir.name)

    def drop(self):
        self.sys.procs.clear()

    def test_nothing_happens_when_the_camera_was_never_started(self):
        self.app.watch_tick()
        self.assertEqual(self.sys.spawned, [])
        self.assertNotIn("reconnecting", self.app.state()["stream"])

    def test_restarts_with_the_same_settings_after_a_drop(self):
        self.assertTrue(self.app.stream_start("back", 2.0, "MOTO0000001")["ok"])
        self.drop()
        self.assertTrue(self.app.state()["stream"]["reconnecting"])
        self.app.watch_tick()
        st = self.app.state()["stream"]
        self.assertTrue(st["running"])
        self.assertEqual((st["facing"], st["zoom"]), ("back", 2.0))
        self.assertEqual(self.sys.spawned[-1],
                         (["/x/phonecam", "back", "2.0"], {"ANDROID_SERIAL": "MOTO0000001"}))
        self.assertEqual(len(self.sys.spawned), 2)

    def test_restart_keeps_the_phone_mic(self):
        self.app.stream_start("front", 1.5, None, mic=True)
        self.drop()
        self.app.watch_tick()
        self.assertEqual(self.sys.spawned[-1][0], ["/x/phonecam", "front", "1.5", "mic"])
        self.assertTrue(self.app.state()["stream"]["mic"])

    def test_running_stream_is_left_alone(self):
        self.app.stream_start("front", 1.5, None)
        self.app.watch_tick()
        self.assertEqual(len(self.sys.spawned), 1)

    def test_no_restart_after_the_user_stops(self):
        self.app.stream_start("front", 1.5, None)
        self.app.stream_stop()
        self.app.watch_tick()
        self.assertEqual(len(self.sys.spawned), 1)
        self.assertNotIn("reconnecting", self.app.state()["stream"])

    def test_waits_while_the_phone_is_unplugged_then_restarts(self):
        self.app.stream_start("front", 1.5, None)
        self.drop()
        self.sys.adb_output = "List of devices attached\n\n"
        self.app.watch_tick()
        self.assertEqual(len(self.sys.spawned), 1)
        self.assertTrue(self.app.state()["stream"]["reconnecting"])
        self.sys.adb_output = ADB_TWO
        self.app.watch_tick()
        self.assertEqual(len(self.sys.spawned), 2)
        self.assertTrue(self.app.state()["stream"]["running"])

    def test_waits_for_the_chosen_phone_not_any_phone(self):
        self.app.stream_start("front", 1.5, "MOTO0000001")
        self.drop()
        self.sys.adb_output = ("List of devices attached\n"
                               "OTHER123   device usb:1-1 model:Pixel_8 transport_id:9\n\n")
        self.app.watch_tick()
        self.assertEqual(len(self.sys.spawned), 1)

    def test_keeps_trying_when_a_restart_fails(self):
        self.app.stream_start("front", 1.5, None)
        self.drop()
        self.sys.spawn_survives = False
        self.sys.spawn_log = "ERROR: camera busy\n"
        self.app.watch_tick()
        self.assertTrue(self.app.state()["stream"]["reconnecting"])
        self.sys.spawn_survives = True
        self.sys.spawn_log = "INFO: v4l2 sink started to device: /dev/video10\n"
        self.app.watch_tick()
        self.assertTrue(self.app.state()["stream"]["running"])

    def test_failed_user_start_does_not_arm_the_restart(self):
        self.sys.spawn_survives = False
        self.sys.spawn_log = "ERROR: camera busy\n"
        self.assertFalse(self.app.stream_start("front", 1.5, None)["ok"])
        self.app.watch_tick()
        self.assertEqual(len(self.sys.spawned), 1)


class AutoRestartHttpTests(HttpIntegrationTests):
    def test_drop_and_recovery_twice(self):
        app = self.server.app
        for _ in range(2):
            status, res = self.json("POST", "/api/stream",
                                    {"action": "start", "facing": "front", "zoom": 1.5})
            self.assertEqual((status, res["ok"]), (200, True))
            self.sys.procs.clear()                      # the phone drops the camera
            _, st = self.json("GET", "/api/state")
            self.assertEqual(st["stream"], {"running": False, "reconnecting": True})
            app.watch_tick()
            _, st = self.json("GET", "/api/state")
            self.assertTrue(st["stream"]["running"])
            self.assertEqual(st["stream"]["zoom"], 1.5)
            status, res = self.json("POST", "/api/stream", {"action": "stop"})
            self.assertTrue(res["ok"])
            self.sys.procs.clear()
            app.watch_tick()
            _, st = self.json("GET", "/api/state")
            self.assertEqual(st["stream"], {"running": False})


# ------------------------------------------------- browser camera (Android < 12)

class BrowserPureTests(unittest.TestCase):
    def test_android_major(self):
        self.assertEqual(camctl.android_major("10\n"), 10)
        self.assertEqual(camctl.android_major("15"), 15)
        self.assertEqual(camctl.android_major("12.1\n"), 12)
        self.assertIsNone(camctl.android_major(""))
        self.assertIsNone(camctl.android_major("error: device offline"))

    def test_jpeg_size(self):
        self.assertEqual(camctl.jpeg_size(make_jpeg(1280, 720)), (1280, 720))
        self.assertEqual(camctl.jpeg_size(make_jpeg(640, 480, sof=0xC2)), (640, 480))
        self.assertIsNone(camctl.jpeg_size(b""))
        self.assertIsNone(camctl.jpeg_size(b"GIF89a....."))
        self.assertIsNone(camctl.jpeg_size(make_jpeg(1280, 720)[:12]))   # cut short
        self.assertIsNone(camctl.jpeg_size(make_jpeg(0, 720)))
        self.assertIsNone(camctl.jpeg_size(make_jpeg(1281, 720)))        # odd width


class BrowserAppTests(unittest.TestCase):
    def setUp(self):
        self.sys = FakeSystem()
        self.sys.adb_output = ADB_S9
        self.sink = FakeSink()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.app = camctl.App(self.sys, recordings_dir=self.dir.name,
                              phonecam="/x/phonecam", callrec="/x/callrec",
                              state_dir=self.dir.name, sink=self.sink)
        self.app.port = 8787

    def adb_calls(self, word):
        return [c for c in self.sys.calls if c[0] == camctl.ADB and word in c]

    def test_state_reports_the_android_version(self):
        self.sys.adb_output = ADB_TWO + ADB_S9.split("\n", 1)[1]
        phones = {p["serial"]: p for p in self.app.state()["phones"]}
        self.assertEqual(phones[S9]["android"], 10)
        self.assertEqual(phones["MOTO0000001"]["android"], 15)
        self.assertNotIn("android", phones["UNAUTH00001"])    # unauthorized: cannot ask
        self.app.state()
        self.assertEqual(len(self.adb_calls("getprop")), 2)      # asked once per phone

    def test_old_phone_opens_the_camera_page_instead_of_scrcpy(self):
        res = self.app.stream_start("back", 1.5, None)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(self.sys.spawned, [])
        self.assertIn([camctl.ADB, "-s", S9, "reverse", "tcp:8787", "tcp:8787"],
                      self.sys.calls)
        am = self.adb_calls("am")
        self.assertEqual(len(am), 1)
        self.assertIn("http://localhost:8787/phone", am[0])
        # same tab every time, instead of a new tab per start
        self.assertIn("com.android.browser.application_id", am[0])
        self.assertEqual(self.app.state()["stream"],
                         {"running": False, "waiting": True, "source": "browser",
                          "facing": "back", "zoom": 1.5})
        self.assertEqual(self.app.web_config(), {"run": True, "facing": "back", "zoom": 1.5})

    def test_browser_path_ignores_the_mic_request(self):
        self.assertEqual(self.app.stream_start("front", 1.0, S9, mic=True), {"ok": True})
        self.assertEqual(self.sys.spawned, [])
        self.assertNotIn("mic", self.app.state()["stream"])

    def test_frames_go_to_the_sink_and_show_as_running(self):
        self.app.stream_start("front", 1.0, S9)
        for _ in range(10):
            self.assertEqual(self.app.web_frame(make_jpeg(1280, 720)),
                             {"run": True, "facing": "front", "zoom": 1.0})
            self.sys.clock += 0.1
        self.assertEqual(len(self.sink.frames), 10)
        self.assertEqual(self.sink.frames[0][0], (1280, 720))
        st = self.app.state()["stream"]
        self.assertTrue(st["running"])
        self.assertNotIn("waiting", st)
        self.assertEqual((st["source"], st["width"], st["height"]), ("browser", 1280, 720))
        self.assertEqual(st["fps"], 10)

    def test_frames_stop_counting_as_running_when_they_stop_arriving(self):
        self.app.stream_start("front", 1.0, S9)
        self.app.web_frame(make_jpeg(1280, 720))
        self.sys.clock += camctl.WEB_STALE_SECONDS + 0.1
        st = self.app.state()["stream"]
        self.assertFalse(st["running"])
        self.assertTrue(st["waiting"])

    def test_frames_are_ignored_when_not_started(self):
        self.assertEqual(self.app.web_frame(make_jpeg(1280, 720))["run"], False)
        self.assertEqual(self.sink.frames, [])

    def test_non_jpeg_frame_is_rejected(self):
        self.app.stream_start("front", 1.0, S9)
        with self.assertRaises(ValueError):
            self.app.web_frame(b"not a jpeg")
        self.assertEqual(self.sink.frames, [])

    def test_stop_closes_the_sink_and_tells_the_page(self):
        self.app.stream_start("front", 1.0, S9)
        self.app.web_frame(make_jpeg(1280, 720))
        self.assertTrue(self.app.stream_stop()["ok"])
        self.assertEqual(self.sink.closed, 1)
        self.assertEqual(self.app.web_config()["run"], False)
        self.assertEqual(self.app.state()["stream"], {"running": False})

    def test_changing_lens_or_zoom_does_not_reload_the_page(self):
        self.app.stream_start("front", 1.0, S9)
        self.app.web_frame(make_jpeg(1280, 720))
        self.assertEqual(self.app.stream_start("back", 2.0, S9), {"ok": True})
        self.assertEqual(len(self.adb_calls("am")), 1)
        self.assertEqual(self.app.web_config(), {"run": True, "facing": "back", "zoom": 2.0})
        self.assertEqual(self.sink.closed, 0)

    def test_scrcpy_phone_takes_over_from_the_browser_stream(self):
        self.sys.adb_output = ADB_TWO + ADB_S9.split("\n", 1)[1]
        self.app.stream_start("front", 1.0, S9)
        self.app.web_frame(make_jpeg(1280, 720))
        self.assertTrue(self.app.stream_start("front", 1.0, "MOTO0000001")["ok"])
        self.assertEqual(len(self.sys.spawned), 1)
        self.assertEqual(self.sink.closed, 1)
        self.assertEqual(self.app.web_config()["run"], False)

    def test_browser_stream_takes_over_from_scrcpy(self):
        self.sys.adb_output = ADB_TWO + ADB_S9.split("\n", 1)[1]
        self.app.stream_start("front", 1.0, "MOTO0000001")
        self.assertTrue(self.sys.procs)
        self.app.stream_start("front", 1.0, S9)
        self.assertEqual(self.sys.procs, {})
        self.app.watch_tick()                       # must not bring scrcpy back
        self.assertEqual(len(self.sys.spawned), 1)

    def test_failed_reverse_is_reported_and_arms_nothing(self):
        self.sys.reverse_ok = False
        res = self.app.stream_start("front", 1.0, S9)
        self.assertFalse(res["ok"])
        self.assertIn("no devices", res["error"])
        self.assertEqual(self.app.web_config()["run"], False)

    def test_watch_restores_the_usb_tunnel_after_a_replug(self):
        self.app.stream_start("front", 1.0, S9)
        self.app.web_frame(make_jpeg(1280, 720))
        self.app.watch_tick()                       # frames flowing: leave it alone
        self.assertEqual(len(self.adb_calls("reverse")), 1)
        self.sys.clock += camctl.WEB_STALE_SECONDS + 0.1
        self.sys.adb_output = "List of devices attached\n\n"
        self.app.watch_tick()                       # unplugged: nothing to do
        self.assertEqual(len(self.adb_calls("reverse")), 1)
        self.sys.adb_output = ADB_S9
        self.app.watch_tick()                       # back: tunnel again, no page reload
        self.assertEqual(len(self.adb_calls("reverse")), 2)
        self.assertEqual(len(self.adb_calls("am")), 1)
        self.assertEqual(self.sys.spawned, [])


class BrowserHttpTests(HttpBase):
    """The phone page's own requests, over real sockets."""

    def setUp(self):
        super().setUp()
        self.sys.adb_output = ADB_S9

    def frame(self, data, conn=None, headers=None):
        hdrs = {"Content-Type": "image/jpeg", "Host": f"localhost:{self.port}",
                "Origin": f"http://localhost:{self.port}", **(headers or {})}
        conn.request("POST", "/api/frame", body=data, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())

    def test_phone_page_is_served(self):
        status, headers, body = self.request("GET", "/phone")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"getUserMedia", body)

    def test_full_browser_cycle_twice_on_one_kept_alive_connection(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        for round_ in range(2):
            _, res = self.json("POST", "/api/stream",
                               {"action": "start", "facing": "back", "zoom": 1.5})
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["state"]["stream"]["waiting"])
            _, cfg = self.json("GET", "/api/phone")
            self.assertEqual(cfg, {"run": True, "facing": "back", "zoom": 1.5})
            for _ in range(5):
                self.assertEqual(self.frame(make_jpeg(1280, 720), conn),
                                 (200, {"run": True, "facing": "back", "zoom": 1.5}))
            _, st = self.json("GET", "/api/state")
            self.assertTrue(st["stream"]["running"])
            self.assertEqual(st["stream"]["source"], "browser")
            self.json("POST", "/api/stream", {"action": "stop"})
            self.assertEqual(self.frame(make_jpeg(1280, 720), conn)[1]["run"], False)
            self.assertEqual(len(self.sink.frames), 5 * (round_ + 1))
            self.assertEqual(self.sink.closed, round_ + 1)
        # the tunnel URL uses the port this server actually listens on
        am = [c for c in self.sys.calls if "am" in c][0]
        self.assertIn(f"http://localhost:{self.port}/phone", am)

    def test_frames_are_not_held_back_by_nagle(self):
        # With Nagle on, every reply waits ~40 ms for a delayed ACK, which
        # capped the phone at 25 frames/s.
        import http.client
        import time
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        self.json("POST", "/api/stream", {"action": "start"})
        frame = make_jpeg(1280, 720) + b"x" * 150_000
        start = time.monotonic()
        for _ in range(30):
            self.assertEqual(self.frame(frame, conn)[0], 200)
        self.assertLess(time.monotonic() - start, 0.5)

    def test_bad_frames_are_400(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        self.json("POST", "/api/stream", {"action": "start"})
        self.assertEqual(self.frame(b"hello", conn)[0], 400)
        # the connection is still usable after a rejected frame
        self.assertEqual(self.frame(make_jpeg(1280, 720), conn)[0], 200)
        self.assertEqual(len(self.sink.frames), 1)

    def test_cross_site_frames_are_refused(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        self.json("POST", "/api/stream", {"action": "start"})
        status, _ = self.frame(make_jpeg(1280, 720), conn,
                               headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.sink.frames, [])


if __name__ == "__main__":
    unittest.main()
