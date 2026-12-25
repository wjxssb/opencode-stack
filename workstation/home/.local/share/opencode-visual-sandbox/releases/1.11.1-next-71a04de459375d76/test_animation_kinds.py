"""The instant channel on different kinds of real animation (bench jail, Chromium on the agent desktop, real pixels):
CSS keyframes, an animated GIF, a WebGL 3D cube, a 2D game with several sprites and a HUD that hides them. Each kind
runs twice: with a genuine bug (a position jump of a known size) and without it (the same motion, clean). The page
counts its own glitches (title "glitches=N"), so the detection rate is measured, not assumed; the clean run counts
false jumps. Nothing about the kinds or the bugs is told to the detector: the same gateway tracker runs on every
one. Results into LIVE_RECORD/animation-kinds.json. Needs numpy/cv2 on PYTHONPATH for the tracker (see the
debug-loop test)."""
import io, json, os, sys, tempfile, threading, time, unittest
from pathlib import Path
import test_replay_host as base
import test_live_host as live

WINDOW_S = 9.0

CSS = """<!doctype html><title>css</title><style>
body{margin:0;background:#f6f7fb}
#b{position:absolute;top:300px;width:70px;height:70px;border-radius:14px;background:#7c4dff;
   animation:run 3s linear infinite alternate}
@keyframes run{0%{left:80px} BUG 100%{left:1000px}}
</style><div id=b></div><script>
let n=0,last=0;(function f(){const x=document.getElementById('b').getBoundingClientRect().left;
if(x-last>150&&last)n++;last=x;document.title='glitches='+n;requestAnimationFrame(f);})();</script>"""
CSS_BUG = "49.9%{left:540px} 50%{left:840px} 54.9%{left:870px} 55%{left:570px}"   # 300 px out for ~150 ms, then back

WEBGL = """<!doctype html><title>webgl</title><body style='margin:0;background:#101218'><canvas id=c></canvas><script>
const c=document.getElementById('c');c.width=innerWidth;c.height=innerHeight;
const gl=c.getContext('webgl');let n=0;
if(!gl){document.title='nowebgl';}else{
const sh=(t,s)=>{const o=gl.createShader(t);gl.shaderSource(o,s);gl.compileShader(o);return o;};
const p=gl.createProgram();
gl.attachShader(p,sh(gl.VERTEX_SHADER,`attribute vec3 p;attribute vec3 col;uniform float a;uniform vec2 off;uniform float asp;varying vec3 v;
void main(){float s=sin(a),k=cos(a);vec3 q=vec3(k*p.x+s*p.z,p.y,-s*p.x+k*p.z);float s2=sin(a*.7),k2=cos(a*.7);
q=vec3(q.x,k2*q.y-s2*q.z,s2*q.y+k2*q.z);float w=3.5-q.z;gl_Position=vec4(q.xy*0.7/w*vec2(asp,1.0)+off,q.z*0.1,1.);v=col;}`));
gl.attachShader(p,sh(gl.FRAGMENT_SHADER,'precision mediump float;varying vec3 v;void main(){gl_FragColor=vec4(v,1.);}'));
gl.linkProgram(p);gl.useProgram(p);
const F=[[[1,0,0],[0,0,1]],[[-1,0,0],[0,0,1]],[[0,1,0],[1,0,0]],[[0,-1,0],[1,0,0]],[[0,0,1],[1,0,0]],[[0,0,-1],[1,0,0]]];
const C=[[.95,.35,.3],[.3,.75,.45],[.35,.5,.95],[.95,.8,.3],[.75,.4,.9],[.3,.85,.9]],V=[];
F.forEach(([nrm,u],i)=>{const w=[nrm[1]*u[2]-nrm[2]*u[1],nrm[2]*u[0]-nrm[0]*u[2],nrm[0]*u[1]-nrm[1]*u[0]];
 const P=(a,b)=>[0,1,2].map(j=>nrm[j]+a*u[j]+b*w[j]);
 [[-1,-1],[1,-1],[1,1],[-1,-1],[1,1],[-1,1]].forEach(([a,b])=>V.push(...P(a,b),...C[i]));});
const buf=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,buf);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(V),gl.STATIC_DRAW);
const lp=gl.getAttribLocation(p,'p'),lc=gl.getAttribLocation(p,'col');
gl.enableVertexAttribArray(lp);gl.vertexAttribPointer(lp,3,gl.FLOAT,false,24,0);
gl.enableVertexAttribArray(lc);gl.vertexAttribPointer(lc,3,gl.FLOAT,false,24,12);
gl.enable(gl.DEPTH_TEST);gl.uniform1f(gl.getUniformLocation(p,'asp'),c.height/c.width);
const t0=performance.now();let was=false;
(function f(){const t=(performance.now()-t0)/1000,ph=(t/3)%2,x=ph<1?ph:2-ph;let ox=-0.7+1.4*x;
 const pop=BUG&&(t%3)>1.4&&(t%3)<1.6;if(pop){ox+=0.55;if(!was)n++;}was=pop;
 gl.viewport(0,0,c.width,c.height);gl.clearColor(.06,.07,.09,1);gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
 gl.uniform1f(gl.getUniformLocation(p,'a'),t*1.3);gl.uniform2f(gl.getUniformLocation(p,'off'),ox,-0.1);
 gl.drawArrays(gl.TRIANGLES,0,36);document.title='glitches='+n;requestAnimationFrame(f);})();}
</script>"""

