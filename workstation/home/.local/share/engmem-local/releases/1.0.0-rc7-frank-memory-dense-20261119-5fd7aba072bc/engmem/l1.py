"""L1: the text of every canonical record, searchable within seconds of its capture, on disk.

Extraction (L2) can be slow or fail, and an episode's digest holds only part of a long output, so neither can promise that
what was said can be found. This index can: any string of three or more characters in a record's text is found, by a
trigram full-text index over the record itself, before its turn has even closed. It is derived and rebuildable. It only selects:
the frame renders each hit from the canonical record and passes it through every fence a recalled line passes.

The writer tails the store from capture's process. A reader opens the file read-only. Text is the store's already redacted text;
a record the privacy policy excluded, and anything memory itself produced, is not in it. A tombstone or a newer revision takes a
record out here as well as at render time.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

from .store import scope_key

log = logging.getLogger("engmem.l1")
BATCH = 256
INDEX_VERSION = 2
POLL_SECONDS = 1.0
MIN_TERM = 3
MAX_TERM = 200
# Identifiers, paths and names: whatever someone copies rather than says. A word is not one; quote it to mean exactly it.
_QUOTED = re.compile(r"\"([^\"\n]{3,200})\"|“([^”\n]{3,200})”|`([^`\n]{3,200})`|「([^」\n]{3,200})」|『([^』\n]{3,200})』")
_NAME = re.compile(r"[/A-Za-z0-9_$~@%+][A-Za-z0-9_$~@%+./:\\#=()\[\]?&-]*[A-Za-z0-9_$%+)\]/]|media:[a-f0-9]{12,64}", re.ASCII)
_MARKED = re.compile(r"[0-9_/\\:.#@$=+%]|[a-z][A-Z]|[A-Z]{4,}|^[A-Z][a-z]+[A-Z]")
_NOT_NAMES = {"e.g", "i.e", "etc.", "n/a", "and/or", "http://", "https://"}
TERMS_PER_QUERY = 6


def exact_terms(query):
    """What a question names exactly: its quoted strings and identifier-shaped tokens, longest first. Case does not matter."""
    found, seen = [], set()
    def add(term):
        term = " ".join(term.split())
        key = term.lower()
        if MIN_TERM <= len(term) <= MAX_TERM and key not in seen and key not in _NOT_NAMES:
            seen.add(key)
            found.append(term)
    rest = query
    for match in _QUOTED.finditer(query):
        add(next(group for group in match.groups() if group))
        rest = rest.replace(match.group(0), " ")
    for match in _NAME.finditer(rest):
        term = match.group(0).rstrip(".:,;")
        # A bracket a sentence opened or closed around the name is not part of it.
        for opening, closing in ("()", "[]"):
            while term.endswith(closing) and term.count(closing) > term.count(opening):
                term = term[:-1]
            while term.startswith(opening) and term.count(opening) > term.count(closing):
                term = term[1:]
        if len(term) >= 4 and _MARKED.search(term):
            add(term)
    quoted = {term.lower() for term in found if " " in term}
    found.sort(key=lambda term: (term.lower() not in quoted, -len(term)))
    return found[:TERMS_PER_QUERY]


def record_text(record):
    """What of a record can be searched: its content and what a tool was asked, whitespace-normalized as excerpts are."""
    value = record.get("content")
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) if value is not None else ""
    args = record.get("tool_arguments")
    if args:
        text += "\n" + (args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))
    if record.get("tool_name"):
        text += "\n" + str(record["tool_name"])
    return " ".join(text.split())


# Written with memory in front of it, still what was said and done: found, and labelled as such (retrieval._exact_item). What memory
# itself returned is not evidence of anything, and would make every token a recall returned its own hit.
_NEVER_INDEXED = ("TOMBSTONE", "MEMORY_RECALL", "DERIVED_CONTEXT", "DERIVED_SUMMARY")


def indexable(record):
    return not (record.get("privacy", {}).get("excluded") or record.get("fork_copy_of") or record.get("evidence_class") in _NEVER_INDEXED)


def _private_file(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    return path


class Writer:
    """Tails the store's evidence, tombstones and supersessions into the index. One writer; every step resumes where it stopped."""

    def __init__(self, store, path):
        self.store, self.path = store, _private_file(path)
        self.db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.db.executescript("""PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS records(id INTEGER PRIMARY KEY, evidence_id TEXT UNIQUE NOT NULL, scope_key TEXT NOT NULL,
                session_id TEXT, event_time TEXT);
            CREATE INDEX IF NOT EXISTS records_session ON records(session_id);
            CREATE VIRTUAL TABLE IF NOT EXISTS body USING fts5(text, content='', contentless_delete=1, tokenize='trigram', detail='full');
            CREATE TABLE IF NOT EXISTS progress(name TEXT PRIMARY KEY, at INTEGER NOT NULL);""")
        # What is indexed changed: start over. It is derived, and every reader says it is behind meanwhile.
        if self._mark("version") != INDEX_VERSION:
            with self.db:
                self.db.execute("DELETE FROM body")
                self.db.execute("DELETE FROM records")
                self.db.execute("DELETE FROM progress")
                self._set("version", INDEX_VERSION)
        self.stop = threading.Event()

    def _mark(self, name):
        row = self.db.execute("SELECT at FROM progress WHERE name=?", (name,)).fetchone()
        return row[0] if row else 0

    def _set(self, name, at):
        self.db.execute("INSERT INTO progress VALUES(?,?) ON CONFLICT(name) DO UPDATE SET at=excluded.at", (name, at))

    def _remove(self, evidence_ids):
        for evidence_id in evidence_ids:
            row = self.db.execute("SELECT id FROM records WHERE evidence_id=?", (evidence_id,)).fetchone()
            if row:
                self.db.execute("DELETE FROM body WHERE rowid=?", (row[0],))
                self.db.execute("DELETE FROM records WHERE id=?", (row[0],))

    def _records(self):
        at = self._mark("evidence")
        rows = self.store.q("SELECT rowid,evidence_id,record_json,session_id FROM evidence WHERE rowid>? ORDER BY rowid LIMIT ?", (at, BATCH))
        gone = self.store.tombstoned({"session:" + row[3] for row in rows if row[3]} | {row[1] for row in rows})
        for rowid, evidence_id, raw, session_id in rows:
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if (not indexable(record) or evidence_id in gone or "session:" + str(session_id) in gone
                    or self.db.execute("SELECT 1 FROM records WHERE evidence_id=?", (evidence_id,)).fetchone()):
                continue
            cursor = self.db.execute("INSERT INTO records(evidence_id,scope_key,session_id,event_time) VALUES(?,?,?,?)",
                                     (evidence_id, scope_key(record), record.get("canonical_session_id"), record.get("event_time")))
            self.db.execute("INSERT INTO body(rowid,text) VALUES(?,?)", (cursor.lastrowid, record_text(record)))
        if rows:
            self._set("evidence", rows[-1][0])
        return len(rows)

    def _withdrawals(self):
        at = self._mark("tombstones")
        rows = self.store.q("SELECT rowid,target_ref FROM tombstones WHERE rowid>? ORDER BY rowid LIMIT ?", (at, BATCH))
        for _, target in rows:
            if target.startswith("session:"):
                ids = [r[0] for r in self.db.execute("SELECT evidence_id FROM records WHERE session_id=?", (target[8:],))]
                self._remove(ids)
            else:
                self._remove([target])
        if rows:
            self._set("tombstones", rows[-1][0])
        return len(rows)

    def _superseded(self):
        # Every lineage row past the mark, of any kind, so the mark always moves on. Asked for kind='supersedes', SQLite
        # read all of them from the (kind, parent_ref) index and sorted them on every poll (2026-11-08: 453,396 entries,
        # 46 MB a second with nothing new), and the mark never passed the rows of other kinds after the last one.
        at = self._mark("lineage")
        rows = self.store.q("SELECT rowid,kind,parent_ref FROM lineage WHERE rowid>? ORDER BY rowid LIMIT ?", (at, BATCH))
        self._remove([parent for _, kind, parent in rows if kind == "supersedes"])
        if rows:
            self._set("lineage", rows[-1][0])
        return len(rows)

    def step(self):
        """One batch of each; the number of rows looked at. Evidence first: a tombstone may name what was just captured."""
        with self.db:
            count = self._records() + self._superseded() + self._withdrawals()
        return count

    def catch_up(self):
        while self.step():
            pass

    def run(self):
        while not self.stop.is_set():
            try:
                if self.step():
                    self.stop.wait(.002)
                    continue
            except Exception as exc:
                log.warning(json.dumps({"event": "l1_step_failed", "error": type(exc).__name__, "detail": str(exc)[:200]}))
            self.stop.wait(POLL_SECONDS)

    def start(self):
        threading.Thread(target=self.run, name="memory-l1-index", daemon=True).start()
        return self


