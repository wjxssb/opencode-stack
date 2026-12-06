"""A record says where it came from in the code only as far as its source states it: the step from Core's execution journal, the HEAD from a
checkpoint's vcs, the snapshot from the assistant row, the version from the session row. Absent stays absent, and none of it is part of a record's identity."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from engmem.canonical import SourceContext, normalize
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.sources.execution import CheckpointIndex, CodeOrigins, StepIndex, stated_origin
from engmem.store import IdentityConflict, Store, digest
from engmem.tests.test_coordinator import CoordinatorBoundary

SID, MID, CALL = "ses_test", "msg_tool", "call_abc"
HEAD = "d737988ba29b34be8f3a91b8b62eb227374f345d"
TREE = "7e6fa61c86966ebc8e68ed7fa230047d763df290"
SHA = "a" * 64


def canonical(value):
    """Core's eventHash input (execution/journal.ts): sorted keys, JSON.stringify of the rest."""
    if isinstance(value, list):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + canonical(value[k]) for k in sorted(value)) + "}"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def segment(path, events, *, writer="1-1", tail=""):
    prev, out = "", []
    for seq, fields in enumerate(events, 1):
        body = {**fields, "seq": seq, "at": 1000 + seq, "writer": writer, "prev": prev}
        prev = hashlib.sha256(canonical(body).encode()).hexdigest()
        out.append(json.dumps({**body, "hash": prev}))
    Path(path).write_text("\n".join(out) + "\n" + tail)


def running(step="step_1", call=CALL, message=MID, session=SID, **extra):
    return {"step_id": step, "state": "RUNNING", "session_id": session, "message_id": message, "call_id": call, "tool": "write", **extra}


def checkpoint(root, *, call=CALL, session=SID, message=MID, name="one", status="completed", vcs=None, entries=None):
    """One record as Core writes it: workspaces/<directory hash>/<id>.json."""
    directory = Path(root) / "workspaces" / "w"
    directory.mkdir(parents=True, exist_ok=True)
    value = {"version": 1, "id": name, "at": 5, "status": status, "automatic": True,
             "origin": {"sessionID": session, "messageID": message, "callID": call, "tool": "write"},
             "entries": entries if entries is not None else [{"path": "/repo/a.py", "before": {"kind": "absent"}, "after": {"kind": "file", "sha256": SHA}}],
             **({"vcs": vcs} if vcs is not None else {})}
    (directory / (name + ".json")).write_text(json.dumps(value))


