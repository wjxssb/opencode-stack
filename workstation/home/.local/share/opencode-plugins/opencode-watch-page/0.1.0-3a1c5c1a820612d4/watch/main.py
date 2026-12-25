"""The watch, for its page in the side panel: one process that looks after it, and speaks with whoever started it.

In: a line of JSON for each request, {"id", "do", …}. Out: frames of one byte for the kind, four for the length, and what is in it: 1 is JSON, the answer to a
request ({"id", "ok"} or {"id", "problem"}) or how it is with the watch now ({"now"}); 2 is a picture of its screen, its width and height in two bytes each before it.
It ends when its input does."""
import json
import os
import struct
import sys
import threading
import time

import adb
from adb import AdbError
from apps import Apps
from link import NEW, WAIT, WHERE, Link, Problem, identify, knock, met, pair, remember, remembered
from screen import Film, Hand, written

DARK = {"on": False, "lit": False, "locked": False, "battery": None, "charging": False, "emulator": False}
GONE = Problem("gone", "手表断开了", "正在重新连", "The watch dropped off in the middle of it. It is looked for again: what was asked may or may not have been done, so look first.")
THEIRS = Problem("locked", "手表锁着", "解开以后 Agent 才能继续",
                 "The watch is locked: only the user opens it, on the watch or in its page in the side panel. Nothing was touched. Ask them, or go on with something else.")


