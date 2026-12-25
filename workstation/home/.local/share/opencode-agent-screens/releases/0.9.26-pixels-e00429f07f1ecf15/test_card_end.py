"""Closing an agent's card ends what it shows (card_end.py, card_open.Opener.close_agent). The rules on processes of the test's
own; the cards on real X servers: run those with ./sealed.sh."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import blender_card  # noqa: E402
import card_end  # noqa: E402
from testkit import sealed_only  # noqa: E402
from test_blender_card import SES, Folders  # noqa: E402

PLAIN_ENV = {k: v for k, v in os.environ.items() if k != "OPENCODE_SESSION_ID"}


def sleeper(env=None, code="import time; time.sleep(120)", group=False):
    return subprocess.Popen([sys.executable, "-c", code], env=env if env is not None else PLAIN_ENV, start_new_session=group)



class CloseOwnership(unittest.TestCase):
    def test_the_last_window_can_change_during_close_and_force(self):
        from types import SimpleNamespace as N
        from card_open import Opener
        for force, closed in ((False, True), (True, False)):
            with self.subTest(force=force):
                original = N(id="old", kind="app", wid=1, window_frame=11, pid=123)
                other = N(id="new", kind="app", wid=2, window_frame=12, pid=123)
                deck = mock.Mock(lock=mock.MagicMock(), cards={"old": original})
                deck.find.return_value = original
                op = Opener(deck, None, None, None)
                op.close_and_wait = mock.Mock(return_value=closed)
                op.until_gone = mock.Mock(return_value=closed)

                def refresh():
                    deck.cards = {"new": other}
                    return True

                deck.refresh_for_close.side_effect = refresh
                def end(pid, start, **kwargs):
                    check = kwargs.get("before_signal")
                    return check() if check else True

                with mock.patch.object(card_end, "process_start", return_value=5), \
                        mock.patch.object(card_end, "endable", return_value=True), \
                        mock.patch.object(card_end, "end_process", side_effect=end):
                    self.assertFalse(op.close_program(original, force)["ended"])
                    deck.refresh_for_close.assert_called_once()

    def test_pid_is_discovered_even_when_the_window_already_has_a_session(self):
        import cards
        deck = cards.Deck.__new__(cards.Deck)
        deck.facts, deck.atoms, deck.d = {}, {}, mock.Mock()
        deck.d.create_resource_object.return_value.get_wm_class.return_value = ("term", "Terminal")
        deck.text, deck.follow, deck.client_pid = mock.Mock(return_value=None), mock.Mock(), mock.Mock(return_value=123)
        with mock.patch.object(cards, "window_pid", return_value=None):
            facts = deck.about_window(7)
            self.assertEqual(deck.session_for({"session": "fixed"}, False, facts, 7), "fixed")
            self.assertEqual(facts["pid"], 123)
            self.assertEqual(deck.about_window(7)["pid"], 123)
            deck.client_pid.assert_called_once_with(7)

    def test_unidentified_sibling_never_grants_permission_to_end_a_process(self):
        from types import SimpleNamespace as N
        from card_open import Opener
        card = N(id="old", kind="app", wid=0x400001, window_frame=11, pid=123)
        other = N(id="new", kind="app", wid=0x800002, window_frame=12, pid=None)
        deck = mock.Mock(lock=mock.MagicMock(), cards={"old": card}, client_pids={}, mask=0x1fffff)
        op = Opener(deck, None, None, None)
        op.close_and_wait = mock.Mock(return_value=True)
        with mock.patch.object(card_end, "process_start", return_value=5), \
                mock.patch.object(card_end, "endable", return_value=True), \
                mock.patch.object(card_end, "end_process") as end:
            op.close_program(card, False)
            guard = end.call_args.kwargs["before_signal"]
            deck.cards = {"new": other}
            self.assertFalse(guard())
            other.pid = 456
            self.assertTrue(guard())
            other.wid = 0x400002
            self.assertFalse(guard())
            deck.refresh_for_close.return_value = False
            deck.cards = {}
            self.assertFalse(guard())

    def test_each_signal_needs_a_current_decision_and_unchanged_process(self):
        for checks, calls in (([False], []), ([True, False], [signal.SIGTERM]),
                              ([True, True], [signal.SIGTERM, signal.SIGKILL])):
            with self.subTest(checks=checks), mock.patch.object(card_end, "running", return_value=True), \
                    mock.patch.object(card_end.os, "kill") as send, mock.patch.object(card_end.time, "monotonic",
                            side_effect=range(0, 1000, 10)):
                card_end.end_process(123, 5, wait=0, before_signal=mock.Mock(side_effect=checks))
                self.assertEqual(send.call_args_list, [mock.call(123, sig) for sig in calls])
        with mock.patch.object(card_end, "running", side_effect=[True, True, False]), \
                mock.patch.object(card_end.os, "kill") as send:
            self.assertTrue(card_end.end_process(123, 5, wait=0, before_signal=lambda: True))
            send.assert_not_called()

    def test_unavailable_or_outdated_window_scan_cannot_authorize_a_signal(self):
        import cards
        import threading
        deck = cards.Deck.__new__(cards.Deck)
        deck.lock = threading.Condition()
        deck.scanned_since, deck.stopping = time.monotonic() - 10, False
        deck.poke = mock.Mock()
        self.assertFalse(deck.refresh_for_close(timeout=0.01))
        deck.poke.side_effect = lambda: setattr(deck, "scanned_since", time.monotonic())
        self.assertTrue(deck.refresh_for_close(timeout=0.01))
        deck.stopping = True
        self.assertFalse(deck.refresh_for_close(timeout=0.01))


class Processes(unittest.TestCase):
    def setUp(self):
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def started(self, *a, **k):
        p = sleeper(*a, **k)
        self.procs.append(p)
        time.sleep(0.2)
        return p

    def test_only_a_program_an_agent_started_may_be_ended_and_never_this_one(self):
        agents = self.started({**PLAIN_ENV, "OPENCODE_SESSION_ID": "ses_closeends0001"})
        self.assertTrue(card_end.endable(agents.pid))
        self.assertFalse(card_end.endable(os.getpid()))
        self.assertFalse(card_end.endable(os.getppid()))
        self.assertFalse(card_end.endable(1))
        self.assertFalse(card_end.endable(None))
        if card_end.started_by.session_of(os.getpid()):
            self.skipTest("this test runs under an agent's command: every child of it is that agent's")
        self.assertFalse(card_end.endable(self.started().pid))

    def test_a_program_that_ends_by_itself_is_left_to_and_one_that_does_not_is_ended(self):
        by_itself = self.started(code="import time; time.sleep(0.6)")
        start = card_end.process_start(by_itself.pid)
        self.assertTrue(card_end.end_process(by_itself.pid, start, wait=5))
        self.assertEqual(by_itself.wait(), 0, "it ended by itself, nothing was sent")
        stubborn = self.started(code="import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)")
        start, began = card_end.process_start(stubborn.pid), time.monotonic()
        self.assertTrue(card_end.end_process(stubborn.pid, start, wait=0.2))
        self.assertEqual(stubborn.wait(), -signal.SIGKILL)
        self.assertLess(time.monotonic() - began, card_end.TERM_WAIT + 2)

    def test_a_number_used_again_by_another_process_is_not_ended(self):
        p = self.started()
        self.assertTrue(card_end.end_process(p.pid, card_end.process_start(p.pid) + 1, wait=0))
        self.assertIsNone(p.poll(), "another start time: not the process that was meant")

    def test_an_emulator_is_an_agents_only_when_an_agents_command_started_the_process_behind_its_port(self):
        # audit 2026-12-03: closing a device card ended an emulator the agent had not started
        agents = self.started({**PLAIN_ENV, "OPENCODE_SESSION_ID": "ses_closeends0001"})
        line = 'LISTEN 0      4          127.0.0.1:5554       0.0.0.0:*    users:(("qemu-system-x86",pid=%d,fd=91))\n'
        asked = []

        def ss(out, code=0):
            def run(argv, **kwargs):
                asked.append(argv)
                return mock.Mock(returncode=code, stdout=out)
            return run
        self.assertEqual(card_end.emulator_owner("emulator-5554", run=ss(line % agents.pid)), "agent")
        self.assertEqual(asked[-1], ["ss", "-H", "-l", "-t", "-n", "-p", "sport = :5554"])
        self.assertEqual(card_end.emulator_owner("emulator-5554", run=ss(line % os.getpid())), "other", "never this process")
        self.assertEqual(card_end.emulator_owner("emulator-5554", run=ss(line % 1)), "other")
        self.assertEqual(card_end.emulator_owner("emulator-5554", run=ss("LISTEN 0 4 127.0.0.1:5554 0.0.0.0:*\n")), "other",
                         "a listener whose process is not shown is another user's")
        self.assertEqual(card_end.emulator_owner("emulator-5554", run=ss(line % agents.pid + line % 1)), "other")
        self.assertIsNone(card_end.emulator_owner("emulator-5554", run=ss("")), "nothing listens there that can be seen")
        self.assertIsNone(card_end.emulator_owner("emulator-5554", run=ss("", code=255)))
        self.assertIsNone(card_end.emulator_owner("192.0.2.7:5555", run=ss(line % agents.pid)), "no local emulator")

        def no_ss(argv, **kwargs):
            raise FileNotFoundError("ss")
        self.assertIsNone(card_end.emulator_owner("emulator-5554", run=no_ss))
        if not card_end.started_by.session_of(os.getpid()):
            users = self.started()
            self.assertEqual(card_end.emulator_owner("emulator-5554", run=ss(line % users.pid)), "other", "the user's own emulator")

    def test_closing_a_device_card_ends_only_an_agents_emulator(self):
        import card_open
        import device_card
        card = mock.Mock(info={"kind": "device", "serial": "emulator-5554"})
        opener = mock.Mock()
        opener.close_and_wait.return_value = True
        close = lambda: card_open.Opener.close_agent(opener, card, False)      # noqa: E731
        with mock.patch.object(device_card, "hosted", return_value=True), \
                mock.patch.object(card_end, "adb_states", return_value={"emulator-5554": "device"}), \
                mock.patch.object(card_end, "device_gone", return_value=True), \
                mock.patch.object(card_end, "emulator_kill") as kill:
            with mock.patch.object(card_end, "emulator_owner", return_value="other"):
                answer = close()
            self.assertEqual((answer["closed"], answer["ended"], bool(answer.get("kept"))), (True, False, True))
            kill.assert_not_called()
            with mock.patch.object(card_end, "emulator_owner", return_value="agent"):
                self.assertEqual(close(), {"ok": True, "closed": True, "ended": True})
            kill.assert_called_once_with("emulator-5554")
            kill.reset_mock()
            with mock.patch.object(card_end, "emulator_owner", return_value=None):      # cannot be told: as before
                self.assertEqual(close(), {"ok": True, "closed": True, "ended": True})
            kill.assert_called_once_with("emulator-5554")

    def test_an_emulator_is_asked_to_end_and_a_real_device_is_not(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0))
        self.assertTrue(card_end.emulator_kill("emulator-5554", run=run))
        self.assertEqual(run.call_args[0][0], ["adb", "-s", "emulator-5554", "emu", "kill"])
        run.reset_mock()
        self.assertFalse(card_end.emulator_kill("192.0.2.7:5555", run=run))
        run.assert_not_called()
        seen = iter([{"emulator-5554": "device"}, {"emulator-5554": "offline"}, {}])
        self.assertTrue(card_end.device_gone("emulator-5554", lambda: next(seen), wait=3))
        self.assertFalse(card_end.device_gone("emulator-5554", lambda: {"emulator-5554": "offline"}, wait=0.3),
                         "offline is not gone (Codex on #71)")
        self.assertFalse(card_end.device_gone("emulator-5554", lambda: None, wait=0.3), "adb not answering is not gone")
        listing = mock.Mock(returncode=0, stdout="List of devices attached\nemulator-5554\toffline\nfake:5555\tdevice\n\n")
        self.assertEqual(card_end.adb_states(run=lambda *a, **k: listing), {"emulator-5554": "offline", "fake:5555": "device"})
        self.assertIsNone(card_end.adb_states(run=lambda *a, **k: mock.Mock(returncode=1, stdout="")))


class BlenderWork(unittest.TestCase):
    def setUp(self):
        for cache in (blender_card._session_of, blender_card._ended, blender_card._looked):
            cache.clear()
        self.f = Folders()
        self.addCleanup(self.f.close)
        patcher = mock.patch.dict(os.environ, self.f.env())
        patcher.start()
        self.addCleanup(patcher.stop)

    def job(self, job_id, session, unit=None):
        p = sleeper(group=True)
        self.f.procs.append(p)
        d = self.f.job(job_id, "render", "RUNNING", session=session)
        job = json.loads((d / "job.json").read_text())
        os.kill(job["pid"], signal.SIGKILL)         # the stand-in's own sleeper: this one, leading its process group, is it
        job.update(pid=p.pid, started=int(time.time() * 1000), **({"unit": unit} if unit else {}))
        (d / "job.json").write_text(json.dumps(job))
        return p

    def test_the_sessions_running_jobs_and_scene_step_end_and_nobody_elses(self):
        mine = self.job("job-mine", SES)
        other = self.job("job-other", "ses_someoneelse1")
        folder = self.f.mission / SES
        folder.mkdir(parents=True)
        step = sleeper(group=True)
        self.f.procs.append(step)
        (folder / "child.json").write_text(json.dumps({"pid": step.pid, "tag": "slim-0001", "op": "apply", "started": time.time()}))
        self.assertEqual({w[0] for w in blender_card.running_work(SES)}, {"job-mine", "slim-0001"})
        self.assertTrue(blender_card.end_work(SES, wait=5))
        self.assertIsNotNone(mine.wait(5))
        self.assertIsNotNone(step.wait(5))
        self.assertIsNone(other.poll(), "another session's render runs on")

    def test_a_record_whose_process_ended_long_ago_never_names_another_process(self):
        """Codex on #71: a runner that ended abruptly leaves job.json RUNNING; its number may be another process's now."""
        p = self.job("job-stale", SES)
        d = self.f.blender / "jobs" / "job-stale"
        job = json.loads((d / "job.json").read_text())
        job["started"] = int((time.time() - 3 * 3600) * 1000)
        (d / "job.json").write_text(json.dumps(job))
        folder = self.f.mission / SES
        folder.mkdir(parents=True)
        step = sleeper(group=True)
        self.f.procs.append(step)
        (folder / "child.json").write_text(json.dumps({"pid": step.pid, "tag": "slim-0009", "op": "apply", "started": time.time() - 7200}))
        self.assertEqual(blender_card.running_work(SES), [])
        self.assertTrue(blender_card.end_work(SES, wait=0.5))
        time.sleep(0.3)
        self.assertIsNone(p.poll())
        self.assertIsNone(step.poll())

    def test_a_job_in_a_scope_of_its_own_has_its_scope_stopped(self):
        p = self.job("job-scoped", SES, unit="opencode-blender-job-1")
        stopped = []

        def run(argv, **_):
            stopped.append(argv)
            p.kill()
            return mock.Mock(returncode=0)
        self.assertTrue(blender_card.end_work(SES, wait=5, run=run))
        self.assertEqual(stopped, [["systemctl", "--user", "stop", "opencode-blender-job-1.scope"]])