GAME = """<!doctype html><title>game</title><body style='margin:0;background:#1b2b1f'><canvas id=c></canvas><script>
const c=document.getElementById('c'),g=c.getContext('2d');
c.style.cssText='display:block;position:fixed;top:0;left:0';
let W,H,hud;
function fit(){
 W=c.width=innerWidth;H=c.height=innerHeight;
 hud=[W*0.42,H*0.30,W*0.16,H*0.26];
}
// Chrome can shrink the content area after initial layout. Keep one canvas
// pixel per CSS pixel, including on a resize in the middle of the run.
fit();addEventListener('resize',fit);
const S=[{x:120,y:150,vx:210,vy:140,col:'#ffd166',k:'c'},{x:600,y:420,vx:-260,vy:90,col:'#ef476f',k:'s'},{x:900,y:200,vx:-150,vy:-200,col:'#06d6a0',k:'t'}];
let n=0,vis=0,G=[],last=performance.now(),tt=0,nextBug=1.7;
function draw(s){g.fillStyle=s.col;g.beginPath();if(s.k==='c')g.arc(s.x,s.y,22,0,7);else if(s.k==='s')g.rect(s.x-22,s.y-22,44,44);
 else{g.moveTo(s.x,s.y-25);g.lineTo(s.x+24,s.y+20);g.lineTo(s.x-24,s.y+20);g.closePath();}g.fill();}
(function f(){const now=performance.now(),dt=Math.min(0.05,(now-last)/1000);last=now;tt+=dt;
 for(const s of S){s.x+=s.vx*dt;s.y+=s.vy*dt;if(s.x<40||s.x>W-40)s.vx*=-1;if(s.y<40||s.y>H-40)s.vy*=-1;
  s.x=Math.max(40,Math.min(W-40,s.x));s.y=Math.max(40,Math.min(H-40,s.y));}
 if(BUG&&tt>nextBug){const s=S[1],x0=s.x,y0=s.y;let dx=(s.vx>0?-1:1)*260;if(s.x+dx<40||s.x+dx>W-40)dx=-dx;s.x+=dx;
  const inH=(x,y)=>x>hud[0]-22&&x<hud[0]+hud[2]+22&&y>hud[1]-22&&y<hud[1]+hud[3]+22;
  n++;if(!inH(x0,y0)&&!inH(s.x,s.y))vis++;G.push(Math.round(tt*10)/10+':'+Math.round(x0)+','+Math.round(y0)+'>'+Math.round(s.x)+','+Math.round(s.y));nextBug+=2.3;}
 g.fillStyle='#1b2b1f';g.fillRect(0,0,W,H);g.fillStyle='#24392a';for(let x=0;x<W;x+=48)g.fillRect(x,0,2,H);
 S.forEach(draw);g.fillStyle='#e9ecef';g.fillRect(...hud);g.fillStyle='#495057';g.font='20px sans-serif';g.fillText('SCORE 1200',hud[0]+20,hud[1]+40);
 document.title='glitches='+n+' visible='+vis+' fit='+Number(W===innerWidth&&H===innerHeight&&c.getBoundingClientRect().bottom<=innerHeight)+' g='+G.slice(-5).join(';');requestAnimationFrame(f);})();</script>"""


