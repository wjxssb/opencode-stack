"""The fast layer is general, not tuned to one red dot (bench jail, real pixels in Chromium on the agent desktop).

One self-built arena page, four tasks, each measured by the page itself, each run in two set-ups that differ in screen
size, window size and place, theme, colours and shapes:
- follow: a moving thing the agent points at ({at: [x, y]}), passing behind a bar (hidden ~0.25 s), with a moving
  thing of another colour and a large panel of its own colour on screen; at the end it goes for good, and the loop
  must stop by itself (target_lost) and not move on a guess;
- click: short-lived buttons of three colours/shapes appear at random places (dynamic UI), nearest first, next to a
  large panel of one of those colours that must never be clicked;
- drag: a card dragged onto a drop zone that keeps moving;
- draw: a five-pointed star drawn through its points with the button held.
The page gives screen coordinates of what it shows only after it has seen the pointer (the window's place is not
assumed). Results into LIVE_RECORD/reflex-general.json. Nothing here is a real game or app."""
import json, math, os, re, subprocess, sys, threading, time, unittest, urllib.parse
from pathlib import Path
import test_replay_host as base
import test_live_host as live

ARENA = r"""<title>arena</title><body style='margin:0;overflow:hidden'><canvas id=c></canvas><script>
const P=__P__;
const c=document.getElementById('c'),g=c.getContext('2d');c.width=innerWidth;c.height=innerHeight;
const W=c.width,H=c.height;document.body.style.background=P.bg;
let seed=P.seed;const rnd=()=>(seed=(Math.imul(seed,1103515245)+12345)>>>1)/2147483648;
let off=null,pointer=null,down=false,go=false,t0=null,onDown=null,onUp=null;
addEventListener('mousemove',e=>{off=[e.screenX-e.clientX,e.screenY-e.clientY];pointer=[e.clientX,e.clientY];});
addEventListener('mousedown',e=>{down=true;pointer=[e.clientX,e.clientY];onDown&&onDown(e.clientX,e.clientY);});
addEventListener('mouseup',e=>{down=false;onUp&&onUp(e.clientX,e.clientY);});
document.onkeydown=e=>{if(e.key==='s'&&!go){go=true;t0=performance.now();}};
const now=()=>go?(performance.now()-t0)/1000:0, scr=(x,y)=>[Math.round(x+off[0]),Math.round(y+off[1])];
const q=(xs,f)=>{if(!xs.length)return -1;const s=[...xs].sort((a,b)=>a-b);return Math.round(s[Math.min(s.length-1,Math.floor(f*s.length))]);};
function shape(k,x,y,s,col){g.fillStyle=col;g.beginPath();
 if(k==='circle')g.arc(x,y,s/2,0,7);else if(k==='square')g.rect(x-s/2,y-s/2,s,s);
 else if(k==='triangle'){g.moveTo(x,y-s/2);g.lineTo(x+s/2,y+s/2);g.lineTo(x-s/2,y+s/2);g.closePath();}
 else{g.moveTo(x,y-s/2);g.lineTo(x+s/2,y);g.lineTo(x,y+s/2);g.lineTo(x-s/2,y);g.closePath();}g.fill();}
const panel=[W-0.24*W,H-0.2*H,0.2*W,0.16*H];
function bg(){g.fillStyle=P.bg;g.fillRect(0,0,W,H);g.fillStyle=P.grid;for(let x=0;x<W;x+=40)g.fillRect(x,0,1,H);for(let y=0;y<H;y+=40)g.fillRect(0,y,W,1);}
const inPanel=(x,y)=>x>=panel[0]&&x<=panel[0]+panel[2]&&y>=panel[1]&&y<=panel[1]+panel[3];
if(P.task==='follow'){
 const cx=W*0.45,cy=H*0.45,bar=[cx+0.15*W,60];
 const pos=t=>[cx+0.3*W*Math.sin(t*1.1),cy+0.25*H*Math.sin(t*1.7)];
 const dist=[],re=[];let hiddenAt=null,emerged=null,after=0,lastMove=null;
 addEventListener('mousemove',()=>{if(go&&now()>P.goneAt+P.lostS+0.25)after++;});
 (function loop(){const t=now(),p=pos(t),gone=t>P.goneAt,hidden=p[0]>bar[0]-P.size/2&&p[0]<bar[0]+bar[1]+P.size/2;
  bg();g.fillStyle=P.color;g.fillRect(...panel);if(!gone)shape(P.shape,p[0],p[1],P.size,P.color);
  shape(P.other,cx+0.3*W*Math.sin(t*0.7+2),cy+0.25*H*Math.cos(t*1.3),P.size,P.otherColor);
  g.fillStyle=P.barColor;g.fillRect(bar[0],0,bar[1],H);
  if(hidden&&hiddenAt===null)hiddenAt=t;if(!hidden&&hiddenAt!==null){emerged=t;hiddenAt=null;}
  if(go&&t>1&&!gone&&!hidden&&pointer){const d=Math.hypot(pointer[0]-p[0],pointer[1]-p[1]);(emerged!==null&&t-emerged<0.4?re:dist).push(d);}
  document.title=!go?(off?'ready at='+scr(cx,cy).join(','):'wait'):'follow n='+dist.length+' p50='+q(dist,.5)+' p95='+q(dist,.95)+' re_n='+re.length+' re_p50='+q(re,.5)+' re_max='+q(re,1)+' after='+after;
  requestAnimationFrame(loop);})();
}
if(P.task==='click'){
 const live=[];let shown=0,hits=[],miss=0,pan=0;const N=12;
 function spawn(){if(!go){setTimeout(spawn,50);return;}if(shown>=N)return;shown++;
  const k=P.kinds[shown%P.kinds.length];let x,y;do{x=60+rnd()*(W-120);y=60+rnd()*(H-120);}while(x>panel[0]-60&&y>panel[1]-60);
  const T={x,y,k,at:performance.now()};live.push(T);setTimeout(()=>{const i=live.indexOf(T);if(i>=0)live.splice(i,1);},1300);setTimeout(spawn,650);}
 spawn();
 onDown=(x,y)=>{const T=live.find(T=>Math.hypot(x-T.x,y-T.y)<P.size/2+4);if(T){hits.push(performance.now()-T.at);live.splice(live.indexOf(T),1);}else{miss++;if(inPanel(x,y))pan++;}};
 (function loop(){bg();g.fillStyle=P.kinds[0].color;g.fillRect(...panel);for(const T of live)shape(T.k.shape,T.x,T.y,P.size,T.k.color);
  document.title=!go?'ready':'click hits='+hits.length+'/'+shown+' miss='+miss+' panel='+pan+' p50='+q(hits,.5)+' max='+q(hits,1);
  requestAnimationFrame(loop);})();
}
if(P.task==='drag'){
 let card=[0.2*W,0.5*H],grab=null,res='none',d=-1;const Z=150;
 const zone=()=>[0.72*W,0.5*H+0.25*H*Math.sin(now()*1.2)];
 onDown=(x,y)=>{if(Math.abs(x-card[0])<P.size/2&&Math.abs(y-card[1])<P.size/2)grab=[x-card[0],y-card[1]];};
 addEventListener('mousemove',e=>{if(grab&&down)card=[e.clientX-grab[0],e.clientY-grab[1]];});
 onUp=()=>{if(!grab)return;const z=zone();d=Math.round(Math.hypot(card[0]-z[0],card[1]-z[1]));res=(Math.abs(card[0]-z[0])<Z/2&&Math.abs(card[1]-z[1])<Z/2)?'in':'out';grab=null;};
 (function loop(){const z=zone();bg();g.fillStyle=P.otherColor;g.fillRect(z[0]-Z/2,z[1]-Z/2,Z,Z);shape(P.shape,card[0],card[1],P.size,P.color);
  document.title=!go&&res==='none'?(off?'ready card='+scr(...card).join(',')+' zone='+scr(...z).join(','):'wait'):'drag result='+res+' d='+d;
  requestAnimationFrame(loop);})();
}
if(P.task==='draw'){
 const cx=W/2,cy=H/2,R=0.32*H,V=[];for(let i=0;i<=5;i++){const a=-Math.PI/2+i*4*Math.PI/5;V.push([cx+R*Math.cos(a),cy+R*Math.sin(a)]);}
 const pts=[];let res=null;
 addEventListener('mousemove',e=>{if(down)pts.push([e.clientX,e.clientY]);});
 onDown=(x,y)=>pts.push([x,y]);
 const segd=(p,a,b)=>{const dx=b[0]-a[0],dy=b[1]-a[1],L=dx*dx+dy*dy,u=Math.max(0,Math.min(1,((p[0]-a[0])*dx+(p[1]-a[1])*dy)/L));return Math.hypot(p[0]-a[0]-u*dx,p[1]-a[1]-u*dy);};
 const toGuide=p=>Math.min(...V.slice(1).map((b,i)=>segd(p,V[i],b)));
 onUp=()=>{const ds=pts.map(toGuide);let cov=0,n=0;for(let i=1;i<V.length;i++){const a=V[i-1],b=V[i],L=Math.hypot(b[0]-a[0],b[1]-a[1]);
   for(let s=0;s<=L;s+=4){n++;const p=[a[0]+(b[0]-a[0])*s/L,a[1]+(b[1]-a[1])*s/L];if(pts.some(r=>Math.hypot(r[0]-p[0],r[1]-p[1])<8))cov++;}}
   res='draw n='+pts.length+' mean='+(ds.reduce((a,b)=>a+b,0)/Math.max(1,ds.length)).toFixed(1)+' max='+Math.round(Math.max(...ds))+' cover='+(cov/n).toFixed(3);};
 (function loop(){bg();g.strokeStyle=P.otherColor;g.lineWidth=2;g.beginPath();V.forEach((v,i)=>i?g.lineTo(...v):g.moveTo(...v));g.stroke();
  g.strokeStyle=P.color;g.lineWidth=4;g.beginPath();pts.forEach((v,i)=>i?g.lineTo(...v):g.moveTo(...v));g.stroke();
  document.title=res||(off?'ready v='+V.map(v=>scr(...v).join(',')).join(';'):'wait');requestAnimationFrame(loop);})();
}
</script>"""

