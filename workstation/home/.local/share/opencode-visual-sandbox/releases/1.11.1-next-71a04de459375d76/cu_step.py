"""One step contract for every computer-use surface (appsandbox, desktop, web): what a step is about to do, how
risky it is, whether the same effect was already sent, and what became of it, written down before the input goes
and after it returned, so a restart, a crashed browser or a retry can tell what really happened.

The canonical copy lives in visual-sandbox; desktop and web carry byte-identical copies (tests compare the bytes),
the way aim_gate.py is shared. No process, no database, no network of its own: append-only files under
$OPENCODE_CU_STATE (default ~/.local/state/opencode-cu), one directory per OpenCode session (the task).

  Task       the session's computer-use task: its scope (what the user allowed for it), state, retries, evidence
  Journal    begin/end rows per step, fsync'd: phase, input_dispatched (no / yes / unknown), effect, idempotency key
  risk()     low | commit | sensitive (+ the kind: send, delete, pay, login, install, permission, external, unread)
  classify() what kind of failure an error code is, and how often it may be tried again

What it never does: decide for the user. A sensitive step needs the user's yes (through the surface's own question)
unless the task's scope already holds it. A step whose identical effect already went out or may have gone out
needs independent evidence and fresh user approval before a resend."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata

VERSION = "1.0.0"
ROOT = os.environ.get("OPENCODE_CU_STATE") or os.path.join(os.path.expanduser("~"), ".local", "state", "opencode-cu")

# ---- risk -------------------------------------------------------------------------------------------------------
# Words on the target (its accessible name, its label, the dialog it is in), read as a person reads them.
_WORDS = {
    "delete": r"delete|remove|erase|discard|trash|purge|wipe|uninstall|drop|destroy|删除|移除|清空|卸载|丢弃",
    # "share", "reply", "forward" open a dialog or a compose box (or go forward in a browser): the send is its last button
    "send": r"send|post|publish|submit message|tweet|send reply|forward to|发送|发布|提交评论",
    "pay": r"pay|purchase|buy|checkout|check out|place order|order now|subscribe|donate|transfer|付款|支付|购买|下单|结账|转账|订阅|充值",
    "login": r"sign in|log in|login|password|authorize|authorise|connect account|登录|登入|授权|密码",
    "install": r"install|update now|upgrade now|安装|立即更新",
    "permission": r"allow|grant|permit|trust|make admin|share with|invite|允许|授予|信任|邀请",
}
_RX = {k: re.compile(r"(?<![a-z])(?:" + v + r")(?![a-z])", re.I) for k, v in _WORDS.items()}
_COMMIT = re.compile(r"(?<![a-z])(?:ok|apply|save|submit|confirm|continue|finish|done|next|create|add|register|complete|"
                     r"overwrite|replace|export|upload|确定|应用|保存|提交|确认|完成|创建|添加|注册|覆盖|上传|导出)(?![a-z])", re.I)
_NEGATIVE = re.compile(r"(?<![a-z])(?:cancel|close|back|later|not now|no thanks|dismiss|skip|keep|取消|关闭|返回|稍后|跳过)(?![a-z])", re.I)


def plain(text):
    """NFKC, zero-width characters out, lower case: what a person reads."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[​-‏⁠﻿]", "", t).lower().strip()


