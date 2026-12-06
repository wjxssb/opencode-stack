#!/usr/bin/env python3
"""来时路: one session's whole path, joined from every store that saw it, read-only.

OpenCode keeps a session's path in six places that nothing joins: the session's messages (what was said and returned),
the execution journal (each call's files read and written, by absolute path and sha256), file checkpoints (what can be
put back), the media archive (every returned image by sha256), Trace's ledger (objective, phases, each call's intent
and outcome, goals, references and their anchors), and the screen journal (each GUI step's intent, expectation and
before / during / after frames, and every change the agent screen recorded, with who caused it). This tool reads all
six for one session and writes:

  README.md      the path for a person or an agent to read: goal and gaps, phases, every turn and call with the files
                 and media it touched by absolute path + sha256, deliverables, what can be rolled back
  timeline.json  the same, one event per entry, for programs
  index.html     the same with thumbnails, to look at

usage: opencode-replay SESSION_ID [--out DIR] [--no-html]

Nothing is written outside --out (default ~/.local/share/opencode-replay/<session>/). Stores are opened read-only;
a store that is missing or unreadable is named in the output, never guessed.
"""
import argparse
import base64
import glob
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
DATA = HOME / ".local/share/opencode"
JOURNAL = DATA / "execution"
ARCHIVE = Path(os.environ.get("OPENCODE_MEDIA_ARCHIVE", DATA / "media-archive"))
CHECKPOINTS = DATA / "file-checkpoints"
TRACE = HOME / ".local/share/opencode-trace/working-v1"
SCREEN = Path(os.environ.get("OPENCODE_SCREEN_JOURNAL") or HOME / ".local/share/opencode-screen-journal")
# What Trace writes as a call's intent when nobody stated one: not worth reading.
PLACEHOLDER = re.compile(r"^Run \S+ for the current plan step\.$")
OUT = HOME / ".local/share/opencode-replay"
# Keys whose value alone says what a call is about (the TUI row reads them the same way).
SUBJECT = ("url", "query", "task", "command", "intent", "description", "prompt", "goal", "question", "title", "name",
           "path", "file", "filePath", "pattern", "text", "message", "op", "operation", "action", "direction")
END_STATES = ("COMMITTED", "FAILED", "UNKNOWN", "VERIFYING")
THUMB = 320


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("session")
    parser.add_argument("--out")
    parser.add_argument("--no-html", action="store_true")
    args = parser.parse_args()
    out = Path(args.out) if args.out else OUT / args.session
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = build(args.session)
    (out / "timeline.json").write_text(json.dumps(path, ensure_ascii=False, indent=1) + "\n")
    (out / "README.md").write_text(markdown(path))
    if not args.no_html:
        (out / "index.html").write_text(page(path))
    print(json.dumps({"session": args.session, "out": str(out), "events": len(path["events"]),
                      "files": len(path["files"]), "media": len(path["media"]), "missing": path["missing"]},
                     ensure_ascii=False))


def build(session):
    """The joined path: header, goals, phases, events in order, and the indexes of files and media."""
    missing = []
    export = load_export(session, missing)
    info = export.get("info", {})
    directory = (info.get("location") or {}).get("directory", "")
    journal = load_journal(session, missing)
    trace = load_trace(directory, session, missing)
    steps = [s for message in export.get("messages", []) for part in message.get("content") or []
             if isinstance(part, dict) and part.get("type") == "tool" for s in [step_of(part)] if s]
    screen = load_screen(session, steps, missing)
    files, media, events = {}, {}, []
    for message in export.get("messages", []):
        at = (message.get("time") or {}).get("created")
        if message.get("type") == "user":
            events.append({"kind": "user", "at": at, "id": message.get("id"), "text": message.get("text", ""),
                           "media": [note_media(media, item, "attached", message.get("id")) for item in message.get("files") or []
                                     if isinstance(item, dict) and item.get("uri")]})
            continue
        if message.get("type") != "assistant":
            continue
        for part in message.get("content") or []:
            if part.get("type") == "text" and part.get("text", "").strip():
                events.append({"kind": "assistant", "at": at, "id": message.get("id"), "model": model_name(message),
                               "text": part["text"]})
            if part.get("type") == "tool":
                events.append(call_event(part, at, journal.get(part.get("id")), trace["receipts"].get(part.get("id")),
                                         files, media, screen))
    return {"session": session, "title": info.get("title"), "directory": directory, "time": info.get("time", {}),
            "model": info.get("model"), "objective": trace["ledger"], "goals": trace["goals"],
            "references": trace["references"], "phases": trace["phases"], "events": events,
            "files": sorted(files.values(), key=lambda f: f["path"]), "media": list(media.values()),
            "screen": screen_summary(screen),
            "generated_at": int(time.time() * 1000), "missing": missing}