class Service:
    def __init__(self, give):
        self.give = give
        self.link = Link()
        self.link.awake.told, self.link.awake.missed = self.there, self.lost
        self.hand, self.apps, self.film = Hand(self.link), Apps(self.link), Film(self.link, self.picture)
        self.looked = self.filmed = False
        self.looking, self.stir, self.telling = None, threading.Event(), threading.RLock()
        self.now, self.asked, self.met = {}, 0.0, {}
        self.away()

    # ---- how it is with it ---------------------------------------------------------------------------------------------
    def say(self, **changes):
        with self.telling:
            now = {**self.now, **changes}
            if now != self.now:
                self.now = now
                self.give(1, json.dumps({"now": now}, ensure_ascii=False).encode())
                if not now["lit"]:
                    self.film.last = b""  # whoever looks has put its picture away with this: the next one is given, be it the same again

    def away(self, says=None, detail="", code="", busy=False):
        """No watch is there. Without words: how it stands when nothing is under way."""
        known = remembered()
        if says is None:
            says, detail = ("没有连接", "") if met(known) else ("还没有连过手表", f"打开它的无线调试：{WHERE}")
        name = "模拟的手表" if (self.link.pinned or "").startswith("emulator") else known.get("name") or ""
        self.say(**DARK, name=name, known=met(known), says=says, detail=detail, code=code, busy=busy, others=self.link.others)

    def there(self, watch, now):
        if watch is not self.link.watch:
            return
        self.asked = time.monotonic()
        self.say(on=True, name=watch.name, emulator=watch.emulator, known=True, code="", busy=False, others=[], **now,
                 says="" if now["lit"] else "屏幕睡着了", detail="")
        if self.filmed and now["lit"]:
            self.film.begin()

    def fresh(self, watch, age=1.5):
        """As it is on the watch itself, not as it was."""
        helper = self.link.awake.with_it(watch)
        if helper:
            if not age or not helper.now:
                helper.ask(end="n")
            self.there(watch, helper.now)
        elif time.monotonic() - self.asked > age or not self.now["on"]:
            self.there(watch, watch.now())
        return self.now

    # ---- the link --------------------------------------------------------------------------------------------------------
    def connect(self, wait=WAIT, device=None):
        """The watch, looked for when it is not there."""
        if device is not None:
            device = None if device in ("", "watch") else device
            if device != self.link.pinned:
                self.link.choose(device)
        if remembered().get("left"):
            remember(left=False)
        if not self.link.watch:
            self.away("正在找手表", self.link.hint(), busy=True)
        try:
            watch = self.link.ready(lambda says, detail="": self.away(says, detail, busy=True), wait)
            self.fresh(watch, 0)
        except Problem as e:
            self.away(e.says, e.detail, e.code) if e.code != "left" else self.away()
            raise
        except AdbError:
            self.lost(self.link.watch)
            raise GONE from None
        self.stir.set()
        return watch

    def lost(self, watch):
        if watch is None or self.link.watch is watch:
            self.link.watch = None
            self.away("断开了", "正在重新连" if self.looked else "", busy=self.looked)
            self.stir.set()

    def leave(self):
        remember(left=True)
        self.link.stop.set()
        self.link.awake.let_go()
        self.film.end()
        self.link.choose(None)
        self.away()

    def on_watch(self, work, again=True):
        """work(watch); when it drops off in the middle it is found again, and where doing it twice is harmless it is done again."""
        watch = self.connect(WAIT if met(remembered()) else NEW)
        try:
            return work(watch)
        except AdbError as e:
            if e.kind != "gone":
                raise Problem("refused", "手表没有答应", tell=f"The watch refused it: {e}") from None
            self.link.watch = None
        watch = self.connect(30)
        if not again:
            raise GONE
        try:
            return work(watch)
        except AdbError as e:
            raise Problem("gone", "手表又断开了", "点亮它的屏幕再试", f"The watch dropped off again: {e}") from None

    def follow(self, on):
        self.looked = on
        self.stir.set()
        if on and not (self.looking and self.looking.is_alive()):
            self.looking = threading.Thread(target=self.look, daemon=True)
            self.looking.start()

    def look(self):
        """While somebody looks at its page: how it is with it, and nobody has to press anything to have it back."""
        searched = False
        while self.looked:
            self.stir.clear()
            watch, known = self.link.watch, remembered()
            if not watch:
                # Looked for once, when it is one that was met before; from then on it is only taken when it shows itself.
                first = not searched and not known.get("left") and met(known)
                if first or self.around(known) and not known.get("left"):
                    try:
                        self.connect(WAIT if first else 12)
                    except Problem:
                        pass
                    searched = True
                else:
                    self.stir.wait(4)
                continue
            if self.link.awake.with_it(watch):
                searched = False
                self.stir.wait(1)  # it tells by itself
                continue
            asleep = not self.now["lit"] and time.monotonic() > self.link.awake.until
            if asleep and knock(watch.serial, 0.5) != "open":  # nobody uses it: it may sleep on
                self.stir.wait(15)
                continue
            try:
                self.there(watch, watch.now())
                searched = False
            except AdbError:
                self.lost(watch)
                continue
            self.stir.wait(1 if self.now["lit"] else 3)

    def around(self, known):
        """Whether the one that is wanted is there, or listens again at its address. A look at what adb has wakes nobody; the emulated ones among it are offered."""
        try:
            here = [serial for serial, state, _, _ in adb.devices() if state == "device"]
        except AdbError:
            here = []
        met = {}
        for serial in here:
            try:
                met[serial] = self.met.get(serial) or identify(serial, 3)
            except AdbError:
                pass
        self.met = met
        watches = [w for w in met.values() if w.watch]
        self.link.others = [{"serial": w.serial, "model": w.model} for w in watches if w.emulator]
        if not self.link.watch:
            self.say(others=self.link.others)
        return any(self.link.meant(w) for w in watches) or bool(known.get("address")) and knock(known["address"], 0.5) == "open"

    # ---- its screen -------------------------------------------------------------------------------------------------------
    def picture(self, data, width, height):
        self.give(2, struct.pack(">HH", width, height) + data)

    def show(self, on):
        self.filmed = on
        if on and self.link.watch:
            self.film.begin()
        elif not on:
            self.film.end()

    def light(self, watch):
        """Its screen on, as a tap would do it."""
        if self.fresh(watch, 0.2)["lit"]:
            return
        self.link.awake.hold(watch)
        self.hand.do(watch, [{"type": "key", "key": "wake"}], "user", True)
        for _ in range(20):
            time.sleep(0.12)
            if self.fresh(watch, 0)["lit"]:
                break
        time.sleep(0.35)  # it comes up in a movement of its own

    def touch(self, touches, by):
        watch = self.link.watch
        if not watch and by == "user":
            raise GONE
        watch = watch or self.connect()
        self.link.awake.hold(watch)
        try:
            if by == "agent" and touches[0]["type"] not in ("move", "up"):
                self.light(watch)
            if self.hand.do(watch, touches, by, self.now["lit"]) == "locked":
                self.fresh(watch, 0)
                raise THEIRS
        except AdbError:
            self.lost(watch)
            raise GONE from None
        return {}

    def open_to(self, watch):
        """For whoever is to see what comes of it."""
        self.light(watch)
        if self.fresh(watch, 0)["locked"]:
            raise THEIRS
        helper = self.link.awake.with_it(watch)
        if helper:
            helper.send("e")  # what is written there is asked for next

    def written(self):
        def read(watch):
            self.open_to(watch)
            return written(watch, self.link.awake.with_it(watch))
        found = self.on_watch(read)
        return {} if found is None else {"elements": found}

    # ---- what is asked of it ------------------------------------------------------------------------------------------------
    def do(self, asked):
        what = asked["do"]
        if what == "follow":
            return self.follow(asked["on"])
        if what == "film":
            return self.show(asked["on"])
        if what == "touch":
            return self.touch(asked["touches"], asked["by"])
        if what == "written":
            return self.written()
        if what == "connect":
            self.connect(min(180, max(2, float(asked.get("wait") or WAIT))), asked.get("device"))
            return self.now
        if what == "leave":
            return self.leave()
        if what == "stop_looking":
            return self.link.stop.set()
        if what == "wake":
            return self.on_watch(self.light)
        if what == "apps_page":
            def page(watch):
                self.open_to(watch)
                self.hand.apps_page(watch)
            return self.on_watch(page)
        if what == "pair":
            pair(asked["code"], asked.get("address") or "")
            self.connect(40)
            return self.now
        if what == "apps":
            found = self.on_watch(lambda w: self.apps.listed(w, True))
            return {"apps": [{k: a[k] for k in ("package", "name", "system")} for a in found]}
        if what == "open":
            def opened(watch):
                self.open_to(watch)
                return self.apps.open(watch, asked.get("app"), asked.get("extras"))
            return self.told(*self.on_watch(opened))
        if what == "stop":
            return self.told(self.on_watch(lambda w: self.apps.stop(w, asked.get("app"))), "")
        if what == "install":
            return self.install(asked["path"], asked.get("open", True))
        if what == "logs":
            given = {k: asked[k] for k in ("app", "minutes", "level", "find", "lines") if asked.get(k) is not None}
            return self.told(*self.on_watch(lambda w: self.apps.logs(w, **given)))
        if what == "crash":
            return self.told(*self.on_watch(lambda w: self.apps.crash(w, asked.get("app"))))
        raise Problem("unknown", "不认识这个请求", tell=f"unknown request {what}")

    @staticmethod
    def told(app, text):
        return {"told": text, **({"app": {k: app[k] for k in ("package", "name")}} if app else {})}

    def install(self, path, then):
        def put(watch):
            return self.apps.install(watch, path, lambda says: self.say(says=says))
        try:
            package, text = self.on_watch(put, again=False)
        finally:
            self.say(says="" if self.now["lit"] else self.now["says"])
        if not (then and package):
            return {"told": f"Installed {text}.", "app": {"package": package or "", "name": ""}}
        try:
            app, more = self.on_watch(lambda w: (self.open_to(w), self.apps.open(w, package))[1])
        except Problem as e:
            return {"told": f"Installed {text}. It was not opened: {e}", "app": {"package": package, "name": ""}}
        return {"told": f"Installed {text}, and opened it. {more}".strip(), "app": {"package": package, "name": app["name"]}, "opened": True}


