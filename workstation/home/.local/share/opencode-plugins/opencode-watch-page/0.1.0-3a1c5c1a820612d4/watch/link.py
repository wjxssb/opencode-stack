"""Finds the person's watch by itself, keeps it reachable while it is being used, and takes it back when the link drops.

Why a watch "drops off" while its wireless debugging is on (measured on a Galaxy Watch8, 2026-12-13, from its own log): with the screen dark its processor
suspends for one to twenty seconds at a time; Wi-Fi stays joined, but nothing answers. So the search keeps knocking until the watch is awake for a moment, and
from then on a wake lock is held on it for as long as it is being used (helper/Helper.java: the screen may go dark, no setting changes, nothing is installed,
the lock ends with the link)."""
import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import adb
from adb import AdbError

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("OPENCODE_WATCH_STATE") or Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "opencode-watch-page") / "watch.json"
PORTS = range(*(int(n) for n in (os.environ.get("OPENCODE_WATCH_PORTS") or "30000-50000").split("-")))  # where wireless debugging listens
WAIT = 90            # how long the watch is looked for: it answers within a minute when it sleeps, at once when its screen is lit
NEW = 12             # and one that was never here: it announces itself within seconds, or nobody has turned it on yet
IDLE = 10 * 60       # the watch may sleep again this long after it was used last
BEAT, SILENT = 3, 6  # so often the helper is asked how it is there, and so long it may say nothing: a watch out of reach closes nothing
WHERE = "设置 → 开发者选项 → 无线调试"
# What the maker calls it: the watch itself only knows its number.
NAMES = {"SM-L32": "Galaxy Watch8", "SM-L33": "Galaxy Watch8", "SM-L50": "Galaxy Watch8 Classic", "SM-L30": "Galaxy Watch7", "SM-L31": "Galaxy Watch7",
         "SM-L70": "Galaxy Watch Ultra", "SM-R93": "Galaxy Watch6", "SM-R94": "Galaxy Watch6", "SM-R95": "Galaxy Watch6 Classic", "SM-R96": "Galaxy Watch6 Classic",
         "SM-R90": "Galaxy Watch5", "SM-R91": "Galaxy Watch5", "SM-R92": "Galaxy Watch5 Pro", "SM-R861": "Galaxy Watch FE", "SM-R86": "Galaxy Watch4",
         "SM-R87": "Galaxy Watch4", "SM-R88": "Galaxy Watch4 Classic", "SM-R89": "Galaxy Watch4 Classic"}


class Problem(Exception):
    """What is wrong and the one thing to do about it: for the person in two short lines, for the agent in a sentence."""

    def __init__(self, code, says, detail="", tell=""):
        super().__init__(tell or "。".join(x for x in (says, detail) if x))
        self.code, self.says, self.detail = code, says, detail


# ---- what is remembered between runs: the watch, where it was, the app worked on ------------------------------------
def remembered():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def remember(**what):
    now = {**remembered(), **what}
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        part = STATE.with_suffix(".part")
        part.write_text(json.dumps(now, ensure_ascii=False, indent=1))
        part.replace(STATE)
    except OSError:
        pass


def met(known):
    """Whether there is one to wait for."""
    return bool(known.get("chosen") or known.get("id") or known.get("address"))


# ---- the watch -------------------------------------------------------------------------------------------------------
PROBE = ("echo model=$(getprop ro.product.model); echo id=$(getprop ro.serialno); echo kind=$(getprop ro.build.characteristics); "
         "echo qemu=$(getprop ro.boot.qemu)$(getprop ro.kernel.qemu); echo hw=$(getprop ro.hardware); echo android=$(getprop ro.build.version.release); "
         "echo abi=$(getprop ro.product.cpu.abilist)")
LOCKED = "dumpsys trust | grep -o -m1 'deviceLocked=[01]'"
NOW = f"dumpsys battery | grep -E '^ *(level|AC powered|USB powered|Wireless powered|Dock powered):'; dumpsys power | grep -m1 mWakefulness=; {LOCKED}"


