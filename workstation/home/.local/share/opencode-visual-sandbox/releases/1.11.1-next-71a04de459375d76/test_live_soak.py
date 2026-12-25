"""Soak (bench jail): an animated agent desktop watched live; the panel goes away for LIVE_AWAY seconds (the lease
pauses Live), comes back and resumes; frames must flow again within 3 s and the sandbox must close cleanly."""
import json, os, threading, time, unittest
import test_live_host as live
import demo_live_host as demo


class Soak(live.LiveHost):
    # The soak runs on the animated page (demo.ANIM). The tests it would inherit click "Submit" on the order page;
    # they run in their own modules (test_live_host, test_replay_host), not here.
    test_the_person_watches_the_agent_desktop_live_and_the_agent_reads_it_fresh = None
    test_the_dialog_after_the_screenshot_is_seen_again_from_the_recording = None
    test_search_by_core_call_app_region_anomaly_compare_and_crash_recovery = None

    def setUp(self):
        self._page = live.base.PAGE
        live.base.PAGE = demo.ANIM
        try:
            super().setUp()
        finally:
            live.base.PAGE = self._page

    def test_long_away_then_resume(self):
        m, box, gw, sid = self.m, self.box, self.gw, self.SESSION
        box.owner = sid
        m.CALL.session = sid
        m.live_link(box)
        gw.person("POST", f"/api/live/start?session_id={sid}", {"mode": "guide"})
        src_id = f"desktop-{box.id}"
        cur = lambda: gw.app.live.sessions[sid].sources.get(src_id)
        t = time.time()
        while time.time() - t < 10 and (cur() is None or cur().seq < 30):
            time.sleep(0.2)
        self.assertTrue(cur() is not None and cur().seq >= 30)
        recording = box.roll
        # nobody heartbeats: the lease pauses it
        t = time.time()
        while time.time() - t < live.live_lease() + 8 and gw.app.live.sessions[sid].state == "on":
            time.sleep(0.5)
        self.assertEqual(gw.app.live.sessions[sid].state, "paused")
        away = float(os.environ.get("LIVE_AWAY", "40"))
        time.sleep(away)
        before = cur().seq if cur() else 0
        s0 = cur()
        gw.person("POST", f"/api/live/start?session_id={sid}", {"mode": "control"})
        t = time.monotonic()
        def resumed(source):
            return source is not None and source.seq > (before if source is s0 else 0)
        while time.monotonic() - t < 8 and not resumed(cur()):
            gw.person("POST", f"/api/live/heartbeat?session_id={sid}")
            time.sleep(0.2)
        back = round(time.monotonic() - t, 2)
        ok = resumed(cur())
        stages = {k: round(v - t, 3) for k, v in box.live.resume_stages.copy().items()}
        print("SOAK", json.dumps({"frames_back": ok, "resume_to_frame_s": back, "stages_s": stages,
                                  "continuous": recording is box.roll, "link": {
            "sent": box.live.sent, "refused": box.live.refused, "errors": box.live.errors}}), flush=True)
        self.assertTrue(ok, "frames flow again after a long away")
        self.assertLess(back, 3.0)
        frame = cur().latest()
        session = gw.app.live.sessions[sid]
        self.assertEqual(frame[6], session.run)
        self.assertGreaterEqual(frame[1], session.on_since)
        self.assertEqual(frame[7]["clock"]["basis"], "recorder")
        if away + live.live_lease() + 20 < m.ROLL_IDLE:
            self.assertIs(recording, box.roll, "subscribing does not interrupt the session recording")


if __name__ == "__main__":
    unittest.main()
