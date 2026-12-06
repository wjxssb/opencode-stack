"""What a sandboxed app opens stays on its private screen, on a real screen (run under unshare --user --pid): Xvfb
host, Xephyr sandbox, a small X program whose click calls xdg-open on a link, as a chat app does for a video card.

The "default browser" here is a made-up desktop entry for a wrapper named google-chrome-stable around Playwright's
Chromium, found through made-up XDG directories and a made-up HOME: nothing in this test can find the user's own
browser or its profile. The page is served from 127.0.0.1 and the browser runs with its background networking off.
The video's sound goes to the private, hardware-free audio graph only; skipped where that graph is not running.
OPENCODE_TEST_KEEP=<dir> keeps the screenshots the calls returned."""
import base64, functools, http.server, importlib.util, json, os, subprocess, tempfile, threading, time, unittest
from pathlib import Path

CHROME = os.path.expanduser("~/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome")
AUDIO = os.environ.get("OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME") or f"/run/user/{os.getuid()}/opencode-browser-audio"
SPOKEN = "The quick brown fox jumps over the lazy dog. This video was opened from a link."
OFFLINE = "--no-sandbox --disable-background-networking --disable-component-update --disable-sync"
KEEP = os.environ.get("OPENCODE_TEST_KEEP")
APP = """import subprocess, sys
from Xlib import X, display
d = display.Display()
s = d.screen()
w = s.root.create_window(0, 0, 480, 300, 0, s.root_depth, X.InputOutput, X.CopyFromParent,
                         background_pixel=0x2563eb, event_mask=X.ExposureMask | X.ButtonPressMask)
w.set_wm_name("linkapp")
w.map()
while True:
    e = d.next_event()
    if e.type == X.ButtonPress:
        subprocess.Popen(["xdg-open", sys.argv[1]])       # what a chat app does with a link or a video card
"""
m = host = site = web = fixture = None


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def note(result):
    return json.loads(next(part["text"] for part in result if part.get("type") == "text"))


def keep(name, result):
    if KEEP:
        for i, part in enumerate(p for p in result if p.get("type") == "image"):
            Path(KEEP, f"{name}-{i}.{part['mimeType'].split('/')[1]}").write_bytes(base64.b64decode(part["data"]))


def streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
                         capture_output=True, text=True)
    return sorted(out.stdout.split())


def processes(needle):
    """The pids of the processes whose command line holds the needle."""
    found = []
    for pid in (p for p in os.listdir("/proc") if p.isdigit()):
        try:
            if needle.encode() in Path("/proc", pid, "cmdline").read_bytes() and int(pid) != os.getpid():
                found.append(int(pid))
        except OSError:
            continue
    return found


def until(check, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.3)
    return check()


