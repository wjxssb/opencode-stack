"""M30, the thin link: given a file or symbol, the recorded steps and memory lines that cite it, through the exact index with every fence a recalled line passes.
No standing index of any source tree: nothing here writes, and a step is only what a record or the journal states of that very call."""
import json
import tempfile
import unittest
from pathlib import Path

from engmem.canonical import SourceContext, normalize
from engmem.l1 import MIN_TERM, Writer
from engmem.scope import resolve
from engmem.sources.execution import StepIndex
from engmem.tests import test_retrieval_production as fixtures
from engmem.tests.test_code_origin import running, segment


class Links(unittest.TestCase):
    setUp_base, tearDown = fixtures.Retrieval.setUp, fixtures.Retrieval.tearDown
    add_episode = fixtures.Retrieval.add_episode

    def setUp(self):
        self.setUp_base()
        self.writer = Writer(self.store, self.store.path.parent / "l1.db")
        self.addCleanup(self.writer.db.close)
        self.journal = tempfile.TemporaryDirectory()
        self.addCleanup(self.journal.cleanup)

    def put(self, name, content, *, origin=None, session="ses_a", message="msg_a", call="call_a", tool="read", context=None, **extra):
        ctx = context or SourceContext(self.ctx.source_system, self.ctx.scope, self.ctx.redactor, extra={"code_origin": origin} if origin else {})
        record = normalize({"event_type": "tool_result", "source_record_id": name, "canonical_session_id": session, "message_id": message, "tool_call_id": call,
                            "event_time": "2026-01-03T00:00:00+00:00", "recorded_at": "2026-01-03T00:01:00+00:00", "content": content, "exit_code": 0,
                            "tool_status": "completed", "tool_name": tool, "tool_arguments": {"filePath": "/repo/src/thing.py"}, **extra}, ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", [record])
        self.writer.catch_up()
        self.router.__dict__.pop("_l1_reader", None)
        return record

    def links(self, term, **kw):
        return self.router.code_links(self.scope, term, **kw)

    def steps(self, *events):
        segment(Path(self.journal.name) / "journal-1-1.jsonl", list(events))
        index = StepIndex(self.journal.name)
        index.refresh()
        return index

    def test_a_symbol_lists_the_lines_that_cite_it_with_the_step_the_record_states(self):
        record = self.put("one", "def resolve_widget(): pass", origin={"step_id": "step_9", "git": [{"toplevel": "/repo", "head": "a" * 40, "dirty": 0}], "core_version": "2.0", "core_version_from": "session_row"})
        found = self.links("resolve_widget")
        self.assertEqual((found["term"], found["total"], found["sessions"]), ("resolve_widget", 1, 1))
        line = found["lines"][0]
        self.assertEqual(line["id"], record["evidence_id"][3:15])
        self.assertEqual((line["step_id"], line["step_from"]), ("step_9", "record"))
        self.assertEqual(line["git"][0]["head"], "a" * 40)
        self.assertEqual(found["steps"], ["step_9"])
        self.assertIn("resolve_widget", line["text"])

    def test_a_file_is_found_by_the_path_a_tool_was_asked_for(self):
        self.put("one", "contents", origin={"step_id": "step_9"})
        self.assertEqual(self.links("/repo/src/thing.py")["total"], 1)
        self.assertEqual(self.links("src/thing.py")["total"], 1)

    def test_a_record_from_before_this_release_is_joined_to_the_journal_by_its_exact_call(self):
        self.put("one", "resolve_widget here")
        steps = self.steps(running(step="step_7", call="call_a", message="msg_a", session="ses_a"), {"step_id": "step_7", "state": "COMMITTED", "verified_by": "tool_measured"})
        line = self.links("resolve_widget", steps=steps)["lines"][0]
        self.assertEqual((line["step_id"], line["step_from"], line["step_state"], line["verified_by"]), ("step_7", "journal", "COMMITTED", "tool_measured"))

    def test_no_step_stated_is_no_step_and_never_a_derived_one(self):
        self.put("one", "resolve_widget here")
        steps = self.steps(running(step="step_7", call="call_a", message="msg_other", session="ses_a"))
        found = self.links("resolve_widget", steps=steps)
        self.assertNotIn("step_id", found["lines"][0])
        self.assertEqual(found["steps"], [])
        self.assertEqual(found["lines_without_step"], 1)

    def test_a_line_with_no_call_has_no_step(self):
        self.put("one", "resolve_widget here", call=None)
        steps = self.steps(running(step="step_7", call="call_a", message="msg_a", session="ses_a"))
        self.assertNotIn("step_id", self.links("resolve_widget", steps=steps)["lines"][0])

    def test_nothing_recorded_is_said_as_such(self):
        found = self.links("never_written_anywhere")
        self.assertEqual((found["total"], found["lines"], found["steps"]), (0, [], []))

    def test_a_term_the_index_cannot_search_says_it_was_not_searched(self):
        found = self.links("x" * (MIN_TERM - 1))
        self.assertEqual(found.get("not_searched"), "term_too_short")
        self.assertNotIn("total", found)

    def test_no_index_says_not_searched_rather_than_nothing_found(self):
        self.router.__dict__.pop("_l1_reader", None)
        self.store.path.parent.joinpath("l1.db").rename(self.store.path.parent / "moved.db")
        found = self.links("resolve_widget")
        self.assertEqual(found.get("not_searched"), "index_not_ready")

    def test_a_deleted_record_or_session_is_gone(self):
        record = self.put("one", "resolve_widget here", origin={"step_id": "step_9"})
        with self.store.tx() as db:
            self.store.add_tombstone(db, record["evidence_id"], None, "owner_message_deleted")
        found = self.links("resolve_widget")
        self.assertEqual((found["lines"], found["steps"]), ([], []))
        kept = self.put("two", "resolve_widget again", session="ses_b", message="msg_b", call="call_b")
        with self.store.tx() as db:
            self.store.add_tombstone(db, "session:" + kept["canonical_session_id"], None, "owner_session_deleted")
        self.assertEqual(self.links("resolve_widget")["lines"], [])

    def test_another_scope_is_not_seen(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        elsewhere = resolve("acct", other.name, git=False)
        context = SourceContext(self.ctx.source_system, elsewhere, self.ctx.redactor)
        self.put("one", "resolve_widget elsewhere", context=context)
        self.assertEqual(self.links("resolve_widget")["total"], 0)

    def test_a_private_record_is_not_listed(self):
        self.put("one", "resolve_widget from a secret", tool_arguments={"filePath": "/repo/.env"})
        self.assertEqual(self.links("resolve_widget")["total"], 0)

    def test_pages_cover_everything_once(self):
        for n in range(30):
            self.put(f"r{n}", f"resolve_widget {n}", message=f"msg_{n}", call=f"call_{n}")
        seen, page = [], 0
        while True:
            found = self.links("resolve_widget", page=page, per_page=7)
            seen += [line["id"] for line in found["lines"]]
            if "next_page" not in found:
                break
            page = found["next_page"]
        self.assertEqual(len(seen), 30)
        self.assertEqual(len(set(seen)), 30)

    def test_nothing_is_written(self):
        self.put("one", "resolve_widget here")
        before = self.store.q("SELECT count(*) FROM evidence")[0][0], self.store.q("SELECT count(*) FROM lineage")[0][0]
        self.links("resolve_widget")
        self.assertEqual((self.store.q("SELECT count(*) FROM evidence")[0][0], self.store.q("SELECT count(*) FROM lineage")[0][0]), before)
        self.assertEqual(sorted(p.name for p in self.store.path.parent.glob("*symbol*")), [])


class Command(unittest.TestCase):
    def test_the_command_is_read_only_and_takes_a_term_and_a_directory(self):
        from engmem import cli
        import contextlib
        import io
        from unittest.mock import patch
        seen = {}

        def fake(cfg, args):
            seen.update(term=args.term, directory=args.directory, page=args.page)
        with patch("engmem.code_links.main", fake), patch.object(cli.C, "load", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            cli.main(["--config", "x", "code-links", "resolve_widget", "--directory", "/repo", "--page", "3"])
        self.assertEqual(seen, {"term": "resolve_widget", "directory": "/repo", "page": 3})


if __name__ == "__main__":
    unittest.main()
