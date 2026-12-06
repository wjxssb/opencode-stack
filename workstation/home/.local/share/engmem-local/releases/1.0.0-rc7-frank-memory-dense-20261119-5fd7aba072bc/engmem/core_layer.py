"""L3: a small stable index of what lasts, a person's preferences, conventions and standing decisions, for every request's prefix.

  engmem --config <bank config.json> core-build [--force]

Every line is a user's own words from a canonical record, with that record's id. A model only chooses which statements last and which
topic each is about: it writes nothing that is shown. Two statements on one topic: the newer stands, the older is kept on record as what
it replaced. The file changes only when an entry does, and rendered bytes depend on nothing else, so the prompt cache it sits in holds
from one build to the next. A read checks every line against the store again, so a deleted source is gone at once, not at the next build.
"""
from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
import re
import time
import urllib.request

from . import config as C
from .store import scope_key

log = logging.getLogger("engmem.core")
SCHEMA = "engmem.core-layer/1"
MAX_ENTRY_CHARS = 280
MAX_ENTRIES = 40
BATCH = 40
MIN_STATEMENT = 8
CUES = re.compile(r"\b(?:always|never|from now on|must|must not|prefer|don't|do not|please (?:always|never|don't)|remember|by default|make sure|i want|i like|i hate)\b"
                  r"|以后|今后|永远|总是|一律|不要|不许|禁止|别再|必须|务必|记住|约定|规则|偏好|默认|我喜欢|我不喜欢|我希望", re.IGNORECASE)
SELECT = ("Below are numbered statements a person made to a coding assistant. Choose only those that state something lasting about how they want work done, "
          "a preference, a convention or a standing decision, that will still apply to future unrelated work. Not a task, a request about this moment, a question or a "
          "report. Give each a short stable topic name in English, reusing a name from KNOWN TOPICS when it is the same topic. Output only JSON: "
          '[{"n": <number>, "topic": "<topic>"}]. Output [] if none.')


def _standing(store, evidence_id):
    """The record, unless it or its session has since been deleted or kept out."""
    record = store.get(evidence_id)
    if not record or record.get("privacy", {}).get("excluded"):
        return None
    return None if store.tombstoned([evidence_id, "session:" + str(record.get("canonical_session_id"))]) else record


def settle(store, entries):
    """Entries as the store stands now. A deleted statement leaves here, the file included: the newest one it replaced that still stands takes its place."""
    out = []
    for entry in entries:
        replaced = {evidence_id: record for evidence_id in entry["replaced"] if (record := _standing(store, evidence_id))}
        if _standing(store, entry["source"]):
            out.append({**entry, "replaced": sorted(replaced)})
        elif replaced:
            source = max(replaced, key=lambda evidence_id: replaced[evidence_id].get("event_time") or "")
            out.append({**entry, "source": source, "text": " ".join(replaced[source]["content"].split()), "time": replaced[source].get("event_time") or "",
                        "replaced": sorted(set(replaced) - {source})})
    return out


def candidates(store, scope, after=0.0):
    """(evidence id, statement, event time) of this scope's user statements that may last, oldest first."""
    from .canonical import validate
    key = scope_key(scope)
    out = []
    rows = store.q("SELECT evidence_id,record_json,event_time FROM evidence WHERE evidence_class='USER_STATEMENT' AND scope_key=? ORDER BY event_time", (key,))
    for evidence_id, raw, event_time in rows:
        record = json.loads(raw)
        text = record.get("content")
        if (not isinstance(text, str) or not MIN_STATEMENT <= len(text) <= MAX_ENTRY_CHARS or not record.get("independent") or record.get("memory_origin")
                or record.get("synthetic") or not CUES.search(text) or not _standing(store, evidence_id)):
            continue
        out.append((evidence_id, " ".join(text.split()), event_time or ""))
    return out


def _path(cfg, scope):
    return C.state_path(cfg, "core", scope_key(scope) + ".json")


def load(cfg, scope):
    try:
        value = json.loads(_path(cfg, scope).read_text())
    except (OSError, ValueError):
        return {"schema": SCHEMA, "entries": [], "seen": 0}
    return value if value.get("schema") == SCHEMA else {"schema": SCHEMA, "entries": [], "seen": 0}


def render(entries):
    """The exact text a request carries: sorted by topic, nothing that changes between builds."""
    if not entries:
        return ""
    lines = [f"[{entry['source'][3:15]}] {entry['topic']}: {entry['text']}" for entry in sorted(entries, key=lambda entry: entry["topic"])]
    return "What this person has said lasts (their own words, each with its source; recall that id for the record; their latest instruction and live checks win):\n" + "\n".join(lines)


def merge(entries, chosen):
    """``chosen``: (topic, evidence id, statement, event time). The newest statement on a topic stands; what it replaced stays on record."""
    by_topic = {entry["topic"]: dict(entry) for entry in entries}
    for topic, evidence_id, text, event_time in chosen:
        held = by_topic.get(topic)
        if held and (held["source"] == evidence_id or held["time"] > event_time):
            if held["source"] != evidence_id and evidence_id not in held["replaced"]:
                held["replaced"] = sorted({*held["replaced"], evidence_id})
            continue
        replaced = sorted({*(held["replaced"] if held else ()), *([held["source"]] if held else ())})
        by_topic[topic] = {"topic": topic, "source": evidence_id, "text": text, "time": event_time, "replaced": replaced}
    # Over the size a prefix should hold: what was said longest ago leaves first, and is still in L0.
    kept = sorted(by_topic.values(), key=lambda entry: entry["time"], reverse=True)[:MAX_ENTRIES]
    return sorted(kept, key=lambda entry: entry["topic"])