def call_event(part, at, step, receipt, files, media, screen=None):
    state = part.get("state") or {}
    call = part.get("id")
    event = {"kind": "call", "at": (part.get("time") or {}).get("created", at), "call": call, "tool": part.get("name"),
             "summary": args_summary(state.get("input")), "status": state.get("status")}
    if state.get("status") == "error":
        event["error"] = first_line((state.get("error") or {}).get("message", ""))
    if step:
        event.update({k: step[k] for k in ("state", "duration_ms", "error_code", "checkpoint", "transaction") if step.get(k)})
        for item in step.get("inputs", []):
            files.setdefault(item["path"], {"path": item["path"], "reads": [], "writes": []})["reads"].append(
                {"call": call, "sha256": item.get("sha256"), "bytes": item.get("bytes")})
        for item in step.get("outputs", []):
            entry = files.setdefault(item["path"], {"path": item["path"], "reads": [], "writes": []})
            entry["writes"].append({"call": call, "change": item.get("change"), "sha256": item.get("after_sha256"),
                                    "bytes": item.get("bytes"), "at": item.get("mtime")})
        event["reads"] = [item["path"] for item in step.get("inputs", [])]
        event["writes"] = [{"path": item["path"], "change": item.get("change"), "sha256": item.get("after_sha256")}
                           for item in step.get("outputs", [])]
    if receipt:
        event["trace"] = {k: receipt.get(k) for k in ("intent", "outcome", "phase", "result_summary", "ref") if receipt.get(k)}
        # Trace writes "Run <tool> for the current plan step." when nobody stated an intent: not worth reading.
        if receipt.get("intent_source") == "deterministic_fallback" or PLACEHOLDER.match(receipt.get("intent") or ""):
            event["trace"].pop("intent", None)
    event["media"] = [note_media(media, item, "returned", call) for item in state.get("content") or []
                      if isinstance(item, dict) and item.get("type") == "file"]
    recorded = (screen or {}).get("steps", {}).get(step_of(part) or "")
    if recorded:
        event["screen"] = recorded
    return event


def step_of(part):
    """The GUI step id a visual-sandbox result names (its note's step.id), if any."""
    output = (part.get("state") or {}).get("output")
    if isinstance(output, str) and output.startswith("{"):
        try:
            output = json.loads(output)
        except ValueError:
            return None
    step = output.get("step") if isinstance(output, dict) else None
    return step.get("id") if isinstance(step, dict) and isinstance(step.get("id"), str) else None


def frame_path(frame):
    return frame.get("path") if isinstance(frame, dict) and frame.get("path") and os.path.exists(frame["path"]) else None


