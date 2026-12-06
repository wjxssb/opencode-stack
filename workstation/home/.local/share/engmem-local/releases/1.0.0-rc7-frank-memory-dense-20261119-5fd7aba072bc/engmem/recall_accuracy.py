"""Recall accuracy against a live bank, read-only.

  build: questions from retained episodes of current sessions. Ground truth comes from the store, never from a model: a
         question is built from text a record holds, and its answer is every retained episode holding that text.
         Classes: zh, en (distinctive phrases of what a user said), identifier, path, error, media_name, media_handle,
         source_id, paraphrase_zh, paraphrase_en (a question the local model rewords, the answer still the store's), and
         negative (topics and identifiers verified absent from the whole corpus).
  run:   each question through Router.frame, automatic and manual. hit@1 and hit@5 by position in the frame, source
         correctness (a cited record really holds the text), answerable (the text reaches the model), negatives that come
         back with history, latency p50 and p95. Each miss says where it fell out: engine, canonical lane, relevance gate
         or packing.

usage:
  engmem --config <bank config.json> recall-accuracy build --set <set.json> [--per-class 12] [--seed 7] [--paraphrase 20]
  engmem --config <bank config.json> recall-accuracy run --set <set.json> --out <results.json> [--record <engine.json>]
  engmem --config <bank config.json> recall-accuracy run --set <set.json> --out <results.json> --replay <engine.json>

The store is opened read-only and no record, delivery or episode changes. run calls the engine's recall as the bridge does
(reads only); --record keeps its answers, and --replay measures against them with no engine and no credential: ranking,
packing and the relevance gate can then be tuned offline against identical candidates. The bridge's owner fence is not part
of the measured latency.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import random
import re
import time

from . import config as C
from .episodes import short
from .retrieval import Router, _media, terms
from .scope import Scope
from .store import Store, scope_key

_SOURCE_LINE = re.compile(r"^\[([a-f0-9]{12}) (USER_DECLARED|TOOL_REPORTED)[^\]]*\] ?(.*)$", re.M)
_CJK_RUN = re.compile(r"[一-鿿]{6,}")
_WORD = re.compile(r"[A-Za-z][A-Za-z'-]{3,}")
_IDENTIFIER = re.compile(r"\b(?:[a-z]+_[a-z0-9_]{3,}|[a-z]+[A-Z][A-Za-z0-9]{3,}|[A-Za-z_][\w]*\.(?:py|ts|tsx|mjs|js|json|md|sh|toml|yaml|service))\b")
_PATH = re.compile(r"(?<![\w.])(?:/[\w.@-]+){3,}")
_ERROR = re.compile(r"\b(?:[A-Z][a-z]+(?:Error|Exception)|[A-Z]{3,}_[A-Z_]{3,}|[a-z]+_[a-z]+_(?:failed|error|refused|denied|timeout|unavailable))\b")
_HASHY = re.compile(r"[a-f0-9]{8,}|ses_|msg_|ev_|ep_|trc_|tmp|/proc/|media-archive")
_ENGLISH_STOP = set("this that with have from what when were your will would could should there their about which these those then than "
                    "just like make made need want please continue into some more only also been being does done here they them".split())

# Topics nothing here is about. Each is verified absent before it is used, so a corpus that did discuss one drops it.
NEGATIVE_TOPICS = [
    "如何在阳台上养殖海马", "敦煌壁画颜料的矿物来源", "冰岛苔原上的驯鹿迁徙路线", "怎么腌制云南鸡枞菌", "明代青花瓷的钴料配方",
    "蒙古长调的呼吸技巧", "围棋大雪崩定式的变化", "藏羚羊的繁殖季节", "苏绣双面绣的针法", "潜水减压病的高压氧治疗",
    "sourdough hydration ratio for rye starter", "best tide tables for Patagonian kayak trips", "falconry jess knot for a red-tailed hawk",
    "tuning a Baroque theorbo in D minor", "Antarctic krill swarm density survey", "restoring a 1930s Bakelite rotary telephone",
    "beekeeping varroa mite oxalic vapor schedule", "curling stone granite from Ailsa Craig", "bonsai pine candle pruning in late spring",
    "medieval vellum palimpsest imaging", "lacrosse goalie stick stringing patterns", "Icelandic turf house roof maintenance",
]
# In this project's own domain, where common words do match: harder than topics nothing here is near.
NEGATIVE_NEAR = [
    "Kafka消费组重平衡的超时设置", "鸿蒙应用的签名证书申请", "阿里云RDS主备切换的演练", "Oracle表空间扩容的步骤", "微信小程序支付回调的验签",
    "Terraform state lock contention on DynamoDB", "Istio sidecar injection for canary traffic", "Cassandra compaction strategy tombstones",
    "Fortran COMMON block alignment warnings", "Simulink solver step size divergence", "COBOL copybook migration to Java",
    "Elasticsearch shard allocation awareness zones", "Ansible vault rekey rollback failure", "Solidity reentrancy guard audit findings",
    "PowerShell DSC configuration drift remediation", "Hadoop YARN container preemption tuning", "Erlang supervisor restart intensity crash",
    "AppleScript Numbers spreadsheet export failure",
]
NEGATIVE_IDENTIFIERS = ["frobnicate_quux_handler", "zanzibarRouteGovernor", "wombat_ledger_compactor", "/opt/quokka/etc/narwhal.conf",
                        "E_TURNIP_OVERFLOW", "kumquat_shard_rebalance"]


def _open_store(cfg, immutable=False):
    """Read-only. immutable: no lock and no -wal or -shm access at all (a snapshot of the main file, for offline tuning)."""
    if immutable:
        import sqlite3
        real = sqlite3.connect
        def connect(target, *args, **kwargs):
            if not (isinstance(target, str) and target.startswith("file:")):
                raise ValueError("read_only_connection_required")
            return real(target + "&immutable=1", *args, **kwargs)
        sqlite3.connect = connect
    return Store(C.state_path(cfg, "store.db"), readonly=True)


def _retained(store):
    """Episodes of current sessions whose current revision the engine acknowledged, with their scope."""
    rows = store.q("SELECT e.episode_id, e.session_id, e.doc_json, a.scope_json FROM episodes e JOIN admission a ON a.session_id=e.session_id "
                   "WHERE e.status='current' AND a.state='CURRENT' AND EXISTS (SELECT 1 FROM deliveries d WHERE d.document_id=e.episode_id "
                   "AND d.lane='episodes' AND d.action='retain' AND d.state='acked' AND json_extract(d.body_json,'$.metadata.revision')=e.revision) "
                   "ORDER BY e.event_time DESC")
    return [{"episode": r[0], "session": r[1], "doc": json.loads(r[2]), "scope": json.loads(r[3])} for r in rows]


def _unretained(store):
    """Current episodes the engine has not acknowledged, shaped as _retained's: only the canonical lane can find these."""
    held = {item["episode"] for item in _retained(store)}
    rows = store.q("SELECT e.episode_id, e.session_id, e.doc_json, a.scope_json FROM episodes e JOIN admission a ON a.session_id=e.session_id "
                   "WHERE e.status='current' AND a.state='CURRENT' ORDER BY e.event_time DESC")
    return [{"episode": r[0], "session": r[1], "doc": json.loads(r[2]), "scope": json.loads(r[3])} for r in rows if r[0] not in held]


