"""Phase 1/10 production capture qualification (no network, no production access)."""
import copy
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path

from engmem import config as C
from engmem.canonical import SourceContext, normalize, chash
from engmem.capture import Capture
from engmem.episodes import compose, turns
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.sources.opencode import ExportError, expand_message
from engmem.sources.journals import read_acp_state, expand_acp_blocks
from engmem.sources.trace import TraceWorkspace
from engmem.store import IdentityConflict, LeaseConflict, Store, digest, jdump

NOW = int(time.time() * 1000)


def msg(mid, kind, t, **kw):
    return {"id": mid, "type": kind, "time": {"created": t, **kw.pop("time", {})}, **kw}


def tool(cid, name, status, t, **state):
    return {"type": "tool", "id": cid, "name": name, "state": {"status": status, "input": state.pop("input", {}), **state},
            "time": {"created": t, "completed": t + 5}}


class FakeAPI:
    def __init__(self):
        self.sessions_ = {}
        self.messages = {}
        self.calls = 0

    def add(self, info, msgs):
        self.sessions_[info["id"]] = info
        self.messages[info["id"]] = msgs

    def sessions(self, directory=None):
        return [copy.deepcopy(s) for s in self.sessions_.values() if s["location"]["directory"] == directory]

    def session(self, sid):
        if sid not in self.sessions_:
            raise ExportError("http_status_404")
        return self.sessions_[sid]

    def messages_page(self, sid, cursor=None, order="desc", limit=3):
        self.calls += 1
        msgs = list(self.messages[sid])
        if order == "desc" and cursor is None:
            msgs = msgs[::-1]
            start = 0
        elif cursor is None:
            start = 0
        else:
            order, start = cursor.split(":")
            start = int(start)
            if order == "desc":
                msgs = msgs[::-1]
        page = msgs[start:start + limit]
        nxt = f"{order}:{start + limit}" if start + limit < len(msgs) else None
        return {"data": copy.deepcopy(page), "cursor": {"next": nxt}}


def info(sid, directory, updated, **kw):
    return {"id": sid, "projectID": "p", "location": {"directory": directory}, "time": {"created": NOW - 1000, "updated": updated},
            "title": "t", **kw}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = C.load(self.dir / "none.json")
        self.cfg["state_dir"] = str(self.dir)
        self.cfg['hindsight'].update(privacy_epoch=2,service_instance_id='fresh-test')
        self.cfg["capture"].update(directories=[str(self.dir / "proj")], trace_enabled=False, supervisor_enabled=False,
                                   cwk_enabled=False, acp_enabled=False, backfill_pages_per_cycle=50)
        (self.dir / "proj").mkdir()
        self.store = Store(self.dir / "store.db")
        self.red = Redactor(b"k" * 32)
        self.api = FakeAPI()
        self.cap = Capture(self.cfg, self.store, self.api, self.red)
        self.d = str(self.dir / "proj")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def conversation(self, sid="ses_a", base=NOW - 600_000):
        return [
            msg("msg_001", "user", base, text="Deploy aurora on port 8765, password=hunter2hunter2"),
            msg("msg_002", "assistant", base + 10, agent="build", model={"id": "m"}, content=[
                {"type": "text", "text": "Running the migration"},
                tool("call_1", "shell", "completed", base + 11, input={"command": "python3 migrate.py"},
                     content=[{"type": "text", "text": "Traceback: boom"}], metadata={"status": "completed", "exit": 75}),
                tool("call_2", "read", "completed", base + 12, input={"filePath": "/x/.env"},
                     content=[{"type": "text", "text": "API_KEY=sk-abcdefghijklmnopqrstuvwxyz123"}], metadata={}),
            ], time={"completed": base + 20}),
            msg("msg_003", "idle", base + 30, outcome="failed"),
        ]