def load_screen(session, steps, missing):
    """The screen journal's record of this session's GUI steps (intent, expectation, what changed, before / during /
    after frames by absolute path and sha256) and of every change the agent screen recorded on those sandboxes while
    the session used them (who caused it: the agent's step, the user, the app). Read-only; only looked for when the
    session has GUI steps."""
    if not steps:
        return {}
    db = SCREEN / "journal.db"
    if not db.exists():
        missing.append(f"screen journal: none at {db}")
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        marks = ",".join("?" * len(steps))
        rows = con.execute(f"SELECT t, kind, source, owner, actor, step, data FROM event WHERE kind = 'step' AND "
                           f"(session = ? OR step IN ({marks})) ORDER BY t", (session, *steps)).fetchall()
        owners = sorted({r[3] for r in rows if r[3]})
        others = []
        if rows and owners:
            others = con.execute(f"SELECT t, kind, source, owner, actor, step, data FROM event WHERE kind != 'step' AND "
                                 f"owner IN ({','.join('?' * len(owners))}) AND t BETWEEN ? AND ? ORDER BY t",
                                 (*owners, rows[0][0] - 5, rows[-1][0] + 120)).fetchall()
        con.close()
    except sqlite3.Error as err:
        missing.append(f"screen journal unreadable: {db} ({err})")
        return {}
    load = lambda r: {"at": int(r[0] * 1000), "kind": r[1], "source": r[2], "owner": r[3], "actor": r[4], "step": r[5],
                      **json.loads(r[6])}
    events = [load(r) for r in others]
    found = {}
    for r in rows:
        e = load(r)
        frames = e.get("frames") or {}
        found[e["step"]] = {
            "step": e["step"], "owner": e["owner"], "tool": e.get("tool"), "intent": e.get("intent"), "expect": e.get("expect"),
            "changed_share": (e.get("changed") or {}).get("share"), "changed": (e.get("changed") or {}).get("boxes", [])[:6],
            "before": frame_path(frames.get("before")), "after": frame_path(frames.get("after")),
            "before_sha256": (frames.get("before") or {}).get("sha256"), "after_sha256": (frames.get("after") or {}).get("sha256"),
            "during": [frame_path(f) for f in frames.get("during") or [] if frame_path(f)],
            "seen_by_user": [frame_path((c.get("frames") or {}).get("context")) for c in events
                             if c.get("step") == e["step"] and c["kind"] == "change" and frame_path((c.get("frames") or {}).get("context"))][:3],
            "error": (e.get("error") or {}).get("code")}
    return {"steps": found, "events": events}


def screen_summary(screen):
    """What happened on the session's GUI screens besides its own steps: the user's take-overs and hand-backs, the
    changes the user or the app made, and inputs refused while the user held a sandbox."""
    events = (screen or {}).get("events") or []
    return {"steps": len((screen or {}).get("steps") or {}),
            "control": [{"at": e["at"], "owner": e["owner"], "mode": e.get("mode"), "by": e.get("by"), "reason": e.get("reason")}
                        for e in events if e["kind"] == "control"],
            "refused": [{"at": e["at"], "owner": e["owner"], "tool": e.get("tool"), "intent": e.get("intent")}
                        for e in events if e["kind"] == "refused"],
            "changes": {actor: sum(1 for e in events if e["kind"] == "change" and e.get("actor") == actor)
                        for actor in ("agent", "human", "app")}} if screen else None


def note_media(index, item, role, origin):
    """A file a message carried: its sha256 (from its bytes when inline), where the host archive keeps it, and size."""
    uri, mime = item.get("uri", ""), item.get("mime", "")
    record = {"name": item.get("name") or item.get("filename"), "mime": mime, "role": role, "origin": origin}
    if uri.startswith("data:") and ";base64," in uri:
        data = base64.b64decode(uri.split(";base64,", 1)[1])
        record.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        record["archive"] = archived(record["sha256"])
        size = pixel_size(data) if mime.startswith("image/") else None
        if size:
            record["size"] = size
        record["_thumb"] = thumbnail(data) if mime.startswith("image/") else None
    else:
        record["uri"] = uri
    key = record.get("sha256") or uri
    if key in index:
        index[key]["seen"].append(origin)
    else:
        index[key] = {**{k: v for k, v in record.items() if k != "_thumb"}, "seen": [origin], "_thumb": record.get("_thumb")}
    return {k: v for k, v in record.items() if k != "_thumb"}


def archived(sha256):
    found = glob.glob(str(ARCHIVE / f"{sha256}.*"))
    return found[0] if found else None


def handle_path(handle):
    """A `media:<12hex>` handle (what Trace and Core name archived files by) as the archived file's absolute path."""
    if not isinstance(handle, str) or not handle.startswith("media:"):
        return None
    found = glob.glob(str(ARCHIVE / f"{handle[6:]}*"))
    return found[0] if len(found) == 1 else None


