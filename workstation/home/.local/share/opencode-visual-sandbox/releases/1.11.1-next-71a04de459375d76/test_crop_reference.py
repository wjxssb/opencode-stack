import unittest
from types import SimpleNamespace

from PIL import Image

import server


class Crops(unittest.TestCase):
    def setUp(self):
        self.image = Image.new("RGB", (1600, 1000))
        self.ctx = ((12, 42, "1", ("local",), 0, 0, 1600, 1000, 2),)
        self.image.info["window_context"] = self.ctx
        self.box = SimpleNamespace(id="private", views={
            "original-full": {"view_id": "original-full", "time":server.time.monotonic(), "window_context": self.ctx,
                              "region": {"x": 0, "y": 0, "width": 1600, "height": 1000},
                              "width": 800, "height": 500, "source_pixels_per_image_pixel": {"x": 2, "y": 2}}})
        self.args = {"region": {"x": 5, "y": 60, "width": 50, "height": 110}, "scale": 3}

    def test_unbound_crop_can_be_repeated_in_the_original_picture(self):
        alternative = server.scaled_crop_reference(self.box, self.image, self.args)["sandbox_screenshot"]
        self.assertEqual(alternative["sandbox_id"], "private")
        self.assertEqual(alternative["region"], self.args["region"])
        self.assertEqual(server.view_region(self.box, alternative["view_id"], alternative["region"]),
                         {"x": 10, "y": 120, "width": 100, "height": 220})
        self.assertNotIn("view_id", self.args)

    def test_explicit_view_new_window_or_native_resolution(self):
        self.assertIsNone(server.scaled_crop_reference(self.box, self.image, dict(self.args, view_id="original-full")))
        self.image.info["window_context"] = (("new client",),)
        self.assertIsNone(server.scaled_crop_reference(self.box, self.image, self.args))
        self.image.info["window_context"] = self.ctx
        self.box.views["original-full"].update(width=1600, height=1000)
        self.assertIsNone(server.scaled_crop_reference(self.box, self.image, self.args))


class RenderedAmbiguity(unittest.TestCase):
    """An unbound crop that also fits the last resized picture returns both readings as separate observations."""
    def setUp(self):
        from PIL import ImageDraw
        self.image = Image.new("RGB", (1600, 1000), "white")
        ImageDraw.Draw(self.image).rectangle((100, 600, 199, 699), fill=(0, 160, 0))   # only at screen (100..199, 600..699)
        self.ctx = ((12, 42, "1", ("local",), 0, 0, 1600, 1000, 2),)
        self.image.info["window_context"] = self.ctx
        self.box = SimpleNamespace(id="private", gui=True, views={}, issued={})
        _, self.full = server.image_view(self.image, {"max_side": 800}, self.box)       # the resized desktop (x0.5)
        self.args = {"region": {"x": 50, "y": 300, "width": 50, "height": 50}, "scale": 2, "grid": False}
        _, self.crop = server.image_view(self.image, self.args, self.box)               # old meaning: screen pixels

    def test_both_readings_are_kept_with_lineage_and_requested_last(self):
        picture, note = server.unattached_crop_view(self.box, self.image, self.args, self.crop)
        alt = self.box.views[note["on_resized_picture"]["view_id"]]
        self.assertEqual(alt["region"], {"x": 100, "y": 600, "width": 100, "height": 100})
        self.assertEqual(alt["spatial"]["parent_id"], self.full["view_id"])
        self.assertEqual(note["requested"]["view_id"], self.crop["view_id"])
        self.assertEqual(list(self.box.views)[-1], self.crop["view_id"])
        self.assertEqual(self.box.views[self.crop["view_id"]]["region"], self.args["region"])
        from io import BytesIO
        import base64
        shown = Image.open(BytesIO(base64.b64decode(picture["data"]))).convert("RGB")
        self.assertEqual(shown.size, (100, 100))
        self.assertEqual(shown.getpixel((50, 50)), (0, 160, 0))

    def test_no_second_reading_when_bound_unscaled_or_outside(self):
        self.assertIsNone(server.unattached_crop_view(self.box, self.image, dict(self.args, view_id=self.full["view_id"]), self.crop))
        big = {"region": {"x": 700, "y": 300, "width": 300, "height": 50}}
        _, crop = server.image_view(self.image, big, self.box)
        self.assertIsNone(server.unattached_crop_view(self.box, self.image, big, crop))
        box = SimpleNamespace(id="native", gui=True, views={}, issued={})
        server.image_view(self.image, {}, box)
        _, crop = server.image_view(self.image, self.args, box)
        self.assertIsNone(server.unattached_crop_view(box, self.image, self.args, crop))
