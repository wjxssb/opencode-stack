"""Voice-activity segmentation: cut the stream at pauses, so that every closed
segment can get its final text while the speaker goes on (PROTOCOL 5).

`Segmenter` is a small state machine over per-frame speech probabilities. The
probabilities come from a detector: `SileroDetector` (the deployed one, a small
ONNX model on the CPU) or `EnergyDetector` (no dependency beyond numpy; used when
no model file is configured, and in tests).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # 32 ms; the window Silero VAD is trained on
FRAME_MS = FRAME_SAMPLES * 1000 // SAMPLE_RATE


class Detector(Protocol):
    name: str

    def reset(self) -> None: ...

    def probability(self, frame: np.ndarray) -> float:
        """Speech probability of one frame of FRAME_SAMPLES float32 samples."""
        ...

    def settings(self) -> dict[str, Any]: ...


class EnergyDetector:
    """Frame level against the quietest frame of the last few seconds. Steady
    noise never rises above its own minimum; speech does, because it has gaps.
    It cannot tell speech from other intermittent loud sounds: it is the
    fallback, not the deployed detector."""

    name = "energy"

    def __init__(self, margin_db: float = 12.0, floor_db: float = -60.0, window_ms: int = 3000):
        self.margin_db, self.floor_db, self.window_ms = margin_db, floor_db, window_ms
        self.reset()

    def reset(self) -> None:
        from collections import deque

        self.levels: Any = deque(maxlen=max(1, self.window_ms // FRAME_MS))

    def probability(self, frame: np.ndarray) -> float:
        rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64)))) if len(frame) else 0.0
        level = 20.0 * np.log10(max(rms, 1e-7))
        self.levels.append(level)
        over = level - (max(min(self.levels), self.floor_db) + self.margin_db)
        return float(1.0 / (1.0 + np.exp(-over / 2.0)))

    def settings(self) -> dict[str, Any]:
        return {"detector": self.name, "margin_db": self.margin_db, "floor_db": self.floor_db, "window_ms": self.window_ms}


class SileroDetector:
    """Silero VAD (ONNX) on the CPU. `model_path` is the file `silero_vad.onnx` from
    the publisher's repository; its sha256 goes into the identity record."""

    name = "silero"
    CONTEXT = 64

    def __init__(self, model_path: str, threads: int = 1):
        import onnxruntime as ort  # imported here: tests run without it

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 4
        self.model_path = model_path
        self.session = ort.InferenceSession(model_path, sess_options=options, providers=["CPUExecutionProvider"])
        self.reset()

    def reset(self) -> None:
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, self.CONTEXT), dtype=np.float32)

    def probability(self, frame: np.ndarray) -> float:
        window = np.concatenate([self.context, frame.reshape(1, -1).astype(np.float32)], axis=1)
        out, self.state = self.session.run(None, {"input": window, "state": self.state,
                                                  "sr": np.array(SAMPLE_RATE, dtype=np.int64)})
        self.context = window[:, -self.CONTEXT:]
        return float(out.reshape(-1)[0])

    def settings(self) -> dict[str, Any]:
        from .identity import file_sha256

        return {"detector": self.name, "model_sha256": file_sha256(self.model_path)}


