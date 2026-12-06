"""M29: a recalled line that cites a file is checked at recall against what its record saw, cheaply and only where it has something to compare. It is marked, never
deleted, demoted or hidden; the check is bounded, and what it could not do says not_checked, never current. It looks only inside the scope's directory and never at
what the privacy rules exclude."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from engmem import citations as C
from engmem.canonical import normalize
from engmem.retrieval import POLICY, _as_read
from engmem.scope import Scope
from engmem.tests import test_retrieval_production as TRP

OLD = 1_000_000_000.0  # A record older than anything a test writes.


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def env():
    return {"PATH": "/usr/bin:/bin", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "HOME": "/nonexistent"}


def untouchable(*paths):
    """os.lstat and os.open refusing these paths, and only these: the scope's own root is resolved as anything else is."""
    paths = {str(path) for path in paths}
    real_lstat, real_open = os.lstat, os.open

    def lstat(path, *args, **kwargs):
        if str(path) in paths:
            raise AssertionError("touched")
        return real_lstat(path, *args, **kwargs)

    def opened(path, *args, **kwargs):
        if str(path) in paths:
            raise AssertionError("read")
        return real_open(path, *args, **kwargs)
    return patch.multiple(C.os, lstat=lstat, open=opened)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.top = Path(self.tmp.name).resolve()
        self.root = self.top / "project"
        self.root.mkdir()
        self.outside = self.top / "outside"
        self.outside.mkdir()

    def one(self, cite, *, git=4, seconds=5.0, root=None):
        results = C.Checks().run([cite], str(root or self.root), seconds=seconds, git_calls=git)
        return results[0]

    def write(self, name, body="x = 1\n", *, base=None):
        path = (base or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        return str(path)


class Files(Base):
    def test_a_file_no_longer_there_is_suspect_whatever_else_the_record_has(self):
        self.assertEqual(self.one({"path": str(self.root / "gone.py"), "time": OLD}), {"state": "stale_suspect", "reason": "file_gone", "path": str(self.root / "gone.py")})
        self.assertEqual(self.one({"path": str(self.root / "gone.py"), "sha256": "a" * 64})["reason"], "file_gone")
        self.assertEqual(self.one({"path": str(self.root / "no" / "such" / "dir.py")})["reason"], "file_gone")

    def test_a_cited_path_under_a_file_is_gone_too(self):
        path = self.write("plain.txt")
        self.assertEqual(self.one({"path": path + "/inner.py"})["reason"], "file_gone")

    def test_the_same_hash_is_the_one_way_to_current(self):
        path = self.write("a.py", "x = 1\n")
        self.assertEqual(self.one({"path": path, "sha256": sha("x = 1\n")}), {"state": "current"})

    def test_a_different_hash_is_suspect_and_says_so(self):
        path = self.write("a.py", "x = 2\n")
        self.assertEqual(self.one({"path": path, "sha256": sha("x = 1\n")}), {"state": "stale_suspect", "reason": "content_changed", "path": path})

    def test_a_record_of_a_deletion_compares_the_other_way_round(self):
        self.assertEqual(self.one({"path": str(self.root / "gone.py"), "absent": True}), {"state": "current"})
        path = self.write("back.py")
        self.assertEqual(self.one({"path": path, "absent": True})["reason"], "reappeared")

    def test_a_file_touched_after_the_record_is_suspect_and_says_only_touched(self):
        path = self.write("a.py")
        self.assertEqual(self.one({"path": path, "time": OLD})["reason"], "file_touched_after_record")

    def test_a_write_the_record_itself_made_is_not_touched_after_it(self):
        path = self.write("a.py")
        self.assertEqual(self.one({"path": path, "time": os.stat(path).st_mtime - 30}), {"state": "not_checked", "reason": "no_hash_baseline"})

    def test_a_file_with_nothing_to_compare_is_never_current(self):
        path = self.write("a.py")
        self.assertEqual(self.one({"path": path}), {"state": "not_checked", "reason": "no_hash_baseline"})
        self.assertEqual(self.one({"path": path, "time": time.time() + 60}), {"state": "not_checked", "reason": "no_hash_baseline"})

    def test_too_large_to_hash_is_not_checked(self):
        path = self.write("big.bin")
        with open(path, "wb") as out:
            out.truncate(C.MAX_HASH_BYTES + 1)
        self.assertEqual(self.one({"path": path, "sha256": "a" * 64}), {"state": "not_checked", "reason": "too_large"})

    def test_a_fifo_cannot_hang_a_recall(self):
        path = self.root / "pipe.py"
        os.mkfifo(path)
        began = time.monotonic()
        self.assertEqual(self.one({"path": str(path), "sha256": "a" * 64}), {"state": "not_checked", "reason": "not_a_file"})
        self.assertLess(time.monotonic() - began, 1)

    def test_a_directory_is_not_a_cited_file(self):
        (self.root / "dir").mkdir()
        self.assertIsNone(self.one({"path": str(self.root / "dir")}))

    def test_an_unreadable_file_is_not_checked(self):
        path = self.write("a.py")
        with patch.object(C, "_read", return_value=None):
            self.assertEqual(self.one({"path": path, "sha256": "a" * 64}), {"state": "not_checked", "reason": "unreadable"})


class Fences(Base):
    def test_outside_the_scope_nothing_is_touched(self):
        path = self.write("a.py", base=self.outside)
        with untouchable(path, self.outside):
            self.assertEqual(self.one({"path": path, "sha256": "a" * 64}), {"state": "not_checked", "reason": "outside_scope"})
            self.assertEqual(self.one({"path": str(self.root / ".." / "outside" / "a.py")}), {"state": "not_checked", "reason": "outside_scope"})

    def test_a_sibling_with_the_same_prefix_is_outside(self):
        sibling = self.top / "project2"
        sibling.mkdir()
        self.assertEqual(self.one({"path": self.write("a.py", base=sibling)})["reason"], "outside_scope")

    def test_a_symlink_out_of_the_scope_is_outside(self):
        target = self.write("secret.py", base=self.outside)
        link = self.root / "link.py"
        link.symlink_to(target)
        with untouchable(target):
            self.assertEqual(self.one({"path": str(link), "sha256": "a" * 64}), {"state": "not_checked", "reason": "outside_scope"})

    def test_a_relative_link_climbing_out_is_outside_and_a_link_within_is_followed(self):
        target = self.write("secret.py", base=self.outside)
        (self.root / "up.py").symlink_to(os.path.relpath(target, self.root))
        with untouchable(target):
            self.assertEqual(self.one({"path": str(self.root / "up.py"), "sha256": "a" * 64})["reason"], "outside_scope")
        inner = self.write("sub/real.py", "x = 1\n")
        (self.root / "within.py").symlink_to("sub/real.py")
        self.assertEqual(self.one({"path": str(self.root / "within.py"), "sha256": sha("x = 1\n")}), {"state": "current"})
        self.assertEqual(self.one({"path": inner, "sha256": sha("x = 1\n")}), {"state": "current"})

    def test_a_link_cycle_ends(self):
        (self.root / "a").symlink_to("b")
        (self.root / "b").symlink_to("a")
        self.assertEqual(self.one({"path": str(self.root / "a" / "x.py")}), {"state": "not_checked", "reason": "unreadable"})

    def test_a_directory_symlink_out_of_the_scope_is_outside(self):
        (self.root / "away").symlink_to(self.outside)
        self.write("a.py", base=self.outside)
        self.assertEqual(self.one({"path": str(self.root / "away" / "a.py")})["reason"], "outside_scope")

    def test_what_privacy_excludes_is_neither_stat_nor_read(self):
        for name in (".env", ".env.local", "id_ed25519", "server.pem", "secrets/token.txt", ".ssh/config", "auth.json", "credentials.json", ".git-credentials", "opencode.db", ".envrc", ".vault-token"):
            path = self.write(name)
            with self.subTest(name=name), untouchable(path):
                self.assertEqual(self.one({"path": path, "sha256": "a" * 64}), {"state": "not_checked", "reason": "privacy"})

    def test_a_link_to_an_excluded_file_is_excluded(self):
        self.write(".env")
        (self.root / "innocent.txt").symlink_to(self.root / ".env")
        with untouchable(self.root / ".env"):
            self.assertEqual(self.one({"path": str(self.root / "innocent.txt"), "sha256": "a" * 64}), {"state": "not_checked", "reason": "privacy"})

    def test_a_scope_root_that_is_no_directory_of_ours_checks_nothing(self):
        for root in ("/", "accuracy-probe", "", None):
            with self.subTest(root=root):
                results = C.Checks().run([{"path": "/etc/passwd"}], root, seconds=5.0, git_calls=0)
                self.assertEqual(results, [{"state": "not_checked", "reason": "no_scope_root"}])


class Bounds(Base):
    def test_past_the_bound_what_is_left_is_not_checked_and_what_was_done_stands(self):
        gone, slow, late = str(self.root / "gone.py"), self.write("slow.py"), self.write("late.py")
        real = C.check_one
        release = threading.Event()
        self.addCleanup(release.set)

        def stuck(cite, *args, **kwargs):
            if cite["path"] == slow:
                release.wait(5)
            return real(cite, *args, **kwargs)
        began = time.monotonic()
        with patch.object(C, "check_one", stuck):
            results = C.Checks().run([{"path": gone}, {"path": slow}, {"path": late}], str(self.root), seconds=.05, git_calls=0)
        self.assertLess(time.monotonic() - began, 1)
        self.assertEqual(results[0]["reason"], "file_gone")
        self.assertEqual(results[1:], [{"state": "not_checked", "reason": "deadline"}] * 2)
        self.assertFalse(any(result["state"] == "current" for result in results))

    def test_a_check_still_stuck_refuses_the_next_rather_than_pile_up(self):
        checks = C.Checks(slots=1)
        path = self.write("slow.py")
        release = threading.Event()
        self.addCleanup(release.set)
        real = C.check_one

        def stuck(cite, *args, **kwargs):
            release.wait(5)
            return real(cite, *args, **kwargs)
        with patch.object(C, "check_one", stuck):
            self.assertEqual(checks.run([{"path": path}], str(self.root), seconds=.01, git_calls=0), [{"state": "not_checked", "reason": "deadline"}])
            self.assertEqual(checks.run([{"path": path}], str(self.root), seconds=.01, git_calls=0), [{"state": "not_checked", "reason": "busy"}])
        release.set()
        for _ in range(200):
            if checks.run([{"path": path}], str(self.root), seconds=1, git_calls=0) != [{"state": "not_checked", "reason": "busy"}]:
                return
            time.sleep(.01)
        self.fail("slot not released")

    def test_a_check_that_raises_is_not_checked(self):
        path = self.write("a.py")
        with patch.object(C, "check_one", side_effect=RuntimeError("boom")):
            self.assertEqual(C.Checks().run([{"path": path}], str(self.root), seconds=1, git_calls=0), [{"state": "not_checked", "reason": "error"}])

    def test_the_same_citation_on_many_lines_is_looked_at_once(self):
        path = self.write("a.py")
        with patch.object(C, "check_one", wraps=C.check_one) as seen:
            results = C.Checks().run([{"path": path, "time": OLD}] * 5, str(self.root), seconds=1, git_calls=0)
        self.assertEqual(seen.call_count, 1)
        self.assertEqual(len(results), 5)


class History(Base):
    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")
        self.path = self.write("a.py", "x = 1\n")
        self.write("b.py", "y = 1\n")
        self.git("add", "."), self.git("commit", "-qm", "one")
        self.head = self.git("rev-parse", "HEAD")
        # Nothing here is touched after the record says it was: only history speaks.
        self.after = time.time() + 300

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True, env=env()).stdout.strip()

    def cite(self, **extra):
        return {"path": self.path, "head": self.head, "toplevel": str(self.root), "time": self.after, **extra}

    def test_a_commit_touching_the_file_since_the_head_it_saw_is_suspect(self):
        Path(self.path).write_text("x = 2\n")
        self.git("commit", "-qam", "two")
        found = self.one(self.cite())
        self.assertEqual((found["state"], found["reason"]), ("stale_suspect", "changed_since_head"))

    def test_a_commit_elsewhere_is_no_change_and_still_not_current(self):
        self.write("b.py", "y = 2\n")
        self.git("commit", "-qam", "two")
        self.assertEqual(self.one(self.cite()), {"state": "not_checked", "reason": "no_hash_baseline"})

    def test_a_head_the_repository_does_not_know_is_suspect(self):
        found = self.one(self.cite(head="0" * 40))
        self.assertEqual((found["state"], found["reason"]), ("stale_suspect", "recorded_head_unknown"))

    def test_only_a_stated_head_starts_a_process(self):
        with patch.object(C.subprocess, "run", side_effect=AssertionError("git started")):
            self.assertEqual(self.one({"path": self.path, "time": self.after}), {"state": "not_checked", "reason": "no_hash_baseline"})

    def test_a_matching_hash_needs_no_process(self):
        with patch.object(C.subprocess, "run", side_effect=AssertionError("git started")):
            self.assertEqual(self.one(self.cite(sha256=sha("x = 1\n"))), {"state": "current"})

    def test_a_head_that_is_not_a_head_never_reaches_git(self):
        with patch.object(C.subprocess, "run", side_effect=AssertionError("git started")):
            self.assertEqual(self.one(self.cite(head="--output=/tmp/x")), {"state": "not_checked", "reason": "no_hash_baseline"})

    def test_a_repository_outside_the_scope_is_not_asked(self):
        with patch.object(C.subprocess, "run", side_effect=AssertionError("git started")):
            self.assertEqual(self.one(self.cite(toplevel=str(self.outside))), {"state": "not_checked", "reason": "no_hash_baseline"})

    def test_the_number_of_processes_is_bounded_and_past_it_is_not_checked(self):
        other = self.write("b.py", "y = 1\n")
        results = C.Checks().run([self.cite(), {**self.cite(), "path": other}], str(self.root), seconds=5, git_calls=1)
        self.assertEqual(results, [{"state": "not_checked", "reason": "no_hash_baseline"}, {"state": "not_checked", "reason": "history_budget"}])

    def test_git_that_cannot_answer_is_not_checked(self):
        with patch.object(C.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertEqual(self.one(self.cite()), {"state": "not_checked", "reason": "deadline"})
        with patch.object(C.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(self.one(self.cite()), {"state": "not_checked", "reason": "history_unavailable"})

    def test_the_repository_is_not_written(self):
        index = self.root / ".git" / "index"
        before = index.read_bytes(), index.stat().st_mtime_ns
        Path(self.path).write_text("x = 3\n")
        self.one(self.cite())
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)


class Symbols(Base):
    def test_a_symbol_still_in_the_file_says_nothing_and_one_gone_is_suspect(self):
        path = self.write("a.py", "def start():\n    pass\n")
        self.assertEqual(self.one({"path": path, "symbol": "start"}), {"state": "not_checked", "reason": "no_hash_baseline"})
        found = self.one({"path": path, "symbol": "restart"})
        self.assertEqual((found["state"], found["reason"]), ("stale_suspect", "symbol_gone"))

    def test_a_word_inside_another_is_not_the_symbol(self):
        path = self.write("a.py", "def restarted():\n    pass\n")
        self.assertEqual(self.one({"path": path, "symbol": "start"})["reason"], "symbol_gone")


class Cited(Base):
    def record(self, **extra):
        return {"evidence_id": "ev_x", "event_time": "2026-11-06T00:00:00+00:00", **extra}

    def cites(self, record, text=""):
        return C.cited(record, text, str(self.root))

    def test_what_the_record_saw_comes_first_and_carries_its_baseline(self):
        origin = {"files": [{"path": str(self.root / "a.py"), "sha256": "a" * 64}], "git": [{"toplevel": str(self.root), "head": "b" * 40, "dirty": 0}]}
        cite = self.cites(self.record(code_origin=origin, tool_arguments={"filePath": str(self.root / "a.py")}))
        self.assertEqual(len(cite), 1)
        self.assertEqual((cite[0]["sha256"], cite[0]["head"], cite[0]["toplevel"]), ("a" * 64, "b" * 40, str(self.root)))

    def test_a_head_belongs_only_to_paths_in_its_repository(self):
        origin = {"files": [{"path": str(self.outside / "x.py"), "sha256": "a" * 64}], "git": [{"toplevel": str(self.root), "head": "b" * 40, "dirty": 0}]}
        self.assertNotIn("head", self.cites(self.record(code_origin=origin))[0])

    def test_a_tool_s_file_argument_is_a_citation_with_its_time(self):
        for key in ("filePath", "file_path", "path"):
            cite = self.cites(self.record(tool_arguments={key: str(self.root / "a.py")}))
            self.assertEqual(cite[0]["path"], str(self.root / "a.py"))
            self.assertGreater(cite[0]["time"], OLD)

    def test_a_path_in_the_line_counts_only_inside_the_scope(self):
        inside = str(self.root / "src" / "a.py")
        self.assertEqual([c["path"] for c in self.cites(self.record(), f"看 {inside}:30 里的函数")], [inside])
        for text in ("https://example.com/a/b.py", "see /api/session/x.json", "relative/path/a.py", "~/x/a.py", "no path here", "version 1.2.3/4.5"):
            self.assertEqual(self.cites(self.record(), text), [], text)

    def test_a_traceback_frame_names_a_symbol(self):
        inside = str(self.root / "a.py")
        self.assertEqual(self.cites(self.record(), f'File "{inside}", line 85, in start')[0]["symbol"], "start")
        self.assertEqual(self.cites(self.record(), f"at Router.frame ({inside}:10:2)")[0]["symbol"], "frame")
        self.assertNotIn("symbol", self.cites(self.record(), f'File "{inside}", line 1, in <module>')[0])

    def test_a_line_cites_a_bounded_number(self):
        text = " ".join(str(self.root / f"f{n}.py") for n in range(20))
        self.assertEqual(len(self.cites(self.record(), text)), C.PER_LINE)

    def test_no_time_is_no_time_baseline(self):
        self.assertNotIn("time", self.cites({"evidence_id": "ev_x", "tool_arguments": {"path": str(self.root / "a.py")}})[0])
        self.assertNotIn("time", self.cites({"evidence_id": "ev_x", "event_time": "not a time", "tool_arguments": {"path": str(self.root / "a.py")}})[0])


class Framed(TRP.Retrieval):
    """On a real frame: the line is marked, and nothing else about the frame moves."""

    def setUp(self):
        super().setUp()
        self.hs.facts = []
        self.project = (self.path / "project").resolve()
        self.project.mkdir()

    def cited_episode(self, name, target, semantic=.99):
        record = normalize({"event_type": "tool_result", "source_record_id": name, "canonical_session_id": name + "_session", "event_time": "2026-01-03T00:00:00+00:00",
                            "recorded_at": "2026-01-03T00:01:00+00:00", "content": "aurora fixture output", "exit_code": 0, "tool_status": "completed", "tool_name": "read",
                            "tool_arguments": {"filePath": str(target)}}, self.ctx)
        ep = {"episode_id": name, "session_id": record["canonical_session_id"], "scope_key": "x", "closing_ref": record["evidence_id"], "revision": name + "-revision",
              "event_time": record["event_time"], "outcome": "succeeded", "member_ids": [record["evidence_id"]], "doc": {"title": name, "text": "aurora fixture"}}
        from engmem.store import digest
        body = {"text": "aurora fixture", "metadata": {"scope": self.scope.as_dict(), "revision": ep["revision"]}}
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", [record])
            self.store.upsert_episode(db, ep)
            did = self.store.enqueue(db, "episodes", "retain", name, body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?", (did,))
        self.hs.facts.insert(0, {"document_id": name, "text": "engine text", "scores": {"semantic": semantic},
                                 "metadata": {"scope": json.dumps(self.scope.as_dict()), "revision": ep["revision"], "payload_hash": digest(body)}})
        return record

    def recall(self, *, mode="manual", root=True, scope=None, **kw):
        kw.setdefault("budget", 8000)
        return self.router.frame(scope or self.scope, "aurora fixture", mode=mode, binding={"directory": str(self.project), "session_id": "ses1"},
                                 code_root=str(self.project) if root else None, **kw)

    def line(self, frame, record):
        return next(line for item in frame["relevant_history"] for line in item["lines"] if line["id"] == record["evidence_id"][3:15])

    def strip(self, frame):
        frame = copy.deepcopy(frame)
        frame.pop("citations", None)
        frame["warnings"] = [w for w in frame["warnings"] if not w.startswith("stale_suspect")]
        frame["budget"].pop("frame_tokens"), frame["budget"].pop("used_tokens")
        for item in frame["relevant_history"]:
            for line in item["lines"]:
                line.pop("citation", None)
            if "assistant_claim" in item:
                item["assistant_claim"].pop("citation", None)
        return frame

    def test_a_gone_file_marks_the_line_and_the_frame_says_it_where_a_compact_frame_keeps_it(self):
        record = self.cited_episode("ep_gone", self.project / "gone.py")
        frame, metrics = self.recall()
        self.assertEqual(self.line(frame, record)["citation"], {"state": "stale_suspect", "reason": "file_gone", "path": str(self.project / "gone.py")})
        self.assertIn(f"stale_suspect:{record['evidence_id'][3:15]}:file_gone", frame["warnings"])
        self.assertEqual(frame["citations"], {"lines": 1, "stale_suspect": 1})
        self.assertIn("citations", _as_read(frame))
        self.assertEqual(metrics["citations"]["stale_suspect"], 1)
        self.assertIsInstance(metrics["citations"]["ms"], float)
        self.assertEqual(frame["status"], "available")

    def test_nothing_is_deleted_demoted_or_hidden(self):
        records = [self.cited_episode("ep_gone", self.project / "gone.py", .99), self.cited_episode("ep_there", self.project / "there.py", .98)]
        (self.project / "there.py").write_text("x\n")
        marked, _ = self.recall()
        self.router.r["citation_auto_seconds"] = self.router.r["citation_manual_seconds"] = 0
        plain, _ = self.recall()
        self.assertEqual(self.strip(marked), self.strip(plain))
        self.assertEqual([i["episode_id"] for i in marked["relevant_history"]], [i["episode_id"] for i in plain["relevant_history"]])
        self.assertEqual(self.line(marked, records[0])["authority"], self.line(plain, records[0])["authority"])
        self.assertEqual(self.store.q("SELECT count(*) FROM evidence WHERE evidence_id=?", (records[0]["evidence_id"],))[0][0], 1)

    def test_switched_off_there_is_no_trace_of_it(self):
        self.cited_episode("ep_gone", self.project / "gone.py")
        self.router.r["citation_auto_seconds"] = self.router.r["citation_manual_seconds"] = 0
        frame, metrics = self.recall()
        self.assertNotIn("citations", frame)
        self.assertNotIn("citations", metrics)
        self.assertNotIn("citation", frame["relevant_history"][0]["lines"][0])

    def test_a_line_citing_nothing_carries_nothing(self):
        record = self.add_episode("ep_nothing", "aurora fixture with no file in it")
        frame, _ = self.recall()
        self.assertNotIn("citation", self.line(frame, record))
        self.assertNotIn("citations", frame)

    def test_no_directory_says_not_checked_and_never_current(self):
        record = self.cited_episode("ep_any", self.project / "gone.py")
        frame, _ = self.recall(root=False)
        self.assertEqual(self.line(frame, record)["citation"], {"state": "not_checked", "reason": "no_scope_root"})
        self.assertEqual(frame["citations"], {"lines": 1, "not_checked": 1})
        self.assertFalse([w for w in frame["warnings"] if w.startswith("stale_suspect")])

    def test_a_scope_on_another_host_touches_nothing_here(self):
        """A path recorded on another machine says nothing of a file of the same name on this one."""
        target = self.project / "there.py"
        target.write_text("x\n")
        other = Scope(**{**self.scope.as_dict(), "trust_domain": "ssh:deadbeef"}, project_label="x")
        ctx = copy.copy(self.ctx)
        object.__setattr__(ctx, "scope", other)
        keep, self.ctx, self.scope = (self.ctx, self.scope), ctx, other
        record = self.cited_episode("ep_remote", target)
        with untouchable(target):
            frame, _ = self.recall(scope=other)
        self.assertEqual(self.line(frame, record)["citation"], {"state": "not_checked", "reason": "other_host"})

    def test_a_past_as_of_is_not_compared_with_the_present(self):
        record = self.cited_episode("ep_then", self.project / "gone.py")
        frame, _ = self.recall(as_of="2026-06-01T00:00:00+00:00")
        self.assertEqual(self.line(frame, record)["citation"], {"state": "not_checked", "reason": "as_of"})

    def test_a_check_past_its_bound_keeps_the_frame_and_says_not_checked(self):
        record = self.cited_episode("ep_slow", self.project / "slow.py")
        (self.project / "slow.py").write_text("x\n")
        release = threading.Event()
        self.addCleanup(release.set)
        real = C.check_one

        def stuck(*args, **kwargs):
            release.wait(5)
            return real(*args, **kwargs)
        self.router.r["citation_manual_seconds"] = .02
        with patch.object(C, "check_one", stuck):
            frame, _ = self.recall()
        self.assertEqual(self.line(frame, record)["citation"], {"state": "not_checked", "reason": "deadline"})
        self.assertEqual(frame["status"], "available")

    def test_a_frame_near_its_deadline_is_not_lost_to_the_check(self):
        record = self.cited_episode("ep_late", self.project / "gone.py")
        frame, _ = self.recall(deadline=time.monotonic() + 30)
        self.assertEqual(self.line(frame, record)["citation"]["reason"], "file_gone")
        self.assertLess(C.remaining_budget(1.0, time.monotonic() + .04), .04)
        self.assertEqual(C.remaining_budget(.05, None), .05)
        self.assertEqual(C.remaining_budget(.05, time.monotonic() - 1), 0)

    def test_a_label_that_does_not_fit_goes_before_any_item_does(self):
        records = [self.cited_episode(f"ep_{n}", self.project / f"gone{n}.py", .99 - n / 100) for n in range(3)]
        self.router.r["citation_manual_seconds"] = 0
        full = self.recall()[0]["budget"]["frame_tokens"]
        tried = 0
        for cap in (full + 1, full + 12, full + 40, full + 80, full + 200):
            with self.subTest(cap=cap):
                self.router.r["citation_manual_seconds"] = 0
                plain, _ = self.recall(budget=cap)
                self.router.r["citation_manual_seconds"] = 1
                frame, metrics = self.recall(budget=cap)
                self.assertEqual([i["episode_id"] for i in frame["relevant_history"]], [i["episode_id"] for i in plain["relevant_history"]])
                if len(plain["relevant_history"]) == 3:
                    tried += 1
                self.assertLessEqual(frame["budget"]["frame_tokens"], frame["budget"]["cap_tokens"])
                self.assertEqual(frame["budget"]["dropped_items"], plain["budget"]["dropped_items"])
                shown = sum("citation" in line for item in frame["relevant_history"] for line in item["lines"])
                self.assertEqual(metrics["citations"]["unlabelled"], metrics["citations"]["lines"] - shown)
        self.assertGreater(tried, 0)
        self.assertEqual(records[0]["evidence_class"], "TOOL_RESULT")

    def test_the_frame_policy_is_untouched_since_the_plugin_compares_it_to_its_own(self):
        self.assertEqual(hashlib.sha256(POLICY.encode()).hexdigest(), "6e30f032c5ced601123833bbe163b87474e2f385fda0dd61c32546f42b509003")

    def test_the_same_files_give_the_same_bytes_and_no_time_is_in_them(self):
        self.cited_episode("ep_gone", self.project / "gone.py")
        one, two = _as_read(self.recall()[0]), _as_read(self.recall()[0])
        self.assertEqual(json.dumps(one, sort_keys=True), json.dumps(two, sort_keys=True))
        self.assertNotIn('"ms"', json.dumps(one["citations"]))

    def test_the_asker_s_own_lines_stay_marked_and_are_not_announced(self):
        """The plugin leaves a session's own history out of its frame, and a warning about a line nobody can see points at nothing."""
        record = self.cited_episode("ep_own", self.project / "gone.py")
        frame, _ = self.router.frame(self.scope, "aurora fixture", mode="manual", budget=8000, code_root=str(self.project),
                                     binding={"directory": str(self.project), "session_id": record["canonical_session_id"]})
        self.assertEqual(self.line(frame, record)["citation"]["reason"], "file_gone")
        self.assertFalse([w for w in frame["warnings"] if w.startswith("stale_suspect")])

    def test_a_line_past_the_frame_s_bound_says_not_checked(self):
        records = [self.cited_episode(f"ep_{n}", self.project / f"gone{n}.py", .99 - n / 100) for n in range(4)]
        with patch.object(C, "PER_FRAME", 2):
            frame, metrics = self.recall(budget=20000)
        states = [self.line(frame, record)["citation"]["state"] for record in records]
        self.assertEqual(sorted(states), ["not_checked", "not_checked", "stale_suspect", "stale_suspect"])
        self.assertEqual(metrics["citations"]["not_checked"], 2)

    def test_announcements_are_bounded(self):
        for n in range(C.ANNOUNCED + 3):
            self.cited_episode(f"ep_{n}", self.project / f"gone{n}.py", .99 - n / 100)
        frame, _ = self.recall(budget=20000)
        said = [w for w in frame["warnings"] if w.startswith("stale_suspect")]
        self.assertEqual(len(said), C.ANNOUNCED + 1)
        self.assertRegex(said[-1], r"^stale_suspect_more:\d+$")

    def test_core_text_is_not_touched_by_a_check(self):
        """L3 sits in the cached prefix: it renders from its own file and no check reaches it."""
        from engmem import core_layer
        entries = [{"source": "ev_" + "a" * 60, "text": "prefers /home/x/gone.py", "time": "2026-01-01", "topic": "t", "replaced": None}]
        before = core_layer.render(entries)
        self.cited_episode("ep_gone", self.project / "gone.py")
        self.recall()
        self.assertEqual(core_layer.render(entries), before)
        self.assertNotIn("stale_suspect", before)


for _name in [n for n in dir(TRP.Retrieval) if n.startswith("test_")]:
    setattr(Framed, _name, None)

del Base

if __name__ == "__main__":
    unittest.main()
