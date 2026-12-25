"""What a sandboxed program opens stays on its private screen: which program is started for a request, with which
profile, and what is written down for the agent. Fixture tests: made-up programs and a made-up /proc; nothing here
starts a real browser or can find the user's own."""
import importlib.util, json, os, stat, subprocess, sys, tempfile, time, types, unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("inside_under_test", HERE / "inside.py")
inside = importlib.util.module_from_spec(spec); spec.loader.exec_module(inside)
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
spec = importlib.util.spec_from_file_location("inside_sandbox", HERE / "server.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)


def program(folder, name, body="#!/bin/sh\nexit 0\n"):
    path = Path(folder, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return str(path)


def process(proc, pid, exe, words, env):
    """One process of a made-up /proc."""
    folder = Path(proc, str(pid))
    folder.mkdir(parents=True)
    os.symlink(exe, folder / "exe")
    (folder / "cmdline").write_bytes(b"\0".join(w.encode() for w in words) + b"\0")
    (folder / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()) + b"\0")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "root")
        os.mkdir(self.root, 0o700)
        self.bin = os.path.join(self.tmp.name, "bin")
        self.proc = os.path.join(self.tmp.name, "proc")
        os.mkdir(self.proc)
        self.chrome = program(self.bin, "google-chrome-stable")
        self.config = {"mode": "gui", "bus": "private", "profile": "user", "browser": self.chrome}
        self.env = {"DISPLAY": ":343"}

    def tearDown(self):
        self.tmp.cleanup()

    def decide(self, argv, **more):
        config = dict(self.config, **more.pop("config", {}))
        return inside.decide(argv, config, self.root, environ=self.env, proc=self.proc, **more)


class Families(Fixture):
    def test_a_program_is_known_by_its_name_or_by_what_its_link_leads_to(self):
        for name, kind in (("google-chrome-stable", "chromium"), ("chromium-browser", "chromium"), ("chrome", "chromium"),
                           ("microsoft-edge-stable", "chromium"), ("brave-browser", "chromium"), ("firefox", "firefox"),
                           ("firefox-esr", "firefox"), ("soffice", "office"), ("libreoffice7.6", "office"),
                           ("code", "code"), ("codium", "code"), ("mpv", None), ("wechat", None), ("chromecast-tool", None)):
            self.assertEqual(inside.family(os.path.join(self.bin, name)), kind, name)
        os.symlink(self.chrome, os.path.join(self.bin, "x-www-browser"))
        self.assertEqual(inside.family(os.path.join(self.bin, "x-www-browser")), "chromium")

    def test_what_is_shown_is_every_argument_that_is_not_a_switch(self):
        self.assertEqual(inside.targets(["--new-window", "https://a.example/v?x=1", "", "/tmp/a.pdf"]),
                         ["https://a.example/v?x=1", "/tmp/a.pdf"])
        self.assertTrue(all(inside.is_web(t) for t in ("https://b23.tv/x", "HTTP://a", "file:///tmp/a.HTML?x#y", "/tmp/p.htm")))
        self.assertFalse(any(inside.is_web(t) for t in ("/tmp/a.mp4", "file:///tmp/a.pdf", "mailto:a@b")))

    def test_an_env_prefix_is_not_the_program(self):
        self.assertEqual(inside.command_of(["env", "A=1", "B=2", "/usr/bin/app", "x"]), ["/usr/bin/app", "x"])
        self.assertEqual(inside.command_of(["/usr/bin/app", "A=1"]), ["/usr/bin/app", "A=1"])