def _lines(doc):
    """(short id, authority, text) of a digest's lines, without the tool name and arguments prefix of a tool line."""
    return [(m[1], m[2], m[3]) for m in _SOURCE_LINE.finditer(str(doc.get("text") or ""))]


def _english_phrase(text, rng):
    """A run of words as written: a phrase the text does not hold could never have an answer."""
    runs = [m[0] for m in re.finditer(r"[A-Za-z][A-Za-z'-]*(?: [A-Za-z][A-Za-z'-]*){4,7}", text)]
    runs = [r for r in runs if sum(w.lower() not in _ENGLISH_STOP and len(w) > 3 for w in r.split()) >= 3]
    return rng.choice(runs) if runs else None


def _candidates(item, rng):
    """(class, needle, source short id) of what one episode can be asked about."""
    out = []
    for sid, authority, text in _lines(item["doc"]):
        body = text.split(" -> ", 1)[-1] if authority == "TOOL_REPORTED" else text
        if authority == "USER_DECLARED":
            body = body[len("User: "):] if body.startswith("User: ") else body
            for run in _CJK_RUN.findall(body)[:3]:
                if not _HASHY.search(run):
                    out.append(("zh", run[:14], sid))
            phrase = _english_phrase(body, rng)
            if phrase and not _HASHY.search(phrase):
                out.append(("en", phrase, sid))
        for needle in _IDENTIFIER.findall(text):
            if not _HASHY.search(needle):
                out.append(("identifier", needle, sid))
        for needle in _PATH.findall(text):
            if not _HASHY.search(needle) and len(needle) < 120:
                out.append(("path", needle, sid))
        for needle in _ERROR.findall(body):
            out.append(("error", needle, sid))
    return out


