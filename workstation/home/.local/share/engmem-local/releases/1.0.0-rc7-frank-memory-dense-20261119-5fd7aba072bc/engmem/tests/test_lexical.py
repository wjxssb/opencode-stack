"""The canonical lane's index and what the gate and the packer do with it: rare terms decide, across the whole corpus."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engmem.lexical import LexicalIndex, content, contiguity, expand, is_identifier
from engmem.retrieval import MediaArchive, Router, _excerpt_start, terms
from engmem.store import scope_key
from engmem.tests import test_retrieval_production as fixtures


class Docs:
    """The one query the index runs, over rows as the store holds them."""
    def __init__(self, *rows):
        self.rows = list(rows)

    def q(self, sql, args=()):
        if "count(*)" in sql:
            return [(sum(r[3] == "current" for r in self.rows),)]
        if "session_id FROM episodes" in sql:
            return [(r[0], "ses_" + r[0]) for r in self.rows if r[3] == "current" and r[2] == args[0] and r[0] in args[1:]]
        if "status='current' AND scope_key" in sql:
            return [(r[0], r[4]) for r in self.rows if r[3] == "current" and r[2] == args[0] and r[0] in args[1:]]
        if "episode_id IN" in sql:
            return [(r[0], r[4]) for r in self.rows if r[0] in args]
        rows = sorted((r for r in self.rows if r[5] > args[0] or (r[5] == args[1] and r[0] > args[2])), key=lambda r: (r[5], r[0]))
        return rows[:args[3]]


def row(eid, text, *, rev="r1", scope="s", status="current", at=1.0):
    return (eid, rev, scope, status, json.dumps({"text": text}), at, "[]")


class Terms(unittest.TestCase):
    def test_a_path_holds_its_parts_and_an_archive_file_its_handle(self):
        got = expand({"/srv/app/worker_pool.py:12", "/x/media-archive/" + "a" * 64 + ".png"})
        self.assertLessEqual({"worker_pool", "srv", "app"}, got)
        self.assertIn("media:" + "a" * 12, got)

    def test_a_name_inside_a_longer_token_is_still_that_name(self):
        self.assertIn("desktop_export_snapshot", expand({"core.desktop_export_snapshot"}))

    def test_a_date_or_a_word_is_not_a_name(self):
        self.assertFalse(is_identifier("worker"))
        self.assertTrue(is_identifier("worker_pool"))

    def test_question_words_go_unless_they_are_all_it_says(self):
        self.assertNotIn("earlier", content("What did we decide earlier about Aurora migration?"))
        self.assertIn("aurora", content("What did we decide earlier about Aurora migration?"))
        self.assertNotIn("结论", content("之前关于海马养殖的结论是什么？"))
        self.assertEqual(content("what happened earlier"), "what happened earlier")

    def test_contiguity_is_the_longest_unbroken_stretch(self):
        self.assertEqual(contiguity("What did we decide about read the returned path?", "then read the returned path now"), 1.0)
        self.assertLess(contiguity("read the returned path", "the path was returned after a read"), .5)
        self.assertEqual(contiguity("海马养殖", "海马养殖场"), 1.0)
        self.assertEqual(contiguity("word", "word"), 0.0)

    def test_question_words_in_a_row_are_no_quote(self):
        self.assertEqual(contiguity("what did we decide about sourdough hydration", "what did we decide about it"), 0.0)


class Index(unittest.TestCase):
    def index(self, *rows):
        index = LexicalIndex(Docs(*rows), terms)
        index.start(wait=True)
        return index

    def test_an_exact_name_wins_past_any_number_of_newer_documents(self):
        rows = [row(f"ep_{n}", "ordinary note about a migration", at=float(n)) for n in range(700)]
        rows.append(row("ep_old", "the zanzibar_route_governor failed", at=.5))
        found = self.index(*rows).search("s", terms("what about zanzibar_route_governor migration"))
        self.assertEqual(found[0][0], "ep_old")
        self.assertTrue(found[0][2])

    def test_common_words_alone_are_not_a_match(self):
        rows = [row(f"ep_{n}", f"之前 关于 什么 note{n}", at=float(n)) for n in range(40)]
        self.assertEqual(self.index(*rows).search("s", terms(content("之前关于阳台海马养殖的结论是什么"))), [])

    def test_a_common_identifier_is_not_a_name_that_decides(self):
        rows = [row(f"ep_{n}", f"bound 127.0.0.1 note{n}", at=float(n)) for n in range(600)]
        index = self.index(*rows)
        self.assertFalse(index.rare("127.0.0.1"))
        self.assertTrue(index.rare("never_seen_name"))

    def test_a_name_inside_a_longer_token_is_found_and_not_its_parts_apart(self):
        rows = [row("ep_whole", "ran engmem-baseline.service twice"), row("ep_apart", "a baseline of the service")]
        rows += [row(f"ep_{n}", f"unrelated padding{n}") for n in range(8)]
        found = self.index(*rows).search("s", terms("baseline.service"))
        self.assertEqual(found[0][0], "ep_whole")
        self.assertTrue(found[0][2])
        self.assertFalse(found[1][2] if len(found) > 1 else False)

    def test_an_unbroken_quote_beats_the_same_words_apart(self):
        rows = [row(f"ep_{n}", f"the report said stop and a result came {n}", at=2.0) for n in range(30)]
        rows.append(row("ep_quote", "please stop and report the result then", at=1.0))
        found = self.index(*rows).search("s", terms("stop report result"), question="What about stop and report the result?")
        self.assertEqual(found[0][0], "ep_quote")

    def test_a_word_finds_a_longer_form_and_a_numbered_name(self):
        rows = [row("ep_b", "zebrafinch12.png recorded")] + [row(f"ep_{n}", f"unrelated padding{n}") for n in range(8)]
        self.assertEqual(self.index(*rows).search("s", {"zebrafinch"})[0][0], "ep_b")

    def test_a_word_finds_its_longer_form(self):
        rows = [row("ep_a", "the aurora migration failed twice")] + [row(f"ep_{n}", f"unrelated padding{n}") for n in range(8)]
        self.assertEqual(self.index(*rows).search("s", terms("aurora fail"))[0][0], "ep_a")

    def test_changes_reach_the_index_and_only_current_episodes_stay(self):
        docs = Docs(row("ep_a", "aurora_migration_step", at=1.0), row("ep_b", "aurora_migration_step", at=1.0))
        index = LexicalIndex(docs, terms)
        index.start(wait=True)
        self.assertEqual({f[0] for f in index.search("s", {"aurora_migration_step"})}, {"ep_a", "ep_b"})
        docs.rows[0] = row("ep_a", "aurora_migration_step", status="deleted", rev="r2", at=2.0)
        docs.rows[1] = row("ep_b", "something else", rev="r2", at=2.0)
        docs.rows.append(row("ep_c", "aurora_migration_step", at=2.0))
        index.checked = -99
        self.assertEqual([f[0] for f in index.search("s", {"aurora_migration_step"})], ["ep_c"])
        self.assertEqual(index.alive, 2)

    def test_a_status_that_changed_since_the_last_look_is_not_returned(self):
        docs = Docs(row("ep_a", "aurora_migration_step"))
        index = LexicalIndex(docs, terms)
        index.start(wait=True)
        docs.rows[0] = row("ep_a", "aurora_migration_step", status="superseded")
        index.checked = 1e18
        self.assertEqual(index.search("s", {"aurora_migration_step"}), [])

    def test_what_a_digest_does_not_say_can_come_from_its_members(self):
        index = LexicalIndex(Docs(row("ep_a", "a picture was attached")), terms, lambda text, ids: {"media:" + "b" * 12})
        index.start(wait=True)
        self.assertEqual(index.search("s", terms("which work used media:" + "b" * 12))[0][0], "ep_a")

    def test_another_scope_is_not_found(self):
        self.assertEqual(self.index(row("ep_a", "aurora_migration_step", scope="t")).search("s", {"aurora_migration_step"}), [])

    def test_more_episodes_than_a_page_share_one_timestamp(self):
        rows = [row(f"ep_{n}", f"name_{n}_here") for n in range(300)]
        index = self.index(*rows)
        self.assertEqual(index.alive, 300)


class Fresh(unittest.TestCase):
    def index(self, *rows):
        index = LexicalIndex(Docs(*rows), terms)
        index.start(wait=True)
        return index

    def test_the_newest_holder_is_found_though_older_ones_hold_more(self):
        rows = [row(f"ep_{n}", "qualification codeword zebra", at=1000.0 + n) for n in range(40)]
        rows.append(row("ep_new", "qualification zebra written", at=5000.0))
        rows += [row(f"ep_pad{n}", f"padding{n}", at=1.0) for n in range(40)]
        index = self.index(*rows)
        tokens = terms("qualification codeword zebra")
        self.assertNotIn("ep_new", [f[0] for f in index.search("s", tokens)])
        self.assertEqual(index.fresh("s", tokens, now=5100.0)[0][0], "ep_new")

    def test_what_is_not_about_the_question_is_not_fresh(self):
        rows = [row("ep_new", "something else entirely", at=9e5)] + [row(f"ep_{n}", f"zebra padding{n}", at=1.0) for n in range(9)]
        self.assertEqual(self.index(*rows).fresh("s", terms("zebra"), now=1e6), [])

    def test_the_asking_session_s_own_newest_turns_do_not_use_up_the_slots(self):
        rows = [row(f"ep_{n}", "zebra written", at=5000.0 + n) for n in range(100)] + [row("ep_other", "zebra written", at=4000.0)]
        rows += [row(f"ep_pad{n}", f"padding{n}", at=1.0) for n in range(20)]
        docs = Docs(*rows)
        real = docs.q
        docs.q = lambda sql, args=(): ([(a, "ses_other" if a == "ep_other" else "ses_me") for a in args[1:]] if "session_id FROM" in sql else real(sql, args))
        index = LexicalIndex(docs, terms)
        index.start(wait=True)
        self.assertEqual(index.fresh("s", terms("zebra"), now=5200.0, excluding="ses_me")[0][0], "ep_other")

    def test_older_than_the_window_is_not_fresh(self):
        rows = [row("ep_old", "zebra written", at=1.0)] + [row(f"ep_{n}", f"padding{n}", at=1.0) for n in range(9)]
        self.assertEqual(self.index(*rows).fresh("s", terms("zebra"), now=1e9), [])

    def test_another_scope_and_the_asking_session_are_left_out(self):
        rows = [row("ep_mine", "zebra written", at=5000.0), row("ep_other", "zebra written", scope="t", at=5000.0)]
        rows += [row(f"ep_{n}", f"padding{n}", at=1.0) for n in range(8)]
        docs = Docs(*rows)
        real = docs.q
        docs.q = lambda sql, args=(): ([("ep_mine", "ses_me")] if "session_id" in sql else real(sql, args))
        index = LexicalIndex(docs, terms)
        index.start(wait=True)
        self.assertEqual(index.fresh("s", terms("zebra"), now=5100.0)[0][0], "ep_mine")
        self.assertEqual(index.fresh("s", terms("zebra"), now=5100.0, excluding="ses_me"), [])


class Excerpt(unittest.TestCase):
    def test_a_term_past_what_is_read_moves_the_window(self):
        archive = MediaArchive.__new__(MediaArchive)
        with patch.object(MediaArchive, "rewrite", side_effect=lambda text: text):
            text = "x " * 300 + "the failing_name_here line " + "y " * 100
            shown = archive.excerpt(text, 700, {"failing_name_here"}, 240)[:240]
            self.assertIn("failing_name_here", shown)
            self.assertTrue(archive.excerpt(text, 700, None, 240).startswith("x x"))

    def test_an_opening_that_already_holds_it_stays(self):
        self.assertEqual(_excerpt_start("needle_name " + "x " * 500, {"needle_name"}, 240), 0)


class Gate(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.Retrieval()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.f = self.fixture
        with self.f.store.tx() as db:
            db.execute("UPDATE episodes SET scope_key=?", (scope_key(self.f.scope),))

    def auto(self, query):
        return self.f.router.frame(self.f.scope, query, mode="auto")[0]

    def test_a_name_nothing_holds_returns_nothing_though_the_score_is_high(self):
        for fact in self.f.hs.facts:
            fact["scores"] = {"semantic": .88}
        self.assertEqual(self.auto("What happened with wombat_ledger_compactor during the Aurora migration?")["relevant_history"], [])

    def test_a_quoted_fragment_finds_its_episode(self):
        self.assertTrue(self.auto("What did we decide earlier about Aurora migration?")["relevant_history"])


class Waiting(unittest.TestCase):
    def test_a_build_that_failed_does_not_keep_a_waiter(self):
        class Broken(Docs):
            def q(self, sql, args=()):
                if "count(*)" in sql:
                    return [(0,)]
                raise OSError("disk")
        index = LexicalIndex(Broken(), terms)
        with self.assertRaises(OSError):
            index.start(wait=True)
        self.assertFalse(index.ready)


class Packing(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.Retrieval()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.f = self.fixture
        with self.f.store.tx() as db:
            db.execute("UPDATE episodes SET scope_key=?", (scope_key(self.f.scope),))

    def test_an_episode_that_does_not_fit_keeps_the_line_that_answers(self):
        first = self.f.router.frame(self.f.scope, "why did Aurora migration fail", mode="auto")[0]
        size = first["budget"]["frame_tokens"]
        for cap in range(size - 40, size, 4):
            frame = self.f.router.frame(self.f.scope, "why did Aurora migration fail", mode="manual", budget=cap)[0]
            for item in frame["relevant_history"]:
                if item.get("partial_episode"):
                    self.assertEqual(len(item["source_ids"]), len(item["lines"]))
                    self.assertTrue(any("aurora" in line["text"].lower() for line in item["lines"]))


if __name__ == "__main__":
    unittest.main()
