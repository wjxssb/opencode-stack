"""D-5 (2026-12-10): a watch asked for the words always answers `said`: the timed lines; [] when the sound is silent;
None with the reason when the words are unknown (no transcriber, too little memory). It used to be absent whenever
nothing was transcribed, so "nothing was said" could not be told from "not transcribed"."""
import importlib.util, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).parent
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
spec = importlib.util.spec_from_file_location("said_sandbox", HERE / "server.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
LEVELS = {"max_db": -12.0, "silences": []}


def sound(transcript, mode="transcribe"):
    heard = {"levels": LEVELS, "wav": "/nonexistent.wav", **({"transcript": transcript} if transcript is not None else {})}
    with patch.object(m.watch, "listen", return_value=heard):
        out, parts = m.watch_sound("/x.mkv", tempfile.mkdtemp(), mode, "standard", "auto", False, None)
    return out


class Said(unittest.TestCase):
    def test_words(self):
        out = sound({"by": "w", "segments": [[0.5, 2.0, "the quick brown fox"]]})
        self.assertEqual(len(out["said"]), 1)
        self.assertIn("the quick brown fox", out["said"][0])

    def test_silent_is_said_nothing(self):
        self.assertEqual(sound({"skipped": "the sound is silent"})["said"], [])

    def test_unknown_words_say_why(self):
        for t in ({"error": "TRANSCRIBER_MISSING", "message": "not transcribed: whisper-cli is not available"},
                  {"error": "MEMORY", "message": "not transcribed: 100 MiB of memory is free"}):
            out = sound(t)
            self.assertIn("said", out)
            self.assertIsNone(out["said"])
            self.assertEqual(out["said_unknown"], t["message"])

    def test_levels_only_has_no_said(self):
        self.assertNotIn("said", sound(None, mode="levels"))



class InterruptedTranscription(unittest.TestCase):
    def attempt(self, code, step="transcribe", tag="-range", attach=True, response=None, cancel=None):
        w = m.watch
        def run(argv, label, timeout, **kwargs):
            if argv[0] == w.FFMPEG:
                if step == "decode":
                    raise w.WatchError(code, "failed decoding")
                Path(argv[-1]).write_bytes(b"test audio")
            else:
                self.assertEqual(timeout, 183)
                base = argv[argv.index("-of") + 1]
                path = Path(base + ".json")
                path.write_text("{")
                if cancel is not None:
                    cancel.set()
                if code:
                    raise w.WatchError(code, "transcribing timed out")
                path.write_text(response if response is not None else '{"result":{"language":"en"},"transcription":[]}')
        with patch.object(w, "run_local", run), patch.object(w, "duration", return_value=21), \
             patch.object(w, "verified_model", return_value=("/model.bin", None)), \
             patch.object(w, "sound_levels", return_value=dict(LEVELS)), \
             patch.object(w, "whisper_cli", return_value="/bin/true"), \
             patch.object(w, "mem_available_mib", return_value=4096):
            return m.watch_sound("known.mkv", self.work, "transcribe", "standard", "en", attach, cancel, tag=tag)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = tmp.name

    def test_timeout_keeps_audio_and_last_complete_transcript_until_retry(self):
        target = Path(self.work, "transcript-range.json")
        target.write_text('{"old":true}')
        out, parts = self.attempt("WATCH_STEP_TIMEOUT")
        self.assertEqual(out["file"], "known.mkv")
        self.assertIsNone(out["said"])
        self.assertIn("not transcribed", out["said_unknown"])
        self.assertEqual(out["transcript"]["error"], "WATCH_STEP_TIMEOUT")
        self.assertNotIn("file", out["transcript"])
        self.assertEqual(out["levels"], LEVELS)
        self.assertEqual(parts[0]["type"], "audio")
        self.assertEqual(out["native_audio"]["status"], "ATTACHED")
        self.assertEqual(target.read_text(), '{"old":true}')
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["sound-16k-range.wav", target.name])
        again, _ = self.attempt(None)
        self.assertEqual(again["said"], [])
        self.assertEqual(again["transcript"]["file"], str(target))
        self.assertIn("transcription", target.read_text())

    def test_timeout_does_not_opt_in_to_sending_audio(self):
        out, parts = self.attempt("WATCH_STEP_TIMEOUT", tag="", attach=False)
        self.assertEqual(parts, [])
        self.assertIsNone(out["said"])
        self.assertNotIn("native_audio", out)
        self.assertFalse(Path(self.work, "transcript.json").exists())

    def test_only_a_boolean_can_request_audio(self):
        for value in ("false", "true", 0, 1, None, {}, [True]):
            with self.subTest(value=value):
                with self.assertRaises(m.ToolError) as err:
                    m.watch_args({"include_audio": value})
                self.assertEqual(err.exception.code, "INVALID_ARGUMENT")
                self.assertFalse(self.attempt("WATCH_STEP_TIMEOUT", attach=value)[1])
        for value in (True, False):
            m.watch_args({"include_audio": value})

    def test_invalid_response_and_late_cancellation_never_replace_words(self):
        import threading
        target = Path(self.work, "transcript-range.json")
        target.write_text('{"old":true}')
        for data in ('{', '{}', '{"transcription":{}}', '{"result":[],"transcription":[]}',
                     '{"transcription":[{"text":"a","offsets":{"from":0,"to":null}}]}',
                     '{"transcription":[{"text":"a","offsets":{"from":10,"to":1}}]}'):
            with self.subTest(data=data):
                out, _ = self.attempt(None, response=data)
                self.assertIsNone(out["said"])
                self.assertEqual(out["transcript"]["error"], "TRANSCRIPT_INVALID")
                self.assertEqual(target.read_text(), '{"old":true}')
        stopped = threading.Event()
        for outcome in (None, "WATCH_STEP_TIMEOUT"):
            stopped.clear()
            with self.assertRaises(m.watch.WatchError) as err:
                self.attempt(outcome, cancel=stopped)
            self.assertEqual(err.exception.code, "CANCELLED_BY_CLIENT")
            self.assertEqual(target.read_text(), '{"old":true}')

    def test_cpu_contention_budget_and_explicit_override(self):
        with patch.object(m.watch.os, "sched_getaffinity", return_value=set(range(16))), \
             patch.object(m.watch.os, "getloadavg", return_value=(35, 30, 25)), \
             patch.dict(os.environ):
            os.environ.pop("OPENCODE_VISUAL_SANDBOX_TRANSCRIBE_THREADS", None)
            self.assertEqual(m.watch.transcription_threads(), 2)
            with patch.object(m.watch.os, "getloadavg", return_value=(1, 1, 1)):
                self.assertEqual(m.watch.transcription_threads(), 6)
            with patch.object(m.watch.os, "sched_getaffinity", return_value={1}):
                self.assertEqual(m.watch.transcription_threads(), 1)
            os.environ["OPENCODE_VISUAL_SANDBOX_TRANSCRIBE_THREADS"] = "4"
            self.assertEqual(m.watch.transcription_threads(), 4)

    def test_cancellation_decode_timeout_and_other_failures_still_propagate(self):
        for kind, step in (("CANCELLED_BY_CLIENT", "transcribe"), ("WATCH_STEP_TIMEOUT", "decode"),
                           ("WATCH_STEP_FAILED", "transcribe")):
            with self.subTest(kind=kind, step=step):
                with self.assertRaises(m.watch.WatchError) as e:
                    self.attempt(kind, step)
                self.assertEqual(e.exception.code, kind)