def risk(action, name="", role="", context="", typed=""):
    """(level, kind): level low | commit | sensitive. action is click/key/type/scroll/hover/drag/select; name the
    target's own words; context the window or dialog title and the words around it; typed what is typed with Return.
    A button that says Cancel/Later is low whatever its dialog says; Return in a field counts as pressing the
    dialog's default (its context)."""
    a = (action or "").lower()
    if a in ("scroll", "hover", "screenshot", "look", "wait", "focus"):
        return "low", None
    n, c = plain(name), plain(context)
    if a in ("click", "double_click", "press", "select", "key", "type") and n and _NEGATIVE.search(n) and not any(r.search(n) for r in _RX.values()):
        return "low", None
    if a == "key" and role in ("password text", "password", "unknown field") and any(printable(c) for c in (typed or "").split()):
        # keys that put characters in are typing, however they come (a key tool, a gesture's key, with Shift): the one boundary
        # where what goes into a field is judged (Codex round 37)
        a = "type"
    if a == "type" and role in ("password text", "password"):
        return "sensitive", "login"         # a secret goes in only with the user's yes, before it is typed
    if a == "type" and role == "unknown field":
        # where the keys land could not be read: it may be a password field or anything else. Its own kind, asked each time
        # with what would be typed, and never a yes for a known login (Codex round 35)
        return "sensitive", "unread"
    if a == "type" and not typed.endswith("\n") and not typed.endswith("\r"):
        return "low", None
    words = n if a in ("click", "double_click", "press", "select") else (n + " " + c)
    if a == "key":
        keys = {(chord.rsplit("+", 1)[-1]).lower() for chord in (typed or name or "").split()}
        if "delete" in keys and role not in ("entry", "text", "password text", "password", "search box"):
            return "sensitive", "delete"
        if not keys.intersection({"return", "enter", "kp_enter"}):
            return "low", None
    for kind in ("pay", "delete", "send", "install", "permission", "login"):
        if _RX[kind].search(words) or (a in ("click", "double_click") and c and kind in ("delete", "pay", "send")
                                       and _RX[kind].search(c) and _COMMIT.search(n or "")):
            return "sensitive", kind
    if _COMMIT.search(words) or a in ("key", "type"):
        return "commit", None
    return "low", None


# keys that put no character in (navigation, editing, function and modifier keys): every other key is taken to type one
_SILENT = {"return", "enter", "kp_enter", "escape", "esc", "tab", "iso_left_tab", "backspace", "delete", "insert", "up", "down",
           "left", "right", "home", "end", "prior", "next", "page_up", "page_down", "pageup", "pagedown", "begin", "menu", "print",
           "pause", "break", "sys_req", "scroll_lock", "num_lock", "caps_lock", "shift", "shift_l", "shift_r", "control_l",
           "control_r", "alt_l", "alt_r", "super_l", "super_r", "meta_l", "meta_r", "hyper_l", "hyper_r", "iso_level3_shift",
           "kp_up", "kp_down", "kp_left", "kp_right", "kp_home", "kp_end", "kp_prior", "kp_next", "kp_page_up", "kp_page_down",
           "kp_begin", "kp_insert", "kp_delete", "kp_tab", "undo", "redo", "find", "cancel", "help", "clear"}
_SHORTCUT = {"ctrl", "control", "alt", "meta", "super", "cmd", "hyper", "mod1", "mod4"}


def printable(chord):
    """Whether a key chord puts a character in: no shortcut modifier (Shift alone keeps it a character), and a key that is not a
    navigation, editing, function or modifier key. A key not known here counts as one that types (the safe side)."""
    *mods, key = [p for p in (chord or "").split("+") if p] or [""]
    if not key or {m.lower() for m in mods} & _SHORTCUT:
        return False
    k = key.lower()
    return not (k in _SILENT or re.fullmatch(r"f\d{1,2}", k) or k.startswith("xf86"))


# Keys that move something and do nothing else: the caret, a selection, the view, the piece of a game.
_MOVES = {"up", "down", "left", "right", "home", "end", "prior", "next", "page_up", "page_down", "pageup", "pagedown", "tab",
          "iso_left_tab", "escape", "esc"}


def only_moves(chord):
    """Whether a key chord only moves something: no program opens another one because of it."""
    *mods, key = [p.lower() for p in (chord or "").split("+") if p] or [""]
    return key.removeprefix("kp_") in _MOVES and not set(mods) - {"shift", "ctrl", "control"}