# A native GTK 3 window (no browser): three discs orbit a centre, a progress arc sweeps; the bug sends one disc to the
# opposite side of its orbit for a few frames every ~2.5 s (an angle wrapped twice). Glitches counted in the title.
GTK_APP = r"""import math, sys, time, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib
BUG = BUG_FLAG
win = Gtk.Window(title="desk glitches=0")
win.set_default_size(1200, 800)
area = Gtk.DrawingArea(); win.add(area)
t0 = time.time(); state = {"n": 0, "in": False}
def draw(w, cr):
    t = time.time() - t0
    W, H = w.get_allocated_width(), w.get_allocated_height()
    cr.set_source_rgb(0.93, 0.94, 0.96); cr.paint()
    cx, cy = W / 2, H / 2
    cr.set_line_width(14); cr.set_source_rgb(0.2, 0.5, 0.9)
    cr.arc(cx, cy, 300, -math.pi / 2, -math.pi / 2 + (t % 4) / 4 * 2 * math.pi); cr.stroke()
    glitch = BUG and (t % 2.5) > 2.2 and t > 1.5
    if glitch and not state["in"]:
        state["n"] += 1; win.set_title(f"desk glitches={state['n']}")
    state["in"] = glitch
    for i, (r, col) in enumerate(((180, (0.85, 0.2, 0.2)), (120, (0.1, 0.6, 0.3)), (230, (0.9, 0.6, 0.1)))):
        a = t * (0.9 + 0.3 * i) + i * 2.1
        if glitch and i == 0:
            a += math.pi
        cr.set_source_rgb(*col); cr.arc(cx + r * math.cos(a), cy + r * math.sin(a), 22, 0, 2 * math.pi); cr.fill()
area.connect("draw", draw)
GLib.timeout_add(16, lambda: (area.queue_draw(), True)[1])
win.connect("destroy", Gtk.main_quit); win.move(0, 0); win.show_all(); Gtk.main()
"""


def gtk_app(folder, bug):
    (folder / "app.py").write_text(GTK_APP.replace("BUG_FLAG", "True" if bug else "False"))
    return ["/usr/bin/python3", "-B", str(folder / "app.py")]


def gif_page(folder, bug):
    """An animated GIF made here: a ball crossing back and forth (ping-pong frames, no loop jump); with the bug, three
    frames of each pass are drawn 240 px further on."""
    from PIL import Image, ImageDraw
    frames = []
    xs = list(range(60, 900, 14))
    xs = xs + xs[::-1]
    for i, x in enumerate(xs):
        bad = bug and 25 <= i % (len(xs) // 2) < 28
        im = Image.new("RGB", (1000, 400), (238, 241, 245))
        d = ImageDraw.Draw(im)
        cx = x + (240 if bad else 0)
        d.ellipse((cx - 30, 170, cx + 30, 230), fill=(229, 72, 77))
        frames.append(im.convert("P", palette=Image.ADAPTIVE, colors=16))
    path = Path(folder, "anim.gif")
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=50, loop=0, disposal=1)
    per_loop = 2 if bug else 0
    return ("<!doctype html><title>gif</title><body style='margin:0;background:#eef1f5'>"
            "<img src='anim.gif' style='position:absolute;left:60px;top:150px'><script>"
            f"const t0=performance.now();(function f(){{document.title='glitches='+Math.floor((performance.now()-t0)/{len(xs) * 50}*{per_loop});"
            "requestAnimationFrame(f);})();</script>")


KINDS = {
    "css": {"jump_px": 300, "page": lambda d, bug: CSS.replace("BUG", CSS_BUG if bug else "")},
    "gif": {"jump_px": 240, "page": gif_page},
    "webgl": {"jump_px": None, "flags": ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"],
              "page": lambda d, bug: WEBGL.replace("BUG", "true" if bug else "false")},
    "desk": {"jump_px": 360, "app": gtk_app, "page": lambda d, bug: "<!doctype html><title>unused</title>"},
    "game": {"jump_px": 260, "page": lambda d, bug: GAME.replace("BUG", "true" if bug else "false")},
}


def distinct_jumps(times):
    # Each planted glitch is at least 2.3 s from the next and its return
    # (where present) follows in at most .3 s. Count that excursion once.
    groups = []
    for t in sorted(times):
        if not groups or t - groups[-1] >= 1:
            groups.append(t)
    return groups


