"""Replay History close-out (2026-12-10, D-2): search by Core step / span / app / region / anomaly / task checkpoint;
spans sealed after a crash from the recorder's folder or told lost; a hold protects segments while a span is read; an
unclosed last segment is kept marked partial. Real screen journal and real MPEG-TS segments (ffmpeg), no screen."""
import importlib.util, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import history_search as hs
import replay

BAR = os.environ.get("OPENCODE_AGENT_CONTROL_BAR") or os.path.expanduser("~/.local/bin/opencode-agent-control-bar")
SJ = Path(os.path.realpath(BAR)).parent / "screen_journal.py"


def journal():
    spec = importlib.util.spec_from_file_location("screen_journal_h", SJ)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Journal(tempfile.mkdtemp())


class FakeImage:
    def __init__(self, rows):
        self.info = {"window_context": rows}


CALL = {"stepID": "step_" + "a" * 24, "toolCallID": "call_1", "messageID": "msg_1", "spanID": "b" * 16,
        "traceID": "c" * 32, "tool": "visual-sandbox_sandbox_click"}


class Search(unittest.TestCase):
    def test_call_context_keeps_only_short_known_strings(self):
        meta = {"ai.opencode/context": dict(CALL, secret={"x": 1}, agent="build", stepID="s" * 500)}
        got = hs.call_context(meta)
        self.assertNotIn("secret", got)
        self.assertNotIn("stepID", got)
        self.assertEqual(got["toolCallID"], "call_1")
        self.assertIsNone(hs.call_context({}))

    def test_app_under_the_point_is_the_topmost_mapped_window(self):
        rows = [(1, 10, "s", ("xterm", "XTerm"), 0, 0, 800, 600, 2),
                (2, 11, "s", ("gedit", "Gedit"), 100, 100, 300, 200, 2),
                (3, 12, "s", ("hidden", "Hidden"), 0, 0, 800, 600, 0)]
        self.assertEqual(hs.apps_of(FakeImage(rows), (150, 150)), ("Gedit", ["XTerm", "Gedit"]))
        self.assertEqual(hs.apps_of(FakeImage(rows), (50, 50))[0], "XTerm")
        self.assertEqual(hs.apps_of(None), (None, []))

    def test_matches(self):
        step = {"kind": "step", "call": CALL, "app": "Gedit", "apps": ["XTerm", "Gedit"],
                "traceparent": "00-" + "c" * 32 + "-" + "b" * 16 + "-01",
                "changed": {"boxes": [[100, 100, 50, 20]], "share": 0.01}, "error": None}
        self.assertTrue(hs.matches(step, {"core_step": "call_1"}))
        self.assertTrue(hs.matches(step, {"core_step": CALL["stepID"]}))
        self.assertFalse(hs.matches(step, {"core_step": "call_2"}))
        self.assertTrue(hs.matches(step, {"span": "b" * 16}))
        self.assertTrue(hs.matches(step, {"span": step["traceparent"]}))
        self.assertTrue(hs.matches(step, {"app": "gedit"}))
        self.assertFalse(hs.matches(step, {"app": "firefox"}))
        self.assertTrue(hs.matches(step, {"region": {"x": 140, "y": 110, "width": 30, "height": 30}}))
        self.assertFalse(hs.matches(step, {"region": {"x": 400, "y": 400, "width": 30, "height": 30}}))
        self.assertFalse(hs.matches(step, {"anomaly": True}))
        bad = dict(step, error={"code": "TARGET_MOVED"})
        self.assertTrue(hs.matches(bad, {"anomaly": True}))
        self.assertTrue(hs.matches(bad, {"anomaly": "target_moved"}))
        clip = {"kind": "clip", "dynamics": {"events": [{"region": [10, 10, 40, 40]}], "blinking": []}}
        self.assertTrue(hs.matches(clip, {"anomaly": "short_lived", "region": {"x": 0, "y": 0, "width": 20, "height": 20}}))

    def test_checkpoint_window(self):
        rows = [{"t": 10.0, "what": "opened editor"}, {"t": 20.0, "what": "applied fix", "step": "s1"}, {"t": 30.0, "what": "rerun"}]
        self.assertEqual(hs.checkpoint_window(rows, -1)[1:], (30.0, None))
        self.assertEqual(hs.checkpoint_window(rows, "fix")[1:], (20.0, 30.0))
        self.assertEqual(hs.checkpoint_window(rows, "s1")[1:], (20.0, 30.0))
        self.assertIsNone(hs.checkpoint_window(rows, "nothing"))
        self.assertIsNone(hs.checkpoint_window([], 0))


def segments(folder, seconds=12):
    """Real one-second MPEG-TS segments like watch.Roll's (testsrc), named seg-000000.ts..."""
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=10:duration={seconds}",
                    "-c:v", "libx264", "-g", "10", "-f", "segment", "-segment_time", "1", "-segment_format", "mpegts",
                    "-reset_timestamps", "0", os.path.join(folder, "seg-%06d.ts")], check=True, stdin=subprocess.DEVNULL)


class Roll:
    SEGMENT = 1

    def __init__(self, folder, epoch0):
        self.dir, self.epoch0, self.pts0, self.began, self.stopped = folder, epoch0, None, 0.0, False
        self.recording_id, self.fps, self.size, self.encoding, self.capability = "rec-t", 10, (320, 240), "H.264", None

    def segment(self, k):
        return os.path.join(self.dir, f"seg-{k:06d}.ts")

    def alive(self):
        return False


