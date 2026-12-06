"""Proof that Memory works, from a real session through to its deletion, again and after every release.

It runs as its own unit (engmem-local-frank-probe), never inside capture: capture's way to the owner is read-only by design, and this
is the one part of Memory that makes and deletes a session, through the owner's local service registration.

A session is asked to repeat a token nothing else holds. The token must then be found by its own unique self: in the index
within seconds, through the bridge's real recall with a verbatim line and a source, then retained by the engine. Deleting the
session must take it out of all of them. A failure says at which step. A probe that asked for words instead of its token
poisoned itself: every attempt added more episodes quoting the question (2026-11-05, 84 older readers outranked the writer).
"""
from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config as C
from .l1 import Reader
from .store import scope_key

log = logging.getLogger("engmem.probe")
EVERY_SECONDS = 1800.0
# Every EVERY_SECONDS until this code has passed this many times in a row, then less often: a passing release needs little proof.
SETTLED_AFTER = 3
SETTLED_EVERY_SECONDS = 6 * 3600.0
# The owner's local service, as an operator's tool reaches it. The controller gate capture uses is read-only by protocol, and stays so.
SERVICE_FILE = "~/.local/state/opencode/service.json"
TURN_SECONDS = 300.0
INDEX_SECONDS = 120.0
RETAIN_SECONDS = 1200.0
DELETE_SECONDS = 180.0
POLL_SECONDS = 1.0
TITLE = "Memory probe"
FOUND_FAST_SECONDS = 10.0


class ProbeFailed(Exception):
    def __init__(self, step, why):
        super().__init__(f"{step}: {why}")
        self.step, self.why = step, why


def _status(cfg, value):
    path = C.state_path(cfg, "status", "probe.json")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"updated_at": time.time(), **value}))
    os.replace(temporary, path)


