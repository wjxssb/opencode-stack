"""Wire format of PROTOCOL.md: framing, limits, error codes, tokens, logging. Standard library only.

Frames: 1 byte type + 4 bytes big-endian length + payload. 'J' = UTF-8 JSON object with a string "type"; 'B' = binary
payload (a document upload), announced by the JSON frame before it. Framing, the token check and the log allow-list follow
asrnode/protocol.py (speech daemon, commit 1e20642), so both daemons behave alike on the wire.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import struct
import sys
import time
from typing import Any

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 3
T_JSON, T_BINARY = 0x4A, 0x42
HEADER = struct.Struct(">BI")

LIMITS = {
    "max_json_bytes": 8 << 20,          # a batch of 256 passages of 2,000 characters fits with room
    "max_binary_bytes": 200 << 20,      # one document upload
    "max_texts": 512,                   # per embed call
    "max_rerank_texts": 128,            # per rerank call
    "max_text_chars": 16000,
    "max_query_chars": 4000,
    "max_parse_queue": 64,
    "max_pages": 2000,
    "max_connections": 32,
    "max_binary_uploads": 2,
}
HELLO_TIMEOUT_S = 5.0
IDLE_CONNECTION_S = 300.0
ID_RE = re.compile(r"^[A-Za-z0-9_.:@+\-/]{1,128}$")

# code -> (retryable, fatal)
ERRORS = {
    "HELLO_TIMEOUT": (True, True),
    "UNAUTHORIZED": (False, True),
    "FORBIDDEN": (False, False),
    "PROTOCOL_UNSUPPORTED": (False, True),
    "BAD_FRAME": (False, True),
    "FRAME_TOO_LARGE": (False, True),
    "BAD_MESSAGE": (False, False),
    "UNKNOWN_MESSAGE": (False, False),
    "TOO_MANY_TEXTS": (False, False),
    "TEXT_TOO_LONG": (False, False),
    "MODEL_MISMATCH": (False, False),     # the caller's index was built with another model: never answered with a different one
    "MODEL_LOADING": (True, False),
    "GPU_HOT": (True, False),             # the thermal guard holds the card; retry_after_ms
    "GPU_LOST": (True, False),            # the driver does not answer; nothing is reloaded until it does
    "GPU_BUSY": (True, False),            # memory held by someone else (the user's training, a lease); retry_after_ms
    "GPU_OOM": (True, False),             # the card ran out of memory mid-call (the worker is restarted); retry later
    "WORKER_ERROR": (True, False),        # the model worker failed and is being restarted
    "LEASED": (True, False),              # the card is lent out under the speech daemon's lease
    "DEADLINE": (True, False),
    "QUEUE_FULL": (True, False),
    "NO_JOB": (False, False),
    "UNSUPPORTED_FORMAT": (False, False),
    "UNSUPPORTED_OPERATION": (False, False),
    "UPSTREAM_UNAVAILABLE": (True, False),
    "INDEX_NOT_READY": (True, False),
    "PARSE_FAILED": (False, False),
    "RESULT_TOO_LARGE": (False, False),
    "CHECKSUM_MISMATCH": (False, False),
    "IDEMPOTENCY_CONFLICT": (False, False),
    "INTERNAL": (True, False),
}
TIER_STATES = ("UNLOADED", "LOADING", "READY", "BUSY", "ERROR", "GPU_HOT", "GPU_LOST", "GPU_BUSY", "LEASED")
LOG_KEYS = {"event", "reason", "code", "op", "n", "pairs", "ms", "queue_ms", "load_ms", "tier", "model", "state", "temp_c",
            "core_c", "memory_c", "power_w", "used_mib", "free_mib", "need_mib", "job", "pages", "bytes", "client", "lease",
            "holder", "retry_after_ms", "kind", "task", "error", "conn", "seconds", "foreign_mib"}


class ProtocolError(Exception):
    def __init__(self, code, message="", **extra):
        assert code in ERRORS, code
        super().__init__(message or code)
        self.code, self.message, self.extra = code, message or code, extra


def error_message(code, message="", **extra):
    retryable, fatal = ERRORS[code]
    out = {"type": "error", "code": code, "message": message or code, "retryable": retryable, "fatal": fatal}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def encode_json(obj):
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > LIMITS["max_json_bytes"]:
        raise ValueError("JSON frame too large")
    return HEADER.pack(T_JSON, len(body)) + body


def encode_binary(data):
    if len(data) > LIMITS["max_binary_bytes"]:
        raise ValueError("binary frame too large")
    return HEADER.pack(T_BINARY, len(data)) + data


async def read_frame(reader):
    try:
        head = await reader.readexactly(HEADER.size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ProtocolError("BAD_FRAME", "truncated frame header") from None
    kind, length = HEADER.unpack(head)
    limit = {T_JSON: LIMITS["max_json_bytes"], T_BINARY: LIMITS["max_binary_bytes"]}.get(kind)
    if limit is None:
        raise ProtocolError("BAD_FRAME", "unknown frame type")
    if length > limit:
        raise ProtocolError("FRAME_TOO_LARGE", "frame above the limit")
    try:
        payload = await reader.readexactly(length) if length else b""
    except asyncio.IncompleteReadError:
        raise ProtocolError("BAD_FRAME", "truncated frame") from None
    return kind, payload


def parse_json(payload):
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError("BAD_MESSAGE", "not valid UTF-8 JSON") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
        raise ProtocolError("BAD_MESSAGE", "not an object with a string type")
    return obj


def token_matches(given, expected):
    if not isinstance(given, str) or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def write_token_file(path):
    """Create a 0600 token file (refusing to overwrite). The token is never printed."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(secrets.token_urlsafe(32) + "\n")


