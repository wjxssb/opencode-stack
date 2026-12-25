import json
import unittest
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw
import os, tempfile
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
import server as m


from test_input_backend import recorded_pointer


class PageBox:
    """A 160x120 window onto a 160x600 page; a wheel tick moves it 30 px and stops at either end."""
    id = 'owned-page-fixture'
    gui = True
    window = None
    env = {'DISPLAY': ':owned-test'}
    app = Mock()
    app.poll.return_value = None
    context = (('window', 731, 0, 0, 160, 120),)

    def __init__(self):
        self.page = Image.new('RGB', (160, 600), 'white')
        draw = ImageDraw.Draw(self.page)
        for y in range(600):
            draw.line((0, y, 159, y), fill=(y * 13 % 256, y * 7 % 256, y * 3 % 256))
        self.top = 0

    def capture(self):
        image = self.page.crop((0, self.top, 160, self.top + 120))
        image.info['window_context'] = self.context
        return image

    def geometry(self):
        return (160, 120)

    def windows(self):
        return []

    def wheel(self, args, **kwargs):
        if args[:2] == ['xdotool', 'click']:
            self.top = max(0, min(480, self.top + (30 if args[2] == '5' else -30)))


def signal(result):
    return result['structuredContent']['acceptance'][0]


@recorded_pointer(m)
class ReadCoverage(unittest.TestCase):
    def setUp(self):
        self.box = PageBox()

    def scroll(self, direction, times=1):
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run', side_effect=self.box.wheel), \
                patch.object(m, 'settle', return_value=True):
            for _ in range(times):
                m.t_scroll({'direction': direction})

    def coverage(self, **args):
        with patch.object(m, 'get', return_value=self.box):
            return m.t_read_coverage(args)

    def test_start_to_end_with_overlap_passes(self):
        self.scroll('up')
        self.scroll('down', 17)
        out = signal(self.coverage())
        self.assertIs(out['pass'], True)
        self.assertEqual(out['measure'], {'metric': 'covered_fraction', 'value': 1.0, 'threshold': 1, 'comparator': '>='})
        self.assertEqual(out['coverage'], {'complete': True, 'checked': 17, 'total': 600})
        self.assertEqual(out['key'], f'sandbox_read:{self.box.id}#screen')
        self.assertEqual(out['findings'], [])

    def test_stopping_before_the_end_fails_and_says_where(self):
        self.scroll('up')
        self.scroll('down', 5)
        out = signal(self.coverage())
        self.assertIs(out['pass'], False)
        self.assertFalse(out['coverage']['complete'])
        self.assertIsNone(out['coverage']['total'])
        self.assertIn('end', [f['where'] for f in out['findings']])

    def test_nothing_scrolled_is_unmeasured_not_passed(self):
        out = signal(self.coverage())
        self.assertIsNone(out['pass'])
        self.assertEqual(out['coverage'], {'complete': False, 'checked': 0, 'total': None})

    def test_a_tick_that_skipped_content_is_a_finding(self):
        ticks = [{'direction': 'up', 'status': 'UNCHANGED_ENDPOINTS', 'pixels': 0, 'extent': 120},
                 {'direction': 'down', 'status': 'ESTIMATED_OVERLAP', 'pixels': 200, 'extent': 120},
                 {'direction': 'down', 'status': 'UNCHANGED_ENDPOINTS', 'pixels': 0, 'extent': 120}]
        measured = m.read_coverage(ticks)
        self.assertEqual((measured['covered'], measured['span']), (240.0, 320.0))
        self.assertIn('80 px between frames were never shown', measured['findings'][0]['what'])

    def test_text_result_carries_the_same_signal(self):
        self.scroll('up')
        result = self.coverage()
        self.assertEqual(json.loads(result['content'][0]['text']), result['structuredContent'])


if __name__ == '__main__':
    unittest.main()
