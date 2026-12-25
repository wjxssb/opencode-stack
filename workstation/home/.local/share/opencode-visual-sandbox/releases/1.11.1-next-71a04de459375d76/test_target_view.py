import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
from PIL import Image, ImageDraw

import os, tempfile
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
spec = importlib.util.spec_from_file_location('target_sandbox', Path(__file__).with_name('server.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


from test_input_backend import recorded_pointer


class Box:
    id = 'owned-fixture'
    gui = True
    display = "geometry-fixture"
    window = None
    env = {'DISPLAY': ':owned-test'}
    context = (('window', 731, 20, 20, 100, 80),)

    def __init__(self):
        self.image = Image.new('RGB', (200, 120), 'white')
        ImageDraw.Draw(self.image).rectangle((20, 20, 70, 55), fill='blue')

    def capture(self):
        image = self.image.copy()
        image.info['window_context'] = self.context
        return image

    def geometry(self):
        return self.image.size


@recorded_pointer(m, clicks=True)
class TargetView(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        _, view = m.image_view(self.box.capture(), {}, self.box)
        self.args = dict(view_id=view['view_id'], x=40, y=35,
                        target_region=dict(x=16, y=16, width=60, height=44))

    def animate_elsewhere(self):
        ImageDraw.Draw(self.box.image).rectangle((140, 90, 190, 110), fill='red')

    def test_explicit_unchanged_target_survives_other_animation(self):
        self.animate_elsewhere()
        self.assertEqual(m.point(self.box, self.args), (40, 35))

    def test_animation_elsewhere_never_blocks_a_click_that_names_no_target_region(self):
        # 1.7.0 compared the whole view and refused here (the 2026-11-10 video and progress-bar dead ends)
        self.animate_elsewhere()
        self.assertEqual(m.point(self.box, {k:v for k,v in self.args.items() if k!='target_region'}), (40, 35))
        self.assertEqual(m.validated(self.box)['validation_scope'], 'target')

    def test_target_change_never_dispatches(self):
        ImageDraw.Draw(self.box.image).point((40, 35), fill='yellow')
        with patch.object(m, 'get', return_value=self.box), patch.object(m, 'run') as run:
            with self.assertRaises(m.ToolError) as error:
                m.t_click(self.args)
        run.assert_not_called()
        body = __import__('json').loads(m.result_error(error.exception)['content'][0]['text'])
        self.assertEqual(body['phase'], 'PRE_INPUT')
        self.assertIs(body['input_dispatched'], False)

    def test_window_move_or_new_modal_refuses_even_static_target(self):
        self.box.context += (('modal', 732, 100, 100, 50, 50),)
        with self.assertRaisesRegex(m.ToolError, 'window under that point'):
            m.point(self.box, self.args)

    def test_region_requires_observed_view_and_contains_point(self):
        for changes in [dict(view_id=None), dict(x=100), dict(target_region=dict(x=20,y=20,width=1,height=1))]:
            with self.subTest(changes=changes), self.assertRaises(m.ToolError):
                m.point(self.box, dict(self.args, **changes))

    def test_crop_scale_uses_original_pixels(self):
        _, view = m.image_view(self.box.capture(), dict(region=dict(x=10,y=10,width=100,height=80),scale=2), self.box)
        self.animate_elsewhere()
        args = dict(view_id=view['view_id'],x=60,y=50,target_region=dict(x=20,y=20,width=120,height=80))
        self.assertEqual(m.point(self.box, args), (40,35))
        ImageDraw.Draw(self.box.image).point((40,35), fill='yellow')
        with self.assertRaises(m.ToolError):m.point(self.box,args)

    def test_post_dispatch_observation_failure_does_not_invite_replay(self):
        with patch.object(m, 'get', return_value=self.box), patch.object(m,'run'), patch.object(m.time,'sleep'), patch.object(m,'observation',side_effect=RuntimeError('capture failed')):
            with self.assertRaises(m.ToolError) as error:m.t_click(self.args)
        body = __import__('json').loads(m.result_error(error.exception)['content'][0]['text'])
        self.assertEqual(body['phase'], 'POST_INPUT')
        self.assertIs(body['input_dispatched'], True)
        self.assertIs(body['replay_safe'], False)

    def test_private_gui_cannot_bypass_freshness_by_omitting_view(self):
        with patch.object(m,'PRIVATE_ONLY',True),self.assertRaises(m.ToolError):
            m.point(self.box, dict(x=40,y=35))

    def test_cache_has_a_total_pixel_budget(self):
        self.box.image=Image.new('RGB',(1600,1000),'white')
        for _ in range(20):m.image_view(self.box.capture(),{},self.box)
        self.assertLessEqual(sum(len(v['region_pixels'])for v in self.box.views.values()),48*1024*1024)

    def test_region_settle_ignores_other_animation_and_never_claims_global_stability(self):
        from unittest.mock import Mock
        class Clock:
            value=0
            def time(self):return self.value
            def sleep(self,n):self.value+=n
        clock=Clock();original=self.box.capture;counter=[0]
        def animated():
            counter[0]+=1
            ImageDraw.Draw(self.box.image).point((180,100),fill=(counter[0]%256,0,0))
            return original()
        self.box.capture=animated;self.box.fingerprint=lambda:animated().tobytes()
        self.box.windows=lambda:[];self.box.app=Mock();self.box.app.poll.return_value=None
        with patch.object(m.time,'time',side_effect=clock.time),patch.object(m.time,'sleep',side_effect=clock.sleep):
            self.assertFalse(m.settle(self.box,quiet_ms=1,limit_ms=60))
            self.assertTrue(m.settle(self.box,quiet_ms=1,limit_ms=60,region=(16,16,76,60)))
            note=__import__('json').loads(m.observation(self.box,dict(screenshot=False),settle_region=(16,16,76,60))[0]['text'])
        self.assertIs(note['screen_settled'],False)
        self.assertIs(note['region_settled'],True)
        self.assertIs(note['whole_screen_stability_proven'],False)


if __name__ == '__main__':unittest.main()
