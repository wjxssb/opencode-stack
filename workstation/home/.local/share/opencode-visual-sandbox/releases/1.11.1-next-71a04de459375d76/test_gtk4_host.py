"""On a real GTK 4 application (gnome-calculator): it tells where its parts are in its window only, and X where that is, so a
key is pressed by its name and an entry of its menu by the words of its label; a click that misses is answered as nothing
changed even while the display's caret blinks."""
import json, time, unittest
import test_steps_host as H


class Gtk4Host(unittest.TestCase):
    setUp = H.StepsHost.setUp
    tearDown = H.StepsHost.tearDown

    def command(self):
        return ["gnome-calculator"]

    def shot(self):
        for _ in range(20):
            note = json.loads(self.m.t_screenshot({"sandbox_id": self.box.id})[0]["text"])
            items = (getattr(self.box, "parts", None) or {}).get("items") or []
            if any(p["name"].strip() == "7" for p in items):
                return note, items
            time.sleep(1)
        self.fail("no calculator parts")

    def parts(self):
        return self.m.read_parts(self.box, "aim")["items"]

    def test_keys_and_entries_are_pressed_by_name_and_a_miss_is_no_change(self):
        note, items = self.shot()
        self.assertNotIn("parts_unlocated", json.dumps(note, ensure_ascii=False))
        self.assertEqual([p["role"] for p in items if p["name"] == "7"], ["push button"], "a key and the label on it are one thing")
        # 2026-12-24: each had to be aimed at by a picture, one call for each
        done = json.loads(self.m.run_tool("sandbox_act", {"sandbox_id": self.box.id, "steps": [{"do": "click", "name": k, "role": "button"} for k in "789"]}, self.box)[0]["text"])
        self.assertTrue(done["all_done"], done)
        self.assertIn("789", [p["name"] for p in self.parts() if p["role"] == "text"])
        for turn in range(2):
            self.m.run_tool("sandbox_key", {"sandbox_id": self.box.id, "keys": "F10"}, self.box)
            time.sleep(1)
            entries = [p for p in self.parts() if p["role"] == "radio menu item"]
            self.assertTrue(len(entries) > 1 and all(p["name"] for p in entries), entries)
            if turn == 0:
                self.assertNotIn("checked", entries[1]["states"])
                self.m.run_tool("sandbox_click", {"sandbox_id": self.box.id, "name": entries[1]["name"]}, self.box)
                time.sleep(1)
        self.assertIn("checked", entries[1]["states"])
        self.m.run_tool("sandbox_key", {"sandbox_id": self.box.id, "keys": "Escape"}, self.box)
        time.sleep(2)                                   # (its button's light goes out)
        # With xcompmgr, GTK4 keeps header focus ring until pointer blurs it; settle focus on an empty-margin click first, then assert miss is nothing_changed.
        # a click on the window's own bottom margin (no control there) is answered as nothing changed, caret or not
        import os, re, subprocess
        tree = subprocess.run(["xwininfo", "-root", "-tree"], env={**os.environ, "DISPLAY": f":{self.box.display}"},
                              capture_output=True, text=True).stdout
        title = "计算器" if "计算器" in tree else "Calculator"   # the window title follows the locale
        line = next((l for l in tree.splitlines() if '"gnome-calculator"' in l and title in l), tree)
        wm = re.search(r'(0x[0-9a-f]+)\b', line)
        m = re.search(r'"gnome-calculator"\)\s+(\d+)x(\d+)\+-?\d+\+-?\d+\s+\+(-?\d+)\+(-?\d+)', line) or \
            re.search(r'(\d+)x(\d+)\+-?\d+\+-?\d+\s+\+(-?\d+)\+(-?\d+)', tree.split(title, 1)[-1])
        # GTK4 with a compositor (xcompmgr) adds transparent CSD shadow outside the client box; inset past bottom extent.
        ext = subprocess.run(["xprop", "-id", wm.group(1), "_GTK_FRAME_EXTENTS"] if wm else ["xprop", "-name", title, "_GTK_FRAME_EXTENTS"],
                             env={**os.environ, "DISPLAY": f":{self.box.display}"},
                             capture_output=True, text=True).stdout
        em = re.search(r'=\s*\d+,\s*\d+,\s*\d+,\s*(\d+)', ext)
        bottom_ext = int(em.group(1)) if em else 0
        w, h, wx, wy = (int(v) for v in m.groups())
        note, _ = self.shot()
        self.m.run_tool("sandbox_click", {"sandbox_id": self.box.id, "view_id": note["image"]["view_id"],
                                          "x": wx + w // 2, "y": wy + h - bottom_ext - 3,
                                          "intent": "focus display", "expect": "nothing"}, self.box)
        note, _ = self.shot()
        res = self.m.run_tool("sandbox_click", {"sandbox_id": self.box.id, "view_id": note["image"]["view_id"],
                                                "x": wx + w // 2, "y": wy + h - bottom_ext - 3,
                                                "intent": "type 7", "expect": "the display shows 7"}, self.box)
        step = json.loads(res[0]["text"])["step"]
        print("miss:", json.dumps({k: step.get(k) for k in ("nothing_changed", "caret_only", "changed")}, ensure_ascii=False))
        self.assertIn("nothing_changed", step)

    def test_a_menu_is_drawn_together_with_what_lies_under_it(self):
        """2026-12-24: without a compositor each menu stood in a black frame that hid the program around it, from the agent and in the
        user's side panel."""
        from Xlib import X, display
        from PIL import Image
        self.shot()

        def black():
            d = display.Display(f":{self.box.display}")
            g = d.screen().root.get_geometry()
            raw = d.screen().root.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF).data
            d.close()
            image = Image.frombytes("RGB", (g.width, g.height), raw, "raw", "BGRX")
            return sum(n for n, colour in image.getcolors(1 << 24) if colour == (0, 0, 0)) / (g.width * g.height)
        before = black()
        self.assertGreater(before, 0.1)                 # behind its window the private screen stays black
        self.m.run_tool("sandbox_key", {"sandbox_id": self.box.id, "keys": "F10", "intent": "open the menu", "expect": "its entries"}, self.box)
        time.sleep(1)
        self.assertLess(black(), before + 0.01)


if __name__ == "__main__":
    unittest.main()
