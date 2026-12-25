import json
import unittest
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw
import os, tempfile
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
import server as m


from test_input_backend import recorded_pointer


class Box:
    """A private GUI screen whose wheel ticks move a striped page up by 12 pixels."""
    id = 'owned-view-fixture'
    gui = True
    display = "geometry-fixture"
    window = None
    env = {'DISPLAY': ':owned-test'}
    app = Mock()
    app.poll.return_value = None

    def __init__(self, size=(160, 120)):
        self.context = (('window', 731, 0, 0) + size,)
        self.image = Image.new('RGB', size, 'white')
        draw = ImageDraw.Draw(self.image)
        for y in range(size[1]):
            draw.line((0, y, size[0] - 1, y), fill=(y * 13 % 256, y * 7 % 256, y * 3 % 256))

    def capture(self):
        image = self.image.copy()
        image.info['window_context'] = self.context
        return image

    def geometry(self):
        return self.image.size

    def windows(self):
        return []

    def wheel(self, args, **kwargs):
        if 'click' in args:
            before = self.image.copy()
            self.image.paste(before.crop((0, 12) + before.size), (0, 0))


def note(result):
    return json.loads(result[0]['text'])


@recorded_pointer(m, clicks=True)
class ViewContract(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        _, self.view = m.image_view(self.box.capture(), {}, self.box)

    def scroll(self, args):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run', side_effect=self.box.wheel) as run, \
                patch.object(m, 'settle', return_value=True):
            return m.t_scroll(dict(args)), run

    def test_a_second_tick_on_the_first_screenshot_reaches_the_same_point(self):
        # The script reuses the first screenshot's view_id, as in the 2026-11-08 STALE_VIEW failure: the
        # page under it moved, the window did not.
        self.scroll({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
        second, run = self.scroll({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
        self.assertEqual(note(second)['action_receipt']['validation_scope'], 'window')
        self.assertIn(['xdotool', 'mousemove', '80', '60'], [call.args[0] for call in run.call_args_list])
        self.assertIn(['xdotool', 'click', '5'], [call.args[0] for call in run.call_args_list])

    def test_a_window_its_own_tick_opened_is_followed_to_the_view_that_tick_returned(self):
        tooltip = self.box.context + (('window', 902, 70, 50, 40, 20),)
        def wheel(args, **kwargs):
            self.box.wheel(args)
            if 'click' in args:
                self.box.context = tooltip
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run', side_effect=wheel), \
                patch.object(m, 'settle', return_value=True):
            first = m.t_scroll({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
            second = m.t_scroll({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
        followed = note(second)['action_receipt']['view_followed']
        self.assertEqual((followed['from'], followed['to']), (self.view['view_id'], note(first)['image']['view_id']))

    def test_a_window_the_app_opened_by_itself_is_refused_before_input(self):
        self.box.context += (('window', 990, 10, 10, 80, 60),)
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run') as run:
            with self.assertRaises(m.ToolError) as error:
                m.t_scroll({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
            run.assert_not_called()
        self.assertEqual(error.exception.code, 'STALE_VIEW')
        self.assertEqual(error.exception.receipt['phase'], 'PRE_INPUT')
        self.assertIs(error.exception.receipt['input_dispatched'], False)
        self.assertNotIn('uncertain', error.exception.receipt['next_action'])
        self.assertIn('fresh screenshot', error.exception.receipt['next_action'])

    def test_a_click_on_a_replaced_view_names_the_view_to_use_and_sends_nothing(self):
        first, _ = self.scroll({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
        after = note(first)['image']['view_id']
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run') as run:
            with self.assertRaises(m.ToolError) as error:
                m.t_click({'view_id': self.view['view_id'], 'x': 80, 'y': 60})
            run.assert_not_called()
        self.assertEqual(error.exception.code, 'STALE_VIEW')
        self.assertIn(after, error.exception.receipt['next_action'])

    def test_a_scroll_with_nothing_to_aim_at_goes_to_the_screen_center(self):
        result, run = self.scroll({'direction': 'down'})
        self.assertIn(['xdotool', 'mousemove', '80', '60'], [call.args[0] for call in run.call_args_list])
        self.assertEqual(note(result)['action_receipt']['target'], 'screen_center')
        self.assertEqual(len([part for part in result if part['type'] == 'image']), 2)

    def test_pixels_without_the_view_they_came_from_are_refused_with_the_way_out(self):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run') as run:
            with self.assertRaises(m.ToolError) as error:
                m.t_scroll({'x': 80, 'y': 60})
            run.assert_not_called()
        self.assertEqual(error.exception.code, 'VIEW_REQUIRED')
        self.assertIn('omit x/y', error.exception.receipt['next_action'])

    def test_an_image_scale_that_agrees_with_the_view_is_accepted(self):
        box = Box((400, 200))
        _, view = m.image_view(box.capture(), {'max_side': 200}, box)
        # image pixel 50 of a 2x-shrunk view covers screen pixels 100-101: aimed at its middle (2026-12-06, was its corner)
        # (the mapping alone: the sight rule that point() applies is tested in SightOnEveryEntry)
        with patch.object(m, 'VISION_GATE', False):
            self.assertEqual(m.point(box, {'view_id': view['view_id'], 'x': 50, 'y': 25, 'image_scale': 0.5}), (101, 51))
        with self.assertRaisesRegex(m.ToolError, 'its image_scale is 0.5'):
            m.point(box, {'view_id': view['view_id'], 'x': 50, 'y': 25, 'image_scale': 0.75})


class Readability(unittest.TestCase):
    def test_a_shrunk_image_says_so_and_how_to_zoom(self):
        box = Box((1600, 1000))
        _, view = m.image_view(box.capture(), {'max_side': 400}, box)
        self.assertEqual(view['readability']['screen_pixels_per_image_pixel'], 4.0)
        self.assertIn('36 screen pixels', view['readability']['small_text'])
        self.assertIn(view['view_id'], view['readability']['zoom'])
        _, full = m.image_view(box.capture(), {}, box)
        self.assertNotIn('readability', full)

    def test_a_region_in_a_views_pixels_is_captured_at_full_resolution(self):
        box = Box((1600, 1000))
        _, view = m.image_view(box.capture(), {'max_side': 400}, box)
        with patch.object(m, 'get', return_value=box):
            result = m.t_screenshot({'view_id': view['view_id'], 'region': {'x': 100, 'y': 50, 'width': 50, 'height': 25}})
        zoom = note(result)['image']
        self.assertEqual(zoom['region'], {'x': 400, 'y': 200, 'width': 200, 'height': 100})
        self.assertEqual((zoom['width'], zoom['height']), (200, 100))
        self.assertNotIn('readability', zoom)

    def test_an_area_is_given_as_it_is_seen_whatever_the_size_of_the_picture(self):
        box = Box((1600, 1000)); box.views = {}
        _, whole = m.image_view(box.capture(), {"max_side": 800}, box)
        _, part = m.image_view(box.capture(), {"region": {"x": 0, "y": 0, "width": 200, "height": 100}}, box)
        asked = m.area_args(box, {"area": [250, 500, 500, 750], "view_id": whole["view_id"]})
        self.assertEqual(m.view_region(box, asked["view_id"], asked["region"]), {"x": 400, "y": 500, "width": 400, "height": 250})
        self.assertEqual(m.area_args(box, {"area": [0, 0, 500, 500]})["view_id"], whole["view_id"])     # not the crop beside it
        inner = m.area_args(box, {"area": [500, 0, 1000, 1000], "view_id": part["view_id"]})
        self.assertEqual(m.view_region(box, part["view_id"], inner["region"]), {"x": 100, "y": 0, "width": 100, "height": 100})
        for wrong in ({"area": [500, 0, 400, 10]}, {"area": [0, 0, 10, 10], "cell": "C2"}):
            with self.assertRaises(m.ToolError):
                m.area_args(box, wrong)

    def test_a_zoom_region_outside_the_view_is_refused(self):
        box = Box((400, 200))
        _, view = m.image_view(box.capture(), {'max_side': 200}, box)
        with patch.object(m, 'get', return_value=box), self.assertRaises(m.ToolError) as error:
            m.t_screenshot({'view_id': view['view_id'], 'region': {'x': 300, 'y': 0, 'width': 10, 'height': 10}})
        self.assertEqual(error.exception.code, 'INVALID_REGION')


@recorded_pointer(m, clicks=True)
class OneOfSeveral(unittest.TestCase):
    """Steps of one sandbox_act that aim by pixels: between two calls the agent would have seen a picture (reviews, 2026-12-23)."""

    def setUp(self):
        self.box, self.went, self.press = Box((320, 200)), [], lambda x, y: None

    def paint(self, words, at):
        """Each word at its place, and an x at its end: rows of a list, or tabs beside each other."""
        self.box.image = Image.new("RGB", (320, 200), "white")
        for word, (x, y, end) in zip(words, at):
            ImageDraw.Draw(self.box.image).text((x, y), word, fill="black")
            ImageDraw.Draw(self.box.image).text((end, y), "x", fill="black")

    def act(self, *steps, named=False):
        def ran(name, args, box):
            if name == "sandbox_click":
                if args.get("name") and not named:
                    raise m.ToolError("NO_PARTS", "the application tells no parts; nothing was sent")
                x, y = m.resolve_point(box, dict(args))
                self.press(x, y)
                self.went.append((x, y))
            else:
                self.went.append(args.get("text") or args.get("keys"))
            return [{"type": "text", "text": "{}"}]
        _, view = m.image_view(self.box.capture(), {}, self.box)
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run_tool", ran), \
                patch.object(m, "observation", lambda _b, _a, told: [{"type": "text", "text": json.dumps(told)}]):
            told = note(m.t_act({"sandbox_id": self.box.id, "steps": [{**step, **({"view_id": view["view_id"]} if "x" in step else {})} for step in steps]}))
        return told, view

    def test_a_later_step_by_pixels_is_not_sent_and_told_how_it_goes(self):
        """The x of the next row lies where the last one did once its row is gone, and looks the same."""
        for step in ({"do": "click"}, {"do": "right_click"}, {"do": "hover"}, {"do": "type", "text": "Ada"}, {"do": "select", "option": "Red"}):
            self.paint(["milk", "bread", "eggs"], [(8, 20 + 36 * i, 290) for i in range(3)])
            self.press, self.went = lambda _x, _y: self.paint(["bread", "eggs"], [(8, 20 + 36 * i, 290) for i in range(2)]), []
            told, _ = self.act({"do": "click", "x": 292, "y": 25}, {**step, "x": 292, "y": 61})
            self.assertEqual((self.went, len(told["steps_done"]), told["stopped"]["at"]), ([(292, 25)], 1, 2), told)
            self.assertIn("in a call of its own", told["stopped"]["next"])
        told, _ = self.act({"do": "type", "text": "Player"}, {"do": "click", "spot": "1", "view_id": "v"})
        self.assertEqual((told["stopped"]["at"], self.went[-1]), (2, "Player"), told)

    def test_text_for_a_spot_goes_there_and_not_to_what_has_the_keyboard(self):
        self.paint(["First name"], [(8, 20, 300)])
        told, _ = self.act({"do": "type", "x": 150, "y": 25, "text": "Ada"}, {"do": "key", "keys": "Tab"}, {"do": "type", "text": "Lee"})
        self.assertEqual((told.get("all_done"), self.went), (True, [(150, 25), "Ada", "Tab", "Lee"]), told)
        self.assertEqual(told["steps_done"][1], {"step": 2, "do": "key", "keys": "Tab"})                    # (which keys went, where the answer stops at a later one)
        self.went = []
        self.act({"do": "type", "x": 150, "y": 25, "text": "Eve", "replace": True})
        self.assertEqual(self.went, [(150, 25), "ctrl+a", "Eve"])
        _, view = m.image_view(self.box.capture(), {}, self.box)
        self.box.views[view["view_id"]]["detail_spots"] = {"1": {"point": (150, 25), "bounds": (140, 15, 160, 35)}}
        self.went = []
        self.act({"do": "type", "spot": "1", "view_id": view["view_id"], "text": "Ada"})                      # a spot of a detail sheet is an aim like any other
        self.assertEqual(self.went, [(150, 25), "Ada"])
        with self.assertRaisesRegex(m.ToolError, "key.*does not take spot"):
            self.act({"do": "key", "spot": "1", "view_id": view["view_id"], "keys": "Delete"})

    def test_text_is_not_typed_into_a_window_that_the_click_opened(self):
        self.paint(["Date"], [(8, 20, 300)])
        shown = [{"window": 1, "title": "form"}]
        self.box.windows = lambda: list(shown)
        self.press = lambda x, y: shown.append({"window": 2, "title": "Open file"})
        for step in ({"x": 150, "y": 25}, {"name": "Date"}):
            self.went = []; del shown[1:]
            with patch.object(m, "resolve_part", lambda _b, _a: (150, 25, {"id": "p1", "name": "Date", "role": "entry", "box": [0, 0, 9, 9]})):
                told, _ = self.act({"do": "type", **step, "text": "report", "submit": True}, named=True)
            self.assertEqual((told["stopped"]["at"], self.went, told["steps_done"]), (1, [(150, 25)], []), told)
            self.assertIn("so the text was not typed", told["stopped"]["why"])

    def test_what_the_server_adds_to_a_step_makes_it_no_other_input(self):
        said = [m.repeat_key_of("sandbox_click", {"x": 1, "y": 2, "_more": more}, [1, 2]) for more in ("click", "type")]
        self.assertEqual(said, [m.repeat_key_of("sandbox_click", {"x": 1, "y": 2}, [1, 2])] * 2)

    def test_a_commit_is_known_before_it_is_pressed_and_not_after(self):
        self.paint(["Send", "Next"], [(8, 20, 300), (8, 60, 300)])
        with patch.object(m, "part_at", lambda _b, _x, y: {"id": "p1", "name": "Send" if y < 40 else "Next", "role": "push button", "box": [0, 0, 9, 9]}):
            told, _ = self.act({"do": "click", "x": 20, "y": 25}, {"do": "key", "keys": "Tab"})
            self.assertEqual((told["steps_done"], told["stopped"]["at"], self.went), ([], 1, []), told)
            self.assertIn("may only come last", told["stopped"]["why"])
            told, _ = self.act({"do": "click", "x": 20, "y": 25})                                             # alone it is asked about like any other
            self.assertEqual(self.went, [(20, 25)])
        self.went = []
        with patch.object(m, "part_at", lambda _b, _x, _y: {"id": "p1", "name": "Post code", "role": "entry", "box": [0, 0, 9, 9]}):
            told, _ = self.act({"do": "type", "x": 150, "y": 65, "text": "94103"}, {"do": "key", "keys": "Tab"})   # a field is none, whatever its name says
        self.assertEqual((told.get("all_done"), self.went), (True, [(150, 65), "94103", "Tab"]), told)

    def test_what_of_a_step_had_gone_is_told_with_what_it_failed_at(self):
        self.paint(["Colour"], [(8, 20, 300)])
        told, _ = self.act({"do": "select", "x": 20, "y": 25, "option": "Red"})
        self.assertEqual((told["stopped"]["at"], self.went), (1, [(20, 25)]))
        self.assertIn("it was clicked, to open it; then the option: the application tells no parts", told["stopped"]["why"])


if __name__ == '__main__':
    unittest.main()


class Cells(unittest.TestCase):
    """2026-12-06: gui pictures carry a labelled grid; a click names a cell; a cell zooms with its own grid; pictures
    are sized to the caller's own image limits."""

    def test_a_gui_picture_has_a_grid_and_a_cell_is_its_centre(self):
        box = Box((1200, 600))
        part, view = m.image_view(box.capture(), {}, box)
        self.assertEqual(view['grid'], {'columns': 12, 'rows': 6})
        self.assertIn('cell', view['aim'])
        cx, cy = m.cell_centre(view, 'C2')
        self.assertEqual((cx, cy), (250.0, 150.0))
        self.assertEqual(m.point(box, {'view_id': view['view_id'], 'cell': 'C2'}), (250, 150))
        with self.assertRaisesRegex(m.ToolError, 'not on that picture'):
            m.point(box, {'view_id': view['view_id'], 'cell': 'M1'})
        with self.assertRaisesRegex(m.ToolError, 'like C4'):
            m.point(box, {'view_id': view['view_id'], 'cell': '12'})
        _, clean = m.image_view(box.capture(), {'grid': False}, box)
        self.assertNotIn('grid', clean)

    def test_a_cell_of_a_shrunk_picture_maps_to_the_screen(self):
        box = Box((2400, 1200))
        _, view = m.image_view(box.capture(), {'max_side': 1200}, box)     # shown at half size
        with patch.object(m, 'VISION_GATE', False):                         # the mapping alone
            self.assertEqual(m.point(box, {'view_id': view['view_id'], 'cell': 'A1'}), (100, 100))
            self.assertEqual(m.point(box, {'view_id': view['view_id'], 'cell': 'L6'}), (2300, 1100))

    def test_the_callers_limits_size_the_picture(self):
        box = Box((1920, 1080))
        _, view = m.image_view(box.capture(), {'_vision': {'maxSide': 2048, 'maxPixels': 1048576}}, box)
        self.assertLessEqual(view['width'] * view['height'], 1048576)
        self.assertEqual(view['width'], 1365)
        _, default = m.image_view(box.capture(), {}, box)
        self.assertEqual(default['width'], 1920)                         # without them, as before

    def test_the_screen_is_as_large_as_the_caller_sees_pixel_for_pixel(self):
        self.assertEqual(m.default_screen({}), (1600, 1000))
        for limits, size in (({'maxSide': 2048, 'maxPixels': 1048576}, (1280, 800)), ({'maxSide': 8000, 'maxPixels': 12_000_000}, (1600, 1000)),
                             ({'maxSide': 1568}, (1440, 900)), ({'maxSide': 512, 'maxPixels': 250_000}, (640, 400)), ({'maxPixels': True, 'maxSide': 'x'}, None)):
            with self.subTest(limits=limits):
                got = m.default_screen(limits)
                self.assertEqual(got[0] * 5, got[1] * 8)
                if size:
                    self.assertEqual(got, size)
        box = Box(m.default_screen({'maxPixels': 1048576}))
        _, view = m.image_view(box.capture(), {'_vision': {'maxSide': 2048, 'maxPixels': 1048576, 'grid': 32}}, box)
        self.assertEqual((view['width'], view['height']), (1280, 800))        # not made smaller
        for key in ('width', 'height'):                                          # a named default is one that models send
            self.assertNotIn('default', m.TOOLS['sandbox_open'][2]['properties'][key])

    def test_a_cell_zoom_is_the_cell_enlarged_with_its_own_grid(self):
        box = Box((1200, 600))
        box.views = {}
        _, view = m.image_view(box.capture(), {}, box)
        with patch.object(m, 'get', return_value=box), patch.object(m, 'settle', return_value=True), \
                patch.object(m, 'see', return_value=box.capture()), patch.object(m, 'app_opened', return_value=(None, False)), \
                patch.object(box, 'windows', create=True, return_value=[]):
            content = m.t_screenshot({'view_id': view['view_id'], 'cell': 'B2'})
        zoomed = json.loads(content[0]['text'])['image']
        self.assertEqual(zoomed['region'], {'x': 75, 'y': 75, 'width': 150, 'height': 150})
        self.assertEqual(zoomed['grid']['columns'], 12)
        self.assertGreater(zoomed['width'], 150)                          # enlarged


class Landing(unittest.TestCase):
    """A persistent warp and a moving pointer must both fail before button-down."""

    def setUp(self):
        # Keep real readback validation and observe the native press boundary.
        native = patch.object(m.pointer_gesture,"PrivateClick")
        self.hand = native.start().return_value
        self.hand.receipt = dict(phase="PRE_INPUT",input_dispatched=False)
        self.hand.owned = False
        self.addCleanup(native.stop)
        self.addCleanup(self.hand.press.assert_not_called)

    def test_a_pointer_kept_by_the_program_is_reported_before_any_press(self):
        box = Box((400, 300))
        box.views = {}
        _, view = m.image_view(box.capture(), {}, box)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return "X=7\nY=9\nSCREEN=0\nWINDOW=1\n" if "getmouselocation" in cmd else ""
        with patch.object(m, 'get', return_value=box), patch.object(m, 'run', side_effect=fake_run), \
                patch.object(m, 'settle', return_value=True), patch.object(m, 'see', side_effect=lambda b: box.capture()), \
                patch.object(m, 'app_opened', return_value=(None, False)):
            with self.assertRaises(m.ToolError) as caught:
                m.t_click({'view_id': view['view_id'], 'cell': 'C2'})
        self.assertEqual(caught.exception.code, 'POINTER_NOT_AT_TARGET')
        self.assertNotIn('click', [c[1] for c in calls if c[0] == 'xdotool'])
        self.assertEqual(caught.exception.receipt['readbacks'][1]['pointer'], [7, 9])
        self.assertFalse(caught.exception.receipt['button_dispatched'])
        self.assertEqual(sum(1 for c in calls if c[:2] == ['xdotool', 'mousemove']), 2)


    def test_a_pointer_that_keeps_moving_is_refused(self):
        box = Box((400, 300))
        box.views = {}
        _, view = m.image_view(box.capture(), {}, box)
        where = iter(["X=7\nY=9\n", "X=80\nY=90\n"])
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return next(where) if "getmouselocation" in cmd else ""
        with patch.object(m, 'get', return_value=box), patch.object(m, 'run', side_effect=fake_run), \
                patch.object(m, 'settle', return_value=True), patch.object(m, 'see', side_effect=lambda b: box.capture()), \
                patch.object(m, 'app_opened', return_value=(None, False)):
            with self.assertRaises(m.ToolError) as err:
                m.t_click({'view_id': view['view_id'], 'cell': 'C2'})
        self.assertEqual(err.exception.code, 'POINTER_NOT_AT_TARGET')
        self.assertNotIn(['xdotool', 'click'], [c[:2] for c in calls])


@recorded_pointer(m, clicks=True)
class VisionGate(unittest.TestCase):
    """2026-12-06 (user): acting on a reduced picture needs a fresh canary check for its scale and crop; the check uses a
    test copy (the picture is not changed); a zoomed view at full size needs none; another scale needs a new check."""

    def setUp(self):
        self.box = Box((1600, 1000)); self.box.views = {}
        _, self.view = m.image_view(self.box.capture(), {'max_side': 800}, self.box)      # shown at half size

    def click(self, view, **kw):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run', return_value=''), \
                patch.object(m, 'settle', return_value=True), patch.object(m, 'see', side_effect=lambda b: self.box.capture()), \
                patch.object(m, 'app_opened', return_value=(None, False)):
            return m.t_click({'view_id': view['view_id'], 'cell': 'C2', **kw})

    def test_reduced_view_needs_a_check_then_a_pass_lets_it_through(self):
        with self.assertRaises(m.ToolError) as err:
            self.click(self.view)
        self.assertEqual(err.exception.code, 'VISION_CHECK_NEEDED')
        with patch.object(m, 'get', return_value=self.box):
            out = m.t_vision_check({'view_id': self.view['view_id']})
        note = json.loads(out[0]['text'])
        import base64, io, vision_gate
        test = Image.open(io.BytesIO(base64.b64decode(out[1]['data'])))
        self.assertEqual(test.size, (self.view['width'], self.view['height']))       # same size as the working picture
        self.assertNotIn('codes', note); self.assertNotIn(vision_gate._PROBES[note['probe']]['codes'][0], out[0]['text'])
        codes = vision_gate._PROBES[note['probe']]['codes']
        readings = ' '.join(f'{L}={c}' for L, c in zip(vision_gate.LETTERS, codes[:4])) + ' E=? F=? G=?'
        with patch.object(m, 'get', return_value=self.box):
            res = json.loads(m.t_vision_verify({'probe': note['probe'], 'readings': readings})[0]['text'])
        self.assertFalse(res['pass']); self.assertEqual(res['acuity_source_px'], 14.0)  # 7 px rung at 2x = 14 screen px > 12 needed
        with self.assertRaises(m.ToolError) as err:                                     # 14 > 12 needed: zoom
            self.click(self.view)
        self.assertEqual(err.exception.code, 'VIEW_NOT_CLEAR_ENOUGH')

    def test_reading_the_small_rungs_passes_and_another_scale_needs_its_own_check(self):
        import vision_gate
        with patch.object(m, 'get', return_value=self.box):
            note = json.loads(m.t_vision_check({'view_id': self.view['view_id']})[0]['text'])
            codes = vision_gate._PROBES[note['probe']]['codes']
            m.t_vision_verify({'probe': note['probe'], 'readings': ' '.join(f'{L}={c}' for L, c in zip(vision_gate.LETTERS, codes))})
        result = self.click(self.view)
        self.assertIn('checked', json.loads(result[0]['text'])['clicked']['vision'])
        _, other = m.image_view(self.box.capture(), {'max_side': 1000}, self.box)       # another scale
        with self.assertRaises(m.ToolError) as err:
            self.click(other)
        self.assertEqual(err.exception.code, 'VISION_CHECK_NEEDED')

    def test_a_full_size_view_needs_no_check(self):
        _, full = m.image_view(self.box.capture(), {'region': {'x': 0, 'y': 0, 'width': 600, 'height': 400}}, self.box)
        self.assertNotIn('vision', json.loads(self.click(full)[0]['text'])['clicked'])


class MeasuredNeed(unittest.TestCase):
    """2026-12-06 (user review): what must be resolved is the text around the target, measured on the screen."""

    def screen(self, px):
        from PIL import ImageFont
        box = Box((1600, 1000)); box.views = {}
        img = Image.new('RGB', (1600, 1000), 'white'); d = ImageDraw.Draw(img)
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', round(px / 0.73))
        d.text((300, 200), 'Save Export Layers', fill='black', font=font)
        box.image = img
        _, view = m.image_view(box.capture(), {'max_side': 800}, box)
        return box, view

    def test_the_text_size_at_the_target_is_measured(self):
        for px in (20, 8):
            box, view = self.screen(px)
            h = m.text_height_near(box.views[view['view_id']], 380, 200 + px // 2)
            self.assertIsNotNone(h)
            self.assertLessEqual(abs(h - px), max(3, px * 0.35), (px, h))
        box, view = self.screen(20)
        self.assertIsNone(m.text_height_near(box.views[view['view_id']], 1200, 800))   # blank: fallback constant


@recorded_pointer(m, clicks=True)
class SightOnEveryEntry(unittest.TestCase):
    """2026-12-06 round 3 (user): no form of a pointer call goes around the sight rule; it is applied where every
    pointer target is resolved (point()), with the shared aim_gate, before any input."""

    def setUp(self):
        from PIL import ImageFont
        self.box = Box((1600, 1000)); self.box.views = {}
        img = Image.new('RGB', (1600, 1000), 'white'); d = ImageDraw.Draw(img)
        d.text((300, 200), 'Save Export Layers', fill='black', font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 16))
        d.rectangle([900, 600, 905, 605], fill='black')            # a 6-px mark
        self.box.image = img
        _, self.view = m.image_view(self.box.capture(), {'max_side': 800}, self.box)    # shown at half size

    def call(self, tool, args):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run', return_value='') as run, \
                patch.object(m, 'settle', return_value=True), patch.object(m, 'see', side_effect=lambda b: self.box.capture()), \
                patch.object(m, 'app_opened', return_value=(None, False)):
            try:
                return tool(dict(args)), run
            except m.ToolError as err:
                return err, run

    def entries(self, v):
        return [
            ('click cell', m.t_click, {'view_id': v, 'cell': 'C2'}),
            ('click x/y', m.t_click, {'view_id': v, 'x': 160, 'y': 104}),
            ('click x/y, view assumed', m.t_click, {'x': 160, 'y': 104}),
            ('hover', m.t_move, {'view_id': v, 'x': 160, 'y': 104}),
            ('hover cell', m.t_move, {'view_id': v, 'cell': 'C2'}),
            ('drag', m.t_drag, {'view_id': v, 'x': 160, 'y': 104, 'to_x': 300, 'to_y': 200}),
            ('drag cells', m.t_drag, {'view_id': v, 'cell': 'B2', 'to_cell': 'D3'}),
            ('scroll at x/y', m.t_scroll, {'view_id': v, 'x': 160, 'y': 104}),
            ('scroll at cell', m.t_scroll, {'view_id': v, 'cell': 'C2'}),
            ('scroll, view assumed', m.t_scroll, {'x': 160, 'y': 104}),
        ]

    def test_every_entry_on_a_reduced_view_is_refused_before_input(self):
        self.box.returned_view = self.view['view_id']
        with patch.object(m, 'PRIVATE_ONLY', True):
            for name, tool, args in self.entries(self.view['view_id']):
                got, run = self.call(tool, args)
                self.assertIsInstance(got, m.ToolError, name)
                self.assertEqual(got.code, 'VISION_CHECK_NEEDED', (name, got.code, str(got)))
                self.assertNotIn('mousedown', str(run.call_args_list), name)
                self.assertNotIn("'click'", str(run.call_args_list), name)
                self.assertNotIn('mousemove', str(run.call_args_list), name)

    def test_pixels_of_a_reduced_picture_without_its_view_are_refused(self):
        with patch.object(m, 'PRIVATE_ONLY', False):
            got, run = self.call(m.t_click, {'x': 160, 'y': 104, 'image_scale': 0.5})
        self.assertEqual(got.code, 'VIEW_REQUIRED'); run.assert_not_called()
        with patch.object(m, 'PRIVATE_ONLY', False):           # full size without a view: as before
            got, _ = self.call(m.t_click, {'x': 160, 'y': 104, 'image_scale': 1})
        self.assertNotIsInstance(got, m.ToolError)

    def pass_at(self, acuity, age=0):
        cond, _ = m.view_conditions(self.box.views[self.view['view_id']], {})
        m.passes_of(self.box).record(cond, acuity)
        m.passes_of(self.box).by[cond]['at'] -= age

    def test_the_target_size_decides_and_the_answer_names_the_cell_to_zoom(self):
        self.pass_at(10)
        got, run = self.call(m.t_click, {'view_id': self.view['view_id'], 'x': 160, 'y': 104})    # 16-px text: ok
        self.assertNotIsInstance(got, m.ToolError, str(got))
        got, run = self.call(m.t_click, {'view_id': self.view['view_id'], 'x': 451, 'y': 301})    # the 6-px mark
        self.assertEqual(got.code, 'VIEW_NOT_CLEAR_ENOUGH', str(got))
        self.assertIn('6 screen px', str(got))
        self.assertIn('cell', got.action)
        self.assertNotIn('mousemove', str(run.call_args_list))

    def test_an_expired_pass_is_not_used(self):
        import aim_gate
        self.pass_at(10, age=aim_gate.PASS_TTL + 1)
        got, run = self.call(m.t_click, {'view_id': self.view['view_id'], 'x': 160, 'y': 104})
        self.assertEqual(got.code, 'VISION_CHECK_NEEDED')
        run.assert_not_called()

    def test_the_shared_module_is_the_canonical_copy(self):
        import hashlib, pathlib
        here = pathlib.Path(m.__file__).resolve().parent
        canonical = here.parent / 'qa' / 'aim_gate.py'
        if canonical.exists():
            self.assertEqual(hashlib.sha256((here / 'aim_gate.py').read_bytes()).hexdigest(), hashlib.sha256(canonical.read_bytes()).hexdigest())
