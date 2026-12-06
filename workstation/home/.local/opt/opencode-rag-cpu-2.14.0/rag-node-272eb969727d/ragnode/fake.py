"""Deterministic stand-ins for the models, for tests: no torch, no GPU.

Embedder: a hashed bag of character bigrams, L2-normalised, so related texts score higher than unrelated ones.
Reranker: word overlap. Parser: a PDF's text layer per page (PyMuPDF when present), else one fixed page.
"""
from __future__ import annotations

import hashlib
import math
import re


class Embedder:
    def __init__(self, spec):
        self.dim = int(spec.get("dim", 64))

    def encode(self, texts, kind="passage", task=None):
        import numpy as np
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            t = text.lower()
            for a, b in zip(t, t[1:]):
                h = int.from_bytes(hashlib.blake2b((a + b).encode(), digest_size=4).digest(), "little")
                out[row, h % self.dim] += 1.0
            n = math.sqrt(float((out[row] ** 2).sum())) or 1.0
            out[row] /= n
        return out


class Reranker:
    def scores(self, query, texts, task=None, until=None):
        q = set(re.findall(r"\w+", query.lower()))
        return [float(len(q & set(re.findall(r"\w+", t.lower())))) - 0.5 for t in texts]


class Aligner:
    def align(self, msg):
        import base64
        return {"type": "alignment", "timestamp_basis": "forced_alignment",
                "words": [{"text": msg["text"], "start_ms": 0, "end_ms": len(base64.b64decode(msg["pcm"])) // 32}]}


class Parser:
    def parse(self, path, pages=None, out=None):
        data = open(path, "rb").read()
        if data.startswith(b"%PDF-LARGEFRAME\n"):
            from . import protocol as P
            return {"pages":[{"page":1,"markdown":"x"*(P.LIMITS["max_json_bytes"]+1),"blocks":[]}],"engine":"fake"}
        if data.startswith(b"%PDF-OOM\n"):
            class OutOfMemoryError(RuntimeError):pass
            raise OutOfMemoryError('injected fixture only')
        if data.startswith(b"%PDF-SLOW\n"):  # exercise cancellation of an active fake job
            import time
            time.sleep(1)
        if data.startswith(b"%PDF-FAKE\n"):  # test seam: the pages are written in the file as JSON
            import json
            return {"pages": json.loads(data[len(b"%PDF-FAKE\n"):]), "engine": "fake"}
        try:
            import fitz
            doc = fitz.open(path)
            result = [{"page": i + 1, "markdown": doc[i].get_text(), "blocks": []} for i in range(len(doc)) if not pages or i+1 in pages]
        except Exception:
            result = [{"page": 1, "markdown": "fake page", "blocks": []}]
        return {"pages": result, "engine": "fake"}
