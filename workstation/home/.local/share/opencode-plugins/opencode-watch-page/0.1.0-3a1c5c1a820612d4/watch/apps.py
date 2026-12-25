"""The apps on the watch: what is there, by the names the user reads; opened, stopped, installed; what they wrote into the log, and why they went away."""
import base64
import re
import shlex
import time
from pathlib import Path

import adb
import apk
from link import Problem, remember, remembered

PACKAGE = re.compile(r"^[A-Za-z][\w]*(\.[\w]+)+$")
# Why it was not installed: for the user, and for the agent.
INSTALL = {
    "UPDATE_INCOMPATIBLE": ("手表上那份是别的签名", "The one on the watch is signed with another key. It can only be replaced by uninstalling it, and its data goes with it: nothing was removed, the user decides (adb uninstall {app})."),
    "NO_MATCHING_ABIS": ("它不是给这块手表的", "It has no code for this watch's processor ({abi})."),
    "VERSION_DOWNGRADE": ("手表上的更新", "The watch has {there} already, which is newer, and an older one is not put over it."),
    "INSUFFICIENT_STORAGE": ("手表存满了", "There is no room left on the watch."),
    "OLDER_SDK": ("它要更新的系统", "It wants a newer Android than the watch's {android}."),
}
REASONS = {2: "ended by a signal", 3: "taken away for want of memory", 4: "crashed", 5: "crashed (native code)", 6: "did not respond", 7: "did not start", 9: "ended for using too much"}


def failed(code, out, err):
    return (err.strip() or out.strip() or f"exit code {code}")[:600]


