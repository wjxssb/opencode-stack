"""A model cites a source by its short id, and recalling that id returns the record: an identifier nothing accepted cost
about 69 tokens each against 16 (2026-11-05). The full ids stay where machines read them: the adapter's frame binding, the
bridge's source fence and capture's deletion lineage. A wrong id finds nothing."""
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from engmem.canonical import normalize
from engmem.coordinator import Coordinator
from engmem.episodes import short
from engmem.retrieval import _as_read, POLICY
from engmem.tests import test_retrieval_production as TRP

FULL = re.compile(r"ev_[a-f0-9]{64}")
LONG_BODY = "Aurora migration failed: " + "detail " * 400 + "THE-LAST-WORD"


class Fixture:
    setUp_base, tearDown_base, add_episode = TRP.Retrieval.setUp, TRP.Retrieval.tearDown, TRP.Retrieval.add_episode
    frame = TRP.Retrieval.frame

    def setUp(self):
        self.setUp_base()
        self.addCleanup(self.tearDown_base)
        self.record = self.add_episode("ep_cited", text=LONG_BODY)
        self.eid = self.record["evidence_id"]
        self.ref = short(self.eid)

    def recall(self, query, mode="manual", **kw):
        return self.router.frame(self.scope, query, mode=mode, binding={"directory": str(self.path), "session_id": "ses1"}, **kw)[0]

    def recalled(self, frame):
        return next((i for i in frame["relevant_history"] if self.eid in i["source_ids"]), None)


class CitedIds(Fixture, unittest.TestCase):
    def test_a_line_cites_its_short_id_and_provenance_keeps_the_full_one(self):
        frame = self.frame("why did Aurora migration fail", budget=8000)
        item = next(i for i in frame["relevant_history"] if i["episode_id"] == "ep_cited")
        self.assertEqual(item["lines"][0]["id"], self.ref)
        self.assertEqual(len(self.ref), 12)
        self.assertEqual(item["source_ids"], [self.eid])
        self.assertTrue(all(FULL.fullmatch(s["id"]) for s in frame["sources"]))
        self.assertTrue(any(s["id"][3:15] == self.ref for s in frame["sources"]))

    def test_a_claim_cites_its_short_id(self):
        said = normalize({"event_type": "assistant_message", "source_record_id": "said", "canonical_session_id": "ep_cited_session",
                          "event_time": "2026-01-01T00:00:01+00:00", "recorded_at": "2026-01-02T00:00:00+00:00",
                          "content": "Aurora migration fail narrated"}, self.ctx)
        ep = self.store.episode("ep_cited")
        ep["doc"]["claims"] = {"member_ids": [said["evidence_id"]]}
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", [said])
            db.execute("UPDATE episodes SET doc_json=? WHERE episode_id='ep_cited'", (json.dumps(ep["doc"]),))
        frame = self.frame("why did Aurora migration fail", budget=8000)
        item = next(i for i in frame["relevant_history"] if i["episode_id"] == "ep_cited")
        self.assertEqual(item["assistant_claim"]["id"], short(said["evidence_id"]))
        self.assertIn(said["evidence_id"], item["source_ids"])

    def test_the_counted_frame_is_the_short_one(self):
        frame = self.frame("why did Aurora migration fail", budget=8000)
        self.assertEqual(frame["budget"]["frame_tokens"], self.counter.count(json.dumps(_as_read(frame), ensure_ascii=False, separators=(",", ":")), frame["budget"]["tokenizer"]))
        self.assertNotIn(self.eid, json.dumps([line for item in frame["relevant_history"] for line in item["lines"]]))

    def test_the_policy_asks_for_the_short_id_and_says_where_it_leads(self):
        self.assertNotIn("Cite source ids.", POLICY)
        self.assertIn("short id", POLICY)
        self.assertIn("engineering_memory_recall", POLICY)

    def test_capture_still_reads_the_full_ids_for_deletion_lineage(self):
        frame = self.frame("why did Aurora migration fail", budget=8000)
        frame.update(type="ENGINEERING_MEMORY", version=1, status="available", scope=self.scope.as_dict())
        frame["binding"] = {"session_id": "ses1", "trust_epoch_id": "epoch", "admission_state": "CURRENT", "privacy_policy": "policy"}
        coordinator = Coordinator.__new__(Coordinator)
        coordinator.epoch = {"epoch_id": "epoch", "privacy_policy": "policy"}
        inputs = coordinator._manual_recall_inputs({"event_type": "memory_recall", "tool_name": "engineering_memory_recall",
                                                    "content": json.dumps(frame)}, "ses1", self.scope)
        self.assertIn(self.eid, inputs)


