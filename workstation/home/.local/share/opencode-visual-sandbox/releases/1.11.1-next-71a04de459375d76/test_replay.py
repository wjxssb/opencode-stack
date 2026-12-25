"""Replay's retention and sharing on a real screen journal (no screen): plain spans expire and go first over budget,
spans with evidence stay; a second shared by two steps is stored once and stays while either keeps it; clip_view
tells what was kept without bytes; dense_span asks the seconds around the measured events."""
import importlib.util, os, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import replay

BAR = os.environ.get("OPENCODE_AGENT_CONTROL_BAR") or os.path.expanduser("~/.local/bin/opencode-agent-control-bar")
SJ = Path(os.path.realpath(BAR)).parent / "screen_journal.py"


def journal():
    spec = importlib.util.spec_from_file_location("screen_journal_t", SJ)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Journal(tempfile.mkdtemp())


def clip(j, step, segs, kept, t, events=()):
    refs = [dict(j.put_bytes(b, "ts"), k=k) for k, b in segs]
    for r in refs:
        r.pop("path")
        j.db.execute("UPDATE frame SET t = ? WHERE sha = ?", (t, r["sha256"]))   # stored when its clip was
    return j.event("clip", "visual-sandbox", t=t, owner="sbx_t", step=step, keyframe=kept == "evidence",
                   segments=refs, kept=kept, recording_id="rec-x", dynamics={"events": list(events)})


@unittest.skipUnless(SJ.is_file(), "needs the agent-screens release's screen journal")
class Retention(unittest.TestCase):
    def test_plain_expires_evidence_stays_and_shared_seconds_survive(self):
        j = journal()
        old = time.time() - 5 * 86400
        clip(j, "sbx_t:1", [(1, b"A" * 1000), (2, b"B" * 1000)], "plain", old)
        clip(j, "sbx_t:2", [(2, b"B" * 1000), (3, b"C" * 1000)], "evidence", old)
        self.assertEqual(j.db.execute("SELECT count(*) FROM frame WHERE ext='ts'").fetchone()[0], 3)   # B once
        replay.trim(j, plain_days=3)
        self.assertEqual([e["step"] for e in j.events(kinds=["clip"])], ["sbx_t:2"])
        left = {r[0] for r in j.db.execute("SELECT bytes FROM frame WHERE ext='ts'")}
        self.assertEqual(j.db.execute("SELECT count(*) FROM frame WHERE ext='ts'").fetchone()[0], 2)  # A went, B stays

    def test_over_budget_the_oldest_plain_go_first(self):
        j = journal()
        now = time.time()
        clip(j, "sbx_t:1", [(1, os.urandom(4000))], "plain", now - 300)
        clip(j, "sbx_t:2", [(2, os.urandom(4000))], "plain", now - 200)
        clip(j, "sbx_t:3", [(3, os.urandom(4000))], "evidence", now - 400)
        replay.trim(j, budget=9000)
        steps = sorted(e["step"] for e in j.events(kinds=["clip"]))
        self.assertEqual(steps, ["sbx_t:2", "sbx_t:3"])


class Views(unittest.TestCase):
    def test_dense_span_is_the_events_with_a_second_either_side(self):
        c = {"input_at": 105.0, "from": 100.0, "to": 112.0,
             "dynamics": {"events": [{"from_s": 0.5, "to_s": 0.7}, {"from_s": 0.2, "to_s": 1.0}]}}
        self.assertEqual(replay.dense_span(c), (4.2, 7.0))
        self.assertIsNone(replay.dense_span(dict(c, dynamics={"events": []})))

    def test_merge_segments_keeps_each_second_once(self):
        a = {"recording_id": "r", "segments": [{"k": 1, "sha256": "a"}, {"k": 2, "sha256": "b"}]}
        b = {"recording_id": "r", "segments": [{"k": 2, "sha256": "b"}, {"k": 3, "sha256": "c"}]}
        self.assertEqual(sorted(s["k"] for s in replay.merge_segments([a, b])["r"]), [1, 2, 3])

    def test_a_closed_segment_supersedes_an_earlier_partial_copy(self):
        partial = {"recording_id": "r", "segments": [{"k": 2, "sha256": "partial", "partial": True}]}
        closed = {"recording_id": "r", "segments": [{"k": 2, "sha256": "closed"}, {"k": 3, "sha256": "next"}]}
        for clips in ([partial, closed], [closed, partial]):
            self.assertEqual(list(replay.contiguous_segments(clips)), [("r", closed["segments"])])