def file_thumb(path):
    try:
        with open(path, "rb") as f:
            return thumbnail(f.read())
    except OSError:
        return None


def pixel_size(data):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            return list(image.size)
    except Exception:
        return None


def thumbnail(data):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGB")
            image.thumbnail((THUMB, THUMB))
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=70)
            return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def load_export(session, missing):
    # Into a file, not a pipe: before CLI 5.23 a pipe received only the first 256 KiB of the export.
    try:
        with tempfile.TemporaryFile() as out:
            subprocess.run(["opencode", "session", "export", session], stdout=out, stderr=subprocess.DEVNULL,
                           timeout=300, check=True)
            out.seek(0)
            return json.load(out)
    except (OSError, subprocess.SubprocessError, ValueError) as err:
        missing.append(f"session messages: opencode session export failed ({type(err).__name__})")
        return {}


def load_journal(session, missing):
    """Each call of this session: its step's end state, duration and the files it read and wrote."""
    rows = []
    for name in sorted(glob.glob(str(JOURNAL / "journal-*"))):
        try:
            with open(name, encoding="utf-8") as handle:
                rows.extend(json.loads(line) for line in handle if line.strip())
        except (OSError, ValueError):
            missing.append(f"execution journal segment unreadable: {name}")
    if not rows:
        missing.append(f"execution journal: no segments under {JOURNAL}")
    steps = {r["step_id"]: {"call": r.get("call_id"), "inputs": {}, "outputs": {}} for r in rows
             if r.get("session_id") == session and r.get("state") == "RUNNING" and r.get("step_id")}
    for row in rows:
        step = steps.get(row.get("step_id"))
        if not step or row.get("state") not in END_STATES:
            continue
        step["state"] = row["state"]
        step["duration_ms"] = row.get("duration_ms", step.get("duration_ms"))
        if row.get("error"):
            step["error_code"] = row["error"]
        refs = row.get("refs") or {}
        if refs.get("checkpoint"):
            step["checkpoint"] = refs["checkpoint"]
        if refs.get("transaction"):
            step["transaction"] = refs["transaction"]
        for item in (row.get("inputs") or {}).get("files", []):
            step["inputs"][item["path"]] = item
        for item in (row.get("outputs") or {}).get("files", []):
            step["outputs"][item["path"]] = item
    return {s["call"]: {**s, "inputs": list(s["inputs"].values()), "outputs": list(s["outputs"].values())}
            for s in steps.values() if s.get("call")}


def load_trace(directory, session, missing):
    """Trace's ledger for this conversation: objective, phases, each call's receipt, goals and references."""
    empty = {"ledger": None, "receipts": {}, "phases": [], "goals": [], "references": []}
    if not directory:
        return empty
    # Trace names the ledger by the workspace's realpath (a symlinked directory names the same ledger).
    path = TRACE / hashlib.sha256(os.path.realpath(directory).encode()).hexdigest() / hashlib.sha256(session.encode()).hexdigest() / "ledger.sqlite"
    if not path.exists():
        missing.append(f"Trace ledger: none at {path}")
        return empty
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        tables = {row[0] for row in con.execute("select name from sqlite_master where type='table'")}
        rows = lambda sql: [json.loads(r[0]) for r in con.execute(sql)]
        ledger = rows("select json from ledger")[0] if "ledger" in tables else None
        receipts = {r.get("tool_call_id"): r for r in rows("select json from receipts order by seq")} if "receipts" in tables else {}
        phases = []
        for checkpoint in rows("select json from checkpoints order by seq") if "checkpoints" in tables else []:
            if not phases or phases[-1]["phase"] != checkpoint.get("phase"):
                phases.append({"phase": checkpoint.get("phase"), "at": checkpoint.get("created_at"),
                               "checkpoint": checkpoint.get("checkpoint_id"), "reason": checkpoint.get("reason")})
        goals = rows("select json from goals order by seq") if "goals" in tables else []
        references = [with_paths(ref) for ref in rows("select json from refs")] if "refs" in tables else []
        con.close()
        return {"ledger": slim_ledger(ledger), "receipts": receipts, "phases": phases, "goals": goals, "references": references}
    except (sqlite3.Error, ValueError, IndexError) as err:
        missing.append(f"Trace ledger unreadable: {path} ({err})")
        return empty