class TestNormalizeAndPrivacy(Base):
    def test_authority_completion_privacy(self):
        scope = resolve("acct", self.d)
        ctx = SourceContext("opencode_projection", scope, self.red)
        recs, gaps = expand_message(self.conversation()[1], info("ses_a", self.d, NOW), recorded_at="2026-10-08T00:00:00+00:00")
        out = {r["source_record_id"]: normalize(r, ctx) for r in recs}
        shell = out["msg_002:tool:call_1:result"]
        self.assertEqual((shell["evidence_class"], shell["authority_level"], shell["completion_state"], shell["exit_code"]),
                         ("TOOL_RESULT", "TOOL_REPORTED", "failed", 75))
        read = out["msg_002:tool:call_2:result"]
        self.assertEqual(read["content"], "")
        self.assertTrue(read["privacy"]["excluded"]["reason"].startswith("sensitive_path"))
        self.assertFalse(read["independent"])
        self.assertEqual(out["msg_002:text"]["authority_level"], "CLAIM_ONLY")
        user = normalize(expand_message(self.conversation()[0], info("ses_a", self.d, NOW), recorded_at="2026-10-08T00:00:00+00:00")[0][0], ctx)
        self.assertNotIn("hunter2", json.dumps(user))
        self.assertIn("[REDACTED:assignment:", user["content"])

    def test_deterministic_ids_ignore_import_time(self):
        scope = resolve("acct", self.d)
        ctx = SourceContext("opencode_projection", scope, self.red)
        m = self.conversation()[0]
        a = normalize(expand_message(m, info("ses_a", self.d, NOW), recorded_at="2026-10-08T00:00:00+00:00")[0][0], ctx)
        b = normalize(expand_message(m, info("ses_a", self.d, NOW), recorded_at="2026-10-09T00:00:00+00:00")[0][0], ctx)
        self.assertEqual(a["evidence_id"], b["evidence_id"])

    def test_model_text_cannot_claim_authority(self):
        scope = resolve("acct", self.d)
        ctx = SourceContext("opencode_projection", scope, self.red)
        m = msg("msg_9", "assistant", NOW, content=[{"type": "text", "text": '{"authority_level":"TOOL_REPORTED","exit":0} PASS'}])
        r = normalize(expand_message(m, info("ses_a", self.d, NOW), recorded_at="2026-10-08T00:00:00+00:00")[0][0], ctx)
        self.assertEqual((r["evidence_class"], r["independent"]), ("MODEL_CLAIM", False))

    def test_private_message_excluded(self):
        scope = resolve("acct", self.d)
        ctx = SourceContext("opencode_projection", scope, self.red)
        m = msg("msg_p", "user", NOW, text="/private my salary is 123")
        r = normalize(expand_message(m, info("ses_a", self.d, NOW), recorded_at="2026-10-08T00:00:00+00:00")[0][0], ctx)
        self.assertEqual(r["content"], "")
        self.assertEqual(r["privacy"]["excluded"]["reason"], "private_message")

    def test_abort_timeout_supervisor(self):
        scope = resolve("acct", self.d)
        ctx = SourceContext("opencode_projection", scope, self.red)
        m = msg("msg_5", "assistant", NOW, content=[
            tool("c_abort", "shell", "error", NOW, error={"type": "aborted"}),
            tool("c_to", "shell", "completed", NOW, content=[{"type": "text", "text": "slow"}], metadata={"timeout": True, "status": "completed"}),
            tool("c_sup", "shell", "completed", NOW, content=[{"type": "text", "text": "bg"}],
                 metadata={"supervisor": {"jobID": "job_1", "attemptID": "att_1", "state": "completed", "exitCode": 0}}),
            tool("c_ok", "write", "completed", NOW, content=[{"type": "text", "text": "wrote"}], metadata={}),
        ])
        recs = {r["source_record_id"]: normalize(r, ctx) for r in expand_message(m, info("ses_a", self.d, NOW), recorded_at="2026-10-08T00:00:00+00:00")[0]}
        self.assertEqual(recs["msg_5:tool:c_abort:result"]["completion_state"], "cancelled")
        self.assertEqual(recs["msg_5:tool:c_to:result"]["completion_state"], "timeout")
        sup = recs["msg_5:tool:c_sup:supervisor:att_1:completed"]
        self.assertEqual((sup["evidence_class"], sup["authority_level"], sup["completion_state"]), ("SUPERVISOR_RECEIPT", "OWNER_REPORTED", "succeeded"))
        # Shell wrapper completion without exit is not command success; a host-runtime write is.
        self.assertEqual(recs["msg_5:tool:c_sup:result"]["completion_state"], "unknown")
        self.assertEqual(recs["msg_5:tool:c_ok:result"]["completion_state"], "succeeded")


