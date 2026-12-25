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
refused (NO_BRACKETED_PASTE) unless `force`. What runs in the foreground of the terminal's terminals is looked at (/proc),
and the start-up files it read for how it was started (bash: --norc, --noprofile, --rcfile, login, INPUTRC; zsh: -f, -d,
login, ZDOTDIR), following literal sources and readline's $include:
  - an "off" anywhere in them (readline's enable-bracketed-paste with any value but on/1/nothing; zsh's
    zle_bracketed_paste unset), or bash --noediting, sh, dash, ksh, tcsh: off, refused;
  - "on" only where no start-up command of the shell's own ran at all and readline's files or the default (bash 5.1 on,
    zsh, fish) say so: any command may take the protection away unseen (set +o emacs, a return before a bind, …);
  - anything else: "unknown", not refused.
A reading of files cannot know what a running shell was told since; "off" is the only verdict that refuses.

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
PIECES_IDLE = 5.0                    # a program that took no piece of a long text for this long gave up on it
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
class BashSetting:
    """readline's `enable-bracketed-paste VALUE`: on for "on", "1" or nothing (any case), off for any other value (readline's
    own rule for booleans): group(1) "on" or "off"."""
    PATTERN = re.compile(r"enable-bracketed-paste(?:[ \t]+([^\s'\"]*))?", re.I)

    def search(self, line):
        found = self.PATTERN.search(line)
        if not found:
            return None
        value = "on" if (found.group(1) or "").lower() in ("", "on", "1") else "off"
        return type("Found", (), {"group": staticmethod(lambda n: value)})()


BRACKET_SETTING = BashSetting()
RUNS_TEXT = re.compile(r"(?:^|[\s;&|(])eval\b|<\(")
INPUTRC_SET = re.compile(r"(?:^|[\s;&|(])(?:export\s+|declare\s+-x\s+|typeset\s+-x\s+)?INPUTRC=(\"[^\"]*\"|'[^']*'|[^\s;&|)]*)")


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
        self.sending = {}                           # (requestor window, property) -> a long text going out in pieces (INCR)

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

    def owns(self, selection=None):
        """Whether the feed still owns all its selections (or the one named: "CLIPBOARD", "PRIMARY")."""
        if self.gone.is_set():
            return False
        return self.atoms[selection] not in self.lost if selection else not self.lost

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
                for key, sending in list(self.sending.items()):        # a program that gave up on a long text
                    if time.monotonic() - sending["touched"] > PIECES_IDLE:
                        del self.sending[key]
                self.over()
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
            # No new request is answered with the text from now on; one that was accepted in pieces is still finished
            # (Codex on pull request 62)
            self.lost[event.atom] = time.monotonic()
            self.over()
            self.read.set()                         # (so the paste looks again at once)
        elif event.type == X.SelectionRequest and event.owner.id == self.window.id:
            self.request(event)
        elif event.type == X.PropertyNotify and event.state == X.PropertyDelete and \
                (event.window.id, event.atom) in self.sending:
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
                        # Each request in pieces on its own: a program may ask for two at once, on two properties of one
                        # window (Codex on pull request 62)
                        requestor.change_attributes(event_mask=X.PropertyChangeMask)
                        self.sending[(requestor.id, prop)] = {"kind": kind, "data": data, "at": 0, "target": target,
                                                              "selection": event.selection, "ended": False,
                                                              "touched": time.monotonic()}
                        requestor.change_property(prop, a["INCR"], 32, [len(data)])
                    else:
                        requestor.change_property(prop, kind, 8, data)
                        self.handed(target, requestor.id, event.selection)
        self.d.send_event(requestor, protocol.event.SelectionNotify(
            time=event.time, requestor=requestor, selection=event.selection, target=target, property=answered),
            event_mask=0)
        self.d.flush()

    def over(self):
        """Nothing is left to do once every selection went to somebody else and no long text is still going out."""
        if all(s in self.lost for s in self.selections) and not self.sending:
            self.gone.set()

    def handed(self, target, requestor, selection):
        """A text went out whole: when, as what, to which window, of which selection."""
        self.reads.append((time.monotonic(), target, requestor, selection))
        if self.reads[-1][0] >= self.armed:
            self.read.set()

    def piece(self, requestor, prop):
        """The program took the last piece of a long text (it deleted the property): the next one, then an empty one; once
        that is taken too it has all of it."""
        sending = self.sending.get((requestor.id, prop))
        if sending is None:
            return
        if sending["ended"]:
            del self.sending[(requestor.id, prop)]
            self.handed(sending["target"], requestor.id, sending["selection"])
            return
        part = sending["data"][sending["at"]:sending["at"] + CHUNK]
        sending["at"] += len(part)
        sending["touched"] = time.monotonic()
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
        self.atoms = {"CLIPBOARD": self.d.intern_atom("CLIPBOARD"), "PRIMARY": 1}

    def owner(self, selection="CLIPBOARD"):
        return getattr(self.d.get_selection_owner(self.atoms[selection]), "id", 0)

    def pid_of(self, wid):
        """The process of the client that made a window (X-Resource), or None where the screen cannot say."""
        try:
            from Xlib.ext import res
            if not self.d.has_extension(res.extname):
                return None
            answer = self.d.res_query_client_ids([{"client": wid, "mask": res.LocalClientPIDMask}])
            for one in answer.ids:
                if one.spec.mask & res.LocalClientPIDMask and one.value:
                    return int(one.value[0])
        except Exception:  # noqa: BLE001 - gone, or not to be asked
            return None
        return None

    def settled(self, ours, same, selection="CLIPBOARD"):
        """The owner of a selection once it stood still for SETTLE (LONGEST at most), starting from `ours`; whoever takes
        it meanwhile must hold the same text (`same()`), else None."""
        expected, still, end = ours, time.monotonic(), time.monotonic() + self.LONGEST
        while True:
            now = self.owner(selection)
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


