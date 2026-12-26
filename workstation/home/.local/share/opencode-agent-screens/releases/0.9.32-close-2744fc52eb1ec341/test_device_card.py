"""Android devices an agent reaches with adb as cards of its session's side panel (device_card.py, device_host.py), and
windows an agent's command opens on the agent screen as cards of that session (started_by.py, cards.py). The rules without
X servers; the cards on real X servers with a stand-in adb: run those with ./sealed.sh."""
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import device_card  # noqa: E402
import device_host  # noqa: E402
import started_by  # noqa: E402
from testkit import sealed_only  # noqa: E402


class Reading(unittest.TestCase):
    """What a command says about devices and what it does there."""

    def test_the_devices_it_names_also_through_a_variable(self):
        self.assertEqual(device_card.serials_in('A="adb -s emulator-5554"; $A shell input tap 219 300'), ["emulator-5554"])
        self.assertEqual(device_card.serials_in("adb -s 192.0.2.10:5555 shell screencap -p > a.png"), ["192.0.2.10:5555"])
        self.assertEqual(device_card.serials_in("ANDROID_SERIAL=R58M123 adb shell ls"), ["R58M123"])
        self.assertEqual(device_card.serials_in("adb --serial=emulator-5556 logcat -d"), ["emulator-5556"])
        self.assertEqual(device_card.serials_in("adb devices"), [])
        self.assertEqual(device_card.serials_in("adb -s 'x; rm -rf ~' shell"), [])

    def test_it_names_adb(self):
        self.assertTrue(device_card.names_adb("~/.local/bin/adb devices"))
        self.assertTrue(device_card.names_adb('A="adb -s e"; $A shell'))
        self.assertFalse(device_card.names_adb("cat badb adbook"))

    def test_the_steps_in_words_with_the_place_of_a_tap(self):
        found = device_card.steps("adb -s e shell input tap 219 300; sleep 1; adb -s e exec-out screencap -p > a.png")
        self.assertEqual(found, [{"op": "点按 (219, 300)", "tap": [219, 300]}, {"op": "截屏"}])
        self.assertEqual(device_card.step_line(found), "点按 (219, 300) · 截屏")
        swipe = device_card.steps("adb shell input touchscreen swipe 10 200 10 40 300")
        self.assertEqual(swipe, [{"op": "滑动 (10, 200) → (10, 40)", "swipe": [10, 200, 10, 40]}])
        self.assertEqual(device_card.steps("adb shell input keyevent KEYCODE_BACK")[0]["op"], "按键 返回")
        self.assertEqual(device_card.steps("adb shell input text 'my password'"), [{"op": "输入文字"}])
        self.assertEqual(device_card.steps("adb shell am instrument -w -e script 'd,219,300;u' com.example.wvtest/.Touch")[0]["op"],
                         "运行测试 com.example.wvtest/.Touch")
        self.assertEqual(device_card.steps("adb install -r app/build/outputs/apk/debug/app-debug.apk")[0]["op"], "安装 app-debug.apk")
        self.assertEqual(device_card.steps("adb shell am start -n com.example.watchvideo/.Main")[0]["op"], "打开 com.example.watchvideo/.Main")
        self.assertEqual(device_card.steps("adb devices")[0]["op"], "adb 命令")
        many = device_card.steps("adb shell input tap 1 2; adb shell screencap; adb logcat -d; adb shell dumpsys activity")
        self.assertEqual(device_card.step_line(many), "点按 (1, 2) · 截屏 等 4 步")

    def test_an_emulators_window_by_its_title(self):
        self.assertEqual(device_card.serial_of_window("Android Emulator - ocw_round:5554"), "emulator-5554")
        self.assertIsNone(device_card.serial_of_window("Extended Controls - ocw_round:5554"))
        self.assertIsNone(device_card.serial_of_window("Android Emulator"))


