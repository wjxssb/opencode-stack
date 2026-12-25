import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

import server


class DocumentGraphics(unittest.TestCase):
    def setUp(self):
        self.image = Image.new("RGB", (1200, 800))
        self.window = (17, 94, "start", ("example",), 0, 0, 1199, 799, 2)
        self.image.info["window_context"] = (self.window,)
        self.box = SimpleNamespace(id="box", owner="ses_graphics")
        self.view = {"view_id": "current", "region": {"x": 0, "y": 0, "width": 1200, "height": 800},
                     "source_pixels_per_image_pixel": {"x": 2, "y": 2}}
        self.graphic = {"role": "canvas", "clipped": ["bottom"], "web_focus": True, "pid": 94,
                        "frame": [0, 0, 1199, 799], "visible": [9, 201, 950, 590]}
        self.enterContext(patch.object(server.CALL, "session", self.box.owner, create=True))

    def note(self, *, items=(), mode="agent"):
        note = {"control": {"mode": mode}, "parts": ["p1 button"] if items else []}
        server.describe_graphics(note, self.box, self.image, self.view, {"graphics": [self.graphic], "items": items})
        return note

    def test_read_only_region_is_bound_and_rounds_inwards(self):
        result = self.note()["document_graphics"][0]
        self.assertEqual(result["inspect"], {"view_id": "current", "sandbox_id": "box", "grid": False,
                         "region": {"x": 5, "y": 101, "width": 474, "height": 294}})
        self.assertEqual(result["clipped_edges"], ["bottom"])
        self.assertEqual(result["zoom_out"]["keys"], "ctrl+minus")

    def test_no_shortcut_for_named_focus_or_fitted_drawing(self):
        self.assertNotIn("zoom_out", self.note(items=[{"states": ["focused"]}])["document_graphics"][0])
        self.graphic["clipped"] = []
        self.assertNotIn("zoom_out", self.note()["document_graphics"][0])

    def test_unmatched_window_or_unowned_view_withholds_feedback(self):
        self.graphic["pid"] = 95
        self.assertNotIn("document_graphics", self.note())
        self.graphic["pid"] = 94
        self.image.info["window_context"] = (self.window, self.window)
        self.assertNotIn("document_graphics", self.note())
        self.image.info["window_context"] = (self.window,)
        self.assertNotIn("document_graphics", self.note(mode="human"))
        self.box.owner = "other_session"
        self.assertNotIn("document_graphics", self.note())