def idem_key(surface, app, window, target, action, typed=""):
    """The same effect asked for twice has the same key: the surface and application, the window's title, the
    target's words and role, the action, and what was typed into that window just before (a message's text)."""
    raw = json.dumps([surface, plain(app), plain(window), plain(target), action, plain(typed)[-400:]], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


# ---- failures -----------------------------------------------------------------------------------------------------
# kind: transient (observe again and retry), recover (the program or the server went away: resume it), user (needs the
# user: a take-over, a sign-in, a refusal), uncertain (an effect may have happened: check, never replay), fatal.
FAILURES = {
    "STALE_VIEW": ("transient", 3), "CHANGED": ("transient", 3), "NOT_SENT_SCREEN_CHANGED": ("transient", 3),
    "VIEW_REQUIRED": ("transient", 2), "UNKNOWN_VIEW": ("transient", 2), "PART_GONE": ("transient", 3),
    "PART_MOVED": ("transient", 3), "OCCLUDED": ("transient", 3), "AMBIGUOUS": ("transient", 2), "LOADING": ("transient", 4),
    "VIEW_NOT_CLEAR_ENOUGH": ("transient", 2), "VISION_CHECK_NEEDED": ("transient", 2), "TIMEOUT": ("transient", 2),
    "APP_EXITED": ("recover", 2), "SANDBOX_EXITED": ("recover", 2), "SANDBOX_LOST": ("recover", 2), "UNKNOWN_SANDBOX": ("recover", 2),
    "PAGE_GONE": ("recover", 2), "BROWSER_GONE": ("recover", 2), "SERVER_RESTARTED": ("recover", 2),
    "USER_TOOK_OVER": ("user", 0), "USER_STILL_HAS_THE_PAGE": ("user", 0), "HUMAN_VERIFICATION_REQUIRED": ("user", 0),
    "USER_CLOSED_IT": ("user", 0), "AUTH_DECLINED": ("user", 0), "AUTH_UNAVAILABLE": ("user", 0), "NEEDS_USER": ("user", 0),
    "CANCELLED_BY_CLIENT": ("user", 0), "TASK_CLOSED": ("user", 0), "RESUME_LIMIT": ("fatal", 0),
    "ALREADY_DISPATCHED": ("uncertain", 0), "OUTCOME_UNKNOWN": ("uncertain", 0),
    "NOT_YOUR_SANDBOX": ("fatal", 0), "INVALID_ARGUMENT": ("fatal", 1), "TOO_MANY_SANDBOXES": ("fatal", 0),
    "NO_RESOURCES": ("fatal", 0),
}


def classify(code):
    kind, tries = FAILURES.get(code or "", ("fatal", 0))
    return {"kind": kind, "retries_allowed": tries}


# ---- files ----------------------------------------------------------------------------------------------------------
def _safe(name):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name or "anonymous"))[:96]


def task_dir(session, root=None):
    d = os.path.join(root or ROOT, "tasks", _safe(session))
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


@contextmanager
def file_lock(path):
    with open(path, "a+b") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def current_state(session):
    task = _read_json(os.path.join(ROOT, "tasks", _safe(session), "task.json"), {})
    return task.get("state")