def with_paths(ref):
    """A reference and its live anchors with each media handle resolved to the archived file's absolute path."""
    anchors = [{**a, "media_path": handle_path(a.get("media"))} for a in ref.get("anchors") or [] if not a.get("removed_at")]
    return {**ref, "media_path": handle_path(ref.get("media")), "anchors": anchors}


def slim_ledger(ledger):
    if not ledger:
        return None
    keep = ("objective", "acceptance_criteria", "constraints", "current_phase", "progress_state", "verified_facts",
            "unresolved_questions", "blockers", "do_not_repeat", "current_next_action", "completed_milestones")
    return {k: ledger.get(k) for k in keep if ledger.get(k) not in (None, [], "")}


def args_summary(value):
    if not isinstance(value, dict):
        return ""
    for key in SUBJECT:
        if isinstance(value.get(key), str) and value[key].strip():
            return first_line(value[key], 100)
    for key, item in value.items():
        if isinstance(item, (str, int, float, bool)) and str(item).strip() and not key.endswith(("id", "_id", "sha256")):
            return f"{key.replace('_', ' ')} {first_line(str(item), 80)}"
    return ""


def first_line(text, cap=160):
    lines = [line for line in str(text).splitlines() if line.strip()]
    line = (lines[0] if lines else "").strip()
    more = f" … ({len(lines)} lines)" if len(lines) > 1 else ""
    return (line[:cap] + "…" if len(line) > cap else line) + more


def model_name(message):
    model = message.get("model") or {}
    return f"{model.get('providerID', '')}/{model.get('id', '')}".strip("/")


def clock(ms):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ms / 1000)) if isinstance(ms, (int, float)) else "--"


