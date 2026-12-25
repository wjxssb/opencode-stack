import json
from unittest.mock import patch, Mock
import unittest
from PIL import Image, ImageDraw
import os, tempfile
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
import server as m


from test_input_backend import recorded_pointer


class Box:
    id = 'owned-scroll-fixture'
    gui = True
    window = None
    env = {'DISPLAY': ':owned-test'}
    app = Mock()
    app.poll.return_value = None

    def __init__(self):
        self.image = Image.new('RGB', (160, 120), 'white')
        draw = ImageDraw.Draw(self.image)
        for y in range(120):
            draw.line((0,y,159,y), fill=(y*13%256,y*7%256,y*3%256))

    def capture(self):
        image = self.image.copy();image.info['window_context'] = (('window',731,0,0,160,120),)
        return image

    def geometry(self):return self.image.size
    def windows(self):return []


@recorded_pointer(m)
class ScrollContract(unittest.TestCase):
    def setUp(self):
        self.box=Box();_,view=m.image_view(self.box.capture(),{},self.box)
        self.args={'view_id':view['view_id'],'x':80,'y':60}

    def test_an_amount_that_is_no_tick_count_is_refused_without_input(self):
        for value in (0,-1,True,1.5,'1'):
            with patch.object(m,'get',return_value=self.box),patch.object(m,'run') as run:
                with self.assertRaises(m.ToolError):m.t_scroll(dict(self.args,amount=value))
                run.assert_not_called()

    def test_the_before_image_the_agent_already_holds_is_not_sent_again(self):
        # the image the previous call returned, but for a clock's digit: the note names it, one image comes back
        def dispatch(args,**kwargs):
            if 'click' in args:
                before=self.box.image.copy();self.box.image.paste(before.crop((0,12,160,120)),(0,0))
        self.box.returned_view=self.args['view_id']
        ImageDraw.Draw(self.box.image).rectangle((150,2,153,5),fill='red')      # 16 of 19200 pixels
        with patch.object(m,'get',return_value=self.box),patch.object(m,'run',side_effect=dispatch),patch.object(m,'settle',return_value=True):
            result=m.t_scroll(dict(self.args))
        note=json.loads(result[0]['text'])
        self.assertEqual(len([part for part in result if part['type']=='image']),1)
        self.assertEqual((note['before_image']['sent'],note['before_image']['same_as_view']),(False,self.args['view_id']))
        self.assertLess(note['before_image']['pixels_differing'],0.005)
        self.assertEqual(note['scroll_evidence']['actual_pixels'],12)
        # a screen that really differs from the one held is sent
        box=Box();_,view=m.image_view(box.capture(),{},box);box.returned_view=view['view_id']
        ImageDraw.Draw(box.image).rectangle((0,0,159,40),fill='navy')
        with patch.object(m,'get',return_value=box),patch.object(m,'run'),patch.object(m,'settle',return_value=True):
            result=m.t_scroll({'view_id':view['view_id'],'x':80,'y':60,'_view_assumed':True})
        self.assertEqual(len([part for part in result if part['type']=='image']),2)
        self.assertIs(json.loads(result[0]['text'])['before_image']['sent'],True)

    def test_a_picture_that_plays_in_the_page_does_not_send_the_before_image_again(self):
        # run 7, 2026-11-10: animated pictures in a conversation changed between two calls, and 12 of 42 scrolls
        # carried a second image that showed nothing but the picture's other frame
        def scroll(paint):
            box=Box();_,view=m.image_view(box.capture(),{},box);box.returned_view=view['view_id']
            paint(ImageDraw.Draw(box.image))
            with patch.object(m,'get',return_value=box),patch.object(m,'run'),patch.object(m,'settle',return_value=True):
                result=m.t_scroll({'view_id':view['view_id'],'x':80,'y':60,'_view_assumed':True})
            return json.loads(result[0]['text'])['before_image'],len([part for part in result if part['type']=='image']),view['view_id']
        before,images,held=scroll(lambda draw:draw.rectangle((98,50,125,77),fill='red'))        # 4% of the image, one place
        self.assertEqual(images,1)
        self.assertEqual((before['sent'],before['same_as_view']),(False,held))
        self.assertGreater(before['pixels_differing'],0.005)
        self.assertEqual(before['differs_in'],[[96,48,32,32]])
        self.assertIn('changed by themselves',before['differs_note'])
        # two of them
        before,images,_=scroll(lambda draw:[draw.rectangle((x,50,x+12,62),fill='red') for x in (18,114)])
        self.assertEqual((images,sorted(before['differs_in'])),(1,[[16,48,16,16],[112,48,16,16]]))
        # differences all over the image are content that moved, however small each is: sent
        before,images,_=scroll(lambda draw:[draw.rectangle((x,y,x+5,y+5),fill='red') for x in (4,68,132) for y in (4,84)])
        self.assertEqual((images,before['sent']),(2,True))
        self.assertNotIn('differs_in',before)
        # one place, but a large part of the image: sent
        before,images,_=scroll(lambda draw:draw.rectangle((0,0,79,63),fill='red'))
        self.assertEqual((images,before['sent']),(2,True))

    def test_fresh_view_required(self):
        with patch.object(m,'get',return_value=self.box),patch.object(m,'run') as run:
            with self.assertRaises(m.ToolError):m.t_scroll({'x':80,'y':60})
            run.assert_not_called()

    def test_single_tick_has_both_frames_and_no_automatic_remainder(self):
        def dispatch(args,**kwargs):
            if 'click' in args:
                before=self.box.image.copy();self.box.image.paste(before.crop((0,12,160,120)),(0,0))
        with patch.object(m,'get',return_value=self.box),patch.object(m,'run',side_effect=dispatch) as run,patch.object(m,'settle',return_value=True):
            result=m.t_scroll(dict(self.args,screenshot=False))
        wheels=[call.args[0] for call in run.call_args_list if 'click' in call.args[0]]
        self.assertEqual(wheels,[['xdotool','click','5']])
        self.assertEqual(len([part for part in result if part['type']=='image']),2)
        note=json.loads(result[0]['text']);self.assertIs(note['action_receipt']['input_dispatched'],True)
        self.assertIs(note['scroll_evidence']['automatic_remainder'],False)
        self.assertIs(note['scroll_evidence']['complete_content_review'],False)
        self.assertIs(note['recovery']['automatic'],False)

    def test_post_input_failure_never_invites_replay(self):
        with patch.object(m,'get',return_value=self.box),patch.object(m,'run'),patch.object(m,'observation',side_effect=RuntimeError('capture failed')):
            with self.assertRaises(m.ToolError)as error:m.t_scroll(self.args)
        self.assertEqual(error.exception.receipt['phase'],'POST_INPUT')
        self.assertIs(error.exception.receipt['input_dispatched'],True)
        self.assertIs(error.exception.receipt['replay_safe'],False)


