"""Debugging a dynamic app with the instant channel (bench jail, real Chromium, real pixels): run, find, review the
history, fix the code, run again, compare. The app is a small page of our own (index.html + anim.js in a folder) with
two genuine bugs of the kinds people hit:
- a loop discontinuity: a marker crosses a track and starts over (the loop should go back and forth), so once a
  loop it jumps from the right end to the left end;
- a UI flicker: a status badge is cleared on a timer but redrawn only on the next tick's condition, so it vanishes
  for a few frames about twice a second.
Nothing is told to the detector about either: Live runs, the agent sets its attention ("the loading animation"), and
the gateway's measured tracker reports what happens with time, place and the frames before and after. The test
then does what the agent would do with those reports (reads the kept frames, edits anim.js, reloads), runs the same
measurement again and compares. The fix here is written by the test (the agent's edit is not what is being tested;
the evidence it acts on, and the before/after comparison, are). Results into LIVE_RECORD/debug-loop.json.

Needs numpy/cv2 for the tracker: PYTHONPATH with them (the jail's python has none)."""
import json, os, re, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
import test_replay_host as base
import test_live_host as live

INDEX = """<!doctype html><title>loader</title><body style='margin:0;background:#f4f6f9;font:22px sans-serif'>
<h2 style='position:absolute;left:60px;top:30px;color:#334'>Syncing library</h2>
<canvas id=c width=1000 height=420 style='position:absolute;left:60px;top:120px'></canvas>
<script src='anim.js'></script>"""

BUGGY = """// The loading animation: a marker runs along the track; the badge says the sync is live.
const c = document.getElementById('c'), g = c.getContext('2d');
const N = 150;                                   // frames per pass
let f = 0;
function markerX(f) { return 40 + (f % N) * 6; }         // one way, then starts over
function badgeVisible(f) { return f % 26 > 7; }         // cleared on a timer, redrawn only when the timer is past 7
function frame() {
  g.clearRect(0, 0, c.width, c.height);
  g.fillStyle = '#dfe4ec'; g.fillRect(20, 200, 960, 16);
  g.fillStyle = '#2f6fed'; g.beginPath(); g.arc(markerX(f), 208, 26, 0, 7); g.fill();
  if (badgeVisible(f)) { g.fillStyle = '#18a058'; g.fillRect(820, 40, 150, 56); }
  f++; requestAnimationFrame(frame);
}
frame();
"""

FIXED = BUGGY.replace(
    "function markerX(f) { return 40 + (f % N) * 6; }         // one way, then starts over",
    "function markerX(f) { const k = f % (2 * N); return 40 + (k < N ? k : 2 * N - k) * 6; }   // there and back").replace(
    "function badgeVisible(f) { return f % 26 > 7; }         // cleared on a timer, redrawn only when the timer is past 7",
    "function badgeVisible(f) { return true; }              // the badge stays while the sync is live")


