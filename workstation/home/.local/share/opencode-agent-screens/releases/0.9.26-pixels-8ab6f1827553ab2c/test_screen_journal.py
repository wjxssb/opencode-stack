"""The screen journal: frames stored once by content, events that find them again, retention that keeps evidence."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from screen_journal import Journal, frame_shas  # noqa: E402


def image(color, size=(64, 48)):
    from PIL import Image
    return Image.new("RGB", size, color)


class Frames(unittest.TestCase):
    def setUp(self):
        self.j = Journal(tempfile.mkdtemp())

    def test_the_same_pixels_are_stored_once_under_their_sha256(self):
        a = self.j.put_image(image("red"))
        b = self.j.put_image(image("red"))
        self.assertEqual(a["sha256"], b["sha256"])
        self.assertTrue(a["path"].endswith(f"/objects/{a['sha256'][:2]}/{a['sha256']}.png"))
        self.assertEqual(self.j.usage()["frames"], 1)

    def test_context_views_are_shrunk_jpegs_and_details_exact_pngs(self):
        context = self.j.put_image(image("blue", (3200, 2000)), lossless=False, max_side=1600)
        self.assertEqual((context["width"], context["height"]), (1600, 1000))
        self.assertTrue(context["path"].endswith(".jpeg"))

    def test_events_find_their_frames_and_filter_by_owner_session_step(self):
        before, after = self.j.put_image(image("white")), self.j.put_image(image("black"))
        self.j.event("step", "visual-sandbox", owner="sbx_00000001", session="ses_a", step="sbx_00000001:1", actor="agent",
                     intent="open the menu", frames={"before": before, "after": after})
        self.j.event("change", "recorder", owner="sbx_00000002", actor="app", frames={"context": before})
        steps = self.j.events(step="sbx_00000001:1")
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["intent"], "open the menu")
        self.assertEqual(steps[0]["frames"]["after"]["sha256"], after["sha256"])
        self.assertEqual([e["owner"] for e in self.j.events(session="ses_a")], ["sbx_00000001"])
        self.assertEqual(len(self.j.events(kinds=["change"])), 1)

    def test_frame_references_are_found_at_any_depth(self):
        sha = "a" * 64
        self.assertEqual(frame_shas({"frames": {"during": [{"sha256": sha}], "x": {"sha256": "short"}}}), [sha])


class SharedJournal(unittest.TestCase):
    def test_many_processes_open_a_new_journal_at_once(self):
        """The recorder and every sandbox server open the same journal; a fresh one is switched to WAL by whichever
        comes first and nobody fails on the others' lock (2026-11-08: one opener got "database is locked")."""
        import subprocess
        root = tempfile.mkdtemp()
        code = ("import sys; sys.path.insert(0, %r); from screen_journal import Journal; "
                "j = Journal(%r); j.event('note', 'test', actor='app', n=int(sys.argv[1]))" % (os.path.dirname(os.path.abspath(__file__)), root))
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(i)], stderr=subprocess.PIPE) for i in range(8)]
        errors = [p.communicate()[1].decode() for p in procs if p.wait() != 0]
        self.assertEqual(errors, [])
        self.assertEqual(sorted(e["n"] for e in Journal(root).events()), list(range(8)))


class Retention(unittest.TestCase):
    def setUp(self):
        self.j = Journal(tempfile.mkdtemp())
        self.now = time.time()

    def age(self, days):
        return self.now - days * 86400

    def put_old(self, color):
        frame = self.j.put_image(image(color))
        self.j.db.execute("UPDATE frame SET t = ? WHERE sha = ?", (self.age(1), frame["sha256"]))
        return frame

    def test_plain_changes_go_after_two_days_keyframes_after_two_weeks_steps_after_a_month(self):
        plain, key, step, recent = (self.put_old(c) for c in ("red", "green", "blue", "gray"))
        self.j.event("change", "recorder", t=self.age(3), frames={"context": plain})
        self.j.event("change", "recorder", t=self.age(3), keyframe=True, frames={"context": key})
        self.j.event("step", "visual-sandbox", t=self.age(20), frames={"after": step})
        self.j.event("change", "recorder", t=self.age(1), frames={"context": recent})
        self.j.gc(now=self.now)
        kept = {e["frames"].get("context", e["frames"].get("after"))["sha256"] for e in self.j.events()}
        self.assertEqual(kept, {key["sha256"], step["sha256"], recent["sha256"]})
        self.assertFalse(os.path.exists(plain["path"]))
        self.assertTrue(os.path.exists(step["path"]))

    def test_over_budget_the_oldest_plain_changes_go_first(self):
        frames = [self.put_old(c) for c in ("red", "green", "blue")]
        for i, f in enumerate(frames):
            self.j.event("change", "recorder", t=self.age(1.5 - i * 0.1), frames={"context": f})
        step = self.put_old("white")
        self.j.event("step", "visual-sandbox", t=self.age(1.9), frames={"after": step})
        self.j.gc(now=self.now, budget=1)
        self.assertEqual([e["kind"] for e in self.j.events()], ["step"])

    def test_a_frame_just_stored_is_never_swept_before_its_event_is_written(self):
        fresh = self.j.put_image(image("orange"))       # no event yet: another process is about to write it
        self.j.gc(now=self.now)
        self.assertTrue(os.path.exists(fresh["path"]))


if __name__ == "__main__":
    unittest.main()