def capture_gaps(times, start, end):
    inside = [t for t in times if start <= t <= end]
    edges = [start, *inside, end]
    return len(inside), max(b - a for a, b in zip(edges, edges[1:]))


def changed_frames(samples, start, end):
    """Count visible changes within each third, never across a boundary."""
    counts = []
    for i in range(3):
        part = [n for t, n in samples if start+(end-start)*i/3 <= t < start+(end-start)*(i+1)/3]
        counts.append(sum(n >= 12 for n in part[1:]))
    return counts


class Scoring(unittest.TestCase):
    def test_identical_pixels_with_good_timestamps_do_not_qualify(self):
        self.assertEqual(changed_frames([(i / 10, 0) for i in range(90)], 0, 9), [0, 0, 0])
        self.assertEqual(changed_frames([(i, 12) for i in range(9)], 0, 9), [2, 2, 2])
        self.assertEqual(changed_frames([(i, 12) for i in (0, 1, 2, 3, 6, 7, 8)], 0, 9), [2, 0, 2])

    def test_an_out_and_back_is_not_two_separate_glitches(self):
        self.assertEqual(distinct_jumps([2.1, 2., 4.5, 4.6]), [2., 4.5])

    def test_no_credit_for_a_frozen_window_then_recovery(self):
        self.assertEqual(capture_gaps([0., 10.1], 1., 10.), (0, 9.))
        self.assertEqual(capture_gaps([1.1, 9.9, 10.1], 1., 10.), (2, 8.8))