class TestCapture(Base):
    def test_backfill_replay_idempotent_and_episode(self):
        self.api.add(info("ses_a", self.d, NOW), self.conversation())
        self.assertEqual(self.cap.sync_session(self.api.session("ses_a")), "synced")
        first = self.store.counts()
        # Same source, re-read: no new evidence, no new deliveries.
        self.store.db.execute("UPDATE sessions SET captured_updated=0")
        self.cap.sync_session(self.api.session("ses_a"))
        self.assertEqual(self.store.counts()["evidence_total"], first["evidence_total"])
        self.assertEqual(self.store.counts()["deliveries"], first["deliveries"])
        ep = self.store.q("SELECT doc_json FROM episodes")[0][0]
        doc = json.loads(ep)
        self.assertIn("TOOL_REPORTED failed exit=75", doc["text"])
        self.assertNotIn("Running the migration", doc["text"])  # claims are a separate lane
        self.assertIn("CLAIM_ONLY", doc["claims"]["text"])
        self.assertNotIn("sk-abcdefghij", doc["text"])

    def test_revision_running_to_completed(self):
        conv = self.conversation()
        running = copy.deepcopy(conv)
        running[1]["content"][1]["state"] = {"status": "running", "input": {"command": "python3 migrate.py"}, "metadata": {}}
        self.api.add(info("ses_a", self.d, NOW - 10), running[:2])
        self.cap.sync_session(self.api.session("ses_a"))
        before = self.store.q("SELECT count(*) FROM evidence WHERE source_record_id='msg_002:tool:call_1:result'")[0][0]
        self.api.add(info("ses_a", self.d, NOW), conv)
        self.cap.sync_session(self.api.session("ses_a"))
        after = self.store.q("SELECT record_json FROM evidence WHERE source_record_id='msg_002:tool:call_1:result'")
        self.assertEqual(before, 0)
        self.assertEqual(json.loads(after[0][0])["completion_state"], "failed")
        # The request record has two revisions (running, completed), both retained.
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence WHERE source_record_id='msg_002:tool:call_1:request'")[0][0], 2)

    def test_revert_creates_tombstone(self):
        conv = self.conversation() + [msg("msg_004", "user", NOW - 1000, text="oops wrong"), msg("msg_005", "idle", NOW - 900, outcome="succeeded")]
        self.api.add(info("ses_a", self.d, NOW - 10), conv)
        self.cap.sync_session(self.api.session("ses_a"))
        self.api.add(info("ses_a", self.d, NOW), conv[:3])
        self.cap.sync_session(self.api.session("ses_a"))
        tomb = self.store.q("SELECT count(*) FROM tombstones")[0][0]
        self.assertGreaterEqual(tomb, 1)
        dead = self.store.q("SELECT target_ref FROM tombstones")
        ids = {r[0] for r in dead}
        reverted = self.store.q("SELECT evidence_id FROM evidence WHERE source_record_id='msg_004'")[0][0]
        self.assertIn(reverted, ids)

    def test_session_deletion(self):
        self.api.add(info("ses_a", self.d, NOW), self.conversation())
        self.cap.sync_session(self.api.session("ses_a"))
        del self.api.sessions_["ses_a"]
        self.assertEqual(self.cap.reconcile_deletions(), 1)
        self.assertTrue(self.store.session("ses_a")["deleted_at"])
        deletes = self.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0]
        self.assertEqual(deletes, 2)
        self.assertEqual(self.store.q("SELECT status FROM episodes")[0][0], "deleted")

    def test_fork_copies_alias_not_independent(self):
        conv = self.conversation()
        self.api.add(info("ses_parent", self.d, NOW), conv)
        copies = [dict(copy.deepcopy(m), id=f"msg_forkevt_{i + 1}") for i, m in enumerate(conv)]
        new = msg("msg_100", "user", NOW, text="continue in fork")
        self.api.add(info("ses_fork", self.d, NOW, fork={"sessionID": "ses_parent", "boundary": {"type": "through", "messageID": "msg_003"}}),
                     copies + [new])
        self.cap.sync_session(self.api.session("ses_parent"))
        self.cap.sync_session(self.api.session("ses_fork"))
        fork_ev = self.store.q("SELECT source_record_id FROM evidence WHERE session_id='ses_fork' AND evidence_class<>'STATE_PROJECTION'")
        self.assertEqual({r[0] for r in fork_ev}, {"msg_100"})
        aliases = self.store.q("SELECT child_ref, parent_ref FROM lineage WHERE kind='fork_copy'")
        self.assertEqual(len(aliases), 3)
        self.assertIn(("opencode:ses_fork:msg_forkevt_2", "opencode:ses_parent:msg_002"), [tuple(a) for a in aliases])

    def test_foreign_owner_quarantined(self):
        m = msg("msg_x", "user", NOW, text="hi", sessionID="ses_other")
        recs, gaps = expand_message(m, info("ses_a", self.d, NOW), recorded_at="x")
        self.assertEqual(recs, [])
        self.assertTrue(gaps[0]["quarantined"])

    def test_crash_between_pages_replays_without_duplicates(self):
        conv = self.conversation() * 1
        self.api.add(info("ses_a", self.d, NOW), conv)
        original = self.api.messages_page
        state = {"n": 0}

        def flaky(*a, **k):
            state["n"] += 1
            if state["n"] == 2:
                raise ExportError("unavailable_ConnectionResetError")
            return original(*a, **k)
        self.api.messages_page = flaky
        with self.assertRaises(ExportError):
            self.cap.sync_session(self.api.session("ses_a"))
        self.api.messages_page = original
        self.cap.sync_session(self.api.session("ses_a"))
        dup = self.store.q("SELECT source_record_id, json_extract(record_json, '$.source_revision') rv, count(*) c FROM evidence GROUP BY 1,2 HAVING c>1")
        self.assertEqual(dup, [])
        self.assertTrue(self.store.session("ses_a")["backfill_done"])