def build(cfg, store, scope, ask, *, force=False):
    """Consider statements not looked at yet. Returns the number of entries; the file is written only if they changed."""
    held = load(cfg, scope)
    seen = 0 if force else held.get("seen") or 0
    pending = candidates(store, scope)
    fresh = [row for row in pending if row[2] and row[2] > (held.get("seen_time") or "")] if not force else pending
    chosen = []
    topics = sorted({entry["topic"] for entry in held["entries"]})
    for start in range(0, len(fresh), BATCH):
        batch = fresh[start:start + BATCH]
        prompt = "KNOWN TOPICS: " + json.dumps(topics, ensure_ascii=False) + "\nSTATEMENTS:\n" + "\n".join(f"{n}. {row[1]}" for n, row in enumerate(batch))
        for pick in _picks(ask(SELECT, prompt)):
            n = pick.get("n")
            topic = " ".join(str(pick.get("topic") or "").lower().split())[:60]
            if type(n) is int and 0 <= n < len(batch) and topic:
                evidence_id, text, event_time = batch[n]
                chosen.append((topic, evidence_id, text, event_time))
                if topic not in topics:
                    topics.append(topic)
    entries = merge(settle(store, held["entries"]), sorted(chosen, key=lambda row: row[3]))
    value = {"schema": SCHEMA, "entries": entries, "seen_time": max([held.get("seen_time") or "", *(row[2] for row in fresh)], default="")}
    changed = entries != held["entries"]
    if changed or value["seen_time"] != held.get("seen_time"):
        _write(_path(cfg, scope), value)
    return len(entries)


def _write(path, value):
    temporary = path.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=1)
    os.replace(temporary, path)


def settle_rest(cfg, store, built):
    """A scope with no admitted session left is not built again, and what it held must still leave when its sources do."""
    for path in Path(C.state_path(cfg, "core", "x")).parent.glob("*.json"):
        if path.stem in built:
            continue
        value = json.loads(path.read_text())
        entries = settle(store, value.get("entries") or [])
        if not entries:
            path.unlink()
        elif entries != value.get("entries"):
            _write(path, {**value, "entries": entries})


def _picks(answer):
    """The picks in a model's answer. No readable list is a failed call, not "none last": those statements stay unseen and are asked about again."""
    text = str(answer).strip()
    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        raise ValueError("CORE_ANSWER_UNREADABLE")
    value = json.loads(match[0])
    if not isinstance(value, list):
        raise ValueError("CORE_ANSWER_UNREADABLE")
    return [item for item in value if isinstance(item, dict)]


def live_entries(cfg, store, scope, allowed):
    """Entries whose source still stands now, by ``allowed(record)``: the store's word, on every read. A line that depends on a source
    removed since the last build is not shown; another statement on the topic takes over at the next build."""
    out = []
    for entry in load(cfg, scope)["entries"]:
        record = store.get(entry["source"])
        if record and allowed(record):
            out.append(entry)
    return out


def _ask_owner(cfg):
    """A small call through the owner's generate route, as batch work behind everyone: Core's own admission."""
    service = json.loads(Path(os.path.expanduser((cfg.get("capture") or {}).get("probe_service", "~/.local/state/opencode/service.json"))).read_text())
    authorization = "Basic " + base64.b64encode(("opencode:" + service["password"]).encode()).decode()
    pick = (cfg["llm_gate"].get("selection") or {}).get("default") or ""
    ref, _, variant = pick.partition("#")
    provider, _, model = ref.partition("/")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def ask(system, user):
        body = {"model": {"providerID": provider, "id": model, **({"variant": variant} if variant else {})},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}], "maxTokens": 2000, "temperature": 0, "controls": "advisory"}
        request = urllib.request.Request(service["url"].rstrip("/") + "/api/experimental/generate/chat", data=json.dumps(body, ensure_ascii=False).encode(),
                                         headers={"Authorization": authorization, "Content-Type": "application/json"})
        with opener.open(request, timeout=600) as response:
            return json.load(response)["data"]["message"].get("content") or ""
    return ask


def build_scopes(cfg, store, scopes, ask, *, force=False):
    """A model that cannot answer holds that scope's new statements back to the next build. It must not hold back the other scopes, or a deletion."""
    counts, failed, built = {}, {}, set()
    for scope in scopes:
        key = scope_key(scope)
        try:
            counts[key[:8]] = build(cfg, store, scope, ask, force=force)
            built.add(key)
        except (OSError, ValueError) as error:
            failed[key[:8]] = str(error)[:80] or type(error).__name__
    return counts, failed, built


def main(cfg, args):
    from .scope import Scope
    from .store import Store
    store = Store(C.state_path(cfg, "store.db"), readonly=True)
    try:
        scopes = [json.loads(raw) for raw, in store.q("SELECT DISTINCT scope_json FROM admission WHERE state='CURRENT'")]
        shaped = [Scope(**scope, project_label=scope.get("project_id", "")) for scope in scopes]
        try:
            ask = _ask_owner(cfg)
        except (OSError, ValueError, KeyError) as error:
            counts, failed, built = {}, {"*": type(error).__name__}, set()
        else:
            counts, failed, built = build_scopes(cfg, store, shaped, ask, force=getattr(args, "force", False))
        settle_rest(cfg, store, built)
        print(json.dumps({"entries": counts, "failed": failed}))
        if failed:
            raise SystemExit(1)
    finally:
        store.close()
