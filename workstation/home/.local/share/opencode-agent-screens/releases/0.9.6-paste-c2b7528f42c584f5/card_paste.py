#!/usr/bin/env python3
"""Paste into a card in one step (2026-11-29, asked for by the OpenCode Watch: its key pad pastes text that holds newlines
and tabs as text, not as key presses). Before, a client set the clipboard and pressed the paste key in two requests, and
anything could change the clipboard in the milliseconds between them.

  {"op": "paste", "card", "text", "key"?: "ctrl+v" | "ctrl+shift+v" | "shift+Insert", "primary"?: true, "force"?: true}
      -> {"ok", "key", "terminal", "read": whether the program read the text, "target"?, "bracketed"?, "shell"?}

The feed takes the card's CLIPBOARD itself (Offer: it is the selection's owner and answers every request for it with
exactly `text`), then presses the program's paste key: Ctrl+Shift+V in a terminal, else Ctrl+V. Nothing of this feed
changes that clipboard in between (Inputs.clip_lock, which the clipboard "set" takes too). A clipboard manager may take
the clipboard back at once: the feed waits until its owner stood still for 50 ms (Look.settled) and goes on only while
whoever has it then holds exactly the text. Right before the key goes in, with the X server held where the key goes over
the same screen (never the user's desktop), the feed asks whether that is still the clipboard's owner: if not, no key is
pressed (CLIPBOARD_CHANGED, "pressed": false). The answer says whether the program then read it from the feed (read) and as what (target). Who takes
the clipboard after the key and before the program read it is noticed (SelectionClear): then the clipboard is read
again, and unless it is still exactly the text the answer is CLIPBOARD_CHANGED. Afterwards xclip keeps the text on the
clipboard, as "set" leaves it.

PRIMARY is left alone unless asked for: the paste keys read CLIPBOARD, and taking PRIMARY takes away what is selected in
the program.

A terminal (by its desktop entry's TerminalEmulator, its WM_CLASS or its program's name) gets Ctrl+Shift+V. Text of more
than one line into a terminal whose shell has bracketed paste turned off would run line by line as commands: that is
refused (NO_BRACKETED_PASTE) unless `force`. What runs in the foreground of the terminal's terminals is looked at
(/proc): bash (readline's enable-bracketed-paste, in INPUTRC or ~/.inputrc or /etc/inputrc and the bashrc files; on by
default from bash 5.1), zsh (zle_bracketed_paste unset in its rc files), fish (always on), sh/dash/ksh/tcsh (none). Any
other program, a terminal with several terminals that do not agree, or one whose processes cannot be found is "unknown":
not refused.

Mirror cards (a program on the user's desktop, mirror_host.py) have the desktop's clipboard: what the user copied anywhere.
An agent may neither read nor write it (the 0.9.3 audit), so an agent's paste into a mirror card is refused before
anything is done (NOT_FOR_AGENT); the user's own paste there sets their desktop clipboard, as their own "set" does.
"""
import os
import re
import select
import shutil
import subprocess
import threading
import time
from pathlib import Path

MOST = 1_000_000                     # characters of one paste (as the clipboard's "set")
CHUNK = 64 << 10                     # bytes per property: more goes in pieces (INCR)
READ_WAIT = 2.5                      # how long the program may take to read the clipboard after its key
READ_WAIT_MIRROR = 4.0               # ... on the user's desktop, through the mirror
KEYS = {"ctrl+v": "ctrl+v", "ctrl+shift+v": "ctrl+shift+v", "shift+insert": "shift+Insert"}
TERMINALS = {
    "gnome-terminal", "gnome-terminal-server", "kgx", "org.gnome.console", "ptyxis", "org.gnome.ptyxis", "kitty",
    "alacritty", "xterm", "uxterm", "konsole", "xfce4-terminal", "tilix", "com.gexperts.tilix", "terminator", "foot",
    "footclient", "wezterm", "wezterm-gui", "org.wezfurlong.wezterm", "urxvt", "rxvt", "urxvt256c", "st", "st-256color",
    "lxterminal", "mate-terminal", "qterminal", "sakura", "terminology", "guake", "tilda", "blackbox",
    "com.raggesilver.blackboxterminal", "contour", "ghostty", "com.mitchellh.ghostty", "tabby", "hyper", "cool-retro-term",
    "deepin-terminal", "io.elementary.terminal", "terminal"}