class Kind(live.LiveHost):
    locals().update({n: None for n in dir(live.LiveHost) if n.startswith("test_")})
    KIND, BUG = None, None

    def setUp(self):
        self.deps, why = live.tracker_deps()
        if why:
            self.fail(why)
        if self.KIND is None:
            self.skipTest("base")
        self.folder = Path(tempfile.mkdtemp(prefix=f"anim-{self.KIND}-"))
        (self.folder / "index.html").write_text(KINDS[self.KIND]["page"](self.folder, self.BUG))
        self.CHROME_FLAGS = KINDS[self.KIND].get("flags", ())
        if KINDS[self.KIND].get("app"):
            self.COMMAND = KINDS[self.KIND]["app"](self.folder, self.BUG)
        self._page = base.PAGE
        base.PAGE = (self.folder / "index.html").as_uri()
        try:
            super().setUp()
        finally:
            base.PAGE = self._page
        self.env = {**os.environ, "DISPLAY": f":{self.box.display}"}

    def title(self):
        import subprocess
        return subprocess.run(["xdotool", "getactivewindow", "getwindowname"], env=self.env, capture_output=True,
                              text=True, timeout=5).stdout.strip()

    def glitches(self, key="glitches"):
        import re
        m = re.search(key + r"=(\d+)", self.title())
        return int(m.group(1)) if m else None

    def test_kind(self):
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
        m.t_live({"action": "attend", "goal": "the animation: anything that jumps, flickers or stalls", "kinds": ["object"]})
        src_id = f"desktop-{box.id}"
        deadline = time.time() + 15
        w = None
        while time.time() < deadline:
            s = gw.app.live.sessions[self.SESSION]
            w = s.sources.get(src_id) and s.sources[src_id].watcher
            if w is not None and w.tracker is not None and w.tracker.primed:
                break
            time.sleep(0.2)
        self.assertTrue(w is not None and w.tracker is not None and w.tracker.primed, f"tracker: {getattr(w, 'track_error', None)}")
        time.sleep(1.0)
        title = self.title()
        if "nowebgl" in title:
            self.skipTest("WebGL is not available in this Chromium (recorded as a gap)")
        src, run, tracker = s.sources[src_id], s.run, w.tracker
        # Timestamp only completed steps of the real tracker. Counting input
        # frames alone includes skipped and undecodable frames.
        import numpy as np
        completed, step = [], tracker.step
        previous, changes = None, []

        def timed_step(rgb, t):
            nonlocal previous
            result = step(rgb, t)
            # Sample the content after the actual tracker step. Keep at most
            # one previous sample, never persist the pixels or feed them back.
            y = rgb.shape[0] // 8
            sample = rgb[y:-y:3, ::3].astype(np.int16)
            count = 0 if previous is None else int(np.count_nonzero(np.any(np.abs(sample - previous) > 24, axis=2)))
            previous = sample
            changes.append((t, count))
            completed.append(t)
            return result
        tracker.step = timed_step
        self.addCleanup(delattr, tracker, "step")
        seq0, tracked0, skipped0 = src.seq, w.tracked, w.track_skipped
        g0, v0, t0 = self.glitches(), self.glitches("visible"), time.time()
        time.sleep(WINDOW_S)
        end = time.time()
        g1, v1, end_title = self.glitches(), self.glitches("visible"), self.title()
        received, tracked, skipped = src.seq - seq0, w.tracked - tracked0, w.track_skipped - skipped0
        # Drain through the end of the capture window. Do not give credit for
        # detections captured after it, or silence from a detached watcher.
        deadline = time.monotonic() + 2
        while (not completed or completed[-1] < end) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertIs(gw.app.live.sessions[self.SESSION], s)
        self.assertIs(s.sources.get(src_id), src)
        self.assertIs(src.watcher, w)
        self.assertIs(w.tracker, tracker)
        self.assertEqual((s.run, w.track_of), (run, run))
        self.assertGreater(min(received, tracked), 0, (received, tracked, skipped))
        done, gap = capture_gaps(completed.copy(), t0, end)
        self.assertGreaterEqual(completed[-1] if completed else 0, end, (run, received, tracked, skipped, done, end))
        self.assertLessEqual(gap, 1., (run, received, tracked, skipped, done, gap))
        intervals = changed_frames(changes.copy(), t0, end)
        self.assertGreaterEqual(min(intervals), 2, (self.KIND, intervals))
        if self.KIND == "game":
            self.assertIn(" fit=1 ", title)
            self.assertIn(" fit=1 ", end_title)
            self.assertIsNotNone(v0)
            self.assertIsNotNone(v1)
        evs = [e for e in list(s.events) if e["kind"] == "object" and e.get("run") == run
               and t0 <= e.get("captured_at", 0) <= end]
        jumps = [e for e in evs if e.get("type") == "jump"]
        truth = KINDS[self.KIND]["jump_px"]
        sized = [j for j in jumps if truth is None or abs(j.get("distance_px", 0) - truth) <= 0.3 * truth]
        detected = distinct_jumps(j["captured_at"] for j in sized)
        n_bugs = (g1 or 0) - (g0 or 0)
        visible = (v1 - v0) if v1 is not None and v0 is not None else n_bugs   # glitches with neither end hidden
        rec = {"kind": self.KIND, "bug": self.BUG, "page_glitches": n_bugs, "visible_glitches": visible,
               "page_title": end_title, "t0": t0,
               "all_events": [json.loads(json.dumps(e, default=str)) for e in evs], "jumps": len(jumps), "jumps_right_size": len(sized),
               "run": run, "received": received, "tracked": tracked, "skipped": skipped,
               "fps": round(done / (end - t0), 1), "last_capture": completed[-1], "distinct": len(detected),
               "changed_frames": intervals, "completed": done, "max_capture_gap_s": round(gap, 3),
               "track_ms_p50": sorted(w.track_ms)[len(w.track_ms) // 2] if w.track_ms else None,
               "by_type": {k: len([e for e in evs if e.get("type") == k]) for k in sorted({e.get("type") for e in evs})},
               "jump_list": [{k: e.get(k) for k in ("captured_at", "frm", "to", "distance_px", "track")} for e in jumps]}
        if os.environ.get("LIVE_RECORD"):
            p = Path(os.environ["LIVE_RECORD"], "animation-kinds.json")
            old = json.loads(p.read_text()) if p.exists() else {}
            old[f"{self.KIND}-{'bug' if self.BUG else 'clean'}"] = rec
            p.write_text(json.dumps(old, indent=1))
        print("kind", json.dumps({k: v for k, v in rec.items() if k not in ("jump_list", "all_events")}), file=sys.stderr)
        if self.BUG:
            self.assertGreaterEqual(n_bugs, 2, rec)
            self.assertGreaterEqual(visible, 2, rec)
            # every glitch a jump out (and, where it comes back, one back): at least one of the right size per glitch
            self.assertGreaterEqual(len(detected), visible, rec)
        else:
            self.assertEqual(len(jumps), 0, rec)


for kind in KINDS:
    for bug in (True, False):
        name = f"{kind.capitalize()}{'Bug' if bug else 'Clean'}"
        globals()[name] = type(name, (Kind,), {"KIND": kind, "BUG": bug})
del kind, bug, name

if __name__ == "__main__":
    unittest.main()