def markdown(path):
    """The path as a person or an agent reads it after the context is gone."""
    t, lines = path["time"], []
    lines += [f"# 来时路 · {path.get('title') or path['session']}", "",
              f"会话 `{path['session']}` · 工作区 `{path['directory']}` · {clock(t.get('created'))} → {clock(t.get('updated'))}"
              f" · 事件 {len(path['events'])} · 文件 {len(path['files'])} · 媒体 {len(path['media'])}", ""]
    if path["missing"]:
        lines += ["> 未能读取：" + "；".join(path["missing"]), ""]
    ledger = path["objective"] or {}
    if ledger:
        lines += ["## 目标与差距", ""]
        for key, label in (("objective", "目标"), ("progress_state", "进度"), ("current_phase", "阶段"),
                           ("current_next_action", "下一步")):
            if ledger.get(key):
                lines.append(f"- **{label}**：{ledger[key]}")
        for key, label in (("acceptance_criteria", "验收标准"), ("verified_facts", "已核实"), ("blockers", "阻塞"),
                           ("unresolved_questions", "未决问题"), ("do_not_repeat", "不要重复")):
            for item in ledger.get(key) or []:
                lines.append(f"- {label}：{item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)[:300]}")
        lines.append("")
    if path["goals"]:
        lines += ["## 可验证目标", "", "| 目标 | 状态 | 度量 | 发现 |", "|---|---|---|---|"]
        for goal in path["goals"]:
            measure = goal.get("measure") or {}
            found = "; ".join(f"{f.get('where', '')} {f.get('what', '')}".strip() for f in goal.get("findings") or [])
            lines.append(f"| {goal.get('title') or goal.get('key')} | {goal.get('status')} | "
                         f"{measure.get('metric', '')} {measure.get('value', '')} | {found[:200]} |")
        lines.append("")
    if path["references"]:
        lines += ["## 参考与关键时刻", ""]
        for ref in path["references"]:
            where = ref.get("media_path") or ref.get("media") or ""
            lines.append(f"- `{ref.get('ref')}` {ref.get('title') or ''} · {ref.get('kind', '')} {ref.get('mime', '')} · "
                         f"sha256 `{ref.get('sha256', '')}` · `{where}` · 来自 `{((ref.get('origin') or {}).get('path')) or ''}`")
            for anchor in ref.get("anchors") or []:
                excerpt = anchor.get("media_path") or anchor.get("media") or ""
                lines.append(f"  - `{ref.get('ref')}#{anchor.get('fragment', '')}` {anchor.get('note') or ''}"
                             f"{' · 摘录 `' + excerpt + '`' if excerpt else ''}{' sha256 `' + anchor['sha256'] + '`' if anchor.get('sha256') else ''}")
        lines.append("")
    if path["phases"]:
        lines += ["## 阶段", ""] + [f"- {p['at'] or ''} → **{p['phase']}**（{p['checkpoint']}，{p.get('reason') or ''}）"
                                    for p in path["phases"]] + [""]
    lines += ["## 时间线", ""]
    turn = 0
    for event in path["events"]:
        if event["kind"] == "user":
            turn += 1
            lines += [f"### {turn}. 用户 · {clock(event['at'])}", "", quote(event["text"], 1200)]
            lines += [media_line(m) for m in event["media"]]
            lines.append("")
        elif event["kind"] == "assistant":
            lines += [f"**助手**（{event.get('model', '')}）：{first_line(event['text'], 400)}", ""]
        else:
            mark = "✗" if event.get("status") == "error" or event.get("state") == "FAILED" else "✓"
            took = f" · {event['duration_ms'] / 1000:.1f}s" if isinstance(event.get("duration_ms"), (int, float)) else ""
            lines.append(f"- {mark} `{event['tool']}` {event['summary']}{took}")
            trace = event.get("trace") or {}
            if trace.get("result_summary") or trace.get("intent"):
                said = f"{trace['intent']} → " if trace.get("intent") else ""
                lines.append(f"  - Trace {trace.get('ref', '')}：{said}{trace.get('outcome', '')}"
                             f"{'：' + first_line(trace['result_summary'], 300) if trace.get('result_summary') else ''}")
            if event.get("error"):
                lines.append(f"  - 错误：{event['error']}")
            if event.get("screen"):
                sc = event["screen"]
                share = f"{sc['changed_share'] * 100:.1f}%" if isinstance(sc.get("changed_share"), (int, float)) else "?"
                lines.append(f"  - 屏幕步骤 `{sc['step']}`：{sc.get('intent') or '（未说明意图）'}"
                             f"{' → 期望 ' + sc['expect'] if sc.get('expect') else ''} · 变化 {share}"
                             f"{'（' + str(len(sc['changed'])) + ' 处）' if sc.get('changed') else ''}"
                             f"{' · ' + sc['error'] if sc.get('error') else ''}")
                lines.append(f"    - 前 `{sc.get('before') or '?'}` → 后 `{sc.get('after') or '?'}` · 过程 {len(sc.get('during') or [])} 帧"
                             f"{' · 用户所见 `' + sc['seen_by_user'][0] + '`' if sc.get('seen_by_user') else ''}")
            for item in event.get("writes", []):
                lines.append(f"  - 写入 `{item['path']}`（{item.get('change') or ''} sha256 `{item.get('sha256') or '?'}`）")
            if event.get("checkpoint"):
                lines.append(f"  - 可回退：checkpoint `{event['checkpoint']}`")
            lines += ["  " + media_line(m) for m in event.get("media", [])]
    screen = path.get("screen")
    if screen:
        changes = screen.get("changes") or {}
        lines += ["", "## 屏幕：步骤、接管与变化（screen journal）", "",
                  f"- GUI 步骤 {screen['steps']} 个；agent 屏幕记录到的变化：agent {changes.get('agent', 0)} · 用户 "
                  f"{changes.get('human', 0)} · 应用自身 {changes.get('app', 0)}"]
        for c in screen.get("control") or []:
            lines.append(f"- {clock(c['at'])} `{c['owner']}` 控制权 → {c.get('mode')}（{c.get('by')}）"
                         f"{'：' + c['reason'] if c.get('reason') else ''}")
        for r in screen.get("refused") or []:
            lines.append(f"- {clock(r['at'])} `{r['owner']}` 用户持有时被拒绝的输入：{r.get('tool')} {r.get('intent') or ''}")
    lines += ["", "## 产物与文件（按绝对路径）", "", "| 文件 | 最后写入 sha256 | 写入次数 | 读取次数 |", "|---|---|---|---|"]
    for item in path["files"]:
        last = item["writes"][-1] if item["writes"] else {}
        lines.append(f"| `{item['path']}` | `{last.get('sha256') or ''}` | {len(item['writes'])} | {len(item['reads'])} |")
    lines += ["", "## 媒体索引", "", "| 名称 | 类型 | 尺寸 | sha256 | 存档绝对路径 |", "|---|---|---|---|---|"]
    for item in path["media"]:
        size = "×".join(map(str, item["size"])) if item.get("size") else ""
        lines.append(f"| {item.get('name') or ''} | {item.get('mime')} | {size} | `{item.get('sha256') or ''}` | "
                     f"`{item.get('archive') or item.get('uri') or '未存档'}` |")
    return "\n".join(lines) + "\n"