def setUpModule():
    global m, host, site, web, fixture
    if not (os.path.exists(CHROME) and os.path.exists(os.path.join(AUDIO, "pulse", "native"))):
        raise unittest.SkipTest("needs Playwright Chromium and the private audio graph")
    site, fixture = tempfile.mkdtemp(), tempfile.mkdtemp()
    made = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-f", "lavfi", "-i", f"flite=text='{SPOKEN}':voice=slt", "-filter_complex", "[1:a]apad=whole_dur=6[a]",
         "-map", "0:v", "-map", "[a]", "-t", "6", "-c:v", "libvpx", "-b:v", "600k", "-c:a", "libopus",
         os.path.join(site, "clip.webm")], capture_output=True, text=True)
    assert made.returncode == 0, made.stderr
    for name in ("video", "second"):
        Path(site, name + ".html").write_text(
            f"<title>{name} page</title><body style='margin:0;background:#f1f5f9'>"
            "<video src='clip.webm' autoplay loop style='display:block;margin:40px auto;width:640px;height:360px;background:#000'></video>")
    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=site))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    # the desktop's default browser, as the sandboxed program finds it: a made-up entry and nothing else
    wrapper = Path(fixture, "bin", "google-chrome-stable")
    wrapper.parent.mkdir()
    wrapper.write_text(f"#!/bin/sh\nexec {CHROME} {OFFLINE} --disable-gpu \"$@\"\n")
    wrapper.chmod(0o755)
    Path(fixture, "app.py").write_text(APP)
    apps = Path(fixture, "share", "applications")
    apps.mkdir(parents=True)
    (apps / "google-chrome.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Google Chrome\nExec={wrapper} %U\n"
        "MimeType=text/html;x-scheme-handler/http;x-scheme-handler/https;\n")
    defaults = ("[Default Applications]\nx-scheme-handler/http=google-chrome.desktop\n"
                "x-scheme-handler/https=google-chrome.desktop\ntext/html=google-chrome.desktop\n")
    (apps / "mimeapps.list").write_text(defaults)
    Path(fixture, "xdg").mkdir()
    Path(fixture, "xdg", "mimeapps.list").write_text(defaults)
    Path(fixture, "home").mkdir()
    host = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", "2560x1440x24", "-nolisten", "tcp"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    os.environ.update(OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY=":" + host.stdout.readline().strip(),
                      OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY="1", OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME=AUDIO,
                      OPENCODE_VISUAL_SANDBOX_WATCH_DIR=tempfile.mkdtemp(), OPENCODE_VISUAL_SANDBOX_NO_SCOPE="1",
                      OPENCODE_VISUAL_SANDBOX_BROWSER=str(wrapper), OPENCODE_VISUAL_SANDBOX_BROWSER_FLAGS=OFFLINE,
                      XDG_RUNTIME_DIR=tempfile.mkdtemp(), OPENCODE_SCREEN_JOURNAL=tempfile.mkdtemp(),
                      # the made-up entry is named as the real one and comes first: it is the one that is found
                      HOME=os.path.join(fixture, "home"), XDG_DATA_DIRS=os.path.join(fixture, "share") + ":/usr/local/share:/usr/share",
                      XDG_CONFIG_DIRS=os.path.join(fixture, "xdg") + ":/etc/xdg", XDG_CURRENT_DESKTOP="ubuntu:GNOME",
                      PATH=str(wrapper.parent) + ":" + os.environ["PATH"])
    for name in ("OPENCODE_VISUAL_SANDBOX_HOST_XAUTHORITY", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "BROWSER",
                 "CHROME_USER_DATA_DIR", "GIO_LAUNCH_DESKTOP"):
        os.environ.pop(name, None)
    spec = importlib.util.spec_from_file_location("sandbox_inside_host", Path(__file__).with_name("server.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)


def tearDownModule():
    if m is not None:
        for box in list(m.SANDBOXES.values()):
            box.close()
    if host is not None:
        host.terminate()
    if web is not None:
        web.shutdown()


def link(page):
    return f"http://127.0.0.1:{web.server_address[1]}/{page}.html"


class Sandboxed(unittest.TestCase):
    command = None

    @classmethod
    def setUpClass(cls):
        before = set(m.SANDBOXES)
        cls.first = m.t_open(dict({"title": cls.__name__, "startup_seconds": 6, "width": 1280, "height": 800}, **cls.opened()))
        cls.box = next(box for key, box in m.SANDBOXES.items() if key not in before)

    @classmethod
    def tearDownClass(cls):
        cls.box.close()

    def call(self, name, **args):
        with self.box.operation_lock:
            return m.run_tool(name, dict(args, sandbox_id=self.box.id), self.box)

    def no_profile_outside(self):
        """No browser profile anywhere but under the sandbox's browser directory."""
        for folder in (os.path.join(fixture, "home"), os.path.join(self.box.root, "profile")):
            for path, names, files in os.walk(folder):
                self.assertFalse({"SingletonLock", "SingletonSocket", "Local State"} & set(names + files), path)


class LinkFromAnApp(Sandboxed):
    """A click in an app that hands a link to the desktop's default browser."""
    @classmethod
    def opened(cls):
        return {"gui": True, "command": ["/usr/bin/python3", os.path.join(fixture, "app.py"), link("video")]}

    def test_1_the_link_opens_in_a_window_on_the_same_private_screen_and_the_click_says_so(self):
        first = self.call("sandbox_screenshot")
        keep("app", first)
        seen = note(first)
        self.assertNotIn("app_opened", seen)
        app = next(w for w in seen["windows"] if w["title"] == "linkapp")
        started = time.time()
        result = self.call("sandbox_click", view_id=seen["image"]["view_id"], x=app["x"] + app["width"] // 2,
                           y=app["y"] + app["height"] // 2, intent="open the video card")
        took = time.time() - started
        keep("clicked", result)
        clicked = note(result)
        print("\nclick took %.1f s; app_opened: %s\nwindows: %s" % (
            took, json.dumps(clicked.get("app_opened"), ensure_ascii=False), [w["title"] for w in clicked["windows"]]))
        self.assertIs(clicked["action_receipt"]["input_dispatched"], True)
        opened = clicked["app_opened"]
        self.assertEqual(opened["items"], [{"target": link("video"), "shown_by": "google-chrome-stable",
                                            "where": "a window on this private screen",
                                            "profile": "private: none of the user's logins, bookmarks or history"}])
        # the click's own answer already shows the browser's window: the agent need not look for it
        self.assertTrue(any("video page" in w["title"] for w in clicked["windows"]), clicked["windows"])
        self.assertLess(took, 25)
        # the browser (its window is on this screen, above) runs on a profile under the sandbox's root
        profile = os.path.join(self.box.root, "browser", "chrome")
        self.assertTrue(processes("--user-data-dir=" + profile))
        self.assertTrue(until(lambda: os.path.exists(os.path.join(profile, "Local State"))))
        self.no_profile_outside()
        type(self).view = clicked["image"]["view_id"]

    def test_2_the_video_it_plays_is_watched_with_its_sound(self):
        result = self.call("sandbox_watch", seconds=8, sound="levels")
        keep("watched", result)
        seen = note(result)
        print("\nwatched:", json.dumps({k: seen[k] for k in ("recording", "picture", "sound", "next")}, ensure_ascii=False)[:2500])
        self.assertEqual(streams(seen["recording"]["file"]), ["audio", "video"])
        self.assertTrue(any(r["kind"] == "video" for r in seen["picture"]["moving"]), seen["picture"])
        self.assertTrue(any(s["played"] for s in seen["sound"]["streams"]), seen["sound"]["streams"])
        self.assertGreater(seen["sound"]["levels"]["max_db"], -30)

    def test_3_what_was_opened_is_said_once(self):
        self.assertNotIn("app_opened", note(self.call("sandbox_screenshot")))

    def test_4_the_log_names_the_request(self):
        rows = [json.loads(line) for line in Path(self.box.root, "opened.jsonl").read_text().splitlines()]
        self.assertEqual([(r["asked"], r["opened"], r["how"], r["targets"]) for r in rows],
                         [("google-chrome-stable", True, "private_profile", [link("video")])])


class BrowserStartedByName(Sandboxed):
    """A program that runs the browser itself, by name and without a profile: the environment alone keeps it apart."""
    @classmethod
    def opened(cls):
        return {"gui": True, "command": ["/bin/sh", "-c", f"exec google-chrome-stable --no-first-run --app={link('second')}"]}

    def test_the_browser_takes_the_profile_under_the_sandbox_root(self):
        profile = os.path.join(self.box.root, "browser", "chrome")
        self.assertTrue(until(lambda: os.path.exists(os.path.join(profile, "Local State"))), os.listdir(profile))
        self.assertTrue(os.path.lexists(os.path.join(profile, "SingletonLock")))
        self.no_profile_outside()
        seen = note(self.call("sandbox_screenshot"))
        self.assertTrue(any("second page" in w["title"] for w in seen["windows"]), seen["windows"])
        self.assertNotIn("app_opened", seen)            # nothing was handed to the desktop: nothing to report


class TerminalProgram(Sandboxed):
    """A terminal program that opens a page (a login link): a terminal sandbox has no desktop to show it on."""
    @classmethod
    def opened(cls):
        return {"command": ["/bin/sh", "-c", f"gio open {link('video')}; \"$BROWSER\" {link('second')}; echo asked; sleep 120"]}

    def test_nothing_is_started_and_the_screenshot_says_what_was_asked_for(self):
        # the requests are reported once each, with whichever result comes after them: the opening one or a later look
        items = list((note(self.first).get("app_opened") or {}).get("items", []))

        def both():
            items.extend((note(self.call("sandbox_screenshot")).get("app_opened") or {}).get("items", []))
            return len(items) >= 2
        self.assertTrue(until(both, 15), (items, sorted(os.listdir(self.box.root))))
        # the two requests run side by side: either may be written down first
        self.assertEqual(sorted((i["target"], i["opened"]) for i in items), sorted([(link("video"), False), (link("second"), False)]))
        self.assertTrue(all("terminal sandbox" in i["why"] for i in items))
        self.assertFalse(processes("--user-data-dir=" + os.path.join(self.box.root, "browser")))
        self.assertFalse(os.path.exists(os.path.join(self.box.root, "browser", "chrome", "Local State")))


if __name__ == "__main__":
    unittest.main()