class RecordingBoundaries(unittest.TestCase):
    def test_unmeasured_clock_has_geometry_but_no_capture_time(self):
        import coordinate_mapping as cm
        from types import SimpleNamespace
        roll = SimpleNamespace(geometry=lambda: cm.screen_stamp("a", [8, 8], [0, 0, 8, 8], [8, 8]))
        stamp = replay.clip_geometry(roll, 1234)
        self.assertIsNone(stamp["clock"]["captured_at"])
        self.assertEqual(stamp["clock"]["basis"], "unknown")

    def test_recovery_prefers_calibration_of_this_recording_only(self):
        import json, tempfile
        import coordinate_mapping as cm
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            pending = dict(dir=folder, recording_id="rec", epoch0=1001., size=(8,8))
            st = cm.screen_stamp("a", [8, 8], [0, 0, 8, 8], [8, 8], epoch0=1000.25, pts0=1.4)
            stamp = Path(folder)/"geometry.json"
            stamp.write_text(json.dumps(dict(st, recording_id="rec")))
            roll = replay.Folder(pending)
            self.assertEqual((roll.epoch0, roll.pts0), (1000.25, 1.4))
            stamp.write_text(json.dumps(dict(st, recording_id="other")))
            self.assertIsNone(replay.clip_geometry(replay.Folder(pending), 1000.25))

    def test_assemble_refuses_to_join_partial_or_missing_seconds(self):
        for segments in [[{"k":0},{"k":2}], [{"k":0,"partial":True},{"k":1}], [{"k":1},{"k":1}]]:
            with self.assertRaises(ValueError):
                replay.assemble(None, segments, "unreachable")

    def test_anchor_measured_while_waiting_replaces_the_rough_clock(self):
        import tempfile
        from unittest.mock import Mock, patch
        from pathlib import Path
        import coordinate_mapping as cm
        with tempfile.TemporaryDirectory() as folder:
            roll = replay.Folder(dict(dir=folder, recording_id="rec", epoch0=1001., size=(8,8)))
            roll.anchored = False
            roll.alive = lambda: not roll.anchored
            def ready(_):
                roll.anchored, roll.epoch0, roll.pts0 = True, 1000.25, 1.4
                def stamp():
                    return cm.screen_stamp("a",[8,8],[0,0,8,8],[8,8],epoch0=roll.epoch0, pts0=roll.pts0)
                roll.geometry = stamp
                for k in range(8):
                    Path(roll.segment(k)).write_bytes(b"test")
            j = Mock()
            j.put_bytes.return_value = {"bytes":4, "sha256":"test"}
            with patch.object(replay.time, "sleep", side_effect=ready), patch.object(replay, "probe_pts", return_value=[1.4,1.6]), patch.object(replay,"small_frames",return_value=[]), patch.object(replay,"settle"):
                c = replay.seal(j,roll,step="s",owner="u",session="session",card="c",t_input=1001.2,t_done=1001.5,size=roll.size)
            self.assertEqual(c["from"],1000.25)
            self.assertEqual(c["geometry"]["clock"]["captured_at"],1000.25)


if __name__ == "__main__":
    unittest.main()

class RecordingAttribution(unittest.TestCase):
    def test_no_precise_time_without_calibration_or_for_negative_input(self):
        clip={"from":1000.4,"input_at":1000.1,"tool":"click","dynamics":{"events":[{"region":[1,1,2,2],"from_s":0,"to_s":0.1}]}}
        for basis in (None,"estimated","recorder"):
            q = replay.question_for(dict(clip,clock_basis=basis), ["change"])
            self.assertNotIn("-0.3", q)
            self.assertIn("before", q)
        clip["input_at"] = 1000.6
        self.assertIn("uncertain", replay.question_for(clip, ["change"]))
        self.assertIn("at 0.2 s", replay.question_for(dict(clip,clock_basis="recorder"), ["change"]))

    def test_legacy_view_does_not_borrow_an_unverified_frame_time(self):
        stamp = {"clock":{"captured_at":1000.4,"epoch0":1000,"pts0":0,"basis":"recorder"}}
        ev = {"crop":{"geometry":stamp,"sha256":"crop"},"at":1000.4}
        c = {"geometry":stamp,"dynamics":{"events":[ev]}}
        out = replay.clip_view(c)
        self.assertIsNone(out["geometry"]["clock"]["captured_at"])
        self.assertIsNone(out["short_lived"][0]["crop_geometry"]["clock"]["epoch0"])
        self.assertIsNone(out["short_lived"][0]["at"])
        self.assertEqual(stamp["clock"]["captured_at"],1000.4)
