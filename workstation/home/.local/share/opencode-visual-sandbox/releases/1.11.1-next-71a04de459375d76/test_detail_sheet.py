import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

import detail_sheet
import server


class Box(SimpleNamespace):
    def capture(self):
        return self.image.copy()

    def geometry(self):
        return self.image.size


def scene(factor=1):
    image = Image.new("RGB", (280, 190), "#e2e7ee")
    draw = ImageDraw.Draw(image)
    for i, color in enumerate(("#ed2854", "#12924d", "#2439bc")):
        x = 32 + 64 * i
        draw.rectangle((x, 58, x + 51, 89), outline="#303030", width=2, fill=color)
        draw.line((x + 9, 66, x + 19, 77), fill="white", width=2)
    return image.resize((280 * factor, 190 * factor), Image.Resampling.NEAREST)


class DetailSheet(unittest.TestCase):
    def make(self, factor=1, scale=2):
        self.box = Box(id="detail", gui=True, image=scene(factor))
        self.crop = dict(x=15 * factor, y=32 * factor, width=208 * factor, height=75 * factor)
        _, self.view = server.image_view(self.box.capture(), dict(region=self.crop, scale=scale), self.box)
        detail = server.inspection_detail(self.box.capture(), self.view, self.box, None)
        self.assertIsNotNone(detail)
        self.assertEqual(detail[1]["count"], 3)
        self.args = {"view_id": self.view["view_id"], "spot": "s2"}

    def test_spot_resolves_to_absolute_center_across_crop_and_device_scale(self):
        for factor, scale in ((1, 3), (2, 1), (2, 1.5)):
            with self.subTest(factor=factor, scale=scale):
                self.make(factor, scale)
                self.assertEqual(server.point(self.box, self.args), (122 * factor, 74 * factor))
                self.assertEqual(self.box.validation["detail_spot"], "s2")
                self.assertEqual(set(self.args), {"view_id", "spot"})

    def test_only_visible_complete_shapes_are_listed(self):
        # Cropping through a border must not create a new rectangular target.
        cropped = scene().crop((115, 30, 245, 115))
        self.assertEqual(len(detail_sheet.rectangles(cropped)), 1)
        self.assertEqual(detail_sheet.rectangles(Image.new("RGB", (50, 70), "white")), [])
        self.assertEqual(detail_sheet.rectangles(Image.new("RGB", (1280, 900))), [])

    def test_stale_bad_and_conflicting_references_cannot_dispatch(self):
        self.make()
        args = (dict(self.args, spot="s999"), dict(self.args, view_id="wrong"),
                dict(self.args, part="p2"), dict(self.args, x=1, y=2), {"spot": "s2"})
        with patch.object(server, "get", return_value=self.box), patch.object(server, "run") as send:
            for case in args:
                with self.subTest(case=case), self.assertRaises(server.ToolError):
                    server.t_click(case)
            # An edit at the left edge of this shape is outside the normal centre check.
            ImageDraw.Draw(self.box.image).rectangle((99, 63, 103, 68), fill="red")
            with self.assertRaises(server.ToolError) as failed:
                server.t_click(self.args)
            self.assertEqual(failed.exception.code, "STALE_VIEW")
            send.assert_not_called()

    def test_new_view_has_its_own_labels_and_unrelated_changes_are_allowed(self):
        self.make()
        ImageDraw.Draw(self.box.image).rectangle((2, 2, 8, 8), fill="red")
        self.assertEqual(server.point(self.box, self.args), (122, 74))
        _, whole = server.image_view(self.box.capture(), {}, self.box)
        with self.assertRaises(server.ToolError):
            server.point(self.box, dict(self.args, view_id=whole["view_id"]))
        with patch.object(detail_sheet, "rectangles") as detector:
            self.assertIsNone(server.inspection_detail(self.box.capture(), whole, self.box, False))
            detector.assert_not_called()

    def test_other_sheet_cannot_reuse_a_valid_label_in_either_direction(self):
        self.make()
        _, second = server.image_view(self.box.capture(), dict(region=self.crop, scale=3), self.box)
        detail = server.inspection_detail(self.box.capture(), second, self.box, True)
        self.assertEqual(detail[1]["count"], 3)
        self.assertEqual(server.point(self.box, {"view_id": second["view_id"], "spot": "s5"}), (122, 74))
        with patch.object(server, "get", return_value=self.box), patch.object(server, "run") as send:
            for args in (dict(self.args, spot="s5"), dict(self.args, view_id=second["view_id"])):
                with self.assertRaises(server.ToolError):
                    server.t_click(args)
            with self.assertRaises(server.ToolError):
                server.t_scroll({"spot": "s2"})
            send.assert_not_called()

    def test_flat_interiors_are_measured_from_the_view_and_echoed_on_dispatch(self):
        self.make()
        boxes = detail_sheet.rectangles(self.box.image.crop((15, 32, 223, 107)))
        self.assertEqual(len(boxes), 3)
        # The first has a contrasting line. Replace the second with an unmarked fill.
        ImageDraw.Draw(self.box.image).rectangle((98, 60, 145, 87), fill="#4488dd")
        _, view = server.image_view(self.box.capture(), {"region":self.crop, "scale":2}, self.box)
        _, description = server.inspection_detail(self.box.capture(), view, self.box, True, boxes=boxes)
        self.assertEqual(description["uniform_interiors"], {"s5":"blue #4488dd"})
        self.assertEqual(server.point(self.box, {"view_id":view["view_id"], "spot":"s5"}), (122,74))
        self.assertEqual(self.box.validation["observed_uniform_interior"], "blue #4488dd")
        self.assertIs(self.box.validation["goal_state_verified"], False)

    def test_antialiased_wide_colour_rims_survive_fractional_scale(self):
        original = Image.new("RGB", (170, 75), "#2b2d31")
        draw = ImageDraw.Draw(original)
        for i, color in enumerate(("#dd3333", "#33aa44", "#3366dd", "#eeeeee")):
            x = 5 + 30 * i
            draw.rectangle((x, 11, x + 19, 30), fill=color)
        big = original.resize((255, 113), Image.Resampling.BILINEAR)
        boxes = detail_sheet.rectangles(big)
        for i in range(4):
            x, y = (5 + 30 * i + 10) * 1.5, 31
            self.assertEqual(len([b for b in boxes if b[0] < x < b[2] and b[1] < y < b[3]]), 1)

    def test_dense_key_rows_keep_native_columns_on_the_enlarged_sheet(self):
        image = Image.new("RGB",(104,120),"white")
        boxes = [(8,3,96,16)]
        for y in (24,48,72,96):
            for x in (5,25,45,65,85):
                boxes.append((x,y,x+16,y+18))
        physical = detail_sheet.sheet(image,boxes,fit_native_labels=True)
        self.assertEqual(physical.size,(5*106,5*74))

    def test_small_window_hint_maps_exact_capture_without_default_detection(self):
        self.box = Box(id="desktop", gui=True, image=Image.new("RGB", (1200, 800)))
        pic = self.box.capture()
        win = (7, 12, "s", ("app",), 483, 198, 225, 390, 2)
        pic.info["window_context"] = (win,)
        with patch.object(detail_sheet, "rectangles") as detector:
            _, view = server.image_view(pic, {"max_side": 600}, self.box)
            hint = view["inspect_window"]["sandbox_screenshot"]
            self.assertFalse(hint["grid"])
            absolute = server.view_region(self.box, hint["view_id"], hint["region"])
            self.assertLessEqual(absolute["x"], 483)
            self.assertGreaterEqual(absolute["y"] + absolute["height"], 588)
            self.assertLess(absolute["width"], 245)
            detector.assert_not_called()
        pic.info["window_context"] = (win, (3, 45, "x", (), 3, 4, 900, 650, 2))
        _, second = server.image_view(pic, {}, self.box)
        self.assertNotIn("inspect_window", second)