def _question(klass, needle):
    if klass == "zh":
        return f"之前关于“{needle}”是怎么回事？"
    if klass == "en":
        return f"What did we decide earlier about {needle}?"
    if klass == "identifier":
        return f"What happened with {needle} earlier?"
    if klass == "path":
        return f"Which earlier work touched {needle}?"
    if klass == "error":
        return f"Why did {needle} happen before?"
    if klass == "media_name":
        return f"Earlier recorded image or file named {needle}: which work was it from?"
    if klass == "media_handle":
        return f"Which earlier work used the file {needle}?"
    return needle


def _media_candidates(store, item):
    out = []
    for eid in item["doc"].get("member_ids") or ():
        record = store.get(eid)
        if not record or not isinstance(record.get("content"), str):
            continue
        for entry in _media(record["content"])[1]:
            name, path = entry.get("name"), entry.get("path")
            if isinstance(name, str) and 6 <= len(name) <= 80 and not _HASHY.search(name):
                out.append(("media_name", name, short(eid)))
            match = re.search(r"([a-f0-9]{64})\.", path or "") or re.fullmatch(r"media:([a-f0-9]{12,64})", path or "")
            if match:
                out.append(("media_handle", "media:" + match[1][:12], short(eid)))
    return out


def _shared_backend(cfg):
    for route in ((cfg.get("llm_gate") or {}).get("selection") or {}).get("routes", {}).values():
        if isinstance(route.get("shared"), dict):
            return route["shared"]["backend"], route["shared"]["model"]
    raise ValueError("shared_model_route_required")


def _paraphrased(order, count, rng, cfg, ask=None):
    """Questions a person would ask, worded by the local model; their answer is still the episode the statement is from. One
    at a time, waiting for free lanes."""
    def local(statement):
        import urllib.request
        backend, model = _shared_backend(cfg)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while json.load(opener.open(backend + "/v1/load", timeout=5))["requests"]["admitted"] > 2:
            time.sleep(5)
        body = {"model": model, "temperature": 0, "max_tokens": 200, "stream": False, "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{"role": "system", "content": "A coding session's user wrote the statement below. Write the one question someone would "
                              "ask a month later trying to recall this work. Same language as the statement. Do not copy its phrases: reword everything "
                              "except proper names and identifiers. Output only the question."},
                             {"role": "user", "content": statement[:800]}]}
        request = urllib.request.Request(backend + "/v1/chat/completions", data=json.dumps(body, ensure_ascii=False).encode(),
                                         headers={"content-type": "application/json"})
        return json.load(opener.open(request, timeout=120))["choices"][0]["message"]["content"]
    ask = ask or local
    out, sessions = [], Counter()
    for item in order:
        if len(out) >= count:
            break
        lines = [(sid, text) for sid, authority, text in _lines(item["doc"]) if authority == "USER_DECLARED" and len(text) > 20]
        if not lines or sessions[item["session"]] >= 1:
            continue
        sid, text = lines[0]
        statement = text[len("User: "):] if text.startswith("User: ") else text
        question = " ".join(str(ask(statement)).split())
        if not 8 <= len(question) <= 240:
            continue
        sessions[item["session"]] += 1
        chinese = bool(re.search(r"[\u4e00-\u9fff]", statement))
        klass = "paraphrase_zh" if chinese else "paraphrase_en"
        out.append({"id": f"{klass}-{len(out) + 1:02d}", "class": klass, "query": question, "needle": None, "episodes": [item["episode"]],
                    "sessions": [item["session"]], "source": sid, "scope": item["scope"]})
    return out