def main():
    writing, out = threading.Lock(), sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing else is to come between the frames

    def give(kind, data):
        with writing:
            out.write(struct.pack(">BI", kind, len(data)) + data)
            out.flush()

    service = Service(give)

    def run(asked):
        try:
            said = {"ok": service.do(asked) or {}}
        except Problem as e:
            said = {"problem": {"code": e.code, "says": e.says, "detail": e.detail, "tell": str(e)}}
        except AdbError as e:
            said = {"problem": {"code": e.kind, "says": GONE.says if e.kind == "gone" else "没有做成", "detail": "", "tell": str(e)}}
        except Exception as e:  # noqa: BLE001  (a defect of this service is said as one)
            said = {"problem": {"code": "failed", "says": "没有做成", "detail": "", "tell": f"{type(e).__name__}: {e}"}}
        give(1, json.dumps({"id": asked.get("id"), **said}, ensure_ascii=False).encode())

    for line in sys.stdin.buffer:
        try:
            asked = json.loads(line)
        except ValueError:
            continue
        # What is done to its screen comes in the order it was done; whatever takes longer is beside it.
        if asked.get("do") in ("follow", "film", "stop_looking", "leave"):
            run(asked)
        else:
            threading.Thread(target=run, args=(asked,), daemon=True).start()
    adb.stop_own()
    os._exit(0)


if __name__ == "__main__":
    main()