class Apps:
    def __init__(self, link):
        self.link, self.known = link, None      # (watch, when, [{"package", "name", "system"}])

    def listed(self, watch, fresh=False):
        """[{"package", "name", "system", "part"}]: what can be opened, by the names under the icons where the helper tells them. A package can have several."""
        if self.known and self.known[0] is watch and not fresh and time.monotonic() - self.known[1] < 600:
            return self.known[2]
        helper = self.link.awake.helper
        if helper and helper.watch is watch and helper.ready.wait(6):
            said, rows = helper.ask(timeout=20, end="a")
            if said == "ok" and rows:
                found = [{"package": package, "part": f"{package}/{part}", "system": system == "1", "name": base64.b64decode(name).decode(errors="replace").strip()}
                         for package, part, system, name in (row.split(" ") for row in rows)]
                self.known = (watch, time.monotonic(), found)
                return found
        own = set(re.findall(r"(?m)^package:(\S+)", watch.out("pm list packages -3", 12)))
        parts = re.findall(r"(?m)^\s*([A-Za-z][\w.]*)/([\w.$]+)\s*$", watch.out("cmd package query-activities --brief -a android.intent.action.MAIN -c android.intent.category.LAUNCHER", 15))
        found = [{"package": package, "part": f"{package}/{part}" if part else "", "system": package not in own, "name": ""} for package, part in parts or [(p, "") for p in own]]
        self.known = (watch, time.monotonic(), found)
        return found

    def meant(self, watch, app):
        """The one that is meant by its name, or by its package."""
        want = app.strip().casefold()
        for fresh in (False, True):
            apps = self.listed(watch, fresh)
            # Of a package that has several the first is the one it is opened by.
            of = [a for i, a in enumerate(apps) if a["package"] not in [b["package"] for b in apps[:i]]]
            for some, fits in ((apps, lambda a: want == a["name"].casefold()), (of, lambda a: want == a["package"].casefold()),
                               (apps, lambda a: want in a["name"].casefold()), (of, lambda a: want in a["package"].casefold())):
                hits = [a for a in some if fits(a)]
                if len(hits) == 1:
                    return hits[0]
                if hits:
                    raise Problem("several", f"叫“{app}”的不止一个", tell=f"“{app}” fits several apps: {'; '.join(self.called(a) for a in hits[:8])}. Say which by its package.")
        if PACKAGE.match(app) and f"package:{app}" in watch.out(f"pm list packages {shlex.quote(app)}", 10).split():
            return {"package": app, "part": "", "name": "", "system": False}
        raise Problem("no_app", f"手表上没有“{app}”", tell=f"There is no app “{app}” on the watch. On it: {'; '.join(self.called(a) for a in apps[:60])}")

    @staticmethod
    def called(app):
        return f"{app['name']} ({app['package']})" if app["name"] else app["package"]

    def one(self, watch, app):
        """The app a question is about: the one named, else the one worked on before."""
        app = app or remembered().get("app")
        if not app:
            raise Problem("which_app", "没有说是哪个应用", tell="Say which app: {\"app\": its name or package}. " + "; ".join(self.called(a) for a in self.listed(watch) if not a["system"])[:1500])
        found = self.meant(watch, app)
        remember(app=found["package"])
        return found

    def open(self, watch, app, extras=None):
        found = self.one(watch, app)
        target = found["part"]
        if not target:
            said = watch.out(f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {shlex.quote(found['package'])}", 10)
            target = next((x.strip() for x in reversed(said.splitlines()) if "/" in x), "")
        if not target:
            raise Problem("no_page", "它没有可以打开的画面", tell=f"{self.called(found)} has nothing to open.")
        more = " ".join(f"--es {shlex.quote(str(k))} {shlex.quote(str(v))}" for k, v in (extras or {}).items())
        code, out, err = watch.shell(f"am start -W -n {shlex.quote(target)} -a android.intent.action.MAIN -c android.intent.category.LAUNCHER {more}", 25)
        if code or "Error" in out + err:
            raise Problem("not_opened", "没有打开", tell=f"{self.called(found)} was not opened: {failed(code, out, err)}")
        time.sleep(0.5)
        if not watch.out(f"pidof {shlex.quote(found['package'])}", 8).strip():
            return found, "It ended at once: `crash` says why."
        took = re.search(r"TotalTime: (\d+)", out)
        return found, f"Its first picture came after {took.group(1)} ms." if took and extras is not None else ""

    def stop(self, watch, app):
        found = self.one(watch, app)
        if found["system"]:
            raise Problem("system", "它是系统自带的，不关", tell=f"{self.called(found)} is a part of the watch's system and is left alone.")
        watch.shell(f"am force-stop {shlex.quote(found['package'])}", 10)
        return found

    def install(self, watch, path, progress):
        """(package or None, what is said of it)."""
        file = self.pick(path, watch.abi)
        it = apk.identity(file)
        if it["package"]:
            remember(app=it["package"])  # refused or not, it is the one being worked on
        data, began, last = file.read_bytes(), time.monotonic(), [0.0]

        def sent(done, total):
            if done == total:
                progress("手表正在安装")
            elif time.monotonic() - last[0] > 0.4:
                last[0] = time.monotonic()
                progress(f"正在传到手表 {done * 100 // total} %")
        said = adb.raw(watch.serial, f"cmd package install -r -S {len(data)}", data, 240, sent).decode(errors="replace").strip()
        if "Success" not in said:
            why = next((text for key, text in INSTALL.items() if key in said), ("没有装上", ""))
            there = re.findall(r"versionName=(\S+)", watch.out(f"dumpsys package {shlex.quote(it['package'])}", 12)) if it["package"] else []
            tell = why[1].format(app=it["package"] or "<package>", abi=watch.abi, android=watch.android, there=there[0] if there else "a version")
            raise Problem("not_installed", why[0], tell=f"{file.name} was not installed. {tell} The watch said: {said[:400]}")
        self.known = None
        what = f"{it['package']} {it['version']}" if it["package"] else file.name
        return it["package"], f"{what}, {len(data) / 1e6:.1f} MB in {time.monotonic() - began:.0f} s ({file.name})"

    @staticmethod
    def pick(path, abi):
        file = Path(path).expanduser()
        if file.is_dir():
            found = sorted(file.rglob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
            # Of those the watch can run, the kind it prefers, the newest of that kind.
            fit = [p for a in abi.split(",") if a for p in found if a in p.name] or [p for p in found if not re.search(r"arm64|x86|armeabi", p.name)]
            if not fit:
                raise Problem("no_apk", "没有手表能装的安装包", tell=f"{file} holds no package this watch can run ({abi})." + (f" Found: {', '.join(p.name for p in found[:6])}" if found else ""))
            file = fit[0]
        if not file.is_file():
            raise Problem("no_apk", "没有找到安装包", tell=f"There is no {file}.")
        with open(file, "rb") as f:
            if f.read(2) != b"PK":
                raise Problem("no_apk", "它不是安装包", tell=f"{file.name} is not a package.")
        return file

    def logs(self, watch, app=None, minutes=10, level="debug", find=None, lines=200):
        every = app == "*"
        found = None if every else self.one(watch, app)
        uid = None if every else re.search(rf"(?m)^package:{re.escape(found['package'])} uid:(\d+)", watch.out(f"pm list packages -U {shlex.quote(found['package'])}", 10))
        letter = {"error": "E", "warn": "W", "info": "I", "debug": "D"}.get(str(level), "V")
        minutes, most = max(0.1, min(720, float(minutes))), max(1, min(1000, int(lines)))
        since = watch.out(f"date -d @$(( $(date +%s) - {int(minutes * 60)} )) '+%m-%d %H:%M:%S.000'", 8).strip()
        who = f"--uid={uid.group(1)} " if uid else ""
        only = f" | grep -iE -- {shlex.quote(str(find))}" if find else ""
        code, out, err = watch.shell(f"logcat -d -v time {who}-T {shlex.quote(since)} '*:{letter}'{only} | tail -n {most * 4}", 30)
        kept, last, times = [], None, 0
        for line in out.splitlines():
            if not line.strip() or line.startswith("---------"):
                continue
            same = re.sub(r"^\S+ \S+ ", "", line)
            if same == last:
                times += 1
                continue
            if times:
                kept.append(f"    (the line above {times} more times)")
            last, times = same, 0
            kept.append(line[:600])
        if times:
            kept.append(f"    (the line above {times} more times)")
        about = f"{self.called(found) if found else 'the whole watch'}, the last {minutes:g} minutes, {level} and above" + (f", with “{find}”" if find else "")
        if not kept:
            return found, f"{about}: nothing" + ("" if code in (0, 1) else f" ({failed(code, '', err)})") + ". `minutes` looks further back, {\"app\": \"*\"} at the whole watch."
        cut = f", the last {most} of them" if len(kept) > most else ""
        return found, f"{about}, {len(kept)} lines{cut}:\n" + "\n".join(kept[-most:])[-16000:]

    def crash(self, watch, app=None):
        found = self.one(watch, app)
        name = shlex.quote(found["package"])
        parts = []
        rows = re.findall(r"timestamp=(\S+ \S+?)(?:\.\d+)? pid=(\d+).*?reason=(\d+) \(([^\n]*?)\) subreason", watch.out(f"dumpsys activity exit-info {name}", 12), re.S)[:16]
        told = [f"{at} {REASONS[int(n)]} ({why}, pid {pid})" for at, pid, n, why in rows if int(n) in REASONS][:8]
        if told:
            parts.append("How it ended, as the system wrote it down:\n" + "\n".join(told))
        uid = re.search(rf"(?m)^package:{re.escape(found['package'])} uid:(\d+)", watch.out(f"pm list packages -U {name}", 10))
        log = watch.out(f"logcat -d -b crash -v time --uid={uid.group(1)} -t 120", 15) if uid else ""
        shown, stamp = [], None
        for line in log.splitlines():  # the time once for each crash, not before every line of it
            if not line.strip() or line.startswith("---------"):
                continue
            m = re.match(r"(\S+ \S+?)\.\d+ \w/(\S+?)\s*\(\s*(\d+)\): ?(.*)", line)
            if m and (m.group(1)[:-3], m.group(3)) != stamp:
                stamp = (m.group(1)[:-3], m.group(3))
                shown.append(f"{m.group(1)} (pid {m.group(3)})")
            if m is None or m.group(4).strip():
                shown.append("  " + m.group(4).replace("\t", "  ") if m else line)
        if shown:
            parts.append("Its last crashes:\n" + "\n".join(shown)[-6000:])
        files = watch.out(f"cd /sdcard/Android/data/{found['package']}/files/crash 2>/dev/null && for f in $(ls -t *.txt 2>/dev/null | head -3); do [ -s $f ] || continue; "
                          "echo \"== $f $(stat -c '%y' $f | cut -c1-16)\"; head -c 4000 $f; echo; done", 12).strip() if PACKAGE.match(found["package"]) else ""
        if files:
            parts.append("What it wrote down itself:\n" + files)
        alive = "It runs now." if watch.out(f"pidof {name}", 8).strip() else "It does not run now."
        return found, f"{self.called(found)}. {alive}" + ("\n\n" + "\n\n".join(parts) if parts else " There is no record of a crash.")
