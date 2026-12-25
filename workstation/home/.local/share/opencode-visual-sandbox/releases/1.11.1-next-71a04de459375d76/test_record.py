"""What a watch leaves for whoever comes after the agent that watched: the record beside the recording, a closer
look that writes over nothing and repeats what the recording is, and a progress bar that was in view only for a
part of the recording. Fixture tests (drawn frames, a scripted recorder): no screen is shown and none is recorded.

What the WeChat run of 2026-11-10 showed: the watching agent's script kept only the answer's keys, so the
reviewer had a folder and no answer. It took the record's writing time for the recording's start, lost the first
sheet to its own closer look, and never learned that the user had scrolled the player out of view at 78 s: over
240 s no bar was read at all, so nothing was said about where in the video the recording lay."""
import json, os, re, tempfile, time, unittest
from unittest import mock

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
import recording, watch
import test_watch as tw

m = tw.m


def page(at):
    """The screen once the player is out of view: something still moves, and no bar is drawn."""
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (640, 360), (30, 30, 34))
    draw = ImageDraw.Draw(image)
    for i in range(6):
        x = 40 + (int(at * 7) * (i + 3) + i * 97) % 440
        draw.rectangle((x, 60 + i * 40, x + 120, 90 + i * 40), fill=(40 + i * 30, 200 - i * 25, 90 + i * 20))
    return image


class Scripted(unittest.TestCase):
    """The scripted recorder of test_watch, without its tests."""
    watch, heard, see = tw.Ends.watch, tw.Interrupted.heard, tw.Whole.see
    BLOCK, FIELD = tw.Ends.BLOCK, tw.Whole.FIELD
    shots = still = None

    def setUp(self):
        m.WATCHED.clear()


