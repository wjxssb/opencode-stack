"""The screen journal: every change on the agent screen and every agent step there, as structured events with
content-addressed frames, so what happened (before / during / after, who caused it, why, what was expected) is read
back instead of remembered.

Layout (OPENCODE_SCREEN_JOURNAL, default ~/.local/share/opencode-screen-journal):
  journal.db                       SQLite (WAL). event: one row per change / step / window / control event, its
                                   details as JSON; ref: which frames an event uses (for retention); frame: one row
                                   per stored image.
  objects/<sha[:2]>/<sha256>.<ext> frames (png, jpeg), named by the sha256 of their bytes as the media archive names its files, so the
                                   same image is stored once and any store can refer to it by hash.
Writers: the agent-screen recorder (agent_recorder.py: change, window, control) and visual-sandbox (step).
Readers: visual-sandbox's sandbox_history, opencode-replay, Trace (by step id and frame sha256).
Images never go into the database: a 12 GB session database full of inline base64 is what this avoids.
"""
import hashlib
import io
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS event (
  id INTEGER PRIMARY KEY,
  t REAL NOT NULL,              -- unix time of what it describes
  kind TEXT NOT NULL,           -- change | step | window | control
  source TEXT NOT NULL,         -- recorder | visual-sandbox | ...
  card TEXT,                    -- the window's title on the agent screen ("<app> · <session>")
  owner TEXT,                   -- sbx_<id> | capkit:<title> | window:<title>
  session TEXT,                 -- OpenCode session id, when known
  actor TEXT,                   -- agent | human | app
  step TEXT,                    -- the agent step this belongs to or was caused by
  keyframe INTEGER DEFAULT 0,   -- kept when older change events are thinned
  data TEXT NOT NULL            -- JSON: frames, regions, intent, expect, receipt, control, ...
);
CREATE INDEX IF NOT EXISTS event_t ON event(t);
CREATE INDEX IF NOT EXISTS event_owner_t ON event(owner, t);
CREATE INDEX IF NOT EXISTS event_session_t ON event(session, t);
CREATE INDEX IF NOT EXISTS event_step ON event(step);
CREATE TABLE IF NOT EXISTS frame (
  sha TEXT PRIMARY KEY, ext TEXT NOT NULL, t REAL NOT NULL, width INTEGER, height INTEGER, bytes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ref (event INTEGER NOT NULL, sha TEXT NOT NULL, PRIMARY KEY (event, sha)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ref_sha ON ref(sha);
"""
DEFAULT_ROOT = Path.home() / ".local/share/opencode-screen-journal"
# Retention: steps and take-overs are evidence; plain changes are thinned to keyframes, then dropped.
STEP_DAYS, CHANGE_DAYS, KEYFRAME_DAYS = 30, 2, 14
BUDGET_BYTES = 4 * 1024 ** 3


def frame_shas(value):
    """Every frame sha256 an event's data refers to (any {"sha256": ...} at any depth)."""
    if isinstance(value, dict):
        own = [value["sha256"]] if isinstance(value.get("sha256"), str) and len(value["sha256"]) == 64 else []
        return own + [s for v in value.values() for s in frame_shas(v)]
    if isinstance(value, list):
        return [s for v in value for s in frame_shas(v)]
    return []


class Journal:
    def __init__(self, root=None):
        self.root = Path(root or os.environ.get("OPENCODE_SCREEN_JOURNAL") or DEFAULT_ROOT)
        (self.root / "objects").mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.db = sqlite3.connect(self.root / "journal.db", timeout=15, isolation_level=None, check_same_thread=False)
        # Several processes open this journal (the recorder, each sandbox server): WAL is set once and persists;
        # switching modes needs the database to itself, so a busy one is retried rather than failed.
        for attempt in range(50):
            try:
                if self.db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    self.db.execute("PRAGMA journal_mode=WAL")
                self.db.executescript(SCHEMA)
                break
            except sqlite3.OperationalError as err:
                if "locked" not in str(err) and "busy" not in str(err) or attempt == 49:
                    raise
                time.sleep(0.1)
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.lock = threading.Lock()

    # ---- frames -------------------------------------------------------------------------------------------------
    def path(self, sha, ext):
        return self.root / "objects" / sha[:2] / f"{sha}.{ext}"

    def put_bytes(self, data, ext, size=(None, None), t=None):
        sha = hashlib.sha256(data).hexdigest()
        path = self.path(sha, ext)
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        with self.lock:
            # A frame seen again is fresh again: the retention sweep spares it until its new event is written.
            self.db.execute("INSERT INTO frame(sha, ext, t, width, height, bytes) VALUES (?,?,?,?,?,?) "
                            "ON CONFLICT(sha) DO UPDATE SET t = max(t, excluded.t)",
                            (sha, ext, time.time(), size[0], size[1], len(data)))
        return {"sha256": sha, "path": str(path), "width": size[0], "height": size[1], "bytes": len(data)}

    def put_image(self, image, lossless=True, max_side=None, quality=82, t=None):
        """Store a PIL image: lossless PNG (exact pixels, for evidence) or JPEG (context views); optionally shrunk."""
        if max_side and max(image.size) > max_side:
            k = max_side / max(image.size)
            from PIL import Image
            image = image.resize((max(1, round(image.width * k)), max(1, round(image.height * k))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        if lossless:
            image.save(buf, "PNG", compress_level=3)
            ext = "png"
        else:
            image.convert("RGB").save(buf, "JPEG", quality=quality, optimize=False)
            ext = "jpeg"                     # the media archive's extension for image/jpeg
        return self.put_bytes(buf.getvalue(), ext, image.size, t)

    # ---- events -------------------------------------------------------------------------------------------------
    def event(self, kind, source, *, t=None, card=None, owner=None, session=None, actor=None, step=None,
              keyframe=False, **data):
        row = (t or time.time(), kind, source, card, owner, session, actor, step, int(bool(keyframe)),
               json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        with self.lock:
            cur = self.db.execute("INSERT INTO event(t, kind, source, card, owner, session, actor, step, keyframe, data) "
                                  "VALUES (?,?,?,?,?,?,?,?,?,?)", row)
            event_id = cur.lastrowid
            self.db.executemany("INSERT OR IGNORE INTO ref(event, sha) VALUES (?,?)",
                                [(event_id, sha) for sha in set(frame_shas(data))])
        return event_id

    def events(self, *, since=None, until=None, owner=None, session=None, step=None, kinds=None, limit=200, newest=True):
        where, args = [], []
        for column, value in (("owner", owner), ("session", session), ("step", step)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        if since is not None:
            where.append("t >= ?")
            args.append(since)
        if until is not None:
            where.append("t <= ?")
            args.append(until)
        if kinds:
            where.append(f"kind IN ({','.join('?' * len(kinds))})")
            args.extend(kinds)
        sql = ("SELECT id, t, kind, source, card, owner, session, actor, step, keyframe, data FROM event"
               + (" WHERE " + " AND ".join(where) if where else "")
               + f" ORDER BY t {'DESC' if newest else 'ASC'} LIMIT ?")
        rows = self.db.execute(sql, (*args, int(limit))).fetchall()
        keys = ("id", "t", "kind", "source", "card", "owner", "session", "actor", "step", "keyframe")
        return [dict(zip(keys, r[:10]), **json.loads(r[10])) for r in rows]

    # ---- retention ----------------------------------------------------------------------------------------------
    def usage(self):
        count, total = self.db.execute("SELECT count(*), coalesce(sum(bytes), 0) FROM frame").fetchone()
        return {"frames": count, "bytes": total, "events": self.db.execute("SELECT count(*) FROM event").fetchone()[0]}

    def gc(self, now=None, budget=BUDGET_BYTES):
        """Thin and expire: plain change events after CHANGE_DAYS (keyframes after KEYFRAME_DAYS), steps and control
        events after STEP_DAYS; then, over budget, the oldest plain changes first. Frames no event refers to go."""
        now = now or time.time()
        day = 86400
        with self.lock:
            self.db.execute("DELETE FROM event WHERE kind IN ('change', 'window') AND keyframe = 0 AND t < ?",
                            (now - CHANGE_DAYS * day,))
            self.db.execute("DELETE FROM event WHERE kind IN ('change', 'window') AND t < ?", (now - KEYFRAME_DAYS * day,))
            self.db.execute("DELETE FROM event WHERE t < ?", (now - STEP_DAYS * day,))
            while self.usage()["bytes"] > budget:
                oldest = self.db.execute("SELECT id FROM event WHERE kind = 'change' ORDER BY keyframe, t LIMIT 500").fetchall()
                if not oldest:
                    break
                self.db.executemany("DELETE FROM event WHERE id = ?", oldest)
                self._drop_unreferenced()
            self.db.execute("DELETE FROM ref WHERE event NOT IN (SELECT id FROM event)")
            removed = self._drop_unreferenced()
        return {"removed_frames": removed, **self.usage()}

    def _drop_unreferenced(self, grace=600):
        """Frames no event refers to. A frame stored in the last `grace` seconds may belong to an event another process
        is about to write (a frame is stored before the event that refers to it)."""
        self.db.execute("DELETE FROM ref WHERE event NOT IN (SELECT id FROM event)")
        gone = self.db.execute("SELECT sha, ext FROM frame WHERE t < ? AND sha NOT IN (SELECT sha FROM ref)",
                               (time.time() - grace,)).fetchall()
        for sha, ext in gone:
            try:
                self.path(sha, ext).unlink()
            except FileNotFoundError:
                pass
        self.db.executemany("DELETE FROM frame WHERE sha = ?", [(sha,) for sha, _ in gone])
        return len(gone)
