"""Tests for `callrec sources`: runs the real script with fake PipeWire tools."""
import json
import os
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CALLREC = os.path.join(os.path.dirname(os.path.dirname(HERE)), "scripts", "callrec.sh")


def node(name, media_class, description=None):
    return {"info": {"props": {"node.name": name, "media.class": media_class,
                               "node.description": description or name},
                     "params": {"Props": [{"mute": False}]}}}


class CallrecSourcesTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.bin = os.path.join(self.dir.name, "bin")
        os.mkdir(self.bin)
        self.tool("pgrep", "exit 1")
        self.tool("wpctl", 'echo \' * node.description = "Built-in mic"\'')
        self.nodes([])

    def tool(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def nodes(self, objs):
        data = os.path.join(self.dir.name, "pw.json")
        with open(data, "w") as f:
            json.dump(objs, f)
        self.tool("pw-dump", f"cat '{data}'")

    def run_sources(self, **env):
        full = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"],
                "XDG_RUNTIME_DIR": self.dir.name}
        full.pop("CALLREC_MIC", None)
        full.update(env)
        return subprocess.run(["bash", CALLREC, "sources"], capture_output=True,
                              text=True, env=full, timeout=20)

    def test_bluetooth_mic_and_two_sinks(self):
        self.nodes([node("bluez_input.X", "Audio/Source"),
                    node("alsa_output.A", "Audio/Sink"),
                    node("bluez_output.B", "Audio/Sink"),
                    node("phone_mic_feed", "Audio/Sink")])
        r = self.run_sources()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(),
                         ["mic\tbluez_input.X", "output\talsa_output.A.monitor",
                          "output\tbluez_output.B.monitor"])

    def test_default_mic_when_no_headset(self):
        self.nodes([node("alsa_output.A", "Audio/Sink")])
        r = self.run_sources()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "mic\t@DEFAULT_SOURCE@")

    def test_env_override(self):
        self.nodes([node("bluez_input.X", "Audio/Source"), node("alsa_output.A", "Audio/Sink")])
        r = self.run_sources(CALLREC_MIC="foo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "mic\tfoo")

    def test_no_sinks_fails(self):
        self.nodes([node("bluez_input.X", "Audio/Source")])
        r = self.run_sources()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