SETUPS = {
    # screen, window [w, h, x, y], look
    "light": {"SCREEN": (1200, 800), "WINDOW": (1200, 800, 0, 0),
              "P": {"bg": "#eef2f6", "grid": "#dde3ea", "color": "#e5484d", "shape": "circle", "other": "square",
                    "otherColor": "#3e63dd", "barColor": "#8b8d98", "size": 44, "seed": 7,
                    "kinds": [{"color": "#e5484d", "shape": "circle"}, {"color": "#30a46c", "shape": "triangle"},
                              {"color": "#8e4ec6", "shape": "diamond"}]}},
    "dark": {"SCREEN": (1600, 900), "WINDOW": (1180, 720, 300, 110),
             "P": {"bg": "#111318", "grid": "#1d2027", "color": "#ffb224", "shape": "triangle", "other": "circle",
                   "otherColor": "#0091ff", "barColor": "#2e3138", "size": 38, "seed": 19,
                   "kinds": [{"color": "#ffb224", "shape": "diamond"}, {"color": "#46a758", "shape": "square"},
                             {"color": "#f76b15", "shape": "circle"}]}},
}


def arena(task, setup, **more):
    p = dict(SETUPS[setup]["P"], task=task, goneAt=6.0, lostS=0.6, **more)
    return "data:text/html," + urllib.parse.quote(ARENA.replace("__P__", json.dumps(p)), safe="")


