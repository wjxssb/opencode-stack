"""Budgets, truncation and sensitive-path policy."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

# Never surface these paths in broad context results (MCP contract #25).
# The agent may still read them explicitly through normal file tools.
SENSITIVE_PATH_RE = re.compile(
    r"(^|/)(\.env|\.env\..*|credentials?|secrets?|id_rsa|id_ed25519|"
    r"\.npmrc|\.pypirc|\.netrc|auth.*\.json|service-account.*\.json|"
    r"secrets\.(ya?ml|toml|ini)|\.git-credentials|\.keytab)$",
    re.IGNORECASE,
)
SENSITIVE_DIR_RE = re.compile(
    r"(^|/)\.ssh(/|$)|(^|/)private-keys?(/|$)|(^|/)\.gnupg(/|$)",
    re.IGNORECASE,
)


def is_sensitive_path(path: str) -> bool:
    p = path.replace("\\", "/")
    return bool(SENSITIVE_PATH_RE.search(p) or SENSITIVE_DIR_RE.search(p))


def filter_sensitive(items: Iterable[Dict[str, Any]], path_keys: Iterable[str] = ("file", "path", "filename")) -> List[Dict[str, Any]]:
    out = []
    for it in items:
        if not isinstance(it, dict):
            out.append(it)
            continue
        if any(is_sensitive_path(str(it.get(k, ""))) for k in path_keys):
            continue
        out.append(it)
    return out


def truncate(items: List[Any], limit: int) -> tuple[List[Any], bool]:
    """Return (slice, truncated?)."""
    if limit is None or limit <= 0 or len(items) <= limit:
        return items, False
    return items[:limit], True


def edge_confidence(edge_source: Any) -> Dict[str, str]:
    """Map a CGC edge `source` attribute to the MCP precision contract."""
    s = (edge_source or "").lower()
    if s == "scip":
        return {"precision": "precise_scip", "confidence": "precise", "resolver": "SCIP"}
    if s == "lsp":
        return {"precision": "precise_lsp", "confidence": "precise", "resolver": "LSP"}
    return {"precision": "ast_heuristic", "confidence": "heuristic", "resolver": "TREE_SITTER"}
