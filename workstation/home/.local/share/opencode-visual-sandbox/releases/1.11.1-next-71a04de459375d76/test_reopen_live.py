"""Live after the agent closes its sandbox and at once opens a new one (what the real agent did): the new desktop
must join Live and flow. Found in the real Qwen4 run dbg-agent3 and reproduced model-free (mcp_live_probe --reopen
--reopen-gap 0 --open-extra record_fps 60): the new source joins with 0 frames for good."""
import json, os, sys, tempfile, threading, time, unittest
import test_replay_host as base
import test_live_host as live


class Reopen(live.LiveHost):
    locals().update({n: None for n in dir(live.LiveHost) if n.startswith("test_")})
    EXTRA = None
    FORCE_RACE = False

    def setUp(self):
        if self.EXTRA is None:
            self.skipTest("base")
        super().setUp()

    def frames(self, src_id, wait=15):
        deadline = time.time() + wait
        while time.time() < deadline:
            src = self.gw.app.live.sessions[self.SESSION].sources.get(src_id)
            if src is not None and getattr(src, "seq", 0) > 5:
                return src.seq
            time.sleep(0.3)
        src = self.gw.app.live.sessions[self.SESSION].sources.get(src_id)
        return None if src is None else getattr(src, "seq", 0)

    def test_reopened_sandbox_flows_in_live(self):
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
        self.assertGreater(self.frames(f"desktop-{box.id}") or 0, 5, "the first sandbox flows")
        m.run_tool("sandbox_close", {"sandbox_id": box.id}, box)
        if self.FORCE_RACE:
            # the order that broke it, made certain: the recorder reads the (still unset) preview and takes 3 s to
            # start; the link's first poll (Live already on) asks for the preview 1 s in, while the start runs
            poll, start = m.livelink.Link._poll, m.watch.Roll.start
            m.livelink.Link._poll = lambda link: (time.sleep(1.0), poll(link))[1]
            m.watch.Roll.start = lambda roll: (time.sleep(3.0), start(roll))[1]
            self.addCleanup(setattr, m.livelink.Link, "_poll", poll)
            self.addCleanup(setattr, m.watch.Roll, "start", start)
        m.t_open({"gui": True, "title": "again", "startup_seconds": 6, **self.EXTRA,
                  "command": [base.CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run",
                              "--disable-gpu", "--window-size=1200,800", "--window-position=0,0", base.PAGE]})
        new = [b for b in m.SANDBOXES.values() if b is not box and not getattr(b, "closed", False)][-1]
        n = self.frames(f"desktop-{new.id}", wait=20)
        roll = getattr(new, "roll", None)
        why = {"frames": n, "owner": getattr(new, "owner", None), "live": getattr(new, "live", None) is not None,
               "publishing": getattr(getattr(new, "live", None), "publishing", None),
               "live_preview": getattr(new, "live_preview", None) is not None, "roll": roll is not None,
               "roll_alive": roll.alive() if roll else None, "roll_preview": (roll.preview is not None) if roll else None,
               "roll_starting": getattr(new, "roll_starting", None), "record_fps": getattr(new, "record_fps", None),
               "control": m.read_control(new).get("mode"), "replay_session": bool(m.replay_session(new)),
               "playing_known": bool(m.playing_known(new))}
        print("reopen", type(self).__name__, json.dumps(why), file=sys.stderr)
        self.assertGreater(n or 0, 5, why)


class ReopenPlain(Reopen):
    EXTRA = {"width": 1200, "height": 800}


class ReopenFps60(Reopen):
    EXTRA = {"width": 1200, "height": 800, "record_fps": 60}


class ReopenRace(Reopen):
    """Live turned on while the new sandbox's recorder was starting: without the fix it starts with no preview, for good."""
    EXTRA = {"width": 1200, "height": 800}
    FORCE_RACE = True


if __name__ == "__main__":
    unittest.main()
