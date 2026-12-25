"""A press resolved from x/y, a spot or a grid cell must land on a window (require_window).

The geometry is the 2026-12-08 round 4 xcalc case: a 1200x800 private screen, a whole-screen 12x8 grid (100 px cells)
and a calculator frame at x 487-713, y 209-603. Cells G7 (650,650) and H6 (750,550) have their centres outside it;
G6 (650,550) is inside. The X server's answer is replaced here by the frame list; test_press_window_x.py asks a real
X server."""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
spec = importlib.util.spec_from_file_location('press_window_sandbox', Path(__file__).with_name('server.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

from test_input_backend import recorded_pointer

FRAME = [487, 209, 226, 394]


def window_at(display, x, y):
    fx, fy, fw, fh = FRAME
    return (True, []) if fx <= x < fx + fw and fy <= y < fy + fh else (False, [list(FRAME)])


class Box:
    id = 'press-window-fixture'
    gui = True
    window = None
    display = 77
    env = {'DISPLAY': ':77'}
    context = (('window', 731, 487, 209, 226, 394),)

    def __init__(self):
        self.operation_lock = threading.Lock()
        self.image = Image.new('RGB', (1200, 800), (40, 40, 40))
        ImageDraw.Draw(self.image).rectangle((487, 209, 712, 602), fill='white')

    def capture(self):
        image = self.image.copy()
        image.info['window_context'] = self.context
        return image

    def geometry(self):
        return self.image.size

    def windows(self):
        return [{"window": 731, "title": "Calculator", "x": 488, "y": 230, "width": 224, "height": 372}]


@recorded_pointer(m)
class PressWindow(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        _, view = m.image_view(self.box.capture(), {}, self.box)
        self.view = view
        self.assertEqual(view['grid'], {'columns': 12, 'rows': 8})
        patcher = patch.object(m.private_layout, 'window_at', side_effect=window_at)
        self.window_at = patcher.start()
        self.addCleanup(patcher.stop)

    def press(self, **aim):
        args = dict(view_id=self.view['view_id'], **aim)
        return m.pressed_point(self.box, args), args

    def test_cell_centre_on_bare_background_is_refused_with_the_window_cells(self):
        for cell in ('G7', 'H6'):
            with self.subTest(cell=cell), self.assertRaises(m.ToolError) as caught:
                self.press(cell=cell)
            err = caught.exception
            self.assertEqual(err.code, 'NO_WINDOW_THERE')
            self.assertIn(f'cell {cell}', err.message)
            self.assertEqual(err.receipt, {'phase': 'PRE_INPUT', 'input_dispatched': False})
            self.assertEqual(err.windows, [{'screen': {'x': 487, 'y': 209, 'width': 226, 'height': 394},
                                            'title': 'Calculator',
                                            'in_your_picture': {'x': 487, 'y': 209, 'width': 226, 'height': 394},
                                            'cells_with_centre_inside': 'F3–G6'}])

    def test_cell_inside_the_window_is_sent_to_its_centre(self):
        (x, y), _ = self.press(cell='G6')
        self.assertEqual((x, y), (650, 550))   # the trace's G7 landed at (650,650)

    def test_press_flag_does_not_outlive_the_call_and_args_keep_their_resolution(self):
        _, args = self.press(cell='G6')
        self.assertNotIn('_press', args)
        self.assertEqual((args['x'], args['y']), (649.5, 549.5))  # a continuous centre
        refused = dict(view_id=self.view['view_id'], x=750, y=550)
        with self.assertRaises(m.ToolError):
            m.pressed_point(self.box, refused)
        self.assertNotIn('_press', refused)   # cleared on a refusal too

    def test_pixels_and_assumed_view_are_checked_too(self):
        with self.assertRaises(m.ToolError) as caught:
            self.press(x=750, y=550)
        self.assertNotIn('cell', caught.exception.message)
        self.box.returned_view = self.view['view_id']
        with patch.object(m, 'PRIVATE_ONLY', True), self.assertRaises(m.ToolError) as caught:
            m.pressed_point(self.box, dict(cell='H6'))   # no view_id: the last whole-screen picture is assumed
        self.assertEqual(caught.exception.code, 'NO_WINDOW_THERE')

    def test_crop_view_reports_the_window_in_its_own_pixels(self):
        _, crop = m.image_view(self.box.capture(), dict(region=dict(x=400, y=200, width=400, height=400), scale=2), self.box)
        with self.assertRaises(m.ToolError) as caught:
            m.pressed_point(self.box, dict(view_id=crop['view_id'], x=10, y=10))
        row = caught.exception.windows[0]
        self.assertEqual(row['in_your_picture'], {'x': 174, 'y': 18, 'width': 452, 'height': 782})

    def test_hover_drag_end_and_unmanaged_displays_are_not_refused(self):
        self.assertEqual(m.point(self.box, dict(view_id=self.view['view_id'], x=750, y=550)), (750, 550))
        self.box.display = None
        self.assertEqual(m.pressed_point(self.box, dict(view_id=self.view['view_id'], x=750, y=550)), (750, 550))
        self.box.gui = False
        self.assertIsNone(m.require_window(self.box, {}, 750, 550))

    def test_unknown_x_answer_keeps_the_ordinary_behaviour(self):
        self.window_at.side_effect = lambda *a: (True, [])
        self.assertEqual(self.press(x=750, y=550)[0], (750, 550))

    def test_click_never_dispatches_and_the_answer_is_a_fresh_look(self):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run') as run:
            with self.assertRaises(m.ToolError) as caught:
                m.t_click(dict(sandbox_id=self.box.id, view_id=self.view['view_id'], cell='G7'))
        run.assert_not_called()
        shot = [{"type": "image", "data": "", "mimeType": "image/png"}]
        with patch.object(m, 't_screenshot', return_value=shot), patch.object(m, 'settle'), \
                patch.object(m, 'remember_returned', side_effect=lambda box, s: s), \
                patch.object(m, 'journal_event') as journal:
            answer = m.look_again(self.box, 'sandbox_click', {'cell': 'G7'}, caught.exception)
        self.assertFalse(answer['isError'])
        body = json.loads(answer['content'][0]['text'])
        self.assertEqual(body['status'], 'NOT_SENT_NO_WINDOW_THERE')
        self.assertIs(body['performed'], False)
        self.assertEqual(body['windows'][0]['cells_with_centre_inside'], 'F3–G6')
        self.assertIn('outside every window', body['next'])
        self.assertEqual(answer['content'][1:], shot)
        self.assertEqual(journal.call_args.kwargs['reason'], 'NO_WINDOW_THERE')

    def test_scroll_is_a_press(self):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run') as run:
            with self.assertRaises(m.ToolError) as caught:
                m.t_scroll(dict(sandbox_id=self.box.id, view_id=self.view['view_id'], x=750, y=550))
        run.assert_not_called()
        self.assertEqual(caught.exception.code, 'NO_WINDOW_THERE')


if __name__ == '__main__':
    unittest.main()
