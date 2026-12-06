"""Embedders and cross-encoders on CPU, for L1's vector lane and for reranking. Nothing else in Memory imports onnxruntime.

Every GPU belongs to the coding model. The provider is named and then checked: a session that ended up anywhere but the CPU is refused,
and the container this runs in has no GPU device anyway. Threads are bounded so that retrieval cannot starve capture or the owner.
"""
from __future__ import annotations

from pathlib import Path
import weakref

CPU = "CPUExecutionProvider"
DEFAULT_THREADS = 4
MAX_TOKENS = 512
# 16 pieces of 512 tokens took 550 MB and 22 s; 4 at a time take 150 MB and 17 s.
BATCH = 4
# Same scores, far less held at once: 16 pairs of 512 tokens took the service from 2.96 to 3.70 GB.
RERANK_BATCH = 4
# Each model's own conventions, from its model card. mean: masked mean of the last hidden state; cls: its first token.
PROFILES = {
    "multilingual-e5": {"query": "query: ", "passage": "passage: ", "pooling": "mean"},
    "bge-m3": {"query": "", "passage": "", "pooling": "cls"},
    "paraphrase-multilingual-mpnet": {"query": "", "passage": "", "pooling": "mean"},
}


def _session(path, threads):
    import onnxruntime
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    # Its arena keeps the largest batch's memory for good.
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    # Prepacking copies the weights to the heap. Without it a model with external data stays mapped from its file: pages the kernel can drop at no cost
    # and read back, instead of memory that can only be swapped. Same scores to the last digit, 30 ms more on a short query.
    options.add_session_config_entry("session.disable_prepacking", "1")
    session = onnxruntime.InferenceSession(str(path), sess_options=options, providers=[CPU])
    if session.get_providers() != [CPU]:
        raise RuntimeError("retrieval_model_not_on_cpu")
    return session


class _Held:
    """A tokenizer, in something a weak reference can hold."""

    def __init__(self, tokenizer):
        self.tokenizer = tokenizer


_tokenizers = weakref.WeakValueDictionary()


def _tokenizer(path, maximum):
    """One per file while anything uses it: a vocabulary of this size is 280 MB, and it leaves with its last user."""
    from tokenizers import Tokenizer
    key = (str(path), maximum)
    held = _tokenizers.get(key)
    if held is None:
        tokenizer = Tokenizer.from_file(str(path))
        tokenizer.enable_truncation(max_length=maximum)
        tokenizer.no_padding()
        held = _tokenizers[key] = _Held(tokenizer)
    return held


def _batch(tokenizer, session, texts, pairs=None):
    import numpy
    encoded = tokenizer.tokenizer.encode_batch(list(zip(texts, pairs)) if pairs is not None else list(texts))
    width = max(len(item.ids) for item in encoded)
    ids = numpy.zeros((len(encoded), width), dtype=numpy.int64)
    mask = numpy.zeros((len(encoded), width), dtype=numpy.int64)
    types = numpy.zeros((len(encoded), width), dtype=numpy.int64)
    for row, item in enumerate(encoded):
        ids[row, :len(item.ids)] = item.ids
        mask[row, :len(item.ids)] = item.attention_mask
        types[row, :len(item.ids)] = item.type_ids
    names = {i.name for i in session.get_inputs()}
    return {k: v for k, v in (("input_ids", ids), ("attention_mask", mask), ("token_type_ids", types)) if k in names}, mask


class Embedder:
    def __init__(self, model, tokenizer, profile, *, threads=DEFAULT_THREADS, maximum=MAX_TOKENS):
        self.session = _session(model, threads)
        self.tokenizer = _tokenizer(tokenizer, maximum)
        self.profile = PROFILES[profile]

    def _encode(self, texts, prefix):
        import numpy
        out = []
        order = sorted(range(len(texts)), key=lambda n: len(texts[n]))
        for start in range(0, len(order), BATCH):
            chosen = order[start:start + BATCH]
            inputs, mask = _batch(self.tokenizer, self.session, [prefix + texts[n] for n in chosen])
            names = [o.name for o in self.session.get_outputs()]
            # An export that names its pooled output: taken as it is.
            wanted = next((n for n in names if n in ("dense_vecs", "sentence_embedding")), names[0])
            hidden = self.session.run([wanted], inputs)[0]
            if hidden.ndim == 2:
                vectors = hidden
            elif self.profile["pooling"] == "cls":
                vectors = hidden[:, 0]
            else:
                weights = mask[..., None].astype(hidden.dtype)
                vectors = (hidden * weights).sum(axis=1) / weights.sum(axis=1).clip(min=1)
            vectors = vectors / numpy.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-9)
            out.extend(zip(chosen, vectors.astype(numpy.float32)))
        out.sort(key=lambda pair: pair[0])
        return numpy.stack([vector for _, vector in out]) if out else numpy.zeros((0, 0), dtype=numpy.float32)

    def passages(self, texts):
        return self._encode(texts, self.profile["passage"])

    def queries(self, texts):
        return self._encode(texts, self.profile["query"])


class Reranker:
    def __init__(self, model, tokenizer, *, threads=DEFAULT_THREADS, maximum=MAX_TOKENS):
        self.session = _session(model, threads)
        self.tokenizer = _tokenizer(tokenizer, maximum)

    def scores(self, query, texts, until=None):
        """``until``: a monotonic time past which the rest is not worth reading: a caller gone by then has its answer another way, and the next
        recall should not wait for this one's leftovers."""
        import numpy, time
        out = numpy.zeros(len(texts), dtype=numpy.float32)
        order = sorted(range(len(texts)), key=lambda n: len(texts[n]))
        for start in range(0, len(order), RERANK_BATCH):
            if until is not None and time.monotonic() >= until:
                raise TimeoutError("rerank_deadline")
            chosen = order[start:start + RERANK_BATCH]
            inputs, _ = _batch(self.tokenizer, self.session, [query] * len(chosen), [texts[n] for n in chosen])
            logits = self.session.run(None, inputs)[0]
            out[chosen] = logits.reshape(len(chosen), -1)[:, 0]
        return out


def exists(path):
    return Path(path).is_file()