class DebugLoop(live.LiveHost):
    locals().update({n: None for n in dir(live.LiveHost) if n.startswith("test_")})

    def setUp(self):
        self.deps, why = live.tracker_deps()
        if why:
            self.fail(why)
        self.app_dir = Path(tempfile.mkdtemp(prefix="anim-app-"))
        (self.app_dir / "index.html").write_text(INDEX)
        (self.app_dir / "anim.js").write_text(BUGGY)
        self._page = base.PAGE
        base.PAGE = (self.app_dir / "index.html").as_uri()
        try:
            super().setUp()
        finally:
            base.PAGE = self._page
        self.env = {**os.environ, "DISPLAY": f":{self.box.display}"}

    def objects(self, since):
        s = self.gw.app.live.sessions[self.SESSION]
        return [e for e in s.events if e["kind"] == "object" and e.get("captured_at", 0) >= since]

    def window(self, seconds):
        t0 = time.time()
        time.sleep(seconds)
        evs = self.objects(t0)
        count = lambda k: len([e for e in evs if e.get("type") == k])
        jumps = [e for e in evs if e.get("type") == "jump"]
        flick = [e for e in evs if e.get("type") == "flicker"]
        return {"seconds": seconds, "jumps": count("jump"), "flickers": count("flicker"),
                "appeared": count("appeared"), "lost": count("lost"), "speed_changes": count("speed_change"),
                "jump_examples": [{k: e.get(k) for k in ("captured_at", "frm", "to", "distance_px", "frame", "frame_before")}
                                  for e in jumps[:3]],
                "flicker_examples": [{k: e.get(k) for k in ("captured_at", "at", "appearances")} for e in flick[:3]],
                "events": evs}

    def test_find_review_fix_rerun_compare(self):
        m, box, gw = self.m, self.box, self.gw
        box.owner = self.SESSION
        m.CALL.session = self.SESSION
        m.live_link(box)
        gw.person("POST", f"/api/live/start?session_id={self.SESSION}", {"mode": "observe"})
        hb = threading.Event()
        self.addCleanup(hb.set)

        def heartbeat():
            while not hb.is_set():
                try:
                    gw.person("POST", f"/api/live/heartbeat?session_id={self.SESSION}")
                except Exception:
                    pass
                hb.wait(3)
        threading.Thread(target=heartbeat, daemon=True).start()
        m.t_live({"action": "attend", "goal": "the loading animation: anything that jumps, flickers or stalls",
                  "kinds": ["object", "transient", "change"]})
        src_id = f"desktop-{box.id}"
        deadline = time.time() + 15
        while time.time() < deadline:
            s = gw.app.live.sessions[self.SESSION]
            w = s.sources.get(src_id) and s.sources[src_id].watcher
            if w is not None and w.tracker is not None and w.tracker.primed:
                break
            time.sleep(0.2)
        w = gw.app.live.sessions[self.SESSION].sources[src_id].watcher
        self.assertIsNotNone(w.tracker, f"the tracker runs (numpy/cv2 on PYTHONPATH?) {getattr(w, 'track_error', None)}")
        time.sleep(1.5)

        # 1. run and find
        t_frames, n_frames = time.time(), w.tracked + w.track_skipped
        before = self.window(8)
        told = json.loads(m.t_live({"action": "events"})[0]["text"])
        told_objects = [e for e in told["events"] if e["kind"] == "object"]

        # 2. review the history: the frames on either side of the first jump, as kept by the gateway
        review = None
        if before["jump_examples"]:
            j = before["jump_examples"][0]
            imgs = []
            for seq in (j["frame_before"], j["frame"]):
                out = m.t_live({"action": "frame", "seq": seq})
                meta = json.loads(out[0]["text"])
                imgs.append({"seq": seq, "evidence": meta.get("evidence"), "image": out[1]["type"] if len(out) > 1 else None})
            review = {"jump": j, "frames": imgs}

        # 3. fix the code and reload; 4. run again with the same measurement
        (self.app_dir / "anim.js").write_text(FIXED)
        subprocess.run(["xdotool", "key", "ctrl+r"], env=self.env, timeout=5)
        time.sleep(2.5)
        after = self.window(8)

        frames_seen = w.tracked
        rec = {"preview_fps": round((w.tracked + w.track_skipped - n_frames) / (time.time() - t_frames), 1),
               "tracked_frames": frames_seen, "track_skipped": w.track_skipped,
               "track_ms_p50": sorted(w.track_ms)[len(w.track_ms) // 2] if w.track_ms else None,
               "track_errors": getattr(w, "track_errors", 0), "track_error": getattr(w, "track_error", None),
               "before": {k: v for k, v in before.items() if k != "events"},
               "after": {k: v for k, v in after.items() if k != "events"},
               "agent_told": len(told_objects), "review": review,
               "before_events": [{k: e.get(k) for k in ("type", "captured_at", "at", "frm", "to", "track")} for e in before["events"]],
               "after_events": [{k: e.get(k) for k in ("type", "captured_at", "at", "frm", "to", "track")} for e in after["events"]]}
        if os.environ.get("LIVE_RECORD"):
            Path(os.environ["LIVE_RECORD"], "debug-loop.json").write_text(json.dumps(rec, indent=1))
        print("debug-loop", json.dumps({k: rec[k] for k in ("before", "after", "agent_told", "tracked_frames", "track_ms_p50")}),
              file=sys.stderr)
        # the bugs were found, with place, from pixels alone; the agent was told; the history shows them
        self.assertGreaterEqual(before["jumps"], 1, rec["before"])
        self.assertGreaterEqual(before["flickers"], 1, rec["before"])
        self.assertTrue(told_objects)
        self.assertIsNotNone(review)
        self.assertTrue(all(f["evidence"] == "history" and f["image"] == "image" for f in review["frames"]), review)
        j = before["jump_examples"][0]
        self.assertGreater(j["frm"][0], j["to"][0], j)              # from the right end back to the left
        # after the fix: neither comes back
        self.assertEqual(after["jumps"], 0, rec["after"])
        self.assertEqual(after["flickers"], 0, rec["after"])


if __name__ == "__main__":
    unittest.main()