class Chromium(Fixture):
    def test_the_default_browser_gets_a_profile_of_its_own_under_the_sandbox_root(self):
        command, record = self.decide([self.chrome, "https://www.bilibili.com/video/BV1"])
        profile = os.path.join(self.root, "browser", "chrome")
        self.assertEqual(command[0], self.chrome)
        self.assertIn("--user-data-dir=" + profile, command)
        self.assertEqual(command[-1], "https://www.bilibili.com/video/BV1")
        for flag in ("--no-first-run", "--no-default-browser-check", "--password-store=basic", "--disable-gpu",
                     "--autoplay-policy=no-user-gesture-required", "--new-window"):
            self.assertIn(flag, command)
        self.assertEqual(stat.S_IMODE(os.stat(profile).st_mode), 0o700)
        self.assertEqual({k: record[k] for k in ("opened", "program", "how", "asked", "targets")},
                         {"opened": True, "program": "google-chrome-stable", "how": "private_profile",
                          "asked": "google-chrome-stable", "targets": ["https://www.bilibili.com/video/BV1"]})

    def test_a_running_copy_of_the_users_browser_does_not_change_that(self):
        process(self.proc, 3479346, "/opt/google/chrome/chrome", [self.chrome], {"DISPLAY": ":1"})
        command, record = self.decide([self.chrome, "https://a.example/"])
        self.assertIn("--user-data-dir=" + os.path.join(self.root, "browser", "chrome"), command)
        self.assertEqual(record["how"], "private_profile")

    def test_a_profile_the_command_names_is_kept_and_extra_switches_are_added_once(self):
        command, _ = self.decide([self.chrome, "--user-data-dir=/tmp/p", "--new-window", "https://a.example/"],
                                 config={"browser_flags": ["--disable-sync", "--new-window"]})
        self.assertEqual([a for a in command if a.startswith("--user-data-dir")], ["--user-data-dir=/tmp/p"])
        self.assertEqual(command.count("--new-window"), 1)
        self.assertIn("--disable-sync", command)

    def test_the_users_own_browser_as_the_sandboxed_app_is_left_as_it_is(self):
        command, record = self.decide([self.chrome, "https://a.example/"], config={"app_family": "chromium", "profile": "user"})
        self.assertEqual((command, record["how"]), ([self.chrome, "https://a.example/"], "as_is"))
        command, record = self.decide([self.chrome, "https://a.example/"], config={"app_family": "chromium", "profile": "isolated"})
        self.assertEqual(record["how"], "private_profile")


class OtherFamilies(Fixture):
    def test_firefox_office_and_code_each_get_their_own_switch(self):
        firefox, office, code = (program(self.bin, n) for n in ("firefox", "soffice", "code"))
        command, record = self.decide([firefox, "https://a.example/"])
        self.assertEqual(command, [firefox, "--new-instance", "--profile", os.path.join(self.root, "browser", "firefox"), "https://a.example/"])
        self.assertEqual(record["how"], "private_profile")
        command, _ = self.decide([office, "--writer", "/tmp/a.odt"])
        self.assertEqual(command, [office, "-env:UserInstallation=file://" + os.path.join(self.root, "browser", "office"), "--writer", "/tmp/a.odt"])
        command, _ = self.decide([code, "/tmp/a.py"])
        self.assertEqual(command[:3], [code, "--user-data-dir", os.path.join(self.root, "browser", "code")])
        self.assertEqual(command[-1], "/tmp/a.py")

    def test_a_snap_browser_gives_way_to_a_private_browser_for_a_web_page(self):
        snap = program(self.bin, "firefox", "#!/bin/sh\nexec /snap/bin/firefox \"$@\"\n")
        command, record = self.decide([snap, "https://a.example/v"])
        self.assertEqual((command[0], command[-1]), (self.chrome, "https://a.example/v"))
        self.assertEqual({k: record[k] for k in ("opened", "program", "how", "instead_of", "because")},
                         {"opened": True, "program": "google-chrome-stable", "how": "private_profile",
                          "instead_of": "firefox", "because": "snap"})

    def test_a_snap_is_not_started_for_anything_else_or_without_a_browser(self):
        snap = program(self.bin, "firefox", "#!/bin/sh\nexec /snap/bin/firefox \"$@\"\n")
        command, record = self.decide([snap, "/tmp/a.pdf"])
        self.assertEqual((command, record["opened"], record["reason"]), (None, False, "snap"))
        with patch.object(inside, "BROWSERS", ()):
            command, record = self.decide([snap, "https://a.example/"], config={"browser": ""})
        self.assertEqual((command, record["reason"]), (None, "snap"))


