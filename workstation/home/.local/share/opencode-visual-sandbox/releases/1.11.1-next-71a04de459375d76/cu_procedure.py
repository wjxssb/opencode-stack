"""Verified GUI procedures for Memory (workstream B-4; Memory side `cu-procedure.mjs` in memory-cognitive).

The sandbox host, never the model, builds `opencode.cu.procedure.v1` from a task whose done_condition was verified by
cu-verify/1 with at least two evidence families, and `opencode.cu.procedure_lookup.v1` when a task is configured. What
leaves here is digests and plain classes from the closed vocabulary cu-semantic/1: no coordinates, labels or typed text.

  classify(words)   cu-semantic/1 class of a control's or goal's words ("unknown" when none fits)
  token(kind, ...)  HMAC-SHA256 under this host's key ($OPENCODE_CU_STATE/procedure.key, 0600): Memory keeps `match` as
                    given, and only this host can recompute it for the controls on its screen
  app_identity()    fingerprint / version / theme / layout digests of the program in a sandbox
  build()           procedure.v1 from the task's journal and its verified completion, or (None, why)"""
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import unicodedata

import cu_verify

VOCABULARY = "cu-semantic/1"
# class -> words that name it, as a person reads a label or tooltip (English and Chinese). Classes are generic operations
# of GUI programs, never one program's icon or button.
CLASSES = {
    "tool.fill": r"fill|bucket|paint bucket|flood|填充|油漆桶",
    "tool.erase": r"eraser|erase|橡皮|擦除",
    "tool.brush": r"brush|paintbrush|airbrush|画笔|笔刷|喷枪",
    "tool.pencil": r"pencil|铅笔",
    "tool.line": r"line tool|draw line|直线",
    "tool.text": r"text tool|insert text|文本工具|文字工具",
    "tool.select": r"select tool|rectangle select|lasso|marquee|选择工具|套索|选框",
    "tool.pick": r"color picker|colour picker|eyedropper|pick colou?r|取色|吸管",
    "shape.rect": r"rectangle|square shape|矩形",
    "shape.ellipse": r"ellipse|circle|oval|椭圆|圆形",
    "color.choose": r"colou?r|palette|swatch|颜色|调色板",
    "file.new": r"new|新建",
    "file.open": r"open|打开",
    "file.save": r"save|保存",
    "file.export": r"export|导出",
    "file.print": r"print|打印",
    "edit.undo": r"undo|撤销|撤消",
    "edit.redo": r"redo|重做",
    "edit.copy": r"copy|复制",
    "edit.paste": r"paste|粘贴",
    "edit.cut": r"cut|剪切",
    "edit.delete": r"delete|remove|删除",
    "edit.find": r"find|search|查找|搜索",
    "selection.all": r"select all|全选",
    "format.bold": r"bold|加粗|粗体",
    "format.italic": r"italic|斜体",
    "format.underline": r"underline|下划线",
    "view.zoom_in": r"zoom in|放大",
    "view.zoom_out": r"zoom out|缩小",
    "dialog.confirm": r"ok|apply|confirm|done|确定|应用|确认|完成",
    "dialog.cancel": r"cancel|close|取消|关闭",
    "nav.tab": r"tab|标签页",
    "form.submit": r"submit|send|提交|发送",
}
# more specific classes first: "paint bucket" is tool.fill before color.choose, "select all" before tool.select
ORDER = ["tool.fill", "tool.erase", "tool.pick", "selection.all", "tool.select", "tool.brush", "tool.pencil", "tool.line",
         "tool.text", "shape.rect", "shape.ellipse", "view.zoom_in", "view.zoom_out", "format.bold", "format.italic",
         "format.underline", "file.export", "file.save", "file.open", "file.new", "file.print", "edit.undo", "edit.redo",
         "edit.copy", "edit.paste", "edit.cut", "edit.delete", "edit.find", "form.submit", "dialog.cancel", "dialog.confirm",
         "color.choose", "nav.tab"]
assert set(ORDER) == set(CLASSES)
_RX = {k: re.compile(r"(?<![a-z])(?:" + CLASSES[k] + r")(?![a-z])", re.I) for k in ORDER}
CLASS_RX = re.compile(r"^(?:[a-z]{2,16}\.[a-z][a-z_]{1,24}|unknown)$")      # Memory's check of a class


def plain(text):
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).lower().split())


def classify(words):
    w = plain(words)
    if not w:
        return "unknown"
    return next((k for k in ORDER if _RX[k].search(w)), "unknown")


