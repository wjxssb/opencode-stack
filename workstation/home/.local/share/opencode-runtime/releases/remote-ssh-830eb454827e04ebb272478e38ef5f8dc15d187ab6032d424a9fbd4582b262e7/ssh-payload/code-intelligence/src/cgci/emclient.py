"""Engineering Memory bridge client (late fusion; never authoritative)."""

from __future__ import annotations

import json
import os
from contextvars import ContextVar
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

BRIDGE_URL = os.environ.get("CGCI_MEMORY_URL")
SESSION = ContextVar("cgci_native_session", default=None)
TOKEN_FILE = os.environ.get("CGCI_MEMORY_TOKEN_FILE")
TIMEOUT_S = 4


def _token() -> Optional[str]:
    if not TOKEN_FILE:
        return None
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def recall(query: str, limit: int = 5, deadline: float = TIMEOUT_S) -> Optional[Dict[str, Any]]:
    """Best-effort recall from the Engineering Memory bridge.

    Returns None on any failure — callers must treat EM as optional context
    (HISTORICAL_MEMORY) and never as current code truth.
    """
    if not BRIDGE_URL or not SESSION.get():
        return None
    tok = _token()
    headers = {"Content-Type": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    body = json.dumps({
        "directory": os.environ["CGCI_NATIVE_DIRECTORY"],
        "session_id": SESSION.get(),
        "query": query,
        "limit": limit,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{BRIDGE_URL}/recall", data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=deadline) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data
    except Exception:
        return None


def health() -> str:
    if not BRIDGE_URL:
        return "unavailable:owner_bank_not_bound"
    try:
        with urllib.request.urlopen(f"{BRIDGE_URL}/healthz", timeout=2) as resp:
            if resp.status == 200:
                return "ok"
            return f"http_{resp.status}"
    except Exception:
        return "unavailable"