class Watch:
    def __init__(self, serial, said):
        self.serial = serial
        self.model = said.get("model") or "?"
        self.id = said.get("id") or serial
        self.android = said.get("android") or "?"
        self.abi = said.get("abi") or ""
        self.emulator = "1" in said.get("qemu", "") or said.get("hw") in ("ranchu", "goldfish") or self.model.startswith("sdk_")
        self.watch = "watch" in said.get("kind", "")
        self.pixels = None
        long = sorted((k for k in NAMES if self.model.startswith(k)), key=len)
        self.name = "模拟的手表" if self.emulator else NAMES[long[-1]] if long else self.model

    def shell(self, command, timeout=15):
        return adb.shell(self.serial, command, timeout)

    def out(self, command, timeout=15):
        return self.shell(command, timeout)[1]

    def now(self):
        said = self.out(NOW, 10)
        level = re.search(r"level:\s*(\d+)", said)
        return {"battery": int(level.group(1)) if level else None, "charging": "powered: true" in said, "lit": "mWakefulness=Awake" in said,
                "locked": "deviceLocked=1" in said}


def identify(serial, timeout=5):
    _, said, _ = adb.shell(serial, PROBE, timeout)
    return Watch(serial, dict(line.split("=", 1) for line in said.splitlines() if "=" in line))


def knock(address, timeout=1.5):
    """open: something listens there. refused: the watch is awake and nothing listens. silent: asleep, or not on this network."""
    ip, port = address.rsplit(":", 1)
    try:
        socket.create_connection((ip, int(port)), timeout=timeout).close()
        return "open"
    except ConnectionRefusedError:
        return "refused"
    except (OSError, ValueError):
        return "silent"


def advertised(kind="_adb-tls-connect"):
    """Addresses devices on this network announce: as the adb server hears it, and as this computer does, which hears a watch the former often misses."""
    found = []
    try:
        found = [f[2] for f in (line.split("\t") for line in adb.host("mdns:services", 4).splitlines()) if len(f) >= 3 and kind in f[1]]
    except AdbError:
        pass
    if not found and shutil.which("avahi-browse"):
        try:
            said = subprocess.run(["avahi-browse", "-rtp", f"{kind}._tcp"], capture_output=True, text=True, timeout=4).stdout
            rows = (line.split(";") for line in said.splitlines() if line.startswith("="))
            found = [f"{f[7]}:{f[8]}" for f in rows if len(f) > 8 and f[2] == "IPv4"]
        except (OSError, subprocess.SubprocessError):
            pass
    return list(dict.fromkeys(found))


def open_ports(ip):
    """Wireless debugging picks a new port each time it is turned on: which ones listen now on the watch's own address. Only that address is asked."""
    async def ask(port, few):
        async with few:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 0.8)
            except (OSError, asyncio.TimeoutError):
                return None
            writer.close()
            return port

    async def all_of_them():
        few = asyncio.Semaphore(400)
        return await asyncio.gather(*(ask(port, few) for port in PORTS))

    return [port for port in asyncio.run(all_of_them()) if port]