NO_BRACKETS = {"sh", "dash", "ash", "busybox", "ksh", "ksh93", "mksh", "pdksh", "tcsh", "csh", "yash"}
BRACKET_SETTING = re.compile(r"enable-bracketed-paste\s+(on|off)\b", re.I)
ZSH_OFF = re.compile(r"^\s*(unset\s+(-v\s+)?zle_bracketed_paste\b|(typeset\s+-g\s+)?zle_bracketed_paste=\(\s*\))", re.M)


class Lost(Exception):
    """The clipboard is not the feed's (any more)."""


# ---- the feed as the clipboard's owner ---------------------------------------------------------------------------------
class Offer(threading.Thread):
    """The feed owns a screen's CLIPBOARD (and PRIMARY when asked) and answers every request for it with exactly `text`,
    until somebody else takes it. `reads`: [(when, target, requestor)] of what was handed out whole."""

    def __init__(self, name, auth, text, selections=("CLIPBOARD",), connect=None):
        super().__init__(daemon=True, name=f"offer {name}")
        from Xlib import X
        import nested
        from agent_screens import open_display
        self.name, self.text, self.data = name, text, text.encode()
        self.d = connect() if connect else (open_display(name, auth)[0] if auth else nested.connect(name, nested.ANSWER))
        self.d.set_error_handler(lambda *_: None)
        atom = self.d.intern_atom
        self.atoms = {n: atom(n) for n in ("CLIPBOARD", "TARGETS", "TIMESTAMP", "MULTIPLE", "UTF8_STRING", "TEXT", "STRING",
                                           "INCR", "ATOM", "INTEGER", "text/plain;charset=utf-8", "text/plain",
                                           "_OPENCODE_PASTE")}
        self.atoms["PRIMARY"] = 1                   # a predefined atom (XA_PRIMARY)
        self.window = self.d.screen().root.create_window(-10, -10, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent,
                                                         event_mask=X.PropertyChangeMask)
        self.selections = [self.atoms[s] for s in selections]
        self.lost, self.reads, self.started, self.error = {}, [], None, None
        self.read = threading.Event()               # something was handed out whole since `armed`
        self.gone = threading.Event()               # the feed owns none of its selections any more
        self.armed = 1e18
        self.sending = {}                           # requestor window id -> a long text going out in pieces (INCR)

    def own(self):
        """Take the selections at the screen's own time now; Lost when the screen says somebody else has them."""
        try:
            return self.take()
        except BaseException:
            try:
                self.d.close()
            except Exception:  # noqa: BLE001
                pass
            raise

    def take(self):
        from Xlib import X
        prop = self.atoms["_OPENCODE_PASTE"]
        self.window.change_property(prop, self.atoms["STRING"], 8, b"")
        self.d.flush()
        deadline = time.monotonic() + 2.0
        while self.started is None:
            for _ in range(self.d.pending_events()):
                event = self.d.next_event()
                if event.type == X.PropertyNotify and event.window.id == self.window.id and event.atom == prop:
                    self.started = event.time
            if self.started is None:
                if time.monotonic() > deadline:
                    raise Lost("the screen did not say what time it is")
                select.select([self.d.fileno()], [], [], 0.05)
        for selection in self.selections:
            self.window.set_selection_owner(selection, self.started)
        self.d.sync()
        for selection in self.selections:
            if getattr(self.d.get_selection_owner(selection), "id", 0) != self.window.id:
                raise Lost("another program took the clipboard at once")
        self.start()
        return self

    def owns(self):
        return not self.lost and not self.gone.is_set()

    def arm(self):
        """From now on a read is the program's (its paste key goes in now)."""
        self.armed = time.monotonic()
        self.read.clear()

    def run(self):
        try:
            while not self.gone.is_set():
                if not self.d.pending_events():
                    select.select([self.d.fileno()], [], [], 0.1)
                for _ in range(self.d.pending_events()):
                    self.handle(self.d.next_event())
        except Exception as error:  # noqa: BLE001 - its screen went away, or stands still
            self.error = f"{type(error).__name__}: {error}"[:200]
            self.lost.setdefault(0, time.monotonic())
        finally:
            self.gone.set()
            self.read.set()                         # whoever waits for a read hears that there will be none
            try:
                self.window.destroy()
                self.d.close()
            except Exception:  # noqa: BLE001
                pass

    def handle(self, event):
        from Xlib import X
        if event.type == X.SelectionClear and event.window.id == self.window.id:
            self.lost[event.atom] = time.monotonic()
            if all(s in self.lost for s in self.selections):
                self.gone.set()
            self.read.set()                         # (so the paste looks again at once)
        elif event.type == X.SelectionRequest and event.owner.id == self.window.id:
            self.request(event)
        elif event.type == X.PropertyNotify and event.state == X.PropertyDelete and event.window.id in self.sending:
            self.piece(event.window, event.atom)

    def request(self, event):
        from Xlib import X, protocol
        a, target, prop = self.atoms, event.target, event.property or event.target      # (an old client names none)
        requestor = event.requestor
        answered = X.NONE
        if event.selection in self.selections and event.selection not in self.lost:
            if target == a["TARGETS"]:
                requestor.change_property(prop, a["ATOM"], 32, [a["TARGETS"], a["TIMESTAMP"], a["UTF8_STRING"], a["TEXT"],
                                                                a["STRING"], a["text/plain;charset=utf-8"], a["text/plain"]])
                answered = prop
            elif target == a["TIMESTAMP"]:
                requestor.change_property(prop, a["INTEGER"], 32, [self.started])
                answered = prop
            elif target in (a["UTF8_STRING"], a["TEXT"], a["text/plain;charset=utf-8"], a["STRING"], a["text/plain"]):
                data, kind = self.data, a["UTF8_STRING"] if target == a["TEXT"] else target
                if target in (a["STRING"], a["text/plain"]):
                    try:
                        data = self.text.encode("latin-1")
                    except UnicodeEncodeError:
                        data = None                 # not to be said in Latin-1: refused, the program asks for UTF-8
                if data is not None:
                    answered = prop
                    if len(data) > CHUNK:
                        requestor.change_attributes(event_mask=X.PropertyChangeMask)
                        self.sending[requestor.id] = {"prop": prop, "kind": kind, "data": data, "at": 0, "target": target,
                                                      "ended": False}
                        requestor.change_property(prop, a["INCR"], 32, [len(data)])
                    else:
                        requestor.change_property(prop, kind, 8, data)
                        self.reads.append((time.monotonic(), target, requestor.id))
                        if self.reads[-1][0] >= self.armed:
                            self.read.set()
        self.d.send_event(requestor, protocol.event.SelectionNotify(
            time=event.time, requestor=requestor, selection=event.selection, target=target, property=answered),
            event_mask=0)
        self.d.flush()

    def piece(self, requestor, prop):
        """The program took the last piece of a long text (it deleted the property): the next one, then an empty one; once
        that is taken too it has all of it."""
        sending = self.sending.get(requestor.id)
        if sending is None or prop != sending["prop"]:
            return
        if sending["ended"]:
            del self.sending[requestor.id]
            self.reads.append((time.monotonic(), sending["target"], requestor.id))
            if self.reads[-1][0] >= self.armed:
                self.read.set()
            return
        part = sending["data"][sending["at"]:sending["at"] + CHUNK]
        sending["at"] += len(part)
        sending["ended"] = not part
        requestor.change_property(prop, sending["kind"], 8, part)
        self.d.flush()

    def read_since_armed(self):
        return [r for r in self.reads if r[0] >= self.armed]

    def end(self):
        self.gone.set()