def intent_classes(goal):
    """Every class the goal's words name, in vocabulary order (at most 8)."""
    w = plain(goal)
    return [k for k in ORDER if _RX[k].search(w)][:8]


def _state_root():
    return os.environ.get("OPENCODE_CU_STATE") or os.path.join(os.path.expanduser("~"), ".local", "state", "opencode-cu")


def host_key(root=None):
    path = os.path.join(root or _state_root(), "procedure.key")
    try:
        with open(path, "rb") as f:
            key = f.read()
        if len(key) == 32:
            return key
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    os.replace(path + ".tmp", path)
    return key


def token(key, kind, *values):
    return hmac.new(key, json.dumps([kind, *[plain(v) for v in values]], ensure_ascii=False).encode(), hashlib.sha256).hexdigest()


def sha(*values):
    return hashlib.sha256(json.dumps(list(values), ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def match_token(key, role, name):
    """What a step's control is, as this host can recompute for any control on its screen now."""
    return token(key, "match", role, name)


_PACKAGES = {}


def _package_of(exe):
    """(package, version) owning an executable, once per process for each file."""
    if exe not in _PACKAGES:
        package = version = None
        try:
            owner = subprocess.run(["dpkg-query", "-S", exe], capture_output=True, text=True, timeout=5)
            if owner.returncode == 0:
                package = owner.stdout.split(":", 1)[0].split(",")[0].strip()
                version = subprocess.run(["dpkg-query", "-W", "-f=${Version}", package], capture_output=True, text=True,
                                         timeout=5).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            pass
        _PACKAGES[exe] = (package, version)
    return _PACKAGES[exe]


INTERPRETER_RX = re.compile(r"^(python[\d.]*|pypy[\d.]*|node|nodejs|bun|deno|perl[\d.]*|ruby[\d.]*|php[\d.]*|lua[\d.]*|"
                            r"java|wish[\d.]*|tclsh[\d.]*|gjs|osascript|sh|bash|dash|zsh)$")
# options of these launchers that take the next argument as their value (so that argument is not the program)
VALUED = {"-W", "-X", "-Q", "-r", "--require", "--import", "-cp", "-classpath", "--class-path"}


def _payload(args):
    """What an interpreter runs, from its arguments: ("file", path) | ("module", name) | ("code", text) | None."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-m",) and i + 1 < len(args):
            return "module", args[i + 1]
        if a in ("-c", "-e", "--eval") and i + 1 < len(args):
            return "code", args[i + 1]
        if a == "-jar" and i + 1 < len(args):
            return "file", args[i + 1]
        if a == "--":
            return ("file", args[i + 1]) if i + 1 < len(args) else None
        if a.startswith("-"):
            i += 2 if a in VALUED else 1
            continue
        if "=" in a and not os.path.exists(a):   # env VAR=value prog ...
            i += 1
            continue
        return "file", a
    return None


def _file_version(path):
    """A script's own version: the hash of its bytes (the first 8 MiB and the size), so an edited script is another version."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read(8 << 20))
    return f"sha256:{h.hexdigest()[:32]}:{os.path.getsize(path)}"


def app_identity(command, env=None, parts=None):
    """fingerprint: the resolved executable and the package that owns it; version: that package's version (or the
    file's size and time when no package owns it); theme: the appearance settings the program is started with; layout:
    the coarse shape of its control tree (how many controls of each role, in powers of two)."""
    env = env or {}
    exe = os.path.realpath(command[0]) if command and os.path.isabs(command[0]) else None
    if command and not exe:
        found = subprocess.run(["sh", "-c", 'command -v "$1"', "sh", command[0]], capture_output=True, text=True).stdout.strip()
        exe = os.path.realpath(found) if found else command[0]
    package, version = _package_of(exe) if isinstance(exe, str) else (None, None)
    if version is None:
        try:
            st = os.stat(exe)
            version = f"file:{st.st_size}:{int(st.st_mtime)}"
        except (OSError, TypeError):
            version = "unknown"
    # A generic interpreter is not the application: what it runs is (Codex round 17 on #101: two Python apps with the same
    # control counts had one identity, so one's verified procedure was served to the other as verified).
    base = os.path.basename(exe) if isinstance(exe, str) else ""
    if base == "env" and command:
        # env [-i] [VAR=value ...] program ...: the program env starts is what is identified
        rest = list(command[1:])
        while rest and (rest[0].startswith("-") or ("=" in rest[0] and not os.path.exists(rest[0]))):
            rest.pop(0)
        if rest:
            return app_identity(rest, env, parts)
    payload = None
    if command and INTERPRETER_RX.match(base):
        found = _payload(list(command[1:]))
        if found and found[0] == "file":
            path = found[1]
            real = os.path.realpath(path) if os.path.isabs(path) else os.path.realpath(os.path.join(env.get("PWD") or os.getcwd(), path))
            try:
                payload, version = ("file", real), _file_version(real)
            except OSError:
                payload, version = ("file", real), "unknown"
        elif found:
            payload = found
            version = f"{version}:{found[0]}:{sha(found[1])[:16]}"
        else:
            payload = ("launcher_only", base)
    theme = sha(*[env.get(k) for k in ("GTK_THEME", "GTK_SCALE", "GDK_SCALE", "QT_STYLE_OVERRIDE", "QT_SCALE_FACTOR", "XCURSOR_THEME")])
    counts = {}
    for p in (parts or {}).get("items", []):
        counts[p.get("role")] = counts.get(p.get("role"), 0) + 1
    layout = sha(sorted((r, max(1, n).bit_length()) for r, n in counts.items() if r))
    fingerprint = sha("exe", exe, package) if payload is None else sha("exe", exe, package, *payload)
    return {"fingerprint": fingerprint, "version": str(version)[:64], "theme": theme, "layout": layout}


ACTIONS = {"click": "press", "press": "press", "drag": "drag", "type": "type", "key": "key", "select": "select"}
VERIFY_OF = {"independently_verified": ["ax_state", "roi_pixels"], "expected_state": ["ax_state"],
             "screen_changed": ["roi_pixels"], cu_verify.INSUFFICIENT: ["roi_pixels"]}
ROLE_RX = re.compile(r"^[a-z][a-z ]{1,30}$")


def build(key, *, session, sandbox, step, observed_ms, app, goal, completion, journal_steps, traceparent=None,
          recordings=()):
    """procedure.v1 from a verified task, or (None, why). journal_steps: cu_step.Journal.steps() rows of this task's
    sandbox after configure; completion: the task's completion_verification."""
    if (completion or {}).get("status") != "verified":
        return None, "task_not_verified"
    met = [c for c in completion.get("constraints", []) if c.get("status") == "met"]
    kinds = [c["kind"] for c in met]
    if len(cu_verify.families(kinds)) < 2:
        return None, "needs_two_evidence_families"
    steps = []
    for row in journal_steps:
        if row.get("dispatched") != "yes" or row.get("surface", "appsandbox") != "appsandbox":
            continue
        level = row.get("verification_level") or (cu_verify.INSUFFICIENT if row.get("effect") in ("unknown", "verified") else "sent")
        if level not in VERIFY_OF:
            continue                      # an input that changed nothing is no step of the procedure
        target = row.get("target") or {}
        role, name, action = target.get("role"), target.get("name"), ACTIONS.get(row.get("tool"))
        if not (isinstance(role, str) and ROLE_RX.match(role) and isinstance(name, str) and name.strip() and action):
            return None, "step_without_named_control"     # a control known only by pixels cannot be found again here (B-5)
        cls = classify(name)
        steps.append({"role": role, "appearance": token(key, "look", role, cls, name), "semantic": token(key, "meaning", name),
                      "semantic_class": cls, "match": match_token(key, role, name),
                      **({"relation": "after", "ref": len(steps) - 1} if steps else {}),
                      "action": action, "verify": VERIFY_OF[level]})
    if not steps:
        return None, "no_effective_steps"
    if len(steps) > 64:
        return None, "too_many_steps"
    success = [{"kind": c["kind"], "digest": token(key, "success", json.dumps(c.get("predicate"), sort_keys=True))} for c in met]
    refs = [r for r in recordings if isinstance(r, str) and re.fullmatch(r"[\w.:\-/]{1,160}", r)][:8]
    evidence = {**({"replay_spans": refs} if refs else {}), **({"trace": traceparent} if traceparent else {})}
    if not evidence:
        return None, "no_replay_or_trace"
    goal_key = token(key, "goal", goal)          # keyed: a short goal phrase is not recoverable from its digest
    return {"session": session, "sandbox": sandbox, "step": step, "procedure": sha("procedure", app["fingerprint"], goal_key),
            "app": app, "goal": goal_key, "intent_classes": intent_classes(goal), "preconditions": [], "steps": steps,
            "success": success, "evidence": evidence, "observed_ms": observed_ms, "basis": "verified",
            "contract": cu_verify.CONTRACT}, None


def lookup(key, *, session, sandbox, app, goal):
    return {"session": session, "sandbox": sandbox, "app": app, "goal": token(key, "goal", goal),
            "intent_classes": intent_classes(goal), "contract": cu_verify.CONTRACT}
