"""Real kernel event checks and fault injection at the ordinary bounded drag entry point."""
import contextlib
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import document_effect as effects
import server


from test_input_backend import recorded_pointer


class DocumentTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.area = self.root / "workspace"
        self.area.mkdir(mode=0o700)
        self.doc = self.area / "private-document"
        self.doc.write_text("secret original")
        self.docs = effects.Documents.open(self.area, ["gui", self.doc.name])
        self.assertIsNotNone(self.docs)
        self.addCleanup(self.docs.close)

    def begin(self):
        obs = effects.Observation(self.docs)
        self.addCleanup(obs.close)
        obs.before_release()
        return obs

    def test_regular_write_has_close_event_anonymous_interval_no_contents(self):
        obs = self.begin()
        with patch("builtins.open", side_effect=AssertionError):
            fd = os.open(self.doc, os.O_WRONLY | os.O_TRUNC)
            os.write(fd, b"secret replacement"); os.close(fd)
            receipt = obs.receipt()
        self.assertEqual(receipt["status"], "WRITE_OBSERVED")
        self.assertEqual(receipt["event"], "close_write")
        a, b = receipt["observed_between_ms"]
        self.assertLessEqual(receipt["release_started_ms"], a)
        self.assertLessEqual(a, b)
        self.assertFalse(receipt["content_verified"])
        for value in (str(self.area), self.doc.name, "secret"):
            self.assertNotIn(value, json.dumps(receipt))

    def test_atomic_replace_needs_new_regular_inode_and_named_move(self):
        obs = self.begin()
        new = self.area / "unlisted-temp"
        new.write_text("new")
        os.replace(new, self.doc)
        r = obs.receipt()
        self.assertEqual((r["status"], r["event"]), ("REPLACEMENT_OBSERVED", "moved_to"))

    def test_close_without_modification_and_unrelated_file_do_not_prove_save(self):
        obs = self.begin()
        os.close(os.open(self.doc, os.O_WRONLY))
        os.chmod(self.doc, 0o600)
        (self.area / "unlisted.tmp").write_text("other")
        self.assertEqual(obs.receipt()["status"], "UNKNOWN")

    def test_pre_release_write_does_not_get_credit(self):
        obs = effects.Observation(self.docs)
        self.addCleanup(obs.close)
        self.doc.write_text("before release")
        obs.before_release()
        self.assertEqual(obs.receipt()["status"], "UNKNOWN")

    def test_delayed_change_surfaces_without_more_input(self):
        obs = self.begin()
        obs.await_late(); time.sleep(.08)
        self.doc.write_text("after release")
        self.assertTrue(obs.done.wait(1))
        self.assertEqual(obs.receipt()["status"], "WRITE_OBSERVED")

    def test_bounded_late_observer_closes_and_ignores_future_writes(self):
        with patch.object(effects, "OBSERVE_SECONDS", .05):
            obs = self.begin()
            obs.await_late()
            self.assertTrue(obs.done.wait(1))
            self.doc.write_text("too late")
            self.assertFalse(obs.receipt()["window_open"])
            self.assertEqual(obs.receipt()["status"], "UNKNOWN")

    def test_unrelated_input_closes_window_before_other_action(self):
        obs = self.begin()
        box = SimpleNamespace(gui=False, document_drag={"observation": obs})
        server.begin_step(box, "sandbox_key", {})
        self.doc.write_text("from another input")
        self.assertEqual(obs.receipt()["status"], "UNKNOWN")

    def test_scope_excludes_shared_directories_links_profiles_and_unlisted_files(self):
        outside = self.root / "outside"; outside.write_text("inaccessible from the lease")
        linked = self.area / "link"; linked.symlink_to(outside)
        self.assertIsNone(effects.Documents.open(self.area, ["gui", linked.name, str(outside)]))
        linked.unlink(); os.link(outside, linked)
        self.assertIsNone(effects.Documents.open(self.area, ["gui", linked.name]))
        with patch.dict(os.environ, {"HOME": str(self.area)}):
            self.assertIsNone(effects.Documents.open(self.area, ["gui", self.doc.name]))
        self.area.chmod(0o755)
        self.assertIsNone(effects.Documents.open(self.area, ["gui", self.doc.name]))

    def test_symlink_or_hardlink_replacement_is_unknown(self):
        outside = self.root / "external"; outside.write_text("outside")
        for kind in ("symlink", "hardlink"):
            with self.subTest(kind=kind):
                obs = self.begin()
                new = self.area / "temp"
                if kind == "symlink":
                    new.symlink_to(outside)
                else:
                    os.link(outside, new)
                os.replace(new, self.doc)
                self.assertEqual(obs.receipt()["status"], "UNKNOWN")
                obs.close()
                self.doc.unlink(); self.doc.write_text("reset")

    def test_directory_rebinding_or_permission_change_invalidates_observation(self):
        for mode in ("relocation", "shared"):
            with self.subTest(mode=mode):
                obs = self.begin()
                if mode == "relocation":
                    self.area.rename(self.root/"renamed")
                    self.area.mkdir(mode=0o700)
                else:
                    self.area.chmod(0o755)
                self.doc.write_text("no longer private")
                self.assertEqual(obs.receipt()["status"], "UNKNOWN")
                if mode == "relocation":
                    self.doc.unlink(); self.area.rmdir()
                    (self.root/"renamed").rename(self.area)

    def test_event_overflow_and_transfer_are_unknown(self):
        obs = self.begin()
        with patch.object(obs, "events", side_effect=OSError("queue lost")):
            self.doc.write_text("ambiguous")
            self.assertEqual(obs.receipt()["status"], "UNKNOWN")
        held = effects.Observation(self.docs, control_valid=lambda: False)
        self.addCleanup(held.close)
        held.before_release(); self.doc.write_text("changed during takeover")
        self.assertEqual(held.receipt()["status"], "UNKNOWN")
        self.assertFalse(held.receipt()["window_open"])


