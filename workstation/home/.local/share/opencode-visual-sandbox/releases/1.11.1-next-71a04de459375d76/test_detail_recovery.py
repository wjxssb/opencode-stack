"""Current, window-scoped details for a named click that sent no input."""
import json
import base64
import io
import threading
import time
import unittest
from unittest.mock import patch
from PIL import Image, ImageDraw

import server
from test_detail_sheet import Box, scene


class CurrentDetails(unittest.TestCase):
    def setUp(self):
        self.owner = "ses_window_owner"
        self.enterContext(patch.object(server.CALL, "session", self.owner, create=True))
        self.image = scene()
        window = (9, 32, 155, ("local",), 0, 0, 280, 190, 2)
        self.image.info["window_context"] = (window,)
        self.identity = (9, 32, 155, ("local",), 280, 190)
        self.image.info["detail_scene"] = {"identity": self.identity, "bounds": (0, 0, 280, 190), "overlays": []}
        self.box = Box(id="sbx_local", owner=self.owner, gui=True, image=self.image,
                       operation_lock=threading.RLock(), steps=4)
        self.region = {"x": 15, "y": 32, "width": 208, "height": 75}
        _, self.old = server.image_view(self.image, {"region": self.region, "grid":False}, self.box)
        server.inspection_detail(self.image, self.old, self.box, True)
        server.remember_detail_region(self.box, self.image, self.old, 0)
        self.error = server.ToolError("NO_PARTS","no accessibility")
        self.error.receipt = {"phase":"PRE_INPUT", "input_dispatched":False, "replay_safe":False}

    def response(self):
        return server.current_detail_after_refusal(self.box, "sandbox_click", {"name":"Control"}, self.error,4)

    def add_automatic(self):
        region = {"x": 15, "y": 128, "width": 90, "height": 55}
        ImageDraw.Draw(self.image).rectangle((30, 139, 81, 170), fill="navy", outline="white", width=2)
        _, view = server.image_view(self.image, {"region": region, "grid": False}, self.box)
        self.assertEqual(server.inspection_detail(self.image, view, self.box, True)[1]["count"], 1)
        server.remember_detail_region(self.box, self.image, view, 0, automatic=True)
        return region

    def test_automatic_picture_preserves_explicit_scope_without_extending_its_age(self):
        previous = self.box.detail_region
        previous_at = previous["at"]
        self.add_automatic()
        self.assertIs(self.box.detail_region, previous)
        self.assertEqual(self.box.detail_region["at"], previous_at)
        self.box.views.clear()
        # Fresh pixels outside the shapes but inside the explicit crop must appear.
        self.image.putpixel((20, 39), (37, 56, 72))
        content = self.response()["content"]
        data = json.loads(content[0]["text"])
        self.assertEqual(data["image"]["region"], self.region)
        self.assertEqual(data["detail_sheet"]["count"], 3)
        self.assertIs(data["input_dispatched"], False)
        current = Image.open(io.BytesIO(base64.b64decode(content[1]["data"])))
        self.assertEqual(current.getpixel((5, 7)), (37, 56, 72))

    def test_expired_changed_or_obscured_explicit_shape_falls_back_to_valid_automatic_region(self):
        automatic = self.add_automatic()
        explicit = self.box.detail_region
        for key, value in (("at", time.monotonic() - 121), ("identity", ('foreign',)),
                           ("session", "another_session"), ("epoch", 35)):
            with self.subTest(key=key), patch.dict(explicit, {key: value}):
                body = json.loads(self.response()["content"][0]["text"])
                self.assertEqual(body["image"]["region"], automatic)
        self.image.info["detail_scene"]["overlays"].append((25, 60, 40, 74))
        self.assertEqual(json.loads(self.response()["content"][0]["text"])["image"]["region"], automatic)
        self.image.info["detail_scene"]["overlays"].append((16, 130, 40, 136))
        self.assertIsNone(self.response())
        self.image.info["detail_scene"]["overlays"].clear()
        ImageDraw.Draw(self.image).rectangle((15, 32, 223, 107), fill="yellow")
        self.assertEqual(json.loads(self.response()["content"][0]["text"])["image"]["region"], automatic)
        self.box.automatic_detail_region["at"] = time.monotonic() - 121
        self.assertIsNone(self.response())

    def test_seen_shapes_remain_available_after_view_pixel_cache_eviction(self):
        self.box.views.clear()
        with patch.object(server,"run") as send:
            content = self.response()["content"]
            send.assert_not_called()
        note = json.loads(content[0]["text"])
        self.assertIs(note["performed"],False)
        self.assertIs(note["input_dispatched"],False)
        self.assertEqual(note["error"],"NO_PARTS")
        self.assertEqual([p["type"] for p in content],["text","image","image"])
        self.assertNotEqual(note["image"]["view_id"],self.old["view_id"])
        self.assertEqual(note["next_click"]["choose_spot"],["s4","s5","s6"])
        args = {"spot":"s5", **note["next_click"]["arguments"]}
        self.assertEqual(server.point(self.box,args),(122,74))

    def test_the_text_does_not_repeat_where_the_pictures_lie(self):
        import visual_context
        self.image.info["display_environment"] = {"fingerprint": "fp-r"}
        part, view = server.image_view(self.image, {"region": self.region, "grid": False}, self.box)
        sheet, said = server.inspection_detail(self.image, view, self.box, True)
        note = {"sandbox_id": self.box.id, "image": view, "detail_sheet": said, "handback": {"did": {"sheet_tiles": said["tiles"]}},
                "frame": {"at": 1, "geometry": view["geometry"]}, "tiles": [], "frames": [dict(view, t_ms=68.4), dict(view, t_ms=317.0)],
                "after_earlier_steps": [{"step": "sbx_1:4", "geometry": view["geometry"], "analysis": {"job_id": "j1"}}]}
        read = visual_context.unrepeated(note)
        # lists of other things that have a place are no tiles: a program reads res.frames[0].view_id
        self.assertEqual([(f["view_id"], f["t_ms"], "geometry" in f) for f in read["frames"]], [(view["view_id"], 68.4, False), (view["view_id"], 317.0, False)])
        self.assertEqual(read["after_earlier_steps"], note["after_earlier_steps"])
        # each picture says it itself, in its own record
        self.assertEqual([sorted(p["_meta"][server.coordinate_mapping.GEOMETRY_META]) for p in (part, sheet)], [["geometry"], ["tiles"]])
        self.assertEqual(read["image"], {k: v for k, v in view.items() if k != "geometry"})
        self.assertEqual(read["detail_sheet"], {k: v for k, v in said.items() if k != "tiles"})
        self.assertEqual((read["handback"], read["tiles"]), ({"did": {}}, []))
        self.assertEqual(read["frame"], note["frame"])          # not a view of this answer: nothing else says where it lies
        self.assertIn("tiles", said)                            # what the answer was made from stays as it was
        for k in ("frames", "after_earlier_steps"):
            del read[k], note[k]
        self.assertLess(len(json.dumps(read)), len(json.dumps(note)) / 3)

    def test_a_changed_tile_drops_out_of_current_sheet(self):
        draw = ImageDraw.Draw(self.image)
        draw.rectangle((104,65,120,80),fill="red")
        result = self.response()
        self.assertEqual(json.loads(result["content"][0]["text"])["detail_sheet"]["count"],2)
        draw.rectangle((15,32,223,107),fill="yellow")
        self.assertIsNone(self.response())

    def test_different_caller_or_owner_cannot_use_region(self):
        with patch.object(server.CALL,"session","other-session"):
            self.assertIsNone(self.response())
        self.box.owner = "different_owner"
        with patch.object(server,"related",return_value=False):
            self.assertIsNone(self.response())

    def test_replaced_window_overlay_and_relinquished_control_withhold_images(self):
        scene = self.image.info["detail_scene"]
        scene["identity"] = (9,32,950,("local",),280,190)
        self.assertIsNone(self.response())
        scene["identity"] = self.identity
        scene["overlays"].append((50,60,51,61))
        self.assertIsNone(self.response())
        scene["overlays"].clear()
        for state in ({"mode":"human","epoch":0},{"mode":"agent","epoch":1}):
            with patch.object(server,"read_control",return_value=state):
                self.assertIsNone(self.response())

    def test_not_an_unsent_named_click_preserves_original_failure(self):
        self.error.receipt["input_dispatched"] = "UNKNOWN"
        self.assertIsNone(self.response())
        self.error.receipt["input_dispatched"] = False
        self.box.steps += 1
        self.assertIsNone(self.response())
        self.box.steps -= 1
        self.box.detail_region["at"] = time.monotonic()-121
        self.assertIsNone(self.response())
