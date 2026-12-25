"""Dependency-free MCP stdio server shared by every capability (first-party and agent-created).

One JSON-RPC message per line on stdin/stdout. Tool calls run on worker threads so a long call (a render) can report
progress while status/cancel calls are answered. Each call gets a CallContext carrying the host's `_meta`
(session id, traceparent, idempotency key), a cancel event and a progress function.

A tool handler returns a Result (or a dict, taken as structured content). Raising ToolError returns isError with a
stable code; any other exception is reported as INTERNAL with the exception text, never as success.
"""
from __future__ import annotations

import base64
import atexit
import json
import os
import signal
import subprocess
import sys
import hashlib
import threading
import time
import traceback
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from capkit.say import listed
from capkit.vault import Log, clean, scrub

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


# Who must act before the same call can succeed. "caller": the arguments (an unchanged retry fails the same way);
# "state": something outside the call, such as a person, the app or a running job; "capability": the capability itself
# failed. Only "capability" feeds the plugin's circuit breaker (2026-11-12: refusals of bad arguments, worded by codes
# the breaker's fixed list did not know, counted towards a rollback). A raiser that knows better passes fault=.
CALLER_CODES = frozenset("""INVALID_ARGUMENT ARG_MISSING UNKNOWN_TOOL FILE_NOT_FOUND EXT SIZE_INVALID RANGE_INVALID TIME_INVALID
    SUBTITLE_TIME POINTS_INVALID COLOR_INVALID ID_INVALID NO_CLIP_AT NOT_TEXT NOT_KDENLIVE NOTHING_TO_DO NO_STREAMS NO_SOURCE
    NO_MASK NO_AUDIO NO_VIDEO LAYER_REQUIRED PARENT_NOT_GROUP RECOLOR_KIND BATCH_OP FONT_NOT_FOUND PROJECT_INVALID DRAFT_EXISTS
    JOB_UNKNOWN CHECKPOINT_UNKNOWN NO_REVISION VERSION_UNKNOWN VERSION_AMBIGUOUS CAPABILITY_UNKNOWN KIND_INVALID SPLIT_EDGE
    OVERLAP RENDER_REFUSED""".split())
CALLER_PREFIXES = ("PARAM_", "PATH_", "DOC_", "LAYER_", "TRACK_", "CLIP_", "EFFECT_", "COMPOSITION_", "FILTER_")
STATE_CODES = frozenset("""HUMAN_IN_CONTROL GUI_UNSAVED NOT_GUI HUMAN_EDITS_KEPT APP_NOT_RUNNING APP_UNSTABLE CANCELLED
    SESSION_INVALID REOPEN_MISMATCH CHECKPOINT_MISMATCH RUNTIME_CHANGED PACKAGE_CHANGED APPROVAL_REQUIRED""".split())
FAULTS = ("caller", "state", "capability")
RETRY = {"caller": ("no", "Retrying unchanged fails the same way."),
         "state": ("after_change", "Retrying helps once that changes."),
         "capability": ("maybe", "A retry may fail again.")}


def fault_of(code: str) -> str:
    if code in CALLER_CODES or code.startswith(CALLER_PREFIXES):
        return "caller"
    return "state" if code in STATE_CODES else "capability"


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, next_action: str | None = None, fault: str | None = None, **extra: Any):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.fault = fault if fault in FAULTS else fault_of(code)
        self.extra = extra


def refusal(code: str, message: str, *, next_action: str | None = None, fault: str | None = None, extra: dict | None = None):
    """(text, structured) of a refused call: the text starts with the stable code and its last line ends with whether
    a retry helps (still at most two lines: a terminal row shows them); the structure carries the same for code
    (error.fault, error.retry)."""
    fault = fault if fault in FAULTS else fault_of(code)
    retry, sentence = RETRY[fault]
    s = {"ok": False, "error": {"code": code, "message": message, "fault": fault, "retry": retry}, **(extra or {})}
    if next_action:
        s["next_action"] = next_action
    text = (f"{code}: {message}" + (f"\nNext: {next_action}" if next_action else "")).rstrip()
    return text + (" " if text.endswith((".", "!", "?")) else ". ") + sentence, s


