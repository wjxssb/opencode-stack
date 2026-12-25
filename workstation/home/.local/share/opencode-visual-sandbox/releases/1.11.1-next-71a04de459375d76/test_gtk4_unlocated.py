"""A window that tells its controls' sizes but not their places (GTK 4) gives no aim; a caret blink is no change."""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from PIL import Image, ImageDraw
import parts


def part(name, box, win="w1", frame=(0, 0, 360, 517)):
    return {"role": "push button", "name": name, "box": box,
            "window": {"dest": ":1.5", "path": "/" + win, "name": win, "box": list(frame)}}


class Unlocated(unittest.TestCase):
    def test_gtk4_frame_at_the_corner_while_x_has_it_elsewhere(self):
        got = parts.mark_unlocated([part("7", [0, 0, 62, 44]), part("8", [0, 0, 62, 44])],
                                   xwins=[[420, 165, 360, 517]])
        self.assertEqual([p.get("located") for p in got], [False, False])

    def test_a_window_really_at_the_corner_keeps_its_positions(self):
        # a menu bar, its first menu and that menu's first item all at 0,0 in a window that IS at 0,0
        ps = [part("File", [0, 0, 40, 20], frame=(0, 0, 800, 600)), part("File", [0, 0, 40, 20], frame=(0, 0, 800, 600)),
              part("New", [0, 0, 120, 22], frame=(0, 0, 800, 600)), part("Open", [0, 22, 120, 22], frame=(0, 0, 800, 600))]
        self.assertTrue(all(p.get("located") is None for p in parts.mark_unlocated(ps, xwins=[[0, 0, 800, 600]])))

    def test_without_x_geometry_the_parts_decide_at_the_frames_origin(self):
        ps = [part(n, [0, 0, 62, 44]) for n in "789"] + [part("x", [70, 0, 62, 44])]
        self.assertEqual({p.get("located") for p in parts.mark_unlocated(ps)}, {False})
        spread = [part(n, [i * 70, 0, 62, 44]) for i, n in enumerate("789")]
        self.assertTrue(all(p.get("located") is None for p in parts.mark_unlocated(spread)))

    def test_parts_outside_any_window_are_not_judged_together(self):
        loose = [{"role": "push button", "name": n, "box": [0, 0, 10, 10], "window": None} for n in "abcd"]
        self.assertTrue(all(p.get("located") is None for p in parts.mark_unlocated(loose)))


class Node:
    """What a window tells of one of its parts: where it is within the window."""
    def __init__(self, tree, path):
        self.tree, self.path = tree, path

    def get_extents(self, kind):
        self.tree.asked.append((self.path, kind))
        x, y, w, h = self.tree.at[self.path] if kind == parts.WINDOW else (0, 0, *self.tree.at[self.path][2:])
        return type("Rect", (), {"x": x, "y": y, "width": w, "height": h})

    def get_child_at_index(self, i):
        return Node(self.tree, self.tree.inner)