class Probe:
    def __init__(self, cfg, store, *, directory=None, model=None, wait=time.sleep):
        self.cfg, self.store = cfg, store
        # Its own directory: its own project in the owner's lists and its own scope and bank here, so a probe is neither in the
        # session list someone reads nor in anything they recall.
        self.directory = directory or str(C.state_path(cfg, "probe", "x").parent)
        self.wait = wait
        self.model = model

    # ------------------------------------------------------------------ owner and bridge
    def _owner(self, path, body=None, *, method=None, timeout=60):
        service = json.loads(Path(os.path.expanduser((self.cfg.get("capture") or {}).get("probe_service", SERVICE_FILE))).read_text())
        authorization = "Basic " + base64.b64encode(("opencode:" + service["password"]).encode()).decode()
        request = urllib.request.Request(service["url"].rstrip("/") + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Authorization": authorization, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw) if raw else None

    def _recall(self, sid, token):
        b = self.cfg["bridge"]
        request = urllib.request.Request(f"http://{b['host']}:{b['port']}/recall", method="POST",
                                         data=json.dumps({"directory": self.directory, "session_id": sid, "query": token, "mode": "manual"}).encode(),
                                         headers={"Authorization": "Bearer " + C.secret(self.cfg, b["token_file"]), "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=60) as response:
            return json.loads(response.read())

    def _pin(self):
        if self.model:
            return self.model
        pick = (self.cfg["llm_gate"].get("selection") or {}).get("default") or ""
        ref, _, variant = pick.partition("#")
        provider, _, model = ref.partition("/")
        return {"providerID": provider, "id": model, **({"variant": variant} if variant else {})}

    def _until(self, step, seconds, ready):
        began = time.monotonic()
        while True:
            value = ready()
            if value:
                return value, round(time.monotonic() - began, 1)
            if time.monotonic() - began >= seconds:
                raise ProbeFailed(step, f"not within {seconds:.0f}s")
            self.wait(POLL_SECONDS)

    # ------------------------------------------------------------------ the steps
    def _say(self, token):
        session = self._owner("/api/session", {"title": TITLE, "agent": "build", "model": self._pin(), "location": {"directory": self.directory},
                                               "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]})["data"]["id"]
        self.session = session
        self._note(session)
        sent = self._owner(f"/api/session/{session}/prompt", {"text": f"Reply with exactly this and nothing else: {token}"}, timeout=TURN_SECONDS)["data"]["id"]
        query = urllib.parse.urlencode({"location[directory]": self.directory, "limit": 50, "order": "desc"})
        def idle():
            rows = self._owner(f"/api/session/{session}/message?{query}")["data"]
            return bool(rows and rows[0].get("type") == "idle" and any(row["id"] == sent for row in rows))
        return self._until("turn", TURN_SECONDS, idle)[1]

    def _note(self, session):
        """The session in hand, on disk before anything can go wrong with it, so that a crash leaves nothing behind for long."""
        path = C.state_path(self.cfg, "status", "probe-session.json")
        path.write_text(json.dumps({"session": session}))

    def _delete(self, session):
        self._owner(f"/api/session/{session}?" + urllib.parse.urlencode({"location[directory]": self.directory}), method="DELETE")

    def sweep(self):
        """Delete what an earlier round left: the session it noted, and any other of this directory by its title."""
        path = C.state_path(self.cfg, "status", "probe-session.json")
        left = []
        try:
            left.append(json.loads(path.read_text())["session"])
        except (OSError, ValueError, KeyError):
            pass
        try:
            query = urllib.parse.urlencode({"location[directory]": self.directory, "limit": 50, "order": "desc"})
            left += [row["id"] for row in self._owner("/api/session?" + query)["data"] if row.get("title") == TITLE and row.get("location", {}).get("directory", self.directory) == self.directory]
        except Exception as exc:
            log.info(json.dumps({"event": "memory_probe_list_failed", "error": type(exc).__name__}))
        for session in dict.fromkeys(left):
            try:
                self._delete(session)
                log.info(json.dumps({"event": "memory_probe_swept", "session": session[:16]}))
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    log.warning(json.dumps({"event": "memory_probe_sweep_failed", "status": exc.code}))
            except Exception as exc:
                log.warning(json.dumps({"event": "memory_probe_sweep_failed", "error": type(exc).__name__}))
        path.unlink(missing_ok=True)

    def _scope(self):
        admitted = self.store.admission(self.session)
        return scope_key(admitted["scope"]) if admitted and admitted.get("scope") else None

    def _indexed(self, token):
        index = Reader(C.state_path(self.cfg, "l1.db"), self.store)
        def held():
            key = self._scope()
            return bool(key and (index.counts(key, token) or {}).get(self.session))
        return self._until("index", INDEX_SECONDS, held)[1]

    def _recalled(self, token):
        def answered():
            frame = self._recall(self.session, token)
            found = (frame.get("exact") or [{}])[0]
            lines = [line for item in frame.get("relevant_history") or () if item.get("exact") for line in item.get("lines") or ()]
            sources = {source.get("id") for source in frame.get("sources") or ()}
            if found.get("total", 0) >= 1 and any(token in line.get("text", "") for line in lines):
                items = [item for item in frame["relevant_history"] if item.get("exact")]
                if not all(set(item["source_ids"]) <= sources for item in items):
                    raise ProbeFailed("recall", "a line's source is missing from the frame")
                return True
            return False
        return self._until("recall", INDEX_SECONDS, answered)[1]

    def _retained(self):
        def acked():
            rows = self.store.q("SELECT d.state FROM deliveries d JOIN episodes e ON d.document_id=e.episode_id WHERE e.session_id=? AND d.action='retain' AND d.lane='episodes'", (self.session,))
            states = {row[0] for row in rows}
            if states & {"quarantined", "deadletter"}:
                raise ProbeFailed("retain", "quarantined")
            return "acked" in states
        return self._until("retain", RETAIN_SECONDS, acked)[1]

    def _deleted(self, token):
        session, self.session = self.session, None
        key = scope_key(self.store.admission(session)["scope"])
        self._delete(session)
        C.state_path(self.cfg, "status", "probe-session.json").unlink(missing_ok=True)
        index = Reader(C.state_path(self.cfg, "l1.db"), self.store)
        def gone():
            return bool(self.store.tombstoned(["session:" + session])) and not index.counts(key, token)
        return self._until("delete", DELETE_SECONDS, gone)[1]

    def run_once(self, *, previous=None):
        """One whole round. The session is deleted however it ends."""
        from .remote_status import source_digest
        source = source_digest()
        token = "ENGPROBE-" + secrets.token_hex(8).upper()
        steps, self.session = {}, None
        _status(self.cfg, {"running": True, "ok": None, "source": source})
        try:
            steps["turn_s"] = self._say(token)
            steps["index_s"] = self._indexed(token)
            steps["recall_s"] = self._recalled(token)
            steps["retain_s"] = self._retained()
            steps["delete_s"] = self._deleted(token)
            steps["found_within_target"] = steps["index_s"] + steps["recall_s"] <= FOUND_FAST_SECONDS
            self._prove(source, steps)
            passes = (previous.get("passes") or 0) + 1 if previous and previous.get("source") == source and previous.get("ok") else 1
            value = {"ok": True, "source": source, "steps": steps, "passes": passes}
        except ProbeFailed as failed:
            value = {"ok": False, "source": source, "steps": steps, "failed": str(failed)}
        except Exception as exc:
            value = {"ok": False, "source": source, "steps": steps, "failed": f"unexpected: {type(exc).__name__}: {str(exc)[:160]}"}
        finally:
            if getattr(self, "session", None):
                try:
                    self._delete(self.session)
                    C.state_path(self.cfg, "status", "probe-session.json").unlink(missing_ok=True)
                except Exception:
                    pass  # noted on disk: the next round deletes it
        _status(self.cfg, value)
        log.info(json.dumps({"event": "memory_probe", **value}))
        return value

    def _prove(self, source, steps):
        remote = self.cfg["opencode"].get("remote_owner") or {}
        path = remote.get("qualification")
        receipt = self.store.trusted_epoch()
        if not path or not receipt:
            return
        proof = {"schema": "engmem.remote-memory-qualification/v1", "status": "PASS_ACTUAL_REMOTE_MEMORY_PIPELINE", "owner_id": remote["identity"]["owner_id"],
                 "memory_epoch_id": receipt["epoch_id"], "memory_receipt_sha256": receipt["receipt_sha256"], "memory_source_sha256": source,
                 "evidence": {"pipeline": "owner session -> capture -> L1 -> bridge recall -> retain -> owner deletion -> gone", "steps": steps,
                              "verified_at_unix_ms": int(time.time() * 1000)}}
        temporary = Path(path).with_name(Path(path).name + ".tmp-" + str(os.getpid()))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(proof, stream, indent=1)
        os.replace(temporary, path)


def due(last, source, now=None, *, force=False):
    """Why this run should go ahead, or None. Every EVERY_SECONDS until this code has passed SETTLED_AFTER times, then less often."""
    now = time.time() if now is None else now
    if force or not last or last.get("source") != source:
        return "first for this code"
    passes = last.get("passes") or 0
    wait = SETTLED_EVERY_SECONDS if passes >= SETTLED_AFTER else EVERY_SECONDS
    return "due" if now - last.get("updated_at", 0) >= wait else None


def owner_free():
    """None when a probe may run, else why not: it never competes with work or holds up an activation's drain. Read-only."""
    try:
        units = subprocess.run(["systemctl", "--user", "list-units", "ocsvc-update-*", "ocsvc-restart-*", "ocsvc-stop-*", "--no-legend", "--plain", "--state=active,activating"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        if units:
            return "owner_activation_under_way"
        busy = subprocess.run([os.path.expanduser("~/.local/bin/ocsvc"), "update-busy"], capture_output=True, text=True, timeout=30)
        if busy.stdout.strip() != "idle":
            return "owner_busy"
    except (OSError, subprocess.SubprocessError) as exc:
        return "owner_state_unknown:" + type(exc).__name__
    return None


def main(cfg, args):
    """One round, from its own unit. Capture stays read-only on the owner; this is the only part of Memory that writes to it."""
    from .remote_status import source_digest
    from .store import Store
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    source = source_digest()
    try:
        last = json.loads(C.state_path(cfg, "status", "probe.json").read_text())
    except (OSError, ValueError):
        last = None
    if last and last.get("running") and time.time() - last.get("updated_at", 0) < TURN_SECONDS + RETAIN_SECONDS + DELETE_SECONDS:
        print(json.dumps({"skipped": "another_round_running"}))
        return
    if not due(last, source, force=getattr(args, "force", False)):
        print(json.dumps({"skipped": "not_due"}))
        return
    store = Store(C.state_path(cfg, "store.db"), readonly=True)
    try:
        probe = Probe(cfg, store)
        probe.sweep()
        blocked = owner_free()
        if blocked:
            # What the last round said stands; a release with no round yet stays "verifying".
            if not last or last.get("source") != source:
                _status(cfg, {"running": False, "ok": None, "source": source, "skipped": blocked})
            print(json.dumps({"skipped": blocked}))
            return
        value = probe.run_once(previous=last)
        print(json.dumps(value))
    finally:
        store.close()
