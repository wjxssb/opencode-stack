"""What the watch's screen shows, picture by picture while somebody looks, and what is written on it, with its place; and a hand on it."""
import base64
import re
import shlex
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

import adb
import picture
from adb import AdbError
from link import Problem
from video import Pictures, Told

RECORD = "screenrecord --output-format=h264 --bit-rate 6000000 --time-limit 170 -"
# Each picture of the video as one JPEG, at once: nothing is looked at further before it begins, and one thread each way, where several would hold a picture back
# (measured: one behind with the encoder's own number of threads, none with one). The colours are a JPEG's.
DECODE = ["-hide_banner", "-loglevel", "quiet", "-flags", "low_delay", "-threads", "1", "-probesize", "32", "-analyzeduration", "0", "-f", "h264", "-i", "-",
          "-vf", "scale=out_color_matrix=bt601:out_range=full,format=yuvj420p", "-fps_mode", "passthrough", "-c:v", "mjpeg", "-threads", "1", "-q:v", "3",
          "-flush_packets", "1", "-f", "mjpeg", "-"]
ENDS = b"\0\0\0\1\x09\xf0"  # a picture is over: a decoder that waits for the next one to know it would be one behind
HOME = 0.8   # what the way back to the watch face takes
DRAWN = 8    # a stroke is seen as one when it comes in steps
KEYS = {"home": 3, "back": 4, "wake": 224, "sleep": 223, "apps": 284, "enter": 66, "delete": 67}
# A plain `sh` takes itself for a terminal there and repeats what it is told. `input` alone starts a shell of its own for each touch.
LOOP = ('exec:if cmd -l 2>/dev/null | grep -qx "  input"; then i() { cmd input "$@"; }; else i() { input "$@"; }; fi; '
        'while read -r l; do eval "$l"; done')


# ---- a hand ----------------------------------------------------------------------------------------------------------
class Shell:
    """One shell on the watch that stays open, so that a touch takes the time of a touch and not that of a new connection: where the helper is not there (yet)."""

    def __init__(self, watch):
        self.watch, self.sock = watch, adb.stream(watch.serial, LOOP, 5)

    def do(self, events, guarded):
        commands = []
        for at, (kind, *rest) in enumerate(events):
            if kind == "m" and at + 1 < len(events) and events[at + 1][0] == "m":
                continue  # only where the finger is now: what came before was drawn over already
            commands.append({"d": "i motionevent DOWN {} {}", "m": "i motionevent MOVE {} {}", "u": "i motionevent UP {} {}", "t": "i rotaryencoder scroll --axis SCROLL,{}",
                             "k": "i keyevent {}", "x": "i text {}"}[kind].format(*(shlex.quote(str(v).replace(" ", "%s")) for v in rest)))
        line = "; ".join(commands)
        if guarded:
            line = f'case "$(dumpsys trust | grep -m1 -o deviceLocked=1)" in *1) echo @locked;; *) {line};; esac'
        self.sock.settimeout(8)
        try:
            self.sock.sendall(f"{line}; echo @done\n".encode())
            said = b""
            while not said.endswith(b"@done\n"):
                part = self.sock.recv(4096)
                if not part:
                    raise ConnectionError
                said += part
        except (TimeoutError, OSError):
            self.sock.close()
            raise AdbError("gone", "the watch does not answer") from None
        return "locked" if b"@locked" in said else "ok"