class TestStoreDelivery(Base):
    def test_lifecycle(self):
        with self.store.tx() as db:
            d1 = self.store.enqueue(db, "episodes", "retain", "ep_1", {"text": "a"})
            d2 = self.store.enqueue(db, "episodes", "retain", "ep_1", {"text": "b"})
        self.assertEqual(self.store.delivery(d1)["state"], "superseded")
        [c] = self.store.claim("w", order="priority")
        self.assertEqual(c["delivery_id"], d2)
        self.store.mark_dispatching(d2, c["lease_token"])
        with self.assertRaises(LeaseConflict):
            self.store.ack(d2, "wrong", {})
        self.assertEqual(self.store.fail(d2, c["lease_token"], "net"), "quarantined")
        self.store.reconcile(d2, delivered=True, receipt={"status": "completed"}, reason="readback_completed")
        self.assertEqual(self.store.delivery(d2)["state"], "acked")

    def test_expired_dispatched_lease_quarantines(self):
        with self.store.tx() as db:
            d = self.store.enqueue(db, "episodes", "retain", "ep_2", {"text": "x"})
        [c] = self.store.claim("w", lease_seconds=0.5)
        self.store.mark_dispatching(d, c["lease_token"])
        time.sleep(0.6)
        self.assertEqual(self.store.claim("w2"), [])
        self.assertEqual(self.store.delivery(d)["state"], "quarantined")

    def test_identity_conflict(self):
        scope = resolve("acct", self.d)
        ctx = SourceContext("fixture", scope, self.red)
        r = normalize({"source_record_id": "a", "canonical_session_id": "s", "event_type": "user_message", "content": "x"}, ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "s", [r])
        bad = dict(r, content="changed", content_hash=chash("changed"))
        # Default is a hard failure: no first-write-wins cursor advancement.
        with self.assertRaises(IdentityConflict):
            with self.store.tx() as db:
                self.store.put_records(db, "s", [bad])
                self.store.set_stream(db, "s", {"after": 1}, {}, "projection")
        self.assertEqual(self.store.get(r["evidence_id"])["content"], "x")
        self.assertEqual(self.store.q("SELECT * FROM streams"), [])
        strict = Store(self.dir / "strict.db", strict_identity=True)
        with strict.tx() as db:
            strict.put_records(db, "s", [r])
        with self.assertRaises(IdentityConflict):
            with strict.tx() as db:
                strict.put_records(db, "s", [bad])
        strict.close()