class General(live.LiveHost):
    TASK, SETUP = None, None
    # the base classes' own tests are theirs: not run again here on the arena page
    locals().update({n: None for n in dir(live.LiveHost) if n.startswith("test_")})

    def setUp(self):
        if self.TASK is None:
            self.skipTest("base")
        s = SETUPS[self.SETUP]
        self.SCREEN, self.WINDOW = s["SCREEN"], s["WINDOW"]
        self._page = base.PAGE
        base.PAGE = arena(self.TASK, self.SETUP)
        try:
            super().setUp()
        finally:
            base.PAGE = self._page
        self.env = {**os.environ, "DISPLAY": f":{self.box.display}"}

    def grant(self, inputs):
        """The agent asks for what it will do; the person grants that (as the Live panel does), with a heartbeat."""
        m, box, gw = self.m, self.box, self.gw
        box.owner = self.SESSION
        m.CALL.session = self.SESSION
        m.live_link(box)
        gw.person("POST", f"/api/live/start?session_id={self.SESSION}", {"mode": "control"})
        gw.person("POST", f"/api/live/grant?session_id={self.SESSION}", {"seconds": 120, "scope": {"inputs": inputs}})
        self.hb = threading.Event()

        def heartbeat():
            while not self.hb.is_set():
                try:
                    gw.person("POST", f"/api/live/heartbeat?session_id={self.SESSION}")
                except Exception:
                    pass
                self.hb.wait(3)
        threading.Thread(target=heartbeat, daemon=True).start()
        self.addCleanup(self.hb.set)

    def title(self):
        return subprocess.run(["xdotool", "getactivewindow", "getwindowname"], env=self.env, capture_output=True,
                              text=True, timeout=5).stdout.strip()

    def ready(self):
        """Move the pointer into the window once so the page knows where it is on the screen; its title says where."""
        ww, wh, wx, wy = self.WINDOW
        deadline = time.time() + 10
        while time.time() < deadline:
            subprocess.run(["xdotool", "mousemove", str(wx + 30 + int(time.time() * 7) % 20), str(wy + wh - 40)],
                           env=self.env, timeout=5)
            t = self.title()
            if t.startswith("ready"):
                return t
            time.sleep(0.2)
        self.fail(f"page not ready: {self.title()!r}")

    def start_later(self, s=0.3):
        threading.Timer(s, lambda: subprocess.run(["xdotool", "key", "s"], env=self.env, timeout=5)).start()

    def reflex(self, args):
        r = self.m.run_tool("sandbox_reflex", dict(args, screenshot=False), self.box)
        return json.loads(r[0]["text"])["reflex"]

    def wait_title(self, prefix, s=6):
        deadline = time.time() + s
        while time.time() < deadline:
            t = self.title()
            if t.startswith(prefix):
                return t
            time.sleep(0.2)
        return self.title()

    def record(self, data):
        name = f"{self.TASK}-{self.SETUP}"
        data = {"setup": {"screen": self.SCREEN, "window": self.WINDOW, "look": SETUPS[self.SETUP]["P"]["bg"]}, **data}
        if os.environ.get("LIVE_RECORD"):
            p = Path(os.environ["LIVE_RECORD"], "reflex-general.json")
            old = json.loads(p.read_text()) if p.exists() else {}
            old[name] = data
            p.write_text(json.dumps(old, indent=1))
        print(name, json.dumps(data), file=sys.stderr)

    @staticmethod
    def nums(t):
        return {k: float(v) for k, v in re.findall(r"(\w+)=(-?[\d.]+)(?=\s|$)", t)}

    # ------------------------------------------------------------ the four tasks
    def run_follow(self):
        self.grant(["move"])
        at = [int(v) for v in re.search(r"at=(-?\d+),(-?\d+)", self.ready()).groups()]
        self.start_later()
        st = self.reflex({"mode": "follow", "targets": [{"at": at, "label": "the moving thing"}], "seconds": 12,
                          "max_speed": 120, "lost_ms": 600})
        time.sleep(0.6)
        t = self.title()
        n = self.nums(t)
        self.record({"page": t, "loop": st})
        self.assertEqual(st["stopped"], "target_lost", st)            # gone for good: it stopped by itself
        self.assertGreaterEqual(st["targets"][0]["reacquired"], 1, st)  # behind the bar and taken again
        self.assertLess(n["p50"], 30, t)
        self.assertLess(n["re_p50"], 60, t)
        self.assertEqual(n["after"], 0, t)                              # no move on a guess once it was gone
        self.assertTrue(st["released_on_stop"] is False or st["released_on_stop"] is True)

    def run_click(self):
        self.grant(["move", "click"])
        self.ready()
        P = SETUPS[self.SETUP]["P"]
        size = P["size"]
        self.start_later()
        st = self.reflex({"mode": "click", "order": "nearest", "seconds": 9.5, "max_clicks": 12, "lost_ms": 3000,
                          "targets": [{"color": k["color"], "size": [size, size], "tolerance": 24} for k in P["kinds"]]})
        t = self.wait_title("click", 3)
        time.sleep(0.5)
        t = self.title()
        n = self.nums(t)
        hits, shown = (int(v) for v in re.search(r"hits=(\d+)/(\d+)", t).groups())
        self.record({"page": t, "loop": st})
        self.assertEqual(n["panel"], 0, t)                 # the big panel of a target's colour is never clicked
        self.assertGreaterEqual(hits, shown - 1, t)
        self.assertLessEqual(n["miss"], 1, t)

    def run_drag(self):
        self.grant(["move", "drag"])
        t = self.ready()
        card = [int(v) for v in re.search(r"card=(-?\d+),(-?\d+)", t).groups()]
        zone = [int(v) for v in re.search(r"zone=(-?\d+),(-?\d+)", t).groups()]
        self.start_later(0.1)
        time.sleep(0.4)
        st = self.reflex({"mode": "drag", "targets": [{"at": card, "label": "card"}],
                          "to": {"at": zone, "label": "moving drop zone"}, "seconds": 10, "max_speed": 40})
        # "none" is the animation's in-progress state. Accept the first
        # terminal result, including a miss. Never reissue the gesture.
        t = self.wait_title(("drag result=in ", "drag result=out "), 3)
        self.record({"page": t, "loop": st})
        self.assertEqual(st["stopped"], "dropped", st)
        self.assertIn("result=in", t)
        distance = self.nums(t)["d"]
        self.assertGreaterEqual(distance, 0, t)
        self.assertLess(distance, 20, t)

    def run_draw(self):
        self.grant(["move", "drag"])
        t = self.ready()
        path = [[int(a) for a in v.split(",")] for v in re.search(r"v=([-\d,;]+)", t).group(1).split(";")]
        st = self.reflex({"mode": "draw", "path": path, "speed": 900, "seconds": 12})
        t = self.wait_title("draw", 3)
        n = self.nums(t)
        self.record({"page": t, "loop": {k: v for k, v in st.items() if k != "trail"}})
        self.assertEqual(st["stopped"], "drawn", st)
        self.assertLess(n["mean"], 2.5, t)
        self.assertLess(n["max"], 6, t)
        self.assertGreater(n["cover"], 0.97, t)

    def test_task(self):
        getattr(self, "run_" + self.TASK)()