def media_line(m):
    where = m.get("archive") or m.get("uri") or "未存档"
    size = f" {'×'.join(map(str, m['size']))}" if m.get("size") else ""
    return f"- 媒体 {m.get('role')} {m.get('mime')}{size} {m.get('name') or ''} → `{where}` sha256 `{m.get('sha256') or '?'}`"


def quote(text, cap):
    text = text if len(text) <= cap else text[:cap] + "…"
    return "\n".join("> " + line for line in text.splitlines()) or ">"


def page(path):
    """The README's content with thumbnails, for a person to look at."""
    thumbs = {m.get("sha256"): m.get("_thumb") for m in path["media"] if m.get("_thumb")}
    body = [f"<h1>来时路 · {esc(path.get('title') or path['session'])}</h1>",
            f"<p class=meta>{esc(path['session'])} · {esc(path['directory'])} · {clock(path['time'].get('created'))} → "
            f"{clock(path['time'].get('updated'))}</p>"]
    ledger = path["objective"] or {}
    if ledger.get("objective"):
        body.append(f"<section><h2>目标</h2><p>{esc(ledger['objective'])}</p>"
                    f"<p class=meta>{esc(ledger.get('progress_state', ''))} · {esc(ledger.get('current_phase', ''))}</p></section>")
    if path["goals"]:
        rows = "".join(f"<tr><td>{esc(g.get('title') or g.get('key'))}</td><td class='{esc(str(g.get('status', '')).lower())}'>"
                       f"{esc(g.get('status', ''))}</td><td>{esc(' '.join(str((g.get('measure') or {}).get(k, '')) for k in ('metric', 'value')))}</td>"
                       f"<td>{esc('; '.join((f.get('where', '') + ' ' + f.get('what', '')).strip() for f in g.get('findings') or [])[:300])}</td></tr>"
                       for g in path["goals"])
        body.append(f"<section><h2>可验证目标</h2><table><tr><th>目标</th><th>状态</th><th>度量</th><th>发现</th></tr>{rows}</table></section>")
    if path["references"]:
        items = []
        for ref in path["references"]:
            anchors = "".join(f"<li><code>{esc(ref.get('ref'))}#{esc(a.get('fragment', ''))}</code> {esc(a.get('note') or '')}"
                              f"{' · <a href=' + chr(39) + 'file://' + esc(a['media_path']) + chr(39) + '>摘录</a>' if a.get('media_path') else ''}</li>"
                              for a in ref.get("anchors") or [])
            link = f" · <a href='file://{esc(ref['media_path'])}'>原件</a>" if ref.get("media_path") else ""
            items.append(f"<li><code>{esc(ref.get('ref'))}</code> {esc(ref.get('title') or '')} <span class=meta>{esc(ref.get('mime', ''))} "
                         f"{esc(ref.get('sha256', ''))}</span>{link}{'<ul>' + anchors + '</ul>' if anchors else ''}</li>")
        body.append(f"<section><h2>参考与关键时刻</h2><ul>{''.join(items)}</ul></section>")
    body.append("<section><h2>时间线</h2>")
    for event in path["events"]:
        if event["kind"] == "user":
            body.append(f"<div class=user><b>用户</b> <span class=meta>{clock(event['at'])}</span><pre>{esc(event['text'][:2000])}</pre></div>")
        elif event["kind"] == "assistant":
            body.append(f"<div class=assistant>{esc(first_line(event['text'], 500))}</div>")
        else:
            bad = event.get("status") == "error" or event.get("state") == "FAILED"
            trace = (event.get("trace") or {}).get("result_summary")
            images = "".join(
                f"<a href='file://{esc(m.get('archive') or '')}' title='{esc(m.get('sha256') or '')}'>"
                f"<img src='data:image/jpeg;base64,{thumbs[m['sha256']]}'></a>"
                for m in event.get("media", []) if m.get("sha256") in thumbs)
            writes = "".join(f"<li><code>{esc(w['path'])}</code> <span class=meta>{esc(w.get('sha256') or '')}</span></li>"
                             for w in event.get("writes", []))
            sc = event.get("screen") or {}
            if sc:
                frames = [(label, sc.get(key)) for label, key in (("前", "before"), ("后", "after")) if sc.get(key)]
                shots = "".join(f"<a href='file://{esc(p)}' title='{esc(label)}'><img src='data:image/jpeg;base64,{thumb}'></a>"
                                for label, p in frames for thumb in [file_thumb(p)] if thumb)
                share = f"{sc['changed_share'] * 100:.1f}%" if isinstance(sc.get("changed_share"), (int, float)) else "?"
                images += (f"<div class=meta>屏幕步骤 {esc(sc['step'])}：{esc(sc.get('intent') or '')}"
                           f"{' → ' + esc(sc['expect']) if sc.get('expect') else ''} · 变化 {share}</div>{shots}")
            body.append(f"<div class='call{' bad' if bad else ''}'><code>{esc(event['tool'])}</code> {esc(event['summary'])}"
                        f"{'<div class=meta>' + esc(first_line(trace, 300)) + '</div>' if trace else ''}"
                        f"{'<div class=err>' + esc(event['error']) + '</div>' if event.get('error') else ''}"
                        f"{'<ul>' + writes + '</ul>' if writes else ''}{'<div class=imgs>' + images + '</div>' if images else ''}</div>")
    body.append("</section>")
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>来时路 · {esc(path.get('title') or path['session'])}</title><style>{STYLE}</style><main>{''.join(body)}</main>")