class Link:
    """The one watch that is worked on."""

    def __init__(self):
        self.watch = None
        self.heard = 0.0
        # The one that is meant: its serial, or "emulator" for any; without it the person's own watch, never an emulator.
        self.pinned = remembered().get("chosen")
        self.others = []        # what else answers: [{"serial", "model"}], emulators of a watch only
        self.lock = threading.RLock()
        self.stop = threading.Event()  # nobody wants it any more: the search ends
        self.awake = Awake(self)

    def meant(self, watch):
        if not self.pinned:
            return not watch.emulator
        return watch.emulator if self.pinned == "emulator" else self.pinned in (watch.serial, watch.id)

    def choose(self, device):
        self.pinned, self.watch = device, None
        remember(chosen=device)

    def hint(self):
        """What the person can do while it is looked for."""
        if self.pinned:
            return "它一开就连上"
        return "抬起手腕，点亮它的屏幕" if remembered().get("address") else f"打开它的无线调试：{WHERE}"

    def ready(self, progress=None, wait=WAIT, fresh=False):
        with self.lock:
            if self.watch and not fresh and time.monotonic() - self.heard < 15:
                return self.watch
            if self.watch and not fresh:
                try:
                    identify(self.watch.serial, 4)
                    return self.hold(self.watch)
                except AdbError:
                    pass
            self.watch = None
            return self.hold(self.find(progress or (lambda *said: None), wait))

    def hold(self, watch):
        self.watch, self.heard = watch, time.monotonic()
        if not watch.emulator:
            seen = {"id": watch.id, "name": watch.name, "seen": int(time.time())}
            if ":" in watch.serial:
                seen["address"] = watch.serial
            if any(remembered().get(k) != v for k, v in seen.items() if k != "seen"):
                remember(**seen)
        self.awake.hold(watch)
        return watch

    def find(self, progress, wait):
        """Looks at every place the watch can be, again and again until it answers or the time is over."""
        self.stop.clear()
        end = time.monotonic() + wait
        refused, unauthorized, scanned, dropped = 0, False, False, set()
        said = None

        def tell(*text):
            nonlocal said
            if (text, self.others) != said:
                said = text, self.others
                progress(*text)

        while True:
            if self.stop.is_set():
                raise Problem("left", "没有连接", "", "The search was ended by the user.")
            try:
                here = adb.devices()
                if not here and not adb.reachable():
                    raise AdbError("server", "none")
            except AdbError as e:
                if e.kind == "server" and adb.start_server():
                    continue
                raise Problem("adb", "电脑上的 adb 没有起来", "装好 Android 平台工具再试", f"No adb server runs on this computer and none could be started ({e}).") from None
            fits, others = [], []
            for serial, state, _, _ in here:
                if state == "unauthorized":
                    unauthorized = True
                    tell("手表在等你允许", "在手表上点“允许”")
                if state != "device":
                    if state == "offline" and ":" in serial:
                        self.drop(serial)
                    continue
                try:
                    w = identify(serial)
                except AdbError:  # listed, and asleep or gone: adb keeps such an entry for minutes
                    if ":" in serial and serial not in dropped:
                        dropped.add(serial)
                        self.drop(serial)
                    continue
                if w.watch and w.emulator:
                    others.append({"serial": serial, "model": w.model})
                if w.watch and self.meant(w):
                    fits.append(w)
            self.others = others
            known = remembered()
            fits.sort(key=lambda w: w.id != known.get("id"))
            if fits:
                return fits[0]
            if not (self.pinned and self.pinned.startswith("emulator")):
                spots = [known["address"]] if known.get("address") else []
                spots += [a for a in advertised() if a not in spots]
                for at, spot in enumerate(spots):
                    answer = knock(spot)
                    if answer == "open":
                        tell("找到了", "正在连")
                        try:
                            adb.host(f"connect:{spot}", 8)
                        except AdbError:
                            pass
                    elif answer == "refused" and at == 0:
                        refused += 1
                if any(knock(s, 0.5) == "open" for s in spots[:1]):
                    continue
                if refused >= 2 and not scanned and known.get("address"):
                    scanned = True
                    tell("它换了端口", "正在找新的")
                    ip = known["address"].rsplit(":", 1)[0]
                    for port in open_ports(ip):
                        try:
                            adb.host(f"connect:{ip}:{port}", 8)
                        except AdbError:
                            pass
                    continue
            if time.monotonic() >= end:
                break
            if not unauthorized:
                tell("正在找手表", self.hint())
            self.stop.wait(0.6)
        problem = self.why(refused, unauthorized, known, self.pinned)
        if self.others and not self.pinned:
            problem.args = (f'{problem} An emulated watch runs on this computer: connect with {{"device": "emulator"}} takes that one instead.',)
        raise problem

    @staticmethod
    def drop(serial):
        try:
            adb.host(f"disconnect:{serial}", 4)
        except AdbError:
            pass

    @staticmethod
    def why(refused, unauthorized, known, pinned=None):
        name = known.get("name") or "手表"
        if pinned == "emulator":
            return Problem("nowhere", "没有开着的模拟手表", "", "No emulated watch runs on this computer.")
        if pinned:
            return Problem("nowhere", "没有找到那一台", pinned, f"{pinned} is not among the devices adb knows.")
        if unauthorized:
            return Problem("unauthorized", "手表在等你允许", "在手表上点“允许”，再找一次", "The watch is there and waits for the user to allow this computer: they tap Allow on it.")
        if refused:
            return Problem("debugging", "无线调试关着", f"打开它：{WHERE}", f"{name} is awake, but its wireless debugging is off. Only the user can turn it on, on the watch: Settings → Developer options → Wireless debugging.")
        if known.get("address"):
            return Problem("asleep", f"{name} 没有回应", "点亮它的屏幕，再找一次", f"{name} does not answer. It sleeps, or is not on this Wi-Fi: the user lights its screen, then try again.")
        return Problem("nowhere", "没有找到手表", f"打开它的无线调试：{WHERE}", "No watch was ever connected here and none announces itself on this network. The user turns on Settings → Developer options → Wireless debugging on it; the first time with this computer they also pair it (the page's own button, only they can).")