class RecallById(Fixture, unittest.TestCase):
    def test_a_short_id_returns_its_record_at_more_than_the_excerpt(self):
        frame = self.recall(self.ref)
        item = self.recalled(frame)
        self.assertEqual(frame["status"], "available")
        self.assertEqual(item["episode_id"], "ep_cited")
        self.assertEqual(item["lines"][0]["id"], self.ref)
        self.assertEqual(item["lines"][0]["authority"], "TOOL_REPORTED")
        self.assertGreater(len(item["lines"][0]["text"]), 400)
        self.assertGreater(item["omitted_chars"], 0)
        self.assertEqual([s["id"] for s in frame["sources"]], [self.eid])

    def test_what_was_left_out_is_counted_after_paths_shrink(self):
        # A path shrinks to its handle, so the raw length would claim text was left out when none was.
        Path(self.tmp.name, "media-archive").mkdir()
        sha = "c0ffee" + "ab" * 29
        path = Path(self.tmp.name, "media-archive", sha + ".png")
        path.write_bytes(b"x")
        record = self.add_episode("ep_paths", text="Aurora " + " ".join(str(path) for _ in range(40)))
        item = next(i for i in self.recall(short(record["evidence_id"]), budget=2000)["relevant_history"] if i["source_ids"] == [record["evidence_id"]])
        self.assertNotIn("omitted_chars", item)
        self.assertEqual(item["lines"][0]["text"].count("media:" + sha[:12]), 40)

    def test_a_large_budget_returns_the_whole_body(self):
        item = self.recalled(self.recall(self.ref, budget=8000))
        self.assertIn("THE-LAST-WORD", item["lines"][0]["text"])
        self.assertNotIn("omitted_chars", item)

    def test_a_plain_lookup_spends_no_provider_and_no_requirement_index(self):
        before = self.hs.calls
        with patch.object(self.router, "canonical_history") as lane, patch.object(self.router, "requirements") as index:
            self.recall(self.ref)
        self.assertEqual(self.hs.calls, before)
        lane.assert_not_called()
        index.assert_not_called()

    def test_each_written_form_of_the_id_works(self):
        for form in (self.ref, "ev_" + self.ref, self.eid, self.eid[3:], self.ref + ".", "(%s)" % self.ref):
            with self.subTest(form=form):
                self.assertIsNotNone(self.recalled(self.recall(form)))

    def test_an_id_right_beside_chinese_text_is_looked_up(self):
        with patch.object(self.store, "evidence_with_prefix", wraps=self.store.evidence_with_prefix) as lookup:
            frame = self.recall("查%s的内容" % self.ref)
        lookup.assert_called_once_with(self.ref)
        self.assertIsNotNone(self.recalled(frame))

    def test_a_wrong_id_finds_nothing_says_so_and_still_searches(self):
        before = self.hs.calls
        frame = self.recall("0123456789ab")
        self.assertIn("source_ref_not_found:0123456789ab", frame["warnings"])
        self.assertGreater(self.hs.calls, before)

    def test_a_handle_or_a_path_is_no_source_id(self):
        for query in ("media:" + self.ref, "/tmp/%s" % self.ref, self.ref + "/x", "x-" + self.ref):
            with self.subTest(query=query), patch.object(self.store, "evidence_with_prefix") as lookup:
                self.recall(query)
                lookup.assert_not_called()

    def test_a_query_with_words_also_searches_and_a_miss_stays_quiet(self):
        before = self.hs.calls
        frame = self.recall("why did %s Aurora migration fail" % self.ref)
        self.assertIsNotNone(self.recalled(frame))
        self.assertGreater(self.hs.calls, before)
        frame = self.recall("why did commit 0123456789ab Aurora migration fail")
        self.assertFalse([w for w in frame["warnings"] if w.startswith("source_ref_not_found")])

    def test_automatic_recall_does_not_look_ids_up(self):
        with patch.object(self.store, "evidence_with_prefix") as lookup:
            self.recall("why did %s Aurora migration fail" % self.ref, mode="auto")
        lookup.assert_not_called()

    def test_an_ambiguous_id_finds_nothing(self):
        self.hs.facts = []
        with patch.object(self.store, "evidence_with_prefix", return_value=[self.eid, "ev_" + self.ref + "0" * 52]):
            frame = self.recall(self.ref)
        self.assertIsNone(self.recalled(frame))
        self.assertIn("source_ref_not_found:" + self.ref, frame["warnings"])

    def test_the_same_fences_apply(self):
        with self.store.tx() as db:
            self.store.add_tombstone(db, self.eid, None, "deleted")
        self.assertIsNone(self.recalled(self.recall(self.ref)))

    def test_another_scope_finds_nothing(self):
        other = self.scope.as_dict()
        other["project_id"] = "another"
        from engmem.scope import Scope
        frame = self.router.frame(Scope(**other), self.ref, mode="manual", binding={"directory": str(self.path), "session_id": "ses1"})[0]
        self.assertIsNone(self.recalled(frame))

    def test_a_private_record_finds_nothing(self):
        record = self.add_episode("ep_private", text="x", privacy_exclusion="private_message")
        self.hs.facts = []
        frame = self.recall(short(record["evidence_id"]))
        self.assertEqual(frame["relevant_history"], [])

    def test_a_record_after_the_cutoff_finds_nothing(self):
        frame = self.recall(self.ref, as_of="2025-01-01T00:00:00+00:00")
        self.assertIsNone(self.recalled(frame))

    def test_a_memory_derived_record_finds_nothing(self):
        derived = normalize({"event_type": "assistant_message", "source_record_id": "derived", "canonical_session_id": "ep_cited_session",
                             "event_time": "2026-01-01T00:00:01+00:00", "recorded_at": "2026-01-02T00:00:00+00:00",
                             "content": "narrated", "memory_origin": True}, self.ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", [derived])
        self.hs.facts = []
        self.assertEqual(self.recall(short(derived["evidence_id"]))["relevant_history"], [])

    def test_a_cited_claim_returns_as_a_claim(self):
        said = normalize({"event_type": "assistant_message", "source_record_id": "said", "canonical_session_id": "ep_cited_session",
                          "event_time": "2026-01-01T00:00:01+00:00", "recorded_at": "2026-01-02T00:00:00+00:00", "content": "it worked"}, self.ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", [said])
        item = self.recall(short(said["evidence_id"]))["relevant_history"][0]
        self.assertEqual(item["lines"][0]["authority"], "CLAIM_ONLY")
        self.assertIsNone(item["episode_id"])

    def test_model_prose_returns_as_a_claim_and_references_are_verified(self):
        record = self.add_episode("ep_prose", text="done, see media:deadbeefdead", tool_name="subagent", exit_code=None)
        frame = self.recall(short(record["evidence_id"]))
        line = frame["relevant_history"][0]["lines"][0]
        self.assertEqual(line["authority"], "CLAIM_ONLY")
        self.assertEqual(frame["sources"][0]["class"], "MODEL_CLAIM")


if __name__ == "__main__":
    unittest.main()
