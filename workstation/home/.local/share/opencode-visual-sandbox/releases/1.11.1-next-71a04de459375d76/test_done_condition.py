"""cu-verify/1 §4: a task's done_condition (native, text, roi, file) is sampled at configure and at done, and done is
verified only when each condition newly holds and they do not rest on screen pixels alone."""
import os
import shutil
import tempfile
import threading
import time
import types
import unittest

from PIL import Image, ImageDraw

import cu_step
import server


class FakeBox:
    def __init__(self, colour=(255, 255, 255)):
        self.image = Image.new("RGB", (200, 100), colour)
        self.operation_lock = threading.Lock()

    def geometry(self):
        return self.image.size

    def capture(self):
        return self.image.copy()


class Predicates(unittest.TestCase):
    def test_kinds_are_checked(self):
        with self.assertRaises(server.ToolError):
            server.done_predicate({"kind": "model_says"})
        with self.assertRaises(server.ToolError):
            server.done_predicate({"kind": "file", "sandbox_id": "s", "path": "relative.txt"})
        with self.assertRaises(server.ToolError):
            server.done_predicate({"kind": "file", "path": "/tmp/x.txt"})           # whose program writes it?
        with self.assertRaises(server.ToolError):
            server.done_predicate({"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 2, "height": 2}})
        got = server.done_predicate({"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 20, "height": 20},
                                     "change": "colour", "colour": "#FF0000"})
        self.assertEqual((got["colour"], got["share"]), ("#ff0000", 0.2))

    def test_file_exists_changed_contains(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "out.txt")
        p = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": path, "state": "changed"})
        before = server.done_sample(p)
        self.assertEqual(before["status"], "absent")
        open(path, "w").write("Total: 42\n")
        self.assertEqual(server.done_sample(p, before)["status"], "matched")
        same = server.done_sample(p)
        self.assertEqual(server.done_sample(p, same)["status"], "unmatched")
        c = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": path, "state": "contains", "text": "total: 42"})
        self.assertEqual(server.done_sample(c)["status"], "matched")
        self.assertNotIn("head", server.done_sample(c))           # no file content leaves the sampler

    def test_contains_reads_past_the_first_mib(self):
        # Codex round 13 on #101: a log whose result is near its end, past the first MiB, never matched.
        d = tempfile.mkdtemp()
        path = os.path.join(d, "run.log")
        with open(path, "w") as f:
            f.write("step ok\n" * 300000)                    # ~2.4 MB
            f.write("FINAL RESULT: PASS\n")
        c = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": path, "state": "contains", "text": "final result: pass"})
        self.assertEqual(server.done_sample(c)["status"], "matched")
        absent = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": path, "state": "contains", "text": "FINAL RESULT: FAIL"})
        self.assertEqual(server.done_sample(absent)["status"], "unmatched")
        # and across the edge of two reads: the words either side of it stay apart and still match
        edge = os.path.join(d, "edge.log")
        with open(edge, "w") as f:
            f.write("x" * ((1 << 20) - 6) + "FINAL RESULT: PASS")
        e = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": edge, "state": "contains", "text": "final result: pass"})
        self.assertEqual(server.done_sample(e)["status"], "matched")
        joined = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": edge, "state": "contains", "text": "finalresult"})
        self.assertEqual(server.done_sample(joined)["status"], "unmatched")

    def test_a_directory_is_no_output_file(self):
        # Codex round 5 on #101: an absent report.pdf that became a directory passed as a produced file.
        d = tempfile.mkdtemp()
        path = os.path.join(d, "report.pdf")
        for state in ("exists", "changed"):
            p = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": path, "state": state})
            before = server.done_sample(p)
            self.assertEqual(before["status"], "absent")
            os.mkdir(path)
            try:
                self.assertEqual(server.done_sample(p, before)["status"], "unmatched")
            finally:
                os.rmdir(path)
        c = server.done_predicate({"kind": "file", "sandbox_id": "s", "path": path, "state": "contains", "text": "x"})
        os.mkdir(path)
        self.assertEqual(server.done_sample(c)["status"], "unmatched")

    def test_roi_any_and_colour(self):
        b = FakeBox()
        orig = server.get
        server.get = lambda a: b
        try:
            p = server.done_predicate({"kind": "roi", "sandbox_id": "s", "region": {"x": 10, "y": 10, "width": 60, "height": 40}})
            before = server.done_sample(p)
            self.assertEqual(before["status"], "unmatched")
            self.assertEqual(server.done_sample(p, before)["status"], "unmatched")
            ImageDraw.Draw(b.image).rectangle((20, 20, 50, 40), fill=(220, 30, 30))
            self.assertEqual(server.done_sample(p, before)["status"], "matched")
            c = server.done_predicate({"kind": "roi", "sandbox_id": "s", "region": {"x": 20, "y": 20, "width": 30, "height": 20},
                                       "change": "colour", "colour": "#dc1e1e", "share": 0.5})
            self.assertEqual(server.done_sample(c)["status"], "matched")
        finally:
            server.get = orig


class TextReads(unittest.TestCase):
    def test_words_match_within_one_reading_never_across_two(self):
        b, orig = FakeBox(), (server.get, server.ocr_reads)
        server.get = lambda a: b
        pred = server.done_predicate({"kind": "text", "sandbox_id": "sbx_00000000",
                                      "region": {"x": 0, "y": 0, "width": 200, "height": 100}, "words": "Status:  Saved"})
        try:
            server.ocr_reads = lambda image, until=None: ["", "status: saved be"]          # only the sparse reading saw it
            self.assertEqual(server.done_sample(pred, None)["status"], "matched")
            server.OCR_SEEN.clear()                                             # the same picture is not read twice
            server.ocr_reads = lambda image, until=None: ["report status:", "saved"]       # halves in two readings
            self.assertEqual(server.done_sample(pred, None)["status"], "absent")
        finally:
            server.get, server.ocr_reads = orig


class Done(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.task = cu_step.Task("ses_test", self.root)
        self.journal = cu_step.Journal("ses_test", self.root)
        self.box = FakeBox()
        self.orig = server.get
        server.get = lambda a: self.box

    def tearDown(self):
        server.get = self.orig

    def configure(self, raw):
        cond = server.done_baselines(self.task.session, [server.done_predicate(r) for r in raw])
        self.task.update(lambda r: r.update(done_condition=cond))
        return cond

    def act(self, sandbox="s", step="s:1", screen="changed", **held):
        """An input went out. held: what was read of each condition right before it (by default as at configure time)."""
        cond = self.task.data["done_condition"]
        self.journal.begin(step, "appsandbox", "click", {}, "low", None, "k", sandbox=sandbox)
        self.journal.end(step, "yes", "unknown")
        self.journal.measured(step, conditions={f"done:{e['id']}": held.get(f"c{e['id']}", e["before"]["status"]) for e in cond["entries"]}, screen=screen)

    def test_pixels_only_stays_pending(self):
        cond = self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}}])
        self.act()
        ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        server.complete_done_condition(self.task, self.journal, "drew it", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "pixels_only"))
        self.assertNotEqual(self.task.data["state"], "done")

    def test_pixels_and_a_file_verify(self):
        path = os.path.join(tempfile.mkdtemp(), "drawing.png")
        cond = self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}},
                               {"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        self.act()
        ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        self.box.image.save(path)
        server.complete_done_condition(self.task, self.journal, "drew and saved it", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual(got["status"], "verified", got)
        self.assertEqual(got["families"], ["file_output", "pixels"])
        self.assertEqual(self.task.data["state"], "done")

    def test_no_input_after_configure_is_not_done(self):
        path = os.path.join(tempfile.mkdtemp(), "x.txt")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        open(path, "w").write("x")
        server.complete_done_condition(self.task, self.journal, "it exists", cond)
        self.assertEqual(self.task.data["completion_verification"]["reason"], "no_task_input_recorded")

    def test_already_true_at_configure_is_no_evidence(self):
        path = os.path.join(tempfile.mkdtemp(), "x.txt")
        open(path, "w").write("x")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        self.act()
        server.complete_done_condition(self.task, self.journal, "it exists", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual(got["constraints"][0]["status"], "no_initial_difference")
        self.assertEqual(got["status"], "pending_verification")

    def test_changing_a_file_that_already_exists_is_evidence(self):
        # state "changed" on an existing file: the configure-time sample is the baseline, not a match (Codex P2, PR #100)
        path = os.path.join(tempfile.mkdtemp(), "report.txt")
        open(path, "w").write("draft\n")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "changed"}])
        self.assertEqual(cond["entries"][0]["before"]["status"], "unmatched")
        self.act()
        server.complete_done_condition(self.task, self.journal, "not saved yet", cond)
        row = self.task.data["completion_verification"]["constraints"][0]
        self.assertEqual((row["before"], row["after"], row["status"]), ("unmatched", "unmatched", "not_observed"))
        open(path, "w").write("final\n")
        server.complete_done_condition(self.task, self.journal, "saved it", cond)
        row = self.task.data["completion_verification"]["constraints"][0]
        self.assertEqual((row["before"], row["after"], row["status"]), ("unmatched", "matched", "met"))

    def file_goal(self, **more):
        path = os.path.join(tempfile.mkdtemp(), "out.txt")
        return path, {"kind": "file", "sandbox_id": "s", "path": path, "state": "exists", **more}

    def test_a_file_anywhere_on_the_computer_is_no_proof_by_itself(self):
        # Codex round 24: any absolute path and any input of the task completed it
        path, wanted = self.file_goal()
        cond = self.configure([wanted])
        self.act()
        open(path, "w").write("another program wrote this")
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "file_outside_the_sandbox_only"))

    def test_a_file_in_the_sandboxs_own_folder_stands_alone(self):
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        self.box.gui, self.box.root = True, tempfile.mkdtemp()
        server.claim_folder(self.box.root)
        self.box.workdir = os.path.join(self.box.root, "workspace")
        os.mkdir(self.box.workdir)
        path = os.path.join(self.box.workdir, "out.txt")
        wanted = {"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}
        cond = self.configure([wanted])
        self.act(screen="unchanged")                     # ctrl+s may show nothing
        open(path, "w").write("x")
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        self.assertEqual(self.task.data["completion_verification"]["status"], "verified")
        os.symlink("/etc/hostname", os.path.join(self.box.workdir, "link"))
        self.assertEqual(server.file_place(self.box, os.path.join(self.box.workdir, "link")), "elsewhere")   # a link out of it

    def test_a_folder_another_sandbox_was_ever_started_in_proves_nothing_by_itself(self):
        # Codex review 26: B was started in A's private folder, wrote the file and was closed; A's condition then held "by A"
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        self.box.gui, self.box.root = True, tempfile.mkdtemp(prefix=server.SANDBOX_ROOT)
        server.claim_folder(self.box.root)
        self.box.workdir = os.path.join(self.box.root, "workspace")
        os.mkdir(self.box.workdir)
        server.note_shared(self.box, self.box.workdir)           # its own start shares it with nobody
        path = os.path.join(self.box.workdir, "out.txt")
        self.assertEqual(server.file_place(self.box, path), "own")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        other = types.SimpleNamespace(root=tempfile.mkdtemp(prefix=server.SANDBOX_ROOT))
        server.claim_folder(other.root)
        server.note_shared(other, self.box.workdir)              # B starts there, writes, and is gone: nothing of it is left
        open(path, "w").write("B wrote this")
        self.act()
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "file_outside_the_sandbox_only"))
        self.assertEqual(server.file_place(self.box, path), "elsewhere")
        self.assertEqual(server.file_place(other, os.path.join(other.root, "x")), "own")

    def test_a_folder_once_shared_or_made_anew_at_its_place_is_nobodys_own(self):
        # Codex round 28: sharing took the note away, and a later note made it one's own again; a folder made anew by
        # another program at the place of one that went was taken for it
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        shared, again = (tempfile.mkdtemp(prefix=server.SANDBOX_ROOT) for _ in range(2))
        for root in (shared, again):
            server.claim_folder(root)
            self.assertTrue(server.folder_is_own(root))
        server.note_shared(types.SimpleNamespace(root=again), shared)
        server.claim_folder(shared)
        self.assertFalse(server.folder_is_own(shared))
        shutil.rmtree(again)
        os.mkdir(again)
        self.assertFalse(server.folder_is_own(again))
        open(os.path.join(again, server.OWN_TOKEN), "w").write("guess")
        self.assertFalse(server.folder_is_own(again))

    def test_the_folder_a_condition_was_set_in_is_the_one_its_file_must_be_in(self):
        # Codex round 29: a copy put in its place carries the token; one made anew there later has a note of its own
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        self.box.gui, self.box.root = True, tempfile.mkdtemp(prefix=server.SANDBOX_ROOT)
        server.claim_folder(self.box.root)
        path = os.path.join(self.box.root, "out.txt")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        self.assertEqual(cond["entries"][0]["place"], "own")
        copy = self.box.root + "-copy"
        shutil.copytree(self.box.root, copy)
        shutil.rmtree(self.box.root)
        os.rename(copy, self.box.root)
        self.assertIsNone(server.folder_mark(self.box.root))
        # and anew: its old note is swept, a sandbox claims the place again
        shutil.rmtree(self.box.root)
        os.utime(server.own_mark(self.box.root), (1, 1))
        server.claim_folder(tempfile.mkdtemp(prefix=server.SANDBOX_ROOT))
        os.mkdir(self.box.root)
        server.claim_folder(self.box.root)
        self.assertIsNotNone(server.folder_mark(self.box.root))
        open(path, "w").write("another sandbox wrote this")
        self.act()
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "file_outside_the_sandbox_only"))

    def test_a_folder_made_anew_with_a_note_and_token_that_match_it_is_not_the_one_held(self):
        # Codex round 30: where the old folder's inode is given to a new one, a copied token and note match it; the old one,
        # held open by the server, keeps its inode, so the new one has another, and the old one has no link left
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        root = tempfile.mkdtemp(prefix=server.SANDBOX_ROOT)
        server.claim_folder(root)
        self.assertIsNotNone(server.folder_mark(root))
        shutil.rmtree(root)
        os.mkdir(root)
        st = os.stat(root)
        forged = f"{'0' * 32}:{st.st_dev}:{st.st_ino}"          # what a reused inode would make of the old note
        open(server.own_mark(root), "w").write(f"{os.path.realpath(root)}\n{forged}")
        open(os.path.join(root, server.OWN_TOKEN), "w").write(forged)
        self.assertIsNone(server.folder_mark(root))
        # and a folder nobody claimed in this server's life is nobody's
        server.HELD.pop(os.path.realpath(root), None)
        self.assertIsNone(server.folder_mark(root))

    def test_a_folder_moved_away_shared_and_moved_back_is_not_ones_own(self):
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        root = tempfile.mkdtemp(prefix=server.SANDBOX_ROOT)
        server.claim_folder(root)
        away = os.path.join(tempfile.mkdtemp(), "elsewhere")
        os.rename(root, away)
        self.assertIsNone(server.folder_mark(root))
        other = types.SimpleNamespace(root=tempfile.mkdtemp(prefix=server.SANDBOX_ROOT))
        server.claim_folder(other.root)
        server.note_shared(other, away)                          # known by what it is, not by its name
        os.rename(away, root)
        self.assertIsNone(server.folder_mark(root))

    def test_a_folder_moved_reached_by_a_link_shared_and_moved_back_is_not_ones_own(self):
        # Codex round 31: the sharing went to a note named by the path the link led to, not to the folder's own
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        root = tempfile.mkdtemp(prefix=server.SANDBOX_ROOT)
        key = server.claim_folder(root)
        self.assertIsNotNone(server.folder_mark(root))
        away = os.path.join(tempfile.mkdtemp(), "elsewhere")
        os.rename(root, away)
        os.symlink(away, root)
        self.assertIsNone(server.folder_mark(root))               # a link to it is not the folder at its place
        other = types.SimpleNamespace(root=tempfile.mkdtemp(prefix=server.SANDBOX_ROOT))
        server.claim_folder(other.root)
        server.note_shared(other, root)
        os.unlink(root)
        os.rename(away, root)
        self.assertIsNone(server.folder_mark(root))
        # and whatever the path names when it goes, what was held is let go
        os.rename(root, away)
        os.symlink(away, root)
        server.drop_folder(root, key)
        self.assertNotIn(key, server.HELD)

    def test_a_note_that_is_not_one_goes_with_the_next_sweep(self):
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        notes = os.path.join(cu_step.ROOT, "own-folders")
        os.makedirs(notes)
        for n in range(5):
            open(os.path.join(notes, f"visual-sandbox-sbx_cut{n}"), "w").write("/tmp/half")
            os.utime(os.path.join(notes, f"visual-sandbox-sbx_cut{n}"), (1, 1))
        root = tempfile.mkdtemp(prefix=server.SANDBOX_ROOT)
        server.claim_folder(root)
        self.assertEqual(os.listdir(notes), [os.path.basename(root)])

    def test_whose_a_folder_is_stands_only_as_long_as_the_note_of_it_can_be_read(self):
        # Codex review 27: an unreadable record was taken for "shared with nobody"; the record grew with every folder
        self.addCleanup(setattr, cu_step, "ROOT", cu_step.ROOT)
        cu_step.ROOT = tempfile.mkdtemp()
        roots = [tempfile.mkdtemp(prefix=server.SANDBOX_ROOT) for _ in range(5)]
        for root in roots:
            server.claim_folder(root)
        notes = os.path.join(cu_step.ROOT, "own-folders")
        self.box.gui, self.box.root = True, roots[0]
        path = os.path.join(roots[0], "out.txt")
        self.assertEqual(server.file_place(self.box, path), "own")
        for spoil in (lambda n: open(n, "w").write("\0"), lambda n: (os.unlink(n), os.mkdir(n))):
            spoil(server.own_mark(roots[0]))
            self.assertEqual(server.file_place(self.box, path), "elsewhere")
        # what cannot be taken back keeps the other sandbox from starting there, not from starting
        with self.assertRaises(server.ToolError):
            server.note_shared(types.SimpleNamespace(root=roots[1]), roots[0])
        server.note_shared(types.SimpleNamespace(root=roots[1]), roots[1])
        os.rmdir(server.own_mark(roots[0]))
        # a folder that goes takes its note along; one that went by itself loses it when the next one is made
        server.drop_folder(roots[1])
        shutil.rmtree(roots[2])
        os.utime(server.own_mark(roots[2]), (1, 1))
        os.mkdir(os.path.join(notes, "0-unreadable"))             # one that cannot be read keeps none of the others
        server.claim_folder(roots[0])
        self.assertEqual(sorted(n for n in os.listdir(notes) if n != "0-unreadable"), sorted(os.path.basename(r) for r in (roots[0], roots[3], roots[4])))

    def test_a_working_folder_two_sandboxes_share_proves_nothing_by_itself(self):
        # Codex round 25: A and B were started in one folder; an unrelated click in A, then B writes the file
        shared = tempfile.mkdtemp()
        self.box.gui, self.box.root, self.box.workdir = True, tempfile.mkdtemp(), shared
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": os.path.join(shared, "out.txt"), "state": "exists"}])
        self.assertEqual(cond["entries"][0]["place"], "elsewhere")
        self.act()
        open(os.path.join(shared, "out.txt"), "w").write("B wrote this")
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "file_outside_the_sandbox_only"))

    def native(self, *statuses):
        seen = iter(statuses)
        self.addCleanup(setattr, server, "completion_sample", server.completion_sample)
        server.completion_sample = lambda predicate, parts=None: {"status": next(seen)}
        return self.configure([{"kind": "native", "sandbox_id": "s", "role": "label", "name": "Saved", "state": "visible"}])

    def finish(self, cond):
        server.complete_done_condition(self.task, self.journal, "it says saved", cond)
        got = self.task.data["completion_verification"]
        return got["status"], got["reason"]

    def test_a_condition_that_came_true_by_itself_completes_nothing(self):
        # Codex round 25: "Saved" appears after configure and before an input that misses
        pending = "pending_verification"
        for rows, why in (([dict(c0="matched")], "held_before_every_input"),
                          ([dict(screen="unchanged")], "the_input_before_it_changed_nothing"),
                          ([dict(), dict(screen="unchanged")], "the_input_before_it_changed_nothing"),
                          ([dict(screen="unmeasured")], "effect_of_the_input_not_measured"),
                          ([dict(c0="unavailable")], "not_read_before_any_input"),
                          ([dict(), dict(c0="unavailable")], "not_read_before_a_later_input")):
            self.setUp()
            cond = self.native("absent", "matched")
            for i, row in enumerate(rows):
                self.act(step=f"s:{i}", **row)
            self.assertEqual(self.finish(cond), (pending, why), rows)
            self.assertNotEqual(self.task.data["state"], "done")

    def test_an_input_not_known_to_have_gone_is_never_passed_over_even_once_reported(self):
        # Codex round 43: a later input whose receipt was lost, reported by the agent, was left out, and the condition was put
        # down to an earlier input
        cond = self.native("absent", "matched")
        self.act(step="s:1")                                            # A: changed the screen, condition absent before it
        self.journal.begin("s:2", "appsandbox", "click", {}, "sensitive", "send", "k2", sandbox="s")
        self.journal.measured("s:2", conditions={f"done:{e['id']}": "absent" for e in cond["entries"]})
        self.journal.end("s:2", "unknown", "unknown", "TIMEOUT")         # B: may or may not have gone
        self.journal.confirm_delivered("s:2", {"detail": "it shows", "view_id": "v1"})
        status, why = self.finish(cond)
        self.assertEqual(status, "pending_verification")
        self.assertNotEqual(self.task.data["state"], "done")

    def test_an_input_not_known_to_have_gone_is_never_what_brought_it_about(self):
        # Codex round 44: a file condition put down to an input whose receipt was lost, made true by something else
        path = os.path.join(tempfile.mkdtemp(), "out.txt")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        self.journal.begin("s:1", "appsandbox", "click", {}, "low", None, "k1", sandbox="s")
        self.journal.measured("s:1", conditions={f"done:{e['id']}": "absent" for e in cond["entries"]})
        self.journal.end("s:1", "unknown", "unknown", "TIMEOUT")
        open(path, "w").write("made by something else")
        server.complete_done_condition(self.task, self.journal, "it exists", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual(got["status"], "pending_verification")
        self.assertIsNone(got["constraints"][0].get("by"))
        self.assertNotEqual(got["constraints"][0]["status"], "met")
        # a later input that went can be named as what brought it about
        os.remove(path)
        self.act(step="s:2", c0="absent")
        open(path, "w").write("made by it")
        server.complete_done_condition(self.task, self.journal, "it exists", cond)
        got = self.task.data["completion_verification"]["constraints"][0]
        self.assertEqual((got["status"], got.get("by")), ("met", "s:2"))

    def test_the_input_that_brought_it_about_is_named(self):
        cond = self.native("absent", "matched")
        self.act(step="s:1")
        self.act(step="s:2")
        self.act(step="s:3", c0="matched", screen="unchanged")          # it held already: looking around changes nothing
        self.assertEqual(self.finish(cond), ("verified", "all_constraints_observed"))
        self.assertEqual(self.task.data["completion_verification"]["constraints"][0]["by"], "s:2")

    def test_the_conditions_are_read_and_journaled_with_every_input(self):
        import json
        self.addCleanup(setattr, server, "task_of", server.task_of)
        server.task_of = lambda: (self.task, self.journal)
        box = types.SimpleNamespace(gui=True, id="s", label="app", views={}, sight=None, capture=self.box.capture,
                                    geometry=self.box.geometry, operation_lock=threading.RLock())
        server.get = lambda a: box
        for name, fake in (("see", lambda b, **k: b.capture()),
                           ("read_parts", lambda b, why="look", until=None: {"items": [{"role": "label", "name": "Draft", "states": []}]})):
            self.addCleanup(setattr, server, name, getattr(server, name))
            setattr(server, name, fake)
        cond = self.configure([{"kind": "native", "sandbox_id": "s", "role": "label", "name": "Saved", "state": "visible"},
                               {"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}}])
        for i, draw in ((1, True), (2, False)):
            self.journal.begin(f"g:{i}", "appsandbox", "click", {}, "low", None, "k", sandbox="s")
            box.cu_step = {"id": f"g:{i}"}
            server.begin_step(box, "sandbox_click", {}, [150, 80])
            if draw:
                ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
            server.finish_step(box, [{"type": "text", "text": json.dumps({"performed": True, "action_receipt": {"input_dispatched": True}})}])
            self.journal.end(f"g:{i}", "yes", "unknown")
        rows = self.journal.steps()
        self.assertEqual([(r["conditions"], r["screen"]) for r in rows],
                         [({"done:0": "absent", "done:1": "unmatched"}, "changed"), ({"done:0": "absent", "done:1": "matched"}, "unchanged")])
        self.assertEqual(server.cu_verify.brought_by("roi_pixels", "done:1", rows)[0]["step"], "g:1")

    def test_each_condition_needs_an_input_in_its_own_sandbox(self):
        path, wanted = self.file_goal(sandbox_id="other")
        cond = self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}}, wanted])
        self.act()                                                       # only in "s"
        ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        open(path, "w").write("x")
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "no_task_input_recorded"))

    def test_a_file_written_before_the_first_input_is_not_its_work(self):
        path, wanted = self.file_goal()
        cond = self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}}, wanted])
        open(path, "w").write("a job that was running anyway")
        time.sleep(0.2)
        self.act()
        ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        server.complete_done_condition(self.task, self.journal, "saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual(got["status"], "pending_verification")
        self.assertEqual(got["constraints"][1]["after"], "written_before_any_input")

    def test_a_new_goal_never_reads_an_earlier_goals_pixels(self):
        # Codex P2 round 2 (PR #100): entry 0 was an roi of the previous goal; the new goal's entry 0 is a file
        self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}}])
        path = os.path.join(tempfile.mkdtemp(), "report.txt")
        open(path, "w").write("draft\n")
        cond = self.configure([{"kind": "file", "sandbox_id": "s", "path": path, "state": "changed"}])
        self.assertFalse([k for k in server.BEFORE_IMAGES if k[0] == self.task.session])   # the earlier goal's pixels are gone
        self.act()
        server.complete_done_condition(self.task, self.journal, "file untouched", cond)
        row = self.task.data["completion_verification"]["constraints"][0]
        self.assertEqual((row["before"], row["after"], row["status"]), ("unmatched", "unmatched", "not_observed"))
        # and an roi of the new goal still uses its own cached pixels
        cond = self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}},
                               {"kind": "file", "sandbox_id": "s", "path": path, "state": "changed"}])
        self.act()
        ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        open(path, "w").write("final\n")
        server.complete_done_condition(self.task, self.journal, "drew and saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual(got["status"], "verified", got)

    def test_a_resumed_sandbox_is_sampled_through_its_replacement(self):
        # Codex P2 on #101: after sandbox_open resumed a lost sandbox, done_condition sampled the old id (UNKNOWN_SANDBOX)
        boxes = {"sbx_old": self.box}
        def get(args):
            if args["sandbox_id"] not in boxes:
                raise server.ToolError("UNKNOWN_SANDBOX", "no sandbox " + args["sandbox_id"])
            return boxes[args["sandbox_id"]]
        server.get = get
        path = os.path.join(tempfile.mkdtemp(), "drawing.png")
        cond = self.configure([{"kind": "roi", "sandbox_id": "sbx_old", "region": {"x": 0, "y": 0, "width": 100, "height": 50}},
                               {"kind": "file", "sandbox_id": "sbx_old", "path": path, "state": "exists"}])
        # the sandbox is lost and resumed into a replacement showing the same screen, then the task's work is done there
        replacement = FakeBox()
        boxes.clear()
        boxes["sbx_new"] = replacement
        self.task.resumed("sbx_old", "sbx_new")
        self.act("sbx_new")
        ImageDraw.Draw(replacement.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        replacement.image.save(path)
        server.complete_done_condition(self.task, self.journal, "drew and saved it after the resume", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual(got["status"], "verified", got)
        self.assertEqual(got["constraints"][0]["predicate"]["sandbox_id"], "sbx_new")

    def test_an_input_in_another_sandbox_does_not_complete_this_ones_goal(self):
        # Codex round 31 on #101: a native condition in sandbox A became true by itself; a click in sandbox B was taken as
        # the task's input. Only inputs in a predicate's sandbox (through its resumed replacements) count, as for
        # native_completion.
        seen = iter(["unmatched", "matched", "matched"])
        orig = server.completion_sample
        server.completion_sample = lambda predicate, parts=None: {"status": next(seen), "sandbox": predicate["sandbox_id"]}
        self.addCleanup(setattr, server, "completion_sample", orig)
        cond = self.configure([{"kind": "native", "sandbox_id": "sbx_a", "role": "label", "name": "Saved", "state": "visible"}])
        self.act("sbx_b", "b:1")
        server.complete_done_condition(self.task, self.journal, "it says saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["reason"]), ("pending_verification", "no_task_input_recorded"))
        self.act("sbx_a", "a:1")
        server.complete_done_condition(self.task, self.journal, "it says saved", cond)
        got = self.task.data["completion_verification"]
        self.assertEqual((got["status"], got["last_dispatched_step"]), ("verified", "a:1"))

    def test_a_resumed_task_still_offers_its_procedure(self):
        # Codex round 16 on #101: verified through the replacement, but the procedure offer looked up the exited original
        # ("sandbox_gone"), so recovered tasks never taught Memory their procedure
        boxes = {"sbx_old": self.box}
        def get(args):
            if args["sandbox_id"] not in boxes:
                raise server.ToolError("UNKNOWN_SANDBOX", "no sandbox " + args["sandbox_id"])
            return boxes[args["sandbox_id"]]
        server.get = get
        path = os.path.join(tempfile.mkdtemp(), "drawing.png")
        cond = self.configure([{"kind": "roi", "sandbox_id": "sbx_old", "region": {"x": 0, "y": 0, "width": 100, "height": 50}},
                               {"kind": "file", "sandbox_id": "sbx_old", "path": path, "state": "exists"}])
        replacement = FakeBox()
        replacement.id = "sbx_new"
        boxes.clear()
        boxes["sbx_new"] = replacement
        self.task.resumed("sbx_old", "sbx_new")
        self.assertEqual(server.procedure_lineage(self.task), ["sbx_old", "sbx_new"])
        self.assertEqual(server.procedure_sandbox(self.task), "sbx_new")
        self.act("sbx_new")
        ImageDraw.Draw(replacement.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        replacement.image.save(path)
        server.complete_done_condition(self.task, self.journal, "drew and saved it after the resume", cond)
        self.assertEqual(self.task.data["completion_verification"]["status"], "verified")
        server.CALL.session = "ses_test"
        server.emit_procedure(self.task, self.journal)
        self.assertNotEqual(self.task.data["procedure_offer"].get("why"), "sandbox_gone", self.task.data["procedure_offer"])


    def test_no_procedure_is_offered_with_an_input_not_known_to_have_gone(self):
        # Codex round 43: a procedure verified with a reported-only input left out of it
        path = os.path.join(tempfile.mkdtemp(), "drawing.png")
        cond = self.configure([{"kind": "roi", "sandbox_id": "s", "region": {"x": 0, "y": 0, "width": 100, "height": 50}},
                               {"kind": "file", "sandbox_id": "s", "path": path, "state": "exists"}])
        self.box.id = "s"
        self.journal.begin("s:0", "appsandbox", "click", {}, "sensitive", "send", "k0", sandbox="s")
        self.journal.end("s:0", "unknown", "unknown", "TIMEOUT")
        self.journal.confirm_delivered("s:0", {"detail": "it shows", "view_id": "v1"})
        self.act()
        ImageDraw.Draw(self.box.image).rectangle((5, 5, 60, 40), fill=(0, 0, 0))
        self.box.image.save(path)
        server.complete_done_condition(self.task, self.journal, "drew and saved it", cond)
        server.CALL.session = "ses_test"
        server.emit_procedure(self.task, self.journal)
        self.assertEqual(self.task.data["procedure_offer"].get("why"), "an_input_not_known_to_have_gone", self.task.data["procedure_offer"])


if __name__ == "__main__":
    unittest.main()