@dataclass
class Result:
    text: str
    structured: dict = field(default_factory=dict)
    images: list = field(default_factory=list)  # [(mime, bytes)]
    is_error: bool = False
    # result _meta, e.g. {"why": {"intent": ..., "source": ...}}; {"ai.opencode/panel": {"url": "http://127.0.0.1:…"}} (or
    # "path") puts a page or a file of the tool beside the conversation, once, and leaves it closed if the user closed it
    meta: dict = field(default_factory=dict)


TEXT_MAX = 12000


def result_text(tool: str, out: dict) -> str:
    """The JSON the model reads. When it is longer than TEXT_MAX the full result goes to a file and the text says so
    (2026-11-08: a 152-layer list was cut at 4000 characters without a word; the model went around the capability to
    read the file with its own GIMP script). Cleaned first: the file, and a cut through the middle, are ways out too."""
    out = clean(out)
    text = json.dumps(out, ensure_ascii=False)
    if len(text) <= TEXT_MAX:
        return text
    state = os.environ.get("OPENCODE_CAP_STATE")
    note = f"\n[TRUNCATED: {TEXT_MAX} of {len(text)} characters shown"
    if state:
        d = Path(state) / "results"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{tool}-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}.json"
        f.write_text(json.dumps(out, ensure_ascii=False, indent=1))
        note += f"; the full result is in {f} (read it, or narrow the call)"
    return text[:TEXT_MAX] + note + "]"


# What one result may show the model inline. Images stay in the conversation, and the model server rejects a request
# whose images exceed its vision budget, so an oversized result breaks every later turn of the session
# (2026-11-08: three 1920x1080 frames plus a large contact sheet; "vision raw patches exceed processor budget" on
# every request afterwards). Full-resolution files stay on disk; the text names them.
INLINE_MAX_SIDE = 1024
INLINE_MAX_PIXELS = 2_400_000
INLINE_MAX_IMAGES = 6


def inline_budget(images: list) -> tuple[list, list]:
    out, notes, total = [], [], 0
    for i, (mime, data) in enumerate(images):
        if len(out) >= INLINE_MAX_IMAGES:
            notes.append(f"[{len(images) - i} more image(s) not shown inline; open the saved files]")
            break
        try:
            import io
            from PIL import Image
            im = Image.open(io.BytesIO(data))
            w, h = im.size
            k = min(1.0, INLINE_MAX_SIDE / max(w, h), ((INLINE_MAX_PIXELS - total) / (w * h)) ** 0.5 if total < INLINE_MAX_PIXELS else 0)
            if k <= 0.15:
                notes.append(f"[{len(images) - i} more image(s) not shown inline (budget); open the saved files]")
                break
            if k < 1.0:
                im = im.convert("RGB") if im.mode not in ("RGB", "RGBA", "L") else im
                im = im.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, "PNG")                              # optimize=True took 0.8 s for a painting, for 5 % (2026-12-24)
                data, mime = buf.getvalue(), "image/png"
                notes.append(f"[image {i + 1} shown at {im.size[0]}x{im.size[1]} (saved file is {w}x{h})]")
                w, h = im.size
            total += w * h
        except Exception:  # noqa: BLE001 - no PIL or an unreadable image: send at most a few, unmeasured
            if i >= 2:
                notes.append(f"[{len(images) - i} more image(s) not shown inline]")
                break
        out.append((mime, data))
    return out, notes