@dataclass(frozen=True)
class VadConfig:
    enter: float = 0.5           # probability that starts speech
    leave: float = 0.35          # probability below which a frame counts as a pause
    min_speech_ms: int = 96      # speech this long confirms a segment (shorter bursts are dropped)
    min_silence_ms: int = 480    # a pause this long closes the segment
    pre_roll_ms: int = 192       # audio kept before the first speech frame
    post_roll_ms: int = 192      # audio kept after the last speech frame
    soft_segment_ms: int = 12_000  # past this length a shorter pause closes the segment
    soft_silence_ms: int = 192
    max_segment_ms: int = 30_000   # hard limit; the cut goes to the quietest recent frame
    cut_search_ms: int = 2_000

    def settings(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class Segment:
    index: int
    start: int   # first sample (inclusive)
    end: int     # last sample (exclusive)
    forced: bool = False
    # How long the detector heard speech inside the segment, in ms: the frames in its speech state, the ones that
    # confirmed the segment included (the rolls before and after and the pauses are not). None: not measured (a
    # clip decoded whole, without the detector).
    speech_ms: int | None = None
    # The segment starts where a forced cut ended: it is the rest of one stretch of speech.
    continues: bool = False


class Segmenter:
    """Feed PCM16 bytes; collect events:

    ("open", index, start_sample)             a segment is confirmed as speech
    ("close", Segment)                        it ended at a pause (or was cut)
    ("speech", bool)                          the detector's state changed
    """

    def __init__(self, detector: Detector, config: VadConfig = VadConfig()):
        self.detector = detector
        self.config = config
        self.detector.reset()
        self._pending = b""
        self.samples = 0             # samples consumed in whole frames
        self._index = 0
        self._speech = False         # detector state with hysteresis
        self._candidate: int | None = None   # frame index where possible speech began
        self._speech_frames = 0
        self._open_start: int | None = None  # sample where the confirmed segment starts
        self._last_speech_end = 0    # sample after the last speech frame
        self._silence_frames = 0
        self._probs: list[tuple[int, float]] = []  # (frame start sample, probability) of the open segment
        self._floor = 0              # no segment may start before this sample
        self._heard = 0              # frames in the speech state that belong to the open segment
        self._continues = False      # the open segment is the rest of a forced cut

    @property
    def speech(self) -> bool:
        return self._speech

    @property
    def open_segment(self) -> tuple[int, int] | None:
        """(index, start_sample) of the confirmed open segment, if any."""
        return (self._index, self._open_start) if self._open_start is not None else None

    def feed(self, pcm: bytes) -> list[tuple[Any, ...]]:
        events: list[tuple[Any, ...]] = []
        data = self._pending + pcm
        step = FRAME_SAMPLES * 2
        usable = len(data) - len(data) % step
        self._pending = data[usable:]
        if usable:
            samples = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768.0
            for offset in range(0, len(samples), FRAME_SAMPLES):
                self._frame(samples[offset:offset + FRAME_SAMPLES], events)
        return events

    def flush(self) -> list[tuple[Any, ...]]:
        """End of audio: close the open segment at the last sample received."""
        events: list[tuple[Any, ...]] = []
        tail = len(self._pending) // 2
        total = self.samples + tail
        self._pending = b""
        if self._open_start is not None:
            end = total if self._speech or self._silence_frames == 0 else min(total, self._last_speech_end + self._ms(self.config.post_roll_ms))
            self._close(max(end, self._open_start + 1), False, events)
        self._candidate = None
        self._speech_frames = 0
        if self._speech:
            self._speech = False
            events.append(("speech", False))
        self.samples = total
        return events

    # -- internals -------------------------------------------------------
    @staticmethod
    def _ms(ms: int) -> int:
        return ms * SAMPLE_RATE // 1000

    def _frame(self, frame: np.ndarray, events: list[tuple[Any, ...]]) -> None:
        cfg = self.config
        start = self.samples
        self.samples += FRAME_SAMPLES
        probability = self.detector.probability(frame)
        was = self._speech
        if probability >= cfg.enter:
            self._speech = True
        elif probability < cfg.leave:
            self._speech = False
        if self._speech != was:
            events.append(("speech", self._speech))

        if self._speech:
            self._silence_frames = 0
            self._last_speech_end = self.samples
            if self._open_start is None:
                if self._candidate is None:
                    self._candidate, self._speech_frames = start, 0
                self._speech_frames += 1
                if self._speech_frames * FRAME_MS >= cfg.min_speech_ms:
                    self._open_start = max(self._floor, self._candidate - self._ms(cfg.pre_roll_ms), 0)
                    self._probs = []
                    self._heard = self._speech_frames - 1   # this frame is counted below with every other one
                    self._continues = False
                    events.append(("open", self._index, self._open_start))
        else:
            self._silence_frames += 1
            if self._open_start is None:
                self._candidate, self._speech_frames = None, 0

        if self._open_start is None:
            return
        if self._speech:
            self._heard += 1
        self._probs.append((start, probability))
        length_ms = (self.samples - self._open_start) * 1000 // SAMPLE_RATE
        silence_ms = self._silence_frames * FRAME_MS
        need = cfg.soft_silence_ms if length_ms >= cfg.soft_segment_ms else cfg.min_silence_ms
        if not self._speech and silence_ms >= need:
            end = min(self.samples, self._last_speech_end + self._ms(cfg.post_roll_ms))
            self._close(end, False, events)
        elif self.samples + FRAME_SAMPLES - self._open_start > self._ms(cfg.max_segment_ms):
            # one more frame would pass the limit: cut now, so no segment is ever longer
            self._close(self._quietest_cut(), True, events)

    def _quietest_cut(self) -> int:
        horizon = self.samples - self._ms(self.config.cut_search_ms)
        recent = [(p, s) for s, p in self._probs if s >= horizon]
        if not recent:
            return self.samples
        probability, sample = min(recent)
        return sample + FRAME_SAMPLES if probability < self.config.enter else self.samples

    def _close(self, end: int, forced: bool, events: list[tuple[Any, ...]]) -> None:
        segment = Segment(self._index, self._open_start, end, forced, self._heard * FRAME_MS, self._continues)
        events.append(("close", segment))
        self._index += 1
        self._floor = end
        self._open_start = None
        self._candidate = None
        self._speech_frames = 0
        self._probs = []
        self._heard = 0
        self._continues = False
        if forced and self._speech:
            # speech continues straight after a forced cut: the rest opens the next segment
            self._open_start = end
            self._continues = True
            events.append(("open", self._index, end))


def make_detector(model_path: str | None) -> Detector:
    return SileroDetector(model_path) if model_path else EnergyDetector()