class Reader:
    """Read-only. Each thread has its own connection; a missing index finds nothing and says it is not ready."""

    def __init__(self, path, store):
        self.path, self.store = Path(path), store
        self.local = threading.local()

    def _db(self):
        db = getattr(self.local, "db", None)
        if db is None:
            if not self.path.exists():
                return None
            try:
                db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2)
                db.execute("SELECT 1 FROM records LIMIT 1")
            except sqlite3.Error:
                return None
            self.local.db = db
        return db

    def behind(self):
        """Evidence rows the index has not looked at yet, or None without an index."""
        db = self._db()
        if db is None:
            return None
        row = db.execute("SELECT at FROM progress WHERE name='evidence'").fetchone()
        newest = self.store.q("SELECT max(rowid) FROM evidence")[0][0] or 0
        return max(0, newest - (row[0] if row else 0))

    @staticmethod
    def match(term):
        return '"' + term.replace('"', '""') + '"'

    def counts(self, scope, term):
        """{session id: hits} of the records of this scope holding the term, or None without an index."""
        db = self._db()
        if db is None:
            return None
        if len(term) < MIN_TERM:
            return {}
        rows = db.execute("SELECT r.session_id,count(*) FROM body JOIN records r ON r.id=body.rowid WHERE body MATCH ? AND r.scope_key=? GROUP BY r.session_id",
                          (self.match(term), scope)).fetchall()
        return dict(rows)

    def page(self, scope, term, sessions, *, limit, offset=0):
        """Evidence ids holding the term in these sessions, newest first."""
        db = self._db()
        if db is None or not sessions:
            return []
        marks = ",".join("?" * len(sessions))
        return [row[0] for row in db.execute(
            f"SELECT r.evidence_id FROM body JOIN records r ON r.id=body.rowid WHERE body MATCH ? AND r.scope_key=? AND r.session_id IN ({marks}) "
            "ORDER BY coalesce(r.event_time,'') DESC, r.id DESC LIMIT ? OFFSET ?", (self.match(term), scope, *sessions, limit, offset))]
