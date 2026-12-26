#!/usr/bin/env python3
"""What the user opens in OpenCode's side panel and closes again: a page of the agent's Chrome, a program of this
computer (2026-11-24, the user: 「也能打开浏览器和输入或者打开电脑上的任意软件 … 侧栏能多开，用户能自己关闭和随意开启新的」).
Both are cards like every window of the agent screen, held by the user from the start. Closing a tab closes what the
user opened and nothing an agent opened.

  a page     a new window of the Chrome the agents use, with its profile (who is signed in there is signed in here). It
             is started the way the browser agent starts it: its own launcher (spawn_chrome of the release OpenCode is
             set to use), which keeps its checks (the private sound, one owner of the profile) and also starts Chrome
             when none runs. The window is recognised by the startup id it was asked for with, not by guessing which
             of the new windows it is. It has no lease: no agent's tool knows it until the user hands it over.
  a program  on a screen of its own (card_host.py: Xephyr, as large as the panel shows it, its own window manager and
             message bus), with the user's own settings and data. A program that keeps one copy per profile (Chrome and
             other Chromium browsers, Electron apps, Firefox, LibreOffice) gets a profile of the card's own, kept between
             opens: a second copy beside the user's (or the agent's Chrome) would otherwise hand its window to the running
             one, onto the user's desktop, and one the user starts later would land in the card (2026-11-28, the user:
             「两者分开开互不影响…agent 干 agent 的，用户自己干自己的」).
"""
import configparser
import gettext
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import user_scopes  # noqa: E402
import nested  # noqa: E402
import stage  # noqa: E402
import blender_card  # noqa: E402
import card_end  # noqa: E402
import device_card  # noqa: E402
from agent_screens import atoms_of, fill, open_display, read_windows, run  # noqa: E402
from cards import (PANEL, STARTUP, Refused, alive, make_card_dir, new_id, root_dir, tag_window, viewer,  # noqa: E402
                   update_card)
from control_bar import control_record, read_json, write_json  # noqa: E402
from desktop_tray import SNI, TRAY_NODES, TRAY_TIME, TrayItem, bus_at, tray_item  # noqa: E402,F401 - (they were here)

PAGE_WAIT = 25.0                 # a page's window may take this long to come (a Chrome that has to start first)
PROGRAM_WAIT = 20.0              # ...and a program's
CLOSE_WAIT = 2.5                 # a window that is still there after this asks something before it closes
AGAIN = 60.0                     # closed once more this soon, a program that does not react is ended
SMALLEST, LARGEST = (320, 240), (4096, 4096)
RESIZE_WAIT = 1.2
SCHEMES = ("http", "https", "file")
ZOOMS = (25, 33, 50, 67, 75, 80, 90, 100, 110, 125, 150, 175, 200, 250, 300, 400, 500)
COMMON_DIRS = {"/usr/bin", "/bin", "/usr/local/bin", "/usr/games", "/usr/sbin", "/sbin", "/usr/libexec",
               "/usr/lib", "/usr/local/sbin", "/snap/bin"}
MEMORY = "8G"
CATALOGUES = ("/usr/share/locale-langpack", "/usr/share/locale")          # what programs say in the user's language


def clean_url(value, schemes=SCHEMES):
    """An address to open: http, https or file; what has no scheme is https."""
    text = str(value or "").strip()
    if not text or len(text) > 8192 or any(ord(c) < 32 for c in text):
        raise Refused("BAD_URL", "这个网址打不开")
    if text == "about:blank":
        return text
    if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", text) or re.match(r"[\w.-]+:\d+(/|$)", text):
        local = re.match(r"(localhost|127\.|\[::1\])", text)
        text = ("http://" if local else "https://") + text
    try:
        parts = urlsplit(text)
    except ValueError:
        raise Refused("BAD_URL", "这个网址打不开") from None
    if parts.scheme.lower() not in schemes or (parts.scheme != "file" and not parts.hostname):
        raise Refused("BAD_URL", "只能打开 http、https 和本机文件的网址", scheme=parts.scheme)
    return text