def build(cfg, *, per_class=12, seed=7, store=None, immutable=False, negatives=None, paraphrase=0):
    own = store is None
    store = store or _open_store(cfg, immutable)
    rng = random.Random(seed)
    try:
        episodes = _retained(store)
        texts = {e["episode"]: str(e["doc"].get("text") or "") for e in episodes}
        members = {}
        for e in episodes:
            rows = store.q("SELECT member_ids_json FROM episodes WHERE episode_id=?", (e["episode"],))
            e["doc"]["member_ids"] = json.loads(rows[0][0]) if rows else []
            members[e["episode"]] = e["doc"]["member_ids"]
        order = list(episodes)
        rng.shuffle(order)
        pools = defaultdict(list)
        for item in order:
            for klass, needle, sid in _candidates(item, rng):
                pools[klass].append((needle, sid, item))
        media_scan = 0
        for item in order:
            if "media-archive" in texts[item["episode"]] or "[attached " in texts[item["episode"]] or "[returned " in texts[item["episode"]]:
                media_scan += 1
                for klass, needle, sid in _media_candidates(store, item):
                    pools[klass].append((needle, sid, item))
            if media_scan >= 200:
                break
        questions, seen = [], set()
        for klass in ("zh", "en", "identifier", "path", "error", "media_name", "media_handle"):
            taken, sessions = 0, Counter()
            for needle, sid, item in pools[klass]:
                if taken >= per_class:
                    break
                if needle in seen or sessions[item["session"]] >= 2:
                    continue
                # Its answer is every retained episode holding this text; text everywhere identifies nothing.
                lowered = needle.lower()
                holders = [e for e, text in texts.items() if lowered in text.lower()]
                if klass.startswith("media"):
                    holders = sorted(set(holders) | {item["episode"]})
                if not holders or len(holders) > 5:
                    continue
                seen.add(needle)
                sessions[item["session"]] += 1
                taken += 1
                questions.append({"id": f"{klass}-{taken:02d}", "class": klass, "query": _question(klass, needle), "needle": needle,
                                  "episodes": holders, "sessions": sorted({e["session"] for e in episodes if e["episode"] in holders}),
                                  "source": sid, "scope": item["scope"]})
        questions.extend(_paraphrased(order, paraphrase, rng, cfg) if paraphrase else [])
        # What a person can ask of work the engine does not hold: the denominator retained questions cannot show.
        waiting = _unretained(store)
        rng.shuffle(waiting)
        current = {e["episode"]: str(e["doc"].get("text") or "").lower() for e in [*episodes, *waiting]}
        taken, sessions = 0, Counter()
        for item in waiting:
            if taken >= per_class * 2:
                break
            for klass, needle, sid in _candidates(item, rng):
                if needle in seen or sessions[item["session"]] >= 2:
                    continue
                holders = [e for e, text in current.items() if needle.lower() in text]
                if not holders or len(holders) > 5 or set(holders) & set(texts):
                    continue
                seen.add(needle)
                sessions[item["session"]] += 1
                taken += 1
                questions.append({"id": f"unretained-{taken:02d}", "class": "unretained", "asked_as": klass, "query": _question(klass, needle), "needle": needle,
                                  "episodes": holders, "sessions": [item["session"]], "source": sid, "scope": item["scope"]})
                break
        for question in _paraphrased(waiting, paraphrase // 3, rng, cfg) if paraphrase else []:
            questions.append({**question, "id": question["id"].replace("paraphrase", "unretained_paraphrase"), "class": "unretained_paraphrase"})
        # A cited short id leads to its record.
        taken = 0
        for item in order:
            lines = _lines(item["doc"])
            if lines and taken < min(per_class, 6):
                taken += 1
                # Only a manual recall takes a query that is an id: an automatic one of a single term is chatter, by design.
                questions.append({"id": f"source_id-{taken:02d}", "class": "source_id", "modes": ["manual"], "query": lines[0][0], "needle": None,
                                  "episodes": [item["episode"]], "sessions": [item["session"]], "source": lines[0][0], "scope": item["scope"]})
        corpus = "\n".join(texts.values()).lower()
        # Negative questions are asked of the scope with the most episodes: the one most likely to confuse.
        scopes = Counter(json.dumps(e["scope"], sort_keys=True) for e in episodes)
        scope = json.loads(scopes.most_common(1)[0][0]) if scopes else {}
        all_corpus = "\n".join(str(r[0]) for r in store.q("SELECT doc_json FROM episodes")).lower()
        taken = 0
        for topic in [*(negatives or [*NEGATIVE_TOPICS, *NEGATIVE_NEAR]), *NEGATIVE_IDENTIFIERS]:
            key = topic.lower()
            distinctive = (key.split()[:1] if topic in NEGATIVE_NEAR and " " in key else
                           [key] if " " not in key and not re.search(r"[一-鿿]", key) else
                           [key[:6]] if re.search(r"[一-鿿]", key) else [w for w in key.split() if len(w) > 6][:2])
            if any(part in all_corpus or part in corpus for part in distinctive):
                continue
            taken += 1
            is_id = topic in NEGATIVE_IDENTIFIERS
            query = (f"What happened with {topic} earlier?" if is_id else (f"之前关于{topic}的结论是什么？" if re.search(r"[一-鿿]", topic)
                     else f"What did we conclude earlier about {topic}?"))
            questions.append({"id": f"negative-{taken:02d}", "class": "negative", "query": query, "needle": topic, "episodes": [], "sessions": [],
                              "source": None, "scope": scope})
        return {"schema": "engmem.recall-accuracy-set/2", "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seed": seed,
                "retained_episodes": len(episodes), "questions": questions, "by_class": dict(Counter(q["class"] for q in questions))}
    finally:
        if own:
            store.close()


class Recording:
    """The engine, its recall answers kept per request."""

    def __init__(self, engine, answers=None):
        self.engine, self.answers = engine, {} if answers is None else answers

    @staticmethod
    def key(path, body):
        return json.dumps([path, (body or {}).get("query"), (body or {}).get("max_tokens"), "temporal_window" in (body or {})], ensure_ascii=False)

    def request(self, method, path, body=None, **kwargs):
        status, answer = self.engine.request(method, path, body, **kwargs)
        self.answers[self.key(path, body)] = [status, answer]
        return status, answer


class Replay:
    """Recorded recall answers: an unrecorded request finds nothing, as an empty bank would answer."""

    def __init__(self, answers):
        self.answers, self.calls, self.missing = answers, 0, 0

    def request(self, method, path, body=None, **kwargs):
        self.calls += 1
        found = self.answers.get(Recording.key(path, body))
        if found is None:
            self.missing += 1
            return 200, {"results": []}
        return found[0], found[1]


def _quantile(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(len(values) * q))], 1) if values else None


