"""What a press aims at is known to be, and what each step's intent still rests on (target_evidence + server)."""
import json
import shutil
import types
import unittest
from unittest import mock

from PIL import Image, ImageDraw, ImageFont

import server
import target_evidence as te


def screen_with(tiles, size=(400, 300), background=(240, 240, 240)):
    """A screen picture with framed tiles: (x, y, w, h, fill, text)."""
    pic = Image.new("RGB", size, background)
    d = ImageDraw.Draw(pic)
    for x, y, w, h, fill, text in tiles:
        d.rectangle((x, y, x + w - 1, y + h - 1), fill=fill, outline=(20, 20, 20))
        if text:
            font = ImageFont.load_default(size=h * 3 // 5) if hasattr(ImageFont, "load_default") else None
            d.text((x + w // 2, y + h // 2), text, fill=(0, 0, 0), font=font, anchor="mm")
    return pic


class Colours(unittest.TestCase):
    def test_families(self):
        for rgb, name in [((221, 51, 51), "red"), ((51, 102, 221), "blue"), ((51, 170, 68), "green"),
                          ((238, 136, 51), "orange"), ((221, 204, 51), "yellow"), ((153, 51, 204), "purple"),
                          ((17, 17, 17), "black"), ((238, 238, 238), "white"), ((128, 128, 128), "grey")]:
            self.assertEqual(te.colour_name(rgb), name, rgb)

    def test_only_an_intent_choosing_one_colour_is_judged(self):
        self.assertEqual(te.colour_mismatch("Pick the blue colour swatch", (221, 51, 51)), "blue")
        self.assertIsNone(te.colour_mismatch("Pick the blue colour swatch", (51, 102, 221)))
        self.assertIsNone(te.colour_mismatch("Draw a red star", (51, 102, 221)))          # not choosing a colour
        self.assertIsNone(te.colour_mismatch("Pick blue or red colour", (51, 170, 68)))   # two colours named
        self.assertIsNone(te.colour_mismatch(None, (51, 170, 68)))


class Labels(unittest.TestCase):
    def test_wanted_token(self):
        self.assertEqual(te.wanted_token("Press 3"), "3")
        self.assertEqual(te.wanted_token("Press × key"), "*")
        self.assertEqual(te.wanted_token("press AC"), "AC")
        self.assertIsNone(te.wanted_token("Press 3 in row 2"))
        self.assertIsNone(te.wanted_token("Select the eraser tool"))

    def test_only_letters_and_digits_contradict(self):
        self.assertEqual(te.label_mismatch("Press 3", "5"), "3")
        self.assertIsNone(te.label_mismatch("Press 3", "3"))
        self.assertIsNone(te.label_mismatch("Press 3", "+"))        # a misread symbol never refuses
        self.assertIsNone(te.label_mismatch("Press .", "+"))
        self.assertIsNone(te.label_mismatch("Select the eraser", "A"))

    def test_tooltip_agreement(self):
        self.assertTrue(te.tooltip_agrees("Select the eraser tool", "Eraser"))
        self.assertFalse(te.tooltip_agrees("Select the eraser tool", "Paint bucket"))
        self.assertIsNone(te.tooltip_agrees(None, "Eraser"))

    def test_confirms(self):
        self.assertTrue(te.confirms({"known_by": "label", "label": "Save"}, "press Save"))
        self.assertFalse(te.confirms({"known_by": "label", "label": "Load"}, "press Save"))
        self.assertTrue(te.confirms({"known_by": "glyph", "glyph": "3"}, "Press 3"))
        self.assertFalse(te.confirms({"known_by": "glyph", "glyph": "A"}, "Select the triangle tool"))
        self.assertTrue(te.confirms({"known_by": "colour", "rgb": [51, 102, 221]}, "Pick the blue colour"))
        self.assertFalse(te.confirms({"known_by": "picture_only"}, "Select the eraser tool"))
        self.assertFalse(te.confirms({"known_by": "label", "label": "5", "mismatch": "x"}, "Press 3"))


class Basis(unittest.TestCase):
    def test_solid_swatch_is_known_by_colour_and_contradicts(self):
        pic = screen_with([(100, 100, 20, 20, (221, 51, 51), None), (124, 100, 20, 20, (51, 102, 221), None)])
        red = te.basis(pic, 110, 110, intent="Pick the blue colour swatch")
        self.assertEqual((red["known_by"], red["colour"]), ("colour", "red"))
        self.assertIn("blue", red["mismatch"])
        blue = te.basis(pic, 134, 110, intent="Pick the blue colour swatch")
        self.assertNotIn("mismatch", blue)

    def test_icon_tile_is_picture_only(self):
        pic = screen_with([(100, 100, 25, 25, (250, 250, 250), None)])
        d = ImageDraw.Draw(pic)
        d.polygon([(112, 104), (120, 112), (112, 120), (104, 112)], fill=(30, 30, 30))   # a diamond icon
        found = te.basis(pic, 112, 112, intent="Select the eraser tool")
        self.assertIn(found["known_by"], ("picture_only",))
        self.assertNotIn("mismatch", found)

    def test_a_large_region_is_not_a_control(self):
        pic = screen_with([(10, 10, 300, 200, (255, 255, 255), None)])
        self.assertEqual(te.basis(pic, 150, 100, intent="Pick the red colour")["known_by"], "picture_only")

    def test_a_named_part_wins(self):
        pic = Image.new("RGB", (50, 50))
        found = te.basis(pic, 5, 5, part={"name": "Save", "role": "push button"}, intent="press Save")
        self.assertEqual(found, {"known_by": "name", "name": "Save", "role": "push button"})

    @unittest.skipUnless(shutil.which("tesseract"), "tesseract")
    def test_key_label_read_and_contradicts(self):
        pic = screen_with([(100, 100, 60, 40, (255, 255, 255), "5"), (164, 100, 60, 40, (255, 255, 255), "3")])
        five = te.basis(pic, 130, 120, intent="Press 3")
        if five["known_by"] == "picture_only":
            self.skipTest("this tesseract does not read the default font")
        self.assertEqual(five.get("glyph") or five.get("label"), "5")
        self.assertIn("mismatch", five)
        three = te.basis(pic, 194, 120, intent="Press 3")
        self.assertNotIn("mismatch", three)


ROWS = "Start Original Levels", "Start Custom Levels", "Difficulty: Easy", "Back"


def menu(rows=ROWS, light=True):
    """A game's menu: rows of words 26 px apart on a picture, nothing drawn around them."""
    pic = Image.new("RGB", (640, 300))
    pic.putdata([(int(20 + 30 * y / 300 + 9 * ((x * 7 + y * 13) % 5)), 40 + (x * y) % 11, 70 + x * 60 // 640) if light else (235, 238 - (x * y) % 7, 232)
                 for y in range(300) for x in range(640)])
    d = ImageDraw.Draw(pic)
    for i, row in enumerate(rows):
        d.text((40, 60 + 26 * i), row, fill=(240, 240, 240) if light else (30, 30, 40), font=ImageFont.load_default(size=16), anchor="lm")
    return pic


@unittest.skipUnless(te.shutil.which("tesseract"), "no tesseract")
class WordsWithoutAFrame(unittest.TestCase):
    """A row of a game's menu is no control anything can name: what a press on it hit is told by its words (2026-12-24)."""

    def test_the_row_that_was_hit_is_named_and_not_its_neighbour(self):
        for light in (True, False):
            pic = menu(light=light)
            for i, row in enumerate(ROWS):
                with self.subTest(row, light=light):
                    self.assertEqual(te.line_at(pic, 70, 60 + 26 * i), row)
        self.assertEqual(te.basis(menu(), 110, 86, intent="Start Original Levels"), {"known_by": "label", "label": "Start Custom Levels", "read": "line"})

    def test_a_column_further_off_is_another_text(self):
        pic = menu()
        ImageDraw.Draw(pic).text((260, 60 + 26 * 3), "Michael", fill=(240, 240, 240), font=ImageFont.load_default(size=16), anchor="lm")
        self.assertEqual((te.line_at(pic, 60, 138), te.line_at(pic, 285, 138)), ("Back", "Michael"))

    def test_half_a_word_at_the_edge_of_what_is_looked_at_is_left_out(self):
        pic = menu(("Select a set of levels here and press Escape to go back to the menu",))
        words = te.line_at(pic, 300, 60).split()
        self.assertGreater(len(words), 3)
        self.assertLess(set(words), set("Select a set of levels here and press Escape to go back to the menu".split()))

    def test_nothing_is_read_where_no_words_are(self):
        with mock.patch.object(te, "_words_on", side_effect=AssertionError("nothing to read")):
            self.assertIsNone(te.line_at(Image.new("RGB", (640, 300), (12, 30, 60)), 300, 150))                     # a bare place costs nothing
        self.assertIsNone(te.line_at(menu(), 500, 250))
        self.assertEqual(te.basis(menu(), 500, 250, intent="Start"), {"known_by": "picture_only"})
        self.assertIsNone(te.line_at(menu(), 70, 200))                                                               # below the last row
        with mock.patch.object(te, "_words_on", side_effect=[[(("1",), 60, 60, 90, 40, 91.0, "Back")], [(("1",), 90, 80, 120, 50, 90.0, "Beck")]]):
            self.assertIsNone(te.line_at(menu(), 70, 138))                                                           # two readings that differ say nothing
        with mock.patch.object(te, "_words_on", return_value=[]):
            self.assertIsNone(te.line_at(menu(), 70, 138))

    def test_it_confirms_only_an_intent_that_names_all_of_it(self):
        custom = {"known_by": "label", "label": "Start Custom Levels", "read": "line"}
        self.assertFalse(te.confirms(custom, "点子菜单 Start Original Levels，进入第一关"))
        self.assertTrue(te.confirms(custom, "Open Start Custom Levels"))
        self.assertFalse(te.confirms({**custom, "label": "12"}, "Press 12"))
        self.assertTrue(te.confirms({"known_by": "label", "label": "Start Custom Levels"}, "start the game"))        # a framed button, as before

    def test_the_answer_of_the_press_says_the_words(self):
        box = fake_box(step={"tool": "sandbox_click"}, target_basis={"known_by": "label", "label": "Start Custom Levels", "read": "line"},
                       windows=lambda: [], app=types.SimpleNamespace(poll=lambda: None))
        with mock.patch.multiple(server, settle=lambda *_a, **_k: True, app_opened=lambda *_a: (None, False), may_play=lambda *_a, **_k: None,
                                 public_control=lambda *_a: {}, read_control=lambda *_a: {}):
            def told(after):
                return json.loads(server.observation(box, {"screenshot": False}, after)[0]["text"]).get("target")
            self.assertEqual(told({"clicked": {}}), {"text": "Start Custom Levels"})
            box.step = {"tool": "sandbox_key"}                                   # an answer that is not of that press does not speak of it
            self.assertIsNone(told({"keys": ["a"]}))
            box.step = None
            self.assertIsNone(told(None))


def fake_box(**kw):
    return types.SimpleNamespace(gui=True, display=99, id="sbx_t", target=None, views={}, **kw)


class IdentifyTarget(unittest.TestCase):
    def setUp(self):
        self.pic = screen_with([(100, 100, 20, 20, (221, 51, 51), None), (100, 124, 20, 20, (51, 102, 221), None)])
        self.box = fake_box(last_capture=self.pic)
        patch = mock.patch.object(te, "x_control", return_value=None)
        patch.start()
        self.addCleanup(patch.stop)

    def press(self, x, y, intent):
        self.box.last_capture = self.pic
        server.identify_target(self.box, {"intent": intent, "_press": True}, x, y)

    def test_contradiction_is_refused_once_then_sent(self):
        with self.assertRaises(server.ToolError) as caught:
            self.press(110, 110, "Pick the blue colour swatch")
        self.assertEqual(caught.exception.code, "TARGET_MISMATCH")
        self.assertFalse(caught.exception.receipt["input_dispatched"])
        self.assertEqual(server.SOFT["TARGET_MISMATCH"], "NOT_SENT_TARGET_MISMATCH")
        self.press(110, 110, "Pick the blue colour swatch")                     # insisted: sent
        self.assertTrue(self.box.target_basis["mismatch_overridden"])

    def test_waiver_is_for_the_very_next_press_only(self):
        with self.assertRaises(server.ToolError):
            self.press(110, 110, "Pick the blue colour swatch")
        self.press(110, 134, "Pick the blue colour swatch")                     # another press in between
        with self.assertRaises(server.ToolError):
            self.press(110, 110, "Pick the blue colour swatch")

    def test_remembered_tooltip_contradicts(self):
        self.box.known_controls = {(100, 124, 20, 20): {"tooltip": "Paint bucket", "step": "sbx_t:1"}}
        pic = screen_with([(100, 124, 20, 20, (250, 250, 250), None)])
        ImageDraw.Draw(pic).line((104, 128, 116, 140), fill=(0, 0, 0), width=2)   # an icon, not a swatch
        self.pic = pic
        with mock.patch.object(te, "drawn_control", return_value=[100, 124, 20, 20]):
            with self.assertRaises(server.ToolError) as caught:
                self.press(110, 134, "Select the eraser tool")
        self.assertIn("Paint bucket", str(caught.exception))
        with mock.patch.object(te, "drawn_control", return_value=[100, 124, 20, 20]):
            self.press(110, 134, "Select the paint bucket")
        self.assertEqual(self.box.target_basis["known_by"], "tooltip")
        self.assertNotIn("mismatch", self.box.target_basis)

    def test_no_evidence_without_a_private_display(self):
        self.box.display = None
        self.press(110, 110, "Pick the blue colour swatch")
        self.assertIsNone(self.box.target_basis)


class Claims(unittest.TestCase):
    def step(self, n, tool="sandbox_click", intent=None):
        return {"id": f"sbx_t:{n}", "tool": tool, "intent": intent}

    def test_picture_only_claim_stays_open_until_a_tooltip_confirms(self):
        box = fake_box()
        server.record_claim(box, self.step(1, intent="Select the eraser tool"),
                            {"known_by": "picture_only", "control_rect": [10, 10, 25, 25]})
        self.assertEqual([c["status"] for c in box.claims], ["open"])
        server.record_claim(box, self.step(2, tool="sandbox_hover", intent="what is it"),
                            {"known_by": "tooltip", "tooltip": "Eraser", "control_rect": [10, 10, 25, 25]})
        self.assertEqual([c["status"] for c in box.claims], ["confirmed"])
        self.assertEqual(box.known_controls[(10, 10, 25, 25)]["tooltip"], "Eraser")

    def test_tooltip_that_says_otherwise_contradicts(self):
        box = fake_box()
        server.record_claim(box, self.step(1, intent="Select the eraser tool"),
                            {"known_by": "picture_only", "control_rect": [10, 10, 25, 25]})
        server.record_claim(box, self.step(2, tool="sandbox_hover"),
                            {"known_by": "tooltip", "tooltip": "Paint bucket", "control_rect": [10, 10, 25, 25]})
        self.assertEqual(box.claims[0]["status"], "contradicted")

    def test_choosing_a_sibling_replaces_the_claim(self):
        box = fake_box()
        server.record_claim(box, self.step(1, intent="Select the eraser tool"),
                            {"known_by": "picture_only", "control_rect": [10, 10, 25, 25]})
        server.record_claim(box, self.step(2, intent="Select the pencil tool"),
                            {"known_by": "picture_only", "control_rect": [10, 39, 25, 25]})
        self.assertEqual([c["status"] for c in box.claims], ["replaced", "open"])

    def test_answers_carry_open_claims_and_documents(self):
        box = fake_box(claims=[{"step": "sbx_t:1", "intent": "Select the eraser tool", "known_by": "picture_only",
                                "status": "open", "rect": [1, 1, 2, 2]},
                               {"step": "sbx_t:2", "intent": "Pick blue colour", "known_by": "colour",
                                "status": "confirmed", "rect": [5, 5, 2, 2]}])
        content = [{"type": "text", "text": json.dumps({"sandbox_id": "sbx_t"})}]
        note = json.loads(server.attach_evidence(box, content)[0]["text"])
        self.assertEqual([c["step"] for c in note["unconfirmed"]], ["sbx_t:1"])
        self.assertIn("Report done only on evidence", note["before_done"])
        self.assertNotIn("documents", note)

    def test_document_states(self):
        class Docs:
            def __init__(self):
                self.now = {b"a.txt": (1, 2, 3, 4), b"b.txt": (1, 3, 3, 4)}

            def stamps(self):
                return self.now
        box = fake_box(documents=Docs(), document_stamps0={b"a.txt": (1, 2, 3, 4), b"b.txt": (1, 3, 3, 4)})
        self.assertEqual([d["since_opened"] for d in server.document_states(box)], ["unchanged", "unchanged"])
        box.documents.now = {b"a.txt": (1, 2, 9, 5)}
        self.assertEqual([d["since_opened"] for d in server.document_states(box)], ["written", "gone"])


class Learning(unittest.TestCase):
    def test_a_tooltip_confirmed_press_is_learnable_and_a_guess_is_not(self):
        box = fake_box()
        hover = {"id": "sbx_t:1", "tool": "sandbox_hover", "intent": None, "view": {"view_id": "view_1111222233334444"}}
        server.record_claim(box, hover, {"known_by": "tooltip", "tooltip": "Eraser", "control_rect": [10, 10, 25, 25],
                                         "appearance": "a" * 64})
        guess = {"id": "sbx_t:2", "tool": "sandbox_click", "intent": "Select the pencil", "view": {"view_id": "view_5555666677778888"}}
        server.record_claim(box, guess, {"known_by": "picture_only", "control_rect": [10, 39, 25, 25]})
        self.assertIsNone(getattr(box, "learnable_meaning", None))
        press = {"id": "sbx_t:3", "tool": "sandbox_click", "intent": "Select the eraser tool", "view": {"view_id": "view_5555666677778888"}}
        server.record_claim(box, press, {"known_by": "tooltip", "tooltip": "Eraser", "tooltip_step": "sbx_t:1",
                                         "control_rect": [10, 10, 25, 25]})
        learned = box.learnable_meaning
        self.assertEqual((learned["feature"], learned["hover_view"]), ("a" * 64, "view_1111222233334444"))
        self.assertEqual(learned["label"], server.verified_nav.key("Eraser"))

    def test_a_contradicted_press_is_not_learnable(self):
        box = fake_box(known_controls={(10, 10, 25, 25): {"tooltip": "Paint bucket", "step": "sbx_t:1",
                                                           "appearance": "a" * 64, "hover_view": "view_1111222233334444"}})
        press = {"id": "sbx_t:3", "tool": "sandbox_click", "intent": "Select the eraser tool", "view": {"view_id": "view_5"}}
        server.record_claim(box, press, {"known_by": "tooltip", "tooltip": "Paint bucket", "control_rect": [10, 10, 25, 25],
                                         "mismatch": "m", "mismatch_overridden": True})
        self.assertIsNone(getattr(box, "learnable_meaning", None))

    def test_appearance_ignores_position(self):
        pic = screen_with([(10, 10, 24, 24, (200, 40, 40), None), (100, 60, 24, 24, (200, 40, 40), None),
                           (10, 60, 24, 24, (40, 40, 200), None)])
        self.assertEqual(server.appearance(pic, (10, 10, 24, 24)), server.appearance(pic, (100, 60, 24, 24)))
        self.assertNotEqual(server.appearance(pic, (10, 10, 24, 24)), server.appearance(pic, (10, 60, 24, 24)))

    def test_window_and_click_helpers(self):
        self.assertEqual(server.focused_title({"windows": [{"title": "A"}, {"title": "B", "keyboard_focus": True}]}), "B")
        self.assertIsNone(server.focused_title({"windows": [{"title": "A"}, {"title": "B"}]}))
        self.assertTrue(server.args_left_single({"clicked": {"button": "left", "count": 1}}))
        self.assertFalse(server.args_left_single({"clicked": {"button": "right", "count": 1}}))
        self.assertFalse(server.args_left_single({"clicked": {"button": "left", "count": 2}}))


class Diagnosis(unittest.TestCase):
    def test_stages(self):
        import visual_context
        refused = visual_context.diagnose({"status": "NOT_SENT_TARGET_MISMATCH", "reason": "x"}, {})
        self.assertEqual(refused["stage"], "target_identity")
        sent_against = visual_context.diagnose({"step": {"id": "s:1", "target": {"known_by": "colour", "mismatch": "m"}}}, {})
        if sent_against:
            self.assertEqual(sent_against["stage"], "target_identity")


if __name__ == "__main__":
    unittest.main()