class Folder(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="device-card-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_the_card_belongs_to_the_session_of_the_latest_command(self):
        with mock.patch.object(device_card, "describe", return_value=("Galaxy Watch8 · 手表", "Android 手表")) as described:
            directory, info = device_card.prepare("192.0.2.10:5555", "ses_aaaaaaaa", self.tmp)
            self.assertEqual((info["kind"], info["title"], info["session"]), ("device", "Galaxy Watch8 · 手表", "ses_aaaaaaaa"))
            self.assertEqual(directory.name, device_card.card_id("192.0.2.10:5555"))
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            device_card.prepare("192.0.2.10:5555", "ses_bbbbbbbb", self.tmp)
            self.assertEqual(described.call_count, 1, "the device is asked once")
        info = json.loads((directory / "card.json").read_text())
        self.assertEqual(info["session"], "ses_bbbbbbbb")
        self.assertEqual(json.loads((directory / "control.json").read_text())["mode"], "agent")

    def test_the_step_is_written_for_the_card(self):
        directory = self.tmp / "device-x"
        directory.mkdir()
        record = device_card.note_step(directory, device_card.steps("adb shell input tap 5 6"), now=100.0)
        self.assertEqual(record, {"op": "点按 (5, 6)", "ts": 100.0, "tap": [5, 6]})
        self.assertEqual(json.loads((directory / "activity.json").read_text()), record)

    def test_the_request_is_checked_and_a_command_without_adb_is_nothing(self):
        self.assertEqual(device_card.handle({"command": 3}, None)["error"], "BAD_COMMAND")
        self.assertEqual(device_card.handle({"command": "adb devices", "session": "x; rm"}, None)["error"], "BAD_SESSION")
        self.assertEqual(device_card.handle({"command": "ls", "session": "ses_aaaaaaaa"}, None), {"ok": True, "cards": []})

    def test_the_devices_named_that_are_there_else_every_device(self):
        seen = []
        with mock.patch.object(device_card, "attached", return_value=["emulator-5554", "w:5555"]), \
                mock.patch.object(device_card, "ensure", side_effect=lambda o, s, ses, f, r=None: seen.append(s) or s):
            device_card.handle({"command": "adb -s emulator-5554 shell input tap 1 2", "session": "ses_aaaaaaaa"}, None)
            device_card.handle({"command": "adb shell screencap", "session": "ses_aaaaaaaa"}, None)
            answer = device_card.handle({"command": "adb -s gone:1 shell ls", "session": "ses_aaaaaaaa"}, None)
        self.assertEqual(seen, ["emulator-5554", "emulator-5554", "w:5555"])
        self.assertEqual(answer["cards"], [])


class CodexOn69(unittest.TestCase):
    """What the review of #69 found: a device another session takes over goes with it, "show touches" comes back also
    where no host ran, and the user's input reaches the device in the order it was given."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="device-codex-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(device_card, "describe", return_value=("W · 手表", "Android 手表"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_holder_session_goes_with_the_session_that_works_the_device_unless_the_user_holds_it(self):
        directory, _ = device_card.prepare("emulator-5554", "ses_aaaaaaaa", self.tmp)
        self.assertEqual(device_card.read_json(directory / "control.json")["session"], "ses_aaaaaaaa")
        device_card.prepare("emulator-5554", "ses_bbbbbbbb", self.tmp)
        control = device_card.read_json(directory / "control.json")
        self.assertEqual((control["session"], control["mode"]), ("ses_bbbbbbbb", "agent"))
        device_card.write_json(directory / "control.json", {**control, "mode": "human", "session": "ses_bbbbbbbb"})
        device_card.prepare("emulator-5554", "ses_cccccccc", self.tmp)
        self.assertEqual(device_card.read_json(directory / "control.json")["session"], "ses_bbbbbbbb", "the user's hold stays")

    def test_show_touches_comes_back_when_nothing_shows_the_device_and_waits_while_it_is_away(self):
        directory, _ = device_card.prepare("emulator-5554", "ses_aaaaaaaa", self.tmp)
        info = device_card.read_json(directory / "card.json")
        device_card.write_json(directory / "card.json", {**info, "touches_before": "0"})
        put = []
        with mock.patch.object(device_card, "show_touches", side_effect=lambda s, on, b=None: put.append((s, on, b)) or True), \
                mock.patch.object(device_card, "shown", return_value=True):
            self.assertEqual(device_card.tidy(None, self.tmp, ready=["emulator-5554"]), [])
        with mock.patch.object(device_card, "show_touches", return_value=False), mock.patch.object(device_card, "shown", return_value=False):
            self.assertEqual(device_card.tidy(None, self.tmp, ready=["emulator-5554"]), [], "not put back: kept")
            self.assertIn("touches_before", device_card.read_json(directory / "card.json"))
        with mock.patch.object(device_card, "show_touches", side_effect=lambda s, on, b=None: put.append((s, on, b)) or True), \
                mock.patch.object(device_card, "shown", return_value=False):
            self.assertEqual(device_card.tidy(None, self.tmp, ready=[]), [], "away: kept for later")
            self.assertIn("touches_before", device_card.read_json(directory / "card.json"))
            self.assertEqual(device_card.tidy(None, self.tmp, ready=["emulator-5554"]), ["emulator-5554"])
        self.assertEqual(put, [("emulator-5554", False, "0")])
        self.assertNotIn("touches_before", device_card.read_json(directory / "card.json"))

    def test_a_host_that_cannot_put_show_touches_back_keeps_the_saved_value(self):
        directory, _ = device_card.prepare("w:5555", "ses_aaaaaaaa", self.tmp)
        info = device_card.read_json(directory / "card.json")
        device_card.write_json(directory / "card.json", {**info, "touches_before": "0"})
        host = device_host.Host.__new__(device_host.Host)
        import queue
        host.serial, host.dir, host.inputs, host.window, host.dst = "w:5555", directory, queue.Queue(), mock.Mock(), mock.Mock()
        with mock.patch.object(device_card, "adb", return_value=(1, "")):
            host.close()
        self.assertEqual(device_card.read_json(directory / "card.json")["touches_before"], "0")
        with mock.patch.object(device_card, "adb", return_value=(0, "")):
            host.close()
        self.assertNotIn("touches_before", device_card.read_json(directory / "card.json"))

    def test_only_the_device_hosts_window_waits_for_a_fresh_picture(self):
        directory, _ = device_card.prepare("w:5555", "ses_aaaaaaaa", self.tmp)
        device_card.write_json(directory / "host.json", {"windows": [77]})
        card = mock.Mock(info={"kind": "device"}, dir=str(directory), wid=77)
        self.assertTrue(device_card.hosted(card))
        card.wid = 78                       # an emulator's own window with the same card directory
        self.assertFalse(device_card.hosted(card))
        self.assertFalse(device_card.hosted(mock.Mock(info={"kind": "blender"}, dir=str(directory), wid=77)))

    def test_an_unwatched_card_takes_stills_and_never_starts_the_video(self):
        screen = device_host.Screen("w:5555", self.tmp)
        with mock.patch.object(device_host.card_watch, "watched", return_value=False), \
                mock.patch.object(device_host.Screen, "record", side_effect=AssertionError("video while nobody looks")), \
                mock.patch.object(device_host.Screen, "poll_for", side_effect=lambda seconds: screen.stopped.set()) as polled:
            screen.run()
        self.assertEqual(polled.call_count, 1)

    def test_a_static_screen_is_fresh_while_the_video_runs_and_a_still_by_its_time(self):
        host = device_host.Host.__new__(device_host.Host)
        host.dir, host.stamped = self.tmp, 0.0
        host.screen = device_host.Screen("w:5555", self.tmp)
        stamped = []
        with mock.patch.object(device_host.card_watch, "stamp_refresh", side_effect=lambda d, at: stamped.append(at)):
            host.screen.streaming, host.screen.at = True, 100.0          # the last frame came long ago: nothing changed since
            host.stamp(200.0)
            host.stamp(200.1)                                           # within REFRESH_STAMP: not again
            host.stamp(201.0)
            host.screen.streaming, host.screen.at = False, 300.0         # a still
            host.stamp(305.0)
            host.stamp(306.0)                                           # the same still: not again
        self.assertEqual(stamped, [200.0 - device_host.STREAM_LAG, 201.0 - device_host.STREAM_LAG, 300.0])

    def test_a_gesture_the_feed_called_off_sends_the_device_nothing(self):
        """Codex review screens2, 5: a drag tied to a still whose end changed while the button was down is called off by
        telling the host to forget the gesture, right before the button comes up: no Back, no tap, no long press. The
        host says it can be told so (host.json), else such a drag is refused before it starts (card_input.on_still)."""
        import queue
        from Xlib import X

        def run(*events):
            host = device_host.Host.__new__(device_host.Host)
            host.inputs, host.window, host.room, host.down = queue.Queue(), mock.Mock(id=5), (400, 800), None
            host.protocols, host.delete, host.gesture, host.call_off = 101, 102, 103, 104
            host.screen = mock.Mock(gone_since=None, size=(400, 800), streaming=False)
            host.screen.changed.is_set.return_value = False
            host.drawn = time.monotonic() + 60
            host.tell = host.read = host.paint = host.stamp = lambda *a, **k: None
            queued = [*events, mock.Mock(type=X.DestroyNotify, window=mock.Mock(id=5))]
            host.dst = mock.Mock(pending_events=lambda: len(queued), next_event=lambda: queued.pop(0), fileno=lambda: -1)
            self.assertEqual(host.run([]), 0)
            sent = []
            while not host.inputs.empty():
                sent.append(host.inputs.get())
            return sent
        press = mock.Mock(type=X.ButtonPress, detail=1, event_x=100, event_y=100)
        release = mock.Mock(type=X.ButtonRelease, detail=1, event_x=100, event_y=100)
        off = mock.Mock(type=X.ClientMessage, client_type=103, data=(32, [104, 0, 0, 0, 0]))
        self.assertEqual(len(run(press, release)), 1)                   # a tap, as it would have been
        self.assertEqual(run(press, off, release), [])                  # called off: nothing at all
        directory, _ = device_card.prepare("w:5555", "ses_aaaaaaaa", self.tmp)
        device_card.write_json(directory / "host.json", {"windows": [77], "calls_off": True})
        self.assertTrue(device_card.calls_off(mock.Mock(dir=str(directory))))
        device_card.write_json(directory / "host.json", {"windows": [77]})
        self.assertFalse(device_card.calls_off(mock.Mock(dir=str(directory))))

    def test_the_users_input_reaches_the_device_in_its_order_even_when_a_call_is_slow(self):
        import queue
        import threading
        done = []

        def slow(serial, *args):
            if not done:
                time.sleep(0.3)             # the first call (the typed text) takes longest
            done.append(args[-1])
            return 0, ""
        host = device_host.Host.__new__(device_host.Host)
        host.serial, host.inputs = "emulator-5554", queue.Queue()
        with mock.patch.object(device_card, "adb", side_effect=slow):
            worker = threading.Thread(target=host.sending)
            worker.start()
            host.send("text", "hello")
            host.send("keyevent", "66")
            host.send("tap", "1", "2")
            host.inputs.put(None)
            worker.join(5)
        self.assertEqual(done, ["hello", "66", "2"])


class StartedBy(unittest.TestCase):
    def test_a_program_started_by_an_agent_command_and_its_child_name_the_session(self):
        script = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); print(p.pid, flush=True); time.sleep(30)"
        env = {**os.environ, "OPENCODE_SESSION_ID": "ses_shell123456"}
        parent = subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(parent.kill)
        child = int(parent.stdout.readline())
        self.addCleanup(lambda: os.kill(child, signal.SIGKILL))
        self.assertEqual(started_by.session_of(parent.pid), "ses_shell123456")
        self.assertEqual(started_by.session_of(child), "ses_shell123456")
        cache = started_by.Cache()
        self.assertEqual(cache(child), "ses_shell123456")

    def test_a_program_of_no_session_and_a_bad_value_are_none(self):
        env = {k: v for k, v in os.environ.items() if k != "OPENCODE_SESSION_ID"}
        plain = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env)
        self.addCleanup(plain.kill)
        self.assertIsNone(started_by.session_of(plain.pid, depth=1))
        bad = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env={**env, "OPENCODE_SESSION_ID": "x;rm"})
        self.addCleanup(bad.kill)
        self.assertIsNone(started_by.session_of(bad.pid))
        self.assertIsNone(started_by.Cache()(None))


class Drawing(unittest.TestCase):
    def test_a_point_of_the_window_is_the_same_point_of_the_device_and_back(self):
        room, size = (520, 640), (438, 438)
        w, h, x, y = device_host.place(size, room)
        self.assertEqual(device_host.to_device((x, y), size, room), (0, 0))
        self.assertIsNone(device_host.to_device((x - 2, y), size, room))
        middle = device_host.to_device((x + w // 2, y + h // 2), size, room)
        self.assertTrue(all(abs(a - b) <= 2 for a, b in zip(middle, (219, 219))), middle)
        back = device_host.to_window((219, 219), size, room)
        self.assertTrue(abs(back[0] - (x + w / 2)) < 2 and abs(back[1] - (y + h / 2)) < 2)

    def test_typed_text_reaches_the_devices_shell_as_text(self):
        self.assertEqual(device_host.remote_text("a"), "a")
        self.assertEqual(device_host.remote_text("'"), "''\"'\"''")
        self.assertEqual(device_host.remote_text(";"), "';'")
        self.assertEqual(device_host.remote_text("&"), "'&'")
        self.assertEqual(device_host.remote_text(" "), "%s")
        import shlex
        for typed in ("'", ";", "&", "$HOME", "a b"):
            self.assertEqual(shlex.split(device_host.remote_text(typed)), [typed.replace(" ", "%s")], "one word, as typed")

    def test_a_big_screen_is_recorded_smaller(self):
        self.assertIsNone(device_host.recorded_size((438, 438)))
        self.assertEqual(device_host.recorded_size((1080, 2400)), (320, 720))

    def test_the_bar_says_what_the_agent_does_now_and_a_moment_after(self):
        info = {"title": "Galaxy Watch8 · 手表"}
        now = 1000.0
        self.assertEqual(device_host.lines(info, {"op": "点按 (1, 2)", "ts": now - 1}, now, "", False),
                         ("Galaxy Watch8 · 手表", "Agent 正在：点按 (1, 2)", True))
        self.assertEqual(device_host.lines(info, {"op": "截屏", "ts": now - 10}, now, "", False)[1:], ("Agent 刚才：截屏", False))
        self.assertIn("每一步都会显示在这里", device_host.lines(info, {"op": "截屏", "ts": now - 60}, now, "", False)[1])
        self.assertEqual(device_host.lines(info, {}, now, "设备没有连着", False)[1], "设备没有连着")

    def test_the_picture_has_the_device_the_ring_where_it_tapped_and_the_bar(self):
        from PIL import Image
        frame = Image.new("RGB", (200, 200), (20, 160, 60))
        room = (300, 380)
        fonts = device_host.Fonts()
        now = 50.0
        canvas = device_host.compose(room, frame, (200, 200), {"title": "t"}, {"op": "点按 (100, 100)", "ts": now, "tap": [100, 100]},
                                     "", False, fonts, now=now)
        w, h, x, y = device_host.place((200, 200), room)
        self.assertEqual(canvas.getpixel((x + 5, y + 5))[:3], (20, 160, 60))
        cx, cy = device_host.to_window((100, 100), (200, 200), room)
        ring = [canvas.getpixel((round(cx + dx), round(cy))) for dx in range(-30, 31)]
        self.assertIn(device_host.RING, ring, "a ring where the agent tapped")
        bar = canvas.getpixel((2, device_host.layout(room, (200, 200))[1] + 2))     # the bar right under the picture
        self.assertEqual(bar, device_host.BAR_BG)
        # A device's picture with the bar right under it, the two in the middle of a tall window (the 2026-12-04 screens)
        tall = (300, 900)
        area, foot = device_host.layout(tall)                          # without a picture: the bar at the foot
        _, h, _, y = device_host.place((200, 200), tall)
        _, bar_top = device_host.layout(tall, (200, 200))
        above, under = y - device_host._pad(area), tall[1] - (bar_top + (tall[1] - foot))
        self.assertEqual(bar_top, y + h + device_host._pad(area), "the bar right under the picture")
        self.assertLessEqual(abs(above - under), 2, (above, under))
        watch = device_host.compose(room, frame, (200, 200), {"title": "t"}, {}, "", True, fonts, now=now)
        self.assertEqual(watch.getpixel((x + 1, y + 1)), device_host.BACKDROP, "a round watch face is round")


FAKE_ADB = r"""#!/bin/sh
# A stand-in adb: two devices, a 200x200 watch screen; what is asked of it is written to $FAKE_ADB_LOG
echo "$*" >> "$FAKE_ADB_LOG"
# An emulator asked to end (emu kill) is no longer listed
[ "$1" = devices ] && { printf 'List of devices attached\n'; [ -e "$FAKE_ADB_LOG.killed" ] || printf 'emulator-5554\tdevice\n'
                        printf 'fake:5555\tdevice\n'; exit 0; }
[ "$1" = -s ] && shift 2
case "$*" in
  "emu kill") touch "$FAKE_ADB_LOG.killed" ;;
  "emu avd name") printf 'testwatch\nOK\n' ;;
  "shell getprop ro.build.characteristics") echo "emulator,watch" ;;
  "shell getprop ro.product.model") echo "SM_L320" ;;
  "shell getprop ro.product.marketname") echo "" ;;
  "shell getprop ro.config.marketing_name") echo "" ;;
  "shell wm size") echo "Physical size: 200x200" ;;
  "shell settings get system show_touches") echo "0" ;;
  exec-out\ screenrecord*) exit 1 ;;
  "exec-out screencap -p") cat "$FAKE_SCREEN" ;;
  *) ;;