NEEDLE_CLASSES = ("zh", "en", "identifier", "path", "error", "media_name", "unretained")


def _as_adapted(line):
    """A line's text as an automatic frame reaches the model: the adapter moves the fixed outcome text out of it and then
    caps it (plugin toolOutcome, FRAME_LIMITS)."""
    text = str(line.get("text") or "")
    outcome = line.get("tool_observation")
    if isinstance(outcome, dict):
        fixed = (f"reported={outcome.get('reported_status')} assessment={outcome.get('assessment')} reason={str(outcome.get('reason', ''))[:300]}"
                 "; task_success=NOT_PROVEN; historical tool report. ")
        text = text.replace(fixed, "", 1)
    return text[:480]


def _judge(question, frame, mode="manual", holders=()):
    items = frame.get("relevant_history") or []
    ids = [i.get("episode_id") for i in items]
    expected = set(question["episodes"]) | set(holders)
    # A line an exact lookup shows that holds what was asked is the answer, whichever turn it belongs to, closed or not.
    asked = (question.get("needle") or "").lower()
    def answers(n, eid):
        if eid in expected:
            return True
        return bool(items[n].get("exact") and asked and asked in json.dumps(items[n].get("lines"), ensure_ascii=False).lower())
    rank = next((n + 1 for n, eid in enumerate(ids) if answers(n, eid)), None)
    hit = items[rank - 1] if rank else None
    needle = (question.get("needle") or "")
    lines = hit.get("lines", []) if hit else []
    shown = [{**line, "text": _as_adapted(line)} for line in lines] if mode == "auto" else lines
    text = json.dumps(shown, ensure_ascii=False).lower()
    answerable = bool(hit) and (not needle or needle.lower() in text or (question["class"] == "media_handle" and needle in text))
    wanted_source = question.get("source")
    cited = {line.get("id") for line in lines}
    in_scope = all(s.get("scope") == question["scope"] for s in frame.get("sources", []) if s.get("scope"))
    other = sum(len(frame.get(section) or []) for section in ("current_facts", "verified_procedures", "current_code_context", "documentation"))
    judged = [(item.get("retrieval") or {}).get("rerank") for item in items]
    return {"rank": rank, "items": len(items), "other_items": other, "answerable": answerable, "confidence": frame.get("source_match"),
            "top_rerank": max((score for score in judged if score is not None), default=None),
            "source_ok": bool(hit) and (wanted_source in cited or answerable) and bool(cited) and in_scope,
            "right_session": bool(hit) and hit.get("session") in question["sessions"],
            "status": frame.get("status"), "tokens": (frame.get("budget") or {}).get("frame_tokens")}