class Within(unittest.TestCase):
    """GTK 4 says where a part is in its window, and nothing of the screen (2026-12-24)."""
    XWIN = [[420, 165, 360, 517, "Clock"]]

    def put(self, at, xwins=XWIN, name="Clock", inner=(0, 0, 360, 517), **more):
        tree = type("Tree", (), {"asked": [], "at": {"/w1": (0, 0, 360, 517), "/in": inner, **{"/" + k: v for k, v in at.items()}}, "inner": "/in"})
        ps = [{**part(k, [0, 0, *v[2:]]), "dest": ":1.5", "path": "/" + k, **more.get(k, {})} for k, v in at.items() if not k.startswith("pane")]
        for p in ps:
            p["window"]["name"] = name
        parts.mark_unlocated(ps, xwins)
        self.assertEqual({p.get("located") for p in ps}, {False})
        parts.place_within(lambda dest, path: Node(tree, path), ps, xwins, float("inf"))
        return {p["name"]: p["box"] if p.get("located") is None else None for p in ps}, [p["name"] for p in ps if p.get("beyond")]

    def test_a_part_is_put_where_its_window_is(self):
        self.assertEqual(self.put({"7": (16, 309, 64, 44), "8": (84, 309, 64, 44)}), ({"7": [436, 474, 64, 44], "8": [504, 474, 64, 44]}, []))
        # with the border it draws around itself
        self.assertEqual(self.put({"7": (16, 309, 64, 44)}, inner=(0, 0, 320, 477))[0], {"7": [456, 494, 64, 44]})

    def test_what_has_scrolled_away_is_not_on_the_screen_and_half_of_one_is_pressed_in_that_half(self):
        pane = {"panes": ((":1.5", "/pane"),)}
        at, beyond = self.put({"pane": (0, 40, 360, 300), "Row 1": (0, 40, 360, 30), "Row 10": (0, 320, 360, 30), "Row 30": (0, 900, 360, 30), "Delete": (0, 470, 90, 30)},
                              **{k: pane for k in ("Row 1", "Row 10", "Row 30")})
        self.assertEqual((at["Row 1"], at["Row 10"], at["Delete"], beyond), ([420, 205, 360, 30], [420, 485, 360, 20], [420, 635, 90, 30], ["Row 30"]))

    def test_an_entry_of_a_menu_is_where_the_menu_is(self):
        menu = {"menu": {"dest": ":1.5", "path": "/pane menu", "at": [529, 189]}}
        self.assertEqual(self.put({"pane menu": (206, 6, 229, 418), "Preferences": (254, 270, 169, 32), "7": (16, 309, 64, 44)}, Preferences=menu)[0],
                         {"Preferences": [577, 453, 169, 32], "7": [436, 474, 64, 44]})

    def test_nothing_is_guessed(self):
        # two windows of one size that are not told apart; one that tells nothing within itself either
        two = [[420, 165, 360, 517, "Clock"], [10, 10, 360, 517, "Clock"]]
        self.assertEqual(self.put({"7": (16, 309, 64, 44)}, xwins=two)[0], {"7": None})
        self.assertEqual(self.put({"7": (16, 309, 64, 44)}, xwins=[two[0], [10, 10, 360, 517, "Other"]])[0], {"7": [436, 474, 64, 44]})
        self.assertEqual(self.put({"7": (0, 0, 64, 44)})[0], {"7": None})

    def test_a_window_that_fills_the_screen_is_where_it_says_and_its_parts_are_not(self):
        ps = [part(n, [0, 0, 62, 44], frame=(0, 0, 800, 600)) for n in "789"]
        self.assertEqual({p.get("located") for p in parts.mark_unlocated(ps, xwins=[[0, 0, 800, 600]])}, {False})


class Caret(unittest.TestCase):
    def setUp(self):
        import server
        self.server = server

    def frames(self, draw_after):
        before = Image.new("RGB", (400, 200), (250, 250, 250))
        ImageDraw.Draw(before).text((20, 20), "0", fill=(0, 0, 0))
        after = before.copy()
        draw_after(ImageDraw.Draw(after))
        return before, after

    def test_a_caret_alone_is_caret_only(self):
        b, a = self.frames(lambda d: d.rectangle((200, 60, 201, 87), fill=(0, 0, 0)))
        got = self.server.changed_boxes(b, a)
        self.assertTrue(got["caret_only"], got)
        self.assertFalse(got["exact_rgb_equal"])

    def test_text_beside_a_caret_is_a_change(self):
        def draw(d):
            d.rectangle((200, 60, 201, 87), fill=(0, 0, 0))
            d.rectangle((40, 60, 70, 87), fill=(0, 0, 0))
        b, a = self.frames(draw)
        self.assertFalse(self.server.changed_boxes(b, a)["caret_only"])

    def test_a_thin_rule_wider_than_tall_is_no_caret(self):
        b, a = self.frames(lambda d: d.rectangle((100, 60, 300, 61), fill=(0, 0, 0)))
        self.assertFalse(self.server.changed_boxes(b, a)["caret_only"])


class CaretVerdict(unittest.TestCase):
    def setUp(self):
        import server
        self.v = server.caret_verdict
        self.caret = {"caret_only": True, "boxes": [[432, 352, 16, 32]]}    # caret centred at y 368

    def test_a_text_field_taking_the_cursor_is_the_effect(self):
        self.assertEqual(self.v(self.caret, "sandbox_click", "entry", [440, 368]), {"caret_only": True})

    def test_a_button_whose_only_change_is_a_caret_was_missed(self):
        self.assertIn("nothing_changed", self.v(self.caret, "sandbox_click", "push button", [440, 368]))

    def test_unknown_target_with_the_caret_on_the_clicks_line_may_be_a_field(self):
        got = self.v(self.caret, "sandbox_click", None, [500, 380])
        self.assertIn("only_a_caret_changed", got)
        self.assertNotIn("nothing_changed", got)

    def test_unknown_target_with_the_caret_far_from_the_click_blinked_by_itself(self):
        self.assertIn("nothing_changed", self.v(self.caret, "sandbox_click", None, [500, 668]))

    def test_keys_and_real_changes_get_no_verdict(self):
        self.assertEqual(self.v(self.caret, "sandbox_key", "push button", None), {})
        self.assertEqual(self.v({"caret_only": False, "boxes": [[0, 0, 99, 99]]}, "sandbox_click", None, [1, 1]), {})


