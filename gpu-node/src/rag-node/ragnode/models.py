"""Embedders and rerankers on the V100, FP16, plain transformers with SDPA attention (no FlashAttention on SM70).

Profiles say each model's own conventions, from its model card:
  qwen3-embedding  last-token pooling, left padding, queries "Instruct: <task>\\nQuery:<text>", passages bare
  harrier          last-token pooling, left padding, queries "Instruct: <task>\\nQuery: <text>", passages bare
  bge-m3           CLS pooling, no prompts
  qwen3-reranker   causal LM judging yes/no; score = logit(yes) - logit(no) (log-odds, so thresholds sit on a logit scale)
  bge-reranker     sequence-classification logit

Batches are cut by a token budget (rows x longest row), so one long text cannot take the card's memory. Every vector is
L2-normalised float32. Nothing here reads or writes disk beyond loading the weights.
"""
from __future__ import annotations

import json
import os
import time

DEFAULT_TASK = {
    "memory": "Given a developer's request or question, retrieve the notes of past engineering sessions that answer or concern it",
    "docs": "Given a question, retrieve passages from the user's documents that answer it",
    "eval": "Given a developer's request or question, retrieve the notes of past engineering sessions that answer or concern it",
}
RERANK_TASK = {
    "memory": "Judge whether the engineering-session note answers or concerns the developer's request",
    "docs": "Judge whether the document passage answers the question",
    "eval": "Judge whether the engineering-session note answers or concerns the developer's request",
}

EMBED_PROFILES = {
    "qwen3-embedding": {"pooling": "last", "padding": "left", "query": "Instruct: {task}\nQuery:{text}", "passage": "{text}"},
    "harrier": {"pooling": "last", "padding": "left", "query": "Instruct: {task}\nQuery: {text}", "passage": "{text}"},
    "bge-m3": {"pooling": "cls", "padding": "right", "query": "{text}", "passage": "{text}"},
}

_QWEN_RR_PREFIX = ("<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and the Instruct provided. "
                   "Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n<|im_start|>user\n")
_QWEN_RR_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"


def _torch():
    import torch
    return torch


def cap_memory(cap_mib):
    """Allocator cap for this process, as the speech daemon sets its own (5,120 MiB)."""
    torch = _torch()
    if cap_mib and torch.cuda.is_available():
        total = torch.cuda.get_device_properties(0).total_memory / 2 ** 20
        torch.cuda.set_per_process_memory_fraction(min(1.0, cap_mib / total), 0)


def _batches(lengths, budget, max_rows=64):
    order = sorted(range(len(lengths)), key=lambda i: -lengths[i])
    batch, longest = [], 0
    for i in order:
        n = max(lengths[i], 1)
        if batch and (max(longest, n) * (len(batch) + 1) > budget or len(batch) >= max_rows):
            yield batch
            batch, longest = [], 0
        batch.append(i)
        longest = max(longest, n)
    if batch:
        yield batch


class Embedder:
    def __init__(self, path, profile, *, max_len=512, token_budget=32768, device="cuda:0", dtype="float16", pacer=None, dim=None):
        torch = _torch()
        from transformers import AutoModel, AutoTokenizer
        self.profile_name, self.profile = profile, EMBED_PROFILES[profile]
        self.max_len, self.budget, self.device, self.pacer, self.dim = max_len, token_budget, device, pacer, dim
        self.tok = AutoTokenizer.from_pretrained(path, padding_side=self.profile["padding"])
        began = time.monotonic()
        self.model = AutoModel.from_pretrained(path, dtype=getattr(torch, dtype), attn_implementation="sdpa").to(device).eval()
        self.load_s = round(time.monotonic() - began, 2)
        self.path = path

    def _format(self, texts, kind, task):
        key = "query" if kind == "query" else "passage"
        return [self.profile[key].format(task=task or DEFAULT_TASK["memory"], text=t) for t in texts]

    def encode(self, texts, kind="passage", task=None):
        torch = _torch()
        import numpy as np
        texts = self._format(list(texts), kind, task)
        if not texts:
            return np.zeros((0, self.dim or 0), dtype=np.float32)
        ids = self.tok(texts, truncation=True, max_length=self.max_len, add_special_tokens=True)["input_ids"]
        out = [None] * len(texts)
        for batch in _batches([len(x) for x in ids], self.budget):
            if self.pacer is not None:
                self.pacer.pace()
            enc = self.tok.pad({"input_ids": [ids[i] for i in batch]}, return_tensors="pt").to(self.device)
            with torch.inference_mode():
                hidden = self.model(**enc).last_hidden_state
                if self.profile["pooling"] == "cls":
                    v = hidden[:, 0]
                else:  # left padding: the last position is every row's last token
                    v = hidden[:, -1]
                if self.dim:
                    v = v[:, : self.dim]
                v = torch.nn.functional.normalize(v.float(), dim=-1).cpu().numpy()
            for row, i in enumerate(batch):
                out[i] = v[row]
        return np.stack(out).astype(np.float32)