class Record(Scripted):
    def test_the_record_holds_the_answer_and_when_the_recording_ran(self):
        before = time.time()
        note = self.see(48.0)
        path = note["recording"]["record"]
        self.assertEqual(os.path.basename(path), "watch.json")
        with open(path) as f:
            record = json.load(f)
        self.assertEqual(record["schema"], recording.SCHEMA)
        self.assertEqual((record["id"], record["sandbox"], record["label"]), (note["recording"]["id"], "sbx_t", "t"))
        # the answer, word for word: what a script that kept only its keys threw away
        self.assertEqual(record["answer"]["status"], "WATCHED")
        self.assertEqual(record["answer"]["next"], note["next"])
        self.assertEqual(record["answer"]["picture"]["player_bar"], note["picture"]["player_bar"])
        self.assertNotIn("not_seen_seconds", note["picture"]["player_bar"])
        self.assertNotIn("sandbox_id", record["answer"])
        # by the clock: when its first and its last second were recorded, not when the record was written
        for key in ("started_at", "ended_at"):
            self.assertRegex(record[key], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertEqual(record[key], note["recording"][key])
        self.assertAlmostEqual(record["ended_epoch"] - record["started_epoch"], record["seconds"], delta=0.05)
        self.assertLessEqual(record["ended_epoch"], time.time())
        self.assertGreaterEqual(record["ended_epoch"], before - 1)
        self.assertEqual(record["looks"][0]["n"], 1)
        self.assertEqual(record["looks"][0]["part"], [0, record["seconds"]])
        self.assertIn("count from started_at", record["read_me"])
        self.assertEqual(recording.load(os.path.dirname(path))["stopped"], "limit")

    def test_what_the_user_changed_is_added_once_they_hand_back(self):
        note = self.see(0.0)
        work = os.path.dirname(note["recording"]["record"])
        recording.amend(work, user_control={"seconds": 15, "changed": True})
        record = recording.load(work)
        self.assertEqual(record["answer"]["user_control"], {"seconds": 15, "changed": True})
        self.assertEqual(record["answer"]["next"], note["next"])
        self.assertIsNone(recording.amend(tempfile.mkdtemp(), user_control={}))      # no record: nothing is made up

    def test_only_files_a_watch_or_a_look_wrote_are_listed(self):
        work = tempfile.mkdtemp()
        for name in ("screen.mp4", "sheet.jpg", "stream-8034.wav", "sheet-0010-0020.jpg", "sound-16k-0010-0020.wav"):
            with open(os.path.join(work, name), "wb") as f:
                f.write(b"1234")
        rows = recording.listing(work, [{"n": 2, "part": [10, 20], "sheet": os.path.join(work, "sheet-0010-0020.jpg"),
                                         "transcript": os.path.join(work, "transcript-0010-0020.json")}])
        self.assertEqual([r["name"] for r in rows], ["screen.mp4", "sheet-0010-0020.jpg", "sheet.jpg", "sound-16k-0010-0020.wav"])
        self.assertEqual(rows[1]["kind"], "image"); self.assertIn("look 2", rows[1]["what"]); self.assertEqual(rows[1]["bytes"], 4)
        self.assertTrue(recording.part_name(work, "sheet", 10, 20, ".jpg").endswith("sheet-0010-0020-2.jpg"))
        self.assertTrue(recording.part_name(work, "sheet", 10, 21, ".jpg").endswith("sheet-0010-0021.jpg"))

    def test_the_tool_says_where_the_record_is(self):
        text = m.TOOLS["sandbox_watch"][1]
        for words in ("recording.record", "watch.json", "keeps its own sheet"):
            self.assertIn(words, text)


class Again(unittest.TestCase):
    """A closer look at a kept recording, under the same ownership as its original session."""
    RID = "w_0123456789"

    def kept(self, record=None):
        base = tempfile.mkdtemp()
        work = os.path.join(base, self.RID)
        os.mkdir(work)
        for name, data in (("screen.mp4", b""), ("sheet.jpg", b"the first answer's sheet"), ("transcript.json", b"the first words")):
            with open(os.path.join(work, name), "wb") as f:
                f.write(data)
        if record is None:
            bar = {"left_end": [40, 333], "recording_seconds": [0, 78], "video_seconds": [51, 129], "within_seconds": 3,
                   "not_seen_seconds": [[78, 240]], "note": "…"}
            recording.write(work, {
                "sandbox_id": "sbx_t", "status": "WATCH_INTERRUPTED",
                "recording": {"id": self.RID, "file": os.path.join(work, "watch.mp4"), "seconds": 240.0, "stopped": "user_took_over",
                              "interrupted": {"why": "user_took_over", "at_seconds": 72.0}, "fps": 12, "size": [640, 360]},
                "picture": {"frames": 12, "times": [10.0], "sheet": os.path.join(work, "sheet.jpg"), "moving": [], "player_bar": bar},
                "next": "The user took this sandbox over at 72 s."}, 1794339186.0, label="微信", session="ses_w",
                look={"part": [0, 240.0], "frames": 12, "times": [10.0], "sheet": os.path.join(work, "sheet.jpg")})
            recording.amend(work, user_control={"seconds": 15})
        else:
            with open(os.path.join(work, "watch.json"), "w") as f:
                json.dump(record, f)
        return base, work

    def look(self, base, session="ses_w", **args):
        def sheet(video, a, b, count, work, crop, cancel, caption=None, name="sheet.jpg", geometry=None):
            with open(os.path.join(work, name), "wb") as f:
                f.write(f"{a}-{b}".encode())
            return None, [round((a + b) / 2, 1)], os.path.join(work, name), None
        with mock.patch.object(m, "WATCH_DIR", base), mock.patch.object(m, "watch_sheet", sheet), mock.patch.object(m, "caller", return_value=session):
            return json.loads(m.t_watch({"recording_id": self.RID, "sound": "off", **args})[0]["text"])

    def test_reread_checks_the_recorded_session_before_reading_any_frames_or_audio(self):
        base, work = self.kept()
        with mock.patch.object(m, "WATCH_DIR", base), mock.patch.object(m, "session_parent", return_value=None), \
                mock.patch.object(m, "watch_sheet", return_value=(None, [], None, None)) as frames, mock.patch.object(m, "watch_sound") as audio:
            for session in ("ses_other", None):
                with mock.patch.object(m, "caller", return_value=session), self.assertRaises(m.ToolError) as err:
                    m.t_watch({"recording_id": self.RID, "include_audio": True})
                self.assertEqual(err.exception.code, "UNKNOWN_RECORDING")
            frames.assert_not_called()
            audio.assert_not_called()
        self.assertEqual(len(recording.load(work)["looks"]), 1)
        with mock.patch.object(m, "session_parent", return_value="ses_w"):
            self.assertEqual(self.look(base, session="ses_child")["recording"]["look"], 2)

    def test_legacy_ownerless_recording_stays_local_to_sessionless_calls(self):
        base, work = self.kept({"id": self.RID, "file": "/x/watch.mp4", "seconds": 5, "size": [400, 300], "stopped": "limit"})
        with self.assertRaises(m.ToolError) as err:
            self.look(base)
        self.assertEqual(err.exception.code, "UNKNOWN_RECORDING")
        self.assertEqual(self.look(base, session=None)["recording"]["stopped"], "limit")

    def test_a_look_writes_over_nothing_and_two_looks_at_one_passage_keep_two_sheets(self):
        base, work = self.kept()
        one = self.look(base, from_seconds=85, to_seconds=125)
        two = self.look(base, from_seconds=85, to_seconds=125)
        self.assertEqual(os.path.basename(one["picture"]["sheet"]), "sheet-0085-0125.jpg")
        self.assertEqual(os.path.basename(two["picture"]["sheet"]), "sheet-0085-0125-2.jpg")
        with open(os.path.join(work, "sheet.jpg"), "rb") as f:
            self.assertEqual(f.read(), b"the first answer's sheet")
        record = recording.load(work)
        self.assertEqual([row["n"] for row in record["looks"]], [1, 2, 3])
        self.assertEqual((one["recording"]["look"], two["recording"]["look"]), (2, 3))
        self.assertEqual(record["looks"][1]["part"], [85, 125])
        names = [row["name"] for row in record["files"]]
        self.assertIn("sheet-0085-0125.jpg", names); self.assertIn("sheet-0085-0125-2.jpg", names); self.assertIn("sheet.jpg", names)
        self.assertEqual(record["answer"]["user_control"], {"seconds": 15})          # a look leaves the answer alone

    def test_a_look_repeats_what_the_recording_is(self):
        base, work = self.kept()
        note = self.look(base, from_seconds=85, to_seconds=125)
        self.assertEqual(note["status"], "WATCHED_AGAIN")
        about = note["recording"]
        self.assertEqual((about["started_at"], about["ended_at"]), ("2026-11-10T19:29:06Z", "2026-11-10T19:33:06Z"))
        self.assertEqual(about["stopped"], "user_took_over"); self.assertEqual(about["interrupted"]["at_seconds"], 72.0)
        self.assertEqual(about["record"], os.path.join(work, "watch.json")); self.assertEqual(about["part"], [85, 125])
        self.assertEqual(note["picture"]["player_bar"]["not_seen_seconds"], [[78, 240]])
        first = note["first_answer"]
        self.assertEqual(first["status"], "WATCH_INTERRUPTED"); self.assertEqual(first["user_control"], {"seconds": 15})
        self.assertIn("took this sandbox over at 72 s", first["next"]); self.assertIn("fresh screenshot", first["note"])

    def test_audio_only_looks_do_not_reuse_an_earlier_transcript(self):
        base, work = self.kept()
        open(os.path.join(work, "sound.wav"), "wb").close()
        files = []
        def listen(source, work, tag="", **kwargs):
            path = os.path.join(work, f"transcript{tag}.json")
            files.append(path)
            with open(path, "w") as out:
                out.write(str(len(files)))
            return {"levels": {}, "transcript": {"file": path}}
        with mock.patch.object(m, "WATCH_DIR", base), mock.patch.object(m, "caller", return_value="ses_w"), \
             mock.patch.object(m, "watch_sheet", return_value=(None, [], None, None)), mock.patch.object(m.watch, "listen", listen):
            for _ in range(2):
                m.t_watch({"recording_id": self.RID, "from_seconds": 85, "to_seconds": 125, "sound": "transcribe"})
        self.assertEqual(len(set(files)), 2)
        with open(files[0]) as original:
            self.assertEqual(original.read(), "1")
        self.assertEqual([r["transcript"] for r in recording.load(work)["looks"][-2:]], files)

    def test_the_words_of_a_look_are_kept_beside_the_first_words(self):
        base, work = self.kept()
        open(os.path.join(work, "sound.wav"), "wb").close()
        asked = {}

        def listen(source, work, cut=None, words=True, language="auto", quality="standard", cancel=None, tag=""):
            asked.update(cut=cut, tag=tag)
            return {"levels": {"silences": []}, "transcript": {"by": "t", "file": os.path.join(work, f"transcript{tag}.json")}}
        with mock.patch.object(m.watch, "listen", listen):
            note = self.look(base, from_seconds=85, to_seconds=125, sound="transcribe")
        self.assertEqual(asked, {"cut": (85, 125), "tag": "-0085-0125"})
        self.assertEqual(recording.load(work)["looks"][-1]["transcript"], os.path.join(work, "transcript-0085-0125.json"))
        self.assertEqual(note["sound"]["transcript"]["file"], os.path.join(work, "transcript-0085-0125.json"))
        with open(os.path.join(work, "transcript.json"), "rb") as f:
            self.assertEqual(f.read(), b"the first words")

    def test_a_first_answer_asks_for_no_tagged_files(self):
        asked = {}

        def listen(source, work, **more):
            asked.update(more)
            return {"levels": {"silences": []}}
        with mock.patch.object(m.watch, "listen", listen):
            m.watch_sound("/x/sound.wav", "/x", "levels", "standard", "auto", False, None)
        self.assertNotIn("tag", asked)

    def test_a_recording_kept_by_an_older_release_is_still_looked_at(self):
        base, work = self.kept({"id": self.RID, "sandbox": "sbx_1", "label": "微信", "at": 1794339238.14, "seconds": 240.0,
                                "size": [1600, 1000], "file": "/x/watch.mp4", "stopped": "limit", "session": "ses_w"})
        note = self.look(base, from_seconds=0, to_seconds=60)
        self.assertEqual(note["recording"]["stopped"], "limit")
        self.assertNotIn("started_at", note["recording"]); self.assertNotIn("first_answer", note)
        self.assertNotIn("player_bar", note["picture"])
        record = recording.load(work)
        self.assertEqual([row["n"] for row in record["looks"]], [1])      # no first look is on record: this is the first one known
        self.assertEqual(record["at"], 1794339238.14)


class Partly(Scripted):
    """A player that is in view for a part of the recording only."""

    def test_a_player_that_scrolls_away_is_read_while_it_was_there(self):
        self.shots = lambda t: tw.player(t, start=48.0) if t < 30 else page(t)
        note = self.watch(lambda t: self.FIELD, seconds=60, stop_when_still=False, stop_on_change=False)
        bar = note["picture"]["player_bar"]
        self.assertEqual(bar["left_end"], [40, 333])
        self.assertEqual(bar["recording_seconds"][0], 0); self.assertAlmostEqual(bar["recording_seconds"][1], 30, delta=2)
        self.assertAlmostEqual(bar["video_seconds"][0], 48, delta=2); self.assertAlmostEqual(bar["video_seconds"][1], 78, delta=3)
        self.assertEqual(len(bar["not_seen_seconds"]), 1)
        self.assertAlmostEqual(bar["not_seen_seconds"][0][0], 30, delta=2); self.assertIn(bar["not_seen_seconds"][0][1], (59, 60))
        self.assertIn("was seen only during recording_seconds", bar["note"])
        self.assertIn("seen only from 0 s to", note["next"]); self.assertIn("may not show the video at all", note["next"])
        self.assertIn("begins about", note["next"])                 # it was seen from the start: where it began is known
        # nothing is carried to the next watch as "the video was at …": the bar was not read to the end
        self.assertIsNone(m.WATCHED["sbx_t"]["video"]); self.assertIsNone(m.WATCHED["sbx_t"]["bar"])
        with open(note["recording"]["record"]) as f:
            self.assertEqual(json.load(f)["answer"]["picture"]["player_bar"]["not_seen_seconds"], bar["not_seen_seconds"])

    def test_a_player_that_comes_into_view_later_tells_nothing_of_the_seconds_before(self):
        self.shots = lambda t: tw.player(t, start=48.0) if t >= 30 else page(t)
        note = self.watch(lambda t: self.FIELD, seconds=60, stop_when_still=False, stop_on_change=False)
        bar = note["picture"]["player_bar"]
        self.assertAlmostEqual(bar["recording_seconds"][0], 30, delta=2); self.assertIn(bar["recording_seconds"][1], (59, 60))
        self.assertAlmostEqual(bar["video_seconds"][0], 78, delta=3)
        self.assertAlmostEqual(bar["not_seen_seconds"][0][1], 30, delta=2); self.assertEqual(bar["not_seen_seconds"][0][0], 0)
        self.assertNotIn("begins about", note["next"])
        self.assertIn("seen only from", note["next"])

    def test_a_screen_that_never_shows_a_bar_still_says_nothing_of_one(self):
        self.shots = page
        note = self.watch(lambda t: self.FIELD, seconds=60, stop_when_still=False, stop_on_change=False)
        self.assertNotIn("player_bar", note["picture"]); self.assertNotIn("seen only from", note["next"])


class Follow(unittest.TestCase):
    BAR = {"x0": 40, "y": 333, "colour": (0, 174, 236), "zero": 48.0, "speed": 2.0, "unsure": 0.01, "cut": 0}

    def follow(self, shots, start, toward):
        with mock.patch.object(watch, "frames", lambda video, times, work, crop=None, cancel=None: [(t, shots(t)) for t in times]):
            return watch.bar_follow("/x/screen.mp4", self.BAR, start, toward, "/x")

    def test_a_bar_that_stays_is_followed_to_the_end_both_ways(self):
        self.assertEqual(self.follow(lambda t: tw.player(t, start=48.0), 30, 60), 60)
        self.assertEqual(self.follow(lambda t: tw.player(t, start=48.0), 30, 0), 0)

    def test_one_picture_with_the_controls_over_the_bar_does_not_end_it(self):
        looks = []

        def shots(t):
            looks.append(t)
            return page(t) if len(looks) == 3 else tw.player(t, start=48.0)
        self.assertEqual(self.follow(shots, 30, 60), 60)

    def test_where_it_left_is_narrowed_down(self):
        self.assertAlmostEqual(self.follow(lambda t: tw.player(t, start=48.0) if t < 41 else page(t), 30, 60), 41, delta=1.6)
        self.assertAlmostEqual(self.follow(lambda t: tw.player(t, start=48.0) if t > 12 else page(t), 30, 0), 12, delta=1.6)

    def test_a_bar_that_stands_still_or_belongs_to_another_video_is_not_this_one(self):
        # the same line, filled as far as another video would have it: not the bar that was read
        self.assertLess(self.follow(lambda t: tw.player(t, start=48.0) if t < 40 else tw.player(t, start=140.0), 30, 60), 42)
        self.assertLess(self.follow(lambda t: tw.player(min(t, 36), start=48.0), 30, 60), 46)

    def test_the_parts_a_bar_is_looked_for_in(self):
        self.assertEqual(recording.bar_parts(0, 240), [(0, 120.0), (0, 60.0), (120.0, 240)])
        self.assertEqual(recording.bar_parts(0, 30), [(0, 15.0), (15.0, 30)])
        self.assertEqual(recording.bar_parts(0, 20), [])


if __name__ == "__main__":
    unittest.main()
