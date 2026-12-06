"""Stateless hybrid ranking over caller-owned candidates. No second memory DB.

The caller retains its original documents, index, timestamps and checkpoints.
Only the supplied, bounded candidate set is searched; this is not a claim of
full-corpus recall. Precomputed vectors must bind to the exact current model.
"""
import collections
import binascii
import math
import re
import time

from . import protocol as P


def terms(text):
    return re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]", text.lower())


async def search(daemon, msg):
    query, candidates = msg.get("query"), msg.get("candidates")
    if not isinstance(query, str) or not query.strip() or len(query) > P.LIMITS["max_query_chars"]:
        raise P.ProtocolError("BAD_MESSAGE", "need a bounded query")
    if not isinstance(candidates, list) or not 0 < len(candidates) <= P.LIMITS["max_texts"]:
        raise P.ProtocolError("BAD_MESSAGE", "need 1..512 caller-owned candidates")
    ids, usable = set(), []
    now = msg.get("as_of", time.time())
    limit = msg.get("limit", 10)
    if type(now) not in (int, float) or not math.isfinite(now) or type(limit) is not int or not 1 <= limit <= 20:
        raise P.ProtocolError("BAD_MESSAGE", "invalid as_of or limit")
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            raise P.ProtocolError("BAD_MESSAGE", "candidate must be an object")
        key, text = candidate.get("id"), candidate.get("text")
        if not isinstance(key, str) or not P.ID_RE.fullmatch(key) or key in ids or not isinstance(text, str) or len(text) > P.LIMITS["max_text_chars"]:
            raise P.ProtocolError("BAD_MESSAGE", "candidate needs unique id and bounded text")
        ids.add(key)
        for field in ("created_at", "updated_at", "expires_at"):
            value = candidate.get(field)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
                raise P.ProtocolError("BAD_MESSAGE", "timestamps are finite Unix seconds")
        if candidate.get("deleted") or (candidate.get("expires_at") is not None and candidate["expires_at"] <= now):
            continue
        if any(candidate.get(field, 0) > now for field in ("created_at", "updated_at") if candidate.get(field) is not None):
            continue
        if msg.get("owner") is not None and candidate.get("owner") != msg["owner"]:
            continue
        usable.append((index, candidate))
    if not usable:
        return {"type": "search_result", "results": [], "scope": "supplied_candidates", "as_of": now}
    import numpy as np
    q = await daemon.embed({"texts": [query], "kind": "query", "task": msg.get("task", "memory"), "expect": msg.get("expect")})
    query_vector = P.unpack_vectors(q["vectors"])[0]
    cached = msg.get("vectors")
    if cached is not None:
        if msg.get("vector_model") != q["model"]:
            raise P.ProtocolError("MODEL_MISMATCH", model=q["model"])
        try:
            all_vectors = P.unpack_vectors(cached)
            if all_vectors.shape != (len(candidates), len(query_vector)) or not np.isfinite(all_vectors).all():
                raise ValueError("shape or nonfinite")
            vectors = all_vectors[[index for index, _ in usable]]
        except (ValueError, KeyError, TypeError, binascii.Error):
            raise P.ProtocolError("BAD_MESSAGE", "invalid candidate vectors") from None
    else:
        embedded = await daemon.embed({"texts": [c["text"] for _, c in usable], "kind": "passage", "task": msg.get("task", "memory"), "expect": q["model"]})
        vectors = P.unpack_vectors(embedded["vectors"])
    dense = vectors @ query_vector / np.maximum(np.linalg.norm(vectors, axis=1) * np.linalg.norm(query_vector), 1e-8)
    counts = [collections.Counter(terms(c["text"])) for _, c in usable]
    lengths = [sum(c.values()) for c in counts]
    avg = sum(lengths) / len(lengths) or 1
    bm25 = [0.] * len(usable)
    for term in set(terms(query)):
        df = sum(term in c for c in counts)
        idf = math.log(1 + (len(counts) - df + .5) / (df + .5))
        for i, counter in enumerate(counts):
            tf = counter[term]
            bm25[i] += idf * tf * 2.2 / (tf + 1.2 * (.25 + .75 * lengths[i] / avg))
    fused = [0.] * len(usable)
    for scores in (dense, bm25):
        for rank, i in enumerate(sorted(range(len(usable)), key=lambda i: float(scores[i]), reverse=True)):
            fused[i] += 1 / (60 + rank + 1)
    chosen = sorted(range(len(usable)), key=lambda i: fused[i], reverse=True)[:100]
    reranked = await daemon.rerank({"query": query, "texts": [usable[i][1]["text"] for i in chosen], "task": msg.get("task", "memory")})
    ranking = sorted(zip(chosen, reranked["scores"]), key=lambda item: item[1], reverse=True)[:limit]
    return {"type": "search_result", "results": [{"candidate": usable[i][1], "score": score, "fusion_score": fused[i]} for i, score in ranking],
            "scope": "supplied_candidates", "candidate_count": len(candidates), "eligible_count": len(usable),
            "model": q["model"], "dim": len(query_vector), "reranker": reranked["model"], "as_of": now,
            "warning": "Source authority and unresolved conflicts remain caller-owned; ranking does not verify a memory or quotation."}