def read_jsonc(path):
    """A JSON file with comments and trailing commas."""
    text = Path(path).read_text()
    out, at = [], 0
    for m in re.finditer(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', text, re.S):
        out.append(text[at:m.start()])
        out.append(m.group(0) if m.group(0)[0] == '"' else " ")
        at = m.end()
    out.append(text[at:])
    joined = "".join(out)
    return json.loads(re.sub(r'("(?:\\.|[^"\\])*")|,(\s*[}\]])', lambda m: m.group(1) or m.group(2), joined))


def browser_settings():
    """How the agents' Chrome is started: {"server": the browser agent's program, "environment": its settings}, as
    OpenCode starts it now; a file named by OPENCODE_AGENT_WEB may say so instead, or name a plain command."""
    path = os.environ.get("OPENCODE_AGENT_WEB")
    try:
        if path:
            value = json.loads(Path(path).read_text())
        else:
            config = Path(os.environ.get("OPENCODE_CONFIG_DIR") or Path.home() / ".config/opencode")
            entry = next(e for name in ("opencode.jsonc", "opencode.json") if (config / name).is_file()
                         for e in [web_entry(read_jsonc(config / name))] if e)
            value = {"server": next(a for a in entry["command"] if str(a).endswith("/server.py")),
                     "environment": {k: v for k, v in (entry.get("environment") or {}).items() if isinstance(v, str)}}
    except (OSError, ValueError, StopIteration, KeyError, TypeError):
        raise Refused("NO_BROWSER", "这台机器上没有配置 Agent 用的浏览器") from None
    if not isinstance(value, dict) or not (value.get("server") or value.get("command")):
        raise Refused("NO_BROWSER", "这台机器上没有配置 Agent 用的浏览器")
    return value


def web_entry(config):
    """The browser agent among a configuration's MCP servers: the one that runs its server.py and names a Chrome."""
    servers = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
    servers = servers.get("servers") if isinstance(servers.get("servers"), dict) else servers
    for name in ("web", *servers):
        entry = servers.get(name)
        if isinstance(entry, dict) and "opencode-browser-agent" in json.dumps(entry.get("command") or []) and \
                "BROWSER_AGENT_PROFILE_DIR" in (entry.get("environment") or {}):
            return entry
    return None


# ---- programs ----------------------------------------------------------------------------------------------------
def name_read(entry):
    """What the user reads for a program: its name in their language. Ubuntu keeps those of its own programs in language packs
    and not in the entry: org.gnome.clocks.desktop says "Clocks" of what the user calls 时钟 (2026-12-24: 27 of the 52 programs
    of this computer could not be opened by the name its menu shows)."""
    name = entry.get("Name") or ""
    lang = (os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or "").split(".")[0]
    said = entry.get(f"Name[{lang}]") or entry.get(f"Name[{lang.split('_')[0]}]")
    domain = entry.get("X-Ubuntu-Gettext-Domain") or entry.get("X-GNOME-Gettext-Domain") or ""
    if said or not lang or not re.fullmatch(r"[\w.+-]+", domain):
        return said or name
    for base in CATALOGUES:
        try:
            with open(gettext.find(domain, base, [lang]) or os.devnull, "rb") as catalogue:
                said = gettext.GNUTranslations(catalogue).gettext(name)
        except (OSError, ValueError, struct.error):
            continue
        if said != name:
            return said
    return name


def entry_called(wanted, folders):
    """The one entry of a program that is called `wanted`: the last part of its id, the command it runs, or its name in any
    language, as the user reads it too. An agent knows a program by its command ("quadrapassel"); its entry is
    org.gnome.Quadrapassel.desktop (2026-12-22: the panel said there is no such program, of one that was installed)."""
    same = wanted.casefold().removesuffix(".desktop")
    ranks, seen = ({}, {}, {}, {}), set()
    for folder in folders:
        for path in sorted(folder.glob("*.desktop")):
            if path.name in seen:
                continue                      # a folder before this one has its own entry of that id
            seen.add(path.name)
            cfg = configparser.ConfigParser(interpolation=None, strict=False)
            cfg.optionxform = str
            try:
                cfg.read(path)
                entry = cfg["Desktop Entry"]
                words = program_of(command_of(entry.get("Exec", "")) or [""])
            except (configparser.Error, KeyError, UnicodeDecodeError, OSError, Refused):
                continue
            if entry.get("Type") != "Application" or entry.get("Hidden", "false").lower() == "true":
                continue
            runs = os.path.basename(words[0]).casefold() == same
            names = {v.casefold() for k, v in entry.items() if k == "Name" or k.startswith("Name[")} | {name_read(entry).casefold()}
            for rank, fits in zip(ranks, (path.stem.casefold().rpartition(".")[2] == same, runs and len(words) == 1, same in names, runs)):
                if fits:
                    rank[path.name] = path, entry.get("NoDisplay", "false").lower() != "true"
    found = next((rank for rank in ranks if rank), {})
    shown = {name: at for name, at in found.items() if at[1]} or found       # what the desktop's own menu leaves out comes last
    if len(shown) == 1:
        return next(iter(shown.values()))[0]
    found = shown
    if found:
        raise Refused("SEVERAL_APPS", "有几个程序都叫这个名字：" + "、".join(sorted(found)[:6]), app=wanted[:80], several=sorted(found)[:6])
    raise Refused("NO_APP", "没有这个程序", app=wanted[:80])


def desktop_entry(desktop_id):
    """An installed program by its desktop id ("org.gnome.Calculator.desktop"), or by what it is called: its name and its
    command. Read as the desktop reads it, never run by a shell."""
    if not isinstance(desktop_id, str) or not 0 < len(desktop_id.strip()) <= 120:
        raise Refused("NO_APP", "没有这个程序", app=str(desktop_id)[:80])
    name = desktop_id if desktop_id.endswith(".desktop") else desktop_id + ".desktop"
    home = Path.home()
    roots = [os.environ.get("XDG_DATA_HOME") or str(home / ".local/share"),
             *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"),
             "/usr/local/share", "/usr/share", str(home / ".local/share/flatpak/exports/share"),
             "/var/lib/flatpak/exports/share", "/var/lib/snapd/desktop"]
    folders = [Path(root) / "applications" for root in dict.fromkeys(roots)]
    path = None
    if re.fullmatch(r"[\w.@+-]+", name):
        path = next((p for folder in folders for p in [folder / name] if p.is_file()), None)
    if path is None:
        path = entry_called(desktop_id.strip(), folders)
        name = path.name
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    cfg.optionxform = str
    try:
        cfg.read(path)
        entry = cfg["Desktop Entry"]
    except (configparser.Error, KeyError, UnicodeDecodeError):
        raise Refused("NO_APP", "这个程序的启动文件读不懂", app=name) from None
    if entry.get("Type") != "Application" or entry.get("Hidden", "false").lower() == "true":
        raise Refused("NO_APP", "没有这个程序", app=name)
    if entry.get("Terminal", "false").lower() == "true":
        raise Refused("TERMINAL_APP", "这是终端里的程序，请在终端里打开", app=name, command=entry.get("Exec", ""))
    return {"id": name, "name": name_read(entry) or name, "exec": entry.get("Exec", ""), "wmclass": entry.get("StartupWMClass", ""),
            "path": str(path)}


def command_of(exec_line, files=()):
    """The words of a desktop entry's command, with the files to open at its %f, %F, %u or %U (at its end when it
    names none)."""
    words, placed = [], False
    try:
        tokens = shlex.split(exec_line)
    except ValueError:
        raise Refused("NO_APP", "这个程序的启动命令读不懂") from None
    for token in tokens:
        if token in ("%f", "%u", "%F", "%U"):
            words += list(files)[:1] if token in ("%f", "%u") else list(files)
            placed = True
        elif token in ("%i", "%c", "%k"):
            continue
        else:
            words.append(re.sub(r"%(.)", lambda m: "%" if m.group(1) == "%" else "", token))
    return words if placed else words + list(files)


def is_snap(program):
    """Whether a program is a snap or a script that runs one: a snap asks the user's own message bus for its
    confinement and cannot start on a private one."""
    path = shutil.which(program) or program
    real = os.path.realpath(path)
    if real.startswith("/snap/") or real == "/usr/bin/snap":
        return True
    try:
        head = Path(real).open("rb").read(2048)
        return head.startswith(b"#!") and b"/snap/bin/" in head
    except OSError:
        return False


INTERPRETER = re.compile(r"(?:ba|da|z|fi|k)?sh|env|python[\d.]*|perl[\d.]*|ruby[\d.]*|node|nodejs|bun|deno|java|"
                         r"gjs(?:-console)?|php[\d.]*|lua[\d.]*|wish[\d.]*|busctl|flatpak")


def program_of(argv):
    """A command without `env` and what it sets: the program and what it is given."""
    words = list(argv)
    if os.path.basename(words[0]) == "env":
        words = words[1:]
        while words and (words[0].startswith("-") or "=" in words[0]):
            words = words[1:]
    return words or list(argv)


# Profiles picked for cards whose copy may not have started yet: a pick holds its profile until the copy names it on its
# command line, or until the open that picked it fails. Two opens at the same moment never get the same one.
PROFILE_LOCK = threading.Lock()
RESERVED = {}                     # profile -> when it was picked
RESERVE_FOR = 120.0               # a copy that has not named its profile by then never will


def program_folders(argv):
    """Where a program's own files lie: beside its real file and one folder up (/usr/share/code/bin/code runs
    /usr/share/code/code), and beside what a launcher script runs by an absolute path (exec /opt/x/x "$@")."""
    real = os.path.realpath(shutil.which(argv[0]) or argv[0])
    folders = [os.path.dirname(real), os.path.dirname(os.path.dirname(real))]
    try:
        with open(real, "rb") as f:
            head = f.read(65536)
    except OSError:
        head = b""
    if head.startswith(b"#!"):
        for target in re.findall(rb"(?:^|[\s;&|])exec\s+(?:-a\s+\S+\s+)?[\"']?(/[^\s\"';|&]+)", head):
            path = os.path.realpath(target.decode("utf-8", "replace"))
            folders += [os.path.dirname(path), os.path.dirname(os.path.dirname(path))]
    return [f for f in dict.fromkeys(folders) if f and f not in COMMON_DIRS and f != "/" and os.path.isdir(f)]


def family_of(argv):
    """Whether a program keeps one copy per profile, and which kind: chromium (a Chromium build or Electron app), mozilla,
    libreoffice; None for any other program. Recognised by what lies in its own folders."""
    beside = set()
    for folder in program_folders(program_of(argv)):
        try:
            beside |= set(os.listdir(folder))
        except OSError:
            continue
    if beside & {"chrome_100_percent.pak", "icudtl.dat"}:
        return "chromium"
    if "omni.ja" in beside:
        return "mozilla"
    if "soffice.bin" in beside:
        return "libreoffice"
    return None


def own_profile(argv, key):
    """The command with a profile of the card's own, for a program that keeps one copy per profile; and that folder
    (None for any other program, which runs as asked: its own message bus already keeps it apart). Recognised by what
    lies in the program's own folders: a Chromium build or Electron app (chrome_100_percent.pak / icudtl.dat:
    --user-data-dir), a Mozilla one (omni.ja: --no-remote --profile), LibreOffice (soffice.bin: -env:UserInstallation).
    The profile is reserved for this open: call release_profile when the open fails."""
    words = program_of(argv)
    beside = set()
    for folder in program_folders(words):
        try:
            beside |= set(os.listdir(folder))
        except OSError:
            continue
    if beside & {"chrome_100_percent.pak", "icudtl.dat"}:
        family, flags = "chromium", lambda profile: [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]   # noqa: E731
    elif "omni.ja" in beside:
        family, flags = "mozilla", lambda profile: ["--no-remote", "--profile", str(profile)]   # noqa: E731
    elif "soffice.bin" in beside:
        family, flags = "libreoffice", lambda profile: [f"-env:UserInstallation={profile.as_uri()}"]   # noqa: E731
    else:
        return list(argv), None
    slug = re.sub(r"[^a-z0-9._-]+", "-", key.lower()).strip("-")[:60] or "program"
    base = root_dir().with_name("profiles")
    # A profile the command names already (a desktop entry's own --user-data-dir) goes: the program takes the last one
    # it is given, and a card's copy must be on its own.
    argv = without_profile_switches(argv, len(argv) - len(words), family)
    words = program_of(argv)
    at = len(argv) - len(words) + 1                    # right after the program, before its files
    # One copy per profile: while a card's copy holds this profile (or one is starting on it), the next card gets the
    # next one (-2, -3, ...), so a second card is a copy of its own and not a window handed to the first card's copy.
    with PROFILE_LOCK:
        now = time.monotonic()
        for picked, since in list(RESERVED.items()):
            if now - since > RESERVE_FOR:
                del RESERVED[picked]
        held = profiles_in_use()
        for picked in [p for p in RESERVED if p in held]:
            del RESERVED[picked]                       # its copy runs: the command line holds it from now on
        taken = held | set(RESERVED)
        profile = next(base / (slug if n == 1 else f"{slug}-{n}") for n in range(1, 1000)
                       if str(base / (slug if n == 1 else f"{slug}-{n}")) not in taken)
        RESERVED[str(profile)] = now
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    return [*argv[:at], *flags(profile), *argv[at:]], profile


# Each family's own switches that pick a profile, and whether one takes the next word as its value. Only the detected
# family's are removed: another program's same letters mean something else (LibreOffice's -p prints).
PROFILE_SWITCHES = {
    "chromium": {"--user-data-dir": False},                                  # Chromium takes only --user-data-dir=DIR
    "mozilla": {"--profile": True, "-profile": True, "-P": True, "--P": True, "--no-remote": None, "-no-remote": None,
                "-new-instance": None, "--new-instance": None},
    "libreoffice": {},
}


def without_profile_switches(argv, start, family):
    """The command without the switches with which `family` picks a profile, and their values (as =VALUE or, where the
    family reads it so, as the next word); LibreOffice's -env:UserInstallation=URI. The program itself and the words
    before `start` (env and what it sets) stay as they are, and so does everything else."""
    switches = PROFILE_SWITCHES[family]
    kept, words = list(argv[:start + 1]), list(argv[start + 1:])
    index = 0
    while index < len(words):
        word = words[index]
        name, given = word.split("=", 1)[0], "=" in word
        index += 1
        if family == "libreoffice" and word.startswith("-env:UserInstallation="):
            continue
        if name in switches:
            if switches[name] and not given and index < len(words):
                index += 1                              # its value is the next word
            continue
        kept.append(word)
    return kept


def release_profile(profile):
    """An open that picked this profile did not start its copy."""
    if profile is not None:
        with PROFILE_LOCK:
            RESERVED.pop(str(profile), None)


def profiles_in_use():
    """The card profiles a running process was started with (it names the folder on its command line)."""
    base, found = str(root_dir().with_name("profiles")) + "/", set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            words = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        for word in words:
            # LibreOffice is given a file: URI, percent-encoded (spaces, other scripts): compared decoded.
            for form in {word, unquote(word)}:
                at = form.find(base)
                if at >= 0:
                    found.add(base + form[at + len(base):].split("/")[0])
    return found


def script_of(argv):
    """The script a command runs, when it is one (its file begins with #!) or an interpreter is given one; else None."""
    real = os.path.realpath(shutil.which(argv[0]) or argv[0])
    if INTERPRETER.fullmatch(os.path.basename(real)):
        return next((os.path.realpath(word) for word in argv[1:] if not word.startswith("-") and os.path.isfile(word)), None)
    try:
        with open(real, "rb") as f:
            return real if f.read(2) == b"#!" else None
    except OSError:
        return None


def running(argv, names=()):
    """The processes of this user that are this program: the same file, a program of the same name, one out of the same
    directory of its own (/opt/google/chrome, /usr/lib/libreoffice/program: a script starts another file there), or an
    interpreter at the same script. Of an interpreter nothing is known but its script."""
    argv = program_of(argv)
    real, script = os.path.realpath(shutil.which(argv[0]) or argv[0]), script_of(argv)
    names = {os.path.basename(argv[0]).lower(), os.path.basename(real).lower(), *(n.lower() for n in names if n)}
    names = {name for name in names if not INTERPRETER.fullmatch(name)}
    folder = os.path.dirname(real)
    folder = folder if folder not in COMMON_DIRS and not folder.startswith(str(Path.home() / ".local/bin")) \
        and not INTERPRETER.fullmatch(os.path.basename(real)) else None
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            exe = os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)")
            words = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")[:8] if script else ()
        except OSError:
            continue
        if os.path.basename(exe).lower() in names or (folder and exe.startswith(folder + "/")) or \
                (script and INTERPRETER.fullmatch(os.path.basename(exe)) and
                 any(word.startswith("/") and os.path.realpath(word) == script for word in words)):
            found.append(int(pid))
    return found