def keep(name, auth, text, which="clipboard", *, expected=None):
    """Transfer to a provable persistent owner. Where ownership cannot be
    attributed, keep an existing feed offer or make one for a direct set."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DISPLAY": name, "LC_ALL": "C.UTF-8",
           **({"XAUTHORITY": auth} if auth else {})}
    # xclip normally forks. Its parent's exit leaves a window in which a delayed
    # child can take CLIPBOARD *after* the next paste has acquired clip_lock.
    # Run the owner itself and wait for X to acknowledge it while still locked.
    look, proc, published = None, None, False
    try:
        look = Look(name, auth)
        selection = which.upper()
        previous = look.owner(selection)
        if expected is not None and previous != expected:
            return False
        from Xlib.ext import res
        if not (shutil.which("xclip") and hasattr(os, "memfd_create") and look.d.has_extension(res.extname)):
            if expected is not None:
                return False
            offer = Offer(name, auth, text, (selection,)).own()
            return look.owner(selection) == offer.window.id
        # A stuck child cannot block the lock on a pipe write. No clipboard
        # data is written to a filesystem path or put on the command line.
        with os.fdopen(os.memfd_create("selection"), "w+b") as data:
            data.write(text.encode())
            data.seek(0)
            if expected is not None and look.owner(selection) != expected:
                return False
            proc = subprocess.Popen(["xclip", "-quiet", "-selection", which, "-i"], env=env, stdin=data,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 3
        while proc.poll() is None and time.monotonic() < deadline:
            current = look.owner(selection)
            if current and current != previous:
                if look.pid_of(current) != proc.pid:
                    return False
                threading.Thread(target=proc.wait, daemon=True).start()
                published = True
                return True
            time.sleep(0.005)
        return False
    except Exception:  # noqa: BLE001 - the display or the transfer may have gone away
        return False
    finally:
        if look is not None:
            look.close()
        if proc is not None and not published and proc.poll() is None:
            proc.kill()
            proc.wait()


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
    """A process's environment as it started, or None when it cannot be read."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    return dict(item.split("=", 1) for item in raw.decode("utf-8", "replace").split("\0") if "=" in item)


def cmdline(pid):
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0")[:-1]]


def _read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


# What sets a shell's bracketed paste, and what makes a later line depend on something
# A shell line's own blocks: words that open and close one, counted outside quotes (an `if …; fi` on one line is closed
# on it). A setting counts as run only on a line that is nothing but that one command, outside every block.
OPEN_WORDS, CLOSE_WORDS = {"if", "case", "for", "while", "until", "select", "{"}, {"fi", "esac", "done", "}"}
QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
PLAIN = {"bash": re.compile(r"\s*(?:builtin\s+)?bind\s+(['\"])[^'\"]*\1\s*"),
         "zsh": re.compile(r"\s*(?:typeset\s+-g\s+)?zle_bracketed_paste=\([^;&|()]*\)\s*")}
PLAIN_SOURCE = re.compile(r"\s*(?:\.|source)\s+(\"[^\"]+\"|'[^']+'|[^\s;&|()]+)\s*")


def blocks(line):
    """How many blocks a shell line opens, less how many it closes."""
    words = re.split(r"[\s;&|()]+", QUOTED.sub(" ", line.split(" #")[0]))
    return sum(w in OPEN_WORDS for w in words) - sum(w in CLOSE_WORDS for w in words)
