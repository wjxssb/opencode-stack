"""A streaming transducer on the CPU through sherpa-onnx (X-ASR-zh-en).

Used two ways: `decode` runs a whole segment through the streaming model (the
fallback final), `stream_*` keeps a stream per open segment and returns the
growing hypothesis (the live partial).
"""
from __future__ import annotations

import glob
import os
from typing import Any, Sequence

import numpy as np

from .base import Engine, Result, is_silent


class SherpaTransducerEngine(Engine):
    name = "sherpa-transducer"
    vocabulary_mode = "none"
    streaming = True

    def __init__(self, model_dir: str | None = None, device: str = "cpu", dtype: str = "float32", **options: Any):
        super().__init__(model_dir, device, dtype, **options)
        self.model_name = options.get("model_name", "X-ASR-zh-en")
        self.threads = int(options.get("threads", 2))
        self.decoding_method = options.get("decoding_method", "greedy_search")
        # silence appended so the last chunk is complete and gets decoded; it must
        # be longer than the chunk of the model that decodes the final
        self.tail_padding_s = float(options.get("tail_padding_s", 2.4 if options.get("final") else 0.8))
        self.streams: dict[str, Any] = {}

    def _file(self, pattern: str, folder: str | None = None) -> str:
        folder = folder or self.live_dir
        found = sorted(glob.glob(os.path.join(folder, pattern)))
        if len(found) != 1:
            raise FileNotFoundError(f"{pattern} in {folder}: {len(found)} files")
        return found[0]

    def _recognizer(self, folder: str) -> Any:
        import sherpa_onnx

        return sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=self._file("tokens.txt", folder), encoder=self._file("encoder*.onnx", folder),
            decoder=self._file("decoder*.onnx", folder), joiner=self._file("joiner*.onnx", folder),
            num_threads=self.threads, sample_rate=16000, feature_dim=80, decoding_method=self.decoding_method,
            provider="cpu", enable_endpoint_detection=False)

    def load(self) -> None:
        # `model_dir` is what the identity covers. With `live`/`final` options it
        # holds two variants of the model: a short-chunk one for the live partials
        # and a long-chunk one for the finals (more context, fewer errors).
        self.live_dir = os.path.join(self.model_dir, self.options["live"]) if self.options.get("live") else self.model_dir
        self.final_dir = os.path.join(self.model_dir, self.options["final"]) if self.options.get("final") else self.live_dir
        self.recognizer = self._recognizer(self.live_dir)
        self.final_recognizer = self._recognizer(self.final_dir) if self.final_dir != self.live_dir else self.recognizer

        self.sense = None
        if self.options.get("sense"):
            import sherpa_onnx
            folder = os.path.join(self.model_dir, self.options["sense"])
            self.sense = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=self._file("model.int8.onnx", folder), tokens=self._file("tokens.txt", folder),
                num_threads=self.threads, provider="cpu", language="auto", use_itn=True)

    def decoding(self) -> dict[str, Any]:
        return {"decoding_method": self.decoding_method, "threads": self.threads, "tail_padding_s": self.tail_padding_s,
                "live": os.path.basename(self._file("encoder*.onnx", self.live_dir)),
                "final": "SenseVoice int8" if self.sense else os.path.basename(self._file("encoder*.onnx", self.final_dir))}

    @staticmethod
    def _drain(recognizer: Any, stream: Any) -> str:
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)
        return recognizer.get_result(stream).strip()

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = ()) -> Result:
        if is_silent(audio):
            return Result("", None, ["NO_SPEECH"])
        if self.sense is not None:
            offline = self.sense.create_stream()
            offline.accept_waveform(16000, np.pad(audio, (2400, 4800)))
            self.sense.decode_stream(offline)
            words = offline.result.text.strip()
            if words and "en" not in str(getattr(offline.result, "lang", "")):
                return Result(words, None, [])
        stream = self.final_recognizer.create_stream()
        stream.accept_waveform(16000, audio)
        stream.accept_waveform(16000, np.zeros(int(16000 * self.tail_padding_s), dtype=np.float32))
        stream.input_finished()
        return Result(self._drain(self.final_recognizer, stream), None, [])

    def stream_open(self, stream: str, language: str = "auto", vocabulary: Sequence[str] = ()) -> None:
        self.streams[stream] = self.recognizer.create_stream()

    def stream_feed(self, stream: str, audio: np.ndarray) -> str:
        handle = self.streams[stream]
        handle.accept_waveform(16000, audio)
        return self._drain(self.recognizer, handle)

    def stream_close(self, stream: str) -> None:
        self.streams.pop(stream, None)
