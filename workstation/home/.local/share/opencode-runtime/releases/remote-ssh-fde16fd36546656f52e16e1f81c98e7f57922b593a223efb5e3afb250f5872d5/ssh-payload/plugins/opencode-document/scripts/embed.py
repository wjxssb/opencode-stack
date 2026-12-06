#!/usr/bin/env python3
"""Sandboxed text embeddings (multilingual-e5-small, int8 ONNX, CPU).

  embed.py <model_dir> <in.jsonl> <out.f32> [threads]

in.jsonl: one {"t": "<text>", "q": false} per line (q=true: a query — e5
wants "query: " / "passage: " prefixes). out.f32: little-endian float32,
N x 384, L2-normalised (cosine = dot product). Mean pooling over the
attention mask, as the model card specifies. Inputs are truncated to 512
tokens (the model's limit).
"""
import json
import sys

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

MAX_TOKENS = 512
BATCH = 32


def main():
    model_dir, src, dst = sys.argv[1], sys.argv[2], sys.argv[3]
    threads = int(sys.argv[4]) if len(sys.argv) > 4 else 4
    tok = Tokenizer.from_file(model_dir + "/tokenizer.json")
    tok.enable_truncation(MAX_TOKENS)
    tok.enable_padding(pad_id=1, pad_token="<pad>")
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    sess = ort.InferenceSession(model_dir + "/onnx/model_quantized.onnx", so, providers=["CPUExecutionProvider"])
    names = {i.name for i in sess.get_inputs()}
    rows = [json.loads(l) for l in open(src, encoding="utf-8") if l.strip()]
    texts = [("query: " if r.get("q") else "passage: ") + r["t"] for r in rows]
    out = open(dst, "wb")
    # sort by length so padding stays small; write back in input order
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    vecs = np.zeros((len(texts), 384), dtype=np.float32)
    for s in range(0, len(order), BATCH):
        idx = order[s:s + BATCH]
        enc = tok.encode_batch([texts[i] for i in idx])
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in names:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = sess.run(None, feed)[0]
        m = mask[..., None].astype(np.float32)
        pooled = (hidden * m).sum(1) / np.clip(m.sum(1), 1e-9, None)
        pooled /= np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12, None)
        vecs[idx] = pooled
    out.write(vecs.astype("<f4").tobytes())
    out.close()


if __name__ == "__main__":
    main()