SOURCE = re.compile(r"(?:^|[\s;&|({])(?:\.|source)\s+(\"[^\"]+\"|'[^']+'|[^\s;&|)]+)")
SYSTEM = ("/etc/", "/usr/share/")
SYSTEM_SCANNED = ("/etc/profile.d", "/etc/bash_completion.d", "/usr/share/bash-completion", "/etc/zsh")


def system_clean(mention):
    """Whether no file of the system's shell start-up folders says anything about bracketed paste or reads another
    readline file (`bind -f`): then what they source by a name only known when they run cannot change it."""
    cache = system_clean.__dict__.setdefault("seen", {})
    if mention.pattern in cache:
        return cache[mention.pattern]
    clean, count = True, 0
    for root in SYSTEM_SCANNED:
        for path in sorted(Path(root).rglob("*")) if Path(root).is_dir() else []:
            count += 1
            if count > 6000:
                clean = False
                break
            try:
                if path.is_file() and path.stat().st_size < 2 << 20:
                    text = path.read_text(errors="replace")
                    if mention.search(text) or re.search(r"\bbind\b[^\n]*\s-f\b", text):
                        clean = False
            except OSError:
                continue
    cache[mention.pattern] = clean
    return clean


class StartUp:
    """What a shell's start-up files say, in the order the shell reads them: each setting (on or off, and whether it is
    inside a condition), following `. FILE` / `source FILE` and readline's `$include`. `uncertain`: something was read that
    is only known when it runs (a file named by a variable, `bind -f`), so an "on" cannot be trusted."""

    def __init__(self, pattern, mention, env, home, plain=None):
        self.pattern, self.mention, self.env, self.home, self.plain = pattern, mention, env, home, plain
        self.found, self.uncertain, self.stack, self.reads = [], False, [], 0
        self.ran = []                               # shell start-up files read that hold any command at all

    def expand(self, word):
        word = word.strip("\"'")
        if word.startswith("~/"):
            word = str(self.home) + word[1:]
        for name in ("HOME", "ZDOTDIR"):
            value = str(self.home) if name == "HOME" else self.env.get(name) or str(self.home)
            word = word.replace("${%s}" % name, value).replace("$" + name, value)
        return word

    def read(self, path, conditional=False, depth=0, inputrc=False):
        """Read a file as the shell runs it: each time it is sourced (a file sourced twice runs twice, Codex on pull request
        62); only a file that sources itself, again inside itself, is not followed. Too deep, or too many, is uncertain."""
        path = Path(path)
        if not path.is_file():
            return
        if str(path) in self.stack:
            return                                  # it sources itself: the shell would go round, nothing new is said
        if depth > 6 or self.reads >= 300:
            self.uncertain = True
            return
        self.reads += 1
        self.stack.append(str(path))
        try:
            self.lines(path, conditional, depth, inputrc)
        finally:
            self.stack.pop()

    def lines(self, path, conditional, depth, inputrc):
        nesting = 0
        for line in _read(path).splitlines():
            bare = line.strip()
            if not bare or bare.startswith("#"):
                continue
            if not inputrc and str(path) not in self.ran:
                self.ran.append(str(path))
            if inputrc:
                if bare.startswith("$if"):
                    nesting += 1
                elif bare.startswith("$endif"):
                    nesting = max(0, nesting - 1)
                elif bare.startswith("$include"):
                    target = self.expand(bare.split(None, 1)[1] if " " in bare else "")
                    if target.startswith("/"):
                        self.read(target, conditional or nesting > 0, depth + 1, True)
                    else:                           # readline takes it from where it is run: not known here
                        self.uncertain = True
            elif re.search(r"\bbind\b[^\n]*\s-f\b", line) or RUNS_TEXT.search(QUOTED.sub(" ", line)):
                # It reads another readline file, or runs text only known when it runs (eval, source <(…))
                self.uncertain = True
            if not inputrc:
                changed = INPUTRC_SET.search(line)
                if changed:
                    # Readline reads the file INPUTRC names when it starts, which may be after this line (Codex on pull
                    # request 62): what the file said before cannot be trusted any more; what the new one says off counts
                    self.uncertain = True
                    target = self.expand(changed.group(1))
                    if target.startswith("/") and not any(c in target for c in "$`*?"):
                        self.read(target, True, depth + 1, True)
            # Inside a condition, a loop or a function (also one on this very line: `if false; then bind …; fi`), or not
            # the line's only command: it may not have run (Codex on pull request 62)
            inside = conditional or nesting > 0 or (not inputrc and not (self.plain and self.plain.fullmatch(line)))
            setting = self.pattern.search(line)
            if setting:
                self.found.append((setting.group(1).lower(), inside))
            if not inputrc:
                for word in SOURCE.findall(line):
                    target = self.expand(word)
                    if any(c in target for c in "$`*?"):
                        # Named only when it runs: fine where the system's own start-up files do it and none of them
                        # touches bracketed paste; anywhere else nothing it may say can be ruled out
                        if not (str(path).startswith(SYSTEM) and system_clean(self.mention)):
                            self.uncertain = True
                    elif not target.startswith("/"):
                        # The shell looks for it from its working directory (a name alone also through PATH): where that
                        # was when it started is not known here (Codex on pull request 62)
                        self.uncertain = True
                    else:
                        alone = not conditional and nesting == 0 and PLAIN_SOURCE.fullmatch(line) is not None
                        self.read(target, not alone, depth + 1)
                nesting = max(0, nesting + blocks(line))

    def state(self, default):
        """True, False or None from the default and what was found. An "off" anywhere in what the shell may read wins over
        every "on", wherever each one is: whether a later "on" runs (after a `return`, an `exit`, in a function, under a
        condition) is not for a reading of the files to say (Codex on pull request 62, five times), and refusing is the
        safe side (`force` pastes anyway). Without any "off": unknown when something may not have been seen or any shell
        start-up command ran, else on where readline's own files or the default say so. "On" is therefore rare (a shell
        started with --norc, or with start-up files that hold only comments); unknown is not refused."""
        if any(value == "off" for value, _ in self.found):
            return False
        # Any command in a shell start-up file may take the protection away in a way no reading of it sees (`set +o
        # emacs` turns line editing off, Codex on pull request 62; and so on): "on" only where none ran at all
        if self.uncertain or self.ran:
            return None
        if any(value == "on" and not inside for value, inside in self.found):
            return True
        return None if default is not True and self.found else default


