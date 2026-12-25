"""The fast layer on real pixels (bench jail): a self-built target game in Chromium on the agent desktop. Targets show
for 450 ms at random places; the page itself measures how long each took to be clicked. A moving target is followed and
the page measures how far the pointer stayed from it. A revoke from the person stops the loop at once, nothing held.
Nothing here is a real game or a game with other players. Results into LIVE_RECORD/reflex.json."""
import json, os, re, subprocess, sys, threading, time, unittest
from pathlib import Path
import test_replay_host as base
import test_live_host as live

GAME = ("data:text/html,<title>game</title><body style='margin:0;background:%23e7ecf2;overflow:hidden'>"
        "<canvas id=c></canvas><script>"
        "const c=document.getElementById('c'),g=c.getContext('2d');c.width=innerWidth;c.height=innerHeight;"
        "let seed=7;const rnd=()=>(seed=(Math.imul(seed,1103515245)+12345)>>>1)/2147483648;"
        "let T=null,hits=[],shown=0,N=20,dist=[],mode='MODE',t0=performance.now();"
        "function draw(x,y){g.clearRect(0,0,c.width,c.height);if(x!=null){g.fillStyle='%23ff3b30';g.beginPath();"
        "g.arc(x,y,22,0,7);g.fill();}}"
        "function spawn(){if(shown>=N){document.title='done hits='+hits.length+'/'+N+' ms='+hits.map(Math.round).join(',');draw();return;}"
        "shown++;T={x:80+rnd()*(c.width-160),y:80+rnd()*(c.height-160),at:performance.now()};draw(T.x,T.y);"
        "const me=T;setTimeout(()=>{if(T===me){T=null;draw();}},450);setTimeout(spawn,700);}"
        "c.onmousedown=e=>{if(T&&Math.hypot(e.clientX-T.x,e.clientY-T.y)<26){hits.push(performance.now()-T.at);T=null;draw();}};"
        "if(mode==='click'){document.title='ready';let go=0;document.onkeydown=e=>{if(!go&&e.key==='s'){go=1;spawn();}};}"
        "else{let P=null;c.onmousemove=e=>{P=[e.clientX,e.clientY]};"
        "(function loop(){const t=(performance.now()-t0)/1000,x=c.width/2+300*Math.sin(t*1.3),y=c.height/2+180*Math.sin(t*2.1);"
        "draw(x,y);if(P&&t>2)dist.push(Math.hypot(P[0]-x,P[1]-y));"
        "if(dist.length){const s=[...dist].sort((a,b)=>a-b);document.title='follow n='+s.length+' p50='+Math.round(s[s.length>>1])+' p95='+Math.round(s[Math.floor(s.length*.95)]);}"
        "requestAnimationFrame(loop);})();}"
        "</script>")


class ReflexHost(live.LiveHost):
    # the base classes' own tests are theirs: not run again here on the game page
    locals().update({n: None for n in dir(live.LiveHost) if n.startswith("test_")})

    def setUp(self):
        self._page = base.PAGE
        base.PAGE = GAME.replace("MODE", self.MODE)
        try:
            super().setUp()
        finally:
            base.PAGE = self._page

    def grant(self, seconds=60):
        m, box, gw = self.m, self.box, self.gw
        box.owner = self.SESSION
        m.CALL.session = self.SESSION
        m.live_link(box)
        gw.person("POST", f"/api/live/start?session_id={self.SESSION}", {"mode": "control"})
        gw.person("POST", f"/api/live/grant?session_id={self.SESSION}", {"seconds": seconds})
        self.hb = threading.Event()

        def heartbeat():
            while not self.hb.is_set():
                try:
                    gw.person("POST", f"/api/live/heartbeat?session_id={self.SESSION}")
                except Exception:
                    pass
                self.hb.wait(3)
        threading.Thread(target=heartbeat, daemon=True).start()

    def title(self):
        env = {**os.environ, "DISPLAY": f":{self.box.display}"}
        return subprocess.run(["xdotool", "getactivewindow", "getwindowname"], env=env, capture_output=True,
                              text=True, timeout=5).stdout.strip()

    def record(self, name, data):
        if os.environ.get("LIVE_RECORD"):
            p = Path(os.environ["LIVE_RECORD"], "reflex.json")
            old = json.loads(p.read_text()) if p.exists() else {}
            old[name] = data
            p.write_text(json.dumps(old, indent=1))
        print(name, json.dumps(data), file=sys.stderr)


