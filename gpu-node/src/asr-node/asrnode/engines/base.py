"""What the worker process needs from a recognition engine."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

SAMPLE_RATE = 16000


@dataclass
class Result:
    text: str
    language: str | None = None
    flags: list[str] = field(default_factory=list)


class EngineOOM(Exception):
    """The engine ran out of GPU memory."""


class Engine:
    """One loaded model. Audio is float32 mono at 16 kHz in [-1, 1]."""

    name = "engine"            # engine family, e.g. "qwen3-asr"
    vocabulary_mode = "none"   # "prompt", "hotword" or "none"
    streaming = False          # supports stream_open/feed/close for partials
    # decode() may stop at a token budget that is smaller than the model's own limit (flag TOKEN_BUDGET) and takes
    # `full=True` to decode the same audio again without that smaller budget. The worker asks once.
    retry_full = False

    def __init__(self, model_dir: str | None = None, device: str = "cpu", dtype: str = "float32", **options: Any):
        self.model_dir = model_dir
        self.device = device
        self.dtype = dtype
        self.options = options
        self.model_name = options.get("model_name") or self.name

    # -- life cycle ----------------------------------------------------
    def load(self) -> None:
        raise NotImplementedError

    def decoding(self) -> dict[str, Any]:
        """Every setting that changes the output (goes into the identity)."""
        return {}

    def model_revision(self) -> str:
        import os

        if self.model_dir:
            path = os.path.join(self.model_dir, ".revision")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    return handle.read().strip()
        return "unknown"

    # -- recognition ---------------------------------------------------
    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = (), full: bool = False) -> Result:
        raise NotImplementedError

    def stream_open(self, stream: str, language: str = "auto", vocabulary: Sequence[str] = ()) -> None:
        raise NotImplementedError

    def stream_feed(self, stream: str, audio: np.ndarray) -> str:
        """Add audio to an open stream; return the whole current hypothesis."""
        raise NotImplementedError

    def stream_close(self, stream: str) -> None:
        raise NotImplementedError


_UNIT = re.compile(r"[一-鿿㐀-䶿]|[A-Za-z0-9']+|[^\s]")


def cut_repetition(text: str, min_repeats: int = 5, max_period: int = 12) -> tuple[str, bool]:
    """Detect a looping decoder ("好的好的好的好的…") and cut the loop off.

    A loop is the same run of 1..max_period units repeated at least
    `min_repeats` times in a row. Everything up to and including the first
    copy is kept. Returns (text, whether something was cut).
    """
    units = [(m.group(), m.start(), m.end()) for m in _UNIT.finditer(text)]
    count = len(units)
    for start in range(count):
        for period in range(1, max_period + 1):
            if start + period * min_repeats > count:
                break
            first = [u[0] for u in units[start:start + period]]
            repeats = 1
            while [u[0] for u in units[start + repeats * period:start + (repeats + 1) * period]] == first:
                repeats += 1
            # single units repeat legitimately ("哈哈哈", "888"): ask for more
            needed = max(min_repeats, 8) if period == 1 else min_repeats
            if repeats >= needed:
                return text[: units[start + period - 1][2]].rstrip(), True
    return text, False


def is_silent(audio: np.ndarray, floor: float = 1e-4) -> bool:
    return len(audio) == 0 or float(np.max(np.abs(audio))) < floor