class OriginTolerance(unittest.TestCase):
    def test_a_window_one_pixel_off_its_x_origin_stays_located(self):
        ps = [part(n, [421, 166, 62, 44], frame=(421, 166, 360, 517)) for n in "789"]
        self.assertTrue(all(p.get("located") is None for p in parts.mark_unlocated(ps, xwins=[[420, 165, 360, 517]])))


class ChromeAccessibility(unittest.TestCase):
    def test_a_chromium_browser_is_started_with_its_page_accessible_once(self):
        import server
        f = server.Sandbox._with_accessibility if hasattr(server, "Sandbox") else None
        if f is None:
            f = next(v for v in vars(server).values() if isinstance(v, type) and hasattr(v, "_with_accessibility"))._with_accessibility
        self.assertEqual(f(["google-chrome", "--no-first-run", "u"]), ["google-chrome", "--force-renderer-accessibility", "--no-first-run", "u"])
        self.assertEqual(f(["google-chrome", "--force-renderer-accessibility", "u"]), ["google-chrome", "--force-renderer-accessibility", "u"])
        self.assertEqual(f(["gnome-calculator"]), ["gnome-calculator"])
        # VS Code (Electron): 0 parts without the flag, 73 located with it (2026-12-09); behind `env` too
        self.assertEqual(f(["code", "--no-sandbox", "f.txt"]), ["code", "--force-renderer-accessibility", "--no-sandbox", "f.txt"])
        self.assertEqual(f(["env", "A=1", "code", "f.txt"]), ["env", "A=1", "code", "--force-renderer-accessibility", "f.txt"])
        self.assertEqual(f(["env", "GDK_SCALE=2", "python3", "x.py"]), ["env", "GDK_SCALE=2", "python3", "x.py"])


class Scaled(unittest.TestCase):
    """GTK 3 under GDK_SCALE=2 (measured 2026-12-09): frame 609x488 for an X window 1216x950, parts in screen pixels / 2."""
    def grid(self):
        return [part("Move PNG", [16, 210, 87, 34], frame=(0, 0, 609, 488)), part("Move PDF", [16, 410, 87, 34], frame=(0, 0, 609, 488))]

    def test_a_scaled_window_s_parts_are_moved_to_screen_pixels(self):
        got = parts.place_scaled(self.grid(), xwins=[[1, 20, 1216, 950]])
        self.assertEqual([p["box"] for p in got], [[32, 420, 174, 68], [32, 820, 174, 68]])
        self.assertEqual({p["scale"] for p in got}, {2.0})
        self.assertEqual(got[0]["window"]["box"], [0, 0, 1218, 976])

    def test_a_window_whose_frame_is_its_x_size_is_left_alone(self):
        ps = [part("a", [116, 267, 87, 34], frame=(99, 47, 1002, 705))]
        self.assertEqual(parts.place_scaled(ps, xwins=[[100, 67, 1000, 680], [99, 47, 1002, 705]])[0]["box"], [116, 267, 87, 34])
        self.assertIsNone(parts.scale_of([99, 47, 1002, 705], [[99, 47, 1002, 705]]))

    def test_no_scale_from_an_unrelated_size_or_without_x_geometry(self):
        self.assertIsNone(parts.scale_of([0, 0, 609, 488], [[0, 0, 1000, 680]]))
        self.assertIsNone(parts.scale_of([0, 0, 609, 488], None))
        ps = self.grid()
        self.assertEqual(parts.place_scaled(ps)[1]["box"], [16, 410, 87, 34])

    def test_a_gtk4_window_at_the_corner_with_its_x_size_is_still_judged_unlocated(self):
        # scale 1: the frame has the X size, so no scaling; mark_unlocated keeps its verdict
        ps = [part("7", [0, 0, 62, 44]), part("8", [0, 0, 62, 44])]
        parts.place_scaled(ps, xwins=[[420, 165, 360, 517]])
        self.assertEqual([p.get("located") for p in parts.mark_unlocated(ps, xwins=[[420, 165, 360, 517]])], [False, False])


if __name__ == "__main__":
    unittest.main()
