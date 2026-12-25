"""A screen that moves by itself never blocks input: only the window under the point and the control at the point do.

Fixture tests on a drawn screen and a stepped clock (no X server): a playing video, a progress bar, a caret, a
whole-screen ripple, a window that opens by itself, a video a misclick started. The real-pixel counterpart is
test_motion_host.py.
"""
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal

import motion
import server as m


from test_input_backend import recorded_pointer


class Clock:
    def __init__(self):
        self.value = 5000.0

    def time(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


def video(rect):
    """Every pixel of rect differs from frame to frame, 25 frames a second."""
    def layer(image, draw, t):
        frame = int(t * 25)
        for x in range(rect[0], rect[2], 4):
            draw.rectangle((x, rect[1], min(rect[2], x + 4) - 1, rect[3] - 1),
                           fill=((x + frame * 37) % 256, (x * 3 + frame * 11) % 256, (frame * 53) % 256))
    return layer


def button(rect, fill="steelblue"):
    return lambda image, draw, t: draw.rectangle((rect[0], rect[1], rect[2] - 1, rect[3] - 1), fill=fill)


class Screen:
    """A private GUI screen drawn from layers at the clock's time; one application window fills it."""
    display = "geometry-fixture"
    id, gui, window, label = "sbx_0f0f0f0f", True, None, "motion · sbx_0f0f0f0f"
    env = {"DISPLAY": ":motion-test"}

    def __init__(self, clock, size=(640, 400)):
        self.clock, self.size, self.layers, self.sent = clock, size, [], []
        self.stack = [(11, 4242, 77, ("app", "App"), 0, 0, size[0], size[1], 2)]
        self.app = Mock()
        self.app.poll.return_value = None
        self.operation_lock = threading.RLock()
        self.on_input = None

    def capture(self):
        image = Image.new("RGB", self.size, (236, 236, 236))
        draw = ImageDraw.Draw(image)
        for layer in self.layers:
            layer(image, draw, self.clock.value)
        image.info["window_context"] = tuple(self.stack)
        return image

    def geometry(self):
        return self.size

    def windows(self):
        return []

    def check(self):
        pass

    def input(self, command, **kwargs):
        self.sent.append(command)
        wheel = command[:2] == ["xdotool", "click"] and command[2:] in (["4"], ["5"], ["6"], ["7"])
        if command[:2] == ["xdotool", "click"] and not wheel:
            raise AssertionError("a GUI click bypassed the native transaction")
        if self.on_input and (command[:2] == ["native", "click"] or wheel):
            self.on_input()


def setUpModule():
    quiet = patch.object(m, "screen_journal", return_value=None)
    quiet.start()
    unittest.addModuleCleanup(quiet.stop)


def note(result):
    return json.loads(result["content"][0]["text"])


class InputContract(unittest.TestCase):
    def test_only_plain_wheel_clicks_are_legacy(self):
        screen = Screen(Clock())
        for wheel in ("4", "5", "6", "7"):
            screen.input(["xdotool", "click", wheel])
        for args in (["1"], ["2"], ["3"], ["--repeat", "2", "4"], ["4", "1"]):
            with self.assertRaises(AssertionError):
                screen.input(["xdotool", "click", *args])

    def test_draw_speed_contract(self):
        desc = m.TOOLS["sandbox_reflex"][2]["properties"]["speed"]["description"]
        self.assertIn("4 px", desc)
        self.assertIn("480 px/s", desc)


class Case(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.box = Screen(self.clock)
        for target, name, value in ((m.time, "time", self.clock.time), (m.time, "sleep", self.clock.sleep),
                                    (m, "get", lambda args: self.box), (m, "run", self.box.input),
                                    (m, "PRIVATE_ONLY", True)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, name, **args):
        """One tool call the way the server's request handler runs it."""
        steps = getattr(self.box, "steps", 0)
        try:
            with self.box.operation_lock:
                content = m.run_tool(name, dict(args), self.box)
        except m.ToolError as err:
            answer = m.soft_answer(self.box, name, args, err, steps)
            if answer is None:
                raise
            return answer
        return {"content": content, "isError": False}

    def clicks(self):
        return [c for c in self.box.sent if c[:2] == ["native", "click"]]

    def moves(self):
        return [tuple(c[-2:]) for c in self.box.sent if c[:2] == ["xdotool", "mousemove"]]


class Cells(unittest.TestCase):
    def test_one_pixel_one_step_brighter_is_one_changed_cell(self):
        before = Image.new("RGB", (100, 70), (10, 10, 10))
        after = before.copy()
        after.putpixel((37, 50), (10, 11, 10))
        self.assertEqual(motion.changed_cells(before, after), {3 * 7 + 2})       # 7 cells a row; column 2, row 3
        self.assertEqual(motion.changed_cells(before, before.copy()), set())
        self.assertIsNone(motion.changed_cells(before, Image.new("RGB", (90, 70))))

    def test_the_last_partial_column_and_row_are_cells_too(self):
        before = Image.new("RGB", (100, 70), "white")
        after = before.copy()
        after.putpixel((99, 69), (0, 0, 0))
        self.assertEqual(motion.changed_cells(before, after), {4 * 7 + 6})

    def test_within_sees_no_difference_one_pixel_outside_it(self):
        before = Image.new("RGB", (100, 70), "white")
        after = before.copy()
        after.putpixel((29, 40), (0, 0, 0))
        self.assertEqual(motion.changed_cells(before, after, within=(30, 30, 60, 60)), set())
        self.assertEqual(motion.changed_cells(before, after, within=(29, 30, 60, 60)), {2 * 7 + 1})

    def test_cells_of_a_rectangle_and_their_neighbours(self):
        self.assertEqual(motion.cells_in((16, 16, 33, 32), (100, 70)), {8, 9})
        self.assertEqual(motion.dilate({0}, (100, 70)), {0, 1, 7, 8})

    def test_a_filled_block_is_a_video_and_a_small_one_an_animation(self):
        size = (640, 400)
        found = motion.regions(motion.cells_in((40, 40, 360, 220), size) | motion.cells_in((500, 300, 520, 320), size),
                               motion.cells_in((100, 380, 300, 390), size), size)
        self.assertEqual([r["kind"] for r in found], ["video", "changing", "animation"])
        self.assertEqual((found[0]["x"], found[0]["y"], found[0]["width"], found[0]["height"]), (32, 32, 336, 192))

    def test_the_window_a_click_reaches_is_the_top_viewable_one_under_the_point(self):
        back, front = (1, 10, 5, ("a", "A"), 0, 0, 640, 400, 2), (2, 11, 6, ("b", "B"), 100, 100, 200, 100, 2)
        hidden = (3, 12, 7, ("c", "C"), 0, 0, 640, 400, 0)
        self.assertEqual(motion.top_window((back, front, hidden), 150, 150), front)
        self.assertEqual(motion.top_window((back, front, hidden), 50, 50), back)
        self.assertIsNone(motion.top_window((front,), 50, 50))


class Tracker(unittest.TestCase):
    def frames(self, layers, seconds, track=None, start=0.0, step=0.05, epoch=0):
        track, t = track or motion.Motion(), start
        while t < start + seconds:
            image = Image.new("RGB", (320, 200), "white")
            draw = ImageDraw.Draw(image)
            for layer in layers:
                layer(image, draw, t)
            track.feed(image, t, epoch)
            t += step
        return track, t

    def test_a_change_that_happens_once_is_not_motion(self):
        track, now = self.frames([lambda image, draw, t: draw.rectangle((10, 10, 60, 40), fill="red" if t > 0.2 else "white")], 2.0)
        self.assertEqual(track.moving(now), set())
        self.assertEqual(track.unsettled(now, 0.25), set())

    def test_continuous_change_is_motion_after_a_moment_and_at_once_when_seen_before(self):
        clip = [video((32, 32, 224, 144))]
        track, now = self.frames(clip, 0.6)
        self.assertEqual(track.moving(now), set())                      # could still be a page loading
        self.assertTrue(track.unsettled(now, 0.25))
        track, now = self.frames(clip, 1.0, track, start=now)
        self.assertEqual(track.moving(now), motion.cells_in((32, 32, 224, 144), (320, 200)))
        self.assertEqual(track.unsettled(now, 0.25), set())
        # ten seconds later (another tool call): known again within 0.4 s, not 1.2 s
        track, now = self.frames(clip, 0.4, track, start=now + 10)
        self.assertEqual(track.moving(now), motion.cells_in((32, 32, 224, 144), (320, 200)))

    def test_a_clock_that_ticks_by_itself_is_recurring_but_an_inputs_effect_is_not(self):
        tick = [lambda image, draw, t: draw.rectangle((16, 16, 31, 31), fill=(int(t) * 40 % 256, 0, 0))]
        track, now = self.frames(tick, 2.4, epoch=1)                    # changes at 1 s and 2 s: right after the input
        self.assertEqual(track.recurring(now), set())
        track, now = self.frames(tick, 4.0, track, start=now, epoch=1)  # 3 s, 4 s, 5 s, 6 s: nobody asked for these
        self.assertEqual(track.recurring(now), {21})


    def at(self, track, times, cell=(16, 16, 31, 31), epoch=1, context=None, size=(320, 200)):
        """One capture at each time; the cell's colour is another one at each."""
        for n, t in enumerate(times):
            image = Image.new("RGB", size, "white")
            ImageDraw.Draw(image).rectangle(cell, fill=(n * 40 % 256, 90, 0))
            if context is not None:
                image.info["window_context"] = context
            track.feed(image, t, epoch)
        return track

    def test_every_tick_of_one_scroll_is_an_input_not_the_screen_changing_by_itself(self):
        # WeChat, 2026-11-10: twelve wheel ticks 0.8 s apart; the chat pane was reported as "changing" for a minute
        ticks = [round(0.8 * n, 1) for n in range(1, 13)]
        blind = self.at(motion.Motion(), [0.0] + ticks)
        self.assertEqual(blind.recurring(ticks[-1]), {21})              # what one input epoch for the whole call made of it
        track = motion.Motion()
        self.at(track, [0.0])
        for n, t in enumerate(ticks):
            track.input(t - 0.3)                                        # the tick, then the look at what it moved
            image = Image.new("RGB", (320, 200), "white")
            ImageDraw.Draw(image).rectangle((16, 16, 31, 31), fill=(n * 40 % 256, 0, 90))
            track.feed(image, t, 1)
        self.assertEqual(track.recurring(ticks[-1]), set())

    def test_ticks_in_quick_succession_are_not_an_animation_and_a_video_beside_them_stays_one(self):
        # Chromium on a real screen, 2026-11-10: three ticks of one scroll, each animated for a moment, 0.5 s apart:
        # one unbroken run of changes longer than PROVEN, reported as "animation" regions
        def run(inputs):
            track, t, n = motion.Motion(), 0.0, 0
            while t < 4.0:
                if inputs and t >= 2.0 and abs((t - 2.0) % 0.5) < 1e-6:
                    track.input(1000.0 + t)
                image = Image.new("RGB", (320, 200), "white")
                draw = ImageDraw.Draw(image)
                draw.rectangle((200, 120, 263, 167), fill=(n * 37 % 256, n * 11 % 256, 80))        # a video, all along
                if t >= 2.0:
                    draw.rectangle((16, 16, 31, 31), fill=(0, n * 40 % 256, 90))                   # the scrolled rows
                track.feed(image, 1000.0 + t, 1)
                t, n = round(t + 0.1, 1), n + 1
            return track.moving(1000.0 + t - 0.1)
        video = set(motion.cells_in((200, 120, 264, 168), (320, 200)))
        self.assertEqual(run(inputs=False), video | {21})
        self.assertEqual(run(inputs=True), video)

    def test_a_page_that_drew_itself_is_still_again_soon_after_and_a_clock_is_not(self):
        track = self.at(motion.Motion(), [0.0, 3.0, 4.0, 5.0])          # a page loading: three changes nobody asked for
        self.assertEqual(track.recurring(5.1), {21})
        self.assertEqual(track.recurring(5.0 + motion.Motion.RECUR_QUIET + 0.1), set())
        slow = self.at(motion.Motion(), [0.0, 3.0, 23.0, 43.0])         # a bar seen once per call, twenty seconds apart
        self.assertEqual(slow.recurring(43.0 + 50), {21})               # keeps to its rhythm: three of its own gaps
        self.assertEqual(slow.recurring(43.0 + 61), set())

    def test_one_late_change_after_a_long_rest_is_one_change(self):
        track = self.at(motion.Motion(), [0.0, 11.0, 12.0, 13.0])
        self.at(track, [399.9, 400.0], cell=(16, 16, 31, 31), epoch=1)
        self.assertEqual(track.recurring(400.1), set())

    def test_a_window_that_opens_or_closes_takes_what_was_known_under_it_with_it(self):
        app = (11, 4242, 77, ("app", "App"), 0, 0, 320, 200, 2)
        browser = (12, 4343, 78, ("chrome", "Chrome"), 0, 0, 160, 100, 2)
        track = self.at(motion.Motion(), [0.0, 3.0, 4.0, 5.0], context=(app, browser))       # a counter in the browser
        self.at(track, [5.2, 5.3], cell=(200, 120, 215, 135), context=(app, browser))        # and a change beside it
        self.assertEqual(track.recurring(5.3), {21})
        gone = Image.new("RGB", (320, 200), "white")
        gone.info["window_context"] = (app,)
        track.feed(gone, 6.0, 1)                                        # the browser closed
        self.assertEqual(track.recurring(6.0), set())
        self.assertNotIn(21, track.cells)
        self.assertIn(7 * 20 + 12, track.cells)                         # what is known outside its rectangle stays
        # what a window draws in its first moments is its arrival, not the screen changing by itself
        self.at(track, [6.5, 7.2, 7.9, 8.4], cell=(16, 16, 31, 31), context=(app, browser))
        self.assertEqual(track.recurring(8.4), set())

    def test_windows_relaid_are_the_ones_that_opened_closed_moved_or_were_restacked(self):
        a, b = (1, 10, 5, ("a", "A"), 0, 0, 640, 400, 2), (2, 11, 6, ("b", "B"), 100, 100, 200, 100, 2)
        c = (3, 12, 7, ("c", "C"), 300, 0, 100, 50, 2)
        self.assertEqual(motion.relaid((a, b), (a, b)), [])
        self.assertEqual(motion.relaid((a,), (a, b)), [(100, 100, 300, 200)])
        self.assertEqual(motion.relaid((a, b), (a,)), [(100, 100, 300, 200)])
        moved = b[:4] + (120, 100, 200, 100, 2)
        self.assertEqual(sorted(motion.relaid((a, b), (a, moved))), [(100, 100, 300, 200), (120, 100, 320, 200)])
        hidden = b[:8] + (0,)
        self.assertEqual(motion.relaid((a, b), (a, hidden)), [(100, 100, 300, 200)])
        self.assertEqual(sorted(motion.relaid((a, b, c), (a, c, b))), [(100, 100, 300, 200), (300, 0, 400, 50)])
        self.assertEqual(motion.relaid((a, b, c), (a, b)), [(300, 0, 400, 50)])               # closing one restacks none
        self.assertEqual(motion.relaid(None, ("not", "tuples")), [])


@recorded_pointer(m, clicks="drawn")
class MovingScreens(Case):
    def test_a_chat_paged_by_many_ticks_is_not_a_screen_that_changes_by_itself(self):
        # every tick takes the app 0.8 s, as WeChat did: the call lasts longer than any one input's effect
        rows = [(n * 53 % 200 + 30, n * 97 % 200 + 30, n * 31 % 200 + 30) for n in range(200)]
        top = {"y": 3000}

        def chat(image, draw, t):
            for n, colour in enumerate(rows):
                y = n * 29 - top["y"] + 40
                if 40 <= y and y + 22 < 360:
                    draw.rectangle((60, y, 580, y + 22), fill=colour)

        def tick():
            top["y"] -= 37
            self.clock.sleep(0.8)
        self.box.layers.append(chat)
        self.box.on_input = tick
        shot = self.call("sandbox_screenshot")
        scrolled = self.call("sandbox_scroll", view_id=note(shot)["image"]["view_id"], x=320, y=200, direction="up", amount=12)
        body = note(scrolled)
        self.assertGreaterEqual(body["scrolled"]["amount"], 6, body["scrolled"])
        self.assertEqual(set(body["scrolled"]["ticks_pixels"]), {37})
        self.assertNotIn("motion", body["image"])
        self.assertEqual(m.tracker(self.box).recurring(self.clock.value), set())
        self.box.on_input = None
        clicked = self.call("sandbox_click", view_id=body["image"]["view_id"], x=320, y=200)
        self.assertEqual(note(clicked)["action_receipt"]["validation_scope"], "target")    # compared, not waved through

    def test_a_video_beside_a_button_is_reported_and_blocks_neither_the_button_nor_itself(self):
        self.box.layers += [video((40, 40, 360, 220)), button((460, 300, 560, 340))]
        shot = self.call("sandbox_screenshot")
        self.assertLess(self.clock.value - 5000, 1.6)                   # told video from loading in about 1.2 s
        regions = note(shot)["image"]["motion"]["dynamic_regions"]
        self.assertEqual([r["kind"] for r in regions], ["video"])
        self.assertEqual((regions[0]["x"], regions[0]["y"], regions[0]["width"], regions[0]["height"]), (32, 32, 336, 192))
        view = note(shot)["image"]["view_id"]
        self.clock.sleep(20)                                            # the agent thinks; the video plays on
        clicked = self.call("sandbox_click", view_id=view, x=510, y=320, intent="press the button")
        self.assertIs(clicked["isError"], False)
        receipt = note(clicked)["action_receipt"]
        self.assertEqual((receipt["input_dispatched"], receipt["validation_scope"]), (True, "target"))
        self.assertIs(note(clicked)["screen_settled"], True)            # the video does not keep the result waiting
        self.assertEqual(self.moves()[-1], ("510", "320"))
        on_video = self.call("sandbox_click", view_id=view, x=200, y=130)
        self.assertEqual(note(on_video)["action_receipt"]["validation_scope"], "dynamic_region")
        self.assertEqual(len(self.clicks()), 2)

    def test_a_progress_bar_above_the_play_button_does_not_block_it(self):
        # QQ音乐, 2026-11-10: the bar and the running time sit just above the control that is clicked
        self.box.layers += [button((300, 330, 340, 370)),
                            lambda image, draw, t: draw.rectangle((100, 322, 100 + int(t * 3) % 440, 327), fill="green"),
                            lambda image, draw, t: draw.rectangle((560, 318, 560 + int(t) % 60, 330), fill="black")]
        view = m.image_view(self.box.capture(), {}, self.box)[1]["view_id"]     # an image taken with no knowledge of motion
        self.clock.sleep(7)
        clicked = self.call("sandbox_click", view_id=view, x=320, y=350)
        receipt = note(clicked)["action_receipt"]
        self.assertEqual((receipt["input_dispatched"], receipt["validation_scope"]), (True, "target"))
        self.assertGreater(receipt["changed_elsewhere"], 0)

    def test_a_bar_through_the_control_itself_is_shown_once_and_then_the_click_goes(self):
        self.box.layers += [button((300, 330, 340, 370)),
                            lambda image, draw, t: draw.rectangle((100, 346, 300 + int(t * 0.8) * 9 % 40, 351), fill="green")]
        view = m.image_view(self.box.capture(), {}, self.box)[1]["view_id"]
        self.clock.sleep(30)
        first = self.call("sandbox_click", view_id=view, x=320, y=350)
        self.assertIs(first["isError"], False)
        self.assertEqual((note(first)["status"], note(first)["performed"]), ("NOT_SENT_SCREEN_CHANGED", False))
        self.assertEqual(self.clicks(), [])
        images = [part for part in first["content"] if part["type"] == "image"]
        self.assertEqual(len(images), 2)                                # consecutive looks at the spot, then the screen
        self.clock.sleep(3)                                             # the bar has moved on again
        second = self.call("sandbox_click", view_id=note(first)["fresh_view_id"], x=320, y=350)
        receipt = note(second)["action_receipt"]
        self.assertIs(receipt["input_dispatched"], True)
        self.assertIn(receipt["validation_scope"], ("window_only", "dynamic_region"))
        self.assertEqual(len(self.clicks()), 1)

    def test_a_whole_screen_that_ripples_stays_clickable(self):
        self.box.layers += [video((0, 0, 640, 400))]
        shot = self.call("sandbox_screenshot")
        self.assertEqual(note(shot)["image"]["motion"]["dynamic_regions"][0]["kind"], "video")
        for _ in range(3):
            self.clock.sleep(4)
            clicked = self.call("sandbox_click", view_id=note(shot)["image"]["view_id"], x=300, y=200)
            self.assertEqual(note(clicked)["action_receipt"]["validation_scope"], "dynamic_region")
            shot = clicked
        self.assertEqual(len(self.clicks()), 3)

    def test_a_ripple_met_without_warning_costs_one_look_not_a_dead_end(self):
        self.box.layers += [video((0, 0, 640, 400))]
        view = m.image_view(self.box.capture(), {}, self.box)[1]["view_id"]
        self.clock.sleep(2)
        first = self.call("sandbox_click", view_id=view, x=300, y=200)
        self.assertEqual(note(first)["status"], "NOT_SENT_SCREEN_CHANGED")
        second = self.call("sandbox_click", view_id=note(first)["fresh_view_id"], x=300, y=200)
        self.assertIs(note(second)["action_receipt"]["input_dispatched"], True)
        self.assertEqual(len(self.clicks()), 1)

    def test_a_caret_that_blinks_at_the_target_is_waited_out(self):
        self.box.layers += [button((200, 100, 440, 130), fill="white"),
                            lambda image, draw, t: draw.line((230, 105, 230, 125), fill="black") if (t % 1.0) < 0.75 else None]
        self.clock.value = 5000.1                                       # caret shown
        view = m.image_view(self.box.capture(), {}, self.box)[1]["view_id"]
        self.clock.value = 5010.8                                       # caret hidden for another 0.2 s
        clicked = self.call("sandbox_click", view_id=view, x=235, y=115)
        receipt = note(clicked)["action_receipt"]
        self.assertEqual((receipt["input_dispatched"], receipt["validation_scope"]), (True, "target"))
        self.assertGreater(receipt["looks"], 1)

    def test_a_window_that_opened_over_the_point_stops_the_click_until_it_was_seen(self):
        self.box.layers += [button((300, 180, 380, 220))]
        view = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        dialog = (12, 4242, 77, ("app", "Dialog"), 250, 150, 200, 120, 2)
        self.box.stack.append(dialog)
        self.box.layers.append(button((250, 150, 450, 270), fill="khaki"))
        first = self.call("sandbox_click", view_id=view, x=340, y=200)
        self.assertEqual((note(first)["status"], self.clicks()), ("NOT_SENT_SCREEN_CHANGED", []))
        self.assertIn("window under that point", note(first)["reason"])
        again = self.call("sandbox_click", view_id=view, x=340, y=200)         # the old view again: still not sent
        self.assertEqual((note(again)["performed"], self.clicks()), (False, []))
        seen = self.call("sandbox_click", view_id=note(again)["fresh_view_id"], x=340, y=200)
        self.assertEqual(note(seen)["action_receipt"]["validation_scope"], "target")
        self.assertEqual(len(self.clicks()), 1)

    def test_a_window_elsewhere_changes_nothing(self):
        self.box.layers += [button((300, 180, 380, 220))]
        view = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        self.box.stack.append((13, 4242, 77, ("app", "Toast"), 500, 10, 120, 40, 2))
        self.box.layers.append(button((500, 10, 620, 50), fill="khaki"))
        receipt = note(self.call("sandbox_click", view_id=view, x=340, y=200))["action_receipt"]
        self.assertEqual((receipt["input_dispatched"], receipt["validation_scope"]), (True, "target"))
        self.assertIs(receipt["windows_changed_elsewhere"], True)

    def test_a_video_a_misclick_started_is_shown_and_does_not_trap_the_agent(self):
        thumbnail, close, like = (40, 40, 200, 130), (600, 10, 630, 40), (300, 150, 340, 180)
        self.box.layers += [button(thumbnail, "gray"), button(close, "firebrick"), button(like)]
        before = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        self.box.on_input = lambda: self.box.layers.append(video((40, 40, 520, 310)))     # the player opens over the page
        clicked = self.call("sandbox_click", view_id=before, x=100, y=80, expect="the article opens")
        self.box.on_input = None
        self.assertIs(note(clicked)["screen_settled"], True)            # within the settle limit although it never stops
        self.assertEqual(note(clicked)["image"]["motion"]["dynamic_regions"][0]["kind"], "video")
        # the like button it saw before the click is now under the video: not sent, shown
        stale = self.call("sandbox_click", view_id=before, x=320, y=165)
        self.assertEqual((note(stale)["status"], len(self.clicks())), ("NOT_SENT_SCREEN_CHANGED", 1))
        # the close button never changed: the old view is still good for it
        closed = self.call("sandbox_click", view_id=before, x=615, y=25)
        self.assertEqual(note(closed)["action_receipt"]["validation_scope"], "target")
        self.assertEqual(len(self.clicks()), 2)

    def test_a_changed_target_is_refused_softly_a_bounded_number_of_times(self):
        self.box.layers += [button((300, 180, 380, 220))]
        view = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        self.box.layers.append(button((300, 180, 380, 220), fill="orange"))     # the control is another one now
        for _ in range(m.SOFT_LIMIT):
            answer = self.call("sandbox_click", view_id=view, x=340, y=200)
            self.assertEqual((answer["isError"], note(answer)["performed"]), (False, False))
        with self.assertRaises(m.ToolError) as error:
            self.call("sandbox_click", view_id=view, x=340, y=200)
        self.assertEqual(error.exception.code, "STALE_VIEW")
        self.assertIn("4 inputs in a row were not sent", error.exception.message)
        self.assertEqual(self.clicks(), [])
        # never a dead end: the next one is answered with a fresh look again, and that look's view goes through
        answer = self.call("sandbox_click", view_id=view, x=340, y=200)
        sent = self.call("sandbox_click", view_id=note(answer)["fresh_view_id"], x=340, y=200)
        self.assertEqual(note(sent)["action_receipt"]["validation_scope"], "target")

    def test_most_of_a_still_screen_changing_is_another_screen(self):
        self.box.layers += [button((280, 160, 400, 240))]
        view = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        self.box.layers.insert(0, lambda image, draw, t: draw.rectangle((0, 0, 639, 399), fill="navy"))   # a new page behind the same button
        answer = self.call("sandbox_click", view_id=view, x=340, y=200)
        self.assertEqual(note(answer)["status"], "NOT_SENT_SCREEN_CHANGED")
        self.assertIn("% of the still parts", note(answer)["reason"])


@recorded_pointer(m, clicks="drawn")
class FewerErrors(Case):
    def test_pixels_without_a_view_are_read_against_the_last_whole_screen_image(self):
        self.box.layers += [button((300, 180, 380, 220))]
        first = self.call("sandbox_click", x=340, y=200)                # nothing was looked at yet
        self.assertEqual((first["isError"], note(first)["status"], self.clicks()), (False, "NOT_SENT_LOOK_FIRST", []))
        second = self.call("sandbox_click", x=340, y=200)               # read from the screenshot that answer carried
        receipt = note(second)["action_receipt"]
        self.assertEqual((receipt["input_dispatched"], receipt["view_assumed"]), (True, note(first)["fresh_view_id"]))

    def test_a_crop_is_never_assumed(self):
        self.box.layers += [button((300, 180, 380, 220))]
        self.call("sandbox_screenshot", region={"x": 280, "y": 160, "width": 120, "height": 80})
        answer = self.call("sandbox_click", x=40, y=40)
        self.assertEqual((note(answer)["status"], self.clicks()), ("NOT_SENT_LOOK_FIRST", []))

    def test_a_point_outside_the_image_is_answered_with_the_image(self):
        view = note(self.call("sandbox_screenshot", max_side=320))["image"]
        answer = self.call("sandbox_click", view_id=view["view_id"], x=600, y=200)
        self.assertEqual((answer["isError"], note(answer)["status"], self.clicks()), (False, "NOT_SENT_OUTSIDE_THE_IMAGE", []))

    def test_a_zoom_into_a_view_no_longer_kept_is_the_whole_screen_and_says_so(self):
        kept = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        self.box.views.pop(kept)                                        # dropped for newer ones
        shot = note(self.call("sandbox_screenshot", view_id=kept, region={"x": 0, "y": 0, "width": 50, "height": 50}))
        self.assertIn("no longer kept", shot["zoom_not_applied"])
        self.assertEqual((shot["image"]["width"], shot["image"]["height"]), (640, 400))
        made_up = note(self.call("sandbox_screenshot", view_id="v_gone", region={"x": 0, "y": 0, "width": 50, "height": 50}))
        self.assertIn("no image of this sandbox has the view_id v_gone", made_up["zoom_not_applied"])
        self.assertEqual((made_up["image"]["width"], made_up["image"]["height"]), (640, 400))

    def test_a_view_id_that_was_never_returned_is_named_as_that(self):
        # 2026-11-10: an agent whose script could not read a scroll's answer went on with an id of its own
        self.box.layers += [button((300, 180, 380, 220))]
        self.call("sandbox_screenshot")
        answer = self.call("sandbox_click", view_id="view_d89c9a42c02a3d30", x=340, y=200)
        body = note(answer)
        self.assertEqual((answer["isError"], body["status"], self.clicks()), (False, "NOT_SENT_UNKNOWN_VIEW", []))
        self.assertIn("never composed", body["next"])
        self.assertEqual(body["clicked"], {"sent": False, "why": "NOT_SENT_UNKNOWN_VIEW"})
        sent = self.call("sandbox_click", view_id=body["fresh_view_id"], x=340, y=200)
        self.assertEqual(note(sent)["clicked"]["x"], 340)

    def test_an_input_that_was_not_sent_says_so_in_the_tools_own_field(self):
        # a script that reads only res.clicked / res.scrolled / res.keys must not see undefined
        view = note(self.call("sandbox_screenshot", max_side=320))["image"]
        for name, more, own, value in (
                ("sandbox_click", {}, "clicked", {"sent": False, "why": "NOT_SENT_OUTSIDE_THE_IMAGE"}),
                ("sandbox_hover", {}, "hover", {"sent": False, "why": "NOT_SENT_OUTSIDE_THE_IMAGE"}),
                ("sandbox_scroll", {}, "scrolled", {"sent": False, "why": "NOT_SENT_OUTSIDE_THE_IMAGE"})):
            answer = self.call(name, view_id=view["view_id"], x=600, y=200, **more)
            body = note(answer)
            self.assertEqual((body["performed"], body[own]), (False, value), name)
            self.assertEqual(body["action_receipt"], {"phase": "PRE_INPUT", "input_dispatched": False})
            self.assertNotIn("receipt", body)
            folded = json.loads(m.one_note(answer["content"])[0]["text"])       # what the agent's script reads
            self.assertEqual(folded["image"]["view_id"], body["fresh_view_id"])
        self.assertEqual(m.unsent("sandbox_type", "x"), {"typed_characters": 0, "submitted": False})
        self.assertEqual(m.unsent("sandbox_key", "x"), {"keys": []})

    def test_a_region_reaching_past_the_screen_is_shown_as_far_as_the_screen_goes(self):
        shot = note(self.call("sandbox_screenshot", region={"x": 500, "y": 300, "width": 400, "height": 400}))["image"]
        self.assertEqual(shot["region"], {"x": 500, "y": 300, "width": 140, "height": 100})
        self.assertEqual(shot["region_clipped"]["asked"], {"x": 500, "y": 300, "width": 400, "height": 400})
        whole = note(self.call("sandbox_screenshot"))["image"]
        self.assertNotIn("region_clipped", whole)
        for region in ({"x": 700, "y": 0, "width": 50, "height": 50}, {"x": 0, "y": 0, "width": 0, "height": 50},
                       {"x": 0.5, "y": 0, "width": 50, "height": 50}):
            with self.assertRaises(m.ToolError) as error:
                self.call("sandbox_screenshot", region=region)
            self.assertEqual(error.exception.code, "INVALID_REGION")

    def test_a_wait_that_runs_out_is_an_answer_with_the_screen(self):
        self.box.windows = lambda: [{"title": "Main"}]
        result = self.call("sandbox_wait", window_title="Export", timeout_seconds=1)
        self.assertIs(result["isError"], False)
        self.assertEqual((note(result)["waited"], note(result)["condition"]), ("timeout", {"window_title": "Export"}))
        self.assertEqual(result["content"][-1]["type"], "image")

    def test_a_misuse_is_still_an_error(self):
        view = note(self.call("sandbox_screenshot"))["image"]["view_id"]
        with self.assertRaises(m.ToolError) as error:
            self.call("sandbox_click", view_id=view, x=10, y=10, target_region={"x": 100, "y": 100, "width": 20, "height": 20})
        self.assertEqual(error.exception.code, "INVALID_REGION")


class Played(unittest.TestCase):
    """What kept changing while a screen was watched, as one rectangle per area."""
    SIZE = (1280, 800)

    def counts(self, *rects, times=5):
        out = {}
        for rect in rects:
            for i in motion.cells_in(rect, self.SIZE):
                out[i] = times
        return out

    def test_a_video_with_flat_fields_is_one_rectangle(self):
        # a 640x352 picture at (208, 128) whose two solid stripes (32 px wide: two cells) never change
        counts = self.counts((208, 128, 848, 480))
        for i in motion.cells_in((400, 128, 432, 480), self.SIZE) | motion.cells_in((208, 304, 848, 336), self.SIZE):
            counts.pop(i, None)
        self.assertEqual(motion.played(counts, self.SIZE), [{"x": 208, "y": 128, "width": 640, "height": 352, "kind": "video"}])

    def test_a_cell_that_changed_once_is_not_playing(self):
        counts = self.counts((208, 128, 848, 480))
        counts.update(self.counts((0, 0, 1280, 800), times=1) | counts)       # one repaint of the whole screen
        self.assertEqual([(r["x"], r["y"], r["kind"]) for r in motion.played(counts, self.SIZE)], [(208, 128, "video")])

    def test_two_videos_and_a_spinner_are_three_areas(self):
        counts = self.counts((0, 0, 320, 192), (640, 400, 1280, 800), (400, 96, 432, 128))
        self.assertEqual([(r["x"], r["y"], r["width"], r["height"], r["kind"]) for r in motion.played(counts, self.SIZE)],
                         [(640, 400, 640, 400, "video"), (0, 0, 320, 192, "video"), (400, 96, 32, 32, "animation")])

    def test_a_progress_bar_and_thin_scattered_change_are_not_video(self):
        bar = self.counts((100, 700, 900, 716))                              # 800x16
        self.assertEqual([r["kind"] for r in motion.played(bar, self.SIZE)], ["animation"])
        sparse = {i: 4 for n, i in enumerate(sorted(motion.cells_in((0, 0, 640, 320), self.SIZE))) if n % 6 == 0}
        self.assertNotIn("video", [r["kind"] for r in motion.played(sparse, self.SIZE)])

    def test_nothing_changed_is_nothing(self):
        self.assertEqual(motion.played({}, self.SIZE), [])
        self.assertEqual(motion.played({5: 1}, self.SIZE), [])


class Island(unittest.TestCase):
    """A control that holds still on a screen that moves as a whole stays a control: its pixels are compared."""

    def test_a_still_button_inside_a_moving_screen_is_not_one_of_its_moving_cells(self):
        from PIL import Image, ImageDraw
        track, size, button = motion.Motion(), (320, 192), (128, 64, 192, 112)
        for n in range(30):
            frame = Image.new("RGB", size, (n * 8 % 256, 90, 160))
            draw = ImageDraw.Draw(frame)
            # the button answers one press (a pressed look) and is otherwise still
            draw.rectangle((button[0], button[1], button[2] - 1, button[3] - 1), fill=(200, 200, 200) if n == 20 else (240, 240, 240))
            track.feed(frame, 100 + n * 0.1, epoch=1 if n >= 20 else 0)
        now, inside = 100 + 29 * 0.1, motion.cells_in(button, size)
        self.assertTrue(inside)
        self.assertFalse(inside & track.moving(now))
        moved = track.lately(now, (0, 0, *size))
        self.assertFalse(inside & moved)
        self.assertEqual(moved, set(range(20 * 12)) - inside)

    def test_a_part_of_a_picture_that_pauses_is_still_part_of_it_for_a_while(self):
        from PIL import Image
        track, size = motion.Motion(), (320, 192)
        for n in range(20):
            track.feed(Image.new("RGB", size, (n * 8 % 256, 90, 160)), 100 + n * 0.1)
        still = Image.new("RGB", size, (1, 2, 3))
        track.feed(still, 102.0)
        track.feed(still, 104.0)
        self.assertFalse(track.moving(104.0))
        self.assertEqual(len(track.lately(104.0, (0, 0, *size))), 20 * 12)
        self.assertFalse(track.lately(125.0, (0, 0, *size)))


if __name__ == "__main__":
    unittest.main()
