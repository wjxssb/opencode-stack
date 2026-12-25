"""One answer, one note: what OpenCode hands an agent's script is an object, never a string.

OpenCode joins an answer's text parts with a line break and parses the result: one JSON value is an object the
script reads fields of, anything else is a string whose fields are all undefined (2026-11-10: a scroll's answer
had two captions behind its note; the script returned {} and the agent went on with a view id of its own).
Fixture tests: no X server."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal

import server as m

IMAGE = {"type": "image", "data": "AAAA", "mimeType": "image/png"}


def text(value):
    return {"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}


def as_the_script_sees_it(content):
    """What OpenCode's code mode gives a script for an answer: the joined text parsed, or the string itself."""
    joined = "\n".join(part["text"] for part in content if part["type"] == "text")
    try:
        return json.loads(joined)
    except ValueError:
        return joined


from test_input_backend import recorded_pointer


class OneNote(unittest.TestCase):
    def test_a_caption_before_an_image_names_that_image_in_the_note(self):
        content = [text({"scrolled": {"amount": 1}, "image": {"view_id": "view_b"}}), text("before the scroll (before_image):"),
                   dict(IMAGE, data="AAAB"), text("after the scroll:"), dict(IMAGE, data="AAAC")]
        self.assertIsInstance(as_the_script_sees_it(content), str)              # what it was
        out = m.one_note(content)
        self.assertEqual([part["type"] for part in out], ["text", "image", "image"])
        self.assertEqual([part["data"] for part in out[1:]], ["AAAB", "AAAC"])
        seen = as_the_script_sees_it(out)
        self.assertEqual((seen["image"]["view_id"], seen["scrolled"]), ("view_b", {"amount": 1}))
        self.assertEqual(seen["images"], [{"index": 1, "shows": "before the scroll (before_image)"},
                                         {"index": 2, "shows": "after the scroll"}])

    def test_a_second_note_gives_its_fields_and_what_differs_is_kept_apart(self):
        out = m.one_note([text({"status": "NOT_SENT", "image": {"view_id": "a"}, "sandbox_id": "s"}),
                          text({"sandbox_id": "s", "image": {"view_id": "b"}, "windows": [1]}), IMAGE,
                          text({"adjusted": [{"argument": "max_side"}]})])
        seen = as_the_script_sees_it(out)
        self.assertEqual((seen["status"], seen["image"], seen["windows"], seen["adjusted"]),
                         ("NOT_SENT", {"view_id": "a"}, [1], [{"argument": "max_side"}]))
        self.assertEqual(seen["also"], [{"image": {"view_id": "b"}}])
        self.assertEqual(len(out), 2)

    def test_other_text_is_the_notes_text(self):
        rows = "$ ls\nnotes.txt  todo.md\n$ "
        seen = as_the_script_sees_it(m.one_note([text({"mode": "terminal"}), text(rows), IMAGE, text("and a line after")]))
        self.assertEqual(seen["text"], rows + "\n\nand a line after")
        self.assertNotIn("images", seen)

    def test_a_field_the_tool_wrote_is_never_written_over(self):
        seen = as_the_script_sees_it(m.one_note([text({"images": 3, "text": "kept"}), text("a caption:"), IMAGE, text("more\nrows")]))
        self.assertEqual((seen["images"], seen["text"]), (3, "kept"))
        self.assertEqual((seen["images_"], seen["text_"]), ([{"index": 1, "shows": "a caption"}], "more\nrows"))

    def test_an_answer_with_one_text_or_without_a_note_is_left_alone(self):
        for content in ([text({"a": 1}), IMAGE], [text("12 rows of text"), text("more")], [IMAGE, text("x")], [], None,
                        [text("[1, 2]"), text("x")]):
            self.assertIs(m.one_note(content), content)

    def test_what_the_first_part_carries_besides_text_is_kept(self):
        out = m.one_note([dict(text({"a": 1}), annotations={"audience": ["assistant"]}), text("x:"), IMAGE])
        self.assertEqual(out[0]["annotations"], {"audience": ["assistant"]})


class Screen:
    id = "sbx_answers"; gui = True; window = None; env = {"DISPLAY": ":answers-test"}
    app = Mock(); app.poll.return_value = None

    def __init__(self):
        self.image = Image.new("RGB", (160, 120), "white")
        draw = ImageDraw.Draw(self.image)
        for y in range(120):
            draw.line((0, y, 159, y), fill=(y * 13 % 256, y * 7 % 256, y * 3 % 256))

    def capture(self):
        image = self.image.copy()
        image.info["window_context"] = (("window", 731, 0, 0, 160, 120),)
        return image

    def geometry(self):
        return self.image.size

    def windows(self):
        return []

    def check(self):
        pass


@recorded_pointer(m)
class WholeAnswers(unittest.TestCase):
    """Answers of the tools themselves, folded the way the request handler folds them."""

    def setUp(self):
        self.box = Screen()
        for name, value in (("get", lambda args: self.box), ("settle", lambda *a, **k: True)):
            patcher = patch.object(m, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_scroll_is_an_object_with_its_image_and_both_pictures_named(self):
        def wheel(args, **kwargs):
            if "click" in args:
                before = self.box.image.copy()
                self.box.image.paste(before.crop((0, 12, 160, 120)), (0, 0))
        _, view = m.image_view(self.box.capture(), {}, self.box)
        with patch.object(m, "run", side_effect=wheel):
            content = m.t_scroll({"view_id": view["view_id"], "x": 80, "y": 60})
        self.assertIsInstance(as_the_script_sees_it(content), str)              # the tool's parts, before the fold
        seen = as_the_script_sees_it(m.one_note(content))
        self.assertEqual(seen["scrolled"], {"direction": "down", "amount": 1})
        self.assertTrue(seen["image"]["view_id"].startswith("view_"))
        self.assertNotEqual(seen["image"]["view_id"], seen["before_image"]["view_id"])
        self.assertEqual([row["index"] for row in seen["images"]], [1, 2])
        self.assertIn("after the scroll", seen["images"][1]["shows"])

    def test_frames_are_one_note_and_a_caption_each(self):
        with patch.object(m.time, "sleep", lambda s: None):
            content = m.t_frames({"count": 3, "interval_ms": 100})
        seen = as_the_script_sees_it(m.one_note(content))
        self.assertEqual(len(seen["frames"]), 3)
        self.assertEqual([row["index"] for row in seen["images"]], [1, 2, 3])
        for row, frame in zip(seen["images"], seen["frames"]):
            self.assertIn(frame["image"]["view_id"] if "image" in frame else frame["view_id"], row["shows"])
        self.assertEqual(len([part for part in content if part["type"] == "image"]), 3)

    def test_an_error_with_a_hint_is_one_object(self):
        err = m.ToolError("INVALID_REGION", "region lies wholly outside the 160x120 screen")
        seen = as_the_script_sees_it(m.one_note(m.result_error(err)["content"]))
        self.assertIsInstance(seen, dict)


if __name__ == "__main__":
    unittest.main()
