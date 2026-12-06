from __future__ import annotations

import unittest

import numpy as np

from asrnode.vad import FRAME_MS, FRAME_SAMPLES, EnergyDetector, Segment, Segmenter, VadConfig


class Scripted:
    """A detector that plays a list of (milliseconds, probability)."""

    name = "scripted"

    def __init__(self, plan: list[tuple[int, float]]):
        self.frames = [p for ms, p in plan for _ in range(ms // FRAME_MS)]
        self.reset()

    def reset(self) -> None:
        self.at = 0

    def probability(self, frame: np.ndarray) -> float:
        self.at += 1
        return self.frames[self.at - 1] if self.at <= len(self.frames) else 0.0

    def settings(self) -> dict:
        return {"detector": self.name}


def run(plan: list[tuple[int, float]], config: VadConfig = VadConfig(), flush: bool = True, chunk: int = 640):
    total_ms = sum(ms for ms, _ in plan)
    pcm = b"\x00\x00" * (total_ms * 16)
    segmenter = Segmenter(Scripted(plan), config)
    events = []
    for offset in range(0, len(pcm), chunk):
        events += segmenter.feed(pcm[offset:offset + chunk])
    if flush:
        events += segmenter.flush()
    return events, segmenter


def ms(sample: int) -> int:
    return sample // 16


class SegmenterTest(unittest.TestCase):
    def test_one_utterance_with_rolls(self) -> None:
        events, _ = run([(960, 0.0), (1920, 0.9), (1920, 0.0)])
        opens = [e for e in events if e[0] == "open"]
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(len(closes), 1)
        segment = closes[0]
        self.assertEqual((segment.index, segment.forced), (0, False))
        self.assertEqual(ms(segment.start), 960 - 192)       # pre-roll
        self.assertEqual(ms(segment.end), 960 + 1920 + 192)  # post-roll
        # the open is announced once speech has lasted min_speech_ms
        self.assertEqual(ms(opens[0][2]), 960 - 192)
        self.assertEqual([e[1] for e in events if e[0] == "speech"], [True, False])

    def test_short_burst_is_dropped(self) -> None:
        events, _ = run([(640, 0.0), (64, 0.95), (960, 0.0), (64, 0.95), (640, 0.0)])
        self.assertEqual([e for e in events if e[0] in ("open", "close")], [])

    def test_pause_splits_and_segments_do_not_overlap(self) -> None:
        events, _ = run([(320, 0.0), (1600, 0.9), (640, 0.0), (1600, 0.9), (800, 0.0)])
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual([s.index for s in closes], [0, 1])
        self.assertLessEqual(closes[0].end, closes[1].start)
        self.assertEqual(ms(closes[1].start), max(ms(closes[0].end), 320 + 1600 + 640 - 192))

    def test_short_pause_does_not_split(self) -> None:
        events, _ = run([(320, 0.0), (1600, 0.9), (288, 0.0), (1600, 0.9), (800, 0.0)])
        self.assertEqual(len([e for e in events if e[0] == "close"]), 1)

    def test_hysteresis(self) -> None:
        # 0.4 is under `enter` but above `leave`: speech neither starts nor stops on it
        events, _ = run([(640, 0.4), (640, 0.9), (640, 0.4), (960, 0.0)])
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual(len(closes), 1)
        self.assertEqual(ms(closes[0].end), 640 + 1280 + 192)

    def test_long_segment_closes_at_a_shorter_pause(self) -> None:
        config = VadConfig(soft_segment_ms=3200)
        events, _ = run([(3520, 0.9), (224, 0.0), (1600, 0.9), (800, 0.0)], config)
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual(len(closes), 2)
        self.assertFalse(closes[0].forced)

    def test_forced_cut_at_the_quietest_recent_frame(self) -> None:
        config = VadConfig(max_segment_ms=6400, soft_segment_ms=60_000, cut_search_ms=1920)
        plan = [(4800, 0.9), (96, 0.42), (1920, 0.9), (4000, 0.9), (800, 0.0)]
        events, _ = run(plan, config)
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertTrue(closes[0].forced)
        self.assertEqual(ms(closes[0].end), 4800 + 32)        # just after the dip
        self.assertEqual(closes[1].start, closes[0].end)     # nothing lost, nothing doubled
        opens = [e for e in events if e[0] == "open"]
        self.assertEqual([o[1] for o in opens], [0, 1, 2][:len(opens)])
        self.assertLessEqual(max(s.end - s.start for s in closes), 6400 * 16)

    def test_forced_cut_without_a_dip_is_a_hard_cut(self) -> None:
        config = VadConfig(max_segment_ms=3200, soft_segment_ms=60_000)
        events, _ = run([(9600, 0.9), (800, 0.0)], config)
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertGreaterEqual(len(closes), 3)
        for before, after in zip(closes, closes[1:]):
            self.assertEqual(before.end, after.start)
        self.assertTrue(all(s.forced for s in closes[:-1]))

    def test_flush_closes_the_open_segment_at_the_last_sample(self) -> None:
        events, segmenter = run([(320, 0.0), (1610, 0.9)], flush=False)
        self.assertEqual(len([e for e in events if e[0] == "close"]), 0)
        self.assertEqual(segmenter.open_segment, (0, (320 - 192) * 16))
        tail = segmenter.flush()
        closes = [e[1] for e in tail if e[0] == "close"]
        self.assertEqual(ms(closes[0].end), 320 + 1610)  # the last sample received, not the last whole frame
        self.assertIsNone(segmenter.open_segment)
        self.assertEqual(segmenter.flush(), [])

    def test_flush_with_unconfirmed_speech_gives_nothing(self) -> None:
        events, _ = run([(640, 0.0), (64, 0.9)])
        self.assertEqual([e for e in events if e[0] in ("open", "close")], [])

    def test_a_segment_says_how_long_speech_was_heard_in_it(self) -> None:
        # the rolls and the pause inside do not count; the frames that confirmed the segment do
        events, _ = run([(960, 0.0), (1920, 0.9), (1920, 0.0)])
        self.assertEqual([e[1].speech_ms for e in events if e[0] == "close"], [1920])
        events, _ = run([(320, 0.0), (640, 0.9), (288, 0.0), (320, 0.9), (800, 0.0)])
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual([(s.speech_ms, s.continues) for s in closes], [(960, False)])
        self.assertGreater(ms(closes[0].end - closes[0].start), 960 + 288)
        # a burst just long enough to open a segment: all of it, and nothing more
        events, _ = run([(640, 0.0), (128, 0.95), (960, 0.0)])
        self.assertEqual([e[1].speech_ms for e in events if e[0] == "close"], [128])
        # frames between `leave` and `enter` after speech are still the speech state
        events, _ = run([(640, 0.0), (320, 0.9), (320, 0.4), (960, 0.0)])
        self.assertEqual([e[1].speech_ms for e in events if e[0] == "close"], [640])
        # flushed in the middle of speech: what was heard so far
        events, _ = run([(320, 0.0), (1600, 0.9)])
        self.assertEqual([e[1].speech_ms for e in events if e[0] == "close"], [1600])

    def test_the_parts_of_a_forced_cut_know_each_other(self) -> None:
        config = VadConfig(max_segment_ms=3200, soft_segment_ms=60_000)
        events, _ = run([(320, 0.0), (7040, 0.9), (800, 0.0)], config)
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual([(s.forced, s.continues) for s in closes], [(True, False), (True, True), (False, True)])
        self.assertEqual(sum(s.speech_ms for s in closes), 7040)      # every speech frame is in exactly one part
        after = [e[1] for e in run([(320, 0.0), (7040, 0.9), (800, 0.0), (640, 0.9), (800, 0.0)], config)[0] if e[0] == "close"]
        self.assertEqual((after[-1].continues, after[-1].speech_ms), (False, 640))   # a new segment after a pause is its own

    def test_any_chunking_gives_the_same_segments(self) -> None:
        plan = [(320, 0.0), (1600, 0.9), (640, 0.0), (1600, 0.9), (800, 0.0)]
        expected = [e[1] for e in run(plan)[0] if e[0] == "close"]
        for chunk in (2, 62, 640, 1024, 100_000):
            got = [e[1] for e in run(plan, chunk=chunk)[0] if e[0] == "close"]
            self.assertEqual(got, expected, chunk)


class EnergyDetectorTest(unittest.TestCase):
    @staticmethod
    def pcm(samples: np.ndarray) -> bytes:
        return (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()

    def test_tone_bursts_in_low_noise(self) -> None:
        rng = np.random.default_rng(7)
        rate = 16000
        t = np.arange(rate * 2) / rate
        burst = 0.3 * np.sin(2 * np.pi * 220 * t) * (1 + 0.5 * np.sin(2 * np.pi * 3 * t))
        noise = lambda seconds: 0.002 * rng.standard_normal(int(rate * seconds))
        audio = np.concatenate([noise(1.0), burst + noise(2.0), noise(1.2), burst + noise(2.0), noise(1.0)])
        segmenter = Segmenter(EnergyDetector())
        events = segmenter.feed(self.pcm(audio)) + segmenter.flush()
        closes = [e[1] for e in events if e[0] == "close"]
        self.assertEqual(len(closes), 2)
        self.assertAlmostEqual(closes[0].start / rate, 1.0 - 0.192, delta=0.1)
        self.assertAlmostEqual(closes[0].end / rate, 3.0 + 0.192, delta=0.1)
        self.assertAlmostEqual(closes[1].start / rate, 4.2 - 0.192, delta=0.1)

    def test_silence_and_steady_noise_open_nothing(self) -> None:
        rng = np.random.default_rng(3)
        for audio in (np.zeros(16000 * 5), 0.01 * rng.standard_normal(16000 * 5), 0.1 * rng.standard_normal(16000 * 5)):
            segmenter = Segmenter(EnergyDetector())
            events = segmenter.feed(self.pcm(audio)) + segmenter.flush()
            self.assertEqual([e for e in events if e[0] in ("open", "close")], [])


if __name__ == "__main__":
    unittest.main()