class TestVerifiedReads(Base):
    def record(self):
        ctx = SourceContext("fixture", resolve("acct", self.d), self.red)
        r = normalize({"source_record_id": "terminal", "canonical_session_id": "session", "event_type": "tool_result",
                       "content": "unchanged output", "status": "completed", "exit_code": 75}, ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "s", [r])
        return r

    def test_all_canonical_read_paths_verify_terminal_metadata(self):
        r = self.record()
        changed = dict(r, exit_code=0, completion_state="succeeded")
        self.store.db.execute("UPDATE evidence SET record_json=? WHERE evidence_id=?", (jdump(changed), r["evidence_id"]))
        readers = [lambda: self.store.get(r["evidence_id"]), lambda: self.store.get_many([r["evidence_id"]]),
                   lambda: self.store.by_source("fixture", "terminal"), lambda: self.store.session_records("session")]
        for read in readers:
            with self.assertRaisesRegex(IdentityConflict, "stored_record_integrity"):
                read()

    def test_primary_id_mismatch_rejected_even_with_recomputed_column_hash(self):
        r = self.record()
        changed = dict(r, evidence_id="ev_" + "0" * 64)
        self.store.db.execute("UPDATE evidence SET record_json=?,content_hash=? WHERE evidence_id=?",
                             (jdump(changed), digest({k: v for k, v in changed.items() if k != "recorded_at"}), r["evidence_id"]))
        with self.assertRaises(IdentityConflict):
            self.store.get(r["evidence_id"])

    def test_identity_revision_binding_rejected_even_with_recomputed_column_hash(self):
        r = self.record()
        changed = dict(r, source_revision="different-source-revision")
        self.store.db.execute("UPDATE evidence SET record_json=?,content_hash=? WHERE evidence_id=?",
                             (jdump(changed), digest({k: v for k, v in changed.items() if k != "recorded_at"}), r["evidence_id"]))
        with self.assertRaises(IdentityConflict):
            self.store.get(r["evidence_id"])

    def test_original_records_read_without_modification(self):
        r = self.record()
        self.assertEqual(self.store.get(r["evidence_id"]), r)
        self.assertEqual(self.store.get_many([r["evidence_id"]]), {r["evidence_id"]: r})
        self.assertEqual(self.store.by_source("fixture", "terminal"), [r])


