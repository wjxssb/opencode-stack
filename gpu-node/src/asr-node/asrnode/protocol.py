"""Wire format of PROTOCOL.md: framing, limits, error codes, validation, logging.

Standard library only; shared by the daemon, the fake daemon and the client.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import struct
import sys
import time
from typing import Any

PROTOCOL_MAJORS = (1,)
PROTOCOL_MINOR = 3

T_JSON = 0x4A  # 'J'
T_AUDIO = 0x41  # 'A'
HEADER = struct.Struct(">BI")

SAMPLE_RATE = 16000
BYTES_PER_MS = SAMPLE_RATE * 2 // 1000  # 32
FRAME_MS = 20
FRAME_BYTES = FRAME_MS * BYTES_PER_MS  # 640

LIMITS: dict[str, int] = {
    "max_json_bytes": 65536,
    "max_audio_frame_bytes": 65536,
    "max_session_ms": 300_000,
    "max_clip_ms": 300_000,
    "max_segment_ms": 30_000,
    "max_backlog_ms": 30_000,
    "idle_audio_timeout_ms": 10_000,
    "finalize_timeout_ms": 20_000,
    "max_sessions": 2,
    "max_vocabulary_terms": 100,
    "max_vocabulary_bytes": 2048,
}
HELLO_TIMEOUT_MS = 5_000
IDLE_CONNECTION_MS = 120_000
OUTBOX_MAX_BYTES = 1 << 20
OUTBOX_MAX_WAIT_MS = 10_000
LEASE_MAX_TTL_MS = 3_600_000
RELEASE_GRACE_MS = 3_000
ONESHOT_QUEUE = 8
MAX_PARTIALS_PER_S = 5

LANGUAGES = ("auto", "zh", "en")
TIERS = ("gpu", "cpu")
WORKER_STATES = ("UNLOADED", "LOADING", "READY", "BUSY", "RELEASING", "ERROR")
TIMESTAMP_BASES = ("vad_segment_bounds", "clip_bounds", "model_native", "forced_alignment")
END_REASONS = ("stopped", "cancelled", "max_length", "idle_timeout", "error", "shutdown")
FLAGS = ("NO_SPEECH", "SUPPRESSED_REPETITION", "FORCED_CUT", "FAILED", "TOKEN_BUDGET")

# code -> (retryable, fatal)
ERRORS: dict[str, tuple[bool, bool]] = {
    "HELLO_TIMEOUT": (True, True),
    "UNAUTHORIZED": (False, True),
    "FORBIDDEN": (False, False),
    "PROTOCOL_UNSUPPORTED": (False, True),
    "BAD_FRAME": (False, True),
    "FRAME_TOO_LARGE": (False, True),
    "BAD_MESSAGE": (False, False),
    "UNKNOWN_MESSAGE": (False, False),
    "NO_SESSION": (False, False),
    "SESSION_ALREADY_OPEN": (False, False),
    "UNSUPPORTED_FORMAT": (False, False),
    "UNSUPPORTED_LANGUAGE": (False, False),
    "VOCABULARY_TOO_LARGE": (False, False),
    "BAD_AUDIO_FRAME": (False, False),
    "CLIP_TOO_LONG": (False, False),
    "CLIP_INCOMPLETE": (False, False),
    "CANCELLED": (False, False),
    "SERVER_BUSY": (True, False),
    "BACKPRESSURE_OVERFLOW": (True, False),
    "ASR_ENGINE_UNAVAILABLE": (True, False),
    "GPU_EVICTED": (True, False),
    "ENGINE_FAILED": (True, False),
    "ENGINE_OOM": (True, False),
    "FINALIZE_TIMEOUT": (True, False),
    "SHUTTING_DOWN": (True, True),
    "INTERNAL": (True, False),
    "GPU_UUID_MISMATCH": (False, False),
    "LEASE_HELD": (True, False),
    "LEASE_UNKNOWN": (False, False),
    "LEASE_TOO_LONG": (False, False),
}

LOG_KEYS = frozenset(
    "ts event instance conn role client_name client_version session request segment "
    "tier model identity worker_state phase reason code lease holder gpu_uuid audio_ms "
    "decode_ms queue_ms load_ms release_ms backlog_ms dropped_ms duration_ms segments "
    "vram_mib pid exit_code temp_c power_w flags speech_ms".split()
)


def flags_word(flags: Any) -> str | None:
    """Flags as one word for the log ("NO_SPEECH.FORCED_CUT"); None for none. Only known flags are written."""
    known = [flag for flag in (flags or []) if flag in FLAGS]
    return ".".join(known) or None

ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LATIN = re.compile(r"[A-Za-z0-9]")


class ProtocolError(Exception):
    """An error that is reported to the peer with a stable code."""

    def __init__(self, code: str, message: str = "", **extra: Any):
        assert code in ERRORS, code
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.extra = extra


def error_message(code: str, message: str = "", **extra: Any) -> dict[str, Any]:
    retryable, fatal = ERRORS[code]
    out: dict[str, Any] = {
        "type": "error",
        "code": code,
        "message": message or code,
        "retryable": retryable,
        "fatal": fatal,
    }
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


# ---- framing -------------------------------------------------------------

def encode_json(obj: dict[str, Any]) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > LIMITS["max_json_bytes"]:
        raise ValueError("JSON frame too large")
    return HEADER.pack(T_JSON, len(body)) + body


def encode_audio(pcm: bytes) -> bytes:
    if len(pcm) > LIMITS["max_audio_frame_bytes"]:
        raise ValueError("audio frame too large")
    return HEADER.pack(T_AUDIO, len(pcm)) + pcm


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
    """Return (type, payload), or None at a clean end of stream."""
    try:
        head = await reader.readexactly(HEADER.size)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ProtocolError("BAD_FRAME", "truncated frame header") from None
    kind, length = HEADER.unpack(head)
    if kind == T_JSON:
        limit = LIMITS["max_json_bytes"]
    elif kind == T_AUDIO:
        limit = LIMITS["max_audio_frame_bytes"]
    else:
        raise ProtocolError("BAD_FRAME", "unknown frame type")
    if length > limit:
        raise ProtocolError("FRAME_TOO_LARGE", "frame above the limit")
    try:
        payload = await reader.readexactly(length) if length else b""
    except asyncio.IncompleteReadError:
        raise ProtocolError("BAD_FRAME", "truncated frame") from None
    return kind, payload


def parse_json(payload: bytes) -> dict[str, Any]:
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError("BAD_MESSAGE", "not valid UTF-8 JSON") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
        raise ProtocolError("BAD_MESSAGE", "not an object with a string type", field="type")
    return obj


# ---- hello ---------------------------------------------------------------

def negotiate(offered: Any) -> int:
    if not isinstance(offered, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in offered):
        raise ProtocolError("BAD_MESSAGE", "protocol must be a list of integers", field="protocol")
    common = [v for v in offered if v in PROTOCOL_MAJORS]
    if not common:
        raise ProtocolError("PROTOCOL_UNSUPPORTED", "no common major version", supported=list(PROTOCOL_MAJORS))
    return max(common)


def token_matches(given: Any, expected: str | None) -> bool:
    if not isinstance(given, str) or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def new_token() -> str:
    return secrets.token_urlsafe(32)


def write_token_file(path: str) -> str:
    """Create a 0600 token file (refusing to overwrite) and return the token."""
    token = new_token()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(token + "\n")
    return token


def read_token_file(path: str) -> str:
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f"token file {path} must not be readable by group or others (mode {mode:o})")
    with open(path, "r", encoding="utf-8") as handle:
        token = handle.read().strip()
    if len(token) < 32:
        raise ValueError(f"token in {path} is shorter than 32 characters")
    return token


def clean_client(obj: Any) -> tuple[str | None, str | None]:
    if not isinstance(obj, dict):
        return None, None
    name, version = obj.get("name"), obj.get("version")
    name = name if isinstance(name, str) and ID_RE.match(name) else None
    version = version if isinstance(version, str) and ID_RE.match(version) else None
    return name, version


# ---- request validation --------------------------------------------------

def _id(msg: dict[str, Any], field: str, prefix: str) -> str:
    value = msg.get(field)
    if value is None:
        return prefix + secrets.token_hex(4)
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ProtocolError("BAD_MESSAGE", f"{field} must match [A-Za-z0-9._-]{{1,64}}", field=field)
    return value


def _language(msg: dict[str, Any]) -> str:
    language = msg.get("language", "auto")
    if not isinstance(language, str):
        raise ProtocolError("BAD_MESSAGE", "language must be a string", field="language")
    if language not in LANGUAGES:
        raise ProtocolError("UNSUPPORTED_LANGUAGE", "language hint not offered", supported=list(LANGUAGES))
    return language


def _vocabulary(msg: dict[str, Any], limits: dict[str, int]) -> list[str]:
    vocabulary = msg.get("vocabulary", [])
    if not isinstance(vocabulary, list) or not all(isinstance(t, str) for t in vocabulary):
        raise ProtocolError("BAD_MESSAGE", "vocabulary must be a list of strings", field="vocabulary")
    terms = [t.strip() for t in vocabulary if t.strip()]
    if len(terms) > limits["max_vocabulary_terms"] or sum(len(t.encode("utf-8")) for t in terms) > limits["max_vocabulary_bytes"]:
        raise ProtocolError("VOCABULARY_TOO_LARGE", "vocabulary above the limits")
    return terms


def _audio(msg: dict[str, Any]) -> dict[str, Any]:
    audio = msg.get("audio", {})
    if not isinstance(audio, dict):
        raise ProtocolError("BAD_MESSAGE", "audio must be an object", field="audio")
    if (audio.get("format", "pcm_s16le"), audio.get("sample_rate", SAMPLE_RATE), audio.get("channels", 1)) != ("pcm_s16le", SAMPLE_RATE, 1):
        raise ProtocolError("UNSUPPORTED_FORMAT", "only pcm_s16le, 16000 Hz, 1 channel")
    return audio


def _tier(msg: dict[str, Any], default: str) -> str:
    tier = msg.get("tier", default)
    if tier not in ("auto", "gpu", "cpu"):
        raise ProtocolError("BAD_MESSAGE", "tier must be auto, gpu or cpu", field="tier")
    return tier


def _flag(msg: dict[str, Any], field: str, default: bool) -> bool:
    value = msg.get(field, default)
    if not isinstance(value, bool):
        raise ProtocolError("BAD_MESSAGE", f"{field} must be a boolean", field=field)
    return value


def validate_start(msg: dict[str, Any], limits: dict[str, int] = LIMITS) -> dict[str, Any]:
    _audio(msg)
    return {
        "session": _id(msg, "session", "s-"),
        "language": _language(msg),
        "vocabulary": _vocabulary(msg, limits),
        "partials": _flag(msg, "partials", True),
        "tier": _tier(msg, "auto"),
    }


def validate_transcribe(msg: dict[str, Any], limits: dict[str, int] = LIMITS) -> dict[str, Any]:
    audio = _audio(msg)
    size = audio.get("bytes")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size % 2:
        raise ProtocolError("BAD_MESSAGE", "audio.bytes must be an even non-negative integer", field="audio.bytes")
    segmentation = msg.get("segmentation", "vad")
    if segmentation not in ("vad", "none"):
        raise ProtocolError("BAD_MESSAGE", "segmentation must be vad or none", field="segmentation")
    if size > limits["max_clip_ms"] * BYTES_PER_MS:
        raise ProtocolError("CLIP_TOO_LONG", "clip above max_clip_ms")
    if segmentation == "none" and size > limits["max_segment_ms"] * BYTES_PER_MS:
        raise ProtocolError("CLIP_TOO_LONG", "unsegmented clip above max_segment_ms")
    return {
        "request": _id(msg, "request", "r-"),
        "language": _language(msg),
        "vocabulary": _vocabulary(msg, limits),
        "tier": _tier(msg, "gpu"),
        "allow_fallback": _flag(msg, "allow_fallback", False),
        "segmentation": segmentation,
        "bytes": size,
    }


def validate_lease_acquire(msg: dict[str, Any]) -> dict[str, Any]:
    gpu_uuid, holder, ttl = msg.get("gpu_uuid"), msg.get("holder"), msg.get("ttl_ms")
    if not isinstance(gpu_uuid, str) or not ID_RE.match(gpu_uuid):
        raise ProtocolError("BAD_MESSAGE", "gpu_uuid required", field="gpu_uuid")
    if not isinstance(holder, str) or not ID_RE.match(holder):
        raise ProtocolError("BAD_MESSAGE", "holder must match [A-Za-z0-9._-]{1,64}", field="holder")
    return {"gpu_uuid": gpu_uuid, "holder": holder, "ttl_ms": validate_ttl(ttl)}


def validate_ttl(ttl: Any) -> int:
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
        raise ProtocolError("BAD_MESSAGE", "ttl_ms must be a positive integer", field="ttl_ms")
    if ttl > LEASE_MAX_TTL_MS:
        raise ProtocolError("LEASE_TOO_LONG", "ttl_ms above the maximum", max_ttl_ms=LEASE_MAX_TTL_MS)
    return ttl


# ---- text ----------------------------------------------------------------

def joint(previous_text: str, text: str) -> str:
    """Return `text` with a leading space when the joint needs one (PROTOCOL 5.5)."""
    if previous_text and text and _LATIN.match(previous_text[-1]) and _LATIN.match(text[0]):
        return " " + text
    return text


# ---- outbound queue with coalescing (PROTOCOL 9) ---------------------------

class Outbox:
    """Per-connection outbound queue. Partials and periodic states are replaced by
    newer ones while they wait; everything else is delivered in order."""

    def __init__(self, writer: asyncio.StreamWriter, max_bytes: int = OUTBOX_MAX_BYTES, max_wait_ms: int = OUTBOX_MAX_WAIT_MS):
        self._writer = writer
        self._items: list[list[Any]] = []  # [key, frame bytes, enqueue time]
        self._bytes = 0
        self._max_bytes = max_bytes
        self._max_wait = max_wait_ms / 1000
        self._wake = asyncio.Event()
        self._closed = False
        self.overflowed = False
        self._task = asyncio.get_running_loop().create_task(self._run())

    def send(self, msg: dict[str, Any], key: str | None = None) -> None:
        if self._closed:
            return
        frame = encode_json(msg)
        if key is not None:
            for item in self._items:
                if item[0] == key:
                    self._bytes += len(frame) - len(item[1])
                    item[1] = frame
                    self._wake.set()
                    return
        self._items.append([key, frame, time.monotonic()])
        self._bytes += len(frame)
        if self._bytes > self._max_bytes:
            self.overflowed = True
            self._abort()
            return
        self._wake.set()

    async def _run(self) -> None:
        try:
            while True:
                while not self._items:
                    if self._closed:
                        return
                    self._wake.clear()
                    await self._wake.wait()
                _key, frame, queued = self._items.pop(0)
                self._bytes -= len(frame)
                self._writer.write(frame)
                remaining = self._max_wait - (time.monotonic() - queued)
                try:
                    await asyncio.wait_for(self._writer.drain(), timeout=max(remaining, 0.05))
                except asyncio.TimeoutError:
                    self.overflowed = True
                    self._abort()
                    return
        except (ConnectionError, asyncio.CancelledError):
            return

    def _abort(self) -> None:
        self._closed = True
        self._items.clear()
        self._wake.set()
        transport = self._writer.transport
        if transport is not None:
            transport.abort()

    async def close(self, flush_timeout: float = 2.0) -> None:
        """Deliver what is queued, then close the connection."""
        self._closed = True
        self._wake.set()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=flush_timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            self._task.cancel()
        try:
            self._writer.close()
            await asyncio.wait_for(self._writer.wait_closed(), timeout=1.0)
        except Exception:
            pass


# ---- logging (PROTOCOL 11) -------------------------------------------------

class EventLog:
    """One JSON object per line; only keys in LOG_KEYS, only scalars."""

    def __init__(self, stream: Any = None, instance: str | None = None):
        self._stream = stream if stream is not None else sys.stderr
        self._instance = instance

    def __call__(self, event: str, **fields: Any) -> None:
        record: dict[str, Any] = {"ts": round(time.time(), 3), "event": event}
        if self._instance:
            record["instance"] = self._instance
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


# ---- identity digest (PROTOCOL 4.1) ----------------------------------------

def identity_digest(record: dict[str, Any]) -> str:
    import hashlib

    body = {k: v for k, v in record.items() if k not in ("type", "digest", "loaded_at")}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
