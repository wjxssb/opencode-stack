"""Live Mode on real pixels (run in the bench jail): the person starts Live in the panel; the agent desktop appears in
the gateway from the session recorder's own grab (one capture), a change is reported at once with where it happened,
the agent reads the newest frame with its age, the recording for replay goes on underneath, and when the person stops,
the preview ends and the frames go.

Measures, into LIVE_RECORD/live.json: preview frame rate, grab-to-gateway delay, input-to-frame delay (the dialog's
first frame after the click), and input-to-change-event delay."""
import json, os, socket, sys, tempfile, threading, time, unittest, urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
import socketserver

# the gateway under test: OPENCODE_TEST_GATEWAY_SRC (a checkout's root) or the sibling media-gateway checkout
sys.path.insert(0, str(Path(os.environ.get("OPENCODE_TEST_GATEWAY_SRC") or Path(__file__).resolve().parents[1] / "media-gateway") / "gateway"))
try:
    import numpy  # noqa: F401
except ImportError:
    # The bench jail's python has no numpy: Live's routes need none of the analysis modules that do.
    import types
    for name in ("features", "dsp", "look", "verify"):
        sys.modules["mediagw." + name] = types.ModuleType("mediagw." + name)
    fake = types.ModuleType("mediagw.pipeline")
    fake.Pipeline = object
    sys.modules["mediagw.pipeline"] = fake
from mediagw import live as gwlive, server as gwserver  # noqa: E402
import test_replay_host as base  # noqa: E402

PAGE_ORIGIN = "http://127.0.0.1:29374"


def live_lease():
    return float(os.environ.get("OPENCODE_LIVE_LEASE_S", "20"))


