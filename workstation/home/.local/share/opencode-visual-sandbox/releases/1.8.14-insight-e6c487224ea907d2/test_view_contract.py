import json
import unittest
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw
import os, tempfile
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
import server as m


class Box:
    """A private GUI screen whose wheel ticks move a striped page up by 12 pixels."""
    id = 'owned-view-fixture'
    gui = True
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
        self.assertEqual(m.point(box, {'view_id': view['view_id'], 'x': 50, 'y': 25, 'image_scale': 0.5}), (100, 50))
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

    def test_a_zoom_region_outside_the_view_is_refused(self):
        box = Box((400, 200))
        _, view = m.image_view(box.capture(), {'max_side': 200}, box)
        with patch.object(m, 'get', return_value=box), self.assertRaises(m.ToolError) as error:
            m.t_screenshot({'view_id': view['view_id'], 'region': {'x': 300, 'y': 0, 'width': 10, 'height': 10}})
        self.assertEqual(error.exception.code, 'INVALID_REGION')


if __name__ == '__main__':
    unittest.main()