class AnyProgram(Fixture):
    def setUp(self):
        super().setUp()
        self.viewer = program(self.bin, "docview")

    def test_a_program_that_runs_nowhere_else_starts_as_it_is(self):
        command, record = self.decide([self.viewer, "/tmp/a.pdf"])
        self.assertEqual((command, record["how"], record["program"]), ([self.viewer, "/tmp/a.pdf"], "as_is", "docview"))

    def test_a_copy_on_the_users_desktop_keeps_a_file_from_being_opened(self):
        process(self.proc, 4001, self.viewer, [self.viewer], {"DISPLAY": ":1"})
        command, record = self.decide([self.viewer, "/tmp/a.pdf"])
        self.assertEqual((command, record["opened"], record["reason"], record["asked"]), (None, False, "runs_outside", "docview"))

    def test_a_copy_on_the_users_desktop_sends_a_web_page_to_a_private_browser(self):
        process(self.proc, 4001, self.viewer, [self.viewer], {"WAYLAND_DISPLAY": "wayland-0"})
        command, record = self.decide([self.viewer, "https://a.example/"])
        self.assertEqual((command[0], record["instead_of"], record["because"]), (self.chrome, "docview", "runs_outside"))

    def test_a_copy_inside_this_sandbox_or_without_a_screen_is_no_reason(self):
        process(self.proc, 4001, self.viewer, [self.viewer], {"DISPLAY": ":343"})
        process(self.proc, 4002, self.viewer, [self.viewer, "--daemon"], {"HOME": "/home/u"})
        self.assertEqual(self.decide([self.viewer, "/tmp/a.pdf"])[1]["how"], "as_is")

    def test_a_copy_is_found_behind_an_interpreter_or_a_wrapper_by_its_name(self):
        process(self.proc, 4001, "/usr/bin/python3.12", ["python3", self.viewer], {"DISPLAY": ":1"})
        self.assertEqual(inside.outside(self.viewer, ":343", self.proc), 4001)
        wrapper = program(self.bin, "claude-desktop")
        process(self.proc, 4002, "/usr/lib/claude-desktop/electron", ["/usr/lib/claude-desktop/electron", "app.asar"], {"DISPLAY": ":1"})
        self.assertEqual(inside.outside(wrapper, ":343", self.proc), 4002)
        self.assertIsNone(inside.outside(program(self.bin, "otherapp"), ":343", self.proc))

    def test_a_launcher_in_front_says_nothing(self):
        process(self.proc, 4001, "/usr/bin/bash", ["bash", "-c", "sleep 9"], {"DISPLAY": ":1"})
        self.assertIsNone(inside.outside("/usr/bin/bash", ":343", self.proc))

    def test_a_player_that_starts_a_process_of_its_own_opens_inside_even_when_the_user_runs_one(self):
        mpv = program(self.bin, "mpv")
        process(self.proc, 4001, mpv, [mpv, "/home/u/film.mkv"], {"DISPLAY": ":1"})
        command, record = self.decide([mpv, "/tmp/clip.mp4"])
        self.assertEqual((command, record["how"]), ([mpv, "/tmp/clip.mp4"], "as_is"))

    def test_a_program_found_over_the_session_bus_is_separate_only_on_a_private_bus(self):
        eog = program(self.bin, "eog")
        process(self.proc, 4001, eog, [eog], {"DISPLAY": ":1"})
        self.assertEqual(self.decide([eog, "/tmp/a.png"])[1]["how"], "as_is")
        command, record = self.decide([eog, "/tmp/a.png"], config={"bus": "user"})
        self.assertEqual((command, record["reason"]), (None, "runs_outside"))


class Modes(Fixture):
    def test_a_terminal_sandbox_starts_nothing_and_writes_the_request_down(self):
        command, record = self.decide([self.chrome, "https://auth.example/login"], config={"mode": "terminal"})
        self.assertEqual((command, record["opened"], record["reason"], record["targets"]),
                         (None, False, "terminal", ["https://auth.example/login"]))

    def test_no_configuration_starts_nothing(self):
        self.assertIsNone(inside.decide([self.chrome, "https://a.example/"], {}, self.root, environ=self.env, proc=self.proc)[0])

    def test_BROWSER_gets_the_private_browser(self):
        command, record = self.decide(["https://a.example/x"], browser=True)
        self.assertEqual((command[0], command[-1]), (self.chrome, "https://a.example/x"))
        self.assertIn("--user-data-dir=" + os.path.join(self.root, "browser", "chrome"), command)
        self.assertEqual((record["asked"], record["how"], record["targets"]), ("browser", "private_profile", ["https://a.example/x"]))
        with patch.object(inside, "BROWSERS", ()):
            self.assertEqual(self.decide(["https://a.example/x"], browser=True, config={"browser": ""})[1]["reason"], "no_browser")