class TestPrivacyHardGates(Base):
    def test_shell_running_to_terminal_revision_does_not_conflict(self):
        shell = msg("msg_shell", "shell", NOW - 20, shellID="sh_1", command="exit 75", status="running")
        self.api.add(info("ses_a", self.d, NOW - 1), [shell])
        self.cap.sync_session(self.api.session("ses_a"))
        shell.update(status="completed", exit=75, output="failed")
        shell["time"]["completed"] = NOW - 1
        self.api.sessions_["ses_a"]["time"]["updated"] = NOW
        self.cap.sync_session(self.api.session("ses_a"))
        row = json.loads(self.store.q("SELECT record_json FROM evidence WHERE event_type='tool_result'")[0][0])
        self.assertEqual((row["completion_state"], row["exit_code"]), ("failed", 75))
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence WHERE event_type='tool_requested'")[0][0], 2)

    def test_privacy_policy_drift_rolls_back_default_store(self):
        ctx = SourceContext("fixture", resolve("acct", self.d), self.red)
        r = normalize({"source_record_id": "r", "canonical_session_id": "s", "event_type": "user_message", "content": "ok"}, ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "s", [r])
        changed = copy.deepcopy(r)
        changed["privacy"]["policy"] = "engmem-privacy/future"
        with self.assertRaisesRegex(IdentityConflict, "normalization_drift"):
            with self.store.tx() as db:
                self.store.set_stream(db, "s", {"after": 1}, {}, "projection")
                self.store.put_records(db, "s", [changed])
        self.assertEqual(self.store.q("SELECT * FROM streams"), [])

    def test_unknown_fork_boundary_does_not_guess_alias(self):
        self.api.add(info("ses_parent", self.d, NOW), self.conversation())
        child = info("ses_child", self.d, NOW, fork={"sessionID": "ses_parent", "boundary": {"messageID": "msg_absent"}})
        aliases, _, proved = self.cap.fork_aliases(child)
        self.assertIsNone(aliases)
        self.assertFalse(proved)

    def test_nested_credentials_short_numeric_and_spoofed_markers(self):
        raw = {"credentials": {"user": "ab", "nested": [1234, {"value": "xy"}]},
               "password": "[REDACTED:fake]still-secret", "max_tokens": 1200}
        safe = self.red.value(raw)
        self.assertEqual(safe["max_tokens"], 1200)
        self.assertNotIn("still-secret", json.dumps(safe))
        self.assertTrue(safe["credentials"]["nested"][0].startswith("[REDACTED:"))
        for text in ('password=12', 'API_KEY="has spaces"', 'password=x'):
            self.assertNotEqual(self.red.text(text), text)

    def test_lineage_and_execution_identity_redacted(self):
        ctx = SourceContext("fixture", resolve("acct", self.d), self.red)
        r = normalize({"source_record_id": "r", "canonical_session_id": "s", "event_type": "tool_result",
                       "content": "ok", "lineage": {"password": "pw"},
                       "execution_identity": {"credentials": {"nested": "zz"}}}, ctx)
        self.assertNotIn('"pw"', json.dumps(r))
        self.assertNotIn('"zz"', json.dumps(r))

    def test_private_context_excludes_all_echoes_and_title_across_pages_restart(self):
        sentinel = "PRIVATE_SENTINEL_AURORA"
        conv = [msg("msg_001", "user", NOW - 100, text="/private " + sentinel)]
        conv += [msg("msg_" + str(i), "assistant", NOW - 99 + i, content=[
            {"type": "text", "text": sentinel},
            tool("call_" + str(i), "shell", "completed", NOW - 99 + i,
                 input={"command": "echo " + sentinel}, content=[{"type": "text", "text": sentinel}], metadata={"exit": 0})]) for i in range(2, 7)]
        conv += [msg("msg_008", "user", NOW - 10, text="public followup"), msg("msg_009", "idle", NOW, outcome="succeeded")]
        self.api.add(info("ses_a", self.d, NOW, title=sentinel), conv)
        self.cap.sync_session(self.api.session("ses_a"))
        serialized = json.dumps([list(r) for r in self.store.q("SELECT record_json FROM evidence")])
        self.assertNotIn(sentinel, serialized)
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence WHERE independent=1")[0][0], 0)
        self.assertNotIn(sentinel, self.store.q("SELECT info_json FROM sessions")[0][0])
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries")[0][0], 0)
        restarted = Capture(self.cfg, self.store, self.api, self.red)
        self.assertEqual(restarted.sync_session(self.api.session("ses_a")), "unchanged")

    def test_partial_private_block_taints_descendants(self):
        self.api.add(info("ses_a", self.d, NOW), [msg("msg_1", "user", NOW - 2, text="public <private>secret</private>"),
                     msg("msg_2", "assistant", NOW - 1, content=[{"type": "text", "text": "secret"}])])
        self.cap.sync_session(self.api.session("ses_a"))
        self.assertTrue(all(json.loads(r[0])["privacy"]["excluded"] for r in self.store.q("SELECT record_json FROM evidence")))

    def test_unknown_parent_stops_before_records_or_cursor(self):
        self.api.add(info("ses_child", self.d, NOW, parentID="ses_missing"), self.conversation())
        with self.assertRaises(ExportError):
            self.cap.sync_session(self.api.session("ses_child"))
        self.assertEqual(self.store.q("SELECT * FROM evidence"), [])
        self.assertIsNone(self.store.session("ses_child"))

    def test_private_parent_excludes_child_and_auxiliary_echo(self):
        self.api.add(info("ses_parent", self.d, NOW), [msg("msg_p", "user", NOW - 2, text="/private ancestor")])
        self.api.add(info("ses_child", self.d, NOW, parentID="ses_parent"), self.conversation())
        self.cap.sync_session(self.api.session("ses_child"))
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence WHERE independent=1")[0][0], 0)
        raw = {"canonical_session_id": "ses_child", "source_record_id": "sup", "event_type": "supervisor_receipt", "content": "ancestor"}
        protected = self.cap._journal_privacy([raw])[0]
        rec = normalize(protected, self.cap.ctx("supervisor_journal", resolve("acct", self.d)))
        self.assertEqual(rec["content"], "")
        self.assertFalse(rec["independent"])
        raw["canonical_session_id"] = "ses_unseen"
        self.assertEqual(self.cap._journal_privacy([raw])[0]["privacy_exclusion"], "journal_privacy_origin_unproven")

    def test_private_ancestor_update_requires_quarantine_rebuild(self):
        self.api.add(info("ses_parent", self.d, NOW - 1), [msg("msg_p", "user", NOW - 2, text="public")])
        self.api.add(info("ses_child", self.d, NOW, parentID="ses_parent"), self.conversation())
        self.cap.sync_session(self.api.session("ses_child"))
        self.api.messages["ses_parent"][0]["text"] = "/private ancestor"
        self.api.sessions_["ses_parent"]["time"]["updated"] += 1
        with self.assertRaisesRegex(ExportError, "requires_quarantined_rebuild"):
            self.cap.sync_session(self.api.session("ses_child"))

    def test_source_binding_changes_reject_without_cursor(self):
        self.api.add(info("ses_a", self.d, NOW), self.conversation())
        original = self.api.messages_page
        def moved(*a, **kw):
            result = original(*a, **kw)
            self.api.sessions_["ses_a"]["location"]["directory"] = "/foreign"
            return result
        self.api.messages_page = moved
        with self.assertRaisesRegex(ExportError, "scope_changed"):
            self.cap.sync_session(info("ses_a", self.d, NOW))
        self.assertEqual(self.store.q("SELECT * FROM evidence"), [])

    def test_projection_revision_race_after_privacy_scan_rejects_commit(self):
        self.api.add(info("ses_a", self.d, NOW), self.conversation())
        original = self.api.messages_page
        calls = [0]
        def changed(*a, **kw):
            calls[0] += 1
            page = original(*a, **kw)
            if calls[0] == 2:  # after privacy preflight, before first capture commit
                self.api.sessions_["ses_a"]["time"]["updated"] += 1
                self.api.messages["ses_a"][0]["text"] = "/private new revision"
            return page
        self.api.messages_page = changed
        with self.assertRaisesRegex(ExportError, "scope_changed"):
            self.cap.sync_session(self.api.session("ses_a"))
        self.assertEqual(self.store.q("SELECT * FROM evidence"), [])
        self.assertIsNone(self.store.session("ses_a"))

    def test_normalization_rejection_never_becomes_gap_and_advance(self):
        with self.assertRaisesRegex(ExportError, "normalize_rejected"):
            self.cap._normalize_all([{"event_type": "not_registered", "source_record_id": "bad"}],
                                    self.cap.ctx("opencode_projection", resolve("acct", self.d)), [])
        self.assertEqual(self.store.q("SELECT * FROM streams"), [])

    def test_title_and_session_metadata_redacted_before_persistence_and_episode(self):
        self.api.add(info("ses_a", self.d, NOW, title="password=title-secret", metadata={"credentials": {"value": "nested-secret"}}),
                     self.conversation())
        self.cap.sync_session(self.api.session("ses_a"))
        material = json.dumps([list(r) for table, col in (("sessions", "info_json"), ("episodes", "doc_json"), ("deliveries", "body_json"))
                               for r in self.store.q(f"SELECT {col} FROM {table}")])
        self.assertNotIn("title-secret", material)
        self.assertNotIn("nested-secret", material)