class Helper:
    """What runs on the watch while it is used (helper/Helper.java): it holds a wake lock, says how it is with the watch as soon as that changes, gives
    touches to the system by itself, and reads what is written on the screen. Where it does not start, the watch's own commands do the same, slower."""

    def __init__(self, watch, told):
        self.watch, self.told, self.sock = watch, told, None
        self.ready, self.now, self.lost = threading.Event(), None, False
        self.answers, self.count, self.writing = {}, 0, threading.Lock()
        self.films = f"opencode-watch-{secrets.token_hex(8)}"  # where it gives its screen as video, as long as that works

    def run(self, wanted):
        """Until nobody wants it any more, or the link drops. Whether it fell silent."""
        dex = (HERE / "helper.dex").read_bytes()
        name = f"/data/local/tmp/opencode-watch-{hashlib.sha256(dex).hexdigest()[:12]}.dex"
        if self.watch.out(f"stat -c %s {name} 2>/dev/null", 6).strip() != str(len(dex)):
            adb.raw(self.watch.serial, f"head -c {len(dex)} > {name}", dex, 8)
        sock = self.sock = adb.stream(self.watch.serial, f"exec:CLASSPATH={name} app_process / Helper {self.films} 2>/dev/null", 8)
        beat = heard = time.monotonic()
        held = b""
        try:
            while wanted():
                sock.settimeout(1)
                try:
                    part = sock.recv(65536)
                    if not part:
                        return False
                    heard = time.monotonic()
                    held += part
                    *lines, held = held.split(b"\n")
                    for line in lines:
                        self.hear(line.decode(errors="replace").strip())
                except TimeoutError:
                    # A watch that just woke takes its time to start it.
                    if time.monotonic() - heard > (SILENT if self.ready.is_set() else 25):
                        return self.ready.is_set()
                if self.ready.is_set() and time.monotonic() - beat > BEAT:
                    beat = time.monotonic()
                    self.send("n -")
            return False
        finally:
            self.lost = True
            self.ready.clear()
            sock.close()
            for waiting in list(self.answers.values()):
                waiting[0].set()

    def send(self, *lines):
        try:
            with self.writing:
                self.sock.sendall(("\n".join(lines) + "\n").encode())
        except OSError:
            raise AdbError("gone", "the watch does not answer") from None

    def hear(self, line):
        kind, _, rest = line.partition(" ")
        if kind == "ready":
            self.ready.set()
        elif kind == "now":
            lit, locked, full, charging = (int(x) for x in rest.split())
            self.now = {"lit": bool(lit), "locked": bool(locked), "battery": full if 0 <= full <= 100 else None, "charging": bool(charging)}
            self.told(self.watch, self.now)
        elif kind in ("a", "w"):
            for waiting in list(self.answers.values()):
                if waiting[3] == kind:
                    waiting[2].append(rest)
        elif kind == "=":
            number, _, said = rest.partition(" ")
            if number in self.answers:
                self.answers[number][1] = said
                self.answers[number][0].set()

    def ask(self, *lines, timeout=6, end="="):
        """What it answers once all of it is done, and the lines of that kind it told before."""
        with self.writing:
            self.count += 1
            number = str(self.count)
            waiting = self.answers[number] = [threading.Event(), None, [], end]
            try:
                self.sock.sendall(("\n".join([*lines, f"{end} {number}"]) + "\n").encode())
            except OSError:
                self.answers.pop(number, None)
                raise AdbError("gone", "the watch does not answer") from None
        waiting[0].wait(timeout)
        self.answers.pop(number, None)
        if waiting[1] is None:
            raise AdbError("gone", "the watch does not answer")
        return waiting[1], waiting[2]


