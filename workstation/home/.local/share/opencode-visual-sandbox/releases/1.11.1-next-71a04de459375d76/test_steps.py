"""Steps: each input is recorded whole (before / during / after, intent, expect, what changed) and read back later."""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

import server as m

BAR = os.environ.get("OPENCODE_AGENT_CONTROL_BAR") or os.path.expanduser("~/.local/bin/opencode-agent-control-bar")
HAS_JOURNAL = os.path.isfile(os.path.join(os.path.dirname(os.path.realpath(BAR)), "screen_journal.py"))


from test_input_backend import recorded_pointer


class Screen:
    """A private screen whose button turns green when clicked."""
    display = "geometry-fixture"
    id, gui, window, label = "sbx_5e5e5e5e", True, None, "steps · sbx_5e5e5e5e"
    env = {"DISPLAY": ":steps-test"}
    views = {}

    def __init__(self):
        self.root = tempfile.mkdtemp()
        self.app = Mock()
        self.app.poll.return_value = None
        self.image = Image.new("RGB", (400, 300), "white")
        ImageDraw.Draw(self.image).rectangle((150, 120, 250, 170), fill="gray")
        self.touched = time.time()

    def capture(self):
        image = self.image.copy()
        image.info["window_context"] = ()
        return image

    def geometry(self):
        return self.image.size

    def windows(self):
        return []

    def check(self):
        pass

    def press(self, args, **kwargs):
        if args[:2] == ["native", "click"]:
            ImageDraw.Draw(self.image).rectangle((150, 120, 250, 170), fill="green")


class ChangedBoxes(unittest.TestCase):
    def test_changed_areas_are_merged_rectangles_with_their_share(self):
        before = Image.new("RGB", (320, 240), "white")
        after = before.copy()
        ImageDraw.Draw(after).rectangle((40, 40, 79, 59), fill="black")
        ImageDraw.Draw(after).rectangle((200, 160, 215, 175), fill="red")
        changed = m.changed_boxes(before, after)
        self.assertEqual(changed["regions"], 2)
        self.assertEqual(changed["boxes"][0], [32, 32, 48, 32])           # the 16 px cells the 40x20 block touches
        self.assertGreater(changed["share"], 0)
        self.assertEqual(m.changed_boxes(before, before.copy())["regions"], 0)
        # A real colour change below the area-highlighting threshold still differs from an identical frame.
        faint = before.copy()
        faint.putpixel((12,12),(255,255,245))
        compared = m.changed_boxes(before,faint)
        self.assertEqual(compared["regions"],0)
        self.assertFalse(compared["exact_rgb_equal"])
        self.assertTrue(m.changed_boxes(before,before)["exact_rgb_equal"])

    def test_a_screen_that_changed_whole_is_never_more_than_the_whole(self):
        # 900 is not a multiple of the 16 px cell: the last row of cells reaches past the edge (1.0191 on a real run)
        changed = m.changed_boxes(Image.new("RGB", (1400, 900), "white"), Image.new("RGB", (1400, 900), "black"))
        self.assertEqual((changed["share"], changed["boxes"]), (1.0, [[0, 0, 1400, 900]]))

    def test_frames_of_different_sizes_are_not_compared(self):
        self.assertIsNone(m.changed_boxes(Image.new("RGB", (10, 10)), Image.new("RGB", (20, 10))))


def letters(draw, x, y, count=8, fill="white"):
    """A label as text is: thin strokes with gaps, 12 px high; count strokes are 5 * count - 3 px wide."""
    for k in range(count):
        draw.rectangle((x + 5 * k, y, x + 5 * k + 1, y + 11), fill=fill)


