"""「Blender 后台」 (blender_card.py, blender_host.py): Blender's background work for an agent as a card of its session. The
rules on stand-in job and scene-loop folders; the card itself on real X servers: run those with ./sealed.sh."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import blender_card  # noqa: E402
import blender_host  # noqa: E402
from testkit import sealed_only  # noqa: E402

SES = "ses_blenderwork01"


def png(path, colour, size=(64, 48)):
    from PIL import Image
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, colour).save(path)
    return str(path)


class Folders:
    """A blender data folder and a scene loop folder with work in them."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="blender-card-"))
        self.blender, self.mission, self.cards = self.tmp / "blender", self.tmp / "mission", self.tmp / "cards"
        for d in (self.blender / "ledger", self.blender / "jobs", self.mission, self.cards):
            d.mkdir(parents=True)
        self.procs = []

    def env(self):
        return {"OPENCODE_BLENDER_CARDS": str(self.cards), "OPENCODE_BLENDER_DATA": str(self.blender), "OPENCODE_BLENDER_MISSION": str(self.mission)}

    def sleeper(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.procs.append(p)
        return p.pid

    def job(self, job_id, kind, state, session=SES, started=None, ended=None, log="", output=None):
        d = self.blender / "jobs" / job_id
        d.mkdir(parents=True)
        (d / "log.txt").write_text(log)
        started = (time.time() if state == "RUNNING" else time.time() - 30) if started is None else started
        job = {"id": job_id, "kind": kind, "state": state, "pid": self.sleeper() if state == "RUNNING" else 1, "started": int(started * 1000),
               "log": str(d / "log.txt"), "output": output}
        if ended is not None:
            job["ended"] = int(ended * 1000)
        (d / "job.json").write_text(json.dumps(job))
        with open(self.blender / "ledger" / f"{session}.jsonl", "a") as f:
            f.write(json.dumps({"t": "x", "session": session, "tool": "blender_job", "op": "start", "job": job_id, "kind": kind}) + "\n")
        return d

    def close(self):
        for p in self.procs:
            p.kill()
        shutil.rmtree(self.tmp, True)


class Work(unittest.TestCase):
    def setUp(self):
        for cache in (blender_card._session_of, blender_card._ended, blender_card._looked):
            cache.clear()
        self.f = Folders()
        self.addCleanup(self.f.close)
        patcher = mock.patch.dict(os.environ, self.f.env())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_running_render_with_its_progress_and_a_finished_export_with_its_picture(self):
        self.f.job("job-r", "render", "RUNNING", log="Fra:1 Mem:12M | Sample 12/64\nFra:1 Mem:12M | Sample 13/64\n")
        out = self.f.tmp / "packages" / "job-e"
        png(out / "contact_sheet.png", (10, 200, 10))
        self.f.job("job-e", "export", "SUCCEEDED", started=time.time() - 50, ended=time.time() - 40, output=str(out))
        self.f.job("job-old", "render", "SUCCEEDED", started=time.time() - 9000, ended=time.time() - 8000)
        self.f.job("job-other", "audit", "RUNNING", session="ses_someoneelse1")
        work = blender_card.by_session()
        self.assertEqual(set(work), {SES, "ses_someoneelse1"})
        mine = work[SES]
        self.assertTrue(mine["running"])
        self.assertEqual([(i["id"], i["state"]) for i in mine["items"]], [("job-r", "running"), ("job-e", "succeeded")])
        self.assertEqual(mine["items"][0]["progress"], "第 13/64 次采样")
        self.assertEqual(mine["items"][0]["what"], "渲染")
        self.assertTrue(mine["picture"].endswith("contact_sheet.png"))

    def test_closing_keeps_existing_future_dated_work_closed_but_allows_new_work(self):
        info = {"closed_at": 1000, "closed_items": [["job", "job-old", 1001]]}
        self.assertFalse(blender_card.wanted(info, {"items": [{"source": "job", "id": "job-old", "started": 1001}]}))
        self.assertTrue(blender_card.wanted(info, {"items": [{"source": "job", "id": "job-new", "started": 1002}]}))
        self.assertTrue(blender_card.wanted(info, {"items": [{"source": "job", "id": "job-old", "started": 1002}]}))
        directory, _ = blender_card.prepare(SES)
        with mock.patch.object(blender_card, "by_session", return_value={SES: {"items": [
            {"source": "job", "id": "job-old", "started": 1001},
        ]}}):
            blender_card.mark_closed(directory, now=1000)
        info = blender_card.read_json(directory / "card.json")
        self.assertEqual(info["closed_items"], [["job", "job-old", 1001]])

    def test_a_close_after_work_was_enumerated_does_not_restart_the_old_card(self):
        directory, stale = blender_card.prepare(SES)
        item = {"source": "job", "id": "job-old", "started": 1001}
        work = {SES: {"items": [item], "picture": None, "running": True}}
        def prepare_then_close(*_args):
            blender_card.mark_closed(directory, now=1000)
            return directory, stale
        with mock.patch.object(blender_card, "by_session", return_value=work), \
                mock.patch.object(blender_card, "prepare", side_effect=prepare_then_close), \
                mock.patch.object(blender_card, "host_running", return_value=False), \
                mock.patch.object(blender_card, "start_host") as started:
            self.assertEqual(blender_card.keep(None, now=1000), [])
            started.assert_not_called()

    def test_the_close_snapshot_includes_more_than_the_eight_displayed_items(self):
        now = time.time()
        for i in range(10):
            self.f.job(f"job-{i}", "render", "RUNNING", started=now + 5)
        directory, _ = blender_card.prepare(SES)
        blender_card.mark_closed(directory, now=now)
        info = blender_card.read_json(directory / "card.json")
        self.assertEqual(len(info["closed_items"]), 10)
        self.assertFalse(blender_card.wanted(info, blender_card.by_session(now)[SES]))

    def test_close_waits_until_a_start_decision_releases_the_card_lock(self):
        import threading
        directory, _ = blender_card.prepare(SES)
        (directory / "work.json").write_text(json.dumps({"items": []}))
        entered, finished = threading.Event(), threading.Event()
        def close():
            entered.set()
            blender_card.mark_closed(directory)
            finished.set()
        with blender_card.card_lock(directory):
            thread = threading.Thread(target=close)
            thread.start()
            self.assertTrue(entered.wait(2))
            self.assertFalse(finished.wait(0.1))
        self.assertTrue(finished.wait(2))
        thread.join(2)
        self.assertIn("closed_at", blender_card.read_json(directory / "card.json"))

    def test_close_includes_the_last_shown_work_if_the_current_scan_misses_it(self):
        directory, _ = blender_card.prepare(SES)
        old = {"source": "job", "id": "shown", "started": 1001}
        (directory / "work.json").write_text(json.dumps({"items": [old]}))
        with mock.patch.object(blender_card, "by_session", return_value={}):
            blender_card.mark_closed(directory, now=1000)
        info = blender_card.read_json(directory / "card.json")
        self.assertFalse(blender_card.wanted(info, {"items": [old]}))

    def test_close_refuses_without_a_current_or_previous_work_snapshot(self):
        directory, _ = blender_card.prepare(SES)
        with mock.patch.object(blender_card, "by_session", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "cannot establish"):
                blender_card.mark_closed(directory)
        self.assertNotIn("closed_at", blender_card.read_json(directory / "card.json"))

    def test_a_busy_card_lock_has_a_bounded_wait(self):
        directory, _ = blender_card.prepare(SES)
        began = time.monotonic()
        with blender_card.card_lock(directory):
            with self.assertRaises(TimeoutError):
                with blender_card.card_lock(directory, timeout=0.1):
                    self.fail("a second owner acquired the lock")
        self.assertLess(time.monotonic() - began, 1.0)

    def test_resize_burst_before_close_does_not_queue_a_render_per_event(self):
        from types import SimpleNamespace
        from Xlib import X
        host = blender_host.Host.__new__(blender_host.Host)
        host.dir, host.protocols, host.delete = self.f.cards, 11, 12
        host.window, host.room = SimpleNamespace(id=21), (500, 500)
        queue = [SimpleNamespace(type=X.ConfigureNotify, window=host.window, width=w, height=600)
                 for w in range(600, 624)]
        queue += [SimpleNamespace(type=X.Expose, count=0), SimpleNamespace(type=X.ClientMessage, client_type=11, data=(32, [12]))]
        host.dst = mock.Mock()
        host.dst.pending_events.side_effect = lambda: len(queue)
        host.dst.next_event.side_effect = lambda: queue.pop(0)
        host.tell, host.read, host.paint = mock.Mock(), mock.Mock(), mock.Mock()
        with mock.patch.object(blender_card, "mark_closed") as mark:
            self.assertEqual(host.run(False), 0)
        mark.assert_called_once_with(host.dir)
        self.assertEqual(host.room, (623, 600))
        host.paint.assert_called_once_with(force=True)

    def test_a_close_that_cannot_be_recorded_keeps_the_host_open(self):
        from types import SimpleNamespace
        from Xlib import X
        host = blender_host.Host.__new__(blender_host.Host)
        host.dir, host.protocols, host.delete = self.f.cards, 11, 12
        event = SimpleNamespace(type=X.ClientMessage, client_type=11, data=(32, [12]))
        host.dst = mock.Mock()
        host.dst.pending_events.side_effect = [2, 2, 1]
        host.dst.next_event.side_effect = [event, event]
        host.tell, host.read, host.paint = mock.Mock(), mock.Mock(), mock.Mock()
        with mock.patch.object(blender_card, "mark_closed", side_effect=[TimeoutError("busy"), None]) as mark:
            self.assertEqual(host.run(False), 0)
        self.assertEqual(mark.call_count, 2, "the first failed close must not end the host")

    def test_a_long_running_job_stays_its_sessions_when_its_ledger_is_old(self):
        self.f.job("job-long", "render", "RUNNING", started=time.time() - 8 * 3600, log="Sample 900/4096\n")
        ledger = self.f.blender / "ledger" / f"{SES}.jsonl"
        old = time.time() - 7 * 3600
        os.utime(ledger, (old, old))
        work = blender_card.by_session()
        self.assertEqual([(i["id"], i["state"]) for i in work[SES]["items"]], [("job-long", "running")])

    def test_the_scene_loops_running_step_and_newest_look(self):
        folder = self.f.mission / SES
        (folder / "calls").mkdir(parents=True)
        (folder / "calls" / "slim-0003.log").write_text("Fra:1 Mem:3M\n")
        (folder / "child.json").write_text(json.dumps({"pid": self.f.sleeper(), "tag": "slim-0003", "op": "apply", "started": time.time() - 5}))
        png(folder / "looks" / "look-002.png", (200, 10, 10))
        work = blender_card.by_session()[SES]
        self.assertEqual(work["items"][0]["what"], "场景 · 编辑场景")
        self.assertEqual(work["items"][0]["progress"], "第 1 帧")
        self.assertTrue(work["picture"].endswith("look-002.png"))
        (folder / "notasession").mkdir()
        self.assertEqual(set(blender_card.by_session()), {SES})

    def test_a_card_the_user_closed_comes_again_only_for_work_started_after(self):
        directory, info = blender_card.prepare(SES)
        self.assertEqual((info["kind"], info["session"], info["title"]), ("blender", SES, "Blender 后台"))
        self.assertEqual(json.loads((directory / "control.json").read_text())["session"], SES)
        now = time.time()
        closed = {**info, "closed_at": now}
        self.assertFalse(blender_card.wanted(closed, {"items": [{"started": now - 10}]}))
        self.assertTrue(blender_card.wanted(closed, {"items": [{"started": now + 5}]}))
        self.assertTrue(blender_card.wanted(info, {"items": []}))

    def test_one_pass_writes_the_work_and_starts_one_host_per_session(self):
        self.f.job("job-r", "render", "RUNNING", log="Sample 1/8\n")
        started = []
        with mock.patch.object(blender_card, "start_host", side_effect=lambda o, d: started.append(d.name)), \
                mock.patch.object(blender_card, "host_running", return_value=False):
            self.assertEqual(blender_card.keep(None), [SES])
        directory = self.f.cards / blender_card.card_id(SES)
        self.assertEqual(started, [directory.name])
        self.assertEqual(json.loads((directory / "work.json").read_text())["items"][0]["id"], "job-r")
        with mock.patch.object(blender_card, "start_host", side_effect=AssertionError("twice")), \
                mock.patch.object(blender_card, "host_running", return_value=True):
            self.assertEqual(blender_card.keep(None), [])

    def test_a_session_whose_work_is_gone_is_shown_idle_not_running_forever(self):
        folder = self.f.mission / SES
        folder.mkdir(parents=True)
        pid = self.f.sleeper()
        (folder / "child.json").write_text(json.dumps({"pid": pid, "tag": "slim-0001", "op": "apply", "started": time.time()}))
        with mock.patch.object(blender_card, "start_host"), mock.patch.object(blender_card, "host_running", return_value=True):
            blender_card.keep(None)
            directory = self.f.cards / blender_card.card_id(SES)
            self.assertTrue(json.loads((directory / "work.json").read_text())["running"])
            (folder / "child.json").unlink()            # the step ended before any look: the session drops out of the list
            blender_card.keep(None)
        work = json.loads((directory / "work.json").read_text())
        self.assertEqual((work["running"], work["items"]), (False, []))

    def test_the_card_shows_the_picture_and_says_what_runs(self):
        from PIL import Image
        now = 1000.0
        work = {"running": True, "items": [
            {"what": "渲染", "state": "running", "started": now - 65, "progress": "第 3/8 次采样"},
            {"what": "导出", "state": "succeeded", "started": now - 200, "ended": now - 190}]}
        self.assertEqual(blender_host.line_of(work["items"][0], now)[1], "渲染 · 正在进行 · 第 3/8 次采样 · 1:05")
        self.assertEqual(blender_host.line_of(work["items"][1], now)[1], "导出 · 完成 · 用时 0:10 · 3 分钟前")
        self.assertEqual(blender_host.summary(work, now), "渲染 · 正在进行 · 第 3/8 次采样 · 1:05")
        canvas = blender_host.compose((600, 500), Image.new("RGB", (400, 300), (10, 200, 10)), work, blender_host.Fonts(), now)
        self.assertEqual(canvas.getpixel((300, 150)), (10, 200, 10))
        self.assertEqual(canvas.getpixel((2, 495)), blender_host.ROW_BG)

    def test_the_card_speaks_in_symbols(self):
        """Side-panel audit 2026-12-04 B1, B2: the picture across the whole width; a thin bar for what runs, a quiet mark with
        「上次」 and the time when nothing does, an amber mark for what failed, a calm symbol where no picture is yet."""
        import card_marks
        from PIL import Image
        now = 1000.0
        fonts = blender_host.Fonts()
        wide = Image.new("RGB", (800, 300), (10, 200, 10))
        running = {"running": True, "items": [{"what": "渲染", "state": "running", "started": now - 65, "progress": "第 3/8 次采样"}]}
        canvas = blender_host.compose((600, 500), wide, running, fonts, now)
        (w, h, x), top, list_h, row = blender_host.block((600, 500), wide.size, 1)
        self.assertEqual((w, x), (600, 0))
        self.assertEqual(canvas.getpixel((3, top + 100)), (10, 200, 10), "the picture fills the width")
        # picture and list together in the middle of the height: as much room above as under them
        self.assertLessEqual(abs(top - (500 - top - h - list_h)), 1)
        self.assertEqual(blender_host.block((600, 1200), wide.size, 0)[1], (1200 - 225) // 2, "no list: the picture alone in the middle")
        colours = set(canvas.getdata())
        self.assertIn(card_marks.LIVE, colours, "the thin bar of the work that runs")
        self.assertEqual(card_marks.fraction("第 3/8 次采样"), (0.375, "采样"))
        idle = blender_host.compose((600, 500), wide, {"running": False, "items": []}, fonts, now, last=now - 180)
        self.assertNotIn(card_marks.LIVE, set(idle.getdata()))
        self.assertEqual(card_marks.ago(180), "3 分钟前")
        failed = blender_host.compose((600, 500), wide, {"running": False, "items": [
            {"what": "渲染", "state": "failed", "started": now - 300, "ended": now - 120}]}, fonts, now)
        self.assertTrue(any(abs(r - 0xF5) < 12 and abs(g - 0x9E) < 12 and b < 60 for r, g, b in failed.getdata()), "an amber mark")
        # A row that comes or goes moves the block by half a row: never more than one row at once.
        self.assertLessEqual(abs(blender_host.block((600, 1200), wide.size, 2)[1] - blender_host.block((600, 1200), wide.size, 3)[1]),
                             card_marks.row_height(600))
        empty = blender_host.compose((600, 500), None, {"running": False, "items": []}, fonts, now)
        self.assertTrue(any(p == card_marks.QUIET for p in empty.crop((200, 150, 400, 300)).getdata()), "a calm symbol, no sentence")


@sealed_only
class BlenderCard(unittest.TestCase):
    """The card on real X servers: the feed's watcher finds the work, the card is the session's, its picture is the newest one."""

    @classmethod
    def setUpClass(cls):
        from testkit import Lab
        cls.f = Folders()
        cls.lab = Lab(env=cls.f.env())

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        cls.f.close()
        assert not errors, errors

    def card(self):
        return self.lab.card(blender_card.card_id(SES))

    def test_1_work_started_by_a_session_is_a_card_of_that_session_with_its_step_and_picture(self):
        out = self.f.tmp / "packages" / "job-e"
        png(out / "contact_sheet.png", (10, 200, 10), size=(400, 300))
        self.f.job("job-e", "export", "SUCCEEDED", started=time.time() - 20, ended=time.time() - 10, output=str(out))
        self.f.job("job-r", "render", "RUNNING", log="Fra:1 | Sample 5/32\n")
        card = self.lab.until(self.card, 20, "the Blender card")
        self.assertEqual((card["owner"], card["session"], card["title"], card["kind"]), ("agent", SES, "Blender 后台", "app"))
        # Its host says the window is ours before it shows: the first listing that has it says it is a viewer (reviewer of PR 88).
        self.assertTrue(card.get("viewer"), card)
        card = self.lab.until(lambda: (self.card() or {}).get("step") and self.card(), 10, "its step")
        self.assertEqual(card["step"]["text"], "渲染 · 正在进行 · 第 5/32 次采样 · " + card["step"]["text"].rsplit(" · ", 1)[1])

        def green():
            _, picture = self.lab.picture(card["id"])
            r, g, b = picture.getpixel((picture.width // 2, picture.height // 4))
            return g > 140 and r < 80
        self.lab.until(green, 15, "the newest picture in the card")

    def test_1b_it_is_a_viewer_and_takes_the_panels_size(self):
        """Side-panel audit 2026-12-04 B1, B8: our own viewer window takes the side panel's size (an agent's program does not), and
        says which picture file it shows."""
        card = self.lab.until(self.card, 20, "the Blender card")
        self.assertTrue(card.get("viewer"), card)
        answer = self.lab.ask(op="resize", card=card["id"], width=720, height=540)
        self.assertTrue(answer.get("ok"), answer)
        self.lab.until(lambda: (self.card() or {}).get("size") == [720, 540], 10, "the viewer at the panel's size")
        # The host says it drew it at that size (the feed gives a picture of it only then).
        self.lab.until(lambda: blender_card.read_json(self.f.cards / blender_card.card_id(SES) / "host.json").get("drawn") == [720, 540], 10,
                       "the host's word that it drew it at 720 x 540")
        picture = self.lab.until(lambda: (self.card() or {}).get("picture"), 10, "the picture it shows")
        self.assertTrue(picture["path"].endswith(".png") and len(picture["sha256"]) == 64, picture)

        def drawn_anew():
            _, frame = self.lab.picture(card["id"])
            # a 4:3 picture at 720 x 540 with two rows under it: as high as the rows leave, from x = 46 to 673
            left, right = frame.getpixel((60, frame.height // 3)), frame.getpixel((frame.width - 60, frame.height // 3))
            return frame.width >= 700 and all(g > 140 and r < 80 for r, g, b in (left, right))
        self.lab.until(drawn_anew, 15, "the picture drawn anew for the new size")

    def test_2_closed_by_the_user_it_stays_closed_until_new_work_starts(self):
        directory = self.f.cards / blender_card.card_id(SES)
        host = self.lab.until(lambda: blender_card.read_json(directory / "host.json"), 20, "the host")
        from Xlib import display, protocol, X
        d = display.Display(self.lab.host)
        try:
            w = d.create_resource_object("window", host["windows"][0])
            protocols, delete = d.intern_atom("WM_PROTOCOLS"), d.intern_atom("WM_DELETE_WINDOW")
            w.send_event(protocol.event.ClientMessage(window=w, client_type=protocols, data=(32, [delete, X.CurrentTime, 0, 0, 0])))
            d.sync()  # the server has accepted the close before the sender disconnects
        finally:
            d.close()
        self.lab.until(lambda: self.card() is None, 15, "the card closed")
        self.assertIn("closed_at", blender_card.read_json(directory / "card.json"))
        time.sleep(5)
        self.assertIsNone(self.card(), "the work it showed does not open it again")
        self.f.job("job-n", "audit", "RUNNING", started=time.time() + 10)
        self.lab.until(self.card, 20, "the card back for new work")

    def test_3_closed_in_the_side_panel_its_running_work_ends(self):
        """2026-11-30, the user: "侧栏关闭就是关闭": closing the card ends the session's running Blender work."""
        card = self.lab.until(self.card, 20, "the card")
        with mock.patch.dict(os.environ, self.f.env()):
            self.assertTrue(blender_card.running_work(SES))
            answer = self.lab.ask(op="close", card=card["id"])
            self.assertEqual((answer["closed"], answer["ended"]), (True, True), answer)
            self.assertEqual(blender_card.running_work(SES), [])
        time.sleep(3)
        self.assertIsNone(self.card(), "the work it showed ended: nothing opens it again")



class DrawnAfterSync(unittest.TestCase):
    """Reviewer of PR 88, N7: the host says it drew a size (host.json "drawn") only after the X server ran its drawing: card_marks.put
    ends with a round trip (sync), not a flush that only hands the bytes to the socket."""

    def test_sync_before_drawn(self):
        import tempfile
        from PIL import Image
        calls = []

        class Pixmap:
            def create_gc(self):
                return type("Gc", (), {"free": lambda _: calls.append("gc.free")})()

            def put_image(self, *a):
                calls.append("put_image")

            def free(self):
                calls.append("pixmap.free")

        class Window:
            id = 111

            def create_pixmap(self, w, h, depth):
                return Pixmap()

            def copy_area(self, *a):
                calls.append("copy_area")

        class Display:
            def screen(self):
                return type("Screen", (), {"root_depth": 24})()

            def flush(self):
                calls.append("flush")

            def sync(self):
                calls.append("sync")

        with tempfile.TemporaryDirectory() as tmp:
            host = blender_host.Host.__new__(blender_host.Host)
            host.dir, host.dst, host.window = Path(tmp), Display(), Window()
            host.room, host.picture, host.work, host.last, host.top, host.digest = (320, 240), Image.new("RGB", (64, 48), (10, 200, 10)), {}, None, None, None
            host.fonts, host.drawn_size = blender_host.Fonts(), None
            written = blender_card.write_json

            def write(path, value):
                if Path(path).name == "host.json" and "drawn" in value:
                    calls.append("drawn")
                return written(path, value)
            with mock.patch.object(blender_card, "write_json", side_effect=write):
                host.paint(force=True)
            self.assertIn("drawn", calls)
            self.assertIn("sync", calls[:calls.index("drawn")], calls)
            self.assertLess(calls.index("copy_area"), calls.index("sync"), calls)

if __name__ == "__main__":
    unittest.main()