class Hand:
    """The one hand on the watch: the panel gives the user's and the agent's one after the other."""

    def __init__(self, link):
        self.link, self.shell, self.lock = link, None, threading.Lock()
        self.by = None      # what holds the finger that is down now: a stroke is not handed from one to the other
        self.swallow = False

    def do(self, watch, touches, by, lit):
        """touches as the page gives them. "ok", or "locked" when it is not the agent's to touch. The first touch of a dark screen wakes it, as on the wrist."""
        width, height = watch.pixels = watch.pixels or size(watch)
        events = []
        if not lit and any(t["type"] != "move" and t["type"] != "up" for t in touches):
            events.append(("k", KEYS["wake"]))
            self.swallow = touches[0]["type"] == "down" and by == "user"
        for touch in touches:
            kind = touch["type"]
            if kind in ("down", "move", "up"):
                if self.swallow:
                    self.swallow = kind != "up"
                    continue
                at = touch["at"]
                events.append((kind[0], *(max(0, min(n - 1, round(float(v) * n))) for v, n in ((at["x"], width), (at["y"], height)))))
            elif kind == "turn":
                events.append(("t", -max(-20.0, min(20.0, float(touch["by"])))))  # the watch counts the other way round
            elif kind == "key":
                if touch["key"] not in KEYS:
                    raise Problem("key", "手表没有这个键", tell=f"The watch has no key called {touch['key']}: {', '.join(KEYS)}.")
                events.append(("k", KEYS[touch["key"]]))
            elif kind == "text":
                events.append(("x", "".join(c for c in touch["text"] if c.isprintable())))
        if not events:
            return "ok"
        with self.lock:
            down = any(e[0] == "d" for e in events)
            if down or self.by is None:
                self.by = self.link.awake.with_it(watch) or self.with_shell(watch)
            by_it, ends = self.by, events[-1][0] not in ("d", "m")
            try:
                if by_it is self.shell:
                    if any(e[0] == "x" and not e[1].isascii() for e in events):
                        raise Problem("letters", "现在只能打英文、数字和符号", "别的字在手表上输",
                                      "Only English letters, digits and signs can be typed there now: another word is entered on the watch by the user, or by a way of the app's own.")
                    return by_it.do(events, by == "agent")
                lines = [f"x {base64.b64encode(e[1].encode()).decode()}" if e[0] == "x" else " ".join(str(v) for v in e) for e in events]
                if by == "agent":
                    # A field it has just pressed takes a moment to have the cursor.
                    lines = ["g", *(["f"] if events[0][0] == "x" else []), *lines]
                said, _ = by_it.ask(*lines)
                if said.endswith("no field"):
                    raise Problem("no_field", "没有可以写字的地方", "先点一下输入框", "Nothing there takes these words now: a text field has to have the cursor. Press one first.")
                if said not in ("ok", "locked"):
                    raise Problem("not_taken", "手表没有收下这一下", tell=f"The watch did not take it: {said}")
                return said
            except AdbError:
                self.shell, self.by = None, None
                raise
            finally:
                if ends:
                    self.by = None

    def apps_page(self, watch):
        """Its list of apps. Samsung's watches know no key for it (2026-12-23, on a Watch8: the press came and nothing took it): there it lies under the
        watch face and is drawn up from its foot, so it is the way a finger goes that is gone here."""
        if not watch.model.startswith("SM-"):
            return self.do(watch, [{"type": "key", "key": "apps"}], "user", True)
        self.do(watch, [{"type": "key", "key": "home"}], "user", True)
        time.sleep(HOME)
        for step in range(DRAWN + 1):
            kind = "down" if step == 0 else "move"
            self.do(watch, [{"type": kind, "at": {"x": 0.32, "y": 0.92 - 0.5 * step / DRAWN}}], "user", True)
            time.sleep(0.015)
        self.do(watch, [{"type": "up", "at": {"x": 0.32, "y": 0.42}}], "user", True)

    def with_shell(self, watch):
        if not self.shell or self.shell.watch is not watch:
            self.shell = Shell(watch)
        return self.shell


def size(watch):
    """The watch's own pixels, for touching by place."""
    found = re.findall(r"(\d+)x(\d+)", watch.out("wm size", 8))
    return (int(found[-1][0]), int(found[-1][1])) if found else (438, 438)


# ---- what it shows ---------------------------------------------------------------------------------------------------
def measure(jpeg):
    """(width, height) as its header says them."""
    at = 2
    while at + 9 < len(jpeg) and jpeg[at] == 0xFF:
        kind, long = jpeg[at + 1], int.from_bytes(jpeg[at + 2:at + 4], "big")
        if 0xC0 <= kind <= 0xC3:
            return int.from_bytes(jpeg[at + 7:at + 9], "big"), int.from_bytes(jpeg[at + 5:at + 7], "big")
        at += 2 + long
    return 0, 0