class Launch:
    """A page's window on its way: called now and then, it raises the launcher's own reason when it failed."""

    def __init__(self, proc, tells):
        self.proc, self.tells = proc, tells

    def __call__(self):
        if self.proc.poll() is None or not self.tells or self.proc.stdout.closed:
            return
        told = self.proc.stdout.read(1 << 16)
        self.proc.stdout.close()
        try:
            answer = json.loads(told)
        except ValueError:
            answer = {}
        if not answer.get("ok"):
            raise Refused("BROWSER_FAILED", "Agent 用的浏览器打不开页面",
                          reason=str(answer.get("error") or f"exit {self.proc.returncode}")[:300])

    def end(self):
        """It is not waited for any more (the Chrome it started, if it got that far, is not its)."""
        try:
            self.proc.terminate()
            if self.tells and not self.proc.stdout.closed:
                self.proc.stdout.close()
        except OSError:
            pass


class Opener:
    """Opens and closes the user's cards, and does what their tabs ask of them."""

    def __init__(self, deck, inputs, display_name, auth):
        self.deck, self.inputs, self.display_name, self.auth = deck, inputs, display_name, auth
        self.scoped = None
        self.unanswered = {}             # (card id, XID, WM parent) -> when this instance did not react
        # The user's opens of one program on the desktop, one at a time: deciding whether its window is shown in a card
        # already and showing it are one step, so two clients (the panel, the watch) opening it at once get one card
        # (Codex on the OpenCode Watch side, 2026-11-29).
        self.mirroring, self.mirror_locks = threading.Lock(), {}
        # A desktop window -> (card id, directory) of the mirror started for it last: the card is that window's while the
        # deck has not published it yet (it may take longer than settled() waits; Codex on PR 61).
        self.pending_mirrors = {}

    # ---- the outer screen, looked at now ---------------------------------------------------------------------------
    def windows(self):
        d, atoms = open_display(self.display_name, self.auth)
        try:
            return read_windows(d, atoms)
        finally:
            d.close()

    def await_window(self, match, seconds, meanwhile=None):
        deadline, kept = time.monotonic() + seconds, {}
        d, atoms = open_display(self.display_name, self.auth)
        try:
            while True:
                for wid, win in read_windows(d, atoms, kept).items():
                    if match(win):
                        return wid, win
                if meanwhile is not None:
                    meanwhile()
                if time.monotonic() > deadline:
                    return None, None
                time.sleep(0.06)
        finally:
            d.close()

    def tag(self, wid, ident, directory):
        d, _ = open_display(self.display_name, self.auth)
        try:
            tag_window(d, wid, ident, directory)
            d.sync()
        finally:
            d.close()

    def size_asked(self, request):
        try:
            size = request.get("size") or [request["width"], request["height"]]
            return clamp_size(int(size[0]), int(size[1]))
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return None

    # ---- a page ----------------------------------------------------------------------------------------------------
    def open_web(self, request):
        url = clean_url(request.get("url") or "about:blank")
        settings = browser_settings()
        ident = new_id()
        startup = f"{STARTUP}{ident}_TIME{int(time.time() * 1000) & 0x7FFFFFFF}"
        size = self.size_asked(request)
        host = urlsplit(url).hostname or ("本机文件" if url.startswith("file:") else "新页面")
        info = {"kind": "web", "url": url, "title": f"Chrome · {host}",
                **({"session": request["session"]} if isinstance(request.get("session"), str) else {})}
        directory = make_card_dir(ident, info)
        if size:
            write_json(directory / "view.json", view_size(size))
        launch = None
        try:
            launch = self.launch_browser(settings, url, startup)
            wid, _ = self.await_window(lambda w: ident in (w.startup or ""), PAGE_WAIT, launch)
        except BaseException:
            if launch is not None:
                launch.end()
            shutil.rmtree(directory, ignore_errors=True)
            raise
        if wid is None:
            # Nobody waits for it any more. Should it come all the same (Chrome had been started by then), it is the user's:
            # the Deck knows it by its startup id, and what it was opened for is still in its directory.
            launch.end()
            raise Refused("NO_WINDOW", "Chrome 没有打开这个页面的窗口")
        self.tag(wid, ident, directory)
        self.deck.done[ident] = set()
        self.deck.loading[ident] = "page"
        update_card(directory, shown=time.time(), xid=wid)
        if getattr(self, "about", None) is not None:
            self.about.watch_loading(ident)
        return {"ok": True, "card": self.settled(ident, wid, size)}

    def launch_browser(self, settings, url, startup):
        """Start the new window; returns what watches the start (Launch)."""
        env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "TMPDIR",
                                          "DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_DATA_DIRS") if k in os.environ}
        env.update(DISPLAY=self.display_name, **({"XAUTHORITY": self.auth} if self.auth else {}))
        env.update({k: v for k, v in (settings.get("environment") or {}).items() if isinstance(v, str)})
        if settings.get("command"):
            argv = [*map(str, settings["command"]), "--new-window", "--", url]
            env.update(DESKTOP_STARTUP_ID=startup)
            task = None
        else:
            argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("card_web.py"))]
            task = json.dumps({"server": settings["server"], "url": url, "startup": startup})
        try:
            proc = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE if task else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if task else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            if task:
                proc.stdin.write(task.encode())
                proc.stdin.close()
        except OSError as error:
            raise Refused("BROWSER_FAILED", "Agent 用的浏览器启动不了", reason=str(error)[:200]) from None

        return Launch(proc, bool(task))

    def settled(self, ident, wid, size):
        """The new card as the list has it, once it has the size it was opened with (the tiler's first look at it may
        have been before it was known as the user's)."""
        deadline, asked, card = time.monotonic() + 2.0, 0.0, None
        while time.monotonic() < deadline:
            try:
                card = self.deck.fresh(ident, 0.2)
            except Refused:
                time.sleep(0.03)
                continue
            if size is None or tuple(card.size) == tuple(size):
                break
            if time.monotonic() - asked > 0.4:
                asked = time.monotonic()
                self.ask_size(wid, size, card)
            time.sleep(0.03)
        return card.public() if card is not None else {"id": ident}

    # ---- a program ---------------------------------------------------------------------------------------------------
    def open_app(self, request):
        files = [str(f) for f in request.get("files") or () if isinstance(f, str)][:50]
        argv = request.get("argv")
        if request.get("desktop_id"):
            entry = desktop_entry(request["desktop_id"])
            entry_path = entry["path"]
            argv = command_of(entry["exec"], files)
            app, name, names = entry["id"], entry["name"], (entry["wmclass"], entry["id"].removesuffix(".desktop"))
        elif isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv):
            argv, app, names, entry_path = [*argv, *files], None, (), None
            name = os.path.basename(argv[0])
        else:
            raise Refused("BAD_REQUEST", "没有说打开哪个程序（desktop_id 或 argv）")
        if not argv or not shutil.which(argv[0]):
            raise Refused("NO_APP", "这个程序没有安装", app=app or (argv or [""])[0])
        # A program that keeps one copy (it runs already, or it is one of the kinds that keep one per profile, or a snap)
        # is not opened a second time: the copy on the user's desktop is opened the way the desktop opens it (a copy that
        # runs comes to the front, or opens the file), and its window is shown in the card as it is, operated from there
        # (mirror_host.py; 2026-11-28, the user: 「如果只能开一个，就只开一个…在侧栏操作，就相当于直接在已经打开的上面操作」).
        # Only the user's own open does this: what an agent opens never reaches into the user's running programs.
        # Only an open the panel says is the user's (Core 5.102 sends opener): one that says nothing is not mirrored
        # (audit: fail closed). A copy "runs" here when it has a window on the user's desktop: one on the agent screen
        # or in a card is not the user's, and the user's file must not be handed to it (audit).
        # A program that runs only in the tray (no window on the desktop) is asked to show its window the way its tray icon
        # asks it (StatusNotifierItem.Activate), never started again (Codex on the OpenCode Watch side, 2026-11-29).
        # Every program the user opens is the user's one copy on the desktop, also one that is not running yet: it is started
        # there, as the desktop starts it, and its window shown in the card (2026-11-29, the user: a WeChat the Watch opened
        # ran only in a card, so the PC showed nothing, nothing could end it, and the desktop's own could not start:
        # 「把两个统一」). A card of its own screen is only for what an agent opens, and when there is no X11 desktop.
        desktop = {}
        if request.get("opener") == "user" and request.get("again") is not True:
            desktop = desktop_session()
            if desktop.get("DISPLAY"):
                with self.mirror_lock(argv):
                    on_desktop = bool(programs_windows(desktop, names, argv))
                    busy = [] if on_desktop else running(argv, names)
                    tray = None if on_desktop else tray_item(desktop, busy)
                    # (Only a browser opens a window for the user's own profile beside a copy that runs elsewhere with
                    # another; LibreOffice, like any other, would hand its request to the copy that runs: Codex, USERDESK-3.)
                    if not on_desktop and tray is None and busy and family_of(argv) not in ("chromium", "mozilla"):
                        # It runs, with no window on the desktop and no icon in its tray that answers: never started a
                        # second time (it would hand its window to that copy, or be a second one); what the user can do
                        # about it, in words (Codex on the OpenCode Watch side, 2026-11-29).
                        raise Refused("RUNNING", f"{name} 已经开着，但桌面上没有它的窗口，托盘图标也没有把窗口打开（它可能只在托盘里，或者开在别的卡片里）。"
                                      "在桌面上把它的窗口打开（比如点托盘里它的图标）后，再从侧栏打开它，侧栏就直接显示那个窗口；"
                                      "或者先退出它，侧栏再单独开一份", app=app or argv[0], pids=busy[:5], desktop_window=False)
                    return self.open_mirror(request, entry_path, argv, app, name, names, desktop, tray)
        if is_snap(program_of(argv)[0]):
            raise Refused("SNAP_APP", "这个程序是 snap，不能在单独的屏幕里打开", app=app or argv[0])
        # A copy that runs already (the user's, or the agent's Chrome) is no reason to refuse a program that keeps one
        # copy per profile: the card's copy gets a profile of its own. Another program runs on the card's own screen and
        # message bus; only one whose copy runs and that cannot be given a profile is refused, since it may hand the
        # card's request to that copy, outside the card.
        busy = running(argv, names)
        argv, profile = own_profile(argv, app or os.path.basename(program_of(argv)[0]))
        if busy and profile is None and request.get("again") is not True:
            raise Refused("RUNNING", f"{name} 已经开着了，而且它不能有单独的配置：再开一份可能会把窗口交给已经开着的那一份。"
                          "关掉那一份再开，或者在那一份里打开", app=app or argv[0], pids=busy[:5])
        title = str(request.get("title") or name)[:80]
        size = self.size_asked(request) or (1200, 900)
        ident = new_id()
        try:
            directory = make_card_dir(ident, {
                "kind": "app", "title": title, "program": name, "argv0": os.path.basename(argv[0]), **({"app": app} if app else {}),
                **({"profile": str(profile)} if profile else {}),
                **({"session": request["session"]} if isinstance(request.get("session"), str) else {})})
            write_json(directory / "view.json", view_size(size))
            self.host(ident, directory, title, size, argv, request)
        except BaseException:
            release_profile(profile)            # its copy never started: the profile is free for the next open
            raise

        def failed():
            end = read_json(directory / "app-exit.json") or {}
            if end and not end.get("shown"):
                # A program of one copy that was given no profile of its own hands its window to the copy that runs.
                why = "：它只许开一份，把窗口交给了已经开着的那一份" if busy and profile is None else ""  # (asked with again)
                raise Refused("APP_EXITED", f"{title} 没有开起来就退出了{why}", exit=end.get("code"), log=tail(directory / "app.log"))
            host = read_json(directory / "host.json")
            if host and not alive(host.get("pid"), host.get("start")):
                raise Refused("APP_FAILED", f"{title} 的屏幕没有开起来", log=tail(directory / "host.log"))
        try:
            wid, _ = self.await_window(lambda w: w.title.endswith(f" · {ident}"), PROGRAM_WAIT, failed)
            if wid is None:
                raise Refused("APP_FAILED", f"{title} 的屏幕没有开起来", log=tail(directory / "host.log"))
            self.tag(wid, ident, directory)
            update_card(directory, shown=time.time(), xid=wid)
            # Its copy runs and names its profile on its command line: the pick is not needed any longer, and the profile
            # is free again as soon as this card closes (reopened, it is the same one, with what was signed in there).
            release_profile(profile)
            deadline = time.monotonic() + PROGRAM_WAIT
            while not (read_json(directory / "host.json") or {}).get("windows"):
                failed()
                if time.monotonic() > deadline:
                    break                       # it takes its time: the tab shows its screen meanwhile
                time.sleep(0.1)
        except BaseException:
            release_profile(profile)
            self.deck.ending.add(ident)         # nothing of it is left over, not even for a moment in the list
            try:
                self.end_host(directory)
                self.await_gone(ident, lambda w: w.title.endswith(f" · {ident}"), 3.0)
                shutil.rmtree(directory, ignore_errors=True)
            finally:
                self.deck.ending.discard(ident)
            raise
        return {"ok": True, "card": self.settled(ident, wid, size)}

    # ---- a program the user has open already, shown as it is --------------------------------------------------------
    def uses_scopes(self):
        """Whether programs and card hosts are started in scopes of their own (each host with its MemoryMax), as the user's
        systemd manager allows. Asked once, by whatever starts something first: a mirror of a window already there starts
        its host without launching anything (Codex on PR 61: it went unscoped as the first open after a start)."""
        if not self.scoped:                 # a yes is kept; a no is asked again (user_scopes.py)
            self.scoped = user_scopes.usable(dict(os.environ))
        return self.scoped

    def mirror_lock(self, argv):
        """The lock of one program's opens on the desktop (by its file's name: a desktop id and its words are one)."""
        key = os.path.basename(os.path.realpath(shutil.which(program_of(argv)[0]) or program_of(argv)[0])).lower()
        with self.mirroring:
            return self.mirror_locks.setdefault(key, threading.Lock())

    def mirrored(self, wid):
        """The user's card that shows this desktop window already: as the list has it, or one started for it that the list
        does not have yet (its host still running); else None."""
        with self.deck.lock:
            cards = list(self.deck.cards.values())
        kept = next((c for c in cards if c.source == "panel" and c.owner == "user" and (c.info or {}).get("mirror")
                     and (c.info or {}).get("desktop_window") == wid and c.id not in self.deck.ending), None)
        ident, directory = self.pending_mirrors.get(wid) or (None, None)
        if kept is not None or ident is None:
            if kept is not None and kept.id == ident:
                self.pending_mirrors.pop(wid, None)       # published: the list has it from now on
            return kept
        host = read_json(directory / "host.json") if directory.is_dir() else None     # (none yet while it starts)
        if ident in self.deck.ending or not directory.is_dir() or (host and not alive(host.get("pid"), host.get("start"))):
            self.pending_mirrors.pop(wid, None)           # it ended before the list had it
            return None
        return PendingCard(ident)

    def open_mirror(self, request, entry_path, argv, app, name, names, desktop, tray=None):
        """Show the program's window on the desktop in a card (mirror_host.py). A program that has a window there is never
        started again: without files its window is taken as it is and brought to the front (a program that takes a second
        start, Blender or an editor, would open a second copy; Codex on the OpenCode Watch side, 2026-11-29); one only in the
        tray is asked by its tray icon to show its window. Only with files, or with no window and no tray icon, is it opened
        the way the desktop opens it, and the window that comes up is taken (a new one, or the one it brought to the front;
        else its top one). A window that a card of the user's shows already is that card, not a second one."""
        files = [str(f) for f in request.get("files") or () if isinstance(f, str)][:50]
        title = str(request.get("title") or name)[:80]
        size = self.size_asked(request) or (1200, 900)
        # Never the window that shows OpenCode or the Agent 屏幕 (a terminal running its panel, the viewer of this screen): a
        # mirror of it would click in itself (audit).
        mine = lambda: [w for w in programs_windows(desktop, names, argv) if not shows_opencode(w["pid"])]   # noqa: E731
        listed = mine()
        window = None
        if listed and not files:
            window = next((w for w in listed if w["active"]), None) or \
                next((w for w in reversed(listed) if not w["transient"]), listed[-1])
            # To the front before a card that shows it already is given back too: minimized after its card came, it would
            # stay so and the card show its last picture (the host restores it only when it starts; Codex on PR 61).
            to_front(desktop, window["wid"])
            kept = self.mirrored(window["wid"])
            if kept is not None:
                return {"ok": True, "card": kept.public(), "mirror": True, "attached": True}
        elif tray is not None and not files:
            try:
                tray.activate()
            except Exception as error:  # noqa: BLE001 - its icon did not answer
                raise Refused("NO_WINDOW", f"{title} 只在托盘里，它的托盘图标没有回应：在桌面上点它托盘里的图标把窗口打开后再试",
                              app=app or argv[0], reason=str(error)[:200]) from None
            deadline = time.monotonic() + PROGRAM_WAIT
            while window is None and time.monotonic() < deadline:
                listed = mine()
                window = next((w for w in listed if w["active"]), None) or next((w for w in reversed(listed) if not w["transient"]), None)
                if window is None:
                    time.sleep(0.1)
            if window is None:
                raise Refused("NO_WINDOW", f"{title} 只在托盘里，点了它的托盘图标也没有打开窗口：在桌面上从托盘把它的窗口打开后再试",
                              app=app or argv[0])
        else:
            window = self.launch_on_desktop(request, entry_path, argv, app, names, desktop, title, files, mine)
        kept = self.mirrored(window["wid"])
        if kept is not None:              # the file opened in a window a card shows already
            to_front(desktop, window["wid"])
            return {"ok": True, "card": kept.public(), "mirror": True, "attached": True}
        ident = new_id()
        directory = make_card_dir(ident, {
            "kind": "app", "title": title, "program": name, "argv0": os.path.basename(argv[0]), "mirror": True,
            "desktop_window": window["wid"], "desktop": desktop["DISPLAY"], "desktop_auth": desktop.get("XAUTHORITY", ""),
            **({"app": app} if app else {}),
            **({"session": request["session"]} if isinstance(request.get("session"), str) else {})})
        write_json(directory / "view.json", view_size(size))
        line = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("mirror_host.py")), "--dir", str(directory),
                "--title", f"{title} · {ident}", "--host-display", self.display_name, "--host-xauthority", self.auth or "",
                "--source-display", desktop["DISPLAY"], "--source-xauthority", desktop.get("XAUTHORITY", ""),
                "--window", str(window["wid"]), "--width", str(size[0]), "--height", str(size[1])]
        if self.uses_scopes():
            line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{ident}",
                    "-p", f"MemoryMax={MEMORY}", "-p", "TimeoutStopSec=10", "--", *line]
        try:
            with open(directory / "host.log", "ab") as log:
                subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        except OSError as error:
            shutil.rmtree(directory, ignore_errors=True)
            raise Refused("APP_FAILED", f"{title} 开不起来", reason=str(error)[:200]) from None
        wid, _ = self.await_window(lambda w: w.title.endswith(f" · {ident}"), PROGRAM_WAIT)
        if wid is None:
            self.end_host(directory)
            shutil.rmtree(directory, ignore_errors=True)
            raise Refused("APP_FAILED", f"{title} 的窗口没有显示出来", log=tail(directory / "host.log"))
        self.tag(wid, ident, directory)
        update_card(directory, shown=time.time(), xid=wid)
        # Before the program's lock is let go of: an open of it meanwhile is this card, published or not (Codex on PR 61).
        self.pending_mirrors[window["wid"]] = (ident, directory)
        return {"ok": True, "card": self.settled(ident, wid, size), "mirror": True}

    def launch_on_desktop(self, request, entry_path, argv, app, names, desktop, title, files, mine):
        """Open the program on the desktop as the desktop opens it (with the files asked for, or because no window of it is
        there) and the window of it that comes up."""
        listed = programs_windows(desktop, names, argv)
        before = {w["wid"] for w in listed}
        in_front = next((w["wid"] for w in listed if w["active"]), None)      # the program's window in front before it is opened

        launch = desktop_launch(entry_path, argv, files)
        # In a scope of its own: the program is the user's and outlives this service, as one started from the desktop does.
        # Named as the desktop names an application's scope (app-<launcher>-<application id>-<number>.scope), so whatever
        # ends the user's programs (the Watch's 退出: program-quit.sh) finds it as it finds one GNOME started.
        line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={app_scope(app, argv)}", "--", *launch] \
            if self.uses_scopes() else launch
        try:
            # From the folder asked for, as a card's program is started (card_host.py): files named relative to it are found
            # there (Codex on pull request 58).
            cwd = request.get("cwd") if isinstance(request.get("cwd"), str) and os.path.isdir(request["cwd"]) else str(Path.home())
            subprocess.Popen(line, env=desktop, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as error:
            raise Refused("APP_FAILED", f"{title} 在桌面上开不起来", reason=str(error)[:200]) from None
        # What the open brought: a new window, or one of the program's that came to the front. One that was in front already
        # is taken only after a while: the open may still bring another (a file opened in a running LibreOffice; Codex on
        # pull request 58).
        started, window = time.monotonic(), None
        settle = 3.0 if files else 1.5
        while time.monotonic() < started + PROGRAM_WAIT:
            listed = mine()
            new = [w for w in listed if w["wid"] not in before and not w["transient"]]
            came = [w for w in listed if w["active"] and w["wid"] != in_front and not w["transient"]]
            window = new[-1] if new else came[-1] if came else None
            # With a file, only the window that opens for it is the one: another document of the program is not taken
            # (audit: it was typed into); without one, the program's window after a while.
            if window is None and listed and not files and time.monotonic() > started + settle:
                window = next((w for w in reversed(listed) if w["active"]), None) or \
                    next((w for w in reversed(listed) if not w["transient"]), listed[-1])
            if window is not None:
                break
            time.sleep(0.1)
        if window is None:
            raise Refused("NO_WINDOW", f"{title} 在桌面上没有窗口（可能只在托盘里）：从托盘把它打开后再试", app=app or argv[0])
        return window

    def await_gone(self, ident, match, seconds):
        """Wait until a window is gone, from the screen and from the list."""
        deadline = time.monotonic() + seconds
        while any(match(w) for w in self.windows().values()) and time.monotonic() < deadline:
            time.sleep(0.05)
        while ident in self.deck.cards and time.monotonic() < deadline:
            self.deck.dirty = True
            self.deck.poke()
            time.sleep(0.02)

    def host(self, ident, directory, title, size, argv, request):
        """The program on a screen of its own, in a scope of its own: it outlives this service."""
        scale = request.get("scale")
        settings = read_json(root_dir().with_name("screen.json")) or {}
        if not isinstance(scale, (int, float)) or not 0.5 <= scale <= 4:
            scale = (settings.get("scale") or 100) / 100
        sound = request.get("sound") if request.get("sound") in ("user", "none") else "private"
        cwd = request.get("cwd") if isinstance(request.get("cwd"), str) and os.path.isdir(request["cwd"]) else str(Path.home())
        line = [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("card_host.py")), "--dir", str(directory),
                "--title", f"{title} · {ident}", "--host-display", self.display_name, "--host-xauthority", self.auth or "",
                "--width", str(size[0]), "--height", str(size[1]), "--scale", f"{scale:g}", "--sound", sound, "--cwd", cwd,
                "--", *argv]
        if self.uses_scopes():
            line = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit=opencode-{ident}",
                    "-p", f"MemoryMax={MEMORY}", "-p", "TimeoutStopSec=10", "--", *line]
        try:
            log = open(directory / "host.log", "ab")
            subprocess.Popen(line, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            log.close()
        except OSError as error:
            shutil.rmtree(directory, ignore_errors=True)
            raise Refused("APP_FAILED", f"{title} 开不起来", reason=str(error)[:200]) from None

    def end_host(self, directory, expected=None):
        """End a program's screen: its host stops the program and everything it started."""
        record = read_json(Path(directory) / "host.json") or {}
        if expected is not None and self.host_key(directory, record) != expected:
            raise Refused("WINDOW_CHANGED", "窗口宿主已更换，请刷新后再关闭")
        if alive(record.get("pid"), record.get("start")):
            try:
                os.kill(record["pid"], signal.SIGTERM)
            except OSError:
                pass

    # ---- a card's size, and its end ----------------------------------------------------------------------------------
    def resize(self, request):
        """Give a window the user opened the size the panel shows it at, pixel for pixel; so too one of our own viewer
        windows (cards.viewer: Blender's work, a device, the desktop), which draw what they show for any size (B1)."""
        found = self.deck.find(request.get("card"))
        manual = request.get("manual") is True and request.get("by", "user") == "user"
        if manual and found.dir and found.kind in ("web", "app") and not viewer(found):
            # An explicit choice can resize a leased window without changing who owns it.
            self.inputs.allow(found, "user")
            view = read_json(Path(found.dir) / "view.json") or {}
            if self.inputs.acting(found) or (view.get("hold") or 0) > time.time():
                raise Refused("BUSY", "当前操作结束后再调分辨率")
            card = found
        else:
            card = found if viewer(found) and found.dir else self.mine(request, "大小")
        size = self.size_asked(request)
        if size is None:
            raise Refused("BAD_REQUEST", "没有说多大")
        if manual and size[0] * size[1] > 3840 * 2160:
            raise Refused("BAD_REQUEST", "总像素不能超过 4K")
        got = self.resize_card(card, size, wait=RESIZE_WAIT)
        return {"ok": True, "size": list(got), "asked": list(size), "exact": tuple(got) == tuple(size)}

    def resize_card(self, card, size, wait=0.0, hold=None):
        """`hold`: True while an act on a frozen picture needs this size (the tiler keeps it then, also on a watched
        stage; Codex on pull request 58), False when it is done."""
        directory = Path(card.dir)
        before = {k: v for k, v in (read_json(directory / "view.json") or {}).items() if not (hold is False and k == "hold")}
        write_json(directory / "view.json", {**before, **view_size(size), **({"hold": time.time() + 10} if hold else {})})
        self.ask_size(card.wid, size, card)
        deadline, got = time.monotonic() + wait, card.size
        while time.monotonic() < deadline:
            got = self.deck.fresh(card.id, 0.1).size
            if tuple(got) == tuple(size):
                break
            time.sleep(0.03)
        return got

    def ask_size(self, wid, size, card=None):
        """Asked of the window manager at once, at the place the tiler gives it, so that it does not wait for its
        next pass."""
        from Xlib import X, protocol
        d, _ = open_display(self.display_name, self.auth)
        try:
            flags, x, y = 10 | 1 << 10 | 1 << 11 | 2 << 12, 0, 0
            if card is not None and card.room:
                x0, y0, x1, y1 = card.room
                x, y = fill(card.box[0], size[0], x0, x1 - x0), fill(card.box[1], size[1], y0, y1 - y0)
                flags |= 1 << 8 | 1 << 9
            message = protocol.event.ClientMessage(window=wid, client_type=d.intern_atom("_NET_MOVERESIZE_WINDOW"), data=(
                32, [flags, x & 0xFFFFFFFF, y & 0xFFFFFFFF, size[0], size[1]]))
            d.screen().root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            d.close()

    def mine(self, request, what):
        card = self.deck.find(request.get("card"))
        if card.owner != "user" or not card.dir or not PANEL.fullmatch(Path(card.dir).name):
            raise Refused("NOT_YOURS", f"这是 Agent 的窗口，{what}由 Agent 定" if what == "大小" else "这是 Agent 的窗口，不从这里关",
                          card=card.id, holder=card.holder)
        return card

    @staticmethod
    def window_key(card):
        return card.id, card.wid, card.window_frame

    def require_original(self, card, current):
        # A window that closes lies on the screen itself for a moment, let go by the window manager: that is no other one.
        if current.wid != card.wid or current.window_frame not in (card.window_frame, self.deck.root.id):
            self.unanswered.pop(self.window_key(card), None)
            raise Refused("WINDOW_CHANGED", "窗口已更换，请刷新后再关闭", card=card.id)

    def close(self, request):
        """Close a card, and end what it shows. What the user opened: a program that asks something first (unsaved work) is
        left open and says so; `force` ends a program anyway. What an agent opened: card_end.py (2026-11-30, the user: "侧栏
        关闭就是关闭"). The answer: {"ok", "closed", "ended", "asks"?}."""
        card = self.deck.find(request.get("card"))
        if ("xid" in request or "window_frame" in request) and not stage.matches_window(
                {"wid": request.get("xid"), "window_frame": request.get("window_frame")}, card.wid, card.window_frame):
            raise Refused("WINDOW_CHANGED", "窗口已更换，请刷新后再关闭", card=card.id)
        if card.kind == "desktop":
            raise Refused("PERMANENT", "整个桌面一直在这里，不能关", card=card.id)
        if card.owner != "user" or not card.dir or not PANEL.fullmatch(Path(card.dir).name):
            return self.close_agent(card, request.get("force") is True)
        directory = Path(card.dir)
        host = self.host_key(directory)
        if card.kind == "app" and card.display:
            key = self.window_key(card)
            again = time.monotonic() - self.unanswered.pop(key, -1e9) <= AGAIN
            self.require_original(card, self.deck.find(card.id))
            (directory / "closing").touch(mode=0o600)
            if request.get("force") is True:
                self.end_host(directory, host)
            else:
                try:
                    self.close_inside(card.display)
                except nested.Silent:
                    try:
                        self.require_original(card, self.deck.fresh(card.id, 0.1))
                    except Refused:
                        (directory / "closing").unlink(missing_ok=True)
                        raise
                    if not again:
                        self.unanswered[key] = time.monotonic()
                        (directory / "closing").unlink(missing_ok=True)
                        raise Refused("NOT_RESPONDING", "这个程序没有反应，再关一次就结束它", card=card.id) from None
                    self.end_host(directory, host)
        else:
            self.request_close(card)
        if self.until_gone(card, CLOSE_WAIT):
            self.clear(directory, host)
            return {"ok": True, "closed": True, "ended": True}
        return {"ok": True, "closed": False, "ended": False, "asks": True, "error": "它在关闭之前还要问你"}

    # ---- an agent's card: closed is ended (card_end.py) ----------------------------------------------------------------
    def close_agent(self, card, force):
        info = card.info or {}
        if info.get("kind") == "blender":
            session = info.get("session")
            ended = blender_card.end_work(session) if isinstance(session, str) else True
            return {"ok": True, "closed": self.close_and_wait(card), "ended": ended}
        if info.get("kind") == "device" and device_card.hosted(card):
            serial = info.get("serial")
            ended, kept = True, False
            if isinstance(serial, str) and serial.startswith("emulator-"):
                # Asked to end whatever adb says of it (offline, or adb not answering); ended only once adb no longer lists it.
                # Only an emulator an agent's command started (card_end.emulator_owner; as close_program asks endable): one
                # the user runs, which an agent only reached with adb, loses its card and runs on, and the answer says so.
                states = card_end.adb_states()
                if states is None or serial in states:
                    if card_end.emulator_owner(serial) == "other":
                        ended, kept = False, True
                    else:
                        card_end.emulator_kill(serial)
                        ended = card_end.device_gone(serial)
            closed = self.close_and_wait(card)
            return {"ok": True, "closed": closed, "ended": ended and closed,
                    **({"kept": "这个模拟器不是 Agent 开的：只关了这张卡，它还在运行"} if kept else {})}
        return self.close_program(card, force)

    def close_program(self, card, force):
        """A program's window: asked to close; once it is gone the program ends (card_end.end_process) when an agent started it
        and it shows nothing else; a program that keeps its window (it asks something) is ended when closed again or with
        `force`."""
        with self.deck.lock:
            pid = card.pid
            others = pid is not None and any(c.pid == pid and c.id != card.id for c in self.deck.cards.values())
        start = card_end.process_start(pid) if pid else None
        own = start is not None and not others and card_end.endable(pid)
        # Consume only a confirmation pending at the start of this call. Two concurrent
        # first attempts must never promote one another to a forced termination.
        key = self.window_key(card)
        again = time.monotonic() - self.unanswered.pop(key, -1e9) <= AGAIN
        def still_only_window():
            if not self.deck.refresh_for_close() or not card_end.endable(pid):
                return False
            with self.deck.lock:
                for current in self.deck.cards.values():
                    if self.window_key(current) == key:
                        if current.pid != pid:
                            return False
                        continue
                    # Unknown ownership cannot establish exclusivity. An X client
                    # may also have two windows with different declared WM PIDs.
                    if not current.pid or current.pid == pid or (current.wid ^ card.wid) & ~self.deck.mask == 0:
                        return False
                return True

        if self.close_and_wait(card, card_end.FORCE_WAIT if force else CLOSE_WAIT):
            if own:
                ended = card_end.end_process(pid, start, before_signal=still_only_window)
            else:       # a page of a browser that goes on, a program with more windows, or nothing known to end
                ended = others or card.kind == "web" or not card_end.running(pid, start)
            return {"ok": True, "closed": True, "ended": bool(ended)}
        self.require_original(card, self.deck.find(card.id))
        if not (force or again):
            self.unanswered[key] = time.monotonic()
            return {"ok": True, "closed": False, "ended": False, "asks": True, "error": "它在关闭之前还要问你；再关一次就结束它"}
        if not own:
            raise Refused("NOT_ENDABLE", "这个窗口的程序不是 Agent 开的，不从这里结束", card=card.id)
        ended = card_end.end_process(pid, start, wait=0, before_signal=still_only_window)
        return {"ok": True, "closed": self.until_gone(card, CLOSE_WAIT), "ended": ended}

    def close_and_wait(self, card, wait=CLOSE_WAIT):
        """Its window asked to close, as its own close button asks; True once the card is gone."""
        self.request_close(card)
        return self.until_gone(card, wait)

    def request_close(self, card):
        # With no tiler, dispatch directly and leave no pending request for its successor.
        if stage.state_path().exists():
            stage.request("close", wid=card.wid, window_frame=card.window_frame,
                          reason="closed in OpenCode's side panel")
        else:
            if card.dir:
                stage.tell_closed(card.dir, "closed in OpenCode's side panel")
            self.close_window(card.wid, card.window_frame)

    def until_gone(self, card, wait):
        deadline = time.monotonic() + wait
        while True:
            try:
                current = self.deck.fresh(card.id, 0.1)
            except Refused as error:
                if error.code != "NO_CARD":
                    raise
                self.unanswered.pop(self.window_key(card), None)
                return True
            self.require_original(card, current)
            if time.monotonic() > deadline:
                return False
            time.sleep(0.05)

    @staticmethod
    def host_key(directory, record=None):
        try:
            stat = directory.stat()
        except FileNotFoundError:
            return None
        if record is None:
            record = read_json(directory / "host.json") or {}
        return stat.st_dev, stat.st_ino, record.get("pid"), record.get("start")

    @staticmethod
    def clear(directory, expected):
        """Closed: its directory goes at once, with its bar (which ends when it is gone)."""
        host = read_json(directory / "host.json") or {}
        deadline = time.monotonic() + 3.0
        while alive(host.get("pid"), host.get("start")) and time.monotonic() < deadline:
            time.sleep(0.05)
        current = Opener.host_key(directory)
        if current is None:
            return
        if expected != current:
            raise Refused("WINDOW_CHANGED", "窗口宿主已更换，不清理新目录")
        shutil.rmtree(directory, ignore_errors=True)

    def close_window(self, wid, frame):
        from Xlib import X, protocol
        d, _ = open_display(self.display_name, self.auth)
        try:
            if not stage.still_managed(d, wid, frame):
                return
            message = protocol.event.ClientMessage(window=wid, client_type=d.intern_atom("_NET_CLOSE_WINDOW"),
                                                   data=(32, [X.CurrentTime, 2, 0, 0, 0]))
            d.screen().root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            d.close()

    @staticmethod
    def close_inside(display_name):
        """Every window of a program asked to close, as its own close button asks."""
        from Xlib import X, protocol
        try:
            d = nested.connect(display_name)
        except nested.Silent:
            raise
        except Exception:  # noqa: BLE001 - its screen is gone already
            return
        try:
            atoms, root = atoms_of(d), d.screen().root
            for wid in read_windows(d, atoms):
                message = protocol.event.ClientMessage(window=wid, client_type=atoms["_NET_CLOSE_WINDOW"],
                                                       data=(32, [X.CurrentTime, 2, 0, 0, 0]))
                root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            d.sync()
        finally:
            nested.close(d)

    # ---- what a page's tab asks -----------------------------------------------------------------------------------------
    def page(self, request, held):
        """navigate, back, forward, reload, stop, zoom: with the keys Chrome has for them; for an agent by Chrome's own buttons, where they
        say what they are. Nothing else reaches a page of this Chrome: its debugging port is off and BrowserSkill acts only
        on tabs of an agent's task."""
        card = self.deck.find(request.get("card"))
        if card.kind != "web":
            raise Refused("NOT_A_PAGE", "这个窗口不是网页", card=card.id)
        by = {"by": "agent"} if request.get("by") == "agent" else {}

        def key(name):
            self.inputs.keyboard({"op": "key", "card": card.id, "key": name, **by}, held)
        op = request["op"]
        if op == "navigate":
            url = clean_url(request.get("url"), SCHEMES if not by else ("http", "https"))
            if by:
                self.inputs.bar(card, "address")        # the key that follows is the browser's own then, and is not lost in the page
            key("ctrl+l")
            time.sleep(0.08)
            self.inputs.keyboard({"op": "text", "card": card.id, "text": url, **by}, held)
            time.sleep(0.05)
            key("Delete")                   # what Chrome completed of its own is selected behind it: not part of it
            key("Return")
            self.deck.done[card.id] = set()         # another page: nobody has done anything in it
            self.deck.loading[card.id] = "page"
            self.deck.dirty = True
            self.deck.poke()
            if getattr(self, "about", None) is not None:
                self.about.watch_loading(card.id)
            if card.dir:
                update_card(card.dir, url=url, asked=time.time())
            return {"ok": True, "url": url}
        if op == "zoom":
            return self.zoom(card, request, key)
        if op == "stop":
            self.deck.loading.pop(card.id, None)
            self.deck.dirty = True
            self.deck.poke()
        else:
            self.deck.loading[card.id] = "page"
            self.deck.dirty = True
            self.deck.poke()
            if getattr(self, "about", None) is not None:
                self.about.watch_loading(card.id)
        if by and op != "stop" and self.inputs.bar(card, op):
            return {"ok": True}
        key({"back": "alt+Left", "forward": "alt+Right", "reload": "ctrl+r", "stop": "Escape"}[op])
        return {"ok": True}

    def zoom(self, card, request, key):
        """Chrome's own zoom of the page: a step in or out, 100%, or to a percentage of its ladder."""
        want = request.get("to")
        if want in ("in", "out", "reset"):
            key({"in": "ctrl+equal", "out": "ctrl+minus", "reset": "ctrl+0"}[want])
            return {"ok": True}
        try:
            percent = min(ZOOMS, key=lambda z: abs(z - int(want)))
        except (TypeError, ValueError):
            raise Refused("BAD_REQUEST", "缩放：in、out、reset 或百分比") from None
        key("ctrl+0")
        steps = ZOOMS.index(percent) - ZOOMS.index(100)
        for _ in range(abs(steps)):
            key("ctrl+equal" if steps > 0 else "ctrl+minus")
        return {"ok": True, "percent": percent}

    # ---- who holds a card -------------------------------------------------------------------------------------------------
    def control(self, request):
        """Take over, hand over, pause: the record the control bar's buttons write (by "human-panel"), with the note or
        reason and, when a card is handed over, the session whose agent gets it. What the user did while they had it
        goes with it (handover.json beside control.json)."""
        card = self.deck.find(request.get("card"))
        mode = request.get("mode")
        if mode not in ("human", "agent", "paused"):
            raise Refused("BAD_REQUEST", "只能交给你（human）、Agent（agent）或暂停（paused）")
        if not card.dir:
            raise Refused("NO_CONTROL", "这个窗口没有交接：谁都可以直接操作")
        state = read_json(Path(card.dir) / "control.json")
        by_agent = request.get("by") == "agent"
        if by_agent:
            mine = (state or {}).get("mode") == "human" and (state or {}).get("by") == "agent"
            if mode != "human" and not mine:
                raise Refused("USER_HOLDS", "只有用户能把它交给 Agent", holder=card.holder)
            if mode == "human" and (state or {}).get("mode") == "human":
                raise Refused("USER_HOLDS", "用户已经在操作它了", holder=card.holder)
        self.write_control(card, state, mode, "agent" if by_agent else "human-panel", request)
        stage.request("look")                          # the tiler puts the shield up or takes it off at once
        return {"ok": True, "card": self.deck.fresh(card.id).public()}

    def hand_over(self, request):
        """The user gives a window to the agent of a session: {"card", "session", "note"?}."""
        if not isinstance(request.get("session"), str) or not request["session"]:
            raise Refused("BAD_REQUEST", "没有说交给哪个会话的 Agent")
        return self.control({**request, "mode": "agent", "by": None})

    def take_over(self, request):
        """The user takes a window back from the agent: {"card", "reason"?}."""
        return self.control({**request, "mode": "human", "by": None})

    def take(self, card, how):
        """The user clicked into a window the agent holds and does not act in (card_input.py)."""
        self.write_control(card, read_json(Path(card.dir) / "control.json"), "human", "human-panel", {"how": how})

    def write_control(self, card, state, mode, by, request):
        path = Path(card.dir) / "control.json"
        text = {k: str(request[k])[:500] for k in ("note", "reason") if isinstance(request.get(k), str) and request[k].strip()}
        outcome = request.get("outcome") if request.get("outcome") in ("done", "declined") else "done" if mode == "agent" else None
        record = control_record(state, mode, text.get("note"), outcome)
        record["by"] = by
        if mode != "agent" and text.get("reason"):
            record["reason"] = text["reason"]
        if request.get("how"):
            record["how"] = request["how"]
        session = request.get("session") if isinstance(request.get("session"), str) else (state or {}).get("session")
        if session:
            record["session"] = session
        for key in ("agent",):
            if isinstance(request.get(key), str):
                record[key] = request[key][:120]
        now = {"url": card.url, "title": card.title}
        if mode == "human":
            record["taken_at"] = now                   # what is there when the user takes it, to tell what they changed
        elif mode == "agent" and by != "agent":
            if self.inputs.about is not None:          # where the page is it says itself, if it can
                now["url"] = self.inputs.about.address(card, 0.8) or now["url"]
            told = self.handover(card, state or {}, record, now)
            write_json(Path(card.dir) / "handover.json", told)
            record["handover"] = {"file": str(Path(card.dir) / "handover.json"), "actions": len(told["actions"]),
                                  **{k: v for k, v in now.items() if v}}
        # What whoever had it is sending into it just now ends here, and what they hold down comes up
        with self.inputs.changing(card, {"agent": "user", "human": "agent"}.get(mode)):
            write_json(path, record)

    def handover(self, card, state, record, now):
        """What the agent that gets a window is told: by whom, with which note, what is in it, what the user did in it
        while they held it and what they typed into ordinary fields (never into a password field)."""
        began = state.get("ts") if state.get("mode") == "human" and isinstance(state.get("ts"), (int, float)) else 0.0
        deeds = self.inputs.deeds_of(card, began)
        before = state.get("taken_at") if isinstance(state.get("taken_at"), dict) else None
        try:
            fields = self.inputs.about.typed_fields(card, deeds) if self.inputs.about is not None else []
        except Exception:  # noqa: BLE001 - not known then
            fields = []
        actions = []
        for n, deed in enumerate(deeds, 1):
            row = {k: v for k, v in deed.items() if k not in ("until", "field")}
            row["at"] = round(deed["at"] - (began or deed["at"]), 1)
            field = deed.get("field")
            if field:
                row["into"] = field.get("name") or field.get("role")
                if field.get("password"):
                    row["into"] = "a password field"
            actions.append({"n": n, **row})
        return {"schema": "opencode.card-handover/v1", "card": card.id, "kind": card.kind, "from": "user",
                "session": record.get("session"), "note": record.get("note"), "at": record["ts"],
                "held_seconds": round(record["ts"] - began, 1) if began else None, "opened_by": card.owner,
                "program": card.program, "url": now["url"], "title": now["title"], "size": list(card.size),
                **({"before": before} if before and before != now else {}), "actions": actions, "fields": fields}


def desktop_launch(entry_path, argv, files):
    """The command that opens a program on the desktop as the desktop opens it: `gio launch` of its desktop file; its own
    command line (argv, files in it) for one without a desktop file, or one the session bus starts (DBusActivatable): gio
    would ask the bus, and the program would run in the bus's unit, outside the scope it is opened in, where nothing that
    ends the user's programs finds it (Codex, USERDESK-1)."""
    if not entry_path or not shutil.which("gio"):
        return list(argv)
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    cfg.optionxform = str
    try:
        cfg.read(entry_path)
        by_bus = cfg["Desktop Entry"].get("DBusActivatable", "false").strip().lower() == "true"
    except (configparser.Error, KeyError, UnicodeDecodeError):
        by_bus = True               # not readable now: its own command line, never the bus
    return list(argv) if by_bus else ["gio", "launch", entry_path, *files]


def app_scope(app, argv):
    """The scope of a program started on the user's desktop: app-opencode-<application id>-<number>.scope, the id escaped
    as systemd-escape does (the desktop file's id without .desktop; else the program's file name)."""
    ident = (app or "").removesuffix(".desktop") or os.path.basename(program_of(argv)[0])
    escaped = "".join(c if c.isascii() and (c.isalnum() or c in ":_.") and not (i == 0 and c == ".") else
                      "".join(f"\\x{b:02x}" for b in c.encode()) for i, c in enumerate(ident))
    return f"app-opencode-{escaped}-{time.time_ns() // 1000}.scope"


def desktop_session():
    """The user's desktop session as the systemd user manager holds it (GNOME imports DISPLAY, XAUTHORITY, its bus):
    what a program opened from the desktop gets."""
    from agent_screens import desktop_from_manager
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home()),
           "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    if os.environ.get("OPENCODE_AGENT_DESKTOP"):         # named (a test's desktop): nothing else of a session is asked
        return {**env, "DISPLAY": os.environ["OPENCODE_AGENT_DESKTOP"],
                **({"XAUTHORITY": os.environ["OPENCODE_AGENT_DESKTOP_XAUTHORITY"]} if os.environ.get("OPENCODE_AGENT_DESKTOP_XAUTHORITY") else {}),
                **({"DBUS_SESSION_BUS_ADDRESS": os.environ["OPENCODE_AGENT_DESKTOP_BUS"]} if os.environ.get("OPENCODE_AGENT_DESKTOP_BUS") else {})}
    probe = run(["systemctl", "--user", "show-environment"], env)
    for row in (probe.stdout if probe else "").splitlines():
        key, _, value = row.partition("=")
        if key and value and not value.startswith("$'") and re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            env[key] = value
    env.update(desktop_from_manager())
    # Mirroring reads and drives X11 windows: on a Wayland session a program may have no X11 window at all (its DISPLAY is
    # Xwayland's). There it is not used; the card opens as before (Codex on pull request 58).
    if env.get("XDG_SESSION_TYPE", "").lower() == "wayland" or env.get("WAYLAND_DISPLAY"):
        return {}
    return env if env.get("DISPLAY") else {}


