"""What a recalled line claims and what it points at: a model's text is not a tool report, and a reference to an archived
file is the host's short handle, verified against the archive. A retyped hash is never trusted."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from engmem.canonical import normalize
from engmem.retrieval import MediaArchive, _media
from engmem.store import digest
from engmem.tests import test_retrieval_production as TRP

HELD = "c0ffee" + "ab" * 29
HANDLE = "media:" + HELD[:12]
MISSING = "[file reference removed: not in the media archive]"


class Fixture:
    setUp_base, tearDown_base, add_episode = TRP.Retrieval.setUp, TRP.Retrieval.tearDown, TRP.Retrieval.add_episode
    frame, sop_dependencies = TRP.Retrieval.frame, TRP.Retrieval.sop_dependencies

    def setUp(self):
        self.setUp_base()
        self.hs.facts = []
        self.addCleanup(self.tearDown_base)
        self.archive_dir = Path(self.tmp.name) / "media-archive"
        self.archive_dir.mkdir()
        (self.archive_dir / (HELD + ".png")).write_bytes(b"original")
        self.router.archive = MediaArchive(str(self.archive_dir))
        self.path = str(self.archive_dir / (HELD + ".png"))

    def record(self, name, event, content, session="ep_x_session", **extra):
        return normalize({"event_type": event, "source_record_id": name, "canonical_session_id": session,
                          "event_time": "2026-01-03T00:00:00+00:00", "recorded_at": "2026-01-03T00:01:00+00:00",
                          "content": content, **extra}, self.ctx)

    def tool(self, name, content, tool="shell", code=0, **extra):
        return self.record(name, "tool_result", content, exit_code=code, tool_status="completed", tool_name=tool,
                           tool_arguments=extra.pop("arguments", {"command": name}), **extra)

    def episode(self, name, records, query, semantic=.99):
        ep = {"episode_id": name, "session_id": records[0]["canonical_session_id"], "scope_key": "x", "closing_ref": records[-1]["evidence_id"],
              "revision": name + "-revision", "event_time": records[0]["event_time"], "outcome": "succeeded",
              "member_ids": [r["evidence_id"] for r in records], "doc": {"title": name, "text": query}}
        body = {"text": query, "metadata": {"scope": self.scope.as_dict(), "revision": ep["revision"]}}
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", records)
            self.store.upsert_episode(db, ep)
            did = self.store.enqueue(db, "episodes", "retain", name, body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?", (did,))
        self.hs.facts.insert(0, {"document_id": name, "text": "engine text", "scores": {"semantic": semantic},
                                 "metadata": {"scope": json.dumps(self.scope.as_dict()), "revision": ep["revision"], "payload_hash": digest(body)}})
        return ep

    def line(self, record, query="aurora fixture"):
        self.episode("ep_line", [record], query)
        item, _ = self.router._episode_item(self.store.episode("ep_line"), {}, {"aurora", "fixture"}, include_claims=False,
                                            scope=self.scope, at=time.time())
        return item["lines"][0]


class ModelProse(Fixture, unittest.TestCase):
    def test_subagent_and_review_output_is_a_claim_at_render_and_stays_a_record(self):
        for tool in ("subagent", "review"):
            with self.subTest(tool=tool):
                record = self.tool(tool + "_call", "aurora fixture: everything passed", tool=tool, code=None)
                self.episode("ep_" + tool, [record], "aurora fixture")
                frame = self.frame("aurora fixture", budget=8000)
                item = next(i for i in frame["relevant_history"] if i["episode_id"] == "ep_" + tool)
                line = item["lines"][0]
                source = next(s for s in frame["sources"] if s["id"] == record["evidence_id"])
                self.assertEqual(line["authority"], "CLAIM_ONLY")
                self.assertIn("-> call=", line["text"])
                self.assertEqual((source["class"], source["independent"]), ("MODEL_CLAIM", False))
                stored = self.store.get(record["evidence_id"])
                self.assertEqual((stored["authority_level"], stored["evidence_class"]), ("TOOL_REPORTED", "TOOL_RESULT"))

    def test_a_process_result_stays_a_tool_report(self):
        record = self.tool("real_call", "aurora fixture: everything passed")
        self.episode("ep_real", [record], "aurora fixture")
        frame = self.frame("aurora fixture", budget=8000)
        line = next(i for i in frame["relevant_history"] if i["episode_id"] == "ep_real")["lines"][0]
        source = next(s for s in frame["sources"] if s["id"] == record["evidence_id"])
        self.assertEqual(line["authority"], "TOOL_REPORTED")
        self.assertEqual((source["class"], source["independent"]), ("TOOL_RESULT", True))

    def test_a_small_frame_carries_the_receipt_rather_than_the_prose(self):
        prose = self.tool("said_so", "aurora fixture " + "y" * 90, tool="subagent", code=None)
        receipt = self.tool("did_so", "aurora fixture " + "z" * 90)
        filler = [self.tool("filler_%d" % i, "aurora fixture filler " + "x" * 90) for i in range(14)]
        self.episode("ep_small", [prose, receipt, *filler], "aurora fixture")
        frame = self.frame("aurora fixture", budget=2000)
        self.assertTrue(frame["relevant_history"][0]["partial_episode"])
        cited = [s["id"] for s in frame["sources"]]
        self.assertIn(receipt["evidence_id"], cited)
        self.assertNotIn(prose["evidence_id"], cited)


    def test_a_procedure_resting_on_model_prose_is_not_verified(self):
        # validFrame refuses a whole frame whose procedure support is not independent: it must fail here, alone.
        item, refs = self.sop_dependencies()
        self.assertTrue(self.frame("SQLite recovery procedure")["verified_procedures"])
        prose = self.add_episode("ep_sop_prose", text="SQLite recovery verified.", exit_code=0, tool_name="subagent")
        refs.append(prose)
        item["source_ids"] = [r["evidence_id"] for r in refs]
        item["source_evidence_ids"] = [prose["evidence_id"]]
        item["independent_support_ids"] = [prose["evidence_id"], refs[1]["evidence_id"]]
        frame = self.frame("SQLite recovery procedure")
        self.assertFalse(frame["verified_procedures"])
        self.assertIn("procedures_unavailable:validation", frame["warnings"])


class ArchiveReferences(Fixture, unittest.TestCase):
    def test_an_archive_path_in_a_line_becomes_its_handle(self):
        line = self.line(self.tool("wrote", "aurora fixture wrote %s and finished" % self.path))
        self.assertIn(HANDLE, line["text"])
        self.assertNotIn(HELD, line["text"])

    def test_the_handle_leaves_the_excerpt_for_what_comes_after_the_path(self):
        line = self.line(self.tool("wrote", "aurora fixture %s TAIL-MARKER" % self.path))
        self.assertIn("TAIL-MARKER", line["text"])

    def test_a_target_argument_is_rewritten_too(self):
        line = self.line(self.tool("read_it", "aurora fixture", tool="read", code=None, arguments={"filePath": self.path}))
        self.assertTrue(line["text"].startswith("read: %s" % HANDLE), line["text"])

    def test_a_retyped_hash_finds_nothing_even_when_its_start_is_right(self):
        for wrong in (HELD[:-1] + "0", HELD[:54], HELD[:30] + HELD[40:]):
            with self.subTest(wrong=wrong):
                text = self.router.archive.rewrite("see %s/%s.png now" % (self.archive_dir, wrong))
                self.assertEqual(text, "see %s now" % MISSING)

    def test_a_reference_beside_cjk_text_is_checked_too(self):
        archive = self.router.archive
        self.assertEqual(archive.rewrite("看%s的结果" % self.path), "看%s的结果" % HANDLE)
        self.assertEqual(archive.rewrite("打开media:deadbeefdead看看"), "打开%s看看" % MISSING)
        self.assertEqual(archive.rewrite("打开%s看看" % HANDLE), "打开%s看看" % HANDLE)

    def test_a_handle_is_checked_too(self):
        archive = self.router.archive
        self.assertEqual(archive.rewrite("open %s now" % HANDLE), "open %s now" % HANDLE)
        self.assertEqual(archive.rewrite("open media:%s now" % HELD), "open %s now" % HANDLE)
        self.assertEqual(archive.rewrite("open media:deadbeefdead now"), "open %s now" % MISSING)

    def test_an_ambiguous_handle_finds_nothing(self):
        (self.archive_dir / (HELD[:12] + "f" * 52 + ".png")).write_bytes(b"other")
        self.assertEqual(self.router.archive.rewrite("open %s now" % HANDLE), "open %s now" % MISSING)

    def test_another_hosts_path_stays_unless_this_archive_holds_the_bytes(self):
        archive = self.router.archive
        foreign = "/home/debian/.local/share/opencode/media-archive/%s.png"
        self.assertEqual(archive.rewrite("at " + foreign % ("e" * 64)), "at " + foreign % ("e" * 64))
        self.assertEqual(archive.rewrite("at " + foreign % HELD), "at " + HANDLE)

    def test_every_written_form_of_a_held_file_is_its_handle(self):
        archive = self.router.archive
        for form in ("~/.local/share/opencode/media-archive/%s.png", "OpenCode media-archive/%s.png",
                     "file:///home/u/.local/share/opencode/media-archive/%s.png", "%s.png", "media-archive/%s.png"):
            with self.subTest(form=form):
                self.assertEqual(archive.rewrite("at " + form % HELD + "."), "at %s." % HANDLE)

    def test_a_bare_hash_of_nothing_held_is_not_ours_to_judge(self):
        for text in ("commit %s" % ("a" * 64), "ev_%s" % HELD, "digest %s.png" % ("b" * 64)):
            with self.subTest(text=text):
                self.assertEqual(self.router.archive.rewrite(text), text)

    def test_a_short_name_in_the_directory_is_no_retyped_hash(self):
        text = "see %s/cafe.png" % self.archive_dir
        self.assertEqual(self.router.archive.rewrite(text), text)

    def test_nothing_changes_when_the_archive_cannot_be_read(self):
        archive = MediaArchive(str(self.archive_dir / "absent"))
        for text in ("%s/%s.png" % (self.archive_dir / "absent", "a" * 64), "media:abc123abc123"):
            with self.subTest(text=text):
                self.assertEqual(archive.rewrite(text), text)

    def test_a_file_added_later_is_seen(self):
        archive = self.router.archive
        new = "fa" * 32
        self.assertEqual(archive.rewrite("media:" + new[:12]), MISSING)
        time.sleep(.01)
        (self.archive_dir / (new + ".mp4")).write_bytes(b"later")
        os.utime(self.archive_dir, ns=(time.time_ns(), time.time_ns()))
        self.assertEqual(archive.rewrite("media:" + new[:12]), "media:" + new[:12])

    def test_a_handle_cut_by_the_excerpt_is_dropped(self):
        line = self.line(self.tool("cut", "aurora " + "x" * 100 + " " + HANDLE + " trailing"))
        self.assertNotRegex(line["text"], r"media:[a-f0-9]{0,11}$")

    def test_media_entries_are_verified(self):
        media = _media('[returned image/png "a" (%s); bytes not stored in memory]'
                       '[returned image/png "b" (%s/%s.png); bytes not stored in memory]'
                       '[returned image/png "c" (media:deadbeefdead); bytes not stored in memory]'
                       '[returned image/png "d" (/home/debian/media-archive/%s.png); bytes not stored in memory]'
                       % (self.path, self.archive_dir, "0" * 64, "1" * 64))[1]
        self.router.archive.verify(media)
        self.assertEqual(media[0]["path"], HANDLE)
        for entry in media[1:3]:
            self.assertNotIn("path", entry)
            self.assertEqual(entry["note"], "not in the media archive")
        self.assertEqual(media[3]["path"], "/home/debian/media-archive/%s.png" % ("1" * 64))

    def test_a_host_this_archive_cannot_speak_for_keeps_its_path(self):
        media = [{"kind": "returned", "host": "opencode-server", "path": "~/.local/share/opencode/media-archive/%s.png" % ("2" * 64)},
                 {"kind": "returned", "host": "controller", "path": self.path}]
        self.router.archive.directory = str(Path("~/.local/share/opencode/media-archive").expanduser())
        self.router.archive.verify(media)
        self.assertIn("path", media[0])
        self.assertIn("path", media[1])

    def test_a_recalled_line_and_a_claim_are_rewritten(self):
        said = self.record("said", "assistant_message", "aurora fixture: saved to %s/%s.png" % (self.archive_dir, HELD[:50]))
        wrote = self.tool("wrote", "aurora fixture wrote %s" % self.path)
        ep = self.episode("ep_both", [wrote], "aurora fixture")
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", [said])
        ep["doc"]["claims"] = {"member_ids": [said["evidence_id"]]}
        item, _ = self.router._episode_item({**self.store.episode("ep_both"), "doc": ep["doc"]}, {}, {"aurora", "fixture"},
                                            include_claims=True, scope=self.scope, at=time.time())
        self.assertIn(HANDLE, item["lines"][0]["text"])
        self.assertIn(MISSING, item["assistant_claim"]["text"])
        self.assertNotIn(HELD[:50], item["assistant_claim"]["text"])

    def test_the_archive_directory_defaults_to_the_one_core_writes(self):
        from engmem import config
        self.assertTrue(config.load(Path(self.tmp.name) / "none")["opencode"]["media_archive"].endswith("/.local/share/opencode/media-archive"))


if __name__ == "__main__":
    unittest.main()
