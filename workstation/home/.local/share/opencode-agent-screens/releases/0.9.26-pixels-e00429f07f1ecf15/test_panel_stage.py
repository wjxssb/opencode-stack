"""Where a window the user opened in OpenCode's side panel lies on the agent screen (2026-11-28, the user: 「画面要居中且能够完整
看见」; it lay in the bottom right corner, half of its page cut off). Real X servers; run it with ./sealed.sh."""
import sys, time, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from testkit import sealed_only  # noqa: E402
from test_cards_host import WithLab  # noqa: E402

PROGRAM = [sys.executable, "-B", str(HERE / "testkit_window.py"), "页面", "2266cc"]


class Placed(WithLab):
    def open(self, size):
        log = self.lab.tmp / f"page-{time.monotonic_ns()}.jsonl"
        answer = self.lab.ask(op="open_app", argv=[*PROGRAM, str(log)], title="页面", size=size)
        self.assertTrue(answer["ok"], answer)
        self.addCleanup(self.lab.ask, op="close", card=answer["card"]["id"], force=True)
        return answer["card"]["id"]

    def stage_area(self):
        """(left, width) of the stage: the screen right of the agent screen's side panel."""
        panel = self.lab.scene()
        left = max((w["x"] + w["w"] for w in panel.get("windows", []) if w.get("title") == "Agent 屏幕 · 侧栏"), default=None) \
            if isinstance(panel, dict) else None
        return left


@sealed_only
class NobodyLooks(Placed):
    def test_a_window_smaller_than_the_stage_keeps_its_tabs_size(self):
        card = self.open([500, 400])
        self.lab.until(lambda: self.lab.card(card)["box"][2:] == [500, 400], 10, "the tab's size")


@sealed_only
class WhileWatched(Placed):
    OPTIONS = {"view_open": True, "accessible": True}

    def test_the_shown_window_has_the_whole_stage_while_someone_looks(self):
        card = self.open([500, 400])
        box = self.lab.until(lambda: (lambda b: b if b and b[2] > 1200 and b[3] > 900 else None)(self.lab.card(card)["box"]), 15,
                             "the whole stage")
        self.assertLess(1920 - (box[0] + box[2]), 12, f"to the screen's right edge: {box}")


    def test_a_pages_list_works_while_it_has_the_whole_stage(self):
        self.lab.pages["/list"] = "<!doctype html><title>list</title><p><select id=s style='font-size:20px' " \
            "onchange=\"document.title='chose '+value\"><option>one<option>two<option>three</select>"
        answer = self.lab.ask(op="open_web", url=self.lab.base + "/list", size=[500, 400])
        self.assertTrue(answer["ok"], answer)
        page = answer["card"]["id"]
        self.addCleanup(self.lab.ask, op="close", card=page, force=True)
        self.lab.until(lambda: (lambda b: b if b and b[2] > 1200 else None)(self.lab.card(page)["box"]), 15, "the whole stage")
        time.sleep(1.0)
        element = self.lab.until(lambda: next((e for e in self.lab.ask(op="elements", card=page).get("elements", [])
                                               if e.get("selector") == "#s"), None), 10, "the list")
        x, y, w, h = element["box"]
        self.assertTrue(self.lab.ask(op="pointer", card=page, x=x + w / 2, y=y + h / 2, action="click")["ok"])
        time.sleep(0.8)
        self.assertTrue(self.lab.ask(op="pointer", card=page, x=x + w / 2, y=y + h + 5 + 2.2 * 24, action="click")["ok"])
        self.lab.until(lambda: (self.lab.card(page).get("title") or "").startswith("chose t"), 10, "chosen with the mouse")


if __name__ == "__main__":
    unittest.main()