def read_token_file(path):
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f"token file {path} must not be readable by group or others (mode {mode:o})")
    with open(path, "r", encoding="utf-8") as handle:
        token = handle.read().strip()
    if len(token) < 32:
        raise ValueError(f"token in {path} is shorter than 32 characters")
    return token


def pack_vectors(matrix):
    """float32 matrix -> {"dim", "n", "f16": base64 of little-endian float16 rows}. Halves the bytes; cosine error < 1e-3."""
    import numpy as np
    m = np.asarray(matrix, dtype="<f2")
    return {"n": int(m.shape[0]), "dim": int(m.shape[1]) if m.ndim == 2 else 0, "f16": base64.b64encode(m.tobytes()).decode()}


def unpack_vectors(obj):
    import numpy as np
    raw = base64.b64decode(obj["f16"])
    return np.frombuffer(raw, dtype="<f2").reshape(obj["n"], obj["dim"]).astype(np.float32)


def validate_texts(msg, field="texts", limit_key="max_texts"):
    texts = msg.get(field)
    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
        raise ProtocolError("BAD_MESSAGE", f"{field} must be a list of strings")
    if len(texts) > LIMITS[limit_key]:
        raise ProtocolError("TOO_MANY_TEXTS", f"at most {LIMITS[limit_key]} texts", limit=LIMITS[limit_key])
    if any(len(t) > LIMITS["max_text_chars"] for t in texts):
        raise ProtocolError("TEXT_TOO_LONG", f"each text at most {LIMITS['max_text_chars']} characters")
    return texts


class EventLog:
    """One JSON object per line; only keys in LOG_KEYS and only numbers or ids, so no text, query, path or token reaches a log."""

    def __init__(self, stream=None):
        self._stream = stream if stream is not None else sys.stderr

    def __call__(self, event, **fields):
        record = {"ts": round(time.time(), 3), "event": event}
        for key, value in fields.items():
            if value is None:
                continue
            if key not in LOG_KEYS:
                raise KeyError(f"log key not allowed: {key}")
            if not isinstance(value, (int, float, bool)) and not (isinstance(value, str) and ID_RE.match(value)):
                raise ValueError(f"log value for {key} must be a number or an id")
            record[key] = value
        self._stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._stream.flush()

def arm_parent_guard():
    """Linux children cannot outlive the daemon that owns their GPU/input data."""
    expected=os.environ.get('RAGNODE_PARENT_PID')
    if expected is None:
        return
    import ctypes,signal
    if sys.platform!='linux' or not expected.isdecimal():
        raise RuntimeError('PARENT_GUARD_UNAVAILABLE')
    if ctypes.CDLL(None,use_errno=True).prctl(1,signal.SIGKILL)!=0:
        raise RuntimeError('PARENT_GUARD_UNAVAILABLE')
    if os.getppid()!=int(expected):
        raise SystemExit('PARENT_OWNER_GONE')