class Awake(threading.Thread):
    """Keeps the helper there while the watch is being used, and takes the watch back when the link drops meanwhile."""

    def __init__(self, link):
        super().__init__(daemon=True)
        self.link, self.until, self.begun, self.helper = link, 0.0, False, None
        self.told = lambda watch, now: None     # how it is there
        self.missed = lambda watch: None        # it says nothing any more
        self.wake = threading.Event()

    def hold(self, watch):
        self.until = time.monotonic() + IDLE
        if not self.begun:
            self.begun = True
            self.start()
        self.wake.set()

    def let_go(self):
        self.until = 0.0

    def with_it(self, watch):
        """The helper, when it is there for this watch now."""
        helper = self.helper
        return helper if helper and helper.watch is watch and helper.ready.is_set() else None

    def run(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            tries = 0
            while time.monotonic() < self.until:
                watch = self.link.watch
                if watch and tries < 3 and (HERE / "helper.dex").exists():
                    began, self.helper = time.monotonic(), Helper(watch, self.told)
                    try:
                        if self.helper.run(lambda: time.monotonic() < self.until and self.link.watch is watch):
                            self.missed(watch)
                    except (AdbError, OSError):
                        pass
                    # One that cannot run there is not begun again and again.
                    tries = 0 if time.monotonic() - began > 30 else tries + 1
                    self.helper = None
                if time.monotonic() < self.until:
                    time.sleep(1)
                    if watch and watch is self.link.watch:
                        self.again(watch)
                    elif not watch:
                        tries = 0

    def again(self, watch):
        """The link dropped while in use: the same address is tried quietly, so that whoever comes next finds the watch there."""
        if ":" not in watch.serial:
            return
        while time.monotonic() < self.until and self.link.watch is watch:
            try:
                identify(watch.serial, 4)
                return
            except AdbError:
                pass
            if knock(watch.serial) == "open":
                try:
                    Link.drop(watch.serial)
                    adb.host(f"connect:{watch.serial}", 8)
                    identify(watch.serial, 4)
                    return
                except AdbError:
                    pass
            time.sleep(1)


def pair(code, spot=""):
    """The first time with this computer. The code lets a computer into the watch for good: it comes from the person, and is kept nowhere."""
    if not re.fullmatch(r"\d{6}", code):
        raise Problem("code", "配对码是 6 位数字", "在手表的“配对新设备”里看")
    if spot and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}:\d{1,5}", spot):
        raise Problem("address", "地址不是这样写的", "像 192.168.1.20:37123，照手表上的抄")
    for _ in range(12):
        if spot:
            break
        spot = next(iter(advertised("_adb-tls-pairing")), "")
        time.sleep(0 if spot else 1)
    if not spot:
        raise Problem("unheard", "没有听到手表", "让“配对新设备”那一页开着")
    if not adb.reachable() and not adb.start_server():
        raise Problem("adb", "电脑上的 adb 没有起来", "装好 Android 平台工具再试")
    said = adb.host(f"pair:{code}:{spot}", 20)
    if "uccessfully" not in said:
        raise Problem("code", "配对没有成功", "在手表上重新打开“配对新设备”，用新的数字")
    remember(address=spot.rsplit(":", 1)[0] + ":5555")  # its address; the port is found by asking the watch