class Log(Fixture):
    def test_lines_are_read_once_and_a_half_written_line_waits(self):
        inside.write(self.root, {"id": 1, "targets": ["a"], "opened": True})
        rows, offset = inside.read(self.root)
        self.assertEqual([r["targets"] for r in rows], [["a"]])
        self.assertEqual(inside.read(self.root, offset), ([], offset))
        with open(os.path.join(self.root, inside.LOG), "ab") as f:
            f.write(b'{"id": 2, "targets": ["b"], "open')
        self.assertEqual(inside.read(self.root, offset), ([], offset))
        with open(os.path.join(self.root, inside.LOG), "ab") as f:
            f.write(b'ed": true}\n')
        rows, end = inside.read(self.root, offset)
        self.assertEqual(([r["id"] for r in rows], end > offset), ([2], True))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, inside.LOG)).st_mode), 0o600)

    def test_a_start_that_failed_replaces_its_own_line(self):
        inside.write(self.root, {"id": 7, "targets": ["a"], "opened": True})
        inside.write(self.root, {"id": 7, "targets": ["a"], "opened": False, "reason": "failed"})
        inside.write(self.root, {"id": 8, "targets": ["a"], "opened": True})
        rows, _ = inside.read(self.root)
        self.assertEqual([(r["id"], r["opened"]) for r in rows], [(7, False), (8, True)])
        self.assertEqual(inside.read(os.path.join(self.root, "missing")), ([], 0))


class Hook(Fixture):
    """inside.py as GLib and $BROWSER run it."""
    def run_hook(self, config, *arguments):
        with open(os.path.join(self.root, inside.CONFIG), "w") as f:
            json.dump(config, f)
        return subprocess.run([sys.executable, "-I", "-B", str(HERE / "inside.py"), self.root, *arguments],
                              env={"PATH": "/usr/bin:/bin", "DISPLAY": ":343"}, capture_output=True, text=True, timeout=20)

    def test_the_program_is_started_with_its_arguments_and_the_request_is_written_down(self):
        out = os.path.join(self.tmp.name, "ran")
        viewer = program(self.bin, "docview", f"#!/bin/sh\necho \"$@\" > {out}\n")
        done = self.run_hook({"mode": "gui"}, "--", viewer, "/tmp/a b.pdf")
        self.assertEqual((done.returncode, Path(out).read_text()), (0, "/tmp/a b.pdf\n"), done.stderr)
        rows, _ = inside.read(self.root)
        self.assertEqual([(r["opened"], r["program"], r["targets"]) for r in rows], [(True, "docview", ["/tmp/a b.pdf"])])

    def test_a_browser_is_started_with_the_private_profile(self):
        out = os.path.join(self.tmp.name, "ran")
        chrome = program(self.bin, "google-chrome-stable", f"#!/bin/sh\nfor a in \"$@\"; do echo \"$a\"; done > {out}\n")
        done = self.run_hook({"mode": "gui", "browser": chrome, "browser_flags": ["--disable-sync"]}, "--browser", "--", "https://a.example/")
        self.assertEqual(done.returncode, 0, done.stderr)
        got = Path(out).read_text().split("\n")
        self.assertIn("--user-data-dir=" + os.path.join(self.root, "browser", "chrome"), got)
        self.assertIn("--disable-sync", got)
        self.assertIn("https://a.example/", got)

    def test_a_terminal_sandbox_only_writes_it_down(self):
        out = os.path.join(self.tmp.name, "ran")
        viewer = program(self.bin, "docview", f"#!/bin/sh\necho ran > {out}\n")
        done = self.run_hook({"mode": "terminal"}, "--", viewer, "https://a.example/")
        self.assertEqual((done.returncode, os.path.exists(out)), (0, False))
        self.assertEqual([(r["opened"], r["reason"]) for r in inside.read(self.root)[0]], [(False, "terminal")])

    def test_a_program_that_cannot_start_is_written_down_as_failed(self):
        done = self.run_hook({"mode": "gui"}, "--", os.path.join(self.bin, "gone"), "/tmp/a.pdf")
        self.assertEqual(done.returncode, 1)
        self.assertEqual([(r["opened"], r["reason"]) for r in inside.read(self.root)[0]], [(False, "failed")])

    def test_a_call_without_a_command_is_refused(self):
        self.assertEqual(self.run_hook({"mode": "gui"}, "--").returncode, 2)
        self.assertEqual(self.run_hook({"mode": "gui"}, "x").returncode, 2)