def bash_version(pid):
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
        done = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=2, env={"LC_ALL": "C"},
                              stdin=subprocess.DEVNULL)
        found = re.search(r"version (\d+)\.(\d+)", done.stdout)
        return (int(found.group(1)), int(found.group(2))) if found else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def bash_flags(argv):
    """{"login", "norc", "noprofile", "rcfile", "noediting", "posix", "other"} of a bash command line. Only the options that
    say which start-up files it reads are known here; every other word (+o emacs turns line editing off, Codex on pull
    request 62; -o …, -c, a script, …) is in "other", and makes the answer unknown."""
    flags = {"login": bool(argv) and argv[0].startswith("-"), "norc": False, "noprofile": False, "rcfile": None,
             "noediting": False, "posix": bool(argv) and os.path.basename(argv[0]).lstrip("-") == "sh", "other": []}
    args, at = argv[1:], 0
    while at < len(args):
        word = args[at]
        if word == "--login":
            flags["login"] = True
        elif word in ("--norc", "--noprofile", "--noediting"):
            flags[word[2:]] = True
        elif word in ("--rcfile", "--init-file") and at + 1 < len(args):
            at += 1
            flags["rcfile"] = args[at]
        elif word == "--" and at == len(args) - 1:
            pass
        elif len(word) > 1 and word[0] == "-" and word[1] != "-" and set(word[1:]) <= {"i", "l"}:
            flags["login"] |= "l" in word
        else:
            flags["other"].append(word)
        at += 1
    return flags