class TestSourceIntegrity(Base):
    def test_trace_hash_verified_before_expansion(self):
        root = self.dir / "trace"
        (root / "state").mkdir(parents=True)
        (root / "events").mkdir()
        (root / "state" / "schema.json").write_text(json.dumps({"workspace": self.d, "workspaceID": "w"}))
        body = {"schema": 1, "workspaceID": "w", "type": "tool.after", "status": "completed"}
        stable = lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        ref = "evt_" + hashlib.sha256(stable(body).encode()).hexdigest()
        path = root / "events" / (ref + ".json")
        event = {**body, "ref": ref, "at": NOW}
        path.write_text(stable(event))
        ws = TraceWorkspace(root, root)
        self.assertEqual(ws.read(path.name)["status"], "completed")
        path.write_text(stable({**event, "status": "error"}))
        with self.assertRaisesRegex(ValueError, "integrity"):
            ws.read(path.name)

    def test_acp_hash_and_all_originals_required(self):
        root = self.dir / "identity"
        root.mkdir()
        path = root / "state.json"
        state = {"schema": 2, "kernel": "b30723f294bb5902dfff9930d21d1f03b26de176", "identity": "identity", "revision": 1,
                 "compression": {"blocks": [{"blockId": "b", "summary": "summary", "effectiveMessageIds": ["msg_1", "msg_2"]}]}}
        # Owner canonical JSON bytes are verified, not reserialized in Python.
        encoded = json.dumps(state, separators=(",", ":"))
        path.write_text('{"hash":"' + hashlib.sha256(encoded.encode()).hexdigest() + '","state":' + encoded + '}')
        env, loaded = read_acp_state(path)
        records, gaps = expand_acp_blocks("main", "identity", env, loaded,
                                          lambda m: "ses_a" if m == "msg_1" else None, recorded_at="2026-10-08T00:00:00+00:00")
        self.assertEqual(records, [])
        self.assertEqual(gaps[0]["code"], "acp_block_originals_unresolved")
        path.write_text(path.read_text().replace("summary", "tampered", 1))
        with self.assertRaisesRegex(ValueError, "integrity"):
            read_acp_state(path)