@dataclass
class CallContext:
    tool: str
    request_id: Any
    meta: dict
    cancelled: threading.Event
    _progress: Callable[[float, float | None, str | None], None]

    @property
    def session_id(self) -> str | None:
        return self.meta.get("ai.opencode/sessionID") or self.meta.get("sessionID")

    @property
    def traceparent(self) -> str | None:
        return self.meta.get("traceparent")

    @property
    def idempotency_key(self) -> str | None:
        return self.meta.get("ai.opencode/idempotencyKey")

    @property
    def call(self) -> dict:
        """The host's call context (OpenCode `_meta["ai.opencode/context"]`, Core call-context.ts): traceID, spanID,
        parentSpanID, sessionID, rootSessionID, messageID, toolCallID, stepID, tool, capability, agent, causedBy.
        An older host sends only `traceparent` and the session id; what it does not send is absent, never guessed."""
        c = self.meta.get("ai.opencode/context")
        return dict(c) if isinstance(c, dict) else {}

    def trace_ids(self, **extra) -> dict:
        """The ids a ledger, job or checkpoint records so its rows join the host's trace: the W3C trace, the caller's
        span (this call's span, so it is the parent of anything the capability starts), the tool call, the run's
        root session and this capability. `extra` adds the capability's own ids, e.g. job_id."""
        tp = self.traceparent or ""
        parts = tp.split("-")
        ok = len(parts) == 4 and len(parts[1]) == 32 and len(parts[2]) == 16
        c = self.call
        ids = {"trace_id": parts[1] if ok else None, "parent_span_id": parts[2] if ok else None}
        for key, src in (("tool_call_id", "toolCallID"), ("root_session_id", "rootSessionID"), ("caller_parent_span_id", "parentSpanID")):
            if isinstance(c.get(src), str) and c[src]:
                ids[key] = c[src]
        cap = c.get("capability") or os.environ.get("OPENCODE_CAP_ID")
        if cap:
            ids["capability_id"] = cap
        ids.update({k: v for k, v in extra.items() if v is not None})
        return ids

    def child_traceparent(self, name: str) -> str | None:
        """A W3C traceparent for work this call hands on (a worker job, an HTTP call): same trace, a span derived
        from this call's span and `name`, so a retry of the same work gets the same span and never a new trace."""
        ids = self.trace_ids()
        if not ids["trace_id"]:
            return None
        span = hashlib.sha256(f"{ids['parent_span_id']}\0{name}".encode()).hexdigest()[:16]
        return f"00-{ids['trace_id']}-{span}-01"

    def environment(self) -> dict:
        """The host's context for a subprocess this call starts (same names Core puts in a shell's environment)."""
        ids, env = self.trace_ids(), {}
        if self.traceparent:
            env["TRACEPARENT"] = self.traceparent
        for key, name in (("trace_id", "OPENCODE_TRACE_ID"), ("parent_span_id", "OPENCODE_SPAN_ID"), ("tool_call_id", "OPENCODE_TOOL_CALL_ID"),
                          ("root_session_id", "OPENCODE_ROOT_SESSION_ID")):
            if ids.get(key):
                env[name] = ids[key]
        if self.session_id:
            env["OPENCODE_SESSION_ID"] = self.session_id
        if self.call:
            env["OPENCODE_CALL_CONTEXT"] = json.dumps(self.call, separators=(",", ":"))
        return env

    def progress(self, done: float, total: float | None = None, message: str | None = None) -> None:
        self._progress(done, total, message)

    def check_cancel(self) -> None:
        if self.cancelled.is_set():
            raise ToolError("CANCELLED", "The host cancelled this call.")


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    handler: Callable[[dict, CallContext], Any]
    read_only: bool = False
    destructive: bool = False