def bash_brackets(pid):
    """Whether readline in this bash puts a paste in brackets: (yes, no or None, why). The files are the ones this bash
    read for the way it was started (Codex on pull request 62: `bash --norc` never read ~/.bashrc)."""
    env, argv = environ(pid), cmdline(pid)
    if env is None or not argv:
        return None, "its environment or command line cannot be read"
    home = Path(env.get("HOME") or str(Path.home()))
    if not home.is_absolute():
        return None, "its HOME is relative: where that was when it started is not known"
    flags = bash_flags(argv)
    if flags["noediting"]:
        return False, "bash --noediting has no line editing"
    if flags["posix"] or flags["other"]:
        return None, f"bash started as sh or with options not judged here ({' '.join(flags['other'][:4])})"
    if env.get("SHELLOPTS") or env.get("BASHOPTS"):
        return None, "bash inherited SHELLOPTS or BASHOPTS: options set before any start-up file"
    look = StartUp(BRACKET_SETTING, re.compile("enable-bracketed-paste"), env, home, PLAIN["bash"])
    # readline's own file first (bind in the start-up files comes after it: bind reads it before it changes anything).
    # INPUTRC set: that file only (readline falls back to /etc/inputrc only when INPUTRC is not set), with its ~; a
    # relative one is looked for from where the shell was when it started, which is not known (Codex on pull request 62)
    if env.get("INPUTRC"):
        named = look.expand(env["INPUTRC"]) if env["INPUTRC"].startswith("~/") else env["INPUTRC"]
        if os.path.isabs(named):
            look.read(named, inputrc=True)
        else:
            look.uncertain = True
    else:
        own = home / ".inputrc"
        look.read(own if own.is_file() and os.access(own, os.R_OK) else Path("/etc/inputrc"), inputrc=True)
    if flags["login"]:
        if not flags["noprofile"]:
            look.read("/etc/profile")
            first = next((p for p in (home / ".bash_profile", home / ".bash_login", home / ".profile") if p.is_file()), None)
            if first is not None:
                look.read(first)
    elif not flags["norc"]:
        look.read("/etc/bash.bashrc")
        rcfile = look.expand(flags["rcfile"]) if flags["rcfile"] is not None else str(home / ".bashrc")
        if os.path.isabs(rcfile):
            look.read(rcfile)
        else:                                   # --rcfile relative to where it started: not known
            look.uncertain = True
    version = bash_version(pid)
    default = None if version is None else version >= (5, 1)
    state = look.state(default)
    said = ", ".join(f"{v}{' (conditional)' if c else ''}" for v, c in look.found) or "nothing"
    return state, (f"bash {'.'.join(map(str, version)) if version else '?'}, "
                   f"{'login' if flags['login'] else 'norc' if flags['norc'] else 'interactive'}; start-up files say {said}"
                   + ("; some of it is only known when it runs" if look.uncertain else "")
                   + (f"; start-up commands ran ({', '.join(look.ran[:3])}), which may change line editing" if look.ran else ""))


ZSH_SETTING = re.compile(r"^\s*(?:(unset)\s+(?:-v\s+)?zle_bracketed_paste\b|(?:typeset\s+-g\s+)?zle_bracketed_paste=\(\s*\)()|"
                         r"(?:typeset\s+-g\s+)?zle_bracketed_paste=\((?=\s*\S))")


class ZshSetting:
    """ZSH_SETTING as StartUp wants it: group(1) "off" or "on"."""

    def search(self, line):
        found = ZSH_SETTING.search(line)
        if not found:
            return None
        value = "off" if found.group(1) is not None or found.group(2) is not None else "on"
        return type("Found", (), {"group": staticmethod(lambda n: value)})()


def zsh_brackets(pid):
    env, argv = environ(pid), cmdline(pid)
    if env is None or not argv:
        return None, "its environment or command line cannot be read"
    home = Path(env.get("HOME") or str(Path.home()))
    zdot = Path(env.get("ZDOTDIR") or str(home))
    if not (home.is_absolute() and zdot.is_absolute()):
        return None, "its HOME or ZDOTDIR is relative: where that was when it started is not known"
    known = {"--login", "--interactive", "--no-rcs", "--norcs", "--no-globalrcs", "--noglobalrcs"}
    other = [a for a in argv[1:] if not (a in known or len(a) > 1 and a[0] == "-" and a[1] != "-" and set(a[1:]) <= set("ilfd"))]
    if other:                                       # +Z, -o nozle, -c, a script …: not judged here
        return None, f"zsh started with options not judged here ({' '.join(other[:4])})"
    letters = "".join(a[1:] for a in argv[1:] if a.startswith("-") and not a.startswith("--"))
    login = bool(argv) and argv[0].startswith("-") or "l" in letters or "--login" in argv
    no_rcs = "f" in letters or "--no-rcs" in argv or "--norcs" in argv
    no_global = "d" in letters or "--no-globalrcs" in argv
    look = StartUp(ZshSetting(), re.compile("zle_bracketed_paste"), env, home, PLAIN["zsh"])
    look.read("/etc/zsh/zshenv")
    if not no_rcs:
        files = [zdot / ".zshenv"]
        if login:
            files += [*([] if no_global else [Path("/etc/zsh/zprofile")]), zdot / ".zprofile"]
        files += [*([] if no_global else [Path("/etc/zsh/zshrc")]), zdot / ".zshrc"]
        if login:
            files += [*([] if no_global else [Path("/etc/zsh/zlogin")]), zdot / ".zlogin"]
        for path in files:
            look.read(path)
    state = look.state(True)
    return state, "zsh, " + ("no rc files" if no_rcs else "rc files say " + (", ".join(v for v, _ in look.found) or "nothing")) + \
        ("; some of it is only known when it runs" if look.uncertain else "")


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