def desktop_windows(desktop):
    """The windows on the user's desktop, bottom to top: id, class and name, process, whether it is in front, whether it
    belongs to another one (a dialog)."""
    from Xlib import X
    # Through open_display: the Xauthority is read from the process's environment, one connection at a time, and other
    # threads of the feed open connections to the agent screen meanwhile (Codex on pull request 58).
    d, _ = open_display(desktop["DISPLAY"], desktop.get("XAUTHORITY") or "")
    try:
        root = d.screen().root
        atom = d.intern_atom
        listed = root.get_full_property(atom("_NET_CLIENT_LIST_STACKING"), X.AnyPropertyType) or \
            root.get_full_property(atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
        front = root.get_full_property(atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
        front = int(front.value[0]) if front and len(front.value) else 0
        normal = atom("_NET_WM_WINDOW_TYPE_NORMAL")
        found = []
        for wid in (listed.value if listed else []):
            try:
                w = d.create_resource_object("window", wid)
                cls = w.get_wm_class() or ("", "")
                pid = w.get_full_property(atom("_NET_WM_PID"), X.AnyPropertyType)
                kind = w.get_full_property(atom("_NET_WM_WINDOW_TYPE"), X.AnyPropertyType)
                found.append({"wid": int(wid), "instance": (cls[0] or "").lower(), "class": (cls[1] or "").lower(),
                              "pid": int(pid.value[0]) if pid and len(pid.value) else None, "active": int(wid) == front,
                              "transient": bool(w.get_wm_transient_for()),
                              # A splash, a toolbar, a dock: not the program's window (card_host.Host.whole asks the same).
                              "normal": not kind or normal in list(kind.value)})
            except Exception:  # noqa: BLE001 - it closed while it was read
                continue
        return found
    finally:
        d.close()


def shows_opencode(pid, depth=0):
    """Whether a window's process runs OpenCode's terminal interface or the Agent 屏幕 viewer, itself or below it."""
    if not isinstance(pid, int) or depth > 4:
        return False
    try:
        words = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")
    except OSError:
        return False
    first = os.path.basename(words[0]) if words else ""
    if first in ("opencode", "opencode-agent-view") or any(w.endswith("/opencode-agent-view") for w in words[:3]) or \
            (first in ("vncviewer", "xtigervncviewer") and any(":418" in w or "opencode-agent" in w for w in words)):
        return True
    try:
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except OSError:
        return False
    return any(shows_opencode(int(child), depth + 1) for child in children[:64])


def programs_windows(desktop, names, argv):
    """The program's windows on the desktop, bottom to top: by class (the desktop entry's StartupWMClass, its id, the
    program's name), else by process."""
    wanted = {n.lower() for n in (*names, os.path.basename(program_of(argv)[0])) if n}
    pids = set(running(argv, names))
    return [w for w in desktop_windows(desktop) if (w["instance"] in wanted or w["class"] in wanted or w["pid"] in pids) and w["normal"]]


class PendingCard:
    """A card just started that the deck has not published yet: what an answer says of it, as settled() does then."""

    def __init__(self, ident):
        self.id = ident

    def public(self):
        return {"id": self.id}


def to_front(desktop, wid):
    """Bring a window of the desktop to the front as a pager asks the window manager (mirror_host.py does the same before
    it passes input on): a minimized one is shown again."""
    from Xlib import X, protocol
    d, _ = open_display(desktop["DISPLAY"], desktop.get("XAUTHORITY") or "")
    try:
        root = d.screen().root
        root.send_event(protocol.event.ClientMessage(window=d.create_resource_object("window", wid),
                                                     client_type=d.intern_atom("_NET_ACTIVE_WINDOW"),
                                                     data=(32, [2, X.CurrentTime, 0, 0, 0])),
                        event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        d.sync()
    except Exception:  # noqa: BLE001 - it closed meanwhile: the mirror finds out
        pass
    finally:
        d.close()


def clamp_size(width, height):
    return (max(SMALLEST[0], min(LARGEST[0], width)), max(SMALLEST[1], min(LARGEST[1], height)))


def view_size(size):
    return {"size": {"width": size[0], "height": size[1]}, "by": "human-panel", "ts": time.time()}


def tail(path, size=600):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - size))
            return f.read(size).decode("utf-8", "replace").strip()
    except OSError:
        return ""
