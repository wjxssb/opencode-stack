"""FireRedASR2-AED through the authors' code (github.com/FireRedTeam/FireRedASR2S).

`code_dir` (option) is the checkout of that repository. The checkpoint is a
pickle (`model.pth.tar`) from the authors' own model repository; loading it
runs their unpickling code, which is why only that repository is accepted.
The model writes Chinese characters and lower-case English, no punctuation.
"""
from __future__ import annotations

import os
import re
import sys
import types
from typing import Any, Sequence

import numpy as np

from .base import Engine, Result, is_silent


class FireRed2AedEngine(Engine):
    name = "firered2-aed"
    vocabulary_mode = "none"

    def __init__(self, model_dir: str | None = None, device: str = "cuda:0", dtype: str = "float16", **options: Any):
        super().__init__(model_dir, device, dtype, **options)
        self.model_name = options.get("model_name", "FireRedASR2-AED")
        self.code_dir = options.get("code_dir")
        self.settings = {
            "beam_size": int(options.get("beam_size", 3)), "nbest": 1, "decode_max_len": 0,
            "softmax_smoothing": float(options.get("softmax_smoothing", 1.25)),
            "aed_length_penalty": float(options.get("aed_length_penalty", 0.6)), "eos_penalty": 1.0,
        }
        self.max_seconds = float(options.get("max_seconds", 60.0))

    def load(self) -> None:
        import torch

        if self.code_dir and self.code_dir not in sys.path:
            sys.path.insert(0, self.code_dir)
        try:
            import torchaudio  # noqa: F401  only used by the authors' timestamp path
        except Exception:
            sys.modules["torchaudio"] = types.ModuleType("torchaudio")
        from fireredasr2s.fireredasr2.asr import load_fireredasr_aed_model
        from fireredasr2s.fireredasr2.data.asr_feat import ASRFeatExtractor
        from fireredasr2s.fireredasr2.tokenizer.aed_tokenizer import ChineseCharEnglishSpmTokenizer

        self.torch = torch
        self.features = ASRFeatExtractor(os.path.join(self.model_dir, "cmvn.ark"))
        self.tokenizer = ChineseCharEnglishSpmTokenizer(os.path.join(self.model_dir, "dict.txt"),
                                                        os.path.join(self.model_dir, "train_bpe1000.model"))
        model = load_fireredasr_aed_model(os.path.join(self.model_dir, "model.pth.tar"))
        model.eval()
        if self.dtype == "float16":
            model.half()
        elif self.dtype != "float32":
            raise ValueError("FireRedASR2-AED: float16 or float32")
        self.model = model.to(self.device)

    def decoding(self) -> dict[str, Any]:
        return dict(self.settings, max_seconds=self.max_seconds, lowercase=True)

    def decode(self, audio: np.ndarray, language: str = "auto", vocabulary: Sequence[str] = ()) -> Result:
        if is_silent(audio):
            return Result("", None, ["NO_SPEECH"])
        torch = self.torch
        flags = []
        if len(audio) > self.max_seconds * 16000:
            audio = audio[: int(self.max_seconds * 16000)]
            flags.append("TRUNCATED")
        feats, lengths, _durs, _paths, _ids = self.features([(16000, audio * 32768.0)], ["utt"])
        if feats is None:
            return Result("", None, ["NO_SPEECH"])
        feats, lengths = feats.to(self.device), lengths.to(self.device)
        if self.dtype == "float16":
            feats = feats.half()
        s = self.settings
        with torch.no_grad():
            hyps = self.model.transcribe(feats, lengths, s["beam_size"], s["nbest"], s["decode_max_len"],
                                         s["softmax_smoothing"], s["aed_length_penalty"], s["eos_penalty"],
                                         False, None, 0.0)
        ids = [int(i) for i in hyps[0][0]["yseq"].cpu()]
        text = re.sub(r"(<blank>)|(<sil>)", "", self.tokenizer.detokenize(ids))
        return Result(text.lower().strip(), None, flags)