esac
exit 0
"""


@sealed_only
class DeviceCards(unittest.TestCase):
    """The cards on real X servers: the feed asked as the plugin asks it, a stand-in adb."""

    @classmethod
    def setUpClass(cls):
        from PIL import Image
        from testkit import Lab
        cls.bin = Path(tempfile.mkdtemp(prefix="fake-adb-"))
        (cls.bin / "adb").write_text(FAKE_ADB)
        (cls.bin / "adb").chmod(0o755)
        cls.log, cls.screen, cls.cards_root = cls.bin / "adb.log", cls.bin / "screen.png", Path(tempfile.mkdtemp(prefix="devices-"))
        buf = io.BytesIO()
        Image.new("RGB", (200, 200), (20, 160, 60)).save(buf, "PNG")
        cls.screen.write_bytes(buf.getvalue())
        cls.lab = Lab(env={"PATH": f"{cls.bin}:{os.environ['PATH']}", "FAKE_ADB_LOG": str(cls.log), "FAKE_SCREEN": str(cls.screen),
                           "OPENCODE_DEVICE_CARDS": str(cls.cards_root)})

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        shutil.rmtree(cls.bin, True)
        shutil.rmtree(cls.cards_root, True)
        assert not errors, errors

    def asked(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_1_a_watch_the_agent_uses_is_a_live_card_of_its_session_with_its_step(self):
        answer = self.lab.ask(op="device", session="ses_device12345", command="adb -s fake:5555 shell input tap 50 60")
        self.assertTrue(answer["ok"], answer)
        ident = device_card.card_id("fake:5555")
        self.assertEqual(answer["cards"], [ident])
        card = self.lab.until(lambda: self.lab.card(ident), 30, "the device's card")
        self.assertEqual((card["owner"], card["session"], card["title"]), ("agent", "ses_device12345", "SM-L320 · 手表"))
        self.assertEqual(card["step"]["text"], "点按 (50, 60)")
        self.lab.until(lambda: "-s fake:5555 shell settings put system show_touches 1" in self.asked(), 10, "show touches on")

        def green():
            _, picture = self.lab.picture(ident)
            r, g, b = picture.getpixel((picture.width // 2, picture.height // 3))
            return g > 120 and r < 80
        self.lab.until(green, 20, "the device's screen in the card")

    def test_2_what_the_user_does_in_it_reaches_the_device(self):
        ident = device_card.card_id("fake:5555")
        card = self.lab.until(lambda: self.lab.card(ident), 30, "the device's card")
        directory = self.cards_root / ident
        device_card.write_json(directory / "control.json", {"mode": "human", "by": "human-panel", "ts": time.time(), "epoch": 1})
        size = tuple(card["size"])
        w, h, x, y = device_host.place((200, 200), size)
        self.lab.ask(op="pointer", card=ident, x=x + w // 2, y=y + h // 2, action="click")
        self.lab.until(lambda: any(line.startswith("-s fake:5555 shell input tap ") for line in self.asked()), 10, "the tap")
        tap = next(line for line in self.asked() if line.startswith("-s fake:5555 shell input tap "))
        tx, ty = (int(v) for v in tap.split()[-2:])
        self.assertTrue(abs(tx - 100) <= 3 and abs(ty - 100) <= 3, tap)

    def test_3_when_its_host_ends_show_touches_is_as_it_was(self):
        directory = self.cards_root / device_card.card_id("fake:5555")
        host = self.lab.until(lambda: device_card.read_json(directory / "host.json"), 30, "the host")
        os.kill(host["pid"], signal.SIGTERM)
        self.lab.until(lambda: "-s fake:5555 shell settings put system show_touches 0" in self.asked(), 10, "show touches back")
        # The fake adb logs the request before it returns. Check the durable
        # acknowledgement after the host has finished restoring the setting.
        self.lab.until(lambda: not (directory / "host.json").exists(), 10, "the host has finished restoring touches")
        self.assertTrue((directory / "card.json").exists())
        self.assertNotIn("touches_before", device_card.read_json(directory / "card.json"))
        # Gone from the list and from the tiler's memory of its window (whose id the X server may give the next window:
        # "the tiler's word may be about the window that had the id before", cards.py)
        self.lab.until(lambda: self.lab.card(device_card.card_id("fake:5555")) is None and not any(
            str(c.get("session") or "").endswith(directory.name) for c in self.lab.stage().get("cards", [])), 15, "the card gone")

    def emulator(self):
        return next((c for c in self.lab.cards().values() if c.get("window_title") == "Android Emulator - testwatch:5554"), None)

    def test_4_an_emulators_own_window_is_its_card_and_a_window_an_agent_command_opened_is_its_sessions(self):
        self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "Android Emulator - testwatch:5554", "aa2222",
                        str(self.lab.tmp / "emu.log")], env={"OPENCODE_SESSION_ID": "ses_shellwindow1"})
        card = self.lab.until(self.emulator, 15, "the emulator's window")
        self.assertEqual((card["owner"], card["session"]), ("agent", "ses_shellwindow1"))
        self.lab.ask(op="device", session="ses_device12345", command="adb -s emulator-5554 shell screencap -p")
        ident = device_card.card_id("emulator-5554")
        self.lab.until(lambda: (self.emulator() or {}).get("session") == "ses_device12345", 15, "the window takes the card's session")
        card = self.emulator()
        self.assertEqual((card["title"], card["step"]["text"]), ("手表模拟器 · testwatch", "截屏"))
        time.sleep(1.5)
        self.assertIsNone(self.lab.card(ident), "no second card: the emulator's window shows it")
        self.assertFalse((self.cards_root / ident / "host.json").exists())

    def test_5_closing_an_emulators_window_card_ends_the_emulator(self):
        """2026-11-30, the user: closed in the side panel, the emulator ran on. Its window's program ends with its card."""
        proc = self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), "Android Emulator - testwatch:5556",
                               "aa2222", str(self.lab.tmp / "emu2.log"), "--linger"], env={"OPENCODE_SESSION_ID": "ses_shellwindow1"})
        card = self.lab.until(lambda: next((c for c in self.lab.cards().values()
                                            if c["window_title"] == "Android Emulator - testwatch:5556"), None), 15, "its window")
        answer = self.lab.ask(op="close", card=card["id"])
        self.assertEqual((answer["closed"], answer["ended"]), (True, True), answer)
        self.lab.until(lambda: proc.poll() is not None, 3, "the emulator ended")

    def test_6_closing_a_device_card_of_an_emulator_without_a_window_ends_the_emulator(self):
        for c in self.lab.cards().values():                 # test_4's window would show it: it goes first
            if c["window_title"].startswith("Android Emulator - testwatch:5554"):
                self.lab.ask(op="close", card=c["id"], force=True)
        ident = device_card.card_id("emulator-5554")
        self.lab.until(lambda: self.lab.ask(op="device", session="ses_device12345", command="adb -s emulator-5554 shell true")
                       and self.lab.card(ident), 30, "the emulator's device card", every=1.0)
        answer = self.lab.ask(op="close", card=ident)
        self.assertEqual((answer["closed"], answer["ended"]), (True, True), answer)
        self.assertIn("-s emulator-5554 emu kill", self.asked())
        self.lab.until(lambda: not (self.cards_root / ident / "host.json").exists(), 10, "its host ended")
        self.assertIsNone(self.lab.card(ident))


if __name__ == "__main__":
    unittest.main()