def _write_json(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ---- the task: a small state machine kept on disk ------------------------------------------------------------------
STATES = ("running", "waiting_user", "recovering", "done", "failed", "cancelled")
MOVES = {"running": {"waiting_user", "recovering", "done", "failed", "cancelled"},
         "waiting_user": {"running", "done", "cancelled", "failed", "recovering"},
         "recovering": {"running", "done", "failed", "cancelled", "waiting_user"},
         "done": {"running"}, "failed": {"running"}, "cancelled": set()}


class Task:
    """The session's computer-use task. Created on its first step; survives restarts of the server and of Core."""

    def __init__(self, session, root=None):
        self.session, self.root, self.dir = session, root, task_dir(session, root)
        self.path = os.path.join(self.dir, "task.json")
        self.lock_path = os.path.join(self.dir, ".task.lock")
        with file_lock(self.lock_path):
            self.data = _read_json(self.path, None)
            if not self.data:
                now = time.time()
                self.data = {"schema": "opencode.cu.task/1", "session": session, "state": "running", "created": now, "updated": now,
                             "goal": None, "done_when": None, "scope": {"allow": [], "said": None}, "retries": {},
                             "failures": [], "resources": {}, "checkpoints": [], "evidence": [], "lineage": {}, "lineage_kept": 1}
                _write_json(self.path, self.data)
            elif self.keep_links(self.data):
                _write_json(self.path, self.data)

    CHECKPOINTS_KEPT = 200

    @classmethod
    def keep_links(cls, data):
        """Every link a "resumed" checkpoint records, in the lineage, before any of them can roll out: a checkpoint is what a
        resume wrote, so its link stands over another (Codex rounds 45, 46: a task written before the links were kept apart has
        them only there; one written by an unreleased sandbox may hold a link that skips a sandbox). A task met first whose links
        may be missing or skip one (its checkpoints full, or a link no checkpoint records) is marked: what depends on them is
        refused or weighed for every sandbox of the task. Whether anything changed."""
        links = data.setdefault("lineage", {})
        before = dict(links)
        recorded = {}
        for c in data.get("checkpoints", []):
            if c.get("what") == "resumed" and c.get("replacement") and c.get("sandbox"):
                recorded[c["replacement"]] = c["sandbox"]
        links.update(recorded)
        if not data.get("lineage_kept"):
            if len(data.get("checkpoints", [])) >= cls.CHECKPOINTS_KEPT or any(k not in recorded for k in before):
                data["lineage_incomplete"] = True
            data["lineage_kept"] = 1
            return True
        return links != before

    def lineage_complete(self):
        return not self.data.get("lineage_incomplete")

    def update(self, edit):
        """Apply a single change to the current persisted state, including updates from other sandbox calls."""
        with file_lock(self.lock_path):
            self.data = _read_json(self.path, self.data)
            self.keep_links(self.data)
            result = edit(self.data)
            self.data["updated"] = time.time()
            _write_json(self.path, self.data)
            return result

    @staticmethod
    def transition(data, state, why, *, reopen=False):
        old = data["state"]
        if state == old:
            return True
        if state not in MOVES.get(old, set()) and not (reopen and old == "cancelled" and state == "running"):
            return False
        data["state"] = state
        row = {"from": old, "to": state, "why": str(why)[:200], "t": time.time()}
        data["moves"] = (data.get("moves", []) + [row])[-50:]
        return True

    def move(self, state, why):
        return self.update(lambda data: self.transition(data, state, why))

    def configure(self, goal, done_when):
        def set_goal(data):
            if data.get("goal") != goal or data.get("done_when") != done_when or data["state"] in ("done", "failed", "cancelled"):
                data.update(goal=goal, done_when=done_when, scope={"allow": [], "said": None}, declined=[], retries={})
                self.transition(data, "running", "task configured", reopen=True)
        self.update(set_goal)

    def allows(self, kind):
        return kind in (self.data.get("scope") or {}).get("allow", [])

    def allow(self, kind, said):
        def record(data):
            scope = data.setdefault("scope", {"allow": [], "said": None})
            if kind not in scope["allow"]:
                scope["allow"].append(kind)
            scope["said"] = str(said)[:300]
        self.update(record)

    def deny(self, key):
        """One more no for this key: kept once for each no (the person may be asked again where nothing can be read, once)."""
        self.update(lambda data: data.setdefault("declined", []).append(key))

    LINEAGE_MAX = 500

    def resumable(self):
        """Whether one more resume can be kept: every link is (LINEAGE_MAX of them at most). As the task is now, not as this
        object read it (Codex round 46)."""
        with file_lock(self.lock_path):
            self.data = _read_json(self.path, self.data)
        return len(self.data.get("lineage", {})) < self.LINEAGE_MAX

    def resumed(self, sandbox, replacement):
        """A sandbox resumed into another, kept apart from the rolling checkpoints (Codex round 41: the link fell out of the last
        200). Every link is kept for the whole task: what was done in each sandbox of a lineage counts for its completion, its
        procedure and its payments, whether or not anything there is unresolved (Codex rounds 42-44: links let go, or shortened
        past a sandbox, left out inputs that counted). A task holds LINEAGE_MAX at most; past that, a resume is refused before
        anything is opened (sandbox_open), and the task must start again."""
        # the checkpoint and the link in one write: a stop between them left a link only in the checkpoint (Codex round 46)
        def record(data):
            row = {"t": time.time(), "what": "resumed", "sandbox": sandbox, "replacement": replacement}
            data["checkpoints"] = (data.get("checkpoints", []) + [row])[-self.CHECKPOINTS_KEPT:]
            data["lineage"] = {**data.get("lineage", {}), replacement: sandbox}
        self.update(record)

    def ancestors(self, sandbox):
        """This sandbox and each it was resumed from, newest first."""
        back = dict(self.data.get("lineage", {}))
        out = [sandbox]
        while back.get(out[-1]) and back[out[-1]] not in out:
            out.append(back[out[-1]])
        if not self.lineage_complete():
            # links may be gone: every sandbox the task has had counts (Codex round 45)
            known = set(back) | set(back.values()) | set(self.data.get("resources", {})) | {
                r.get("sandbox") for r in Journal(self.session, self.root).steps() if r.get("sandbox")}
            out += sorted(known - set(out) - {None})
        return out

    def failure(self, code, where):
        """Count a failure; answer whether one more try is allowed and what kind of failure it is."""
        classification = classify(code)

        def record(data):
            key = f"{code}:{where}"
            n = data["retries"].get(key, 0) + 1
            data["retries"][key] = n
            row = {"code": code, "where": where, "t": time.time(), "n": n}
            data["failures"] = (data.get("failures", []) + [row])[-100:]
            if classification["kind"] == "user":
                self.transition(data, "waiting_user", code)
            elif classification["kind"] == "recover":
                self.transition(data, "recovering", code)
            return dict(classification, attempt=n, retry=n <= classification["retries_allowed"])
        return self.update(record)

    def resource(self, key, value, replaced=None):
        """Remember a sandbox or replace its prior recovery record once its replacement is ready."""
        def record(data):
            if replaced is not None:
                data["resources"].pop(replaced, None)
            if value is None:
                data["resources"].pop(key, None)
            else:
                data["resources"][key] = value
        self.update(record)

    def checkpoint(self, what, **detail):
        row = {"t": time.time(), "what": str(what)[:200], **detail}
        self.update(lambda data: data.update(checkpoints=(data.get("checkpoints", []) + [row])[-self.CHECKPOINTS_KEPT:]))

    def archive(self, name, data_bytes, kind="evidence"):
        """Keep a file of evidence (a picture after a key step, the accessibility state) under the task, with its hash."""
        d = os.path.join(self.dir, "evidence"); os.makedirs(d, exist_ok=True)
        digest = hashlib.sha256(data_bytes).hexdigest()
        path = os.path.join(d, f"{int(time.time() * 1000)}-{_safe(name)}")
        with open(path, "wb") as f:
            f.write(data_bytes)
        row = {"file": path, "sha256": digest, "kind": kind, "t": time.time()}
        self.update(lambda data: data.update(evidence=(data.get("evidence", []) + [row])[-500:]))
        return path, digest


# ---- the journal: one row before the input, one after ---------------------------------------------------------------
class Journal:
    def __init__(self, session, root=None):
        folder = task_dir(session, root)
        self.path = os.path.join(folder, "steps.jsonl")
        self.lock_path = os.path.join(folder, ".steps.lock")

    def _append(self, row, locked=False):
        if not locked:
            with file_lock(self.lock_path):
                self._append(row, locked=True)
            return
        line = json.dumps(row, ensure_ascii=False).encode() + b"\n"
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            if os.lseek(fd, 0, os.SEEK_END) > 0:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    line = b"\n" + line
            with os.fdopen(fd, "ab", closefd=False) as f:
                f.write(line)
                f.flush()
                os.fsync(fd)
        finally:
            os.close(fd)

    def rows(self, since=0.0):
        try:
            with open(self.path) as f:
                out = []
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue        # a torn last line after a crash: the step it began is read as unknown
                    if r.get("t", 0) >= since:
                        out.append(r)
                return out
        except OSError:
            return []

    def begin(self, step_id, surface, tool, target, level, kind, key, **extra):
        self._append({"row": "begin", "step": step_id, "t": time.time(), "surface": surface, "tool": tool, "target": target,
                      "risk": level, "kind": kind, "key": key, **extra})

    def begin_if_current(self, step_id, surface, tool, target, level, kind, key, *, guarded, prior, uncertain_only=False, within_s=None,
                         held_by=None, known=(), **extra):
        """The step begun only if what was found before asking still holds: no other step of the same effect, or (a submission:
        `held_by` = (sandboxes, kind)) no submission of its kind in its sandboxes that may or may not have gone other than those
        `known` (the ones the person was told of)."""
        with file_lock(self.lock_path):
            if guarded and held_by:
                new = [s for s in self.uncertain_submissions(*held_by) if s["step"] not in set(known)]
                if new:
                    return new[-1]
            elif guarded:
                current = self.sent_before(key, within_s=within_s, uncertain_only=uncertain_only)
                if current and (prior is None or current["step"] != prior["step"]):
                    return current
            self._append({"row": "begin", "step": step_id, "t": time.time(), "surface": surface, "tool": tool,
                          "target": target, "risk": level, "kind": kind, "key": key, **extra}, locked=True)
        return None

    def end(self, step_id, dispatched, effect, code=None, **extra):
        """dispatched: "no" | "yes" | "unknown"; effect: "verified" | "none" | "unknown" | "refused"."""
        self._append({"row": "end", "step": step_id, "t": time.time(), "dispatched": dispatched, "effect": effect,
                      **({"code": code} if code else {}), **extra})

    def measured(self, step_id, **what):
        """What the host read around a step's input (the task's conditions before it, the screen after it)."""
        self._append({"row": "measured", "step": step_id, "t": time.time(), **what})

    def steps(self):
        """Every step with its outcome; a begin without an end (a crash in between) is dispatched: unknown."""
        out = {}
        for r in self.rows():
            s = out.setdefault(r["step"], {"step": r["step"]})
            s.update({k: v for k, v in r.items() if k != "row"})
            if r["row"] == "begin":
                s.setdefault("dispatched", "unknown"); s.setdefault("effect", "unknown"); s["began"] = r["t"]
        return list(out.values())

    def sent_before(self, key, within_s=1800, uncertain_only=False):
        """The last step with this idempotency key whose input went (or may have gone) out: the duplicate guard. With
        uncertain_only, only one that may have gone: text put in again after it arrived is new text, not a resend."""
        now = time.time()
        for s in reversed(self.steps()):
            if (s.get("key") == key and s.get("dispatched") in (("unknown",) if uncertain_only else ("yes", "unknown"))
                    and not (uncertain_only and s.get("settled"))      # reported to have arrived: not a may-have (Codex round 43)
                    and (within_s is None or now - s.get("began", now) <= within_s)):
                return s
        return None

    def uncertain_submissions(self, sandboxes, kind):
        """Every submission of this kind in these sandboxes whose input may or may not have gone and that no report settled,
        oldest first: all of them are weighed, never one standing for the rest (Codex round 42)."""
        return [s for s in self.steps() if s.get("sandbox") in sandboxes and s.get("kind") == kind
                and s.get("dispatched") == "unknown" and not s.get("settled")]

    def uncertain_submission(self, sandboxes, kind):
        """The last submission of this kind (a send, a payment) in these sandboxes (one and those it was resumed from) whose input
        may or may not have gone: what the sandbox itself does not know. However long ago, in any window: what a submission held
        and which window it was in are not read (Codex rounds 39-41: rebuilding a message from typing, and windows from titles,
        both failed); that its input may not have gone is."""
        found = self.uncertain_submissions(sandboxes, kind)
        return found[-1] if found else None

    def confirm_delivered(self, step_id, evidence):
        """The agent reports, with a screenshot taken after it, that a step not known to have gone arrived: it is settled by that
        report, kept apart from what the host knows: its dispatch stays unknown, its effect is not verified (Codex rounds 41, 42:
        prose made it verified, then the report made its input "sent")."""
        with file_lock(self.lock_path):
            if not any(step["step"] == step_id for step in self.open_uncertain()):
                return False
            self._append({"row": "settled", "step": step_id, "t": time.time(), "settled": "reported", "report": evidence},
                         locked=True)
        return True

    def open_uncertain(self):
        return [s for s in self.steps() if s.get("risk") in ("commit", "sensitive") and s.get("dispatched") == "unknown"
                and not s.get("settled")]


def summary(session, root=None):
    """What a resumed agent needs: the task's state and scope, its resources, the last steps and the uncertain ones."""
    t, j = Task(session, root), Journal(session, root)
    steps = j.steps()
    return {"state": t.data["state"], "goal": t.data.get("goal"), "done_when": t.data.get("done_when"),
            "scope": t.data.get("scope"), "resources": t.data.get("resources"),
            "steps": len(steps), "last": [{k: s.get(k) for k in ("step", "tool", "target", "risk", "dispatched", "effect", "code", "settled")
                                           if k != "settled" or s.get(k)} for s in steps[-5:]],
            "uncertain": [{k: s.get(k) for k in ("step", "tool", "target", "kind", "began")} for s in j.open_uncertain()[-5:]],
            "evidence": len(t.data.get("evidence", [])), "checkpoints": t.data.get("checkpoints", [])[-5:]}