@sealed_only
class AgentCards(unittest.TestCase):
    """On real X servers: an agent's program window closed through the feed, as the side panel and the watch close it."""

    @classmethod
    def setUpClass(cls):
        from testkit import Lab
        cls.lab = Lab()

    @classmethod
    def tearDownClass(cls):
        errors = cls.lab.errors()
        cls.lab.close()
        assert not errors, errors

    def program(self, title, *more, session="ses_closeends0001"):
        env = {"OPENCODE_SESSION_ID": session} if session else {}
        self.lab.logs[title] = self.lab.tmp / f"{title}.log"
        proc = self.lab.start([sys.executable, "-B", str(HERE / "testkit_window.py"), title, "33aa66", str(self.lab.logs[title]),
                               *more], env=env)
        card = self.lab.until(lambda: self.lab.titled(title), 15, f"the window {title}")
        return proc, card

    def gone(self, proc, seconds=15):
        self.lab.until(lambda: proc.poll() is not None, seconds, "the program ended")

    def test_1_a_program_whose_window_goes_but_that_runs_on_is_ended(self):
        proc, card = self.program("Lingering", "--linger")
        self.assertEqual((card["owner"], card["session"]), ("agent", "ses_closeends0001"))
        answer = self.lab.ask(op="close", card=card["id"])
        self.assertEqual((answer["ok"], answer["closed"], answer["ended"]), (True, True, True), answer)
        self.gone(proc, 2)
        self.assertIsNone(self.lab.card(card["id"]))

    def test_2_a_program_that_asks_first_keeps_its_window_until_closed_again(self):
        proc, card = self.program("Asking", "--ask-first")
        answer = self.lab.ask(op="close", card=card["id"])
        self.assertEqual((answer["closed"], answer["ended"], answer.get("asks")), (False, False, True), answer)
        self.assertIsNone(proc.poll())
        self.assertIsNotNone(self.lab.card(card["id"]))
        answer = self.lab.ask(op="close", card=card["id"])
        self.assertEqual((answer["ended"], answer["closed"]), (True, True), answer)
        self.gone(proc, 2)

    def test_3_force_ends_a_program_that_asks_at_once(self):
        proc, card = self.program("Forced", "--ask-first")
        began = time.monotonic()
        answer = self.lab.ask(op="close", card=card["id"], force=True)
        self.assertEqual((answer["closed"], answer["ended"]), (True, True), answer)
        self.assertLess(time.monotonic() - began, card_end.FORCE_WAIT + card_end.TERM_WAIT + 2)
        self.gone(proc, 2)

    def test_4_a_program_nobody_says_an_agent_started_only_loses_its_window(self):
        if card_end.started_by.session_of(os.getpid()):
            self.skipTest("this test runs under an agent's command")
        proc, card = self.program("Somebodys", "--linger", session=None)
        self.assertEqual(card["owner"], "agent")
        answer = self.lab.ask(op="close", card=card["id"])
        self.assertEqual((answer["closed"], answer["ended"]), (True, False), answer)
        time.sleep(1)
        self.assertIsNone(proc.poll(), "not an agent's: it runs on, and the answer says so")
        proc.kill()

    def test_5_a_program_with_another_window_is_not_ended_for_one_of_them(self):
        """Codex on #71: also when its windows do not name its process (the feed finds it by the X client)."""
        proc, card = self.program("Twins", "--linger", "--no-pid", "--second=Twins second")
        second = self.lab.until(lambda: self.lab.titled("Twins second"), 15, "its second window")
        self.assertEqual((card["session"], second["session"]), ("ses_closeends0001",) * 2, "its process found by its X client")
        answer = self.lab.ask(op="close", card=card["id"])
        self.assertEqual((answer["closed"], answer["ended"]), (True, True), answer)
        time.sleep(card_end.END_WAIT + card_end.TERM_WAIT)
        self.assertIsNone(proc.poll(), "its other window is still there: the program runs on")
        self.assertIsNotNone(self.lab.card(second["id"]))
        proc.kill()

    def test_6_the_side_panels_close_goes_through_the_feed(self):
        import side_panel
        proc, card = self.program("FromThePanel", "--linger")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.lab.socket.parent)}):
            self.assertFalse(side_panel.feed_close(card["xid"], card["window_frame"] + 1))
            self.assertIsNone(proc.poll())
            self.assertTrue(side_panel.feed_close(card["xid"], card["window_frame"]))
        self.gone(proc, 2)
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.lab.socket.parent)}):
            self.assertFalse(side_panel.feed_close(123456789, card["window_frame"]), "no such card: the window manager's close is left to do")


if __name__ == "__main__":
    unittest.main()