class Click(ReflexHost):
    MODE = "click"

    def test_targets_that_show_for_450_ms_are_clicked_in_time(self):
        self.grant()
        env = {**os.environ, "DISPLAY": f":{self.box.display}"}
        threading.Timer(0.5, lambda: subprocess.run(["xdotool", "key", "s"], env=env, timeout=5)).start()
        r = self.m.run_tool("sandbox_reflex", {"mode": "click", "color": "#ff3b30", "tolerance": 30, "seconds": 18,
                                               "max_clicks": 20, "screenshot": False, "intent": "hit targets"}, self.box)
        stats = json.loads(r[0]["text"])["reflex"]
        deadline = time.time() + 5
        while not self.title().startswith("done") and time.time() < deadline:
            time.sleep(0.2)
        t = self.title()
        self.record("click_raw", {"title": t, "loop": stats})
        hits = re.search(r"hits=(\d+)/(\d+)", t)
        timings = re.search(r"ms=([\d,]*)", t)
        self.assertTrue(hits and timings, (t, stats.get("stopped"), stats.get("refused"), stats.get("clicks")))
        ms = sorted(int(v) for v in timings.group(1).split(",") if v)
        self.record("click", {"page": t, "hits": int(hits.group(1)), "shown": int(hits.group(2)),
                              "page_reaction_ms": {"p50": ms[len(ms) // 2] if ms else None, "max": ms[-1] if ms else None},
                              "loop": stats})
        self.assertGreaterEqual(int(hits.group(1)), 17, t)


class Follow(ReflexHost):
    MODE = "follow"

    def test_a_moving_target_is_followed_and_a_revoke_stops_at_once(self):
        self.grant()
        ages, stop_ages = [], threading.Event()

        def sample():          # how old the person's preview is while the fast layer runs
            while not stop_ages.is_set():
                s = self.gw.app.live.sessions.get(self.SESSION)
                src = s and s.sources.get(f"desktop-{self.box.id}")
                if src is not None and src.frames:
                    ages.append(time.time() - src.frames[-1][1])
                stop_ages.wait(0.1)
        time.sleep(2)
        idle = []
        for _ in range(20):
            s = self.gw.app.live.sessions.get(self.SESSION)
            src = s and s.sources.get(f"desktop-{self.box.id}")
            if src is not None and src.frames:
                idle.append(time.time() - src.frames[-1][1])
            time.sleep(0.1)
        threading.Thread(target=sample, daemon=True).start()
        r = self.m.run_tool("sandbox_reflex", {"mode": "follow", "color": "#ff3b30", "tolerance": 30, "seconds": 6,
                                               "max_speed": 120, "screenshot": False}, self.box)
        stop_ages.set()
        q = lambda xs, f: round(1000 * sorted(xs)[min(len(xs) - 1, int(f * len(xs)))]) if xs else None
        preview_age = {"idle_ms": {"p50": q(idle, .5), "p95": q(idle, .95)},
                       "while_acting_ms": {"p50": q(ages, .5), "p95": q(ages, .95), "n": len(ages)}}
        stats = json.loads(r[0]["text"])["reflex"]
        t = self.title()
        receipt = json.loads(r[0]["text"])
        self.assertEqual(receipt["observation_timing"], "immediate")
        self.assertFalse(receipt["screen_settled"])
        self.record("follow_raw", {"title": t, "loop": stats})
        p50 = int(re.search(r"p50=(\d+)", t).group(1))
        p95 = int(re.search(r"p95=(\d+)", t).group(1))
        # revoke mid-run: the loop ends within a check period, nothing held
        revoked_at = []

        def revoke():
            time.sleep(1.5)
            revoked_at.append(time.monotonic())
            self.gw.person("POST", f"/api/live/revoke?session_id={self.SESSION}")
        threading.Thread(target=revoke, daemon=True).start()
        # Measure the real loop exit directly. Preflight (grant, pointer,
        # recording) may take time before the first motion is possible.
        from unittest.mock import patch
        stopped_at = []
        original = self.m.reflex.Reflex.run
        def observed(*args):
            result = original(*args)
            stopped_at.append(time.monotonic())
            return result
        with patch.object(self.m.reflex.Reflex, "run", observed):
            r2 = self.m.run_tool("sandbox_reflex", {"mode": "follow", "color": "#ff3b30", "tolerance": 30, "seconds": 10,
                                                    "screenshot": False}, self.box)
        ended = time.monotonic()
        s2 = json.loads(r2[0]["text"])["reflex"]
        stop_ms = round(1000 * (stopped_at[0] - revoked_at[0]))
        self.assertGreaterEqual(stop_ms, 0)
        env = {**os.environ, "DISPLAY": f":{self.box.display}"}
        mask = subprocess.run(["xdotool", "getmouselocation", "--shell"], env=env, capture_output=True, text=True).stdout
        self.record("follow", {"page": t, "distance_px": {"p50": p50, "p95": p95}, "loop": stats,
                               "preview_age": preview_age,
                               "revoke": {"stopped": s2["stopped"], "stop_after_revoke_ms": stop_ms,
                                          "tool_returned_after_revoke_ms": round(1000 * (ended - revoked_at[0])),
                                          "released_on_stop": s2.get("released_on_stop")}})
        self.assertEqual(s2["stopped"], "grant_revoked")
        self.assertLess(stop_ms, 250)
        self.assertLess(ended - stopped_at[0], 1.0, "revocation receipt waited for a moving screen")
        self.assertLess(p50, 40, t)
        self.assertLess(preview_age["while_acting_ms"]["p95"], 400, preview_age)
        # and without a grant nothing runs
        with self.assertRaises(self.m.ToolError) as e:
            self.m.run_tool("sandbox_reflex", {"color": "#ff3b30", "screenshot": False}, self.box)
        self.assertEqual(e.exception.code, "NO_GRANT")
        self.hb.set()



if __name__ == "__main__":
    unittest.main()
