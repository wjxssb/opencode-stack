"""A live agent desktop for looking at the Live panel by hand (bench jail, candidate gateway via OPENCODE_MEDIA_URL):
an animation with a short glitch every 4 s, owned by session LIVE_SESSION, open for LIVE_SECONDS. Not a test."""
import json, os, time, unittest
import test_replay_host as base

ANIM = ("data:text/html,<title>Animation preview</title><body style='margin:0;background:%23202226;overflow:hidden'>"
        "<canvas id=c></canvas><script>const c=document.getElementById('c'),g=c.getContext('2d');"
        "c.width=innerWidth;c.height=innerHeight;const t0=performance.now();"
        "(function f(){const t=(performance.now()-t0)/1000,W=c.width,H=c.height;g.fillStyle='%23202226';g.fillRect(0,0,W,H);"
        "g.strokeStyle='rgba(255,255,255,.06)';for(let i=0;i<W;i+=40){g.beginPath();g.moveTo(i,0);g.lineTo(i,H);g.stroke();}"
        "for(let j=0;j<H;j+=40){g.beginPath();g.moveTo(0,j);g.lineTo(W,j);g.stroke();}"
        "let x=W/2+W*.3*Math.sin(t*1.1),y=H*.55+H*.2*Math.abs(Math.sin(t*2.2));"
        "const glitch=(t%4)>3.7;if(glitch){x=120;y=120;}"
        "g.fillStyle=glitch?'%23ff453a':'%23e8a33d';g.fillRect(x-40,y-40,80,80);"
        "g.fillStyle='%23c27f22';g.fillRect(x,y-40,40,80);"
        "g.fillStyle='%2399a';g.font='14px sans-serif';g.fillText('frame '+Math.floor(t*30),16,H-16);"
        "requestAnimationFrame(f);})();</script>")


class Demo(base.ReplayHost):
    def setUp(self):
        self._page = base.PAGE
        base.PAGE = ANIM
        try:
            super().setUp()
        finally:
            base.PAGE = self._page

    def test_hold_open(self):
        session = os.environ.get("LIVE_SESSION", "ses_live_e2e")
        self.box.owner = session
        self.m.CALL.session = session
        self.m.live_link(self.box)
        end = time.time() + float(os.environ.get("LIVE_SECONDS", "180"))
        runs = []
        out = os.environ.get("LIVE_RECORD")
        while time.time() < end:
            time.sleep(1)
            self.box.touched = time.time()
            # once the person grants control, the agent's fast layer follows the orange box until the grant ends
            if os.environ.get("LIVE_ACT") and self.box.live.fresh_control():
                try:
                    r = self.m.run_tool("sandbox_reflex", {"mode": "follow", "color": "#e8a33d", "tolerance": 30,
                                                           "seconds": 30, "lost_ms": 1500, "max_speed": 80,
                                                           "screenshot": False, "intent": "follow the box"}, self.box)
                    stats = json.loads(r[0]["text"])["reflex"]
                    stats.pop("trail", None)
                    runs.append({"at": time.time(), **stats})
                except self.m.ToolError as err:
                    runs.append({"at": time.time(), "error": err.code})
                if out:
                    with open(os.path.join(out, "demo-reflex.json"), "w") as f:
                        json.dump(runs, f, indent=1)


if __name__ == "__main__":
    unittest.main()
