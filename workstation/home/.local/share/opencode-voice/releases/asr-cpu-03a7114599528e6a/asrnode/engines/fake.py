"""An engine without a model, for tests of the worker and the server.

The text says which engine decoded how much audio: "<label>:<ms>ms". Options
script failures by call number (1-based, counted per process): `oom_on`,
`fail_on`, `crash_on`, `loop_on`, `hang_on`; `oom_always`; `delay_ms`;
`load_ms`; `load_fail`. `budget_on` (call numbers) and `budget_always`: the decode
stops at its token budget (flag TOKEN_BUDGET, text cut to "<label>:cut"); with
`full=True` it is whole again unless `budget_always`.
"""
from __future__ import annotations

import os
import time
from typing import Any, Sequence

import numpy as np

from .base import Engine, EngineOOM, Result, is_silent


class FakeEngine(Engine):
    name = "fake"
    streaming = True
    retry_full = True

    def __init__(self, model_dir: str | None = None, device: str = "cpu", dtype: str = "float32", **options: Any):
        super().__init__(model_dir, device, dtype, **options)
        self.label = options.get("label", "fake")
        self.vocabulary_mode = options.get("vocabulary_mode", "prompt")
        self.model_name = options.get("model_name", "fake-" + self.label)
        self.calls = 0
        self.streams: dict[str, int] = {}

    def load(self) -> None:
        time.sleep(self.options.get("load_ms", 0) / 1000)
        marker = self.options.get("load_fail_once")
        if marker and not os.path.exists(marker):
            open(marker, "w").close()
            raise EngineOOM("scripted: no memory at load")
        if self.options.get("load_fail"):
            raise RuntimeError("scripted load failure")

    def decoding(self) -> dict[str, Any]:
        return {"scripted": True, "label": self.label}

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = (), full: bool = False) -> Result:
        options = self.options
        if full:
            # the worker's second try of the call before: not a new call
            text = f"{self.label}:{len(audio) * 1000 // 16000}ms" + (f"+{len(vocabulary)}v" if vocabulary and self.vocabulary_mode != "none" else "")
            if options.get("budget_always"):
                return Result(f"{self.label}:cut", "zh" if language == "auto" else language, ["TOKEN_BUDGET"])
            return Result(text + "/full", "zh" if language == "auto" else language)
        self.calls += 1
        time.sleep(options.get("delay_ms", 0) / 1000)
        if self.calls in options.get("crash_on", ()):
            os._exit(71)
        if self.calls in options.get("hang_on", ()):
            time.sleep(3600)
        once = options.get("oom_once")
        if once and not os.path.exists(once):
            open(once, "w").close()
            raise EngineOOM("scripted: out of memory once")
        if options.get("oom_always") or self.calls in options.get("oom_on", ()):
            raise EngineOOM("scripted: out of memory")
        if self.calls in options.get("fail_on", ()):
            raise RuntimeError("scripted failure")
        if is_silent(audio):
            return Result("", language if language != "auto" else None, ["NO_SPEECH"])
        text = f"{self.label}:{len(audio) * 1000 // 16000}ms"
        if vocabulary and self.vocabulary_mode != "none":
            text += f"+{len(vocabulary)}v"
        if self.calls in options.get("loop_on", ()):
            text = text + " " + "好的" * 40
        if options.get("budget_always") or self.calls in options.get("budget_on", ()):
            return Result(f"{self.label}:cut", "zh" if language == "auto" else language, ["TOKEN_BUDGET"])
        return Result(text, "zh" if language == "auto" else language)

    def stream_open(self, stream: str, language: str = "auto", vocabulary: Sequence[str] = ()) -> None:
        self.streams[stream] = 0

    def stream_feed(self, stream: str, audio: np.ndarray) -> str:
        self.streams[stream] += len(audio)
        return f"{self.label}~{self.streams[stream] * 1000 // 16000}ms"

    def stream_close(self, stream: str) -> None:
        self.streams.pop(stream, None)