class LlamaEmbedder:
    """The same embedder conventions as Embedder, the network in a private llama-server (GGUF, e.g. Q8_0) on a Unix socket.

    Token ids come from the model's own HF tokenizer (same prompt, same truncation, same appended end token as the FP16 path)
    and are sent as ids, so only the network's arithmetic differs. Pooling "last" and L2 normalisation as the profile says."""

    def __init__(self, spec, pacer=None):
        import tempfile
        from transformers import AutoTokenizer
        from .parse import LlamaServer
        self.profile_name, self.profile = spec["profile"], EMBED_PROFILES[spec["profile"]]
        self.max_len, self.pacer, self.dim = spec.get("max_len", 512), pacer, spec.get("dim")
        self.tok = AutoTokenizer.from_pretrained(spec["tokenizer_path"], padding_side=self.profile["padding"])
        began = time.monotonic()
        sockdir = tempfile.mkdtemp(prefix="ragnode-emb-")
        par = int(spec.get("parallel", 4))
        server_spec = dict(spec, mmproj=None, parallel=par, ctx_per_slot=self.max_len + 16)
        self.server = LlamaServer(server_spec, os.path.join(sockdir, "emb.sock"), extra=["--embedding", "--pooling", self.profile["pooling"],
                                                                                        "-ub", str(max(512, self.max_len)), "-b", str(max(512, self.max_len) * par)])
        self.load_s = round(time.monotonic() - began, 2)
        self.path = spec["gguf"]

    def encode(self, texts, kind="passage", task=None):
        import numpy as np
        from concurrent.futures import ThreadPoolExecutor
        key = "query" if kind == "query" else "passage"
        texts = [self.profile[key].format(task=task or DEFAULT_TASK["memory"], text=t) for t in texts]
        ids = self.tok(texts, truncation=True, max_length=self.max_len, add_special_tokens=True)["input_ids"]
        out = [None] * len(ids)
        step = 16

        def one(start):
            vecs = self.server.embed(ids[start:start + step])
            for k, v in enumerate(vecs):
                out[start + k] = v
        for chunk in range(0, len(ids), step * 8):
            if self.pacer is not None and len(ids) > 4:
                self.pacer.pace()
            with ThreadPoolExecutor(4) as ex:
                list(ex.map(one, range(chunk, min(len(ids), chunk + step * 8), step)))
        m = np.asarray(out, dtype=np.float32)
        if self.dim:
            m = m[:, : self.dim]
        return m / np.linalg.norm(m, axis=1, keepdims=True).clip(min=1e-9)


class Reranker:
    def __init__(self, path, profile, *, max_len=1024, token_budget=32768, device="cuda:0", dtype="float16", pacer=None):
        torch = _torch()
        from transformers import AutoTokenizer
        self.profile, self.max_len, self.budget, self.device, self.pacer = profile, max_len, token_budget, device, pacer
        began = time.monotonic()
        if profile == "qwen3-reranker":
            from transformers import AutoModelForCausalLM
            self.tok = AutoTokenizer.from_pretrained(path, padding_side="left")
            self.model = AutoModelForCausalLM.from_pretrained(path, dtype=getattr(torch, dtype), attn_implementation="sdpa").to(device).eval()
            self.yes = self.tok.convert_tokens_to_ids("yes")
            self.no = self.tok.convert_tokens_to_ids("no")
            self.prefix = self.tok.encode(_QWEN_RR_PREFIX, add_special_tokens=False)
            self.suffix = self.tok.encode(_QWEN_RR_SUFFIX, add_special_tokens=False)
        elif profile == "bge-reranker":
            from transformers import AutoModelForSequenceClassification
            self.tok = AutoTokenizer.from_pretrained(path)
            self.model = AutoModelForSequenceClassification.from_pretrained(path, dtype=getattr(torch, dtype), attn_implementation="sdpa").to(device).eval()
        else:
            raise ValueError(profile)
        self.load_s = round(time.monotonic() - began, 2)
        self.path = path

    def _qwen_inputs(self, query, texts, task):
        head = self.tok.encode(f"<Instruct>: {task}\n<Query>: {query}\n<Document>: ", add_special_tokens=False)
        room = self.max_len - len(self.prefix) - len(self.suffix) - len(head)
        if room < 32:  # a very long query keeps its end and leaves the document room
            head = head[-(self.max_len - len(self.prefix) - len(self.suffix) - 256):]
            room = 256
        rows = []
        for t in texts:
            doc = self.tok.encode(t, add_special_tokens=False)[:room]
            rows.append(self.prefix + head + doc + self.suffix)
        return rows

    def scores(self, query, texts, task=None, until=None):
        torch = _torch()
        texts = list(texts)
        out = [0.0] * len(texts)
        if not texts:
            return out
        if self.profile == "qwen3-reranker":
            rows = self._qwen_inputs(query, texts, task or RERANK_TASK["memory"])
            lengths = [len(r) for r in rows]
        else:
            enc_all = [self.tok(query, t, truncation="only_second", max_length=self.max_len)["input_ids"] for t in texts]
            rows, lengths = enc_all, [len(r) for r in enc_all]
        for batch in _batches(lengths, self.budget):
            if until is not None and time.monotonic() >= until:
                raise TimeoutError("rerank_deadline")
            if self.pacer is not None:
                self.pacer.pace()
            enc = self.tok.pad({"input_ids": [rows[i] for i in batch]}, return_tensors="pt").to(self.device)
            with torch.inference_mode():
                if self.profile == "qwen3-reranker":
                    logits = self.model(**enc, logits_to_keep=1).logits[:, -1, :]
                    s = (logits[:, self.yes] - logits[:, self.no]).float().cpu().tolist()
                else:
                    s = self.model(**enc).logits.view(-1).float().cpu().tolist()
            for row, i in enumerate(batch):
                out[i] = float(s[row])
        return out