class Steps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_a_step_is_what_the_journal_says_of_this_session_message_and_call(self):
        segment(self.dir / "journal-1-1.jsonl", [running(), {"step_id": "step_1", "state": "COMMITTED"}])
        steps = StepIndex(self.dir)
        steps.refresh()
        self.assertEqual(steps.lookup(SID, MID, CALL)["step_id"], "step_1")
        self.assertEqual(steps.lookup(SID, MID, CALL)["state"], "COMMITTED")
        for session, message, call in (("ses_other", MID, CALL), (SID, "msg_other", CALL), (SID, MID, "call_other"), (SID, MID, None)):
            self.assertIsNone(steps.lookup(session, message, call))

    def test_an_id_derived_from_the_session_and_call_is_never_offered(self):
        """Core derives a step id from session and call, so it could be computed: a step nobody recorded would then be claimed."""
        steps = StepIndex(self.dir)
        steps.refresh()
        self.assertIsNone(steps.lookup(SID, MID, CALL))

    def test_only_new_lines_are_read_and_a_torn_tail_waits(self):
        file = self.dir / "journal-1-1.jsonl"
        segment(file, [running()], tail='{"step_id":"step_1","sta')
        steps = StepIndex(self.dir)
        steps.refresh()
        self.assertEqual(steps.lookup(SID, MID, CALL)["state"], "RUNNING")
        segment(file, [running(), {"step_id": "step_1", "state": "FAILED"}])
        steps.refresh()
        self.assertEqual(steps.lookup(SID, MID, CALL)["state"], "FAILED")

    def test_a_sealed_segment_is_the_same_segment(self):
        file = self.dir / "journal-1-1.jsonl"
        segment(file, [running()])
        steps = StepIndex(self.dir)
        steps.refresh()
        sealed = file.with_suffix(".sealed")
        file.rename(sealed)
        steps.refresh()
        self.assertEqual(steps.broken, 0)
        self.assertEqual(steps.lookup(SID, MID, CALL)["step_id"], "step_1")

    def test_a_line_that_breaks_the_chain_ends_what_is_believed_of_that_segment(self):
        file = self.dir / "journal-1-1.jsonl"
        segment(file, [running(), running(step="step_2", call="call_2")])
        lines = file.read_text().splitlines()
        forged = json.loads(lines[1])
        forged["call_id"] = "call_forged"
        file.write_text(lines[0] + "\n" + json.dumps(forged) + "\n")
        steps = StepIndex(self.dir)
        steps.refresh()
        self.assertEqual(steps.broken, 1)
        self.assertEqual(steps.lookup(SID, MID, CALL)["step_id"], "step_1")
        self.assertIsNone(steps.lookup(SID, MID, "call_forged"))

    def test_the_index_is_bounded(self):
        segment(self.dir / "journal-1-1.jsonl", [running(step=f"step_{n}", call=f"call_{n}") for n in range(50)])
        steps = StepIndex(self.dir, max_steps=10)
        steps.refresh()
        self.assertIsNone(steps.lookup(SID, MID, "call_0"))
        self.assertEqual(steps.lookup(SID, MID, "call_49")["step_id"], "step_49")
        self.assertLessEqual(len(steps._steps), 10)
        self.assertLessEqual(len(steps._calls), 10)

    def test_a_missing_directory_is_nothing_known(self):
        steps = StepIndex(self.dir / "nowhere")
        steps.refresh()
        self.assertIsNone(steps.lookup(SID, MID, CALL))


class Checkpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_head_and_after_hash_of_this_call(self):
        checkpoint(self.root, vcs=[{"toplevel": "/repo", "head": HEAD, "branch": "main", "dirty": ["a.py", "b.py"]}])
        index = CheckpointIndex(self.root)
        index.refresh()
        found = index.lookup(SID, MID, CALL)
        self.assertEqual(found["id"], "one")
        self.assertEqual(found["git"], [{"toplevel": "/repo", "head": HEAD, "branch": "main", "dirty": 2}])
        self.assertEqual(found["files"], [{"path": "/repo/a.py", "sha256": SHA}])
        for other in (("ses_other", MID, CALL), (SID, "msg_other", CALL), (SID, MID, "call_other")):
            self.assertIsNone(index.lookup(*other))

    def test_a_repository_with_no_head_says_no_head(self):
        checkpoint(self.root, vcs=[{"toplevel": "/repo", "dirty": []}, {"paths": ["/x"], "reason": "not a git repository"}])
        index = CheckpointIndex(self.root)
        index.refresh()
        self.assertNotIn("git", index.lookup(SID, MID, CALL))

    def test_a_deleted_file_is_recorded_as_gone_and_an_unstated_after_is_not_a_hash(self):
        checkpoint(self.root, entries=[{"path": "/repo/gone.py", "before": {"kind": "file", "sha256": SHA}, "after": {"kind": "absent"}},
                                       {"path": "/repo/held.bin", "before": {"kind": "absent"}, "after": {"kind": "file-stat", "bytes": 9, "mode": 1, "mtime": 1}},
                                       {"path": "/repo/none.py", "before": {"kind": "absent"}}])
        index = CheckpointIndex(self.root)
        index.refresh()
        self.assertEqual(index.lookup(SID, MID, CALL)["files"], [{"path": "/repo/gone.py", "absent": True}])

    def test_an_unfinished_or_restored_checkpoint_states_nothing_until_it_completes(self):
        checkpoint(self.root, status="prepared")
        checkpoint(self.root, status="restored", name="two", call="call_two")
        index = CheckpointIndex(self.root)
        index.refresh()
        self.assertIsNone(index.lookup(SID, MID, CALL))
        self.assertIsNone(index.lookup(SID, MID, "call_two"))
        checkpoint(self.root, status="completed")
        index.refresh()
        self.assertIsNotNone(index.lookup(SID, MID, CALL))

    def test_a_call_two_checkpoints_answer_to_states_nothing(self):
        """Real ids repeat across checkpoints written days apart, which cannot be one call's. Which of them it was would be a guess."""
        checkpoint(self.root, name="one", vcs=[{"toplevel": "/repo", "head": HEAD, "dirty": []}])
        index = CheckpointIndex(self.root)
        index.refresh()
        self.assertIsNotNone(index.lookup(SID, MID, CALL))
        checkpoint(self.root, name="two", vcs=[{"toplevel": "/repo", "head": "b" * 40, "dirty": []}])
        index.refresh()
        self.assertIsNone(index.lookup(SID, MID, CALL))
        checkpoint(self.root, name="one", vcs=[{"toplevel": "/repo", "head": HEAD, "dirty": []}])
        fresh = CheckpointIndex(self.root)
        fresh.refresh()
        self.assertIsNone(fresh.lookup(SID, MID, CALL))

    def test_a_symlinked_record_is_not_followed(self):
        outside = self.root / "outside.json"
        checkpoint(self.root, name="real")
        (self.root / "workspaces" / "w" / "real.json").rename(outside)
        (self.root / "workspaces" / "w" / "link.json").symlink_to(outside)
        index = CheckpointIndex(self.root)
        index.refresh()
        self.assertIsNone(index.lookup(SID, MID, CALL))


class Stated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "execution").mkdir()
        self.origins = CodeOrigins(self.root / "execution", self.root / "file-checkpoints")

    def stated(self, **kw):
        self.origins.refresh()
        return stated_origin(self.origins, session_id=SID, message_id=MID, **kw)

    def test_with_no_source_there_is_no_origin_at_all(self):
        self.assertEqual(self.stated(call_id=CALL), {})

    def test_a_core_snapshot_is_a_tree_of_core_s_own_repository_and_never_a_git_head(self):
        origin = self.stated(row_data={"snapshot": {"start": TREE, "end": TREE, "files": []}})
        self.assertEqual(origin, {"core_snapshot": {"start": TREE, "end": TREE}})
        self.assertNotIn("git", origin)

    def test_only_the_shape_core_writes_is_taken_as_a_snapshot(self):
        for bad in ({"start": "HEAD"}, {"start": 7}, "7e6fa61c", {"start": TREE[:8]}):
            self.assertEqual(self.stated(row_data={"snapshot": bad}), {}, bad)

    def test_the_session_row_gives_a_version_and_says_that_is_where_it_came_from(self):
        origin = self.stated(session={"version": "2.0.48+local.5.9"})
        self.assertEqual(origin, {"core_version": "2.0.48+local.5.9", "core_version_from": "session_row"})

    def test_a_journal_segment_s_version_is_what_ran_and_outranks_the_session_row(self):
        segment(self.root / "execution" / "journal-1-1.jsonl", [running(core_version="2.0.60+x")])
        origin = self.stated(call_id=CALL, session={"version": "2.0.48+local.5.9"})
        self.assertEqual(origin["step_id"], "step_1")
        self.assertEqual((origin["core_version"], origin["core_version_from"]), ("2.0.60+x", "journal"))

    def test_a_subcall_names_the_step_of_the_call_that_ran_it_as_its_parent_only(self):
        segment(self.root / "execution" / "journal-1-1.jsonl", [running()])
        origin = self.stated(call_id=CALL + ":3", parent_call_id=CALL)
        self.assertEqual(origin, {"parent_step_id": "step_1"})

    def test_the_journal_s_own_files_are_a_baseline_when_it_has_them(self):
        segment(self.root / "execution" / "journal-1-1.jsonl", [
            running(), {"step_id": "step_1", "state": "COMMITTED",
                        "outputs": {"files": [{"path": "/repo/w.py", "change": "modified", "after_sha256": SHA}, {"path": "/repo/d.py", "change": "deleted"}]},
                        "inputs": {"files": [{"path": "/repo/r.py", "source": "declared", "sha256": "b" * 64}, {"path": "/repo/nohash.py", "source": "inferred"}]}}])
        origin = self.stated(call_id=CALL)
        self.assertEqual(origin["files"], [{"path": "/repo/w.py", "sha256": SHA}, {"path": "/repo/d.py", "absent": True}, {"path": "/repo/r.py", "sha256": "b" * 64}])

    def test_all_sources_together(self):
        segment(self.root / "execution" / "journal-1-1.jsonl", [running(parent_step_id="step_0")])
        checkpoint(self.root / "file-checkpoints", vcs=[{"toplevel": "/repo", "head": HEAD, "branch": "main", "dirty": []}])
        origin = self.stated(call_id=CALL, row_data={"snapshot": {"start": TREE, "end": TREE}}, session={"version": "2.0.48"})
        self.assertEqual(origin, {"step_id": "step_1", "parent_step_id": "step_0", "git": [{"toplevel": "/repo", "head": HEAD, "branch": "main", "dirty": 0}],
                                  "files": [{"path": "/repo/a.py", "sha256": SHA}], "core_snapshot": {"start": TREE, "end": TREE},
                                  "core_version": "2.0.48", "core_version_from": "session_row"})