class Gateway:
    def __init__(self):
        d = tempfile.mkdtemp()
        self.token_file = os.path.join(d, "token")
        Path(self.token_file).write_text("live-test-token-" + "y" * 16)
        os.chmod(self.token_file, 0o600)
        self.sock = os.path.join(d, "gw.sock")
        app = type("App", (), {})()
        app.token = Path(self.token_file).read_text()
        app.cfg = {"data_dir": d, "live": {"origins": [PAGE_ORIGIN]}}
        app.live = gwlive.Live(app.cfg, lambda *a, **k: None)
        # the temporal layer as the gateway runs it, with the video model's queue stubbed (no V100 in the jail)
        from mediagw.store import Store
        app.store = Store(d)
        app.submitted = []
        # the video model's queue, and the worker's image encoder contract as it reports it (mediaworker engine.image_contract)
        app.pipeline = type("P", (), {"submit": lambda _s, *a, **k: app.submitted.append((a, k)) or {"job_id": f"j{len(app.submitted)}"},
                                      "encoder": lambda _s: {"align": 32, "min_tokens": 4, "max_tokens": 768}})()
        app.live_jobs, app.live_raw, app.RAW_WAIT_S = {}, {}, 20.0
        # every method of the gateway's App this one does not have itself: none goes missing when the gateway grows one
        for name, f in vars(gwserver.App).items():
            if callable(f) and not name.startswith("__") and not hasattr(app, name):
                setattr(app, name, f.__get__(app))
        app.live.temporal = app.live_temporal
        self.app = app

        class Unix(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
        self.usrv = Unix(self.sock, gwserver.Handler)
        self.usrv.app = app
        threading.Thread(target=self.usrv.serve_forever, daemon=True).start()
        self.tcp = ThreadingHTTPServer(("127.0.0.1", 0), gwserver.Handler)
        self.tcp.daemon_threads = True
        self.tcp.app = app
        threading.Thread(target=self.tcp.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.tcp.server_address[1]}"

    def person(self, method, path, body=None):
        if not getattr(self, "ticket", None):
            req = urllib.request.Request(self.base + "/api/live/ticket", method="POST", headers={"Origin": PAGE_ORIGIN})
            self.ticket = json.loads(urllib.request.urlopen(req, timeout=5).read())["ticket"]
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body or {}).encode() if method == "POST" else None,
                                     headers={"X-Live-Ticket": self.ticket, "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=10).read())

    def close(self):
        self.usrv.shutdown()
        self.tcp.shutdown()


def tracker_deps():
    """The tracker's numpy/OpenCV come from a verified, read-only folder (media-gateway deploy/pydeps.py build), never
    from the host's site-packages (the jail hides them). Returns its manifest, or the reason it cannot run."""
    try:
        import cv2, numpy  # noqa: F401
    except ImportError as err:
        return None, (f"numpy/OpenCV not importable ({err}): put the folder from `media-gateway/deploy/pydeps.py build` "
                      "on PYTHONPATH")
    root = Path(cv2.__file__).resolve().parents[1]
    man = root / "MANIFEST.json"
    if not man.is_file() or Path(numpy.__file__).resolve().parents[1] != root:
        return None, f"numpy/OpenCV come from {root}, not a pydeps folder (no MANIFEST.json there)"
    return json.loads(man.read_text()), None


class LiveHost(base.ReplayHost):
    SESSION = "ses_live_host"

    def setUp(self):
        self.gw = Gateway()
        os.environ.update(OPENCODE_MEDIA_SOCKET=self.gw.sock, OPENCODE_MEDIA_TOKEN_FILE=self.gw.token_file,
                          OPENCODE_VISUAL_SANDBOX_REPLAY_ANALYSE="0")
        os.environ.pop("OPENCODE_MEDIA_URL", None)
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.gw.close()

    def test_the_person_watches_the_agent_desktop_live_and_the_agent_reads_it_fresh(self):
        m, box, gw = self.m, self.box, self.gw
        # Opened outside a session above: give it its owner the way t_open does under a session, and link it.
        box.owner = self.SESSION
        m.CALL.session = self.SESSION
        m.live_link(box)
        time.sleep(1.5)
        self.assertFalse(box.live.publishing, "nothing is published before the person starts Live")
        self.assertIsNone(gw.app.live.sessions.get(self.SESSION))

        gw.person("POST", f"/api/live/start?session_id={self.SESSION}", {"mode": "observe"})
        hb = threading.Event()

        def heartbeat():   # the panel keeps Live on while it is open
            while not hb.is_set():
                try:
                    gw.person("POST", f"/api/live/heartbeat?session_id={self.SESSION}")
                except Exception:
                    pass
                hb.wait(3)
        threading.Thread(target=heartbeat, daemon=True).start()
        src_id = f"desktop-{box.id}"
        deadline = time.time() + 12
        src = None
        while time.time() < deadline:
            s = gw.app.live.sessions[self.SESSION]
            src = s.sources.get(src_id)
            if src is not None and src.seq >= 20:
                break
            time.sleep(0.2)
        self.assertIsNotNone(src, "the agent desktop joined Live")
        self.assertGreaterEqual(src.seq, 20, "preview frames arrive")
        self.assertIsNotNone(box.roll.preview, "the recorder's own grab feeds the preview")
        time.sleep(2.0)
        view = gw.app.live.view(self.SESSION)
        sv = [v for v in view["sources"] if v["id"] == src_id][0]
        grab_to_gw = sv["transport_ms"]

        # the agent reads the newest frame, with its age
        out = m.t_live({"action": "now"})
        meta = json.loads(out[0]["text"])
        self.assertEqual(meta["evidence"], "current")
        self.assertLess(meta["age_ms"], 1500)
        self.assertEqual(out[1]["type"], "image")

        # a change: click Submit; the dialog's first frame and the change event, timed from the input
        time.sleep(base.__dict__.get("PRE_WAIT", 1.0))
        before_seq = src.seq
        m.run_tool("sandbox_click", {"name": "Submit", "intent": "submit the order", "expect": "a confirmation",
                                     "screenshot": False}, box)
        t_input = getattr(m.CALL, "input_at", None) or time.time()
        m.t_live({"action": "attend", "goal": "the confirmation after Submit", "kinds": ["transient", "change", "motion"]})
        first_red, change_at = None, None
        deadline = time.time() + 4
        from PIL import Image, ImageChops
        import io
        seen, checked = [], set()
        while time.time() < deadline and (first_red is None or change_at is None):
            for f in list(src.frames):
                if f[0] <= before_seq or first_red is not None or f[0] in checked:
                    continue
                checked.add(f[0])
                img = Image.open(io.BytesIO(f[5])).convert("RGB")
                r, g, bl = img.split()
                mask = ImageChops.multiply(ImageChops.multiply(r.point(lambda v: 255 if v > 170 else 0),
                                                               g.point(lambda v: 255 if v < 100 else 0)),
                                           bl.point(lambda v: 255 if v < 100 else 0))
                reds = mask.histogram()[255]
                seen.append((f[0], round(f[1] - t_input, 3), reds))
                if reds > 1500:
                    first_red = f
            for e in gw.app.live.sessions[self.SESSION].events:
                if e["kind"] == "change" and e.get("at", 0) >= t_input and change_at is None:
                    change_at = e
            time.sleep(0.03)
        if os.environ.get("LIVE_RECORD"):
            Path(os.environ["LIVE_RECORD"], "frames-after-click.json").write_text(json.dumps(seen))
            for f in list(src.frames)[-40:]:
                Path(os.environ["LIVE_RECORD"], f"f{f[0]:05d}.jpg").write_bytes(f[5])
        self.assertIsNotNone(first_red, "the dialog (shown 0.5-0.7 s after the click) is in the live preview")
        self.assertIsNotNone(change_at, "the change was reported")
        input_to_frame = first_red[1] - t_input
        frame_to_gateway = first_red[2] - first_red[1]
        change_delay = change_at["t"] - change_at["at"]

        # events read by the agent: what its attention asked for, an episode with where and its kept frames
        time.sleep(1.5)
        got = json.loads(m.t_live({"action": "events"})[0]["text"])
        eps = [e for e in got["events"] if e["kind"] == "episode" and e.get("region")]
        self.assertTrue(eps, got)
        self.assertEqual(eps[0]["evidence"], "history")
        kept = m.t_live({"action": "frame", "seq": eps[0]["frames"]["peak"]})
        self.assertEqual(json.loads(kept[0]["text"])["evidence"], "history")
        self.assertEqual(kept[1]["type"], "image")

        # the temporal layer asks the sandbox for that span from its own recording (source size, calibrated clock)
        ep = eps[0]
        gw.app.live_temporal(self.SESSION, src, ep, gw.app.live.sessions[self.SESSION].attention,
                             gw.app.live.begun(self.SESSION, sourced=False))               # in the run that is on, as Live asks
        deadline = time.time() + 15
        while time.time() < deadline and not box.live.spans:
            time.sleep(0.2)
        self.assertTrue(box.live.spans, "the sandbox answered raw_wanted")
        span = box.live.spans[0]
        self.assertEqual(span.get("status"), 202, span)
        self.assertLessEqual(span["from"], ep["from"] - 0.5 + 0.05)              # whole segments: begins at or before
        self.assertGreaterEqual(span["from"] + span["length"], ep["to"])
        (asset_id, kind), opts = gw.app.submitted[0]
        posted = gw.app.store.asset(asset_id)
        probe = posted["probe"] if isinstance(posted["probe"], dict) else json.loads(posted["probe"])
        vs = probe.get("video") or [{}]
        raw_size = (vs[0].get("width"), vs[0].get("height"))
        self.assertEqual(list(raw_size), list(box.roll.size), "the span is the recording at source size, not the preview")
        raw_span = {"episode_to_raw_s": round(span["from"] - (ep["from"] - 0.5), 3), "bytes": span["bytes"],
                    "length_s": round(span["length"], 2), "size": list(raw_size)}

        # the recording for replay went on underneath (its seal sees the dialog as before)
        time.sleep(m.replay.POST + 2.5)
        clips = m.screen_journal().events(owner=box.id, kinds=["clip"], limit=5)
        self.assertTrue(clips, "the step's span was kept from the same recording")

        # the agent may ask for control; only the person grants it
        asked = json.loads(m.t_live({"action": "ask_control", "why": "drag the slider"})[0]["text"])
        self.assertFalse(asked["control"]["granted"])
        self.assertIsNone(box.live.control())

        # the panel goes away (no heartbeat): the lease pauses Live; the person comes back and resumes
        hb.set()
        deadline = time.time() + live_lease() + 6
        while time.time() < deadline and gw.app.live.sessions[self.SESSION].state == "on":
            time.sleep(0.2)
        self.assertEqual(gw.app.live.sessions[self.SESSION].state, "paused", "the lease pauses a panel that went away")
        time.sleep(2.5)
        gone_seq = src.seq
        gw.person("POST", f"/api/live/start?session_id={self.SESSION}", {"mode": "observe"})
        hb = threading.Event()
        threading.Thread(target=heartbeat, daemon=True).start()
        deadline = time.time() + 8
        cur = lambda: gw.app.live.sessions[self.SESSION].sources.get(src_id)
        while time.time() < deadline and (cur() is None or (cur() is src and cur().seq <= gone_seq)):
            time.sleep(0.1)
        self.assertTrue(cur() is not None and (cur() is not src or cur().seq > gone_seq),
                        "frames come back after the lease pause")
        src = cur()

        # the person pauses (or the panel goes away) and resumes: frames stop, then come back by themselves
        gw.person("POST", f"/api/live/pause?session_id={self.SESSION}")
        time.sleep(2.5)
        paused_seq = src.seq
        time.sleep(1.5)
        self.assertEqual(src.seq, paused_seq, "nothing is published while paused")
        gw.person("POST", f"/api/live/start?session_id={self.SESSION}", {"mode": "observe"})
        resumed = time.time()
        deadline = resumed + 8
        while time.time() < deadline and (cur() is None or cur().seq <= paused_seq and cur() is src):
            time.sleep(0.1)
        self.assertTrue(cur() is not None and (cur() is not src or cur().seq > paused_seq), "frames come back after resume")
        src = cur()
        resume_to_frame = time.time() - resumed

        # the person stops: the preview ends, the frames go, the recorder goes on without its preview output
        gw.person("POST", f"/api/live/stop?session_id={self.SESSION}")
        hb.set()
        deadline = time.time() + 6
        roll = lambda: getattr(box, "roll", None)
        while time.time() < deadline and (box.live.publishing or roll() is None or roll().preview is not None):
            time.sleep(0.2)
        self.assertFalse(box.live.publishing)
        self.assertIsNotNone(roll(), "the recorder runs on")
        self.assertIsNone(roll().preview, "without a preview")
        self.assertEqual(len(src.frames), 0, "stopping clears the frames")

        rec = {"preview_fps": sv["fps"], "grab_to_gateway_ms": grab_to_gw,
               "input_to_first_dialog_frame_s": round(input_to_frame, 3),
               "dialog_frame_to_gateway_ms": round(1000 * frame_to_gateway),
               "change_event_after_frame_ms": round(1000 * change_delay),
               "resume_to_first_frame_s": round(resume_to_frame, 2),
               "preview_frames": src.seq, "link": {"sent": box.live.sent, "refused": box.live.refused,
                                                   "errors": box.live.errors},
               "dropped_before_send": getattr(getattr(roll(), "previewer", None), "dropped", None),
               "raw_span": raw_span, "episodes": [{k: e.get(k) for k in ("type", "from", "to", "region")} for e in eps],
               "truth": "dialog shown 0.5-0.7 s after the click"}
        out_dir = os.environ.get("LIVE_RECORD")
        if out_dir:
            Path(out_dir, "live.json").write_text(json.dumps(rec, indent=1))
        print(json.dumps(rec), file=sys.stderr)
        self.assertGreater(sv["fps"], 8)
        self.assertLess(input_to_frame, 0.9)


if __name__ == "__main__":
    unittest.main()
