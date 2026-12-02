"""Unit tests for transcribe.py (live call text)."""
import array
import math
import os
import sys
import unittest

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


if __name__ == "__main__":
    unittest.main()