class Page:
    """A long page behind a 160x120 window with a still title strip: each wheel tick moves it by `tick` pixels."""
    id='owned-page-fixture';gui=True;window=None;env={'DISPLAY':':owned-test'}
    app=Mock();app.poll.return_value=None

    def __init__(self,length=2000,tick=12,head=10):
        import random
        rows=random.Random(7)
        self.page=Image.new('RGB',(160,length))
        draw=ImageDraw.Draw(self.page)
        for y in range(length):
            draw.line((0,y,159,y),fill=(rows.randrange(256),rows.randrange(256),rows.randrange(256)))
        self.at,self.tick,self.head,self.noise=0,tick,head,None

    def capture(self):
        image=Image.new('RGB',(160,120),'white')
        image.paste(self.page.crop((0,self.at,160,self.at+120-self.head)),(0,self.head))
        if self.noise is not None:
            import random
            rows=random.Random(self.noise);draw=ImageDraw.Draw(image)
            for y in range(self.head,120):
                draw.line((0,y,159,y),fill=(rows.randrange(256),rows.randrange(256),rows.randrange(256)))
        image.info['window_context']=(('window',731,0,0,160,120),)
        return image

    def geometry(self):return (160,120)
    def windows(self):return []

    def wheel(self,args,**kwargs):
        if args[:2]==['xdotool','click']:
            step=self.tick if args[2]=='5' else -self.tick
            self.at=max(0,min(self.page.height-(120-self.head),self.at+step))


