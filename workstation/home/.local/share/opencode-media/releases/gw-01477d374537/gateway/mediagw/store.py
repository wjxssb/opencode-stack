"""The gateway's own state on the workstation: one SQLite file (WAL) plus content-addressed files.

assets       one row per distinct content (sha256 of the bytes): where the bytes are, how they were found, probe data
sources      every way an asset arrived (path, upload, url, attachment), so the same film added twice is one asset
jobs         analysis jobs with their state, progress, ids that tie them to sessions and traces, and a checkpoint
segments     the planned pieces of an asset (per plan version), each with its own analysis state: a job resumes from
             the first piece that has no valid result
analyses     one model answer about one span of one asset, with the model fingerprint, prep version and timings
events       timeline entries extracted from analyses (fact | inference | speech | music | sound | av_link | scene),
             searchable through an FTS5 trigram index (works for Chinese without a tokenizer)
Nothing here is user memory: model output is labelled as model perception, never as something the user said.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS assets(
  asset_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER, path TEXT NOT NULL, stored INTEGER NOT NULL,
  name TEXT, mime TEXT, kind TEXT, duration REAL, probe TEXT, created REAL, mtime REAL);
CREATE TABLE IF NOT EXISTS sources(
  asset_id TEXT, origin TEXT, ref TEXT, session_id TEXT, added REAL, PRIMARY KEY(asset_id, origin, ref));
CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY, asset_id TEXT, kind TEXT, question TEXT, span_start REAL, span_end REAL, state TEXT,
  progress TEXT, session_id TEXT, trace_id TEXT, parent_job TEXT, priority TEXT, created REAL, updated REAL,
  error TEXT, options TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS jobs_asset ON jobs(asset_id, created);
CREATE TABLE IF NOT EXISTS segments(
  asset_id TEXT, plan TEXT, idx INTEGER, start REAL, end REAL, fps REAL, max_frames INTEGER, pixels INTEGER,
  audio INTEGER, reason TEXT, PRIMARY KEY(asset_id, plan, idx));
CREATE TABLE IF NOT EXISTS analyses(
  analysis_id TEXT PRIMARY KEY, asset_id TEXT, job_id TEXT, seg_idx INTEGER, start REAL, end REAL, mode TEXT,
  question TEXT, cache_key TEXT, model TEXT, prep TEXT, worker_job TEXT, bundle_sha256 TEXT, text TEXT,
  parsed TEXT, timings TEXT, created REAL, session_id TEXT, trace_id TEXT);
CREATE INDEX IF NOT EXISTS analyses_asset ON analyses(asset_id, start);
CREATE INDEX IF NOT EXISTS analyses_cache ON analyses(cache_key);
CREATE TABLE IF NOT EXISTS events(
  event_id INTEGER PRIMARY KEY AUTOINCREMENT, asset_id TEXT, analysis_id TEXT, t0 REAL, t1 REAL, kind TEXT,
  text TEXT, confidence REAL, who TEXT, extra TEXT);
CREATE INDEX IF NOT EXISTS events_asset ON events(asset_id, t0);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(text, kind UNINDEXED, asset_id UNINDEXED,
  content='events', content_rowid='event_id', tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
  INSERT INTO events_fts(rowid, text, kind, asset_id) VALUES (new.event_id, new.text, new.kind, new.asset_id); END;
CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
  INSERT INTO events_fts(events_fts, rowid, text, kind, asset_id) VALUES ('delete', old.event_id, old.text, old.kind, old.asset_id); END;
CREATE TABLE IF NOT EXISTS uploads(
  upload_id TEXT PRIMARY KEY, name TEXT, size INTEGER, received INTEGER, path TEXT, created REAL, session_id TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def _plain(v):
    """numpy scalars and arrays (signal measurements) as plain JSON values."""
    if hasattr(v, "tolist"):
        return v.tolist()
    if hasattr(v, "item"):
        return v.item()
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serializable")


def _dumps(v, **kw):
    return json.dumps(v, default=_plain, **kw)


class Store:
    def __init__(self, root):
        self.root = root
        for d in ("objects", "uploads", "prep", "bundles", "frames", "work"):
            os.makedirs(os.path.join(root, d), exist_ok=True)
        self.path = os.path.join(root, "media.sqlite")
        self._local = threading.local()
        self.db().executescript(SCHEMA)

    def db(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
        return c

    def q(self, sql, args=()):
        return [dict(r) for r in self.db().execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        r = self.db().execute(sql, args).fetchone()
        return dict(r) if r else None

    def x(self, sql, args=()):
        return self.db().execute(sql, args)

    # ---------------------------------------------------------------- assets
    def asset(self, asset_id):
        a = self.one("SELECT * FROM assets WHERE asset_id=?", (asset_id,))
        if a and a.get("probe"):
            a["probe"] = json.loads(a["probe"])
        return a

    def find_asset(self, ref):
        """By id, by a unique id prefix (8+ hex), or by a source reference (path or url)."""
        a = self.asset(ref)
        if a:
            return a
        if len(ref) >= 8 and all(c in "0123456789abcdef" for c in ref):
            rows = self.q("SELECT asset_id FROM assets WHERE asset_id LIKE ?", (ref + "%",))
            if len(rows) == 1:
                return self.asset(rows[0]["asset_id"])
        r = self.one("SELECT asset_id FROM sources WHERE ref=? ORDER BY added DESC", (ref,))
        return self.asset(r["asset_id"]) if r else None

    def put_asset(self, a, origin, ref, session_id=None):
        now = time.time()
        self.x("""INSERT INTO assets(asset_id, sha256, size, path, stored, name, mime, kind, duration, probe, created, mtime)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(asset_id) DO UPDATE SET
                  path=CASE WHEN assets.stored=1 THEN assets.path ELSE excluded.path END,
                  stored=MAX(assets.stored, excluded.stored), mtime=excluded.mtime""",
               (a["asset_id"], a["sha256"], a["size"], a["path"], int(a.get("stored", 0)), a.get("name"), a.get("mime"),
                a.get("kind"), a.get("duration"), _dumps(a.get("probe")), now, a.get("mtime")))
        self.x("INSERT OR REPLACE INTO sources(asset_id, origin, ref, session_id, added) VALUES(?,?,?,?,?)",
               (a["asset_id"], origin, ref, session_id, now))
        return self.asset(a["asset_id"])

    def assets(self, limit=100):
        return self.q("""SELECT a.asset_id, a.name, a.kind, a.duration, a.size, a.created,
                         (SELECT COUNT(*) FROM analyses WHERE asset_id=a.asset_id) AS analyses,
                         (SELECT COUNT(*) FROM events WHERE asset_id=a.asset_id) AS events
                         FROM assets a ORDER BY created DESC LIMIT ?""", (limit,))

    # ---------------------------------------------------------------- jobs
    def put_job(self, j):
        now = time.time()
        self.x("""INSERT INTO jobs(job_id, asset_id, kind, question, span_start, span_end, state, progress, session_id,
                  trace_id, parent_job, priority, created, updated, error, options, result)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (j["job_id"], j["asset_id"], j["kind"], j.get("question"), j.get("span_start"), j.get("span_end"),
                j.get("state", "QUEUED"), _dumps(j.get("progress") or {}), j.get("session_id"), j.get("trace_id"),
                j.get("parent_job"), j.get("priority", "interactive"), now, now, None, _dumps(j.get("options") or {}), None))

    def update_job(self, job_id, **f):
        f["updated"] = time.time()
        for k in ("progress", "error", "options", "result"):
            if k in f and not isinstance(f[k], (str, type(None))):
                f[k] = _dumps(f[k], ensure_ascii=False)
        self.x("UPDATE jobs SET " + ", ".join(f"{k}=?" for k in f) + " WHERE job_id=?", (*f.values(), job_id))

    def job(self, job_id):
        j = self.one("SELECT * FROM jobs WHERE job_id=?", (job_id,))
        if j:
            for k in ("progress", "error", "options", "result"):
                if j.get(k):
                    j[k] = json.loads(j[k])
        return j

    def jobs(self, asset_id=None, limit=50, states=None):
        sql, args = "SELECT job_id FROM jobs", []
        conds = []
        if asset_id:
            conds.append("asset_id=?"); args.append(asset_id)
        if states:
            conds.append("state IN (%s)" % ",".join("?" * len(states))); args += list(states)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY created DESC LIMIT ?"
        args.append(limit)
        return [self.job(r["job_id"]) for r in self.q(sql, args)]

    # ---------------------------------------------------------------- segments and analyses
    def put_segments(self, asset_id, plan, segs):
        self.x("DELETE FROM segments WHERE asset_id=? AND plan=?", (asset_id, plan))
        for i, s in enumerate(segs):
            self.x("INSERT INTO segments VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (asset_id, plan, i, s["start"], s["end"], s["fps"], s["max_frames"], s["pixels"], int(s["audio"]), s.get("reason")))

    def segments(self, asset_id, plan):
        return self.q("SELECT * FROM segments WHERE asset_id=? AND plan=? ORDER BY idx", (asset_id, plan))

    def cached(self, cache_key):
        a = self.one("SELECT * FROM analyses WHERE cache_key=? ORDER BY created DESC", (cache_key,))
        if a:
            for k in ("parsed", "timings", "model"):
                if a.get(k):
                    a[k] = json.loads(a[k])
        return a

    def put_analysis(self, a, events):
        self.x("""INSERT OR REPLACE INTO analyses(analysis_id, asset_id, job_id, seg_idx, start, end, mode, question, cache_key,
                  model, prep, worker_job, bundle_sha256, text, parsed, timings, created, session_id, trace_id)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (a["analysis_id"], a["asset_id"], a.get("job_id"), a.get("seg_idx"), a["start"], a["end"], a["mode"],
                a.get("question"), a["cache_key"], _dumps(a.get("model")), a.get("prep"), a.get("worker_job"),
                a.get("bundle_sha256"), a.get("text"), _dumps(a.get("parsed"), ensure_ascii=False),
                _dumps(a.get("timings")), time.time(), a.get("session_id"), a.get("trace_id")))
        self.x("DELETE FROM events WHERE analysis_id=?", (a["analysis_id"],))
        for e in events:
            self.x("INSERT INTO events(asset_id, analysis_id, t0, t1, kind, text, confidence, who, extra) VALUES(?,?,?,?,?,?,?,?,?)",
                   (a["asset_id"], a["analysis_id"], e.get("t0"), e.get("t1"), e["kind"], e["text"], e.get("confidence"),
                    e.get("who"), _dumps(e.get("extra")) if e.get("extra") else None))

    def analysis(self, analysis_id):
        a = self.one("SELECT * FROM analyses WHERE analysis_id=?", (analysis_id,))
        if a:
            for k in ("parsed", "timings", "model"):
                if a.get(k):
                    a[k] = json.loads(a[k])
        return a

    def analyses(self, asset_id, start=None, end=None, mode=None):
        sql, args = "SELECT analysis_id FROM analyses WHERE asset_id=?", [asset_id]
        if start is not None and end is not None:
            sql += " AND end>? AND start<?"; args += [start, end]
        if mode:
            sql += " AND mode=?"; args.append(mode)
        sql += " ORDER BY start, created"
        return [self.analysis(r["analysis_id"]) for r in self.q(sql, args)]

    def timeline(self, asset_id, start=None, end=None, kinds=None, limit=500):
        sql, args = "SELECT * FROM events WHERE asset_id=?", [asset_id]
        if start is not None:
            sql += " AND COALESCE(t1, t0) >= ?"; args.append(start)
        if end is not None:
            sql += " AND t0 <= ?"; args.append(end)
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds)); args += list(kinds)
        sql += " ORDER BY t0, event_id LIMIT ?"; args.append(limit)
        return self.q(sql, args)

    def search(self, text, asset_id=None, limit=30):
        if len(text) >= 3:
            sql = """SELECT e.* FROM events_fts f JOIN events e ON e.event_id=f.rowid WHERE events_fts MATCH ?"""
            args = ['"' + text.replace('"', '""') + '"']
        else:  # the trigram index needs three characters; shorter queries scan
            sql, args = "SELECT e.* FROM events e WHERE e.text LIKE ?", ["%" + text + "%"]
        if asset_id:
            sql += " AND e.asset_id=?"; args.append(asset_id)
        sql += " ORDER BY e.asset_id, e.t0 LIMIT ?"; args.append(limit)
        return self.q(sql, args)
