import json
import unittest
from unittest.mock import patch

from PIL import Image

import detail_sheet
import server
from test_detail_sheet import Box, scene
from PIL import ImageDraw


class SmallWindowFirstLook(unittest.TestCase):
    def setUp(self):
        desktop = Image.new("RGB", (900, 620))
        panel = scene()
        desktop.paste(panel, (301, 220))
        client = (7, 30, "s", ("sample",), 301, 220, 280, 190, 2)
        self.scene = {"identity": (7, 30, "s", ("sample",), 280, 190),
                      "bounds": (301, 220, 581, 410), "overlays": []}
        desktop.info.update(window_context=(client,), detail_scene=self.scene)
        self.owner = "ses_window_owner"
        self.box = Box(id="sbx_one", gui=True, owner=self.owner, image=desktop, windows=lambda: [])
        self.control = {"mode": "agent", "epoch": 1}
        self.enterContext(patch.object(server.CALL, "session", self.owner, create=True))
        self.enterContext(patch.object(server, "get", return_value=self.box))
        self.enterContext(patch.object(server, "read_control", return_value=self.control))
        self.enterContext(patch.object(server, "settle", return_value=True))
        self.enterContext(patch.object(server, "read_parts", return_value=None))
        self.enterContext(patch.object(server, "app_opened", return_value=(None, False)))

    def look(self, **args):
        result = server.remember_returned(self.box, server.t_screenshot(args))
        return json.loads(result[0]["text"]), result[1:]

    def test_same_frame_different_bound_view_keeps_implicit_desktop(self):
        with patch.object(self.box, "capture", wraps=self.box.capture) as grab:
            body, images = self.look()
            self.assertEqual(grab.call_count, 1)
        main, local = body["image"], body["window_detail"]
        self.assertEqual(len(images), 3)
        self.assertEqual(main["view_id"], self.box.returned_view)
        self.assertEqual(main["sha256"], self.box.returned_sha)
        self.assertEqual(main["view_id"], next(reversed(self.box.views)))
        implicit = {"x": 202, "y": 110}
        self.assertTrue(server.assume_view(self.box, implicit))
        self.assertEqual(implicit["view_id"], main["view_id"])
        self.assertEqual(server.point(self.box, implicit), (202, 110))
        small = local["image"]["view_id"]
        self.assertNotEqual(small, main["view_id"])
        self.assertEqual(local["detail_sheet"]["count"], 3)
        self.assertEqual(server.point(self.box, {"spot": "s2", "view_id": small}), (423, 294))
        with self.assertRaises(server.ToolError):
            server.point(self.box, {"view_id": main["view_id"], "spot": "s2"})
        with self.assertRaises(server.ToolError):
            server.point(self.box, {"spot": "s2"})
        self.scene["overlays"].append((320, 250, 370, 290))
        with self.assertRaisesRegex(server.ToolError, "visible area changed"):
            server.point(self.box, {"spot": "s2", "view_id": small})

    def test_obscured_unfocused_human_or_semantic_windows_skip_detection(self):
        with patch.object(detail_sheet, "rectangles") as detect:
            with patch.object(server, "parts_note", return_value={"parts": ["p1 button"]}):
                self.assertEqual(len(self.look()[1]), 1)
            self.control["mode"] = "human"
            self.assertEqual(len(self.look()[1]), 1)
            self.control["mode"] = "agent"
            self.scene["overlays"] = [(400, 310, 460, 360)]
            self.assertEqual(len(self.look()[1]), 1)
            self.scene["overlays"] = []
            self.box.image.info.pop("detail_scene")
            self.assertEqual(len(self.look()[1]), 1)
            detect.assert_not_called()

    def test_large_window_and_insufficient_view_cache_only_return_primary(self):
        with patch.object(server, "VIEW_CACHE_BYTES", 900 * 620 * 3 + 1000), patch.object(detail_sheet, "rectangles") as detect:
            body, images = self.look()
            self.assertEqual(len(images), 1)
            self.assertIn(body["image"]["view_id"], self.box.views)
            detect.assert_not_called()
        self.box.image.info["window_context"] = ((7, 30, "s", ("sample",), 0, 0, 900, 620, 2),)
        self.scene["bounds"] = (0, 0, 900, 620)
        with patch.object(detail_sheet, "rectangles") as detect:
            self.assertEqual(len(self.look()[1]), 1)
            detect.assert_not_called()

    def test_post_click_shows_only_current_changed_line_and_preserves_main_binding(self):
        note, _ = self.look()
        ref = note["window_detail"]["image"]["view_id"]
        draw = ImageDraw.Draw(self.box.image)
        draw.text((491,226), "27", fill="black")
        after = {"clicked":{"x":423,"y":294}}
        self.box.app = unittest.mock.Mock()
        self.box.app.poll.return_value = None
        with patch.object(server,"may_play"):
            result = server.observation(self.box,{"view_id":ref},after)
        info = json.loads(result[0]["text"])
        self.assertLess(info["changed_area"]["source_regions"][0]["height"],64)
        self.assertEqual(len(result),3)
        self.assertEqual(info["image"]["region"]["width"],900)
        self.scene["overlays"] = [(310,225,430,260)]
        self.assertIsNone(server.focused_change_band(self.box,self.box.views[ref],self.box.capture(),after["clicked"]))

    def test_same_control_epoch_required_for_change_band(self):
        body, _ = self.look()
        ref = self.box.views[body["window_detail"]["image"]["view_id"]]
        ImageDraw.Draw(self.box.image).rectangle((350,228,366,235), fill="black")
        for state in ({"mode":"human","epoch":1},{"mode":"agent","epoch":2}):
            self.control.update(state)
            self.assertIsNone(server.focused_change_band(self.box,ref,self.box.capture(),{"y":294}))