class Server(Fixture):
    """The server's side: what the sandboxed program is given, and what the result says."""
    def setUp(self):
        super().setUp()
        armed = patch.object(m, "arm_roll", lambda box: None)       # a made-up screen: nothing to record
        armed.start()
        self.addCleanup(armed.stop)

    def test_private_launch_uses_gnome_handler_on_branded_desktops(self):
        box = types.SimpleNamespace(root=self.root, display=19, bus="private")
        for value, expected in [("ubuntu:GNOME", "GNOME:ubuntu"), ("GNOME", "GNOME"), ("KDE", "KDE")]:
            with patch.object(m, "base_env", return_value={"XDG_CURRENT_DESKTOP": value}):
                self.assertEqual(m.gui_env(box, {})["XDG_CURRENT_DESKTOP"], expected)
                self.assertEqual(m.base_env()["XDG_CURRENT_DESKTOP"], value)
                with patch.object(box, "bus", "user"):
                    self.assertEqual(m.gui_env(box, {})["XDG_CURRENT_DESKTOP"], value)

    def box(self, gui=True, command=("/usr/bin/wechat",), windows=()):
        box = types.SimpleNamespace(root=self.root, gui=gui, command=list(command), bus="private", opened_offset=0,
                                    known_windows=set(), shown=list(windows))
        box.windows = lambda: [{"window": w} for w in box.shown]
        return box

    def test_the_program_is_pointed_at_the_hook_and_given_a_browser_profile_of_its_own(self):
        box, env = self.box(), {}
        m.Sandbox._keep_inside(box, env, "user")
        self.assertEqual(env, {"GIO_LAUNCH_DESKTOP": os.path.join(self.root, "bin", "gio-launch-desktop"),
                               "BROWSER": os.path.join(self.root, "bin", "browser"),
                               "CHROME_USER_DATA_DIR": os.path.join(self.root, "browser", "chrome")})
        self.assertTrue(os.path.exists(os.path.join(self.root, "browser", "chrome", "First Run")))
        for name, switch in (("gio-launch-desktop", ""), ("browser", " --browser")):
            path = os.path.join(self.root, "bin", name)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
            self.assertEqual(Path(path).read_text().splitlines()[1],
                             f"exec {sys.executable} -I -B {HERE / 'inside.py'} {self.root}{switch} -- \"$@\"")
        config = json.loads(Path(self.root, inside.CONFIG).read_text())
        self.assertEqual({k: config[k] for k in ("mode", "bus", "profile", "app_family")},
                         {"mode": "gui", "bus": "private", "profile": "user", "app_family": None})

    def test_the_users_own_browser_as_the_app_keeps_its_profile(self):
        box, env = self.box(command=[self.chrome]), {}
        m.Sandbox._keep_inside(box, env, "user")
        self.assertNotIn("CHROME_USER_DATA_DIR", env)
        box, env = self.box(command=[self.chrome]), {}
        m.Sandbox._keep_inside(box, env, "isolated")
        self.assertIn("CHROME_USER_DATA_DIR", env)

    def test_a_terminal_sandbox_is_configured_to_start_nothing(self):
        box, env = self.box(gui=False, command=["htop"]), {}
        m.Sandbox._keep_inside(box, env)
        self.assertEqual(json.loads(Path(self.root, inside.CONFIG).read_text())["mode"], "terminal")
        self.assertIn("GIO_LAUNCH_DESKTOP", env)

    def test_the_result_names_what_was_opened_and_where_once(self):
        box = self.box(windows=[11])
        box.known_windows = {11}
        inside.write(self.root, {"id": 5, "targets": ["https://b23.tv/x"], "asked": "google-chrome-stable", "opened": True,
                                 "program": "google-chrome-stable", "how": "private_profile"})
        opened, waited = m.app_opened(box)
        self.assertFalse(waited)
        self.assertEqual(opened["items"], [{"target": "https://b23.tv/x", "shown_by": "google-chrome-stable",
                                            "where": "a window on this private screen",
                                            "profile": "private: none of the user's logins, bookmarks or history"}])
        self.assertIn("private screen", opened["next"])
        self.assertEqual(m.app_opened(box), (None, False))

    def test_a_click_waits_for_the_request_and_then_for_its_window(self):
        box = self.box(windows=[11])
        box.known_windows = {11}

        def later():
            time.sleep(0.3)
            inside.write(self.root, {"id": 5, "targets": ["https://a.example/"], "opened": True, "program": "chrome", "how": "private_profile"})
            time.sleep(0.6)
            box.shown.append(12)
        import threading
        threading.Thread(target=later, daemon=True).start()
        started = time.time()
        opened, waited = m.app_opened(box, started)
        self.assertTrue(waited)
        self.assertEqual(opened["items"][0]["target"], "https://a.example/")
        self.assertIn(12, box.shown)
        self.assertLess(time.time() - started, 3)

    def test_a_click_that_opens_nothing_waits_only_a_moment(self):
        box, started = self.box(), time.time()
        self.assertEqual(m.app_opened(box, started), (None, False))
        self.assertLess(time.time() - started, m.OPENED_GRACE + 0.5)

    def test_a_key_that_only_moves_something_is_not_waited_for(self):
        box, waits = self.box(), []
        with patch.object(m, "app_opened", lambda b, since=None: waits.append(since is not None) or (None, False)), \
                patch.object(m, "settle", return_value=True), patch.object(m, "may_play"), \
                patch.object(m, "read_control", return_value={"mode": "agent", "epoch": 0}):
            box.app = types.SimpleNamespace(poll=lambda: None)
            box.id = "s"
            for keys in (["Left"], ["Left", "KP_Up", "shift+End", "ctrl+Right", "Tab", "Escape"], ["Return"], ["space"], ["a"],
                         ["Left", "Return"], ["ctrl+t"], ["alt+Left"], ["super+Up"], ["F5"]):
                m.observation(box, {"screenshot": False}, {"keys": keys})
        self.assertEqual(waits, [False, False] + [True] * 8)

    def test_what_a_key_that_only_moves_opened_after_all_comes_with_the_next_answer(self):
        box = self.box(windows=[11])
        box.known_windows = {11}
        self.assertEqual(m.app_opened(box, None), (None, False))
        inside.write(self.root, {"id": 5, "targets": ["https://a.example/"], "opened": True, "program": "chrome", "how": "private_profile"})
        self.assertEqual(m.app_opened(box, None)[0]["items"][0]["target"], "https://a.example/")

    def test_what_was_not_opened_says_why(self):
        box = self.box(gui=False)
        inside.write(self.root, {"id": 5, "targets": ["https://auth.example/"], "asked": "google-chrome-stable", "opened": False, "reason": "terminal"})
        inside.write(self.root, {"id": 6, "targets": ["/tmp/a.pdf"], "asked": "docview", "opened": False, "reason": "runs_outside"})
        opened, _ = m.app_opened(box)
        self.assertEqual(opened["items"][0], {"target": "https://auth.example/", "opened": False,
                                              "why": "a terminal sandbox has no desktop to show it on; nothing was started"})
        self.assertEqual(opened["items"][1]["why"], "docview already runs on the user's own desktop and would have shown it there; nothing was started")
        self.assertIn("nothing was started", opened["next"])

    def test_a_sandbox_made_before_this_release_has_nothing_to_report(self):
        self.assertEqual(m.app_opened(types.SimpleNamespace(root=self.root, gui=True)), (None, False))


if __name__ == "__main__":
    unittest.main()
