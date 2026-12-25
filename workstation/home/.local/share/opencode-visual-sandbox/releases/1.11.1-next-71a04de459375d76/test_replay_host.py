"""Record first, analyse later, on real pixels (run in the bench jail): the 2026-12-09 target picture. Click Submit:
Loading at 0.2 s, an error dialog from 0.5 to 0.7 s, the page as before at 1.0 s. The step's own screenshot does not
show the dialog; the session recording does, and the agent is told at its next call, with the dialog's own pixels,
without clicking again. The kept span is read back by step, trace, time and window, joined into one video file, read
again after the server's journal is reopened (a restart), and survives the clean-up when it holds evidence.

With OPENCODE_MEDIA_URL and OPENCODE_MEDIA_TOKEN_FILE set (a gateway whose path roots hold the watch folder), the
kept span is also handed to the video model and the job is checked."""
import importlib.util, json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
BAR = os.environ.get("OPENCODE_AGENT_CONTROL_BAR") or os.path.expanduser("~/.local/bin/opencode-agent-control-bar")
SCREENS = Path(os.path.realpath(BAR)).parent
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
PAGE = ("data:text/html,<title>form</title><body style='margin:0;height:100vh;background:%23f1f5f9;font:24px sans-serif'>"
        "<h2 style='position:absolute;left:60px;top:20px'>Order form</h2>"
        "<button id=s style='position:absolute;left:400px;top:420px;width:240px;height:90px;font-size:30px'>Submit</button>"
        "<div id=l style='display:none;position:absolute;left:300px;top:150px;width:440px;height:80px;background:%23dbeafe;"
        "font-size:30px;text-align:center;line-height:80px'>Loading…</div>"
        "<div id=e style='display:none;position:absolute;left:260px;top:120px;width:520px;height:220px;background:white;"
        "border:6px solid %23dc2626;font-size:30px;color:%23dc2626;text-align:center;line-height:220px'>Error E-4021</div>"
        "<script>const $=i=>document.getElementById(i);$('s').onclick=()=>{"
        "setTimeout(()=>$('l').style.display='block',200);setTimeout(()=>$('e').style.display='block',500);"
        "setTimeout(()=>$('e').style.display='none',700);setTimeout(()=>$('l').style.display='none',1000);}</script>")


def start_xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


@unittest.skipUnless(os.path.exists(CHROME) and (SCREENS / "agent_recorder.py").is_file(),
                     "needs Playwright Chromium and the agent-screens release (recorder, journal)")