@recorded_pointer(server)
class DragFailures(unittest.TestCase):
    def setUp(self):
        self.box = SimpleNamespace(gui=True, id="local", env={}, views={}, step={"id":"test:1"})
        self.args = {"view_id":"seen", "x":4, "y":8, "to_x":20, "to_y":29, "duration_ms":100,
                     "expect_document_write":True}
        st = self.enterContext(contextlib.ExitStack())
        def local(name, **kw): return st.enter_context(patch.object(server, name, **kw))
        local("get", return_value=self.box)
        local("point", side_effect=lambda box, a: (a["x"], a["y"]))
        local("require_agent"); local("validated", return_value={})
        local("begin_step", return_value=self.box.step); local("note_activity"); local("point_at")
        local("pointer_surface", return_value=(None,False))
        self.gesture = local("run")
        self.look = local("observation", side_effect=lambda box, args, note: [{"type":"text","text":json.dumps(note)}])

    def test_lost_release_reply_unknown_and_not_dispatched_again(self):
        def run(args, **kw):
            if args[1] == "mouseup":
                raise server.ToolError("COMMAND_FAILED", "lost reply")
        self.gesture.side_effect = run
        with self.assertRaises(server.ToolError) as failed: server.t_drag(self.args)
        self.assertEqual(failed.exception.code, "RELEASE_UNCONFIRMED")
        self.assertEqual(failed.exception.receipt["document_effect"]["status"], "UNKNOWN")
        num_sent = self.gesture.call_count
        repeat = json.loads(server.t_drag(self.args)[0]["text"])
        self.assertEqual(repeat["status"], "DOCUMENT_ACTION_ALREADY_SENT")
        self.assertEqual(self.gesture.call_count, num_sent)

    def test_broken_effect_sensor_cannot_leave_the_button_down(self):
        with patch.object(effects.Observation, "before_release", side_effect=OSError):
            with self.assertRaises(server.ToolError): server.t_drag(self.args)
        buttons = [c.args[0][1] for c in self.gesture.call_args_list if c.args[0][1] in ("mousedown","mouseup")]
        self.assertEqual(buttons, ["mousedown","mouseup"])

    def test_successful_release_and_failed_picture_have_separate_receipt(self):
        self.look.side_effect = OSError("missing pixels")
        with self.assertRaises(server.ToolError) as failed: server.t_drag(self.args)
        self.assertEqual(failed.exception.receipt["phase"], "POST_INPUT")
        self.assertIs(failed.exception.receipt["input_dispatched"], True)
        self.assertEqual(failed.exception.receipt["document_effect"]["status"], "UNKNOWN")

    def test_unavailable_watch_is_unknown_and_guard_has_a_finite_lifetime(self):
        initial = json.loads(server.t_drag(self.args)[0]["text"])
        self.assertEqual(initial["document_effect"]["status"], "UNKNOWN")
        self.box.document_drag["at"] -= effects.REPEAT_SECONDS+1
        self.assertIsNone(server.recent_document_drag(self.box))