class Aim(unittest.TestCase):
    """What a click that changed nothing landed on, and what is drawn nearest to it."""
    def setUp(self):
        self.image = Image.new("RGB", (800, 600), (46, 46, 46))
        self.draw = ImageDraw.Draw(self.image)

    def nearest(self, x, y):
        on = m.surface(self.image, x, y)
        self.assertTrue(on["plain"], on)
        return [(n["direction"], n["pixels_away"], tuple(n["box"][k] for k in ("x", "y", "width", "height")))
                for n in on["nearest"]]

    def test_a_point_above_a_button_names_the_button_below_it(self):
        self.draw.rounded_rectangle((310, 380, 489, 415), radius=4, fill=(7, 193, 96))
        self.draw.rectangle((379, 288, 422, 301), fill=(230, 230, 230))            # a label further up
        # 46 px above the button's middle, as the real click on a login window was
        self.assertEqual(self.nearest(400, 352), [("below", 28, (310, 380, 180, 36)), ("above", 51, (379, 288, 44, 14))])

    def test_a_point_on_a_label_or_at_a_rim_is_not_a_plain_surface(self):
        self.draw.rounded_rectangle((310, 380, 489, 415), radius=4, fill=(7, 193, 96))
        letters(self.draw, 382, 392)
        for point in ((400, 398), (378, 398), (400, 376), (306, 398)):
            self.assertEqual(m.surface(self.image, *point), {"plain": False}, point)
        self.assertEqual(self.nearest(400, 374), [("below", 6, (310, 380, 180, 36))])

    def test_the_blank_part_of_a_control_is_said_with_its_size(self):
        self.draw.rounded_rectangle((310, 380, 489, 415), radius=4, fill=(7, 193, 96))
        letters(self.draw, 382, 392)
        face = {"x": 310, "y": 380, "width": 180, "height": 36}
        beside = m.surface(self.image, 340, 398)                                    # left of the label
        self.assertEqual(beside["inside"], face)
        self.assertEqual([(n["direction"], n["pixels_away"], n["box"]) for n in beside["nearest"]],
                         [("right", 42, {"x": 382, "y": 392, "width": 37, "height": 12})])
        # an empty field is one too: its outline ends the surface's own colour
        self.draw.rectangle((200, 260, 399, 289), outline=(150, 150, 150), width=1)
        self.assertEqual(m.surface(self.image, 300, 275)["inside"], {"x": 201, "y": 261, "width": 198, "height": 28})
        # a window ends at the screen behind it, and is too large to be a control
        screen = Image.new("RGB", (800, 600), "black")
        screen.paste(Image.new("RGB", (280, 380), (46, 46, 46)), (260, 110))
        self.assertEqual(m.surface(screen, 400, 300), {"plain": True, "nearest": []})
        # the surface that runs to the screen's edge is nothing to be inside of
        self.assertNotIn("inside", m.surface(self.image, 400, 352))

    def test_a_control_that_lies_diagonally_is_found(self):
        self.draw.rectangle((310, 380, 489, 415), fill=(7, 193, 96))
        self.assertEqual(self.nearest(300, 340), [("below right", 40, (310, 380, 180, 36))])
        self.assertEqual(self.nearest(520, 440), [("above left", 31, (310, 380, 180, 36))])    # steps along the ray

    def test_the_screen_behind_a_window_is_not_a_thing(self):
        screen = Image.new("RGB", (800, 600), "black")
        screen.paste(self.image.crop((0, 0, 280, 380)), (260, 110))                 # a window, the screen around it
        ImageDraw.Draw(screen).rectangle((310, 380, 489, 415), fill=(7, 193, 96))
        self.image = screen
        self.assertEqual(self.nearest(280, 300), [("below right", 80, (310, 380, 180, 36))])
        self.assertEqual(self.nearest(400, 200), [("below", 180, (310, 380, 180, 36))])

    def test_a_hairline_is_not_a_thing_and_an_outlined_control_is_one(self):
        self.image = Image.new("RGB", (800, 600), (241, 245, 249))
        self.draw = ImageDraw.Draw(self.image)
        self.draw.line((50, 500, 750, 500), fill=(200, 200, 200))                  # a separator
        self.assertEqual(self.nearest(400, 520), [])
        self.assertEqual(self.nearest(400, 480), [])
        # a button whose face is nearly the surface's colour, and a text field: outlines only
        self.draw.rounded_rectangle((200, 150, 399, 199), radius=6, outline=(118, 118, 118), width=2, fill=(239, 239, 239))
        self.draw.rectangle((200, 260, 399, 289), outline=(150, 150, 150), width=1)
        (direction, away, box), = self.nearest(300, 120)
        self.assertEqual((direction, away), ("below", 30))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(box, (200, 150, 200, 50))), 3, box)
        self.assertEqual(self.nearest(300, 320)[0], ("above", 31, (200, 260, 200, 30)))
        (direction, away, box), second = self.nearest(150, 175)                    # from the side: its left line
        self.assertEqual((direction, away, second[2]), ("right", 50, (200, 260, 200, 30)))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(box, (200, 150, 200, 50))), 3, box)

    def test_a_soft_gradient_is_still_the_surface(self):
        for x in range(800):
            self.draw.line((x, 0, x, 599), fill=(46 + x // 80, 46 + x // 80, 46 + x // 80))
        self.draw.rectangle((310, 380, 489, 415), fill=(7, 193, 96))
        self.assertEqual(self.nearest(400, 352), [("below", 28, (310, 380, 180, 36))])

    def test_letters_of_one_word_are_one_thing(self):
        for k in range(6):
            self.draw.rectangle((350 + 12 * k, 300, 357 + 12 * k, 313), fill=(230, 230, 230))     # 8 px wide, 4 px apart
        self.assertEqual(self.nearest(384, 270), [("below", 30, (350, 300, 68, 14))])
        # met from the side, where its middle column is the gap between two letters
        self.assertFalse(m.surface(self.image, 383, 306)["plain"] or self.image.getpixel((383, 306)) != (46, 46, 46))
        self.assertEqual(self.nearest(300, 306), [("right", 50, (350, 300, 68, 14))])

    def test_nothing_near_is_said_as_nothing_near(self):
        self.assertEqual(self.nearest(400, 300), [])
        self.draw.rectangle((700, 300, 760, 330), fill=(7, 193, 96))                # further than is looked
        self.assertEqual(self.nearest(400, 315), [])
        self.assertEqual(self.nearest(470, 315), [("right", 230, (700, 300, 61, 31))])

    def test_a_point_at_the_edge_of_the_screen_is_looked_at_too(self):
        self.draw.rectangle((20, 20, 79, 49), fill=(7, 193, 96))
        self.assertEqual(self.nearest(0, 0), [("below right", 20, (20, 20, 60, 30))])
        self.assertEqual(self.nearest(799, 599), [])


class Folded(unittest.TestCase):
    def test_a_change_that_repeats_is_one_row(self):
        blink = lambda at: {"kind": "change", "at": at, "actor": "app", "changed": [[39, 2, 917, 32]]}
        rows = [blink(9), blink(8), blink(7),
                {"kind": "step", "at": 6, "step": "sbx:2", "intent": "press"},
                blink(5), {"kind": "change", "at": 4, "actor": "agent", "changed": [[39, 2, 917, 32]], "step": "sbx:1"},
                {"kind": "change", "at": 3, "actor": "app", "changed": [[0, 0, 16, 16]]}, blink(2), blink(1)]
        kept = [dict(r) for r in rows]
        out = m.folded(rows)
        self.assertEqual(rows, kept)                                          # the journal's rows are not written to
        self.assertEqual([(r["kind"], r["at"], r.get("times"), r.get("first_at")) for r in out],
                         [("change", 9, 3, 7), ("step", 6, None, None), ("change", 5, None, None),
                          ("change", 4, None, None), ("change", 3, None, None), ("change", 2, 2, 1)])


@unittest.skipUnless(HAS_JOURNAL, "needs the agent-screens release (screen_journal.py next to the control bar)")
@recorded_pointer(m, clicks="drawn")
class Steps(unittest.TestCase):
    def setUp(self):
        prior_session = getattr(m.CALL,"session",None)
        self.addCleanup(setattr,m.CALL,"session",prior_session)
        m.CALL.session = "ses_steps_test"
        os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()
        m._JOURNAL, m._JOURNAL_RETRY = None, 0.0
        self.box = Screen()
        self.box.owner = "ses_steps_test"
        armed = patch.object(m, "arm_roll", lambda box: None)       # a made-up screen: nothing to record
        armed.start()
        self.addCleanup(armed.stop)
        _, self.view = m.image_view(self.box.capture(), {}, self.box)
        m.SANDBOXES.clear()
        m.SANDBOXES[self.box.id] = self.box

    def tearDown(self):
        if m._STEP_QUEUE is not None:
            m._STEP_QUEUE.join()          # this test's records land in this test's journal
        m.SANDBOXES.clear()

    def click(self, **extra):
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run", side_effect=self.box.press), \
                patch.object(m, "settle", return_value=True):
            m.CALL.session = "ses_steps_test"
            return m.run_tool("sandbox_click", dict(view_id=self.view["view_id"], x=200, y=145, **extra), self.box)

    def test_a_click_is_recorded_whole_and_its_result_says_what_changed(self):
        result = self.click(intent="press the gray button", expect="it turns green")
        step = json.loads(result[0]["text"])["step"]
        clicked=json.loads(result[0]["text"])["clicked"]
        self.assertEqual([clicked[k] for k in ("x","y","button","count")], [200,145,"left",1])
        self.assertEqual(clicked["landed"]["pointer"], [200,145])
        self.assertEqual(clicked["pointer_dispatch"]["expected_root"], [200,145])
        self.assertEqual((step["id"], step["intent"], step["expect"]), ("sbx_5e5e5e5e:1", "press the gray button", "it turns green"))
        self.assertGreater(step["changed_share"], 0)
        self.assertEqual(step["changed"][0], [144, 112, 112, 64])
        m._STEP_QUEUE.join()
        recorded = m.screen_journal().events(step="sbx_5e5e5e5e:1")
        self.assertEqual(len(recorded), 1)
        e = recorded[0]
        self.assertEqual((e["kind"], e["session"], e["owner"], e["card"]), ("step", "ses_steps_test", self.box.id, self.box.label))
        self.assertEqual(e["target"], [200, 145])
        self.assertEqual(e["view"]["sha256"], self.view["sha256"])            # the image the agent acted on
        before, after = (Image.open(e["frames"][k]["path"]) for k in ("before", "after"))
        self.assertEqual(before.getpixel((200, 145)), (128, 128, 128))
        self.assertEqual(after.getpixel((200, 145)), (0, 128, 0))
        with open(os.path.join(self.box.root, "activity.json")) as f:
            self.assertEqual(json.load(f)["step"], "sbx_5e5e5e5e:1")        # the recorder attributes changes to it

    def test_an_input_that_changed_nothing_says_so(self):
        self.box.press = lambda args, **kwargs: None
        step = json.loads(self.click()[0]["text"])["step"]
        self.assertEqual(step["changed_share"], 0)
        self.assertIn("nothing_changed", step)

    def test_a_click_that_changed_nothing_shows_where_it_landed(self):
        self.box.press = lambda args, **kwargs: None
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run", side_effect=self.box.press), \
                patch.object(m, "settle", return_value=True):
            result = m.run_tool("sandbox_click", dict(view_id=self.view["view_id"], x=140, y=110), self.box)   # beside the button
        note = json.loads(result[0]["text"])
        landed = note["step"]["landed"]
        images = [part for part in result if part["type"] == "image"]
        self.assertEqual(len(images), 2)                                      # the enlarged spot, then the whole screen
        import base64, io
        spot, whole = (Image.open(io.BytesIO(base64.b64decode(part["data"]))).convert("RGB") for part in images)
        self.assertEqual(whole.size, (400, 300))
        self.assertEqual(self.box.returned_view, note["image"]["view_id"])     # the screenshot is still the last image
        self.assertEqual(landed["region"], {"x": 0, "y": 0, "width": 320, "height": 220})   # kept inside the screen
        self.assertEqual((spot.size, landed["ring"]), ((640, 440), {"x": 281, "y": 221}))
        self.assertEqual(spot.getpixel((281 + 16, 221)), (255, 0, 200))        # the ring, around the spot
        self.assertEqual(spot.getpixel((281, 221)), (255, 255, 255))           # what the click hit stays visible
        self.assertEqual(spot.getpixel((320, 260)), (128, 128, 128))           # the button, beside the ring
        # ... and it is said in words: a plain surface, the button below right, and the click that hits its middle
        self.assertIn("landed where nothing is drawn", note["step"]["nothing_changed"])
        self.assertIn("step.landed.nearest names what is drawn closest", note["step"]["nothing_changed"])
        self.assertEqual((landed["on"], landed["nearest"]), ("plain surface", [
            {"direction": "below right", "pixels_away": 10, "size": {"width": 101, "height": 51},
             "click": {"view_id": landed["view_id"], "x": 401, "y": 291}}]))
        self.assertNotIn("same_spot", landed)
        # the control seen beside the ring is clicked in that image's pixels
        self.box.press = Screen.press.__get__(self.box)
        sent = []
        def press(args, **kwargs):
            sent.append(args)
            self.box.press(args, **kwargs)
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run", side_effect=press), \
                patch.object(m, "settle", return_value=True):
            again = m.run_tool("sandbox_click", dict(landed["nearest"][0]["click"]), self.box)
        self.assertIn(["xdotool", "mousemove", "200", "145"], sent)
        # x/y of an enlarged part are not the screen's: the answer says which screen point they named
        clicked = json.loads(again[0]["text"])["clicked"]
        self.assertEqual((clicked["x"], clicked["y"]), (200, 145))
        self.assertIn(f"x 401, y 291 are pixels of the image of {landed['view_id']}, which is a part of the screen "
                      "(from x 0, y 0, 320x220), shown at 2 times its size: screen point (200, 145).", clicked["read_as"])
        step = json.loads(again[0]["text"])["step"]
        self.assertGreater(step["changed_share"], 0)
        self.assertNotIn("landed", step)                                      # it worked: one image again
        self.assertEqual(len([part for part in again if part["type"] == "image"]), 1)

    def miss(self, x=140, y=110, view=None):
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run", side_effect=self.box.press), \
                patch.object(m, "settle", return_value=True):
            result = m.run_tool("sandbox_click", dict(view_id=view or self.view["view_id"], x=x, y=y), self.box)
        return json.loads(result[0]["text"]), [part for part in result if part["type"] == "image"]

    def test_a_missed_click_does_not_send_the_whole_screen_the_agent_already_has(self):
        with patch.object(m, "get", return_value=self.box):
            shot = m.run_tool("sandbox_screenshot", {"sandbox_id": self.box.id}, self.box)
        held = json.loads(shot[0]["text"])["image"]["view_id"]
        self.box.press = lambda args, **kwargs: None
        note, images = self.miss(view=held)
        self.assertEqual(len(images), 1)                                      # the enlarged spot alone
        self.assertEqual((note["image"]["sent"], note["image"]["same_as_view"]), (False, held))
        self.assertEqual(note["step"]["landed"]["nearest"][0]["click"]["view_id"], note["step"]["landed"]["view_id"])
        # again, on the view that was not sent: it is good for an input, and still nothing is sent twice
        second, images = self.miss(x=300, y=250, view=note["image"]["view_id"])
        self.assertEqual(len(images), 1)
        self.assertEqual((second["image"]["sent"], second["image"]["same_as_view"]), (False, held))
        # the screen changed under the agent since (not by its input): the whole screen is sent again
        ImageDraw.Draw(self.box.image).rectangle((300, 20, 380, 60), fill="blue")
        third, images = self.miss(view=second["image"]["view_id"])
        self.assertEqual(len(images), 2)
        self.assertNotIn("sent", third["image"])
        self.assertNotIn("differs_in", third["image"])    # one small place, yet this image alone shows it as it is now

    def test_a_click_repeated_at_a_spot_that_changed_nothing_is_counted(self):
        self.box.press = lambda args, **kwargs: None
        first, _ = self.miss()
        self.assertNotIn("same_spot", first["step"]["landed"])
        second, _ = self.miss(x=146, y=104)                                   # a few pixels beside: the same click
        self.assertEqual(second["step"]["landed"]["same_spot"]["clicks"], 2)
        third, _ = self.miss(x=140, y=110)
        self.assertEqual(third["step"]["landed"]["same_spot"]["clicks"], 3)
        self.assertIn("Click another point", third["step"]["landed"]["same_spot"]["note"])
        elsewhere, _ = self.miss(x=300, y=250)
        self.assertNotIn("same_spot", elsewhere["step"]["landed"])
        # a click that worked ends the count: the screen is another one
        self.box.press = Screen.press.__get__(self.box)
        now = json.loads(self.click()[0]["text"])["image"]["view_id"]
        self.box.press = lambda args, **kwargs: None
        after, _ = self.miss(view=now)
        self.assertNotIn("same_spot", after["step"]["landed"])

    def test_a_missed_click_on_a_control_is_told_from_one_beside_it(self):
        self.box.press = lambda args, **kwargs: None
        note, _ = self.miss(x=200, y=145)                                     # on the button's face; it does nothing
        landed = note["step"]["landed"]
        self.assertEqual((landed["on"], landed["inside"]), ("plain surface", {"width": 101, "height": 51}))
        self.assertNotIn("nearest", landed)
        self.assertIn("inside an area of that colour 101 x 51 px", note["step"]["nothing_changed"])
        self.assertIn("If that area is the control you meant", note["step"]["nothing_changed"])
        letters(ImageDraw.Draw(self.box.image), 182, 139, fill="black")       # a label on it
        _, self.view = m.image_view(self.box.capture(), {}, self.box)
        note, _ = self.miss(x=200, y=145)                                     # on the label
        self.assertNotIn("on", note["step"]["landed"])
        self.assertIn("check that the input reached the intended control", note["step"]["nothing_changed"])
        note, _ = self.miss(x=165, y=160)                                     # on the face, beside the label
        landed = note["step"]["landed"]
        self.assertEqual(landed["inside"], {"width": 101, "height": 51})
        self.assertEqual((landed["nearest"][0]["direction"], landed["nearest"][0]["size"]),
                         ("above right", {"width": 37, "height": 12}))
        elsewhere, _ = self.miss(x=8, y=60)                                   # the white screen, nothing its way
        self.assertIn("nothing is drawn near it: the control is somewhere else", elsewhere["step"]["nothing_changed"])

    def test_a_click_without_a_screenshot_gets_no_landed_image(self):
        self.box.press = lambda args, **kwargs: None
        result = self.click(screenshot=False)
        self.assertNotIn("landed", json.loads(result[0]["text"])["step"])
        self.assertEqual([part["type"] for part in result], ["text"])

    def test_a_refused_input_is_journaled_with_what_the_agent_wanted(self):
        with open(os.path.join(self.box.root, "control.json"), "w") as f:
            json.dump({"mode": "human", "by": "human-bar", "ts": time.time()}, f)
        with self.assertRaises(m.ToolError):
            self.click(intent="open the menu")
        m._STEP_QUEUE.join()
        refused = m.screen_journal().events(kinds=["refused"])
        self.assertEqual((refused[0]["intent"], refused[0]["control"]["by"]), ("open the menu", "human-bar"))

    def test_history_reads_steps_back_and_shows_one_from_several_angles(self):
        self.click(intent="press the gray button", expect="it turns green")
        listing = json.loads(m.t_history({"sandbox_id": self.box.id})[0]["text"])
        self.assertEqual([(e["kind"], e.get("intent")) for e in listing["events"]], [("step", "press the gray button")])
        views = m.t_history({"step": "sbx_5e5e5e5e:1"})
        captions = [p["text"] for p in views[1:] if p["type"] == "text"]
        expected = ["before / during / after", "changed areas outlined on the result",
                    "zoom around (200, 145): before | after, 2x"]
        for caption, label in zip(captions[:3], expected):
            self.assertTrue(caption.startswith(label + " ("), caption)
        metadata = [json.loads(caption.rsplit(") ", 1)[1]) for caption in captions[:3]]
        self.assertEqual(len(metadata[0]["tiles"]), 2)
        self.assertTrue("geometry" in metadata[1] or "unstamped" in metadata[1])
        self.assertEqual(len(metadata[2]["tiles"]), 2)
        self.assertEqual(sum(1 for p in views if p["type"] == "image"), 3)

    def test_history_is_not_buried_under_a_strip_that_blinks(self):
        self.click(intent="press the gray button")
        m._STEP_QUEUE.join()
        journal, now = m.screen_journal(), time.time()
        for k in range(30):                    # what the agent screen's recorder writes for a blinking strip
            journal.event("change", "recorder", t=now + 1 + k, card=self.box.label, owner=self.box.id, actor="app",
                          changed={"share": 0.01, "boxes": [[39, 2, 917, 32]]})
        listing = json.loads(m.t_history({"sandbox_id": self.box.id, "limit": 8})[0]["text"])
        self.assertEqual([(e["kind"], e.get("times"), e.get("intent")) for e in listing["events"]],
                         [("change", 30, None), ("step", None, "press the gray button")])
        self.assertLess(listing["events"][0]["first_at"], listing["events"][0]["at"])


if __name__ == "__main__":
    unittest.main()
