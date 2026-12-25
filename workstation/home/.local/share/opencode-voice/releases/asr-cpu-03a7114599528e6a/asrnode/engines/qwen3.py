"""Qwen3-ASR (1.7B or 0.6B) through its native Transformers implementation."""
from __future__ import annotations

from typing import Any, Sequence

import numpy as np

from .base import Engine, Result, is_silent

LANGUAGE = {"zh": "zh", "en": "en"}


class Qwen3AsrEngine(Engine):
    name = "qwen3-asr"
    vocabulary_mode = "prompt"
    retry_full = True

    def __init__(self, model_dir: str | None = None, device: str = "cuda:0", dtype: str = "float16", **options: Any):
        super().__init__(model_dir, device, dtype, **options)
        self.model_name = options.get("model_name", "Qwen3-ASR")
        self.max_new_tokens = int(options.get("max_new_tokens", 448))
        self.tokens_per_second = float(options.get("tokens_per_second", 12.0))
        self.prompt_template = options.get("prompt_template", "Vocabulary: {terms}.")

    def load(self) -> None:
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor
        from transformers.utils import logging as hf_logging

        hf_logging.set_verbosity_error()
        self.torch = torch
        dtype = {"float16": torch.float16, "float32": torch.float32, "bfloat16": torch.bfloat16}[self.dtype]
        self.processor = AutoProcessor.from_pretrained(self.model_dir, local_files_only=True)
        self.model = AutoModelForMultimodalLM.from_pretrained(self.model_dir, dtype=dtype, local_files_only=True)
        self.model.to(self.device).eval()

    def decoding(self) -> dict[str, Any]:
        return {"do_sample": False, "num_beams": 1, "max_new_tokens": self.max_new_tokens,
                "tokens_per_second": self.tokens_per_second, "prompt_template": self.prompt_template,
                "language_map": LANGUAGE}

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = (), full: bool = False) -> Result:
        if is_silent(audio):
            return Result("", None, ["NO_SPEECH"])
        torch = self.torch
        prompt = self.prompt_template.format(terms=", ".join(vocabulary)) if vocabulary else None
        inputs = self.processor.apply_transcription_request(
            audio=audio, language=LANGUAGE.get(language), prompt=prompt).to(self.model.device, self.model.dtype)
        # The budget follows the audio's length; a decode that used all of it was cut short and is flagged. `full`:
        # the same audio again with the model's whole budget (the worker asks once after such a flag).
        budget = self.max_new_tokens if full else min(self.max_new_tokens, 48 + int(self.tokens_per_second * len(audio) / 16000))
        with torch.inference_mode():
            output = self.model.generate(**inputs, max_new_tokens=budget, do_sample=False, num_beams=1)
        generated = output[:, inputs["input_ids"].shape[1]:]
        if LANGUAGE.get(language):
            text = self.processor.decode(generated, return_format="transcription_only")[0]
            spoken = language
        else:
            parsed = self.processor.decode(generated, return_format="parsed")[0]
            text, spoken = parsed["transcription"], parsed["language"]
        flags = []
        if generated.shape[1] >= budget:
            flags.append("TOKEN_BUDGET")
        return Result(text.strip(), spoken, flags)