class Transcriber(unittest.TestCase):
    """The web tool is installed as release folders with no `current` link: the transcriber is found in the newest
    release that carries it (12-10 root cause: the watch looked only under `current`, so no words were ever written)."""

    def tool(self, releases, current=None):
        root = Path(tempfile.mkdtemp())
        for i, name in enumerate(releases):
            b = root / "releases" / name / "bin"
            b.mkdir(parents=True)
            (b / "whisper-cli").write_text("#!/bin/sh\n"); (b / "whisper-cli").chmod(0o755)
            os.utime(root / "releases" / name, (1000 + i, 1000 + i))
        if current:
            (root / "current").symlink_to(root / "releases" / current)
        return root

    def find(self, root):
        with patch.object(m.watch, "WEB_TOOL", str(root)):
            return m.watch.find_whisper_cli()

    def test_newest_release_without_a_current_link(self):
        root = self.tool(["0.4.65-a", "0.4.67-b", "0.4.66-c"])
        self.assertEqual(self.find(root), str(root / "releases/0.4.66-c/bin/whisper-cli"))   # newest installed

    def test_current_link_wins(self):
        root = self.tool(["0.4.65-a", "0.4.67-b"], current="0.4.65-a")
        self.assertEqual(self.find(root), str(root / "current/bin/whisper-cli"))

    def test_none_installed_names_the_missing_program(self):
        root = Path(tempfile.mkdtemp())
        self.assertEqual(self.find(root), str(root / "current/bin/whisper-cli"))

    def test_found_again_when_the_release_went_away(self):
        root = self.tool(["0.4.65-a", "0.4.67-b"])
        with patch.object(m.watch, "WEB_TOOL", str(root)), patch.object(m.watch, "WHISPER_CLI", "/gone/whisper-cli"), \
                patch.dict(os.environ, {"OPENCODE_VISUAL_SANDBOX_WHISPER_CLI": ""}):
            self.assertEqual(m.watch.whisper_cli(), str(root / "releases/0.4.67-b/bin/whisper-cli"))

if __name__ == "__main__":
    unittest.main()