class Server:
    def __init__(self, name: str, version: str, *, instructions: str | None = None, workers: int = 4):
        self.name, self.version, self.instructions = name, version, instructions
        self.tools: dict[str, Tool] = {}
        self._out = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"{name}-call")
        self._inflight: dict[Any, threading.Event] = {}
        self._on_close: list[Callable[[], None]] = []

    def tool(self, name: str, description: str, schema: dict, *, read_only=False, destructive=False):
        def wrap(fn):
            if name in self.tools:
                raise ValueError(f"duplicate tool {name}")
            self.tools[name] = Tool(name, description, schema, fn, read_only, destructive)
            return fn
        return wrap

    def on_close(self, fn: Callable[[], None]) -> None:
        self._on_close.append(fn)

    # --- transport -------------------------------------------------------------------------------------------------
    def _claim_stdio(self) -> None:
        """stdin/stdout are the protocol. Move them to private descriptors and point fds 0 and 1 at /dev/null and
        stderr, so no child process (melt, ffmpeg, GIMP, a generated capability's helpers) can read requests meant for
        this server or write into the replies (2026-11-08: melt read the protocol stream and a preview render hung)."""
        if getattr(self, "_proto_in", None) is not None:
            return
        self._proto_in = os.fdopen(os.dup(0), "r", encoding="utf-8", errors="replace", buffering=1)
        self._proto_out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        os.dup2(2, 1)
        sys.stdin = open(os.devnull)
        sys.stdout = sys.stderr = Log(sys.stderr)
        atexit.register(sys.stderr.close)  # what it still held back

    def _send(self, msg: dict) -> None:
        # The one way out to the host: nothing kept for the person passes it, in whatever field (2026-12-14 review: `_meta`, progress and
        # tracebacks each went past a cleaning of results). The ids are the host's own.
        msg = {k: clean(v) if k in ("result", "error") else v for k, v in msg.items()}
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self._out:
            self._proto_out.write(data + "\n")
            self._proto_out.flush()

    def _reply(self, rid, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result
        self._send(msg)

    def _tool_list(self) -> list:
        out = []
        for t in self.tools.values():
            entry = {"name": t.name, "description": t.description, "inputSchema": t.input_schema}
            ann = {}
            if t.read_only:
                ann["readOnlyHint"] = True
            if t.destructive:
                ann["destructiveHint"] = True
            if ann:
                entry["annotations"] = ann
            out.append(entry)
        return out

    @staticmethod
    def _render(res: Result, meta: dict | None = None) -> dict:
        # A host that states the calling model's image limits (OpenCode's ai.opencode/vision) fits every image to them
        # itself, keeps the lossless original, records what was sent and bounds the request's pixels. Shrinking here first
        # made the host archive the shrunk copy as "the original", lost the source pixels, and broke the hashes a tool
        # recorded for what it showed (2026-12-09 vision audit). For such a host the images pass unchanged; the fixed
        # inline budget remains for hosts that say nothing.
        if isinstance(meta, dict) and isinstance(meta.get("ai.opencode/vision"), dict):
            images, notes = list(res.images), []
        else:
            images, notes = inline_budget(res.images)
        content = [{"type": "text", "text": res.text + (("\n" + " ".join(notes)) if notes else "")}]
        for mime, data in images:
            content.append({"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode()})
        out = {"content": content, "isError": bool(res.is_error)}
        if res.meta:
            out["_meta"] = json.loads(json.dumps(res.meta, default=str))
        if res.structured:
            out["structuredContent"] = json.loads(json.dumps(res.structured, default=str, allow_nan=False))
        return out

    def _call(self, rid, params: dict) -> None:
        name = params.get("name")
        args = params.get("arguments") or {}
        meta = params.get("_meta") or {}
        cancel = threading.Event()
        self._inflight[rid] = cancel
        token = meta.get("progressToken")

        def progress(done, total=None, message=None):
            if token is None:
                return
            p = {"progressToken": token, "progress": done}
            if total is not None:
                p["total"] = total
            if message:
                p["message"] = scrub(message)[:500]
            self._send({"jsonrpc": "2.0", "method": "notifications/progress", "params": p})

        ctx = CallContext(name, rid, meta, cancel, progress)
        try:
            tool = self.tools.get(name)
            if tool is None:
                raise ToolError("UNKNOWN_TOOL", f"{name} is not a tool of {self.name}")
            if not isinstance(args, dict):
                raise ToolError("INVALID_ARGUMENT", "arguments must be an object")
            validate(tool.input_schema, args)
            if isinstance(args.get("context"), str):
                args["context"] = {"why": args["context"]}
            out = tool.handler(args, ctx)
            if isinstance(out, dict):
                out = Result(text=result_text(name, out), structured=out)
            self._reply(rid, self._render(out, meta))
        except ToolError as e:
            text, s = refusal(e.code, e.message, next_action=e.next_action, fault=e.fault, extra=e.extra)
            self._reply(rid, self._render(Result(text, s, is_error=True)))
        except KeyError as e:
            # a declared argument the caller did not send: their mistake, not a defect of the capability (a key used as
            # a lookup into the capability's own data, e.g. table[args["x"]], is a defect and stays INTERNAL)
            k = e.args[0] if e.args else None
            declared = ((tool.input_schema or {}).get("properties") or {}) if tool else {}
            if isinstance(k, str) and isinstance(args, dict) and k not in args and k in declared:
                text, s = refusal("INVALID_ARGUMENT", f"missing argument {k!r}", fault="caller")
                self._reply(rid, self._render(Result(text, s, is_error=True)))
            else:
                tb = traceback.format_exc(limit=6)
                sys.stderr.write(tb)
                text, s = refusal("INTERNAL", scrub(f"KeyError: {e}")[:800], fault="capability")
                self._reply(rid, self._render(Result(text, s, is_error=True)))
        except Exception as e:  # noqa: BLE001 - reported, never swallowed
            tb = traceback.format_exc(limit=6)
            sys.stderr.write(tb)
            text, s = refusal("INTERNAL", scrub(f"{type(e).__name__}: {e}")[:800], fault="capability")
            self._reply(rid, self._render(Result(text, s, is_error=True)))
        finally:
            self._inflight.pop(rid, None)

    def serve(self) -> None:
        self._claim_stdio()
        try:
            for line in self._proto_in:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                    continue
                method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
                if method == "initialize":
                    want = params.get("protocolVersion")
                    self._reply(rid, {
                        "protocolVersion": want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[1],
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": self.name, "version": self.version},
                        **({"instructions": self.instructions} if self.instructions else {}),
                    })
                elif method == "tools/list":
                    self._reply(rid, {"tools": self._tool_list()})
                elif method == "tools/call":
                    self._pool.submit(self._call, rid, params)
                elif method == "ping":
                    self._reply(rid, {})
                elif method == "notifications/cancelled":
                    ev = self._inflight.get(params.get("requestId"))
                    if ev:
                        ev.set()
                elif method and method.startswith("notifications/"):
                    pass
                elif rid is not None:
                    self._reply(rid, error={"code": -32601, "message": f"method not found: {method}"})
        finally:
            for ev in list(self._inflight.values()):
                ev.set()
            for fn in reversed(self._on_close):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            self._pool.shutdown(wait=False, cancel_futures=True)
            # The host is gone. Cancelled calls stop their children (run_child); if a worker thread still does not
            # finish, do not linger as an orphan holding a render or an editor (2026-11-08: 20-minute orphans).
            deadline = time.time() + 5
            while time.time() < deadline and any(t.is_alive() for t in threading.enumerate() if t.name.startswith(f"{self.name}-call")):
                time.sleep(0.1)
            sys.stderr.flush()
            os._exit(0)


# --- a small JSON-schema subset validator (types, required, enum, bounds, additionalProperties, items) ---------------
# Why a step was made, kept with its revision. Said as one sentence it is the reason: a canvas was refused for that (2026-12-24).
CONTEXT = {"type": ["object", "string"], "additionalProperties": False, "description": "why, and where this step belongs (goal, task, step ids)",
           "properties": {k: {"type": "string", "maxLength": n} for k, n in (("goal_id", 120), ("task_id", 120), ("step_id", 120), ("why", 4000))}}
_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _type_ok(t: str, v: Any) -> bool:
    if t == "integer":
        return type(v) is int
    if t == "number":
        return type(v) in (int, float) and v == v and v not in (float("inf"), float("-inf"))
    return isinstance(v, _TYPES[t]) and not (t != "boolean" and type(v) is bool)


def validate(schema: dict, value: Any, path: str = "$") -> None:
    types = schema.get("type")
    if types is not None:
        ts = types if isinstance(types, list) else [types]
        if not any(_type_ok(t, value) for t in ts):
            raise ToolError("INVALID_ARGUMENT", f"{path} must be {'/'.join(ts)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError("INVALID_ARGUMENT", f"{path} must be one of: {listed(schema['enum'])}", allowed=schema["enum"])
    if isinstance(value, str):
        if len(value) > schema.get("maxLength", 1 << 20) or len(value) < schema.get("minLength", 0):
            raise ToolError("INVALID_ARGUMENT", f"{path} length out of range")
    if type(value) in (int, float) and type(value) is not bool:
        if "minimum" in schema and value < schema["minimum"] or "maximum" in schema and value > schema["maximum"]:
            raise ToolError("INVALID_ARGUMENT", f"{path} out of range [{schema.get('minimum')}, {schema.get('maximum')}]")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 1 << 16):
            raise ToolError("INVALID_ARGUMENT", f"{path} item count out of range")
        if "items" in schema:
            for i, v in enumerate(value):
                validate(schema["items"], v, f"{path}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                raise ToolError("INVALID_ARGUMENT", f"{path}.{k} is required")
        extra = set(value) - set(props)
        # The call's own arguments ($) are closed whenever the tool names its parameters and does not open itself to others:
        # a wrong name ignored made the tool answer as if nothing had been asked (2026-12-09: media_evidence {at, question}
        # returned no frames, read as "no evidence"). Deeper objects keep JSON Schema's rule.
        closed = schema.get("additionalProperties") is False or (
            path == "$" and props and "additionalProperties" not in schema and "patternProperties" not in schema)
        if extra and closed:
            names = sorted(extra)
            meant = {k: m for k in names if (m := _meant(k, list(props)))}
            hint = "; ".join(f"{k}: did you mean {m}?" for k, m in meant.items())
            raise ToolError("INVALID_ARGUMENT",
                            f"{path} has unknown parameters, not used: {listed(names)}" + (f" ({hint})" if hint else "")
                            + (f". Its parameters: {listed(list(props))}" if props else ". It takes no parameters"),
                            unknown=names, parameters=list(props), **({"meant": meant} if meant else {}))
        for k, v in value.items():
            if k in props:
                validate(props[k], v, f"{path}.{k}")


def _meant(sent: str, declared: list) -> str | None:
    """The declared parameter a wrong name most likely meant: same letters, a near spelling, or a prefix."""
    fold = lambda v: "".join(c for c in v.lower() if c.isalnum())
    f = fold(sent)

    def dist(a: str, b: str) -> int:
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
            prev = cur
        return prev[-1]
    for d in declared:
        if fold(d) == f or (len(f) > 3 and dist(fold(d), f) <= 2):
            return d
    for d in declared:
        if len(f) > 2 and (fold(d).startswith(f) or f.startswith(fold(d))):
            return d
    return None


def now() -> float:
    return time.time()


def run_child(argv: list, ctx: "CallContext | None", *, timeout: float, env=None, cwd=None) -> subprocess.CompletedProcess:
    """Run an external command for a tool call: its own process group, stdin from /dev/null, output captured, killed
    (the whole group) when the host cancels the call or the timeout passes. Never leaves the command running."""
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
                         start_new_session=True)
    out, err = [], []
    readers = [threading.Thread(target=lambda: out.append(p.stdout.read()), daemon=True),
               threading.Thread(target=lambda: err.append(p.stderr.read()), daemon=True)]
    for t in readers:
        t.start()
    deadline = time.time() + timeout
    why = None
    while p.poll() is None:
        if ctx is not None and ctx.cancelled.is_set():
            why = "CANCELLED"
        elif time.time() > deadline:
            why = "TIMEOUT"
        if why:
            try:
                os.killpg(p.pid, signal.SIGKILL)  # p.pid is the group leader we created; never another group
            except ProcessLookupError:
                pass
            p.wait()
            break
        time.sleep(0.1)
    for t in readers:
        t.join(5)
    res = subprocess.CompletedProcess(argv, p.returncode, (out[0] if out else b"").decode("utf-8", "replace"),
                                      (err[0] if err else b"").decode("utf-8", "replace"))
    if why:
        raise ToolError(why, f"{Path(argv[0]).name} {'was cancelled' if why == 'CANCELLED' else f'did not finish within {int(timeout)} s'} "
                        "and was stopped (with all its child processes)", stderr_tail=scrub(res.stderr)[-600:])
    return res