def load_spec(spec):
    return json.loads(spec) if isinstance(spec, str) else spec


class EvalBackend:
    """For eval/memory_eval.py: specs are JSON {"path":…, "profile":…, "max_len":…, "dim":…}."""

    def __init__(self, embedder, reranker, max_len=512):
        torch = _torch()
        from .thermal import Pacer
        csv_path = os.environ.get("RAG_THERMAL_CSV")
        # Pacing agreed with the audit session after the 2026-11-13 02:59 UTC card loss: 86/84 °C stops, mean power <= 200 W
        # over 30 s, a rest to 60 °C after 240 s of continuous work.
        self.pacer = Pacer(csv_path=csv_path, power_budget_w=float(os.environ.get("RAG_POWER_BUDGET_W", "200")),
                           max_busy_s=float(os.environ.get("RAG_MAX_BUSY_S", "240")), rest_to_c=float(os.environ.get("RAG_REST_TO_C", "60"))).start()
        cap_memory(int(os.environ.get("RAG_CAP_MIB", "10240")))
        torch.cuda.reset_peak_memory_stats()
        e = load_spec(embedder)
        self.e = LlamaEmbedder(dict(e, cuda_visible_devices=os.environ.get("CUDA_VISIBLE_DEVICES", "")), pacer=self.pacer) if e.get("engine") == "llama.cpp" else Embedder(e["path"], e["profile"], max_len=e.get("max_len", max_len), dim=e.get("dim"), pacer=self.pacer,
                          token_budget=e.get("budget", 32768), dtype=e.get("dtype", "float16"))
        self.after_e = torch.cuda.max_memory_allocated()
        self.r = None
        if reranker:
            r = load_spec(reranker)
            # Not paced inside: the harness calls pace() before each timed rerank, so latency excludes the rests.
            self.r = Reranker(r["path"], r["profile"], max_len=r.get("max_len", 1024), token_budget=r.get("budget", 32768))
        self.task = e.get("task", "eval")

    def pace(self):
        self.pacer.pace()

    def embed(self, texts, kind):
        if kind == "query":  # a single query is timed: no rest inside it (the harness paces before it)
            pacer, self.e.pacer = self.e.pacer, None
            try:
                return self.e.encode(texts, kind, task=DEFAULT_TASK.get(self.task, self.task))
            finally:
                self.e.pacer = pacer
        return self.e.encode(texts, kind, task=DEFAULT_TASK.get(self.task, self.task))

    def rerank(self, query, texts):
        return self.r.scores(query, texts, task=RERANK_TASK.get(self.task, self.task))

    def info(self):
        torch = _torch()
        self.pacer.stop()
        return {"device": torch.cuda.get_device_name(0), "peak_alloc_mib": round(torch.cuda.max_memory_allocated() / 2 ** 20),
                "peak_reserved_mib": round(torch.cuda.max_memory_reserved() / 2 ** 20),
                "weights_mib": {"embedder": round(sum(p.numel() * p.element_size() for p in self.e.model.parameters()) / 2 ** 20) if hasattr(self.e, "model") else None,
                                "reranker": round(sum(p.numel() * p.element_size() for p in self.r.model.parameters()) / 2 ** 20) if self.r else None},
                "load_s": {"embedder": self.e.load_s, "reranker": self.r.load_s if self.r else None}, "thermal": self.pacer.summary()}