class Normalized(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.scope = resolve("account", self.tmp.name)
        self.redactor = Redactor(b"k" * 32)
        self.raw = {"event_type": "tool_result", "source_record_id": "msg:tool:result", "canonical_session_id": SID, "source_revision": "r",
                    "source_hash": "c" * 64, "event_time": "2026-11-06T00:00:00+00:00", "recorded_at": "2026-11-06T00:00:00+00:00",
                    "content": "done", "tool_name": "read", "tool_arguments": {"filePath": "/repo/a.py"}, "tool_status": "completed", "exit_code": 0}

    def normal(self, origin=None, **raw):
        extra = {"code_origin": origin} if origin is not None else {}
        return normalize({**self.raw, **raw}, SourceContext("fixture", self.scope, self.redactor, extra=extra))

    def test_a_record_with_nothing_stated_has_no_key_and_bytes_as_before(self):
        self.assertNotIn("code_origin", self.normal())
        self.assertNotIn("code_origin", self.normal({}))

    def test_the_origin_is_not_part_of_identity_or_either_hash(self):
        plain, stated = self.normal(), self.normal({"step_id": "step_1"})
        self.assertEqual(stated["code_origin"], {"step_id": "step_1"})
        for key in ("evidence_id", "source_hash", "source_revision", "content_hash"):
            self.assertEqual(plain[key], stated[key], key)

    def test_a_tool_cannot_state_an_origin_in_its_own_record(self):
        self.assertNotIn("code_origin", self.normal(code_origin={"step_id": "step_forged", "git": [{"head": HEAD}]}))

    def test_a_credential_path_is_never_named_and_a_secret_in_a_branch_is_redacted(self):
        origin = {"files": [{"path": "/repo/.env", "sha256": SHA}, {"path": "/repo/a.py", "sha256": SHA}, {"path": "/home/x/.ssh/id_ed25519", "sha256": SHA}],
                  "git": [{"toplevel": "/repo", "head": HEAD, "branch": "fix-sk-ant-abcdefghijklmnopqrstuvwxyz012345", "dirty": 0}]}
        record = self.normal(origin)["code_origin"]
        self.assertEqual(record["files"], [{"path": "/repo/a.py", "sha256": SHA}])
        self.assertEqual(record["files_omitted"], 2)
        self.assertNotIn("abcdefghijklmnop", json.dumps(record))
        self.assertEqual(record["git"][0]["head"], HEAD)

    def test_an_excluded_record_keeps_ids_and_no_paths(self):
        origin = {"step_id": "step_1", "core_version": "2.0", "core_version_from": "session_row", "files": [{"path": "/repo/a.py", "sha256": SHA}],
                  "git": [{"toplevel": "/repo", "head": HEAD, "branch": "b", "dirty": 0}], "core_snapshot": {"start": TREE, "end": TREE}}
        record = self.normal(origin, tool_arguments={"filePath": "/home/x/.env"})
        self.assertTrue(record["privacy"]["excluded"])
        self.assertEqual(record["code_origin"], {"step_id": "step_1", "core_version": "2.0", "core_version_from": "session_row"})


class Reobserved(unittest.TestCase):
    """The same source row seen again, by a release that knows more or less of its origin, is the same record: the first answer stands."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "store.db")
        self.addCleanup(self.store.close)
        self.normal = Normalized.normal
        self.scope = resolve("account", self.tmp.name)
        self.redactor = Redactor(b"k" * 32)
        self.raw = {"event_type": "tool_result", "source_record_id": "msg:tool:result", "canonical_session_id": SID, "source_revision": "r",
                    "source_hash": "c" * 64, "event_time": "2026-11-06T00:00:00+00:00", "recorded_at": "2026-11-06T00:00:00+00:00",
                    "content": "done", "tool_name": "read", "tool_arguments": {}, "tool_status": "completed", "exit_code": 0}

    def put(self, record):
        with self.store.tx() as db:
            return self.store.put_records(db, "stream", [record])

    def test_either_way_round_is_a_duplicate_and_what_was_stored_stands(self):
        stated, plain = self.normal(self, {"step_id": "step_1"}), self.normal(self)
        self.assertEqual(self.put(stated)["inserted"], 1)
        self.assertEqual(self.put(plain), {"inserted": 0, "duplicates": 1})
        self.assertEqual(self.put(self.normal(self, {"step_id": "step_other"})), {"inserted": 0, "duplicates": 1})
        self.assertEqual(self.store.get(stated["evidence_id"])["code_origin"], {"step_id": "step_1"})

    def test_a_stored_record_without_an_origin_does_not_gain_one(self):
        plain = self.normal(self)
        self.put(plain)
        self.assertEqual(self.put(self.normal(self, {"step_id": "step_1"})), {"inserted": 0, "duplicates": 1})
        self.assertNotIn("code_origin", self.store.get(plain["evidence_id"]))

    def test_any_other_difference_still_refuses(self):
        self.put(self.normal(self, {"step_id": "step_1"}))
        with self.assertRaises(IdentityConflict):
            changed = self.normal(self, {"step_id": "step_1"})
            changed["tool_name"] = "write"
            self.put(changed)

    def test_nothing_about_the_stored_row_fails_its_integrity_check(self):
        stated = self.normal(self, {"step_id": "step_1", "git": [{"toplevel": "/r", "head": HEAD, "branch": "b", "dirty": 1}]})
        self.put(stated)
        stored = self.store.q("SELECT content_hash,record_json FROM evidence")[0]
        self.assertEqual(stored[0], digest({k: v for k, v in json.loads(stored[1]).items() if k != "recorded_at"}))
        self.assertEqual(self.store.get(stated["evidence_id"])["code_origin"]["git"][0]["head"], HEAD)


class Captured(CoordinatorBoundary):
    """Through a real sync, on the real owner-row path."""

    def setUp(self):
        super().setUp()
        (self.root / "opencode.db").touch()
        self.cfg["opencode"]["db"] = str(self.root / "opencode.db")
        (self.root / "execution").mkdir()

    def tool_row(self):
        return {"snapshot": {"start": TREE, "end": TREE, "files": []},
                "content": [{"type": "tool", "id": CALL, "name": "write", "state": {"status": "completed", "input": {"filePath": "/repo/a.py"}, "content": [], "metadata": {}},
                             "time": {"created": 1001, "completed": 1002}}]}

    def rows(self):
        return [json.loads(r[0]) for r in self.store.q("SELECT record_json FROM evidence")]

    def test_a_synced_tool_record_carries_what_each_source_states(self):
        segment(self.root / "execution" / "journal-1-1.jsonl", [running()])
        checkpoint(self.root / "file-checkpoints", vcs=[{"toplevel": "/repo", "head": HEAD, "branch": "main", "dirty": []}])
        self.snap["session"]["version"] = "2.0.48+local.5.9"
        self.add(MID, "assistant", self.tool_row())
        self.assertEqual(self.sync()["state"], "CURRENT")
        result = next(r for r in self.rows() if r["event_type"] == "tool_result")
        origin = result["code_origin"]
        self.assertEqual(origin["step_id"], "step_1")
        self.assertEqual(origin["git"][0]["head"], HEAD)
        self.assertEqual(origin["core_snapshot"]["start"], TREE)
        self.assertEqual(origin["core_version"], "2.0.48+local.5.9")
        self.assertEqual(self.store.get(result["evidence_id"])["evidence_id"], result["evidence_id"])

    def test_nothing_stated_leaves_the_record_as_the_previous_release_wrote_it(self):
        row = self.tool_row()
        row.pop("snapshot")
        self.add(MID, "assistant", row)
        self.assertEqual(self.sync()["state"], "CURRENT")
        self.assertTrue(self.rows())
        self.assertFalse(any("code_origin" in r for r in self.rows()))

    def test_a_failing_origin_source_costs_the_origin_and_never_the_capture(self):
        (self.root / "execution").rmdir()
        (self.root / "execution").write_text("not a directory")
        (self.root / "file-checkpoints").write_text("not a directory")
        self.add(MID, "assistant", self.tool_row())
        self.assertEqual(self.sync()["state"], "CURRENT")
        self.assertEqual(next(r for r in self.rows() if r["event_type"] == "tool_result")["code_origin"]["core_snapshot"]["start"], TREE)

    def test_a_deletion_states_nothing_of_where_it_came_from(self):
        self.snap["session"]["version"] = "2.0.48"
        self.add(MID, "assistant", self.tool_row())
        self.sync()
        self.add(MID, "assistant", {}, 2, op="delete")
        self.assertEqual(self.sync()["state"], "CURRENT")
        tombstone = next(r for r in self.rows() if r["event_type"] == "tombstone")
        self.assertNotIn("code_origin", tombstone)

    def test_a_replay_after_the_journal_rotated_away_is_no_conflict(self):
        file = self.root / "execution" / "journal-1-1.jsonl"
        segment(file, [running()])
        self.add(MID, "assistant", self.tool_row())
        self.sync()
        count = self.store.q("SELECT count(*) FROM evidence")[0][0]
        file.unlink()
        self.coordinator._origins = None
        with self.store.tx() as db:
            db.execute("DELETE FROM streams")
        self.assertEqual(self.sync()["state"], "CURRENT")
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence")[0][0], count)
        self.assertEqual(next(r for r in self.rows() if r["event_type"] == "tool_result")["code_origin"]["step_id"], "step_1")


# The inherited boundary tests run in test_coordinator; here only what is added.
for _name in [n for n in dir(CoordinatorBoundary) if n.startswith("test_")]:
    setattr(Captured, _name, None)
del CoordinatorBoundary

if __name__ == "__main__":
    unittest.main()