class ReplayHost(unittest.TestCase):
    def setUp(self):
        self.procs = []
        host_proc, self.host = start_xvfb("2560x1440x24")
        desk_proc, desk = start_xvfb("1280x800x24")
        self.procs += [host_proc, desk_proc]
        env = {**os.environ, "DISPLAY": self.host}
        self.procs.append(subprocess.Popen(["openbox", "--config-file", OPENBOX_RC], env=env, stderr=subprocess.DEVNULL))
        self.journal_dir = tempfile.mkdtemp()
        os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=self.host, OPENCODE_AGENT_CONTROL_BAR=BAR,
                          XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR") or tempfile.mkdtemp(),
                          OPENCODE_SCREEN_JOURNAL=self.journal_dir,
                          OPENCODE_AGENT_SCREEN_SETTINGS=os.path.join(tempfile.mkdtemp(), "screen.json"))
        if not os.environ.get("OPENCODE_MEDIA_URL"):
            os.environ["OPENCODE_VISUAL_SANDBOX_REPLAY_ANALYSE"] = "0"
        os.environ.pop("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", None)
        env = {**os.environ, "DISPLAY": self.host}
        spec = importlib.util.spec_from_file_location("sandbox_replay_host", Path(__file__).with_name("server.py"))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        run = Path(tempfile.mkdtemp())
        view = run / "view"
        view.write_text("#!/bin/sh\nexit 0\n")
        view.chmod(0o755)
        self.procs.append(subprocess.Popen([sys.executable, "-I", "-B", str(SCREENS / "agent_screens.py"), "--private", self.host,
                                            "--private-auth", "", "--desktop", desk, "--run-dir", str(run / "s"),
                                            "--log", str(run / "events.jsonl"), "--view", str(view), "--no-recorder"],
                                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        sw, sh = getattr(self, "SCREEN", (1200, 800))           # the sandbox's screen, and the app window on it
        ww, wh, wx, wy = getattr(self, "WINDOW", (sw, sh, 0, 0))
        self.m.t_open({"gui": True, "title": "回放", "startup_seconds": 6, "width": sw, "height": sh,
                       "command": getattr(self, "COMMAND", None) or [CHROME, "--no-sandbox", f"--user-data-dir={tempfile.mkdtemp()}", "--no-first-run",
                                   "--disable-gpu", f"--window-size={ww},{wh}", f"--window-position={wx},{wy}",
                                   *getattr(self, "CHROME_FLAGS", ()), PAGE]})
        self.box = next(iter(self.m.SANDBOXES.values()))

    def tearDown(self):
        for box in list(self.m.SANDBOXES.values()):
            box.close()
        for proc in reversed(self.procs):
            proc.terminate()

    def call(self, name, args):
        self.m.CALL.traceparent = "00-" + "ab" * 16 + "-" + "cd" * 8 + "-01"
        return self.m.run_tool(name, dict(args, sandbox_id=self.box.id), self.box)

    def test_the_dialog_after_the_screenshot_is_seen_again_from_the_recording(self):
        deadline = time.time() + 15                     # the session recorder starts with the session
        while time.time() < deadline and not (getattr(self.box, "roll", None) and self.box.roll.alive()):
            time.sleep(0.2)
        self.assertTrue(self.box.roll.alive(), "the session is recorded")
        time.sleep(self.m.replay.PRE + 1)                # seconds before the input are kept too
        self.call("sandbox_screenshot", {})
        clicks_before = self.page_clicks()
        result = self.call("sandbox_click", {"name": "Submit", "intent": "submit the order", "expect": "a confirmation"})
        note = json.loads(result[0]["text"])
        step_id = note["step"]["action_id"]
        self.assertEqual(note["step"]["recording"]["recording_id"], self.box.roll.recording_id)   # named in the answer
        returned = time.time()
        # the step's own screenshot was taken before the dialog showed, or after it went
        time.sleep(self.m.replay.POST + 4)
        later = self.call("sandbox_screenshot", {})
        told = [json.loads(p["text"]) for p in later if p.get("type") == "text" and "after_earlier_steps" in p.get("text", "")]
        if not told:
            j = self.m.screen_journal()
            print("DEBUG clips", [(c.get("step"), c.get("kept"), c.get("dynamics"), c.get("frames"), c.get("from"), c.get("to"))
                                  for c in j.events(owner=self.box.id, kinds=["clip"])], "sealed", getattr(self.box, "replay_sealed", None),
                  "roll", self.box.roll.alive(), self.box.roll.epoch0, self.box.roll.pts0, file=sys.stderr)
        self.assertTrue(told, "the next call tells what the recording showed")
        notes = told[0]["after_earlier_steps"]
        mine = [n for n in notes if n["step"] == step_id]
        self.assertTrue(mine, notes)
        flashes = mine[0]["short_lived"]
        dialog = sorted((e for e in flashes if 0.35 <= e["from_s"] <= 0.85), key=lambda e: -e["region"][2] * e["region"][3])
        self.assertTrue(dialog, flashes)
        self.assertLessEqual(dialog[0]["shown_ms"], 450)
        self.assertTrue(any(p.get("type") == "image" for p in later[later.index(next(p for p in later if "after_earlier_steps" in p.get("text", ""))):]),
                        "the dialog's own pixels come with the note")
        # its pixels: the red border of the dialog, cut from the recording
        journal = self.m.screen_journal()
        clip = journal.events(owner=self.box.id, step=step_id, kinds=["clip"])[0]
        from PIL import Image
        rec = Path(os.environ.get("REPLAY_RECORD", tempfile.mkdtemp()))
        (rec / "clip.json").write_text(json.dumps(clip, indent=1, default=str))
        import shutil
        for i, e in enumerate(clip["dynamics"]["events"]):
            shutil.copy(journal.path(e["crop"]["sha256"], "png"), rec / f"crop-{i}.png")
            shutil.copy(journal.path(e["frame"]["sha256"], "png"), rec / f"frame-{i}.png")
        ev = max((e for e in clip["dynamics"]["events"] if 0.35 <= e["from_s"] <= 0.85), key=lambda e: e["tiles"])
        # when: the dialog showed 0.5-0.7 s after the click (the page's own timers)
        print("TIMING dialog", ev["from_s"], ev["to_s"], file=sys.stderr)
        crop = Image.open(journal.path(ev["crop"]["sha256"], "png")).convert("RGB")
        reds = sum(1 for p in crop.getdata() if p[0] > 180 and p[1] < 90 and p[2] < 90)
        self.assertGreater(reds, 500, "the crop shows the dialog's red border")
        # the span: PRE before the input, POST after the step returned, from one session recording
        self.assertLessEqual(clip["from"], clip["input_at"] - self.m.replay.PRE + 1.2)
        self.assertGreaterEqual(clip["to"], returned + self.m.replay.POST - 1.2)
        self.assertEqual(clip["traceparent"], self.m.CALL.traceparent)
        # nothing was clicked again to see it
        self.assertEqual(self.page_clicks(), clicks_before + 1)
        # read back by step, by trace, by time, by window, by event; one file of it
        for args in ({"step": step_id, "clip": True}, {"trace_id": "ab" * 16}, {"from_time": clip["input_at"] - 1,
                     "to_time": clip["input_at"] + 1}, {"window": "回放"}, {"events_only": True}):
            back = json.loads(self.m.t_history(dict(args, sandbox_id=self.box.id, images=False))[0]["text"])
            self.assertTrue(any(c["step"] == step_id for c in back["clips"]), (args, back))
            if args.get("clip"):
                f = back["files"][0]["path"]
                dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                            "default=nw=1:nk=1", f], capture_output=True, text=True).stdout)
                self.assertGreater(dur, self.m.replay.PRE + self.m.replay.POST - 1)
        # a restart: a new journal on the same store reads it all back
        sj = importlib.util.spec_from_file_location("sj2", SCREENS / "screen_journal.py")
        mod = importlib.util.module_from_spec(sj)
        sj.loader.exec_module(mod)
        again = mod.Journal(self.journal_dir).events(step=step_id, kinds=["clip"])
        self.assertEqual(again[0]["segments"], clip["segments"])
        # the clean-up keeps it (it holds a short-lived change), budget or not
        self.m.replay.trim(journal, budget=0)
        self.assertTrue(journal.events(step=step_id, kinds=["clip"]))
        self.assertTrue(os.path.exists(journal.path(clip["segments"][0]["sha256"], "ts")))
        if os.environ.get("OPENCODE_MEDIA_URL"):
            out = json.loads(self.m.t_history({"sandbox_id": self.box.id, "step": step_id, "images": False,
                                               "analyze": "Is an error message shown at any time? Quote it and give the time."})[0]["text"])
            self.assertTrue(out["analysis"][0].get("job_id"), out["analysis"])
            Path(os.environ.get("REPLAY_RECORD", tempfile.mkdtemp()), "replay_job.json").write_text(json.dumps(out["analysis"]))

    @unittest.skipUnless(os.environ.get("REPLAY_LATENCY"), "a measurement: REPLAY_LATENCY=1")
    def test_step_latency_with_and_without_the_session_recording(self):
        deadline = time.time() + 15
        while time.time() < deadline and not (getattr(self.box, "roll", None) and self.box.roll.alive()):
            time.sleep(0.2)
        time.sleep(3)
        out = {}
        for mode in ("on", "off", "on", "off"):
            self.m.REPLAY = mode == "on"
            if mode == "off":
                self.m.stop_roll(self.box)
            else:
                self.m.arm_roll(self.box)
                time.sleep(4)
            times, seals = [], []
            for i in range(8):
                t = time.time()
                r = self.call("sandbox_click", {"x": 60 + 40 * i, "y": 700, "intent": "measure", "expect": "nothing"})
                times.append(time.time() - t)
                time.sleep(1.5)
            out.setdefault(mode, []).extend(times)
        time.sleep(self.m.replay.POST + 4)
        journal = self.m.screen_journal()
        clips = journal.events(owner=self.box.id, kinds=["clip"], limit=100)
        steps = {e["step"]: e["until"] for e in journal.events(owner=self.box.id, kinds=["step"], limit=100)}
        res = {m: {"n": len(v), "median_s": round(sorted(v)[len(v) // 2], 3), "mean_s": round(sum(v) / len(v), 3)}
               for m, v in out.items()}
        res["clips"] = len(clips)
        Path(os.environ.get("REPLAY_RECORD", tempfile.mkdtemp()), "latency.json").write_text(json.dumps(res))
        print("LATENCY", json.dumps(res), file=sys.stderr)

    def test_search_by_core_call_app_region_anomaly_compare_and_crash_recovery(self):
        """D-2 close-out (2026-12-10): steps carry Core's call context and the application; the journal is searched by
        Core step / tool call, span, app, region and anomaly; two steps are compared; a span left unsealed (a crash)
        is sealed from the recorder's folder, or told lost when the folder is gone. Nothing is clicked again."""
        deadline = time.time() + 15
        while time.time() < deadline and not (getattr(self.box, "roll", None) and self.box.roll.alive()):
            time.sleep(0.2)
        self.assertTrue(self.box.roll.alive())
        time.sleep(self.m.replay.PRE + 1)
        ids = []
        for n in (1, 2):
            self.m.CALL.context = {"stepID": f"step_{n:024d}", "toolCallID": f"call_{n}", "messageID": "msg_1",
                                   "spanID": f"{n:016x}", "traceID": "ab" * 16, "tool": "visual-sandbox_sandbox_click"}
            note = json.loads(self.call("sandbox_click", {"name": "Submit", "intent": f"submit {n}", "expect": "a dialog"})[0]["text"])
            ids.append(note["step"]["action_id"])
            time.sleep(2.5)
        self.m.CALL.context = None
        time.sleep(self.m.replay.POST + 4)
        steps_before = self.page_clicks()
        h = lambda **a: json.loads(self.m.t_history(dict(a, sandbox_id=self.box.id, images=False))[0]["text"])
        got = h(core_step="call_1")
        self.assertEqual([r["step"] for r in got["steps"]], [ids[0]])
        self.assertEqual(got["steps"][0]["core"]["toolCallID"], "call_1")
        self.assertEqual({c["step"] for c in got["clips"]}, {ids[0]})
        self.assertEqual(got["clips"][0]["call"]["stepID"], f"step_{1:024d}")
        self.assertEqual([r["step"] for r in h(span=f"{2:016x}")["steps"]], [ids[1]])
        app = h(core_step="call_2")["steps"][0].get("app")
        self.assertTrue(app, "the application under the input is recorded")
        self.assertEqual({r["step"] for r in h(app=app.lower())["steps"]}, set(ids))
        self.assertEqual(h(app="no-such-app")["steps"], [])
        flashed = h(anomaly="short_lived")
        self.assertTrue({c["step"] for c in flashed["clips"]} & set(ids), flashed)
        ev = next(e for c in flashed["clips"] for e in c["short_lived"])
        x, y, w, hh = ev["region"]
        self.assertTrue(h(region={"x": x, "y": y, "width": w, "height": hh})["clips"])
        self.assertEqual(h(region={"x": 0, "y": 790, "width": 5, "height": 5}, anomaly="short_lived")["clips"], [])
        # compare the two runs of the same step
        cmp = self.m.t_history({"sandbox_id": self.box.id, "step": ids[0], "compare": ids[1]})
        out = json.loads(cmp[0]["text"])
        self.assertIn("results_differ", out)
        self.assertTrue(any(p.get("type") == "image" for p in cmp))
        Path(os.environ.get("REPLAY_RECORD", tempfile.mkdtemp()), "search.json").write_text(json.dumps(
            {"core_step": got, "app": app, "anomaly": flashed, "compare": out}, default=str, indent=1))
        # a crash between a step and its seal: the pending record is sealed from the recorder's folder
        journal = self.m.screen_journal()
        t = time.time() - self.m.replay.POST - 2
        self.m.replay.pending(journal, self.box.roll, step=self.box.id + ":900", owner=self.box.id, session=None,
                              card=self.box.label, t_input=t, t_done=t + 0.1, call={"toolCallID": "call_9"})
        self.assertEqual(self.m.replay.recover(journal, owner=self.box.id, root=self.box.root), {"sealed": 1, "lost": 0})
        again = h(core_step="call_9")
        self.assertTrue(again["clips"] and again["clips"][0].get("recovered"), again)
        # ... or told lost when the folder went with the sandbox
        self.m.replay.pending(journal, self.box.roll, step=self.box.id + ":901", owner=self.box.id, session=None,
                              card=self.box.label, t_input=t, t_done=t + 0.1, call={"toolCallID": "call_10"})
        self.assertEqual(self.m.replay.recover(journal, owner=self.box.id, root=tempfile.mkdtemp()), {"sealed": 0, "lost": 1})
        lost = h(core_step="call_10")
        self.assertTrue(lost["steps"] and lost["steps"][0].get("lost"), lost)
        self.assertEqual(self.page_clicks(), steps_before, "nothing was done again to look back")

    def page_clicks(self):
        """Inputs the sandbox sent to the page, from its own step count (no page state is read)."""
        return getattr(self.box, "steps", 0)


if __name__ == "__main__":
    unittest.main()
