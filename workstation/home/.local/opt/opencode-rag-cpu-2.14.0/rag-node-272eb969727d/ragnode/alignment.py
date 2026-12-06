"""On-demand word alignment; never run on the dictation path."""
import base64


class Aligner:
    def __init__(self, spec, pacer):
        import torch
        from transformers import AutoModelForTokenClassification, AutoProcessor
        self.torch, self.pacer = torch, pacer
        self.processor = AutoProcessor.from_pretrained(spec["path"], local_files_only=True)
        self.model = AutoModelForTokenClassification.from_pretrained(spec["path"], dtype=torch.float16, local_files_only=True).to("cuda").eval()

    def align(self, msg):
        import numpy as np
        self.pacer.pace()
        pcm = base64.b64decode(msg["pcm"], validate=True)
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        inputs, word_lists = self.processor.prepare_forced_aligner_inputs(audio=[audio], transcript=[msg["text"]], language=[msg["language"]])
        inputs = inputs.to("cuda", self.torch.float16)
        with self.torch.inference_mode():
            logits = self.model(**inputs).logits
        if not self.torch.isfinite(logits.float()).all():
            raise ValueError("non-finite alignment logits")
        aligned = self.processor.decode_forced_alignment(logits=logits, input_ids=inputs["input_ids"], word_lists=word_lists,
                     timestamp_token_id=self.model.config.timestamp_token_id)[0]
        words = [{"text": w["text"], "start_ms": round(float(w["start_time"]) * 1000), "end_ms": round(float(w["end_time"]) * 1000)} for w in aligned]
        if not words or any(w["start_ms"] < 0 or w["end_ms"] < w["start_ms"] or w["end_ms"] > len(audio) / 16 + 100 for w in words):
            raise ValueError("invalid alignment intervals")
        return {"type": "alignment", "words": words, "timestamp_basis": "forced_alignment"}