def _where_lost(router, question, scope, mode):
    """A miss: did the engine or the lane offer it at all, and what happened after."""
    expected = set(question["episodes"])
    out = {"engine": False, "canonical": False}
    try:
        out["engine"] = any(e["episode_id"] in expected for e in router.history(scope, question["query"], lanes=("episodes",), automatic=mode == "auto"))
    except Exception as exc:
        out["engine_error"] = type(exc).__name__
    try:
        out["canonical"] = any(e["episode_id"] in expected for e in router.canonical_history(scope, question["query"]))
    except Exception as exc:
        out["canonical_error"] = type(exc).__name__
    return out


ANSWERED = ("A question was asked about earlier coding work and EVIDENCE was found. Does the EVIDENCE contain what answers this question? It need not be complete, but it must be "
            "about the same thing and say what was asked. Answer with one word: YES or NO.")


def _answered(cfg, question, frame, mode, ask=None):
    """A separate model pass, knowing nothing of how the evidence was found: does what reached the model answer the question? An answer in
    another episode of the same work is an answer. None when nothing was delivered."""
    lines = [line for item in frame.get("relevant_history") or () for line in item.get("lines") or ()]
    if not lines:
        return None
    shown = "\n".join(_as_adapted(line) if mode == "auto" else str(line.get("text") or "") for line in lines)[:12000]

    def local(system, user):
        import urllib.request
        backend, model = _shared_backend(cfg)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while json.load(opener.open(backend + "/v1/load", timeout=5))["requests"]["admitted"] > 2:
            time.sleep(4)
        body = {"model": model, "temperature": 0, "max_tokens": 4, "stream": False, "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        request = urllib.request.Request(backend + "/v1/chat/completions", data=json.dumps(body, ensure_ascii=False).encode(), headers={"content-type": "application/json"})
        return json.load(opener.open(request, timeout=180))["choices"][0]["message"]["content"]
    return str((ask or local)(ANSWERED, f"QUESTION: {question['query']}\nEVIDENCE:\n{shown}")).strip().upper().startswith("YES")


def _by_specificity(results):
    """The same measures for questions a pass confirmed could identify their source, and for the rest. Class-level: no question text."""
    out = {}
    for kind in ("specific", "vague", "negative"):
        rows = [r for r in results if r.get("specificity") == kind]
        if not rows:
            continue
        judged = [r for r in rows if r.get("answered") is not None]
        unsure = sum(r.get("confidence") in ("unsure", None) or not r.get("items") for r in rows)
        out[kind] = {"n": len(rows), "hit_at_1": round(sum(r.get("rank") == 1 for r in rows) / len(rows), 3),
                     "hit_at_5": round(sum(bool(r.get("rank") and r["rank"] <= 5) for r in rows) / len(rows), 3),
                     "answered": round(sum(r.get("answered") is True for r in rows) / len(rows), 3) if judged else None,
                     "delivered_nothing": round(sum(not r.get("items") for r in rows) / len(rows), 3),
                     "answered_item": round(sum(r.get("answered_item") is True for r in rows) / len(rows), 3) if judged else None,
                     # Said to be sure, and what it delivered does not answer. For a negative every sure frame is this, whatever the judge says.
                     "wrong_confident": sum(bool(r.get("items")) and r.get("confidence") in ("likely", "term_found")
                                            and (kind == "negative" or r.get("answered_item") is False) for r in rows),
                     # The same, with the wrong source as well: sure of something that is not where the question came from.
                     "wrong_confident_other_source": sum(bool(r.get("items")) and r.get("confidence") in ("likely", "term_found") and not r.get("rank")
                                                         and (kind == "negative" or r.get("answered_item") is False) for r in rows),
                     "said_unsure_or_nothing": round(unsure / len(rows), 3),
                     # What each automatic turn adds to the request, while its frame stays in the history.
                     "tokens_p50": _quantile([r.get("tokens") or 0 for r in rows], .5), "tokens_p95": _quantile([r.get("tokens") or 0 for r in rows], .95)}
    return out


def _summary(results):
    groups = defaultdict(list)
    for r in results:
        groups[r["class"]].append(r)
    positive = [r for r in results if r["class"] != "negative"]
    summary = {}
    def score(rows):
        n = len(rows)
        return {"n": n, "hit_at_1": round(sum(r["rank"] == 1 for r in rows) / n, 3) if n else None,
                "hit_at_5": round(sum(bool(r["rank"]) and r["rank"] <= 5 for r in rows) / n, 3) if n else None,
                "source_ok": round(sum(r["source_ok"] for r in rows) / n, 3) if n else None,
                "answerable": round(sum(r["answerable"] for r in rows) / n, 3) if n else None,
                "right_session": round(sum(r["right_session"] for r in rows) / n, 3) if n else None,
                "latency_ms_p50": _quantile([r["ms"] for r in rows], .5), "latency_ms_p95": _quantile([r["ms"] for r in rows], .95)}
    summary["all_positive"] = score(positive)
    for klass, rows in sorted(groups.items()):
        if klass != "negative":
            summary[klass] = score(rows)
    negatives = groups.get("negative", [])
    if negatives:
        summary["negative"] = {"n": len(negatives), "came_back_empty": round(sum(not r["items"] and not r.get("other_items") for r in negatives) / len(negatives), 3),
                               "history_empty": round(sum(not r["items"] for r in negatives) / len(negatives), 3),
                               "false_positive_items": sum(r["items"] + r.get("other_items", 0) for r in negatives),
                               "tokens_p50": _quantile([r.get("tokens") or 0 for r in negatives], .5),
                               "latency_ms_p50": _quantile([r["ms"] for r in negatives], .5), "latency_ms_p95": _quantile([r["ms"] for r in negatives], .95)}
    losses = Counter(r["lost"] for r in positive if not r["rank"] and r.get("lost"))
    summary["misses_lost_at"] = dict(losses)
    summary["misses"] = dict(Counter(r["miss"] for r in positive if r.get("miss")))
    return summary


def run(cfg, question_set, *, judge_answers=False, record=None, replay=None, store=None, engine=None, immutable=False, modes=("auto", "manual"), diagnose=True):
    own = store is None
    store = store or _open_store(cfg, immutable)
    try:
        from .tokens import TokenCounter
        answers = json.load(open(replay)) if replay else None
        if engine is None:
            if answers is not None:
                engine = Replay(answers)
            else:
                from .deliver import Hindsight
                engine = Hindsight(cfg["hindsight"]["url"], C.secret(cfg, cfg["hindsight"]["token_file"]))
        recorded = None
        if record:
            engine = recorded = Recording(engine)
        router = Router(cfg, store, engine, TokenCounter(cfg["opencode"]["tokenizer_config"]))
        router._lexical(wait=True)
        current = [(row[0], row[1], str(json.loads(row[2]).get("text") or "").lower()) for row in
                   store.q("SELECT episode_id,scope_key,doc_json FROM episodes WHERE status='current'")]
        retained = {item["episode"] for item in _retained(store)}
        texts = {eid: text for eid, _, text in current}

        def holders(question):
            """Every current episode of the question's scope that says what it asks: the set was drawn from retained ones
            only, and the canonical lane finding the same words in one not retained yet has found them."""
            needle = (question.get("needle") or "").lower()
            if "paraphrase" in question["class"]:
                # Reworded from one statement: an episode where the user said the same thing answers it as well.
                said = re.search(rf"^\[{re.escape(question.get('source') or '')} [^\]]*\] ?(.{{20,120}})", texts.get(question["episodes"][0], ""), re.M)
                needle = said[1] if said else ""
            elif question["class"] not in NEEDLE_CLASSES:
                return set()
            if not needle:
                return set()
            key = scope_key(Scope(**question["scope"], project_label=question["scope"].get("project_id", "")))
            return {eid for eid, owner, text in current if owner == key and needle in text}
        # A probe session of its own: nothing is hidden as this session's history, as the adapter would hide it.
        binding = {"directory": "accuracy-probe", "session_id": "ses_accuracy_probe"}
        out = {"schema": "engmem.recall-accuracy/1", "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "engine": "replay" if replay else "live",
               "retained_episodes": question_set.get("retained_episodes"), "modes": {}}
        for mode in modes:
            results = []
            for question in question_set["questions"]:
                if mode not in question.get("modes", (mode,)):
                    continue
                scope_dict = question["scope"]
                scope = Scope(**scope_dict, project_label=scope_dict.get("project_id", ""))
                began = time.monotonic()
                try:
                    frame, metrics = router.frame(scope, question["query"], mode=mode, binding=binding)
                    holding = holders(question)
                    result = _judge(question, frame, mode, holding)
                    result["held_by"] = len(holding | set(question["episodes"]))
                    result["relevant"] = metrics.get("relevant")
                    result["candidates"] = metrics.get("candidates")
                    if judge_answers:
                        result["answered"] = _answered(cfg, question, frame, mode)
                        # Item by item as well: the same judge said no more often as more was put in front of it (tune: .438 at 1800/2400 tokens, .375 at
                        # 3000/4000 with more evidence delivered), so a single verdict on a whole frame cannot compare two frame sizes.
                        items = frame.get("relevant_history") or []
                        result["answered_item"] = any(_answered(cfg, question, {"relevant_history": [item]}, mode) for item in items) if items else None
                except Exception as exc:
                    result = {"rank": None, "items": 0, "answerable": False, "source_ok": False, "right_session": False, "error": type(exc).__name__}
                result.update(id=question["id"], ms=round((time.monotonic() - began) * 1000, 1))
                result["class"] = question["class"]
                if question.get("specificity"):
                    result["specificity"] = question["specificity"]
                if not result["rank"] and question["class"] != "negative":
                    # The engine can only offer what it holds; the canonical lane has to find the rest by its words.
                    result["miss"] = "by_retrieval" if set(question["episodes"]) & retained else "not_retained"
                if not result["rank"] and question["class"] != "negative" and diagnose:
                    lost = _where_lost(router, question, scope, mode)
                    result["offered"] = lost
                    offered = lost["engine"] or lost["canonical"]
                    result["lost"] = ("not_offered" if not offered else "gate_or_rank" if result.get("relevant") == 0 or not result["items"] else "pushed_out_or_packing")
                results.append(result)
            out["modes"][mode] = {"summary": _summary(results), "by_specificity": _by_specificity(results), "results": results}
        if recorded is not None:
            with open(record, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(recorded.answers, stream, ensure_ascii=False)
        if answers is not None:
            out["replay_missing_requests"] = engine.missing
        router.pool.shutdown(wait=False)
        router.lane_pool.shutdown(wait=False)
        return out
    finally:
        if own:
            store.close()


def _private_dump(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=1)


def main(cfg, args):
    if args.action == "build":
        question_set = build(cfg, per_class=args.per_class, seed=args.seed, immutable=args.immutable, paraphrase=args.paraphrase)
        _private_dump(args.set, question_set)
        print(json.dumps({k: question_set[k] for k in ("retained_episodes", "by_class")}, ensure_ascii=False))
        return
    report = run(cfg, json.loads(Path(args.set).read_text()), record=args.record, replay=args.replay, immutable=args.immutable, judge_answers=getattr(args, "judge_answers", False))
    _private_dump(args.out, report)
    print(json.dumps({mode: {"summary": value["summary"], "by_specificity": value["by_specificity"]} for mode, value in report["modes"].items()}, ensure_ascii=False, indent=1))
