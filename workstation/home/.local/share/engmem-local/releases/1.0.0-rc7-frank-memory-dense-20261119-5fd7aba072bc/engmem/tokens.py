"""Tokenizer-aware budgeting using the same model-family tokenizers OpenCode is configured with.

The family is resolved from OpenCode's own ``tokenizer.families`` config (model ->
local tokenizer.json with pinned SHA256). Unknown models fall back to the
configured default family and the frame reports that it did so. No byte/char
ratio is used for budgets.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path


class TokenCounter:
    def __init__(self, opencode_config_path, default_family="qwen3.8"):
        self.lock = threading.Lock()
        self.cache = {}
        self.families = {}
        self.model_to_family = {}
        self.default_family = default_family
        try:
            text = Path(opencode_config_path).expanduser().read_text()
            cfg = json.loads(re.sub(r"(?m)^\s*//.*$", "", text))
            for fam, spec in ((cfg.get("tokenizer") or {}).get("families") or {}).items():
                self.families[fam] = {"path": str(Path(spec["path"]).expanduser()), "sha256": spec.get("sha256")}
                for m in spec.get("models") or []:
                    self.model_to_family[m] = fam
        except (OSError, ValueError):
            pass

    def family_for(self, model_ref):
        if isinstance(model_ref, dict):
            key = f"{model_ref.get('providerID')}/{model_ref.get('id') or model_ref.get('modelID')}"
        else:
            key = str(model_ref or "")
        fam = self.model_to_family.get(key)
        return (fam, False) if fam else (self.default_family, True)

    def _load(self, family):
        with self.lock:
            if family in self.cache:
                return self.cache[family]
            from tokenizers import Tokenizer
            spec = self.families.get(family)
            if not spec:
                raise KeyError(f"tokenizer family {family} not configured")
            raw = Path(spec["path"]).read_bytes()
            if spec.get("sha256") and hashlib.sha256(raw).hexdigest() != spec["sha256"]:
                raise ValueError(f"tokenizer {family} hash mismatch")
            tok = Tokenizer.from_str(raw.decode())
            # About 150 MB each, and a session talks to one model: the default stays, the one in use joins it, and another replaces that one. A cold load is 0.4 s.
            for held in [name for name in self.cache if name != self.default_family]:
                del self.cache[held]
            self.cache[family] = tok
            return tok

    def count(self, text, family):
        return len(self._load(family).encode(text, add_special_tokens=False).ids)