def still(watch):
    """(png, width, height) of what it shows now: for one that gives no video."""
    shots = picture.frames(adb.raw(watch.serial, "screencap", timeout=20))
    if not shots:
        raise AdbError("gone", "the watch gave no picture")
    width, height = shots[0][:2]
    return picture.png(picture.rows(shots[0], circle=False), width), width, height


class Film:
    """The video of the watch's screen, a JPEG for each picture of it, given to show(bytes, width, height): the helper's, where every picture says how long
    it is; until that is there, or where it gives none, the system's own recording."""

    def __init__(self, link, show):
        self.link, self.show, self.wanted, self.running = link, show, False, None
        self.sock, self.lock, self.last = None, threading.Lock(), b""
        self.quiet = 0.035  # of the system's recording: silent for so long, a picture is over

    def begin(self):
        with self.lock:
            self.wanted = True
            if not self.running:
                self.running = threading.Thread(target=self.run, daemon=True)
                self.running.start()

    def end(self):
        with self.lock:
            self.wanted = False
            sock = self.sock
        if sock:
            sock.close()

    def run(self):
        coder = None
        try:
            ffmpeg = shutil.which("ffmpeg")
            empty = 0
            while self.wanted:
                watch = self.link.watch
                if not watch:
                    return
                if not ffmpeg or empty >= 3:
                    self.show(*still(watch))
                    time.sleep(0.4)
                    continue
                coder = coder if coder and coder.poll() is None else self.decoder(ffmpeg)
                helper = self.link.awake.with_it(watch)
                if helper and helper.films:
                    if not self.record(watch, coder, helper):
                        helper.films = None
                else:
                    empty = 0 if self.record(watch, coder) else empty + 1
        except AdbError:
            pass  # the link is looked after elsewhere, and this is begun again with it
        finally:
            if coder:
                coder.kill()
                coder.wait()
            with self.lock:
                self.running, again = None, self.wanted and self.link.watch is not None
            if again:
                time.sleep(0.3)
                self.begin()

    def record(self, watch, coder, helper=None):
        """One recording, as long as somebody looks; the system's own ends by itself after three minutes. Whether it is any good."""
        got, began = False, time.monotonic()
        try:
            sock = self.sock = adb.stream(watch.serial, f"localabstract:{helper.films}" if helper else "exec:" + RECORD, 6)
        except AdbError:
            if helper:
                return False  # a watch that is gone is noticed by what is tried next
            raise
        pictures = Told() if helper else Pictures()
        quiet = self.quiet
        try:
            while self.wanted and self.link.watch is watch:
                if helper and not got and time.monotonic() - began > 5:
                    return False
                if not helper and got and getattr(self.link.awake.with_it(watch), "films", None):
                    break
                sock.settimeout(1.0 if helper else quiet)
                try:
                    data = sock.recv(1 << 17)
                    if not data:
                        break
                    ready, quiet = pictures.feed(data), self.quiet
                except TimeoutError:
                    ready, quiet = pictures.rest(), 1.0  # nothing moves: nothing to wake up for
                for _, one in ready:
                    got = True
                    coder.stdin.write(one + ENDS)
                    coder.stdin.flush()
        except ValueError:
            # What was taken for whole had not been: a new recording begins with a whole one, and longer is waited for the next.
            self.quiet = min(0.25, self.quiet * 2)
        except OSError:
            if self.wanted and self.link.watch is not watch:
                raise AdbError("gone", "the watch does not answer") from None
        finally:
            sock.close()
            self.sock = None
        # One that ends by itself at once would only be begun again and again.
        return got and (not helper or not self.wanted or time.monotonic() - began > 3)

    def decoder(self, ffmpeg):
        coder = subprocess.Popen([ffmpeg, *DECODE], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        def read():
            held = bytearray()
            while True:
                part = coder.stdout.read1(1 << 18)
                if not part:
                    return
                held += part
                end = held.rfind(b"\xff\xd9")
                if end < 0:
                    continue
                # Behind, only the newest of them is of use.
                start = held.rfind(b"\xff\xd8\xff", 0, end)
                one = bytes(held[start:end + 2])
                del held[:end + 2]
                if start >= 0 and self.wanted and one != self.last:
                    self.last = one
                    self.show(one, *measure(one))
        threading.Thread(target=read, daemon=True).start()
        return coder


# ---- what is written on it -------------------------------------------------------------------------------------------
PRESSES, CHECKS, CHECKED, FOCUSED, SECRET, WRITES = 1 | 2, 4, 8, 16, 32, 64     # as the helper says them


class Node:
    """A part of the screen, with the parts it is made of."""

    def __init__(self, box, does, text="", called=""):
        self.box, self.does, self.text, self.called, self.under = box, does, text.strip(), called.strip(), []

    def words(self):
        return self.text or self.called

    def all(self):
        for node in self.under:
            yield node
            yield from node.all()


def told(helper, width, height):
    """What the helper reads there: in a fraction of a second, once it has come to rest."""
    said, rows = helper.ask(f"s {width} {height}", timeout=9, end="w")
    if said != "ok":
        return None
    whole = Node((0, 0, width, height), 0)
    way = [whole]
    for row in rows:
        depth, x0, y0, x1, y1, does, _, text, called = row.split(" ")
        text, called = ("" if w == "-" else base64.b64decode(w).decode(errors="replace") for w in (text, called))
        node = Node((int(x0), int(y0), int(x1), int(y1)), int(does), text, called)
        del way[int(depth) + 1:]
        way[-1].under.append(node)
        way.append(node)
    return whole


def dumped(watch, width, height):
    """The same from the watch's own command, which takes some seconds; nothing where the screen never comes to rest."""
    file = "/data/local/tmp/opencode-watch.xml"
    for _ in range(2):
        said = watch.out(f"rm -f {file}; uiautomator dump {file} >/dev/null 2>&1; cat {file} 2>/dev/null; rm -f {file}", 25)
        if "<hierarchy" in said:
            break
    else:
        return None

    def node(of):
        box = [int(x) for x in re.findall(r"-?\d+", of.get("bounds") or "")]
        is_true = {name for name, value in of.items() if value == "true"}
        does = sum(flag for name, flag in (("clickable", 1), ("long-clickable", 2), ("checkable", CHECKS), ("checked", CHECKED), ("focused", FOCUSED), ("password", SECRET)) if name in is_true)
        writes = WRITES if (of.get("class") or "").endswith("EditText") else 0
        made = Node(tuple(box) if len(box) == 4 else (0, 0, width, height), does | writes, of.get("text") or "", of.get("content-desc") or of.get("hint") or "")
        made.under = [node(child) for child in of]
        return made
    return node(ET.fromstring(said[said.index("<hierarchy"):said.rindex(">") + 1]))


def written(watch, helper=None):
    """What can be read and pressed, with its place in parts of the screen."""
    width, height = watch.pixels = watch.pixels or size(watch)
    whole = helper and told(helper, width, height) or dumped(watch, width, height)
    if not whole:
        return None
    found = []

    def walk(node, pressed):
        presses, writes, secret = node.does & PRESSES, node.does & WRITES, node.does & SECRET
        # A row is pressed as a whole, and called by what is written in it; a field by what it is for.
        words = node.called or node.text if writes else node.words() or presses and " · ".join(w for w in (x.words() for x in node.all()) if w)
        x0, y0, x1, y1 = max(0, node.box[0]), max(0, node.box[1]), min(width, node.box[2]), min(height, node.box[3])
        if x1 > x0 and y1 > y0 and (words or presses or writes) and not (pressed and not presses and not writes):
            one = {"selector": f"e{len(found)}", "role": "textbox" if writes else "switch" if node.does & CHECKS else "button" if presses else "text",
                   "box": {"x": x0 / width, "y": y0 / height, "width": (x1 - x0) / width, "height": (y1 - y0) / height}}
            if words and not secret:
                one["name"] = words[:200]
            if writes:
                one["editable"] = True
                if node.text and not secret and node.text != one.get("name"):
                    one["text"] = node.text[:1000]
                if node.does & FOCUSED:
                    one["focused"] = True
            if secret:
                one["secret"] = True
            if node.does & CHECKS:
                one["state"] = "on" if node.does & CHECKED else "off"
            found.append(one)
        for child in node.under:
            walk(child, pressed or presses)
    walk(whole, False)
    return found