STYLE = """:root{--bg:#fff;--fg:#1d1d1f;--muted:#6e6e73;--line:#e5e5ea;--bad:#c62828;--card:#f6f6f8}
@media (prefers-color-scheme:dark){:root{--bg:#121214;--fg:#ececf0;--muted:#9a9aa2;--line:#2a2a30;--bad:#ef7070;--card:#1b1b1f}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.55 system-ui,sans-serif}main{max-width:980px;margin:0 auto;padding:24px 16px}
h1{font-size:22px}h2{font-size:17px;margin-top:28px}.meta{color:var(--muted);font-size:12px}pre{white-space:pre-wrap;margin:6px 0}
.user{border-left:3px solid var(--fg);padding:6px 12px;margin:18px 0;background:var(--card)}.assistant{margin:10px 0}
.call{border-left:2px solid var(--line);padding:4px 12px;margin:6px 0}.call.bad{border-color:var(--bad)}.err{color:var(--bad)}
.imgs img{max-width:240px;margin:6px 6px 0 0;border:1px solid var(--line);border-radius:4px}code{font-size:12.5px}ul{margin:4px 0}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--line);padding:4px 8px;text-align:left;vertical-align:top}
.pass{color:#2e7d32}.fail,.stale,.unmeasured{color:var(--bad)}"""


def esc(value):
    return html.escape(str(value), quote=True)


if __name__ == "__main__":
    sys.exit(main())
