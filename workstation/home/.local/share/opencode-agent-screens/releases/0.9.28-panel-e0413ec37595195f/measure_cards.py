#!/usr/bin/env python3
"""What single windows cost: how long a press takes until the changed picture is with the client, and the processor time
of two live pictures of 1200x1000 at ten a second. On throwaway screens, like the tests:

  ./sealed.sh <folder for the results> python3 -B measure_cards.py [--seconds N]

It prints one JSON object per measurement and keeps them in $OUT/measure_cards.json."""
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from testkit import Lab, process_of  # noqa: E402

PRESSED = """<!doctype html><title>press</title><body style='margin:0;height:100vh;background:#224466'
onmousedown="document.body.style.background=(document.body.style.background=='rgb(34, 68, 102)'?'#664422':'#224466')">"""
BUSY = """<!doctype html><title>%s</title><body style='margin:0;font:15px/1.5 sans-serif'><div id=t style='padding:16px'></div>
<script>let h='';for(let i=0;i<400;i++)h+='<p>'+i+' Words of a page that scrolls, as a log or an article does: '+(i*7919%%997)+' 中文也有</p>';
t.innerHTML=h;let y=0;(function go(){y=(y+3)%%6000;scrollTo(0,y);requestAnimationFrame(go)})()</script>"""
TICKS = os.sysconf("SC_CLK_TCK")


def used(pid):
    """Seconds of processor time a process has used."""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / TICKS


class Watcher(threading.Thread):
    """One live picture, as the panel keeps it: it asks for the next when the last is shown, at most so many a second."""

    def __init__(self, lab, card, size, rate):
        super().__init__(daemon=True)
        self.client, self.card, self.size, self.rate = lab.client(), card, size, rate
        self.frames, self.bytes, self.got, self.ending = 0, 0, threading.Condition(), False
        self.last, self.stamp = None, None

    def run(self):
        while not self.ending:
            began = time.perf_counter()
            request = {"op": "card", "card": self.card, "max": self.size, "wait": 1.0}
            if self.stamp is not None:
                request["since"] = self.stamp
            answer, data = self.client.ask(**request)
            if not answer.get("ok"):
                return
            self.stamp = answer["stamp"]
            if answer["changed"]:
                with self.got:
                    self.frames += 1
                    self.bytes += len(data)
                    self.last = (time.perf_counter(), answer["stamp"])
                    self.got.notify_all()
            if self.rate:
                time.sleep(max(0.0, 1 / self.rate - (time.perf_counter() - began)))


def press_to_picture(lab, card, name, times=30, before=None):
    """From sending a click to having the changed picture whole (JPEG at the window's own size)."""
    watcher = Watcher(lab, card, [4096, 4096], 0)
    watcher.start()
    with watcher.got:
        watcher.got.wait_for(lambda: watcher.last, 10)
    size = lab.card(card)["size"]
    shown, answered = [], []
    for n in range(times):
        if before is not None:
            before()
        time.sleep(0.35)
        with watcher.got:
            seen = watcher.frames
            began = time.perf_counter()
            answer = lab.ask(op="pointer", card=card, action="click", x=size[0] / 2, y=size[1] / 2)
            answered.append((time.perf_counter() - began) * 1000)
            assert answer["ok"], answer
            assert watcher.got.wait_for(lambda: watcher.frames > seen, 5), f"{name}: no picture"
            shown.append((watcher.last[0] - began) * 1000)
    watcher.ending = True
    return {"what": f"press to changed picture: {name}", "size": size, "times": times,
            "picture_ms": {"median": round(statistics.median(shown), 1), "p90": round(sorted(shown)[int(times * .9)], 1)},
            "answer_ms": {"median": round(statistics.median(answered), 1), "p90": round(sorted(answered)[int(times * .9)], 1)}}


def two_streams(lab, cards, name, seconds, rate=10):
    watchers = [Watcher(lab, card, [1200, 1000], rate) for card in cards]
    for w in watchers:
        w.start()
    time.sleep(3)
    server = process_of("Xvfb", "1920x1080x24")
    feed = process_of("screen_feed.py")
    start = time.perf_counter(), used(feed), used(server), [(w.frames, w.bytes) for w in watchers]
    time.sleep(seconds)
    span = time.perf_counter() - start[0]
    out = {"what": f"two live pictures: {name}", "sizes": [lab.card(c)["size"] for c in cards], "asked_per_second": rate,
           "seconds": round(span, 1),
           "pictures_per_second": [round((w.frames - f) / span, 2) for w, (f, _) in zip(watchers, start[3])],
           "kilobytes_per_picture": [round((w.bytes - b) / max(1, w.frames - f) / 1000, 1) for w, (f, b) in zip(watchers, start[3])],
           "feed_percent_of_a_core": round((used(feed) - start[1]) / span * 100, 1),
           "x_server_percent_of_a_core": round((used(server) - start[2]) / span * 100, 1)}
    for w in watchers:
        w.ending = True
    time.sleep(1.5)
    return out


def main():
    seconds = int(sys.argv[sys.argv.index("--seconds") + 1]) if "--seconds" in sys.argv else 20
    results = []

    def tell(result):
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    lab = Lab()
    try:
        feed, server = process_of("screen_feed.py"), process_of("Xvfb", "1920x1080x24")
        time.sleep(3)
        start = time.perf_counter(), used(feed)
        time.sleep(8)
        tell({"what": "nobody looks", "feed_percent_of_a_core": round((used(feed) - start[1]) / (time.perf_counter() - start[0]) * 100, 1)})
        lab.window("one", "cc2222", "900x700")
        lab.window("two", "2222cc", "900x700")
        one, two = lab.titled("one")["id"], lab.titled("two")["id"]
        lab.ask(op="stage", card=one)
        tell(press_to_picture(lab, one, "a window on the stage"))
        tell(press_to_picture(lab, one, "a window under the curtain, put on the stage first",
                              before=lambda: lab.ask(op="stage", card=two)))
        lab.logs["inside"] = lab.tmp / "inside.log"
        nested = lab.ask(op="open_app", argv=[sys.executable, "-B", str(HERE / "testkit_window.py"), "inside", "228822",
                                              str(lab.logs["inside"])], title="inside", size=[900, 700], again=True)
        assert nested["ok"], nested
        tell(press_to_picture(lab, nested["card"]["id"], "a program on its own screen"))
        lab.pages["/press"] = PRESSED
        page = lab.ask(op="open_web", url=lab.base + "/press", size=[900, 700])
        assert page["ok"], page
        time.sleep(2)
        tell(press_to_picture(lab, page["card"]["id"], "a page in Chrome (drawn without a graphics card)"))
        for path, title in (("/a", "a"), ("/b", "b")):
            lab.pages[path] = BUSY % title
        pages = [lab.ask(op="open_web", url=lab.base + path, size=[1200, 1000])["card"]["id"] for path in ("/a", "/b")]
        time.sleep(3)
        tell(two_streams(lab, pages, "two pages scrolling all the time", seconds))
        tell(two_streams(lab, [one, two], "two windows that stand still", seconds))
        for path in pages:
            lab.ask(op="close", card=path)
    finally:
        (Path(os.environ.get("OUT") or lab.tmp) / "measure_cards.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
        lab.close()


if __name__ == "__main__":
    main()