@recorded_pointer(m)
class SeveralTicks(unittest.TestCase):
    """amount is the most ticks: each is measured on the screen before the next, and they stop by themselves."""

    def scroll(self,box,**args):
        _,view=m.image_view(box.capture(),{},box)
        with patch.object(m,'get',return_value=box),patch.object(m,'run',side_effect=box.wheel) as run,patch.object(m,'settle',return_value=True):
            result=m.t_scroll({'view_id':view['view_id'],'x':80,'y':60,**args})
        return json.loads(result[0]['text']),[c.args[0] for c in run.call_args_list].count(['xdotool','click','5']),result

    def test_ticks_stop_while_the_new_image_still_shares_a_strip_with_the_old(self):
        box=Page()                                              # the page area is 110 high: 80% of it is 88
        note,wheels,result=self.scroll(box,amount=30)
        scrolled=note['scrolled']
        self.assertEqual((scrolled['amount'],scrolled['amount_requested'],scrolled['stopped'],wheels),(7,30,'screenful',7))
        self.assertEqual(scrolled['ticks_pixels'],[12]*7)
        self.assertEqual(box.at,84)
        evidence=note['scroll_evidence']
        self.assertEqual((evidence['actual_pixels'],evidence['coverage'],evidence['overlap_pixels']),(84,'ESTIMATED_OVERLAP',26))
        self.assertEqual(evidence['measurement'],'sum of per-tick pixel translation estimates')
        self.assertIs(evidence['automatic_remainder'],False)
        self.assertEqual(note['action_receipt']['ticks_sent'],7)
        self.assertEqual(len([part for part in result if part['type']=='image']),2)
        self.assertEqual(box.reading[-1]['pixels'],84)

    def test_as_many_ticks_as_asked_are_sent_when_that_is_less_than_a_screenful(self):
        note,wheels,_=self.scroll(Page(),amount=3)
        self.assertEqual((note['scrolled']['amount'],wheels),(3,3))
        self.assertNotIn('stopped',note['scrolled']);self.assertNotIn('amount_requested',note['scrolled'])
        self.assertEqual(note['scroll_evidence']['actual_pixels'],36)

    def test_one_tick_is_what_it_always_was(self):
        note,wheels,_=self.scroll(Page())
        self.assertEqual((note['scrolled'],wheels),({'direction':'down','amount':1},1))
        self.assertEqual(note['scroll_evidence']['measurement'],'pixel translation estimate')

    def test_ticks_stop_at_the_end_of_the_content(self):
        box=Page(length=140)                                    # 30 pixels below the window: two ticks, a half one, then none
        note,wheels,_=self.scroll(box,amount=30)
        scrolled=note['scrolled']
        self.assertEqual((scrolled['stopped'],scrolled['ticks_pixels'],wheels),('end',[12,12,6,0],4))
        self.assertEqual((note['scroll_evidence']['actual_pixels'],note['scroll_evidence']['boundary']),(30,'END_REACHED'))

    def test_a_scroll_up_is_measured_upwards(self):
        box=Page();box.at=600
        note,_,_=self.scroll(box,amount=4,direction='up')
        self.assertEqual((note['scrolled']['ticks_pixels'],note['scroll_evidence']['actual_pixels'],box.at),([12]*4,-48,552))

    def test_a_tick_that_cannot_be_measured_is_the_last_one(self):
        box=Page()
        def wheel(args,**kwargs):
            if args[:2]==['xdotool','click']:box.noise=(box.noise or 0)+1     # another page altogether
        _,view=m.image_view(box.capture(),{},box)
        with patch.object(m,'get',return_value=box),patch.object(m,'run',side_effect=wheel) as run,patch.object(m,'settle',return_value=True):
            result=m.t_scroll({'view_id':view['view_id'],'x':80,'y':60,'amount':30})
        note=json.loads(result[0]['text'])
        self.assertEqual((note['scrolled']['amount'],note['scrolled']['stopped'],note['scrolled']['ticks_pixels']),(1,'unmeasured',[None]))
        self.assertEqual([c.args[0] for c in run.call_args_list].count(['xdotool','click','5']),1)
        self.assertEqual(note['scroll_evidence']['coverage'],'UNKNOWN')
        self.assertIs(note['recovery']['required'],True)

    def test_the_user_taking_the_sandbox_between_ticks_ends_them_and_says_how_many_went(self):
        box=Page()
        def ownership(_):
            ticks = sum(call.args[0]==['xdotool','click','5'] for call in run.call_args_list)
            return {'mode':'human','by':'user'} if ticks >= 2 else {'mode':'agent'}
        _,view=m.image_view(box.capture(),{},box)
        with patch.object(m,'get',return_value=box),patch.object(m,'run',side_effect=box.wheel) as run,patch.object(m,'settle',return_value=True),\
                patch.object(m,'read_control',side_effect=ownership),patch.object(m,'public_control',side_effect=lambda s:s):
            with self.assertRaises(m.ToolError) as error:m.t_scroll({'view_id':view['view_id'],'x':80,'y':60,'amount':30})
        self.assertEqual(error.exception.code,'USER_TOOK_OVER')
        self.assertEqual([c.args[0] for c in run.call_args_list].count(['xdotool','click','5']),2)
        self.assertEqual((error.exception.receipt['ticks_sent'],error.exception.receipt['input_dispatched']),(2,True))
        self.assertIn('2 wheel tick(s) were sent',error.exception.message)

    def test_a_window_that_opens_ends_the_ticks(self):
        box=Page();capture=box.capture
        def changed():
            image=capture()
            if box.at>=24:image.info['window_context']+=(('menu',900,10,10,50,50),)
            return image
        box.capture=changed
        note,wheels,_=self.scroll(box,amount=30)
        self.assertEqual((note['scrolled']['stopped'],wheels),('window_changed',2))