@unittest.skipUnless(SJ.is_file() and shutil.which("ffmpeg"), "needs the screen journal and ffmpeg")
class Sealing(unittest.TestCase):
    def setUp(self):
        self.j = journal()
        self.root = tempfile.mkdtemp()
        self.folder = os.path.join(self.root, "roll-x")
        os.makedirs(self.folder)
        segments(self.folder)
        self.epoch0 = time.time() - 100
        self.roll = Roll(self.folder, self.epoch0)
        self.roll.control_epoch = 0
        Path(self.root, "control.json").write_text('{"mode":"agent","epoch":0}')

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def pend(self, step, roll=None):
        roll = roll or self.roll
        return replay.pending(self.j, roll, step=step, owner="sbx_t", session=None, card="t",
                              t_input=self.epoch0 + 1.2, t_done=self.epoch0 + 1.4, call=CALL, app="Gedit", apps=["Gedit"],
                              tool="sandbox_click")

    def test_a_crashed_seal_is_sealed_at_the_next_start_from_the_folder(self):
        self.pend("sbx_t:1")
        got = replay.recover(self.j, owner="sbx_t", root=self.root)
        self.assertEqual(got, {"sealed": 1, "lost": 0})
        clip = self.j.events(owner="sbx_t", step="sbx_t:1", kinds=["clip"])[0]
        self.assertTrue(clip["recovered"])
        self.assertEqual(clip["call"]["toolCallID"], "call_1")
        self.assertEqual(clip["app"], "Gedit")
        self.assertTrue(clip["segments"])
        self.assertEqual(self.j.events(kinds=["clip_pending", "clip_hold"]), [])
        self.assertTrue(hs.matches(clip, {"core_step": "call_1", "app": "gedit"}))
        # sealed once: a second pass finds nothing pending
        self.assertEqual(replay.recover(self.j, owner="sbx_t", root=self.root), {"sealed": 0, "lost": 0})

    def test_recovery_rechecks_the_gateway_after_a_local_pending_step(self):
        from unittest.mock import Mock, patch
        import livelink
        for index, (status, current, expected) in enumerate([
                ("absent", (404, {}), 1), ("absent", (200, {"state": "paused", "run": "new.2"}), 0),
                ("absent", (503, {}), 0), (None, (404, {}), 0)]):
            step = f"sbx_t:resume{index}"
            replay.pending(self.j, self.roll, step=step, owner="sbx_t", session=None, card="t",
                           t_input=self.epoch0 + 1.2, t_done=self.epoch0 + 1.4, live_status=status,
                           live_session="session/with spaces")
            call = Mock(return_value=current)
            with patch.object(livelink, "transport", return_value=call):
                result = replay.recover(self.j, owner="sbx_t", root=self.root)
            self.assertEqual(result, {"sealed": expected, "lost": 1 - expected})
            if status is not None:
                self.assertIn("session_id=session%2Fwith+spaces", call.call_args.args[1])
            self.assertFalse(self.j.events(owner="sbx_t", step=step, kinds=["clip_hold", "clip_pending"]))

    def test_a_span_whose_folder_is_gone_is_told_lost(self):
        self.pend("sbx_t:2")
        shutil.rmtree(self.folder)
        self.assertEqual(replay.recover(self.j, owner="sbx_t", root=self.root), {"sealed": 0, "lost": 1})
        lost = self.j.events(owner="sbx_t", step="sbx_t:2", kinds=["clip_lost"])[0]
        self.assertIn("folder was gone", lost["reason"])
        self.assertEqual(lost["call"]["stepID"], CALL["stepID"])

    def test_a_folder_outside_the_swept_root_is_never_read(self):
        other = tempfile.mkdtemp()
        try:
            self.pend("sbx_t:3")
            self.assertEqual(replay.recover(self.j, owner="sbx_t", root=other), {"sealed": 0, "lost": 1})
        finally:
            shutil.rmtree(other)

    def test_an_unclosed_last_segment_is_kept_marked_partial(self):
        # the span ends in the last second the recorder wrote: no next segment closes it
        last = max(int(p[4:10]) for p in os.listdir(self.folder))
        clip = replay.seal(self.j, self.roll, step="sbx_t:4", owner="sbx_t", session=None, card="t",
                           t_input=self.epoch0 + last - 0.5, t_done=self.epoch0 + last - 0.4, size=(320, 240))
        self.assertTrue(clip["segments"][-1].get("partial"))
        self.assertIn("partial_end", clip)
        self.assertIn("partial_end", replay.clip_view(clip))
        # a span whose next segment exists is whole
        whole = replay.seal(self.j, self.roll, step="sbx_t:5", owner="sbx_t", session=None, card="t",
                            t_input=self.epoch0 + 0.2, t_done=self.epoch0 + 0.3, size=(320, 240))
        self.assertNotIn("partial_end", whole)

    def test_a_hold_keeps_segments_from_a_trim_while_a_span_is_read(self):
        self.j.event("clip_hold", "visual-sandbox", t=time.time(), owner="sbx_t", step="sbx_t:6",
                     segments=[{"sha256": "d" * 64}])
        ref = self.j.put_bytes(b"x" * 500, "ts")
        self.j.event("clip_hold", "visual-sandbox", t=time.time(), owner="sbx_t", step="sbx_t:7",
                     segments=[{"sha256": ref["sha256"]}])
        self.j.db.execute("UPDATE frame SET t = ? WHERE sha = ?", (time.time() - 3600, ref["sha256"]))
        replay.trim(self.j, budget=0)
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM frame WHERE sha = ?", (ref["sha256"],)).fetchone()[0], 1)
        replay.settle(self.j, "sbx_t:7")
        replay.trim(self.j, budget=0)
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM frame WHERE sha = ?", (ref["sha256"],)).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
