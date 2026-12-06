"""Engineering-memory reflect policy for the job-gate-v1 deployment.

Two measured defects motivate it (Gold epoch memepoch_0c395a25, 2026-10-09):

* Reflect budgets its context with ``HINDSIGHT_API_TOKENIZER_ENCODING`` (o200k_base),
  while the job gate admits a call by the served Qwen tokenizer and chat template.
  Hash-heavy evidence counted 8803 o200k tokens but 11228 Qwen tokens, so no
  o200k budget can be mapped onto the gate's per-call limit. When configured, reflect
  counts with the gate's own tokenizer files instead (read-only mount, pinned by
  SHA-256). Literal special-token strings are counted as plain text, which is never
  fewer tokens than the gate's parse, so the count is an upper bound per text.

* Every memory carries engmem's storage-binding metadata (scope, revisions, payload
  and epoch hashes, member ids). Reflect shows metadata to the model, and on that
  bank it was 7062 of 11228 recall tokens against 1045 tokens of fact text. When an
  allowlist is configured, only the listed keys reach the model. Storage, the recall
  API and ``based_on`` provenance (re-read from the store) are unchanged.

Both are inert unless their environment variables are set.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

TOKENIZER_DIR_ENV = "ENGMEM_REFLECT_TOKENIZER_DIR"
TOKENIZER_SHA256_ENV = "ENGMEM_REFLECT_TOKENIZER_SHA256"
METADATA_KEYS_ENV = "ENGMEM_REFLECT_METADATA_KEYS"
MAX_CONTEXT_ENV = "HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS"
TOKENIZER_FILES = (
    "Strata/tools/strata_tokenizer.py",
    "tokenizer/vocab.json",
    "tokenizer/merges.txt",
    "tokenizer/token_type.json",
)


def tokenizer_configured() -> bool:
    return bool(os.environ.get(TOKENIZER_DIR_ENV))


@lru_cache(maxsize=1)
def _tokenizer():
    root = Path(os.environ[TOKENIZER_DIR_ENV])
    pins = json.loads(os.environ.get(TOKENIZER_SHA256_ENV) or "{}")
    if set(pins) != set(TOKENIZER_FILES):
        raise ValueError("engmem_reflect_tokenizer_pins_incomplete")
    for name, digest in pins.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
            raise ValueError("engmem_reflect_tokenizer_identity_changed")
    spec = importlib.util.spec_from_file_location("engmem_reflect_strata_tokenizer", root / TOKENIZER_FILES[0])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    vocab = json.loads((root / "tokenizer/vocab.json").read_text())
    tokens = [None] * len(vocab)
    for token, index in vocab.items():
        tokens[index] = token
    return module.Tokenizer(
        tokens,
        (root / "tokenizer/merges.txt").read_text().split("\n"),
        json.loads((root / "tokenizer/token_type.json").read_text()),
    )


def count(text: str) -> int:
    return len(_tokenizer().encode(text))


def metadata_keys() -> frozenset[str] | None:
    raw = os.environ.get(METADATA_KEYS_ENV)
    if raw is None:
        return None
    return frozenset(k.strip() for k in raw.split(",") if k.strip())


def filter_metadata(d: dict[str, Any]) -> dict[str, Any]:
    """Keep only allowlisted metadata keys in one serialized tool result (mutates ``d``)."""
    keys = metadata_keys()
    if keys is None or not isinstance(d.get("metadata"), dict):
        return d
    kept = {k: v for k, v in d["metadata"].items() if k in keys}
    if kept:
        d["metadata"] = kept
    else:
        d.pop("metadata")
    return d


def validate() -> None:
    """Fail closed at startup: job-gate deployments must budget reflect in gate tokens."""
    if not tokenizer_configured():
        raise ValueError("engmem_reflect_gate_tokenizer_required")
    _tokenizer()
    if metadata_keys() is None:
        raise ValueError("engmem_reflect_metadata_allowlist_required")
    raw = os.environ.get(MAX_CONTEXT_ENV, "")
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError("engmem_reflect_max_context_tokens_required")