class Chat:
    """A chat-like screen, 400x300: a side bar, a title strip, a pane of bubbles on white (rows 40..260) and an
    input box under it. What the pane shows is `at`; the window title shows a count that changes with it."""
    pane = (100, 40, 400, 260)

    def __init__(self, bubbles=None, seed=3):
        import random
        pick = random.Random(seed)
        self.page = Image.new('RGB', (300, 3000), 'white')
        draw, y = ImageDraw.Draw(self.page), 8
        while y < 2900:
            high, wide, left = bubbles or pick.randrange(18, 70), pick.randrange(60, 200), pick.choice((10, 90))
            if bubbles:
                wide, left = 150, 10
            draw.rounded_rectangle((left, y, left + wide, y + high), 6, fill='#95ec69' if bubbles else pick.choice(('#95ec69', '#ededed')))
            for row in range(y + 6, y + high - 6, 12):
                draw.line((left + 8, row, left + wide - (20 if bubbles else pick.randrange(8, 40)), row), fill='#222222', width=2)
            y += high + (12 if bubbles else pick.randrange(8, 40))

    def shows(self, at):
        image = Image.new('RGB', (400, 300), '#f7f7f7')
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, 99, 299), fill='#2e2e2e')
        draw.rectangle((100, 0, 399, 39), fill='white')
        draw.text((110, 4), f'top {at}', fill='black')
        draw.rectangle((100, 260, 399, 299), fill='white')
        draw.line((100, 260, 399, 260), fill='#d0d0d0')
        left, top, right, bottom = self.pane
        image.paste(self.page.crop((0, at, right - left, at + bottom - top)), (left, top))
        return image


class Shift(unittest.TestCase):
    """What one wheel tick moved, measured from two captures of a whole screen (scroll_evidence.shift)."""

    def test_a_pane_between_still_bars_is_measured_though_a_title_counts(self):
        from scroll_evidence import shift
        chat = Chat()
        for at, step in ((600, 37), (900, 60), (1500, 5)):
            down, up = shift(chat.shows(at), chat.shows(at + step), 'down'), shift(chat.shows(at + step), chat.shows(at), 'up')
            self.assertEqual((down['pixels'], up['pixels']), (step, step), (at, step, down, up))
            for found in (down, up):
                left, top, right, bottom = found['area']
                # the pane, never more: the title strip and the input box are not in it
                self.assertTrue(40 <= top and bottom <= 260 and 100 <= left and right <= 400, found)
                self.assertGreater(bottom - top, 150, found)
            # the other way round nothing fits
            self.assertIsNone(shift(chat.shows(at), chat.shows(at + step), 'up'))
        # a tick that moved more than half the pane leaves too little of the old screen to be sure of
        self.assertIsNone(shift(chat.shows(900), chat.shows(1050), 'down'))

    def test_sideways_is_measured_along_the_columns(self):
        from scroll_evidence import shift
        chat = Chat()
        turned = lambda at: chat.shows(at).transpose(Image.Transpose.TRANSPOSE)
        right, left = shift(turned(700), turned(760), 'right'), shift(turned(760), turned(700), 'left')
        self.assertEqual((right['pixels'], left['pixels']), (60, 60))
        self.assertTrue(40 <= right['area'][0] and right['area'][2] <= 260, right)
        self.assertIsNone(shift(turned(700), turned(760), 'down'))

    def test_rows_that_repeat_are_not_measured(self):
        from scroll_evidence import shift
        chat = Chat(bubbles=28)             # every bubble alike, 40 pixels apart: 7, 47 and 87 fit equally
        self.assertIsNone(shift(chat.shows(600), chat.shows(607), 'down'))

    def test_a_picture_that_changed_without_moving_is_not_measured(self):
        import random
        from scroll_evidence import shift
        def frame(seed):
            image, pick = Chat().shows(600), random.Random(seed)
            draw = ImageDraw.Draw(image)
            for _ in range(300):
                x, y = pick.randrange(100, 380), pick.randrange(40, 240)
                draw.rectangle((x, y, x + pick.randrange(4, 30), y + pick.randrange(4, 30)),
                               fill=(pick.randrange(256), pick.randrange(256), pick.randrange(256)))
            return image
        self.assertIsNone(shift(frame(1), frame(2), 'down'))
        self.assertIsNone(shift(frame(1), frame(1), 'down'))

    def test_flat_shapes_alone_are_measured_too(self):
        from scroll_evidence import shift
        def frame(at):
            image = Image.new('RGB', (40, 300), 'white')        # so narrow that a row is one reduced pixel wide
            ImageDraw.Draw(image).rectangle((0, 100 - at, 39, 180 - at), fill='#3366cc')
            return image
        self.assertEqual(shift(frame(0), frame(25), 'down')['pixels'], 25)

if __name__ == '__main__':unittest.main()