class Look:
    """Who owns a screen's clipboard, asked over a connection of its own (never one that waits for a held server)."""
    SETTLE, LONGEST = 0.05, 0.5

    def __init__(self, name, auth):
        import nested
        from agent_screens import open_display
        self.d = open_display(name, auth)[0] if auth else nested.connect(name, nested.ANSWER)
        self.d.set_error_handler(lambda *_: None)
        self.clipboard = self.d.intern_atom("CLIPBOARD")

    def owner(self):
        return getattr(self.d.get_selection_owner(self.clipboard), "id", 0)

    def settled(self, ours, same):
        """The owner once it stood still for SETTLE (LONGEST at most), starting from `ours`; whoever takes it meanwhile
        must hold the same text (`same()`), else None."""
        expected, still, end = ours, time.monotonic(), time.monotonic() + self.LONGEST
        while True:
            now = self.owner()
            if now != expected:
                if not now or not same():
                    return None
                expected, still = now, time.monotonic()
            if time.monotonic() - still >= self.SETTLE or time.monotonic() > end:
                return expected
            time.sleep(0.01)

    def close(self):
        try:
            self.d.close()
        except Exception:  # noqa: BLE001
            pass


def keep(name, auth, text, which="clipboard"):
    """After the paste, xclip keeps the text on the clipboard (it outlives the feed, as "set" leaves it). False without
    xclip."""
    if not shutil.which("xclip"):
        return False
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": name, "LC_ALL": "C.UTF-8",
           **({"XAUTHORITY": auth} if auth else {})}
    try:
        proc = subprocess.Popen(["xclip", "-selection", which, "-i"], env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        proc.stdin.write(text.encode())
        proc.stdin.close()
        proc.wait(3)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ---- is it a terminal, and what runs in it -----------------------------------------------------------------------------
def entry_categories(desktop_id):
    """The Categories of an installed program's desktop entry (empty when there is none)."""
    if not isinstance(desktop_id, str) or not re.fullmatch(r"[\w.@+-]+?(\.desktop)?", desktop_id):
        return set()
    name = desktop_id if desktop_id.endswith(".desktop") else desktop_id + ".desktop"
    home = Path.home()
    roots = [os.environ.get("XDG_DATA_HOME") or str(home / ".local/share"),
             *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"), "/var/lib/snapd/desktop",
             "/var/lib/flatpak/exports/share", str(home / ".local/share/flatpak/exports/share")]
    for root in roots:
        try:
            text = (Path(root) / "applications" / name).read_text(errors="replace")
        except OSError:
            continue
        found = re.search(r"^Categories\s*=\s*(.*)$", text, re.M)
        return {c.strip() for c in (found.group(1) if found else "").split(";") if c.strip()}
    return set()


def is_terminal_name(*names):
    for name in names:
        if isinstance(name, str) and name:
            low = os.path.basename(name).lower().removesuffix(".desktop")
            if low in TERMINALS or low.endswith("-terminal") or low.endswith(".terminal"):
                return True
    return False


def stat_of(pid):
    """(ppid, process group, session, tty, foreground group of its terminal, name) from /proc, or None."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    name, rest = raw[raw.index("(") + 1:raw.rindex(")")], raw[raw.rindex(")") + 2:].split()
    try:
        return int(rest[1]), int(rest[2]), int(rest[3]), int(rest[4]), int(rest[5]), name
    except (IndexError, ValueError):
        return None


def processes():
    """{pid: stat_of(pid)} of every process this service can see."""
    out = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            facts = stat_of(int(entry))
            if facts is not None:
                out[int(entry)] = facts
    return out


def below(pid, table):
    """pid and every process started under it."""
    children = {}
    for child, facts in table.items():
        children.setdefault(facts[0], []).append(child)
    found, todo = [], [pid]
    while todo and len(found) < 5000:
        one = todo.pop()
        if one in table and one not in found:
            found.append(one)
            todo.extend(children.get(one, ()))
    return found


def program_of(pid, table):
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe")).removesuffix(" (deleted)")
    except OSError:
        return table.get(pid, (0, 0, 0, 0, 0, ""))[5]


def environ(pid):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    return dict(item.split("=", 1) for item in raw.decode("utf-8", "replace").split("\0") if "=" in item)


def settings(paths, pattern):
    """The last setting a pattern finds on a line that is no comment, reading the files in order."""
    last = None
    for path in paths:
        try:
            text = Path(path).read_text(errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            found = pattern.search(line)
            if found:
                last = found.group(1).lower()
    return last


def bash_version(pid):
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
        done = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=2, env={"LC_ALL": "C"},
                              stdin=subprocess.DEVNULL)
        found = re.search(r"version (\d+)\.(\d+)", done.stdout)
        return (int(found.group(1)), int(found.group(2))) if found else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def bash_brackets(pid):
    """Whether readline in this bash puts a paste in brackets: (yes or no, why)."""
    env = environ(pid)
    home = Path(env.get("HOME") or str(Path.home()))
    inputrc = Path(env["INPUTRC"]) if env.get("INPUTRC") else home / ".inputrc"
    files = []
    if not inputrc.exists() or re.search(r"^\s*\$include\s+/etc/inputrc", _read(inputrc), re.M):
        files.append(Path("/etc/inputrc"))
    files += [inputrc, Path("/etc/bash.bashrc"), Path("/etc/bash/bashrc"), home / ".bashrc"]
    said = settings(files, BRACKET_SETTING)
    if said is not None:
        return said == "on", f"enable-bracketed-paste {said}"
    version = bash_version(pid)
    if version is None:
        return None, "bash, version not known"
    return version >= (5, 1), f"bash {version[0]}.{version[1]} " + ("has it on by default" if version >= (5, 1) else
                                                                    "has it off by default")


def zsh_brackets(pid):
    env = environ(pid)
    home = Path(env.get("ZDOTDIR") or env.get("HOME") or str(Path.home()))
    files = [Path("/etc/zsh/zshenv"), Path("/etc/zshenv"), home / ".zshenv", Path("/etc/zsh/zshrc"), Path("/etc/zshrc"),
             home / ".zshrc"]
    for path in files:
        if ZSH_OFF.search(_read(path)):
            return False, f"zle_bracketed_paste is unset in {path}"
    return True, "zsh has it on by default"


def _read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def foreground(pid, name, table):
    """Whether what runs in the foreground of a terminal puts a paste in brackets: (yes, no or None, why)."""
    if name == "bash":
        return bash_brackets(pid)
    if name == "zsh":
        return zsh_brackets(pid)
    if name == "fish":
        return True, "fish"
    if name in NO_BRACKETS:
        return False, f"{name} has no bracketed paste"
    return None, name


def brackets(pid, table=None):
    """Whether the terminals of a terminal program (its process and every one under it) put a paste in brackets:
    (True, False or None, [what runs in the foreground of each], why)."""
    table = processes() if table is None else table
    shells = [p for p in below(pid, table) if table[p][2] == p and table[p][3] and p != pid]     # leaders of a terminal
    seen = []
    for leader in shells:
        group = table[leader][4]
        front = group if group in table else next((p for p, f in table.items() if f[1] == group), leader)
        seen.append(front)
    if not seen:
        return None, [], "no terminal of it was found"
    verdicts = [(program_of(p, table), *foreground(p, program_of(p, table), table)) for p in dict.fromkeys(seen)]
    states = {v[1] for v in verdicts}
    names = [v[0] for v in verdicts]
    if len(states) == 1:
        state = states.pop()
        return state, names, "; ".join(v[2] for v in verdicts)
    return None, names, "its terminals do not agree"