for task in ("follow", "click", "drag", "draw"):
    for setup in SETUPS:
        name = f"{task.capitalize()}{setup.capitalize()}"
        globals()[name] = type(name, (General,), {"TASK": task, "SETUP": setup})
del task, setup, name

if __name__ == "__main__":
    unittest.main()


class DragOutcome(unittest.TestCase):
    """The browser can publish its final title after the tool has already returned."""
    def outcome(self, titles):
        from unittest.mock import Mock, patch
        case = General("test_task")
        case.grant = case.start_later = case.record = Mock()
        case.ready = lambda: "ready card=10,20 zone=30,40"
        case.reflex = Mock(return_value={"stopped":"dropped"})
        case.title = Mock(side_effect=titles)
        with patch.object(time, "sleep"):
            try:
                case.run_drag()
            finally:
                case.reflex.assert_called_once()
        return case.title.call_count

    def test_wait_for_final_result_without_resending_drag(self):
        self.assertEqual(self.outcome(["drag result=none d=-1", "drag result=in d=14"]), 2)

    def test_drop_outside_is_terminal_even_if_later_followed_by_in(self):
        with self.assertRaisesRegex(AssertionError, "result=out"):
            self.outcome(["drag result=none d=-1", "drag result=out d=90", "drag result=in d=2"])

    def test_invalid_distance_is_not_success(self):
        with self.assertRaisesRegex(AssertionError, "not greater than or equal"):
            self.outcome(["drag result=in d=-1"])
