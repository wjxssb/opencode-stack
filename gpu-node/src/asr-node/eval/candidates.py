"""Candidates that are measured but not shipped in the daemon, and the table
of everything the bake-off runs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from typing import Any, Sequence

import numpy as np

from asrnode.engines.base import Engine, Result, is_silent


class WhisperEngine(Engine):
    """Whisper large-v3 / large-v3-turbo through Transformers."""

    name = "whisper"
    vocabulary_mode = "prompt"

    def load(self) -> None:
        import torch
        from transformers import WhisperForConditionalGeneration, WhisperProcessor
        from transformers.utils import logging as hf_logging

        hf_logging.set_verbosity_error()
        self.torch = torch
        self.model_name = self.options.get("model_name", "whisper")
        dtype = {"float16": torch.float16, "float32": torch.float32}[self.dtype]
        self.processor = WhisperProcessor.from_pretrained(self.model_dir, local_files_only=True)
        self.model = WhisperForConditionalGeneration.from_pretrained(self.model_dir, dtype=dtype, local_files_only=True)
        self.model.to(self.device).eval()

    def decoding(self) -> dict[str, Any]:
        return {"num_beams": 1, "do_sample": False, "task": "transcribe", "window": "30 s, long audio by the library's sequential algorithm"}

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = ()) -> Result:
        if is_silent(audio):
            return Result("", None, ["NO_SPEECH"])
        torch = self.torch
        long_form = len(audio) > 30 * 16000
        inputs = self.processor(audio, sampling_rate=16000, return_tensors="pt", truncation=not long_form,
                                padding="longest" if long_form else "max_length", return_attention_mask=True)
        features = inputs.input_features.to(self.device, self.model.dtype)
        kwargs: dict[str, Any] = {"task": "transcribe", "num_beams": 1, "do_sample": False,
                                  "attention_mask": inputs.attention_mask.to(self.device)}
        if language in ("zh", "en"):
            kwargs["language"] = language
        if vocabulary:
            kwargs["prompt_ids"] = self.processor.get_prompt_ids(", ".join(vocabulary), return_tensors="pt").to(self.device)
        if long_form:
            kwargs["return_timestamps"] = True
        with torch.inference_mode():
            ids = self.model.generate(features, **kwargs)
        text = self.processor.batch_decode(ids, skip_special_tokens=True)[0]
        if vocabulary:  # the library returns the prompt in front of the text
            prefix = ", ".join(vocabulary)
            text = text.strip()
            if text.startswith(prefix):
                text = text[len(prefix):]
        return Result(text.strip(), language if language != "auto" else None, [])


class FunAsrEngine(Engine):
    """Fun-ASR-Nano-2512 and SenseVoice-Small through the funasr package. For
    Fun-ASR-Nano the model class comes from the authors' repository
    (github.com/FunAudioLLM/Fun-ASR, `code_dir`)."""

    name = "funasr"

    def load(self) -> None:
        import logging

        import torch

        logging.disable(logging.WARNING)
        self.torch = torch
        self.kind = self.options["kind"]  # "nano" or "sensevoice"
        self.model_name = self.options.get("model_name", "funasr-" + self.kind)
        self.vocabulary_mode = "hotword" if self.kind == "nano" else "none"
        from funasr import AutoModel

        kwargs: dict[str, Any] = {"model": self.model_dir, "device": self.device, "disable_update": True,
                                  "disable_pbar": True, "log_level": "ERROR"}
        if self.kind == "nano":
            code_dir = self.options["code_dir"]
            if code_dir not in sys.path:
                sys.path.insert(0, code_dir)
            kwargs.update(trust_remote_code=True, remote_code=os.path.join(code_dir, "model.py"))
        self.auto = AutoModel(**kwargs)
        if self.dtype == "float16":
            self.auto.model.half()
        elif self.dtype != "float32":
            raise ValueError("float16 or float32")
        self.fp16 = self.dtype == "float16"

    def decoding(self) -> dict[str, Any]:
        return {"itn": True, "batch_size": 1, "kind": self.options["kind"]}

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = ()) -> Result:
        if is_silent(audio):
            return Result("", None, ["NO_SPEECH"])
        torch = self.torch
        tensor = torch.from_numpy(np.ascontiguousarray(audio))
        if self.kind == "nano":
            kwargs: dict[str, Any] = {"hotwords": list(vocabulary), "itn": True}
            if language in ("zh", "en"):
                kwargs["language"] = {"zh": "中文", "en": "英文"}[language]
        else:
            kwargs = {"language": language if language in ("zh", "en") else "auto", "use_itn": True}
        with torch.inference_mode(), torch.autocast("cuda", dtype=torch.float16, enabled=self.fp16 and self.device.startswith("cuda")):
            result = self.auto.generate(input=[tensor], cache={}, batch_size=1, **kwargs)
        text = result[0]["text"] if result else ""
        if self.kind == "sensevoice":
            from funasr.utils.postprocess_utils import rich_transcription_postprocess

            text = rich_transcription_postprocess(text)
        return Result(text.strip(), None, [])


class WhisperCppEngine(Engine):
    """The engine OpenCode uses today: whisper.cpp `whisper-cli`, Whisper small,
    CPU, 2 threads, no prompt. Runs the installed binary read-only."""

    name = "whisper.cpp"

    def load(self) -> None:
        self.binary = self.options["binary"]
        self.model_file = self.options["model_file"]
        self.model_name = "whisper.cpp-small"
        self.threads = int(self.options.get("threads", 2))
        for path in (self.binary, self.model_file):
            if not os.path.exists(path):
                raise FileNotFoundError(path)

    def decoding(self) -> dict[str, Any]:
        return {"threads": self.threads, "gpu": False, "flags": "-ng -np", "beam_size": 5}

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = ()) -> Result:
        import soundfile as sf

        with tempfile.TemporaryDirectory(dir=self.options.get("tmp")) as tmp:
            wav = os.path.join(tmp, "a.wav")
            sf.write(wav, audio, 16000, subtype="PCM_16")
            out = os.path.join(tmp, "out")
            # the same call the vision node makes today (visionnode/audio.py), minus -ojf
            subprocess.run([self.binary, "-m", self.model_file, "-f", wav, "-t", str(self.threads), "-ng",
                            "-l", language if language in ("zh", "en") else "auto", "-oj", "-of", out, "-np"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
            with open(out + ".json", encoding="utf-8") as handle:
                data = json.load(handle)
        text = "".join(segment["text"] for segment in data.get("transcription", []))
        return Result(text.strip(), None, [])


# The engine and model file the vision node runs today (read, never written).
WHISPER_CPP_BINARY = "/srv/homelab/opencode-remote/cpu-asr-whispercpp-81e5d362eb1148718c02b33f2a43f2d4/build/bin/whisper-cli"
WHISPER_CPP_MODEL = "/path/to/ggml-small-1be3a9b20638.bin"


def catalogue(root: str) -> dict[str, dict[str, Any]]:
    """name -> how to build the engine. `dtypes` lists what the bake-off tries."""
    models = os.path.join(root, "models")
    third = os.path.join(root, "src", "third_party")
    return {
        "qwen3-asr-1.7b": {"engine": "qwen3-asr", "model_dir": f"{models}/qwen3-asr-1.7b", "device": "cuda:0",
                           "dtypes": ["float16", "float32"], "options": {"model_name": "Qwen3-ASR-1.7B"}},
        "qwen3-asr-0.6b": {"engine": "qwen3-asr", "model_dir": f"{models}/qwen3-asr-0.6b", "device": "cuda:0",
                           "dtypes": ["float16", "float32"], "options": {"model_name": "Qwen3-ASR-0.6B"}},
        "firered2-aed": {"engine": "firered2-aed", "model_dir": f"{models}/firered2-aed", "device": "cuda:0",
                         "dtypes": ["float16", "float32"],
                         "options": {"model_name": "FireRedASR2-AED", "code_dir": f"{third}/FireRedASR2S"}},
        "funasr-nano-2512": {"class": FunAsrEngine, "model_dir": f"{models}/funasr-nano-2512", "device": "cuda:0",
                             "dtypes": ["float16", "float32"],
                             "options": {"kind": "nano", "model_name": "Fun-ASR-Nano-2512", "code_dir": f"{third}/Fun-ASR"}},
        "sensevoice-small": {"class": FunAsrEngine, "model_dir": f"{models}/sensevoice-small", "device": "cuda:0",
                             "dtypes": ["float16", "float32"], "options": {"kind": "sensevoice", "model_name": "SenseVoice-Small"}},
        "whisper-large-v3": {"class": WhisperEngine, "model_dir": f"{models}/whisper-large-v3", "device": "cuda:0",
                             "dtypes": ["float16", "float32"], "options": {"model_name": "whisper-large-v3"}},
        "whisper-large-v3-turbo": {"class": WhisperEngine, "model_dir": f"{models}/whisper-large-v3-turbo", "device": "cuda:0",
                                   "dtypes": ["float16", "float32"], "options": {"model_name": "whisper-large-v3-turbo"}},
        "x-asr-480ms": {"engine": "sherpa-transducer", "device": "cpu", "dtypes": ["float32"],
                        "model_dir": f"{models}/x-asr-zh-en/deployment/models/chunk-480ms-model",
                        "options": {"model_name": "X-ASR-zh-en-480ms", "threads": 2}},
        "x-asr-1920ms": {"engine": "sherpa-transducer", "device": "cpu", "dtypes": ["float32"],
                         "model_dir": f"{models}/x-asr-zh-en/deployment/models/chunk-1920ms-model",
                         "options": {"model_name": "X-ASR-zh-en-1920ms", "threads": 2, "tail_padding_s": 2.4}},
        "whispercpp-small": {"class": WhisperCppEngine, "device": "cpu", "dtypes": ["float32"], "model_dir": None,
                             "options": {"threads": 2, "tmp": os.path.join(root, "cache", "tmp"),
                                         "binary": WHISPER_CPP_BINARY, "model_file": WHISPER_CPP_MODEL}},
    }


def build(root: str, name: str, dtype: str, extra: dict[str, Any] | None = None) -> Engine:
    from asrnode.engines import create

    spec = catalogue(root)[name]
    options = dict(spec["options"], **(extra or {}))
    if "class" in spec:
        return spec["class"](model_dir=spec["model_dir"], device=spec["device"], dtype=dtype, **options)
    return create(spec["engine"], model_dir=spec["model_dir"], device=spec["device"], dtype=dtype, **options)
