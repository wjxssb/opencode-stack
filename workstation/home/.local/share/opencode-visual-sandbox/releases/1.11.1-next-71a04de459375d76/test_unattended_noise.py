"""Measurement: the tracker's object events on the debug-loop app, the way the real agent run had it (a 1920x1080
private screen, the app in a 1200x800 window, Live on) with and without the agent's attention. The real Qwen4 run
counted 1707 unattended 'jump' events in 291 s where the attended jail test sees 3 per 8 s: this finds out which
setting makes the difference. Records LIVE_RECORD/unattended-noise.json; asserts nothing beyond the run working."""
import collections, json, os, sys, tempfile, threading, time, unittest
from pathlib import Path
import test_replay_host as base
import test_live_host as live
from test_debug_loop import BUGGY, INDEX

SECONDS = 25.0


class Noise(live.LiveHost):
    locals().update({n: None for n in dir(live.LiveHost) if n.startswith("test_")})
    SCREEN, WINDOW, ATTEND = (1920, 1080), (1200, 800, 0, 0), None

    def setUp(self):
        self.deps, why = live.tracker_deps()
        if why:
            self.fail(why)
        if self.ATTEND is None:
            self.skipTest("base")
        self.folder = Path(tempfile.mkdtemp(prefix="noise-"))
        (self.folder / "index.html").write_text(INDEX)
        (self.folder / "anim.js").write_text(BUGGY)
        self._page, base.PAGE = base.PAGE, (self.folder / "index.html").as_uri()
        try:
            super().setUp()
        finally:
            base.PAGE = self._page

    def test_noise(self):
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
        if self.ATTEND == "yes":
            m.t_live({"action": "attend", "goal": "the loading animation: anything that jumps, flickers or stalls", "kinds": ["object"]})
        src_id = f"desktop-{box.id}"
        deadline, w = time.time() + 20, None
        while time.time() < deadline:
            s = gw.app.live.sessions[self.SESSION]
            w = s.sources.get(src_id) and s.sources[src_id].watcher
            if w is not None and w.tracker is not None and w.tracker.primed:
                break
            time.sleep(0.2)
        self.assertTrue(w is not None and w.tracker is not None, getattr(w, "track_error", None))
        t0 = time.time()
        time.sleep(SECONDS)
        evs = [e for e in gw.app.live.sessions[self.SESSION].events if e["kind"] == "object" and e.get("captured_at", 0) >= t0]
        jumps = [e for e in evs if e.get("type") == "jump"]
        rec = {"attend": self.ATTEND, "seconds": SECONDS, "by_type": dict(collections.Counter(e.get("type") for e in evs)),
               "counts": dict(gw.app.live.sessions[self.SESSION].counts), "frame_size": [w.tracker.w, w.tracker.h] if hasattr(w.tracker, "w") else None,
               "jumps": [{k: e.get(k) for k in ("captured_at", "track", "frm", "to", "distance_px", "predicted", "box")} for e in jumps[:40]],
               "tracked": w.tracked, "skipped": w.track_skipped}
        if os.environ.get("LIVE_RECORD"):
            p = Path(os.environ["LIVE_RECORD"], "unattended-noise.json")
            old = json.loads(p.read_text()) if p.exists() else {}
            old[f"attend-{self.ATTEND}"] = rec
            p.write_text(json.dumps(old, indent=1))
        print("noise", json.dumps({k: rec[k] for k in ("attend", "by_type", "tracked", "skipped")}), file=sys.stderr)


class Unattended(Noise):
    ATTEND = "no"


class Attended(Noise):
    ATTEND = "yes"


if __name__ == "__main__":
    unittest.main()