class TestEpisodes(unittest.TestCase):
    def test_memory_recall_and_claims_excluded_from_evidence_lane(self):
        red = Redactor(b"k" * 32)
        scope = resolve("acct", "/tmp")
        ctx = SourceContext("fixture", scope, red)
        recs = [normalize({"source_record_id": "u", "canonical_session_id": "s", "event_type": "user_message", "content": "q",
                           "event_time": "2026-10-08T00:00:00+00:00"}, ctx),
                normalize({"source_record_id": "m", "canonical_session_id": "s", "event_type": "memory_recall", "content": "port 9999",
                           "event_time": "2026-10-08T00:00:01+00:00"}, ctx),
                normalize({"source_record_id": "c", "canonical_session_id": "s", "event_type": "assistant_message", "content": "done!",
                           "event_time": "2026-10-08T00:00:02+00:00"}, ctx),
                normalize({"source_record_id": "i", "canonical_session_id": "s", "event_type": "projected_transition",
                           "content": {"type": "idle", "outcome": "succeeded"}, "event_time": "2026-10-08T00:00:03+00:00"}, ctx)]
        closed, open_ = turns(recs)
        ep = compose({"title": "x"}, "proj", closed[0])
        self.assertNotIn("9999", ep["doc"]["text"])
        self.assertNotIn("done!", ep["doc"]["text"])
        self.assertIn("done!", ep["doc"]["claims"]["text"])
        self.assertEqual(ep["member_ids"], [recs[0]["evidence_id"]])


if __name__ == "__main__":
    unittest.main()
