#!/usr/bin/env python3
"""What is in a card and what is at a place of it, in words (2026-11-24, the user: the agent must know 「用户光标在那里，
注意力在那里，打开了什么文件 … 用户改动了什么，标记了什么」, also for 「侧栏的网页和打开的软件」).

Sources, none of which takes the focus, moves a pointer or changes a page:
  the X server          the window's title, the program, the windows of a program's own screen, the text last selected
                        there (PRIMARY)
  Chrome's own files    a page's address and title (chrome_tabs.py), its zoom (the profile's Preferences)
  accessibility         elements with role, name, text, link and place, the focused field, a page's viewport and how far
                        it is scrolled: AT-SPI, asked by a process of its own (this file, --serve) with short timeouts,
                        so a program that does not answer holds up nothing else. A program in a screen of its own has
                        its own accessibility bus (card_host.py). A page has it when the agents' Chrome was started
                        with --force-renderer-accessibility and GNOME_ACCESSIBILITY=1 (its settings: RELEASE-NOTES);
                        otherwise "accessible" is false and the rest is what the other sources say.
The text of a password field is never read.

Every place is in the card's own pixels, which are a still's pixels, with the same place as fractions beside it.

Which of a program's accessible windows an X window is says neither of the two (2026-11-24, the review: of two pages with the
same title and size an agent that was handed the harmless one got the elements and the address of the user's bank, and its
click on an element of the one landed in the other). The feed tells the helper all the windows it knows of that program; one
of them is an accessible window only when exactly one can be meant: by title, size and place on the screen, or because it is
the one that has the keyboard. That is remembered (the accessible window's own name on the bus is never used twice), so it
is asked early, while a new window has the keyboard. What cannot be told apart is not accessible.
"""
import contextlib
import json
import math
import os
import re
import select
import subprocess
import sys
import threading
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

ASK = 2.5                 # seconds an answer may take
LONGEST = 8.0             # ...whatever is asked for
MOST_TEXT = 600
MOST_ELEMENTS = 1500
MOST_WORDS = 6000
LONG = 2000               # of a text longer than this only what is visible of it is asked for, word by word
WORD = re.compile("[^\\s\ufffc\u200b]+")
TAB_SAYS = re.compile(r" - [^-]{2,40} - [\d.,]+ ?[KMGT]?B$")     # a browser's tab after its page's title: how much memory that takes
WIDE = re.compile("[\u2e80-\u9fff\uac00-\ud7a3\uf900-\ufaff\uff00-\uff60\u3000-\u303f]+")
LABEL = 60                # a text no higher than this is a label: one or two lines
PIECE = 4                 # letters of a script without blanks are told this many at a time
SERVE_IDLE = 60.0         # what is known of a helper that ended is kept this long
IDLE, AGE = 5.0, 120.0    # the helper ends when nobody asked for IDLE seconds, and after AGE in any case: the bus keeps for
                          # it every change of every page, and it reads none of them (a megabyte a second on a busy page)
MOST_SELECTED = 4 << 20   # bytes of selected or copied text that are read
MEET = (0.8, 2.0)         # a new page's window is asked about this long after it came, and once more
SETTLED = 0.6             # a window has had the keyboard this long: its program knows that, too
READ = {"page", "words", "find", "reading"}    # what is read for somebody who acts by it: half of it is no answer
DEAF = 300.0              # a program without accessibility is not asked again by itself for this long
WONDER = (1.0, 5.0, 60.0) # a page whose address is not known is asked for it: again after, when it changed after, at last after
ROLES = {"push button": "button", "toggle button": "button", "entry": "textbox", "password text": "textbox",
         "text": "textbox", "terminal": "textbox", "spin button": "spinbutton", "check box": "checkbox",
         "radio button": "radio", "combo box": "combobox", "list item": "listitem", "list": "list", "link": "link",
         "heading": "heading", "image": "img", "icon": "img", "paragraph": "paragraph", "static": "text",
         "label": "text", "document web": "document", "document frame": "document", "table": "table",
         "table cell": "cell", "table row": "row", "column header": "columnheader", "row header": "rowheader",
         "menu item": "menuitem", "check menu item": "menuitemcheckbox", "radio menu item": "menuitemradio", "menu": "menu", "menu bar": "menubar",
         "page tab": "tab", "page tab list": "tablist", "tool bar": "toolbar", "slider": "slider",
         "scroll bar": "scrollbar", "progress bar": "progressbar", "tree item": "treeitem", "tree": "tree",
         "dialog": "dialog", "alert": "alert", "embedded": "application", "frame": "window", "section": "group", "panel": "group", "filler": "group",
         "form": "form", "article": "article", "landmark": "region", "separator": "separator", "video": "video"}
# What a person means by "this" when they point at a part of it
WHOLE = {"button", "link", "checkbox", "radio", "combobox", "listitem", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "cell",
         "textbox", "spinbutton", "dateeditor", "slider", "img", "heading", "treeitem", "columnheader", "rowheader", "video"}
# Of these, the ones whose identity says all of what a press on them does, wherever on them it lands (same_at): a textbox's
# caret, a slider's value, a picture's spot, a list's row with buttons in it depend on the place, and go by the pictures
# (Codex review screens2, 8).
ACTED_WHOLE = {"button", "link", "checkbox", "radio", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "treeitem",
               "columnheader", "rowheader"}
# What a field to choose in opens, and what stands in that
LISTS = {"menu", "popup menu", "list", "list box"}
ENTRIES = {"menu item", "check menu item", "radio menu item", "list item"}
TICKS = {"check box", "radio button", "toggle button", "switch"}
VALUE, COMPONENT, ACTION = "org.a11y.atspi.Value", "org.a11y.atspi.Component", "org.a11y.atspi.Action"
# Kinds of things as the bus names them: what is filled in, what is pressed, and what else has a name of its own
FILLED = ("ENTRY", "PASSWORD_TEXT", "COMBO_BOX", "CHECK_BOX", "RADIO_BUTTON", "SPIN_BUTTON", "SLIDER", "DATE_EDITOR", "SWITCH")
PRESSED = (*FILLED, "PUSH_BUTTON", "TOGGLE_BUTTON", "LINK", "PAGE_TAB", "TREE_ITEM", "MENU_ITEM", "CHECK_MENU_ITEM", "RADIO_MENU_ITEM")
NAMED = ("HEADING", "LIST_ITEM", "TABLE_CELL", "COLUMN_HEADER", "ROW_HEADER", "TABLE_COLUMN_HEADER", "TABLE_ROW_HEADER", "IMAGE", "LABEL")
MOST_FOUND = 60           # things of one name that are told of
# What is written in a page (reading()): its words, and what stands in its fields, buttons and pictures
FIELDS = ("entry", "combo box", "spin button", "date editor")
WRITTEN = ("STATIC", "PUSH_BUTTON", "TOGGLE_BUTTON", "CHECK_BOX", "RADIO_BUTTON", "SWITCH", "IMAGE", "ENTRY", "COMBO_BOX", "SPIN_BUTTON", "DATE_EDITOR")
SPOTS = {"table row": "row", "table cell": "cell", "column header": "cell", "row header": "cell", "table column header": "cell",
         "table row header": "cell", "heading": "heading", **{kind: "field" for kind in (*FIELDS, "password text")}}
MOST_READ = 12000         # parts of a page
# A browser's own buttons and its address field, by the class their makers gave them: the same in every language it speaks
BAR = {"BackForwardButton": ("back", "forward"), "ReloadButton": ("reload",), "OmniboxViewViews": ("address",)}


# ---- in the feed ----------------------------------------------------------------------------------------------------
class Asker:
    """One helper process that speaks AT-SPI on one message bus; started when first asked, ended when long unused,
    killed and forgotten when it does not answer in time."""

    def __init__(self, bus):
        self.bus, self.lock, self.proc, self.used, self.number = bus, threading.Lock(), None, 0.0, 0

    def ask(self, seconds=ASK, deadline=None, **task):
        deadline = deadline if deadline is not None else (time.monotonic() + max(0.1, min(LONGEST, float(seconds))))
        left = deadline - time.monotonic()
        if left <= 0 or not self.lock.acquire(timeout=left):
            return {"accessible": False, "late": True}
        try:
            self.used = time.monotonic()
            for attempt in range(2):
                left = deadline - time.monotonic()
                if left <= 0:
                    return {"accessible": False, "late": True}
                if self.proc is None or self.proc.poll() is not None:
                    self.end()
                    self.start()
                left = deadline - time.monotonic()
                if left <= 0:
                    return {"accessible": False, "late": True}
                try:
                    self.number += 1
                    self.proc.stdin.write((json.dumps({**task, "seconds": max(0.05, left * 0.85), "id": self.number}) + "\n").encode())
                    self.proc.stdin.flush()
                    return self.read(max(0.02, deadline - time.monotonic()))
                except (OSError, ValueError, TimeoutError):
                    self.end()
                    if attempt == 0 and deadline - time.monotonic() > 0.15:
                        continue
                    return {"late": True}
                except BaseException:           # its answer would be taken for the next question's
                    self.end()
                    raise
            return {}
        finally:
            self.lock.release()

    def start(self):
        env = {k: v for k, v in os.environ.items() if k not in ("AT_SPI_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY",
                                                                "XAUTHORITY", "NO_AT_BRIDGE", "GTK_MODULES")}
        if self.bus:
            env["DBUS_SESSION_BUS_ADDRESS"] = self.bus
        self.proc = subprocess.Popen([sys.executable, "-I", "-B", os.path.realpath(__file__), "--serve"], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        threading.Thread(target=self.proc.wait, daemon=True).start()        # it ends by itself
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.rest, self.fresh = b"", True

    def read(self, seconds):
        deadline = time.monotonic() + seconds
        while True:
            while b"\n" not in self.rest:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                ready, _, _ = select.select([self.proc.stdout], [], [], left)
                if ready:
                    more = self.proc.stdout.read(1 << 16)
                    if not more:
                        raise OSError("ended")
                    self.rest += more
            line, self.rest = self.rest.split(b"\n", 1)
            answer = json.loads(line)
            if isinstance(answer, dict) and answer.pop("id", None) == self.number:
                self.fresh = False
                return answer

    def end(self):
        proc, self.proc = self.proc, None        # (it is ended from two sides: whoever asks, and when its card closes)
        if proc is not None:
            try:
                proc.kill()
                proc.wait(1)
            except (OSError, subprocess.SubprocessError):
                pass
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass


class About:
    def __init__(self, deck, stills, display_name, auth):
        self.deck, self.stills, self.display_name, self.auth = deck, stills, display_name, auth
        self.lock, self.askers = threading.Lock(), {}
        self.known = {}                         # X window -> (its frame, which accessible window it is)
        self.meeting, self.deaf = set(), {}     # programs that are being asked; those that say nothing, until when
        self.mute = {}                          # programs that did not answer in the longest time either, until when
        self.wondered = {}                      # card id -> (its window's title, how long after that it is asked again, when)
        self.loading_watch = set()              # card ids currently watched in the background while Chrome loads

    def asker(self, bus):
        with self.lock:
            for key in [k for k, a in self.askers.items() if time.monotonic() - a.used > SERVE_IDLE and not a.lock.locked()]:
                self.askers.pop(key).end()
            return self.askers.setdefault(bus or "", Asker(bus))

    def forget(self, card):
        """The card closed: whoever was asked about its own bus goes, too."""
        self.wondered.pop(card.id, None)
        bus, own = self.bus_of(card)
        if own:
            with self.lock:
                asker = self.askers.pop(bus, None)
            if asker is not None:
                threading.Thread(target=asker.end, daemon=True).start()

    def bus_of(self, card):
        """The message bus a card's program is on: a program of its own screen has its own."""
        if card.owner == "user" and isinstance(card.info.get("bus"), str):
            return card.info["bus"], True
        return os.environ.get("DBUS_SESSION_BUS_ADDRESS"), False

    def nudge_identify(self, card, rows, bus, deadline):
        """Disambiguate twin browser windows sharing title and size by temporarily nudging the X frame (#14)."""
        from agent_screens import open_display
        try:
            d, _ = open_display(self.display_name, self.auth)
        except Exception:  # noqa: BLE001
            return {}
        top_id = card.frame or card.wid
        orig = None
        try:
            root = d.screen().root
            win = d.create_resource_object("window", top_id)
            at = root.translate_coords(win, 0, 0)
            orig = (at.x, at.y)
            win.configure(x=at.x + 7, y=at.y + 5)
            d.sync()
            time.sleep(0.05)
            nudged_rows = [
                {**r, "box": [at.x + 7, at.y + 5, r["box"][2], r["box"][3]]} if r["wid"] == card.wid else r
                for r in rows
            ]
            return self.asker(bus).ask(deadline=deadline, pid=card.pid, size=list(card.size), wid=card.wid,
                                       siblings=nudged_rows, web=card.kind == "web", op="who")
        except Exception:  # noqa: BLE001
            return {}
        finally:
            if orig is not None:
                try:
                    d.create_resource_object("window", top_id).configure(x=orig[0], y=orig[1])
                    d.sync()
                except Exception:  # noqa: BLE001
                    pass
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass

    def look(self, card, seconds=ASK, deadline=None, **task):
        """Ask AT-SPI about a card; {} when it has nothing to say. What is read for somebody who acts by it and was not read to its end for want
        of time is read again with the longest time there is: on a computer that is busy a window is read slowly, and half of one passed for all
        of it (2026-12-24, while a model was being loaded beside it: "nothing opened", "not read to the end"; each cost the agent a step)."""
        found = self.look_once(card, seconds, deadline, **task)
        mute_key = getattr(card, "display", None) or getattr(card, "pid", None) or card.id
        if found.pop("late", False) and task.get("op") in READ and deadline is None and time.monotonic() > self.mute.get(mute_key, 0.0):
            began, again = time.monotonic(), self.look_once(card, LONGEST, None, **task)
            if again.pop("late", False) and not again.get("accessible"):
                self.mute[mute_key] = began + DEAF          # it does not answer at all: it is not waited for so long again
            found = again if again.get("accessible") else found
        return found

    def look_once(self, card, seconds, deadline, **task):
        deadline = deadline if deadline is not None else (time.monotonic() + max(0.1, min(LONGEST, float(seconds))))
        bus, own = self.bus_of(card)
        if not own and (card.display or not card.pid):
            return {}                       # a sandbox's or capability's own screen: no bus of it is known here
        if card.display:
            menus = []
            windows = inside(card.display, menus)
            return self.asker(bus).ask(seconds, deadline=deadline, pid=None if own else card.pid, size=list(card.size),
                                       windows=windows, menus=menus, web=card.kind == "web", **task)
        for _ in range(2):
            rows, since = self.siblings(card.pid), self.deck.active_since
            found = self.asker(bus).ask(seconds, deadline=deadline, pid=card.pid, size=list(card.size), wid=card.wid,
                                        siblings=rows, web=card.kind == "web", **task)
            if (not found.get("accessible") and card.kind == "web" and card.wid not in self.known and
                    sum(1 for r in rows if r["title"] == card.window_title and r["box"] == list(card.box)) > 1 and
                    deadline - time.monotonic() > 0.25):
                who = self.nudge_identify(card, rows, bus, deadline)
                self.learn(card.pid, who.get("windows"))
                if card.wid in self.known:
                    rows = self.siblings(card.pid)
                    found = self.asker(bus).ask(seconds, deadline=deadline, pid=card.pid, size=list(card.size),
                                                wid=card.wid, siblings=rows, web=card.kind == "web", **task)
            if found.pop("by_keyboard", False):         # did it stay with the same window all that time?
                self.deck.fresh(card.id)
                if self.deck.active_since != since:
                    found = {}
                    continue
            break
        self.learn(card.pid, found.pop("windows", None))
        page = found.get("page")                # (of a place it only says that the place is in the page)
        if card.kind == "web" and isinstance(page, dict):
            changed = False
            loading = page.get("loading") if page.get("loading") in ("page", "rest") else None
            if self.deck.loading.get(card.id) != loading:
                self.deck.loading[card.id] = loading
                changed = True
            if loading:
                self.watch_loading(card.id)
            if own_address(page.get("url")):
                told = page["url"], card.window_title
                if self.deck.told.get(card.id) != told:
                    self.deck.told[card.id] = told
                    changed = True
            if changed:
                self.deck.dirty = True
                self.deck.poke()
        return found

    # ---- which accessible window an X window is ------------------------------------------------------------------------
    def siblings(self, pid):
        """All the windows of a program on the agent screen, with what tells them apart."""
        active = self.deck.active if time.monotonic() - self.deck.active_since > SETTLED else None
        rows = []
        for c in list(self.deck.cards.values()):
            if c.pid == pid and not c.display:
                known = self.known.get(c.wid)
                rows.append({"wid": c.wid, "title": c.window_title, "box": list(c.box), "active": c.wid == active,
                             **({"window": known[1]} if known and known[0] == c.frame else {})})
        return rows

    def learn(self, pid, windows):
        """Remember which accessible window an X window is, for as long as it is there."""
        if not isinstance(windows, dict):
            return
        there = {c.wid: c for c in list(self.deck.cards.values())}
        with self.lock:
            self.known = {wid: known for wid, known in self.known.items() if wid in there and there[wid].frame == known[0]}
            for wid, name in windows.items():
                card = there.get(int(wid))
                if card is not None and card.pid == pid:
                    self.known[card.wid] = (card.frame, name)

    def meet(self, card):
        """A page's window is new (it has the keyboard now, or no other is called the same): which accessible window it is
        is asked by itself, for later it may not be told apart any more."""
        if card.kind != "web" or card.display or not card.pid or self.bus_of(card)[1]:
            return
        with self.lock:
            if card.pid in self.meeting or time.monotonic() < self.deaf.get(card.pid, 0.0):
                return
            self.meeting.add(card.pid)
        threading.Thread(target=self.meet_all, args=(card.pid,), daemon=True).start()

    def meet_all(self, pid):
        try:
            for pause in MEET:
                time.sleep(pause)
                card = next((c for c in list(self.deck.cards.values()) if c.pid == pid and c.kind == "web" and
                             self.known.get(c.wid, (None,))[0] != c.frame), None)
                if card is None:
                    return
                if not self.look(card, seconds=1.5, op="who").get("any") and pause == MEET[-1]:
                    self.deaf[pid] = time.monotonic() + DEAF
        except Exception:  # noqa: BLE001 - asked again when somebody wants to know
            pass
        finally:
            with self.lock:
                self.meeting.discard(pid)

    # ---- where a page is ---------------------------------------------------------------------------------------------
    def address(self, card, seconds=1.0):
        """A page's address as it says it itself, or None."""
        if card.kind != "web":
            return None
        try:
            url = (self.look(card, seconds=seconds, op="where").get("page") or {}).get("url")
        except Exception:  # noqa: BLE001 - it does not say
            return None
        return url if own_address(url) else None

    def wonder(self, card):
        """A page of the user's whose address nobody knows (Chrome did not write it down): the page itself is asked, soon
        after it changed, and ever more rarely while it does not say."""
        now = time.monotonic()
        title, pause, since = self.wondered.get(card.id, (None, 0.0, -1e9))
        if now - since < (pause if title == card.window_title else min(pause, WONDER[1])) or \
                now < self.deaf.get(card.pid, 0.0):
            return
        self.wondered[card.id] = (card.window_title, min(WONDER[2], max(WONDER[0], pause * 2)), now)
        threading.Thread(target=self.address, args=(card,), daemon=True).start()

    def watch_loading(self, card_id, max_seconds=12.0):
        """Poll a loading web card briefly in the background so `card.loading` clears cleanly when the page finishes."""
        with self.lock:
            if card_id in self.loading_watch:
                return
            self.loading_watch.add(card_id)

        def poll():
            try:
                until = time.monotonic() + max_seconds
                while time.monotonic() < until and self.deck.loading.get(card_id) in ("page", "rest"):
                    time.sleep(0.35)
                    card = self.deck.cards.get(card_id) if hasattr(self.deck, "cards") else None
                    if card is None or card.kind != "web":
                        break
                    self.address(card, seconds=0.6)
            except Exception:  # noqa: BLE001
                pass
            finally:
                with self.lock:
                    self.loading_watch.discard(card_id)

        threading.Thread(target=poll, daemon=True).start()

    def base(self, card):
        width, height = card.size
        out = {"ok": True, "card": card.id, "kind": card.kind, "title": card.title, "window_title": card.window_title,
               "program": card.program, "size": [width, height], "scale": 1, "holder": card.holder, "at": time.time()}
        if card.url:
            out.update(url=card.url, url_from=card.url_from)
        return out

    def about(self, request):
        card = self.deck.find(request.get("card"))
        out = self.base(card)
        if card.display:
            windows = inside(card.display)
            if windows:
                out["windows"] = [{"title": w["title"], "box": w["box"], **({"active": True} if w["active"] else {})}
                                  for w in windows]
                out["title"] = next((w["title"] for w in windows if w["active"] and w["title"]), out["title"])
        found = self.look(card, op="about", program=card.pid) if request.get("deep") is not False else {}
        out["accessible"] = bool(found.get("accessible"))
        front = next((e for e in reversed(card.extras) if e.modal), None)
        if found.get("desktop"):
            out["dialog"] = {"where": "desktop"}
        elif front is not None:
            out["dialog"] = {"where": "window", "title": front.title or ""}
        opened = [c for c in list(self.deck.cards.values()) if c.opener == card.id]
        if opened:
            out["opened"] = [{"card": c.id, "title": c.title or c.program["name"]} for c in opened]
        page = found.get("page") or {}
        if card.kind == "web":
            zoom = self.zoom(card)
            if zoom:
                out["zoom"] = zoom
            if page.get("url") and page["url"].startswith(("http", "file", "about")):
                out.update(url=page["url"], url_from="accessibility")
            if page.get("title"):
                out["title"] = page["title"]
            if page.get("viewport"):
                x, y, w, h = page["viewport"]
                out["viewport"] = {"box": [x, y, w, h], "fraction": fraction((x, y, w, h), card.size),
                                   "device_scale": zoom or 1.0, "css": [round(w / (zoom or 1)), round(h / (zoom or 1))]}
            if page.get("scroll"):
                out["scroll"] = page["scroll"]
            if page.get("loading"):
                out["loading"] = page["loading"]
            tabs = found.get("tabs") or card.tabs           # the tab strip's, else Chrome's record (seconds behind)
            if tabs:
                out["tabs"] = tabs
        if found.get("focused"):
            out["focused"] = with_fraction(found["focused"], card.size)
        selection = self.selection(card)
        if selection:
            out["selection"] = selection
        return out

    def at(self, request):
        if request.get("still"):
            return self.at_still(request)
        card = self.deck.find(request.get("card"))
        x, y = place(request, card.size)
        out = {**self.base(card), "point": [round(x, 1), round(y, 1)],
               "fraction": [round(x / card.size[0], 5), round(y / card.size[1], 5)]}
        found = self.look(card, op="at", point=[x, y], seconds=seconds_of(request, 1.2))
        out["accessible"] = bool(found.get("accessible"))
        if found.get("element"):
            out["element"] = with_fraction(found["element"], card.size)
        for key in ("text", "word", "whole", "window", "page"):
            if found.get(key):
                out[key] = found[key]
        return out

    # ---- a frozen page -------------------------------------------------------------------------------------------
    def snapshot(self, card):
        """What is on a card now: kept with a still, so that a mark made on it later is told about that moment."""
        found = self.look(card, seconds=5.0, op="page", words=True)
        page = found.get("page") or {}
        return {"elements": found.get("elements") or [], "accessible": bool(found.get("accessible")),
                "words": found.get("words") or [], "url": page["url"] if own_address(page.get("url")) else card.url,
                "title": card.title, "viewport": page.get("viewport"), "beyond": found.get("beyond"), "loading": page.get("loading"),
                "scroll": page.get("scroll"), "truncated": bool(found.get("truncated"))}

    # set by the feed: a window's own pixels now
    eye = staticmethod(lambda card: None)

    def frozen(self, request):
        """(the still, what is on it)"""
        from card_view import alike
        from cards import Refused
        still = self.stills.find(request.get("still"))
        page = still.page
        if page is None:                    # not asked for when it was taken: told only while the window shows the same
            card = self.deck.find(still.card)
            page, now = self.snapshot(card), self.eye(card)
            if now is None or not alike(still.image, now):
                raise Refused("CHANGED", "窗口里已经不是定格时的内容了，说不出当时有什么", still=still.id)
            self.stills.describe(still, page)
        return still, page

    def at_still(self, request):
        still, page = self.frozen(request)
        size = still.size
        x, y = place(request, size)
        out = {"ok": True, "still": still.id, "card": still.card, "size": list(size), "scale": 1, "point": [round(x, 1), round(y, 1)],
               "fraction": [round(x / size[0], 5), round(y / size[1], 5)], "accessible": page["accessible"]}
        element, text = element_at(page["elements"], x, y)
        if element:
            out["element"] = with_fraction(element, size)
            if element.get("page"):
                out["page"] = True
        line, word = line_at(page["words"], x, y)
        if line:
            out.update(text=line, word=word, **({"whole": text} if text and text != line else {}))
        elif text:
            out["text"] = text
        return out

    def words(self, request):
        """What is written on a card (or in a part of it), word by word, with where each one is."""
        box = box_of(request)
        if request.get("still"):
            still, page = self.frozen(request)
            words, size, accessible, ident = page["words"], still.size, page["accessible"], \
                {"still": still.id, "card": still.card, "truncated": page["truncated"]}
        else:
            card = self.deck.find(request.get("card"))
            found = self.look(card, seconds=4.0, op="words")
            words, size, accessible, ident = found.get("words") or [], card.size, bool(found.get("accessible")), \
                {"card": card.id, "truncated": bool(found.get("truncated"))}
        return {"ok": True, **ident, "size": list(size), "scale": 1, "accessible": accessible,
                "words": [{"text": w["text"], "box": w["box"], "fraction": fraction(w["box"], size),
                           **({"page": True} if w.get("page") else {})}
                          for w in words if box is None or overlaps(w["box"], box)]}

    def reading(self, request):
        """All that is written in a page, line by line, also what does not show; "shown": the first and the last line that do."""
        card = self.deck.find(request.get("card"))
        found = self.look(card, seconds=4.0, op="reading") if card.kind == "web" else {}
        return {"ok": True, "card": card.id, "accessible": bool(found.get("accessible")), "lines": found.get("lines") or [],
                **{key: found[key] for key in ("shown", "truncated") if found.get(key)}}

    def elements(self, request):
        """Everything on a card (or a still) that can be read or acted on: role, name, text, link, place, how to find it
        again. What an agent that was handed a window reads, and where it clicks. Of a browser's window "page" says what
        is in the page: the browser's own controls, also hidden ones, may lie where the page does."""
        box = box_of(request)
        if request.get("still"):
            still, page = self.frozen(request)
            rows, size, accessible, ident = page["elements"], still.size, page["accessible"], \
                {"still": still.id, "card": still.card, "truncated": page["truncated"], **{k: page[k] for k in ("beyond", "loading") if page.get(k)}}
        else:
            card = self.deck.find(request.get("card"))
            found = self.look(card, seconds=3.0, op="page", anew=bool(request.get("anew")) and card.holder["who"] == "agent")
            loading = (found.get("page") or {}).get("loading")
            rows, size, accessible, ident = found.get("elements") or [], card.size, bool(found.get("accessible")), \
                {"card": card.id, "truncated": bool(found.get("truncated")), **({"loading": loading} if loading else {})}
        rows = [r for r in rows if r.get("box") and (box is None or overlaps(r["box"], box))]
        return {"ok": True, **ident, "size": list(size), "scale": 1, "accessible": accessible,
                "elements": [with_fraction({k: v for k, v in r.items() if k != "depth"}, size) for r in rows]}

    def spot(self, card, selector):
        """Where the element with this selector, or this path (atspi_path, for what has no selector), is now: (the middle of what of
        it is visible, whether it is part of a page)."""
        from cards import Refused
        found = self.look(card, seconds=2.5, op="page", target=selector)
        if not found.get("accessible"):
            raise Refused("NOT_ACCESSIBLE", "这个窗口说不出里面有什么，用位置来操作")
        rows = [r for r in found.get("elements") or [] if r.get("selector") == selector and r.get("box")]
        if found.get("hidden"):
            raise Refused("SCROLLED_AWAY", "这个元素没有显示出来，先滚动到它", selector=selector)
        if not rows and found.get("truncated"):
            raise Refused("INCOMPLETE_VIEW", "页面控件未读完，请重新查看目标区域后操作", selector=selector)
        if not rows:
            raise Refused("NO_ELEMENT", "现在窗口里没有这个元素", selector=selector)
        if "over" in found:
            raise Refused("COVERED", "有别的东西盖在它上面", selector=selector, over=found["over"])
        page = bool(rows[0].get("page"))
        if found.get("spot"):
            return tuple(found["spot"]), page
        x, y, w, h = rows[0]["box"]
        # (what is the browser's own, a tab of its strip, lies beside the page: cut off by it, it was never "in view", 2026-12-24)
        bounds = (found.get("page") or {}).get("viewport") if page or card.kind != "web" else None
        bounds = bounds or [0, 0, *card.size]
        x0, y0 = max(x, bounds[0]), max(y, bounds[1])
        x1, y1 = min(x + w, bounds[0] + bounds[2]), min(y + h, bounds[1] + bounds[3])
        if x1 <= x0 or y1 <= y0:
            raise Refused("SCROLLED_AWAY", "这个元素没有显示出来，先滚动到它", selector=selector)
        return ((x0 + x1) / 2, (y0 + y1) / 2), page

    def find(self, request):
        """What of a page is called so ("named"), or is found so ("selector"), wherever in it it lies: of what is scrolled away
        elements() does not tell. With `path`, by which bring() and choose() know it."""
        card = self.deck.find(request.get("card"))
        found = self.look(card, seconds=3.0, op="find", named=request.get("named"), selector=request.get("selector"))
        return {"ok": True, "card": card.id, "accessible": bool(found.get("accessible")), "truncated": bool(found.get("truncated")),
                "elements": [with_fraction(e, card.size) for e in found.get("elements") or []]}

    def bring(self, card, request):
        """Brings a part of a page into view: (where it is, what is told of it)."""
        from cards import Refused
        found = self.look(card, seconds=3.0, op="bring", path=request.get("path"))
        element = found.get("element")
        if not element:
            raise Refused("NO_ELEMENT", "现在窗口里没有这个元素")
        if not found.get("shown"):
            raise Refused("SCROLLED_AWAY", "页面没有把这个元素滚到眼前", name=element.get("name"))
        return element["box"], {"element": with_fraction(element, card.size)}

    def choose(self, card, request):
        """Chooses in a field of a page what it offers: (where the field is, what is told of it)."""
        from cards import Refused
        found = self.look(card, seconds=3.0, op="choose", path=request.get("path"), name=request.get("name"))
        if not found.get("element"):
            raise Refused("NO_ELEMENT", "现在窗口里没有这个元素")
        if not found.get("chosen"):
            raise Refused("NOT_OFFERED", "这个列表现在选不了它", name=request.get("name"))
        return found["element"].get("box"), {"element": with_fraction(found["element"], card.size)}

    def leave(self, card, request):
        """The keyboard goes out of the field of a page it is in, as with a click beside it: a list that is open there shuts. No key does that:
        Escape shuts the dialog around it as well, with all that was filled in there (2026-12-24). `dialog`: it is in one."""
        from cards import Refused
        found = self.look(card, seconds=2.0, op="leave")
        if not found.get("left"):
            raise Refused("NO_ELEMENT", "现在没有办法把键盘从这个框里移开")
        return None, {"dialog": bool(found.get("dialog"))}

    def bar(self, card, what):
        """Has the browser do what its own bar is for (Tree.press): whether it did. Not where it does not say what it has."""
        from cards import Refused
        found = self.look(card, seconds=1.5, op="press", what=what)
        if found.get("able") is False:
            raise Refused("NOTHING_THERE", "这个方向上没有页面", what=what)
        return bool(found.get("done"))

    def same_at(self, card, page, x, y, at=None, seconds=1.0, deadline=None):
        """What `page` says about the place `(x, y)` compared to what is under `(x, y)` or `at` now:
          True   this is the same whole control (a button, a link, a tab): safe to act there
          False  the control (or page, or frame) changed or went away
          None   say only by pixels: no accessibility, or not a whole control whose identity says enough (#3)."""
        was, _ = element_at(page["elements"], x, y)
        rem = seconds if deadline is None else max(0.0, deadline - time.monotonic())
        if was is None or rem <= 0.05:
            return None
        now = self.look(card, op="at", point=list(at or (x, y)), seconds=rem, deadline=deadline).get("element")
        if not now:
            return None
        same = self.same_thing(was, now)
        # It was there then, where it is and called what it is, or it is one of those the list never tells of (the bubble over a button).
        # Which of the things at a place lies on top the list cannot say (a dialog over what is deeper in the page, a text in a link
        # that is far larger, the icon on a row): the pictures do. Told apart by the list alone, a click there was refused as on a
        # changed window though nothing had changed (2026-12-24: 11 of 61 places of a page).
        if same is False and (unlisted(now) or now.get("atspi_path") and any(
                all(e.get(k) == now.get(k) for k in ("atspi_path", "role", "name", "box")) for e in page["elements"])):
            return None
        return same

    @staticmethod
    def same_thing(was, now):
        told = ("id", "name", "text")
        if not any(was.get(k) or was.get("link") for k in told) and not any(now.get(k) or now.get("link") for k in told):
            return None                     # nothing to tell either by: their pictures are compared
        if (was.get("role"), was.get("link")) != (now.get("role"), now.get("link")):
            return False
        if was.get("id") and now.get("id") != was["id"]:
            return False
        stable_object = bool(was.get("atspi_path") and was.get("atspi_path") == now.get("atspi_path"))
        if was.get("atspi_path") and now.get("atspi_path") and not stable_object:
            return False
        # List and point queries can traverse different accessibility roots and yield different synthetic paths. Only the same
        # named ID on the same AT-SPI object makes that difference harmless, or the same object where it was, called what it was
        # (2026-12-24: every click by its place on 添加闹钟 of gnome-clocks was refused as a changed window).
        unmoved = stable_object and bool(was.get("box")) and was["box"] == now.get("box")
        if was.get("path") and now.get("path") and now["path"] != was["path"] and not (
                unmoved or stable_object and was.get("id") and was.get("id") == now.get("id")):
            return False
        # By what both say: the list leaves the id of a part with parts out (it is dear to ask), the question at a point has it.
        # Its id and its name, where both say them (a button that is called otherwise now does something else); its text
        # only where neither does (a counter on a button changes it).
        by = [k for k in ("id", "name") if was.get(k) and now.get(k)] or [k for k in ("text",) if was.get(k) and now.get(k)]
        if any(was[k] != now[k] for k in by):
            return False
        if now.get("within") or now.get("role") not in ACTED_WHOLE:
            return None                     # the same one, and what it shows there is for the pictures to say
        if was.get("id") or now.get("id") or unmoved:
            return True
        if was.get("atspi_path") and now.get("atspi_path") and was.get("path") and now.get("path"):
            return was["atspi_path"] == now["atspi_path"] and was["path"] == now["path"]
        return True if was.get("link") else None

    # ---- what the user did, told when they hand a window over ------------------------------------------------------
    def point_out(self, card, x, y, deed):
        """Add to a deed what it was done to, as far as that is said at once; never waited for."""
        def ask():
            try:
                found = self.look(card, op="at", point=[x, y], seconds=0.6)
                element = found.get("element")
                if element and element.get("role") != "document":
                    deed["on"] = brief(element)
            except Exception:  # noqa: BLE001 - then only the place is known
                pass
        threading.Thread(target=ask, daemon=True).start()

    def field_out(self, card, deed):
        """Add to what was typed the field it went into (never what was typed)."""
        def ask():
            try:
                focused = self.look(card, op="about", seconds=0.8).get("focused")
                if focused and (focused.get("editable") or focused["role"] == "textbox"):
                    deed["field"] = brief(focused)
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=ask, daemon=True).start()

    def typed_fields(self, card, deeds):
        """The ordinary fields the user typed into, with what is in them now. A password field only says it is one."""
        wanted = {}
        for deed in deeds:
            field = deed.get("field")
            if field and field.get("selector"):
                wanted[field["selector"]] = field
        if not wanted:
            return []
        rows = {r["selector"]: r for r in self.look(card, seconds=2.5, op="page").get("elements") or []
                if r.get("selector") in wanted}
        out = []
        for selector, field in wanted.items():
            row = rows.get(selector) or {}
            secret = field.get("password") or row.get("password")
            out.append({**field, **({"password": True} if secret else
                                    {"text": row["text"][:300]} if row.get("text") else {})})
        return out[:20]

    def filled(self, card, seconds=6.0):
        """What stands in the fields of a page now, also of those that are scrolled away: {"texts": [...], "secret": whether a
        password is written, "ticked": whether a box is}. None when that is not known for all of them. For card_rest.py, which
        keeps the page then: nothing of it is told to anybody."""
        found = self.look(card, seconds=seconds, op="filled")
        return {k: found[k] for k in ("texts", "secret", "ticked")} if found.get("accessible") and found.get("whole") else None

    # ---- the other sources -----------------------------------------------------------------------------------------
    def zoom(self, card):
        """The page's zoom: device pixels per CSS pixel (this screen draws one device pixel per point)."""
        pages = self.deck.pages.get(card.pid)
        if pages is None or not card.url:
            return None
        try:
            value = json.loads((pages.profile / "Preferences").read_text()).get("partition") or {}
            host = (re.match(r"[a-z]+://([^/:]+)", card.url) or [None, ""])[1]
            levels = next((v for k, v in (value.get("per_host_zoom_levels") or {}).items() if isinstance(v, dict)), {})
            entry = levels.get(host)
            level = entry.get("zoom_level") if isinstance(entry, dict) else entry
            if level is None:
                level = next((v for v in (value.get("default_zoom_level") or {}).values()
                              if isinstance(v, (int, float))), 0.0)
            return round(1.2 ** float(level), 3)
        except (OSError, ValueError, AttributeError, TypeError):
            return None

    def selection(self, card):
        """The text the user selected last in this card, if that is known to be in it."""
        name = card.display or self.display_name
        if not card.display:
            told = self.deck.selected
            if not told or told["card"] != card.id:
                return None
        text, cut = selected_text(name, "" if card.display else self.auth)
        if not text:
            return None
        return {"text": text[:4000], **({k: told[k] for k in ("at", "by")} if not card.display else {"by": self.deck.hand_in(card)}),
                **({"cut": True} if cut or len(text) > 4000 else {})}


def brief(element):
    return {k: element[k] for k in ("role", "name", "selector", "link", "password") if element.get(k)}


def own_address(url):
    """Whether what a page says of where it is is an address a person knows."""
    return isinstance(url, str) and url.startswith(("http:", "https:", "file:", "about:"))


def seconds_of(request, usual):
    """How long whoever asks would wait for what a program says."""
    from cards import Refused
    try:
        value = float(request.get("seconds") or usual)
    except (TypeError, ValueError, OverflowError):
        raise Refused("BAD_REQUEST", "没有说等多久") from None
    return max(0.1, min(LONGEST, value)) if math.isfinite(value) else usual


def box_of(request):
    """The part of a card a request is about, or None: all of it."""
    from cards import Refused
    box = request.get("box")
    if box is None:
        return None
    try:
        x, y, width, height = (float(v) for v in box)
    except (TypeError, ValueError, OverflowError):
        raise Refused("BAD_REQUEST", "范围要写成 [x, y, 宽, 高]") from None
    if not all(map(math.isfinite, (x, y, width, height))):
        raise Refused("BAD_REQUEST", "范围要写成 [x, y, 宽, 高]")
    return x, y, width, height


def selected_text(name, auth, which="primary", seconds=1.0, most=MOST_SELECTED):
    """(the text selected on a screen, or copied there ("clipboard"); whether there was more of it than `most` bytes). Read
    from its owner piece by piece, and no further than that: somebody may have copied a gigabyte, or offer text without an
    end."""
    from Xlib import X, Xatom
    import nested
    from agent_screens import open_display
    deadline = time.monotonic() + seconds
    try:
        d = open_display(name, auth)[0] if auth else nested.connect(name, seconds)
    except Exception:  # noqa: BLE001 - it closed, or stands still
        return "", False
    try:
        d.set_error_handler(lambda *_: None)
        selection = Xatom.PRIMARY if which == "primary" else d.intern_atom("CLIPBOARD")
        into, pieces = d.intern_atom("_OPENCODE_TEXT"), d.intern_atom("INCR")
        if not getattr(d.get_selection_owner(selection), "id", 0):
            return "", False
        w = d.screen().root.create_window(-9, -9, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent, event_mask=X.PropertyChangeMask)
        w.convert_selection(selection, d.intern_atom("UTF8_STRING"), into, X.CurrentTime)
        told = await_event(d, deadline, lambda e: e.type == X.SelectionNotify and e.selection == selection)
        if told is None or told.property == X.NONE:
            return "", False
        first = w.get_property(into, X.AnyPropertyType, 0, most // 4 + 1)
        if first is None:
            return "", False
        if first.property_type != pieces:
            return as_text([first.value], most)
        out = []
        w.delete_property(into)                     # it is told in pieces, each once the last one was taken
        while sum(map(len, out)) <= most:
            if await_event(d, deadline, lambda e: e.type == X.PropertyNotify and e.atom == into and
                           e.state == X.PropertyNewValue) is None:
                return as_text(out, most, True)
            piece = w.get_property(into, X.AnyPropertyType, 0, most // 4 + 1, 1)
            if piece is None or not len(piece.value):
                break
            out.append(piece.value)
            if piece.bytes_after:
                break
        return as_text(out, most)
    except Exception:  # noqa: BLE001 - it closed meanwhile
        return "", False
    finally:
        nested.close(d)


def as_text(pieces, most, cut=False):
    raw = b"".join(p.encode("latin-1", "replace") if isinstance(p, str) else bytes(p) for p in pieces)
    return raw[:most].decode("utf-8", "replace").strip("\0"), cut or len(raw) > most


def await_event(d, deadline, fits):
    while True:
        for _ in range(d.pending_events()):
            event = d.next_event()
            if fits(event):
                return event
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        select.select([d.fileno()], [], [], left)


def inside(display_name, menus=None):
    """The windows of a program's own screen: title, place, which one is active; from the top of the stack down. (A screen
    that stands still: nested.Silent.) `menus`: a list that takes the places of what is open over them."""
    from Xlib import X
    import nested
    try:
        d = nested.connect(display_name)
    except nested.Silent:
        raise
    except Exception:  # noqa: BLE001 - it closed
        return []
    try:
        root = d.screen().root
        listed = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST_STACKING"), X.AnyPropertyType)
        active = root.get_full_property(d.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
        active = int(active.value[0]) if active and len(active.value) else 0
        rows = []
        for wid in reversed(list(listed.value) if listed else []):
            try:
                w = d.create_resource_object("window", int(wid))
                g, at = w.get_geometry(), root.translate_coords(w, 0, 0)
                name = w.get_full_property(d.intern_atom("_NET_WM_NAME"), X.AnyPropertyType)
                title = bytes(name.value).decode("utf-8", "replace") if name else str(w.get_wm_name() or "")
                rows.append({"title": title, "box": [at.x, at.y, g.width, g.height], "active": int(wid) == active})
            except nested.Silent:
                raise
            except Exception:  # noqa: BLE001 - it closed
                continue
        kind = d.intern_atom("_NET_WM_WINDOW_TYPE")
        for w in reversed(root.query_tree().children) if menus is not None else ():
            try:
                at = w.get_attributes()
                if at.override_redirect and at.map_state == X.IsViewable and (named := w.get_full_property(kind, X.AnyPropertyType)):
                    g = w.get_geometry()
                    if g.width > 1 and any(d.get_atom_name(v).endswith(("MENU", "COMBO")) for v in named.value):
                        menus.append([g.x, g.y, g.width, g.height])
            except nested.Silent:
                raise
            except Exception:  # noqa: BLE001 - it closed
                continue
        return rows
    finally:
        nested.close(d)


def place(request, size):
    from cards import Refused
    try:
        x, y = float(request["x"]), float(request["y"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise Refused("BAD_REQUEST", "没有说在哪个位置") from None
    if request.get("unit") == "fraction":
        x, y = x * size[0], y * size[1]
    if not (0 <= x < size[0] and 0 <= y < size[1]):
        raise Refused("OUTSIDE", "这个位置不在窗口里", size=list(size))
    return x, y


def fraction(box, size):
    return [round(box[0] / size[0], 5), round(box[1] / size[1], 5), round(box[2] / size[0], 5), round(box[3] / size[1], 5)]


def with_fraction(element, size):
    return {**element, **({"fraction": fraction(element["box"], size)} if element.get("box") else {})}


def overlaps(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def contains(box, x, y):
    return box[0] <= x < box[0] + box[2] and box[1] <= y < box[1] + box[3]


def fold(name):
    """A name without what does not tell it from another: blanks, case, wide letters."""
    return " ".join(unicodedata.normalize("NFKC", name).lower().split())


def unlisted(element):
    """Whether it is what holds other things and has no name of its own: the list of a window tells those, and not it."""
    return element.get("role") in ("group", "filler", "document") or not element.get("name") and element.get("role") not in WHOLE


def element_at(elements, x, y):
    """Of the elements of a page (in document order, with their depth): the one a person means who points there, and the
    text right under the point."""
    hit = [e for e in elements if e.get("box") and contains(e["box"], x, y)]
    if not hit:
        return None, None
    hit.sort(key=lambda e: (e.get("depth", 0), -(e["box"][2] * e["box"][3])))
    deepest = hit[-1]
    text = next((e["text"] for e in reversed(hit) if e.get("text")), None)
    whole = next((e for e in reversed(hit) if e["role"] in WHOLE), None)
    chosen = whole if whole is not None and whole["box"][2] * whole["box"][3] <= 40 * max(
        1, deepest["box"][2] * deepest["box"][3]) else deepest
    return {k: v for k, v in chosen.items() if k != "depth"}, text


def line_at(words, x, y):
    """(the line, the word) under a point, of a page's words as the helper tells them."""
    word = next((w for w in words if contains(w["box"], x, y)), None)
    if word is None:                # between two words of a line
        near = [w for w in words if w["box"][1] <= y < w["box"][1] + w["box"][3] and
                -w["box"][3] < x - w["box"][0] < w["box"][2] + w["box"][3]]
        word = min(near, key=lambda w: abs(w["box"][0] + w["box"][2] / 2 - x), default=None)
        if word is None:
            return None, None
    line = ""
    for w in words:
        if w["line"] == word["line"]:
            tight = not line or (WIDE.match(line[-1]) and WIDE.match(w["text"][0])) or w.get("joined")
            line += w["text"] if tight else " " + w["text"]
    return line, word["text"]


# ---- the helper -----------------------------------------------------------------------------------------------------
class Tree:
    """AT-SPI as seen by the helper: every call may fail, and none may take long."""
    anew = False            # asked right after an agent typed there: renewed()

    def __init__(self):
        # Never libatspi: Atspi.get_desktop() alone asks every program on the bus for its whole accessibility cache (Cache.GetItems), and
        # GNOME Shell died of that on 2026-11-28 (a freed object in its cache) and took the user's session with it. atspi_bus asks one
        # object at a time, never that.
        from atspi_bus import connect
        self.A = connect(400)
        self.bars, self.idle = {}, {"重新加载", "reload"}

    desktop = None                              # the user's own bus, once it was asked (desktop_asks)

    def ahead(self, task, frame, off, until):
        """What a walk through the window is going to ask of its parts, asked beforehand (atspi_bus.Atspi.ahead): of a browser's window only."""
        wide, high = task.get("size") or [1 << 15, 1 << 15]

        def within(b):
            return b[2] <= 0 or b[3] <= 0 or overlaps((b[0] + off[0], b[1] + off[1], b[2], b[3]), (0, 0, wide, high))
        now = time.monotonic()
        return self.A.ahead(frame, within, now + (until - now) / 2) if task.get("web") else contextlib.nullcontext()

    def frames(self, task):
        """The program's windows: by its process on a shared bus, all of them on a bus of its own."""
        desk, out = self.A.get_desktop(0), []
        for i in range(desk.get_child_count()):
            try:
                app = desk.get_child_at_index(i)
                if app is None or (task.get("pid") is not None and app.get_process_id() != task["pid"]):
                    continue
                for j in range(min(40, app.get_child_count())):
                    frame = app.get_child_at_index(j)
                    if frame is not None:
                        out.append(frame)
            except Exception:  # noqa: BLE001 - it ended
                continue
        return out

    def box(self, node):
        """Its place in its window. (Not on the screen: GTK 4 says 0, 0 there for everything.)"""
        try:
            e = node.get_component_iface().get_extents(self.A.CoordType.WINDOW)
        except Exception:  # noqa: BLE001
            return None
        return (e.x, e.y, e.width, e.height) if e.width > 0 and e.height > 0 else None

    def shown(self, node, raw, frame, web):
        """Its place in the window that is asked about. The entries of an opened menu are in a window of their own, and GTK 3 counts from
        there: a press on one by its name went to whatever lay in the window at that place (2026-12-24)."""
        b = self.box(node)
        if b is None or web or raw not in ENTRIES and raw not in LISTS:
            return b
        at, whole, own = self.place(node), self.place(frame), self.box(frame)
        if not at or not whole or not own or at[:2] == whole[:2] == [0, 0]:       # GTK 4 does not say
            return b
        return at[0] - whole[0] + own[0], at[1] - whole[1] + own[1], b[2], b[3]

    @staticmethod
    def moved(b, off, menus):
        """How far a menu lies from where it is said to be. GTK 4 tells all that is in it as if it began where the button is that opened
        it; the menu is a window of its own on the program's screen, and of just that size."""
        here = [m for m in menus if b and m[2:] == [b[2], b[3]]]
        return (here[0][0] - off[0] - b[0], here[0][1] - off[1] - b[1]) if len(here) == 1 else None

    def opened(self, frame, menu, until):
        """The part of a window that is this menu, by its size."""
        stack = [frame]
        while stack and time.monotonic() < until:
            node = stack.pop()
            b = self.box(node)
            if b and list(b[2:]) == menu[2:] and node != frame and self.state(node, "SHOWING"):
                return node
            stack += [c for c in (node.get_child_at_index(i) for i in range(min(120, node.get_child_count()))) if c is not None]
        return None

    def called(self, node, raw):
        """Its name. An entry of a GTK 4 menu has none: it is called by the label it points to, which has no name either, but a text."""
        name = self.name(node).strip()
        if name or raw not in ENTRIES:
            return name
        try:
            for relation in node.get_relation_set():
                if relation.get_relation_type() == self.A.RelationType.LABELLED_BY:
                    said = [self.name(part).strip() or self.text(part, self.role(part)[0]) or "" for part in map(relation.get_target, range(relation.get_n_targets()))]
                    return " ".join(filter(None, said))
        except Exception:  # noqa: BLE001 - it does not say
            pass
        return ""

    def place(self, node):
        """Its place on the screen, as Chrome and GTK 3 know it."""
        try:
            e = node.get_component_iface().get_extents(self.A.CoordType.SCREEN)
            return [e.x, e.y, e.width, e.height]
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def ident(node):
        """An accessible window's own name: whose connection to the bus it is, and which of its objects. Neither is used
        twice."""
        return f"{node.app.bus_name} {node.path}"

    def whose(self, task, frames=None):
        """{X window: accessible window}: of the windows a program has on the agent screen (task["siblings"]) those of which
        exactly one can be meant."""
        frames = {self.ident(f): f for f in (self.frames(task) if frames is None else frames)}
        rows = {row["wid"]: row for row in task.get("siblings") or ()}
        sure = {wid: row["window"] for wid, row in rows.items() if row.get("window") in frames}
        free = {name: frame for name, frame in frames.items() if name not in sure.values()}
        left = {wid: row for wid, row in rows.items() if wid not in sure}
        looks = {name: (self.name(f), (self.box(f) or (0, 0, 0, 0))[2:], self.place(f)) for name, f in free.items()} if left else {}
        active = [name for name, frame in frames.items() if self.state(frame, "ACTIVE")] if left else []

        def fits(row, name, with_place):
            title, size, at = looks[name]
            return title == row["title"] and tuple(size) == tuple(row["box"][2:]) and (
                not with_place or at is None or all(abs(a - b) <= 2 for a, b in zip(at, row["box"])))

        def take(wid, name):
            sure[wid] = name
            free.pop(name)
            left.pop(wid)
        keyboard = next((wid for wid, row in rows.items() if row["active"]), None)
        if len(active) == 1 and keyboard in left and active[0] in free and fits(left[keyboard], active[0], False):
            take(keyboard, active[0])               # both say that this is the one
            task["by_keyboard"] = True
        before = None
        while before != len(left):                  # what is the only one that looks like this, on either side
            before = len(left)
            for with_place in (False, True):
                for wid, row in list(left.items()):
                    mine = [name for name in free if fits(row, name, with_place)]
                    if len(mine) == 1 and [w for w, other in left.items() if fits(other, mine[0], with_place)] == [wid]:
                        take(wid, mine[0])
        return {wid: frames[name] for wid, name in sure.items()}

    def who(self, task):
        """Which accessible window each X window of a program is."""
        frames = self.frames(task)
        return {"any": bool(frames), "windows": {wid: self.ident(f) for wid, f in self.whose(task, frames).items()}}

    def frame(self, task, point=None):
        """(the window asked about, where in the card its places begin); None when it is not told apart from another one."""
        frames = self.frames(task)
        if task.get("windows") is None:
            # a window of the agent screen itself
            told = self.whose(task, frames)
            task["told"] = {wid: self.ident(f) for wid, f in told.items()}
            return told.get(task.get("wid")), (0, 0)
        # a program's own screen: the window on top at the point, else the active one
        rows = task["windows"]
        row = next((w for w in rows if point and contains(w["box"], *point)), None) or next(
            (w for w in rows if w["active"]), rows[0] if rows else None)
        shown = [f for f in frames if self.state(f, "SHOWING") or self.state(f, "VISIBLE")]
        if len(shown) > 1 and row is not None:
            for same in (lambda f: self.name(f) == row["title"],
                         lambda f: list((self.box(f) or (0, 0, 0, 0))[2:]) == list(row["box"][2:]),
                         lambda f: self.state(f, "ACTIVE") == row["active"]):
                shown = [f for f in shown if same(f)] or shown
            if len(shown) > 1 and len(rows) == 1:
                # An isolated card host (e.g. LibreOffice) can leave a secondary/splash frame beside its main window.
                shown = [max(shown, key=lambda f: ((self.box(f) or (0, 0, 0, 0))[2] * (self.box(f) or (0, 0, 0, 0))[3]))]
        if len(shown) != 1:
            return None, (0, 0)
        at = tuple(row["box"][:2]) if row is not None else (0, 0)
        return shown[0], self.inset(shown[0], at)

    def inset(self, frame, at):
        """GTK 4 leaves its own border (around a window that has no title bar of the window manager's) out of the places in
        it: all it has begins at 0, 0 and is smaller than the window by the same on every side."""
        try:
            whole, inner = self.box(frame), self.box(frame.get_child_at_index(0))
            if whole and inner and inner[:2] == (0, 0):
                wide, high = whole[2] - inner[2], whole[3] - inner[3]
                if wide == high and 0 < wide <= 120 and wide % 2 == 0:
                    return at[0] + wide // 2, at[1] + high // 2
        except Exception:  # noqa: BLE001
            pass
        return at

    def asks(self, frame):
        """Whether the browser asks something in the window's place (a page's confirm or prompt, "leave this page?"): its page says nothing
        until that is answered, and what the question says is all there is to act on (2026-12-24: its own buttons "could not be told")."""
        try:
            return frame.get_child_count() == 1 and self.role(frame.get_child_at_index(0))[0] in ("dialog", "alert")
        except Exception:  # noqa: BLE001
            return False

    def name(self, node):
        try:
            return node.get_name() or ""
        except Exception:  # noqa: BLE001
            return ""

    def state(self, node, what):
        try:
            return node.get_state_set().contains(getattr(self.A.StateType, what))
        except Exception:  # noqa: BLE001
            return False

    def role(self, node):
        try:
            raw = node.get_role_name() or ""
        except Exception:  # noqa: BLE001
            raw = ""
        return raw, ROLES.get(raw, raw.replace(" ", ""))

    def text(self, node, raw, left=None):
        """What is written in it; never in a password field. `left`: [how many parts of a rich text are gone into]."""
        if raw == "password text":
            return None
        try:
            iface = node.get_text_iface()
            if iface is not None:
                n = self.A.Text.get_character_count(iface)
                if n:
                    value = self.A.Text.get_text(iface, 0, min(n, MOST_TEXT))
                    if left and "\ufffc" in (value or ""):
                        value = self.joined(node, value, left)[:MOST_TEXT]
                    value = re.sub("[￼​\\s]+", " ", value or "").strip()
                    if value:
                        return value
        except Exception:  # noqa: BLE001
            pass
        return (self.name(node).strip()[:MOST_TEXT] or None) if raw in ("static", "label", "link", "heading", "push button",
                                                                       "list item", "menu item", "table cell") else None

    def has_parts(self, node):
        iface = node.get_text_iface()
        return iface is not None and "\ufffc" in (self.A.Text.get_text(iface, 0, min(self.A.Text.get_character_count(iface), MOST_TEXT)) or "")

    def joined(self, node, value, left):
        """A field of rich text says its first line itself, and of each further part (a line, a list, a name in it) only that there is one: of two
        lines the second was not told, and one made of paragraphs was told as empty and what was typed there as not arrived (2026-12-24)."""
        parts = iter(range(min(200, node.get_child_count())))

        def said(_):
            for n in parts:
                child = node.get_child_at_index(n)
                raw = child.get_role_name() if child is not None else "static"
                if raw == "static":                 # (its words stand in the text itself)
                    continue
                if left[0] <= 0:
                    break
                left[0] -= 1
                return f" {self.text(child, raw, left) or ''} "
            return " "
        return re.sub("\ufffc", said, value)

    def renewed(self, node, raw, text):
        """What the field somebody just typed in holds. Over "1" typed "12", a number or a search field of Chrome says "1" until its caret
        moves (three times of four, 2026-12-24), and what was typed was told as not there; a caret beyond the end of the text gives it away."""
        letters = self.A.Text
        try:
            caret = letters.get_caret_offset(node)
            if caret <= letters.get_character_count(node):
                return text
            letters.set_caret_offset(node, 0)
            until = time.monotonic() + 0.3
            while letters.get_character_count(node) < caret and time.monotonic() < until:
                time.sleep(0.02)
            letters.set_caret_offset(node, caret)
        except Exception:  # noqa: BLE001 - it went away meanwhile
            pass
        return self.text(node, raw, [60])

    def choices(self, lists, until, wanted=None):
        """(what stands in the lists of a field to choose in and can be chosen, which of it is). `wanted`: the entry of that name itself."""
        names, now, stack = [], None, [(node, 0) for node in reversed(lists)]
        while stack and len(names) < 400 and time.monotonic() < until:
            node, depth = stack.pop()
            try:
                if (node.get_role_name() or "") in ENTRIES:
                    flags, name = node.get_state_set(), self.name(node).strip()[:200]
                    if name and (flags.contains(self.A.StateType.ENABLED) or flags.contains(self.A.StateType.SENSITIVE)):
                        if name == wanted:
                            return node
                        names.append(name)
                    if flags.contains(self.A.StateType.SELECTED):
                        now = now or name
                elif depth < 4:
                    stack += [(c, depth + 1) for c in reversed([node.get_child_at_index(i) for i in
                                                                range(min(400, node.get_child_count()))]) if c is not None]
            except Exception:  # noqa: BLE001 - it went away meanwhile
                continue
        return (names, now) if wanted is None else None

    def stands(self, node, attributes):
        """What a slider or a part of a date stands at, and from what to what it goes."""
        out, said = {}, attributes.get("valuetext")
        for key, what in (("least", "MinimumValue"), ("most", "MaximumValue"), ("now", "CurrentValue")):
            try:
                out[key] = float(node._prop(VALUE, what))
            except Exception:  # noqa: BLE001
                return {}
        unset = said == "0" and (attributes.get("placeholder") or attributes.get("placeholder-text"))
        return {**({} if unset else {"text": said or f"{out['now']:g}"}),
                **({"range": [out["least"], out["most"]]} if out["least"] < out["most"] else {})}

    def node_path(self, node, depth_limit=12):
        """Structural sibling-index path up toward the frame, to separate lookalike controls (#3)."""
        parts, cur = [], node
        for _ in range(depth_limit):
            if cur is None:
                break
            try:
                _, role = self.role(cur)
                if role in ("window", "frame", "application", "desktop frame"):
                    break
                parent = cur.get_parent()
                idx = None
                if parent is not None:
                    cnt = min(400, parent.get_child_count())
                    for i in range(cnt):
                        if parent.get_child_at_index(i) == cur:
                            idx = i
                            break
                parts.append(f"{role}[{idx}]" if idx is not None else role)
                cur = parent
            except Exception:  # noqa: BLE001
                break
        return "/".join(reversed(parts)) if parts else None

    def describe(self, node, off, deep=True, path=None, observed=None, flags=None):
        raw, role = self.role(node) if observed is None else observed[:2]
        out = {"role": role, "name": self.called(node, raw)[:200]}
        if getattr(node, "dest", None) and getattr(node, "path", None):
            out["atspi_path"] = f"{node.dest}:{node.path}"
        spath = path if path is not None else (self.node_path(node) if deep else None)
        if spath:
            out["path"] = spath
        b = self.box(node) if observed is None else observed[2]
        if b:
            out["box"] = [b[0] + off[0], b[1] + off[1], b[2], b[3]]
        secret, attributes = raw == "password text", {}
        if secret:
            out["password"] = True
        if deep:
            try:
                attributes = dict(node.get_attributes() or {})
            except Exception:  # noqa: BLE001
                attributes = {}
            if attributes.get("text-input-type") == "password":
                secret = out["password"] = True
            # What a field shows while nothing is in it: whoever sees it calls it by that, its name may be another.
            for key, name in (("tag", "tag"), ("id", "id"), ("class", "class"), ("placeholder", "placeholder"),   # Chrome
                              ("placeholder-text", "placeholder")):                                            # GTK, Firefox
                if attributes.get(key):
                    out[name] = str(attributes[key])[:200]
            try:
                link = node.get_hyperlink() if hasattr(node, "get_hyperlink") else None
                uri = link.get_uri(0) if link is not None else None
                if uri:
                    out["link"] = uri[:2000]
            except Exception:  # noqa: BLE001
                pass
            # One D-Bus reply describes all flags at the same instant. Never
            # retain the snapshot across queries (focus can change at any time).
            try:
                flags = flags or node.get_state_set()
                for state in ("EDITABLE", "CHECKED", "SELECTED", "FOCUSED", "EXPANDED"):
                    if flags.contains(getattr(self.A.StateType, state)):
                        out[state.lower()] = True
                if role == "listbox" and flags.contains(self.A.StateType.MULTISELECTABLE):
                    out["several"] = True
                if flags.contains(self.A.StateType.HAS_POPUP):          # what a press on it opens: a list, a menu, a dialog
                    kind = attributes.get("haspopup") or ("listbox" if role == "combobox" else "menu")
                    out["opens"] = "list" if kind in ("listbox", "true") or role == "combobox" and kind == "menu" else str(kind)[:20]
            except Exception:  # noqa: BLE001 - accessibility may disappear mid-read
                pass
        text = None if secret else self.text(node, raw, [60] if out.get("editable") else None)
        if text and self.anew and out.get("editable") and out.get("focused"):
            text = self.renewed(node, raw, text)
        if text:
            out["text"] = text
        elif deep and raw in ("slider", "spin button", "progress bar", "level bar") and not out.get("editable"):
            out.update(self.stands(node, attributes))
        if secret:
            out.pop("text", None)
        return out

    def selector(self, element, n=None, same=0):
        """How to find it again: its id, else its role and name (and which of those that have both). Two pages in one, and careless pages,
        have an id twice: `same`, how many had it before this one."""
        if element.get("id"):
            return "#" + re.sub(r"([^\w-])", r"\\\1", element["id"]) + (f" >> nth={same}" if same else "")
        return self.by_name(element, n)

    @staticmethod
    def by_name(element, n=None):
        if element.get("name"):
            quoted = element["name"].replace('"', '\\"')
            return f'role={element["role"]}[name="{quoted}"]' + (f" >> nth={n}" if n else "")
        return None

    def document(self, frame, until):
        """The page in a browser's window."""
        level, seen = [frame], 0
        while level and time.monotonic() < until:
            following = []
            for node in level:
                try:
                    raw = node.get_role_name()
                    if raw == "document web" and (self.state(node, "SHOWING") or self.state(node, "VISIBLE")):
                        return node
                    seen += 1
                    if seen > 400:
                        return None
                    following += [node.get_child_at_index(i) for i in range(min(60, node.get_child_count()))]
                except Exception:  # noqa: BLE001
                    continue
            level = [n for n in following if n is not None]
        return None

    def page(self, frame, off, until):
        doc = self.document(frame, until)
        if doc is None:
            return None, {}
        out = {"title": self.name(doc).strip()[:300]}
        try:
            iface = doc.get_document_iface()
            url = self.A.Document.get_document_attribute_value(iface, "DocURL") or \
                self.A.Document.get_document_attribute_value(iface, "URI")
            if url:
                out["url"] = url[:8192]
            loading = "page" if not url else "rest" if self.state(doc, "BUSY") else "page" if self.fetches(frame, until) else None
            if loading:
                out["loading"] = loading
        except Exception:  # noqa: BLE001
            pass
        b = self.box(doc)
        if b:
            out["viewport"] = [b[0] + off[0], b[1] + off[1], b[2], b[3]]
            top, bottom, left, right = None, None, None, None
            try:
                for i in range(min(300, doc.get_child_count())):
                    c = self.box(doc.get_child_at_index(i))
                    if c is None:
                        continue
                    top = c[1] if top is None else min(top, c[1])
                    bottom = c[1] + c[3] if bottom is None else max(bottom, c[1] + c[3])
                    left = c[0] if left is None else min(left, c[0])
                    right = c[0] + c[2] if right is None else max(right, c[0] + c[2])
            except Exception:  # noqa: BLE001
                pass
            if top is not None and bottom > top:
                whole = max(bottom - top, 1)
                out["scroll"] = {"y": max(0, b[1] - top), "x": max(0, b[0] - left), "height": max(whole, b[3]),
                                 "width": max(right - left, b[2]),
                                 "top": round(min(1.0, max(0.0, (b[1] - top) / whole)), 4),
                                 "bottom": round(min(1.0, max(0.0, (b[1] + b[3] - top) / whole)), 4)}
        return doc, out

    def bar(self, frame, until):
        """A browser's own buttons and its address field, as far as it has them: {"back", "forward", "reload", "address"}."""
        known, found, level, seen = self.bars.get(self.ident(frame)), {}, [frame], 0
        while known is None and level and len(found) < 4 and seen < 400 and time.monotonic() < until:
            following = []
            for node in level:
                try:
                    if node.get_role_name() == "document web":
                        continue
                    seen += 1
                    what = next((name for name in BAR.get(self.attributes(node).get("class"), ()) if name not in found), None)
                    if what:
                        found[what] = node
                    following += [node.get_child_at_index(i) for i in range(min(60, node.get_child_count()))]
                except Exception:  # noqa: BLE001
                    continue
            level = [n for n in following if n is not None]
        if found:
            self.bars[self.ident(frame)] = found
        return known or found

    def fetches(self, frame, until):
        """Whether the browser is fetching another page than the one that is there: its button for loading the page again is then one to stop
        that. What the button says of itself has its name in it while it is idle ("Reload": "Reload this page"), and not then ("Stop
        loading this page"); in 19 of Chrome's 55 languages it never has, so it goes only by a name that was seen in it. Whatever a
        page loads into itself does not change the button (2026-12-24: a link to a page that took three seconds, and the next step
        pressed the button of that name in the page before it and was told as done)."""
        node = self.bar(frame, until).get("reload")
        if node is None:
            return False
        name, says = self.name(node).strip().casefold(), (self.attributes(node).get("description") or "").casefold()
        if name and name in says:
            self.idle.add(name)
        return bool(says) and name in self.idle and name not in says

    def press(self, task):
        """Has a browser do what its own bar is for: a page "back" or "forward", the page loaded again ("reload"), the keyboard in its field for
        the "address". A key for it goes to the page first, and counts only if the window has the keyboard still when the page has
        let it pass: an agent's window has it for a moment, and in one that was just opened every second such key was lost and told
        as done (2026-12-24)."""
        until, what = time.monotonic() + float(task.get("seconds") or 1.0), task.get("what")
        frame, _ = self.frame(task)
        node = self.bar(frame, until).get(what) if frame is not None else None
        if node is None or what == "reload" and self.page(frame, (0, 0), until)[1].get("loading"):        # (the button would stop it now)
            return {"accessible": frame is not None}
        if not self.able(node):
            return {"accessible": True, "able": False}
        if what != "address":
            return {"accessible": True, "able": True, "done": self.do(node, ACTION, "DoAction", "(i)", 0)}
        self.do(node, COMPONENT, "GrabFocus", "()")
        while not self.state(node, "FOCUSED") and time.monotonic() < until:
            time.sleep(0.01)
        return {"accessible": True, "able": True, "done": self.state(node, "FOCUSED")}

    def tabs(self, frame, until):
        """How many pages a browser's window has: the tabs of its strip."""
        level, seen = [frame], 0
        while level and time.monotonic() < until and seen < 300:
            following = []
            for node in level:
                try:
                    raw = node.get_role_name()
                    seen += 1
                    if raw not in ("frame", "panel", "page tab list", "root pane", "filler", "tool bar container"):
                        continue
                    if not self.state(node, "SHOWING"):
                        continue
                    children = [node.get_child_at_index(i) for i in range(min(300, node.get_child_count()))]
                    if raw == "page tab list":
                        count = sum(1 for c in children if c is not None and c.get_role_name() == "page tab")
                        if count:
                            return count
                    following += [c for c in children if c is not None]
                except Exception:  # noqa: BLE001 - it changed meanwhile
                    continue
            level = following
        return None

    def focused(self, frame, off, until):
        node = self.focus_in(frame, until)
        try:
            return None if node is None else self.named(node, off)
        except Exception:  # noqa: BLE001 - it went away meanwhile
            return None

    def focus_in(self, frame, until):
        """What in it has the keyboard."""
        try:
            rule = self.A.MatchRule.new(self.A.StateSet.new([self.A.StateType.FOCUSED]), self.A.CollectionMatchType.ALL, {},
                                        self.A.CollectionMatchType.NONE, [], self.A.CollectionMatchType.NONE, [],
                                        self.A.CollectionMatchType.NONE, False)
            found = frame.get_collection_iface().get_matches(rule, self.A.CollectionSortOrder.CANONICAL, 3, True)
            if found:
                return found[-1]
        except Exception:  # noqa: BLE001 - not offered here: looked for
            pass
        stack, seen = [frame], 0
        while stack and time.monotonic() < until and seen < 2000:
            node = stack.pop()
            seen += 1
            try:
                if node is not frame and self.state(node, "FOCUSED"):
                    return node
                stack += [c for c in (node.get_child_at_index(i) for i in range(min(80, node.get_child_count()))) if c]
            except Exception:  # noqa: BLE001
                continue
        return None

    def named(self, node, off):
        element = self.describe(node, off)
        selector = self.selector(element)
        return {**element, **({"selector": selector} if selector else {})}

    def where(self, task):
        """A page's own address."""
        until = time.monotonic() + float(task.get("seconds") or 1.0)
        frame, off = self.frame(task)
        doc, page = self.page(frame, off, until) if frame is not None else (None, {})
        return {"accessible": doc is not None, "page": page}

    def desktop_asks(self, pid):
        """Whether a dialog of the desktop's own is open for this program: to choose a file, to save one. The desktop's service
        (xdg-desktop-portal) shows it on the user's desktop, not in the window; the window says nothing of it and takes neither clicks nor
        keys until it is shut, and an agent went on in it and was told "clicked" (2026-12-24). The service lists what it has open."""
        from gi.repository import Gio, GLib
        from started_by import descends
        if self.desktop is None:
            try:
                self.desktop = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except GLib.Error:
                return False
        ask = lambda name, path, face, method, args, kind: self.desktop.call_sync(          # noqa: E731
            name, path, face, method, args, GLib.VariantType(kind), Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]
        inside = lambda path: re.findall(r'<node name="([^"/]+)"', ask(                      # noqa: E731
            "org.freedesktop.portal.Desktop", path, "org.freedesktop.DBus.Introspectable", "Introspect", None, "(s)"))
        requests = "/org/freedesktop/portal/desktop/request"
        try:
            for sender in inside(requests):                     # "1_53": the bus name :1.53 of the program that asked
                its = ask("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                          GLib.Variant("(s)", (":" + sender.replace("_", "."),)), "(u)")
                if descends(its, pid) and inside(f"{requests}/{sender}"):
                    return True
        except GLib.Error:                                      # no such service here, or it went
            pass
        return False

    def about(self, task):
        until = time.monotonic() + float(task.get("seconds") or 1.5)
        frame, off = self.frame(task)
        asks = {"desktop": True} if task.get("program") and self.desktop_asks(task["program"]) else {}
        if frame is None:
            return {"accessible": False, **asks}
        out = {"accessible": True, **asks}
        if task.get("web"):
            doc, page = self.page(frame, off, until)
            out["page"] = page
            out["accessible"] = doc is not None or self.asks(frame)
            tabs = self.tabs(frame, until)
            if tabs:
                out["tabs"] = tabs
        focused = self.focused(frame, off, until)
        if focused:
            out["focused"] = focused
        return out

    def at(self, task):
        point = task["point"]
        until = time.monotonic() + float(task.get("seconds") or 1.0)
        frame, off = self.frame(task, point)
        if frame is None:
            return {"accessible": False}
        x, y = int(point[0] - off[0]), int(point[1] - off[1])
        node, path = frame, []
        for menu in task.get("menus") or ():
            part = self.opened(frame, menu, until) if contains(menu, *point) else None
            if part is not None:
                b = self.box(part)
                node, off = part, (menu[0] - b[0], menu[1] - b[1])
                x, y = int(point[0] - off[0]), int(point[1] - off[1])
                break
        while time.monotonic() < until and len(path) < 60:
            path.append(node)
            try:
                inner = node.get_component_iface().get_accessible_at_point(x, y, self.A.CoordType.WINDOW)
            except Exception:  # noqa: BLE001
                inner = None
            if inner is None or inner == node or inner in path:
                inner = self.child_at(node, x, y)
            if inner is None or inner == node or inner in path:
                break
            node = inner
        chain, up = [node], node
        for _ in range(12):                 # what it is part of: a word of a link is the link
            try:
                up = up.get_parent()
            except Exception:  # noqa: BLE001
                break
            if up is None or up == frame:
                break
            chain.append(up)
        out = {"accessible": True, "window": self.name(frame)[:200]}
        leaf = self.describe(chain[0], off)
        if leaf.get("text"):
            out["text"] = leaf["text"]
            page = next((node for node in chain if self.role(node)[0] == "document web"), None)
            inside = self.box(page)[:2] if page is not None and self.box(page) else False
            line, word = self.spoken(chain[0], int(point[0]), int(point[1]), off, inside)
            if line:
                out.update(text=line, **({"word": word} if word else {}), **({"whole": leaf["text"]} if leaf["text"] != line else {}))
        element = leaf
        whole = [node for node in chain if self.role(node)[1] in WHOLE]
        # The picture on a button says nothing of itself: what is there is the button.
        whole = next((node for node in whole if self.role(node)[1] != "img" or self.name(node)), whole[0] if whole else None)
        if whole is not None:
            element = self.describe(whole, off)
        elif not (leaf.get("name") or leaf.get("text")):
            # A canvas in an application's frame says nothing of itself, and `elements` leaves it out: what is there is what it is
            # in. Told apart, an agent's click on a live picture was always refused as changed (2026-12-14).
            # `within`: it says what the place is in, not what is there (same_at).
            element = next(({**self.describe(node, off), "within": True} for node in chain[1:]
                            if self.name(node) and self.role(node)[0] != "document web"), leaf)
        selector = self.selector(element)
        out["element"] = {**element, **({"selector": selector} if selector else {})}
        if task.get("web") and (any(self.role(node)[0] == "document web" for node in chain) or self.in_page(chain[-1], frame)):
            out["page"] = out["element"]["page"] = True
        if not out.get("text") and element.get("text"):
            out["text"] = element["text"]
        return out

    def in_page(self, node, frame):
        """Whether a part of a browser's window is in its page."""
        for _ in range(200):
            if node is None or node == frame:
                return False
            if node.get_role_name() == "document web":
                return True
            node = node.get_parent()
        return False

    def child_at(self, node, x, y):
        """The topmost child there, for a program that does not answer that itself."""
        try:
            for i in reversed(range(min(120, node.get_child_count()))):
                child = node.get_child_at_index(i)
                b = self.box(child) if child is not None else None
                if b and contains(b, x, y) and self.state(child, "SHOWING"):
                    return child
        except Exception:  # noqa: BLE001
            pass
        return None

    def deepest(self, frame, x, y):
        """What a window says lies under a point of it, the innermost of it."""
        node, met = frame, []
        while len(met) < 60:
            met.append(node)
            inner = node.get_component_iface().get_accessible_at_point(int(x), int(y), self.A.CoordType.WINDOW)
            if inner is None or inner in met:
                break
            node = inner
        return node

    def hit(self, frame, x, y):
        """What is under a point of a window, and what that is part of, from the inside outwards. Chrome's first word on a point is a guess
        by the boxes, and the page's own answer comes with the next question: a button that lay under the bar at the top of the page was
        "pressed", and the bar got it (2026-12-24). So it is asked until it stays with what it says."""
        node = self.deepest(frame, x, y)
        for pause in (0.01, 0.02, 0.04, 0.08):
            time.sleep(pause)
            was, node = node, self.deepest(frame, x, y)
            if node == was:
                break
        chain = [node]
        while len(chain) < 60 and chain[-1] != frame:
            up = chain[-1].get_parent()
            if up is None:
                break
            chain.append(up)
        return chain

    def reach(self, frame, node, b, view):
        """Where a press on a part of a page reaches it ({"at"}), or what lies over it there ({"over"}). A page says exactly what is on
        top at a point: by the box alone the entry scrolled out of a list was pressed on the button below the list, and said to be
        pressed (2026-12-24: "联系人8" was "删除全部"). Its middle, else another part of it that shows, else (the picture on a button lets
        a press through) where what it is part of gets it. {} where the page does not say. "old": what is on top there is said to lie
        somewhere else, so where the part is said to lie is not where it is now (reached)."""
        left, top = max(b[0], view[0]), max(b[1], view[1])
        wide, high = min(b[0] + b[2], view[0] + view[2]) - left, min(b[1] + b[3], view[1] + view[3]) - top
        if wide <= 0 or high <= 0:
            return {}
        over = through = there = None
        try:
            around = self.around(node)
            label = self.label(node) if self.role(node)[0] in TICKS else None
            for x, y in self.places(node, b, left, top, wide, high):
                chain = self.hit(frame, x, y)
                inside = next((i for i, part in enumerate(chain) if self.role(part)[0] == "document web"), None)
                if there is None and inside is not None:
                    there = any(contains(place, x, y) for part in chain[:inside] if part not in around for place in (self.box(part),) if place)
                if not inside:   # nothing of a page there, or no more than the page
                    continue
                # The box of a tick is often drawn by its label, which passes the press on.
                if node in chain or label is not None and label in chain:
                    return {"at": [x, y]}
                if chain[0] in around:              # (of the parts of a date the page only ever says that they are the date)
                    if through is None and any(self.role(part)[1] in ACTED_WHOLE or self.role(part)[1] == "dateeditor" for part in chain[:inside]):
                        through = [x, y]
                elif over is None:
                    over = next((name for part in chain[:inside] for name in (self.name(part).strip() or self.text(part, self.role(part)[0]),) if name), "")
        except Exception:  # noqa: BLE001 - it does not say
            return {}
        return {"at": through} if through else {**({} if over is None else {"over": over[:200]}), **({"old": True} if there is False else {})}

    def unseen(self, frame, off, entries, page):
        """Whether a list of no size is one nobody sees, kept beside the one that shows for whoever has the page read to them: its entries
        are said to show, somewhere at the top of the other (Ant Design, 2026-12-24: "北京" named two things in view)."""
        view = (page or {}).get("viewport")
        first = next(((entry, b) for entry in entries if entry is not None for b in (self.box(entry),) if b), None)
        return bool(view and first) and "at" not in self.reach(frame, *first, [view[0] - off[0], view[1] - off[1], *view[2:]])

    def reached(self, frame, node, b, view, until, drawn=None):
        """(where it is, reach()), once the page says where it is now: while a page glides, and for up to half a second after, Chrome
        tells old places (2026-12-24: a third of a second after a turn of the wheel, half a second after a page scrolled itself). `drawn`: what
        it is drawn by, where that is another part (a tick's label)."""
        until = min(until, time.monotonic() + 0.7)
        self.A.anew()
        b = self.box(drawn or node) or b
        while True:
            way = self.reach(frame, node, b, view)
            if not way.get("old") or time.monotonic() > until:
                return b, way
            time.sleep(0.04)
            b = self.box(drawn or node) or b

    def places(self, node, b, left, top, wide, high):
        """Where to try a press on it. The box of a link that runs on in the next line is that of both lines, and its middle may be none
        of it, whatever the page says of that point: its first letter comes first."""
        text = node.get_text_iface() if self.role(node)[0] == "link" else None
        many = self.A.Text.get_character_count(text) if text is not None else 0
        if many:
            whole, first = (self.A.Text.get_range_extents(text, 0, n, self.A.CoordType.WINDOW) for n in (many, 1))
            # (Chrome counts letters from the page's corner and boxes from the window's.)
            x, y = b[0] + first.x - whole.x + first.width / 2, b[1] + first.y - whole.y + first.height / 2
            if (first.width > 0 and 0 < first.height * 1.6 < whole.height and abs(whole.width - b[2]) < 4 and abs(whole.height - b[3]) < 4
                    and contains((left, top, wide, high), x, y)):
                yield x, y
        for across, down in ((.5, .5), (.5, .2), (.5, .8), (.2, .5), (.8, .5), (.5, .07), (.5, .93), (.05, .5), (.95, .5)):
            yield left + wide * across, top + high * down

    def label(self, node):
        """What a box to tick is called by, where that shows: a press on it is one on the box."""
        for part in self.around(node)[:3]:
            if self.role(part)[0] == "label":
                return part if self.state(part, "SHOWING") else None
        for relation in node.get_relation_set():
            if relation.get_relation_type() == self.A.RelationType.LABELLED_BY and relation.get_n_targets():
                part = relation.get_target(0)
                return part if self.role(part)[0] == "label" and self.state(part, "SHOWING") else None
        return None

    def written_in(self, parts):
        """What stands in a button that has no name of its own, as a page's button is called by it: the folders of a file dialog were nine
        buttons without a name (2026-12-24)."""
        said, level = [], [c for c in parts if c is not None]
        for _ in range(3):
            following = []
            for part in level[:12]:
                raw = self.role(part)[0]
                if raw in ("label", "static"):
                    said.append(self.name(part).strip() or self.text(part, raw) or "")
                elif raw in ("panel", "filler", "grouping", "section", "generic"):
                    following += [c for c in (part.get_child_at_index(i) for i in range(min(12, part.get_child_count()))) if c is not None]
            level = following
        return " ".join(filter(None, said))[:200]

    def around(self, node):
        """What a part is part of, from the inside outwards."""
        out = []
        while len(out) < 60 and (node := node.get_parent()) is not None:
            out.append(node)
        return out

    def elements(self, task):
        """Everything visible, in document order."""
        until = time.monotonic() + float(task.get("seconds") or 2.0)
        frame, off = self.frame(task)
        if frame is None:
            return {"accessible": False}
        with self.ahead(task, frame, off, until):
            return self.listed(task, frame, off, until)

    def listed(self, task, frame, off, until):
        out = {"accessible": True}
        if task.get("web"):
            doc, out["page"] = self.page(frame, off, until)
            out["accessible"] = doc is not None or self.asks(frame)
        size = task.get("size") or [1 << 15, 1 << 15]
        rows, counts, hidden = [], {}, False
        # For an exact page ID, visit the document without first walking
        # Chrome's own controls. Preserve normal ordering for names and nth.
        target = task.get("target")
        direct = task.get("web") and doc is not None and isinstance(target, str) and target.startswith("#")
        stack = [(doc, 0, True, (), None, False, None, False)] if direct else [(frame, 0, False, (), None, False, None, False)]
        able, menus = self.able(frame), task.get("menus") or []
        met = set()
        while stack:
            if time.monotonic() > until or len(rows) >= MOST_ELEMENTS:
                out["truncated"] = True
                break
            node, depth, inside, ancestors, index, listed, by, rich = stack.pop()
            # One thing is in the list once: GTK 4 shows the page of a view switcher under two parents, and each of its buttons
            # was two of the same name (2026-12-24: "Several things in view are called so", of one button).
            itself = (getattr(node, "dest", None), getattr(node, "path", None))
            if itself in met:
                continue
            if all(itself):
                met.add(itself)
            try:
                raw, role = self.role(node)
                inside = inside or (raw == "document web" and bool(task.get("web")))
                b = self.shown(node, raw, frame, inside)
                if inside and depth and b is not None and raw not in TICKS and not overlaps((b[0] + off[0], b[1] + off[1], *b[2:]), (0, 0, *size)):
                    continue                        # scrolled away, with everything in it (a tick may be drawn by a label that shows)
                children = [node.get_child_at_index(i) for i in range(min(400, node.get_child_count()))]
            except Exception:  # noqa: BLE001
                continue
            if b is None and inside and raw in LISTS and self.unseen(frame, off, children, out.get("page")):
                continue
            by = by or (self.moved(b, off, menus) if menus and depth and not inside else None)
            b = (b[0] + by[0], b[1] + by[1], *b[2:]) if b and by else b
            flags = self.flags(node)
            # In a page all that shows says so: what is scrolled out of a list in it, or folded away, lies nowhere it could be pressed.
            away, drawn = inside and flags is not None and not flags.contains(self.A.StateType.SHOWING), None
            if away and raw in TICKS:               # of no size of its own, drawn by its label: a switch, a tick in the colours of the page
                try:
                    label = self.label(node)
                    b, away, drawn = (self.box(label), False, label) if label is not None else (b, True, None)
                except Exception:  # noqa: BLE001
                    pass
            # What a field to choose in opens is told with the field while it is shut: each entry of a list of cities stood where the
            # field is, as something to press there, and forty of them were told before the button after it (2026-12-24).
            offered, chosen, inner = [], None, children
            if raw == "combo box":
                lists = [c for c in children if c is not None and self.role(c)[0] in LISTS]
                offered, chosen = self.choices(lists, until)
                if offered:
                    # What a page's own list of choices opens is a window over the page, longer than it shows and scrolled by itself:
                    # where its entries are said to lie they lie only at first, and the last of them never (2026-12-24: of 38 cities
                    # the 34th could not be pressed at all, and after a turn of the wheel any other was one too far). Chosen by name.
                    own = inside and self.attributes(node).get("tag") == "select"
                    inner = [None if c in lists and (own or not self.state(c, "SHOWING")) else c for c in children]
            # Use this node's index in its parent, exactly as node_path does for a point query.
            parts = () if index is None or role in ("window", "frame", "application", "desktop frame") else (
                *ancestors, f"{role}[{index}]")
            here_path = "/".join(parts[-12:]) or None
            if b is not None:
                box = [b[0] + off[0], b[1] + off[1], b[2], b[3]]
                if not overlaps(box, (0, 0, *size)) and depth > 0:
                    continue                        # scrolled away, with everything in it
                leaf = not children or raw in ("static", "label", "link", "heading", "push button", "entry", "paragraph")
                if (depth > 0 and role not in ("group", "filler", "window", "document") or leaf) and not (away and not target):
                    element = self.describe(node, off, deep=role in WHOLE or leaf or role == "listbox", path=here_path,
                                            observed=(raw, role, b), flags=flags)
                    # The lines of a field of rich text are no fields: a letter was told three times over, line by line, as things to act on.
                    if rich and raw not in ("entry", "password text", "spin button", "combo box"):
                        element.pop("editable", None)
                    if role == "tab" and task.get("web") and not inside:    # all tabs of a browser say the same id
                        element.pop("id", None)
                        element["name"] = TAB_SAYS.sub("", element.get("name") or "")
                    if role == "button" and not inside and not element.get("name") and not element.get("text"):
                        said = self.written_in(children)
                        if said:
                            element["name"] = said
                    if offered:
                        element["choices"] = offered
                        if chosen and not element.get("text"):
                            element["text"] = chosen
                    if able and role in WHOLE and flags is not None and not self.able(node, flags):
                        element["disabled"] = True
                    if element.get("name") or element.get("text") or role in WHOLE:
                        # Found by its id, and by its role and name as well: button “Send” is how the list told of it.
                        key, own = (element["role"], element.get("name")), ("#", element.get("id"))
                        n, same = counts.get(key, 0), counts.get(own, 0) if inside else 0
                        selector = self.selector(element, n, same)
                        meant = target is not None and target in (selector, self.by_name(element, n), element.get("atspi_path"))
                        if away:
                            hidden = hidden or meant
                            stack += [(c, depth + 1, inside, parts[-11:], idx, listed, by, rich)
                                      for idx, c in reversed(list(enumerate(inner))) if c is not None]
                            continue
                        counts[key], counts[own] = n + 1, same + 1
                        if selector:
                            element["selector"] = selector
                        rows.append({**element, **({"page": True} if inside else {}), **({"choice": True} if listed and raw in ENTRIES else {}),
                                     "depth": depth})
                        if meant:
                            out["elements"] = [{**element, "selector": target, **({"page": True} if inside and not listed else {})}]
                            # (An opened list is a window over the page, and no part of what the page says lies at a point.)
                            view = (out.get("page") or {}).get("viewport") if inside and not listed else None
                            if view:
                                b, way = self.reached(frame, node, b, [view[0] - off[0], view[1] - off[1], *view[2:]], until, drawn)
                                out["elements"][0]["box"] = [b[0] + off[0], b[1] + off[1], *b[2:]]
                                if way.get("at"):
                                    out["spot"] = [way["at"][0] + off[0], way["at"][1] + off[1]]
                                elif "over" in way:
                                    out["over"] = way["over"]
                            return out
            rich = rich or inside and flags is not None and flags.contains(self.A.StateType.EDITABLE)
            stack += [(c, depth + 1, inside, parts[-11:], idx, listed or bool(offered), by, rich)
                      for idx, c in reversed(list(enumerate(inner))) if c is not None]
        if hidden:
            out["hidden"] = True
        self.dates(rows)
        self.attach_rows(rows)
        out["elements"] = rows
        if task.get("words"):
            if task.get("web") and doc is not None:
                out["beyond"] = self.beyond(doc, until)
            found = self.spell(frame, off, doc if task.get("web") else None, size, until, menus)
            out["words"] = found["words"]
            if found.get("truncated"):
                out["truncated"] = True
        return out

    def attach_rows(self, rows):
        """For controls sharing the same (role, name) in a list/table, attach row/adjacent label context so callers tell them apart."""
        from collections import Counter
        freq = Counter((e.get("role"), e.get("name") or "") for e in rows if e.get("name"))
        dups = [i for i, e in enumerate(rows) if e.get("name") and freq[(e["role"], e["name"])] > 1 and e.get("box")]
        if not dups:
            return
        for i in dups:
            e = rows[i]
            bx, by, bw, bh = e["box"]
            cy = by + bh / 2
            tol = max(18.0, bh * 0.75)
            # Collect non-control text/labels on the same horizontal row, preferring preceding or left-of-button items.
            peers = []
            for j, o in enumerate(rows):
                if j == i or not o.get("box"):
                    continue
                ox, oy, ow, oh = o["box"]
                if abs((oy + oh / 2) - cy) > tol:
                    continue
                label = (o.get("name") or o.get("text") or "").strip()
                if not label or (o.get("role") == e.get("role") and label == e.get("name")):
                    continue
                if o.get("role") in ("button", "checkbox", "radio", "menuitem") and ox >= bx:
                    continue
                peers.append((ox, j < i, label))
            # Prefer items to the left of the duplicate control (or within the nearest preceding run if inline).
            left = [p for p in peers if p[0] < bx]
            if left and any(p[1] for p in left):
                # If multiple same-named buttons sit on one inline row (e.g. `鱼 [加入] 虾 [加入]`), take nearest preceding run.
                between = [rows[k] for k in range(i - 1, -1, -1)]
                inline = []
                for prev in between:
                    if not prev.get("box"):
                        continue
                    px, py, pw, ph = prev["box"]
                    if abs((py + ph / 2) - cy) > tol:
                        break
                    if prev.get("role") == e.get("role") and (prev.get("name") or "") == e.get("name"):
                        break
                    w = (prev.get("name") or prev.get("text") or "").strip()
                    if w:
                        inline.append(w)
                chosen = list(reversed(inline))[:3] if inline else [p[2] for p in left[:3]]
            else:
                chosen = [p[2] for p in peers[:3]]
            if chosen:
                e["row"] = " · ".join(dict.fromkeys(chosen))[:100]

    # ---- all that is written in a page
    def reading(self, task):
        """All that is written in a page, also what does not show, line by line in its order, and which of the lines show. Who was asked about an
        article got one screen of it at a time, and went through the page before the eyes of whoever was reading in it (2026-12-24)."""
        until = time.monotonic() + float(task.get("seconds") or 3.0)
        frame, _ = self.frame(task)
        doc = self.document(frame, until) if frame is not None else None
        if doc is None:
            return {"accessible": False}

        def ask(nodes, what):
            return dict(zip(nodes, self.A.asked(nodes, what, max(0.05, until - time.monotonic()))))
        parts, away = self.everywhere(doc, WRITTEN), set(self.everywhere(doc, WRITTEN, away=True))
        cut, parts = len(parts) > MOST_READ, parts[:MOST_READ]
        scrollbars = []
        try:
            for sb in self.everywhere(doc, ("SCROLL_BAR",)):
                if not self.state(sb, "SHOWING"):
                    continue
                vi = sb.get_value_iface()
                if vi is not None and float(vi.maximumValue) > float(vi.minimumValue):
                    scrollbars.append(sb)
            if not scrollbars:
                for box_node in self.everywhere(doc, ("LIST", "SCROLL_PANE", "TREE", "TABLE")):
                    if not self.state(box_node, "SHOWING"):
                        continue
                    comp = box_node.get_component_iface()
                    if comp is None:
                        continue
                    pb = comp.get_extents(self.A.CoordType.WINDOW)
                    if pb.height < 40:
                        continue
                    for idx in range(min(box_node.get_child_count(), 6)):
                        child = box_node.get_child_at_index(idx)
                        ccomp = child.get_component_iface() if child is not None else None
                        if ccomp is None:
                            continue
                        cb = ccomp.get_extents(self.A.CoordType.WINDOW)
                        if cb.height > pb.height + 40 or (cb.y + cb.height > pb.y + pb.height + 40):
                            scrollbars.append(box_node)
                            break
        except Exception:  # noqa: BLE001
            scrollbars = []
        up, says, raw, level = {}, {}, {}, parts                # what each lies in, outwards as far as the page, and what is said of it
        while level:
            level = [node for node in dict.fromkeys(level) if node is not None and node != doc and node not in up]
            up.update(ask(level, "parent"))
            says.update(ask(level, "attributes"))
            raw.update(ask(level, "role"))
            level = [up[node] for node in level]
        name, fields = ask(parts, "name"), [node for node in parts if raw.get(node) in FIELDS or raw.get(node) in TICKS]
        text, state = ask([node for node in fields if raw[node] in FIELDS], "text"), ask(fields, "state")
        spots = {}

        def spot(node):
            """What it lies in, by kind: a block of the page (what stands in one is one line), a cell, a row, a heading, a field."""
            if node is None or node == doc:
                return {}
            if node not in spots:
                tells, own = says.get(node) or {}, {}
                display, kind = tells.get("display", "inline"), SPOTS.get(raw.get(node))
                if not display.startswith("inline") and display != "contents":
                    own["block"] = node
                elif display != "inline":                       # a badge, a button: a thing of its own within the line
                    own["piece"] = node
                if kind:
                    own[kind] = node
                spots[node] = {**spot(up.get(node)), **own}
            return spots[node]
        lines, shows, last = [], [], {}
        for node in parts:
            kind, called, at = raw.get(node), (name.get(node) or ""), spot(node)
            said, field = called, spot(up.get(node)).get("field")
            if field and "\ufffc" not in (text.get(field) or ""):
                continue                                        # it is said with the field
            if kind in FIELDS:                                  # (what is written in a rich text its parts say themselves)
                value = (text.get(node) or "").strip()
                said = "" if "\ufffc" in value else f"[{called.strip()}: {value}]" if called.strip() else f"[{value}]"
            elif kind in TICKS and kind != "toggle button":
                said = "[x] " if state.get(node) and state[node].contains(self.A.StateType.CHECKED) else "[ ] "
            elif kind != "static":
                said = "" if not called.strip() else f"[picture: {called.strip()}]" if kind == "image" else f"[{called.strip()}]"
            if not said:
                continue
            if at.get("row") and at["row"] == last.get("row"):
                lines[-1] += (" | " if at.get("cell") != last.get("cell") else " " if at.get("block") != last.get("block") else "") + said
            elif lines and not at.get("row") and at.get("block") == last.get("block"):
                apart = at.get("piece") != last.get("piece") and not lines[-1][-1:].isspace() and not said[:1].isspace()
                lines[-1] += " " * apart + said
            else:
                level = (says.get(at.get("heading")) or {}).get("level", "")
                lines.append("#" * int(level) + " " + said if level.isdigit() else said)
                shows.append(False)
            shows[-1], last = shows[-1] or node not in away, at
        lines, shows = [list(one) for one in zip(*((line, now) for line, now in zip(map(str.strip, lines), shows) if line))] or ([], [])
        # Those that show, as one run: what a page keeps in sight all the time (its header) does not count.
        run, best = 0, (0, 0)
        for n, now in enumerate([*shows, False]):
            if now:
                run += 1
            else:
                best, run = max(best, (run, n - run), key=lambda one: one[0]), 0
        if scrollbars:
            lines.append("(Note: this page has scrollable list container(s); virtualized lists only render items near the current scroll position — scroll inside the list to read remaining items.)")
        return {"accessible": True, "lines": lines, **({"shown": [best[1] + 1, best[1] + best[0]]} if best[0] else {}),
                **({"scrollables": len(scrollbars)} if scrollbars else {}),
                **({"truncated": True} if cut or time.monotonic() > until else {})}

    # ---- what a page has out of view
    def everywhere(self, doc, kinds=(), away=False, **attributes):
        """The parts of a page of some kinds, wherever they lie, in its order: the page answers that at once (3300 parts of 1400 rows in
        0.05 s; gone through one by one it took longer than anyone waits). `away`: those that do not show."""
        A, how = self.A, self.A.CollectionMatchType
        roles = [getattr(A.Role, kind) for kind in kinds if hasattr(A.Role, kind)]
        rule = A.MatchRule.new(A.StateSet.new([A.StateType.SHOWING] if away else []), how.NONE if away else how.ALL,
                               {key: value.replace("\\", "\\\\").replace(":", "\\:") for key, value in attributes.items()}, how.ALL,
                               roles, how.ANY if roles else how.ALL, [], how.ALL, False)
        return doc.get_collection_iface().get_matches(rule, A.CollectionSortOrder.CANONICAL, 0, True)

    def find(self, task):
        """The parts of a page called so ("named": that stands in their names, blanks and case apart), or found again so ("selector")."""
        until = time.monotonic() + float(task.get("seconds") or 2.5)
        frame, off = self.frame(task)
        doc = self.document(frame, until) if frame is not None and task.get("web") else None
        if doc is None:
            return {"accessible": False}
        out, selector, rows = {"accessible": True}, task.get("selector") or "", []
        by_id = re.fullmatch(r"#((?:\\.|[\w-])+)(?: >> nth=\d+)?", selector)
        by_role = re.fullmatch(r'role=([^[]+)\[name="(.*)"\](?: >> nth=\d+)?', selector)
        if by_id:
            sorts = [self.everywhere(doc, id=re.sub(r"\\(.)", r"\1", by_id[1]))]
            fits = lambda name: True  # noqa: E731
        elif by_role:
            sorts = [self.everywhere(doc, [raw.upper().replace(" ", "_") for raw, role in ROLES.items() if role == by_role[1]])]
            fits = lambda name, whole=by_role[2].replace('\\"', '"'): name == whole  # noqa: E731
        else:
            wanted = fold(str(task.get("named") or ""))
            # What is no more than words last: a name to drag, a row a page draws itself, was said not to be in the page (2026-12-24).
            sorts = (self.everywhere(doc, kinds) for kinds in ((PRESSED, NAMED, ("STATIC",)) if wanted else ()))
            fits = lambda name: wanted in fold(name)  # noqa: E731
        for nodes in sorts:
            for node in nodes:
                if time.monotonic() > until or len(rows) >= MOST_FOUND:
                    out["truncated"] = True
                    break
                try:
                    if fits(self.name(node).strip()[:200]) and not self.in_shut_list(node):
                        rows.append({**self.describe(node, off), "page": True, **({} if self.state(node, "SHOWING") else {"away": True})})
                except Exception:  # noqa: BLE001 - it went away meanwhile
                    continue
            if rows:
                break
        return {**out, "elements": rows}

    def in_shut_list(self, node):
        """Whether it is an entry of a field to choose in, which is what is found by that name."""
        return self.role(node)[0] in ENTRIES and any(self.role(part)[0] == "combo box" for part in self.around(node)[:4])

    def beyond(self, doc, until):
        """What of a page is to fill in or to press and does not show: nobody need go looking for what they could name. The nearest of it, and
        how much more there is."""
        try:
            nodes, view, near = self.everywhere(doc, [kind for kind in PRESSED if "MENU" not in kind and kind != "LINK"], away=True), self.box(doc), []
            if view is None or len(nodes) > 400:
                return {"named": [], "more": len(nodes)} if nodes else None
            for n, node in enumerate(nodes):
                if time.monotonic() > until:
                    break
                b = self.box(node)
                if b is not None and b[0] + b[2] > view[0]:          # (what a page keeps off to the left is for a reader of screens)
                    near.append((max(view[1] - b[1] - b[3], b[1] - view[1] - view[3], 0), n, node))
            told = []
            for _, n, node in sorted(near, key=lambda item: item[:2])[:40]:
                name = self.name(node).strip()[:200]
                if name:
                    told.append((n, {"role": self.role(node)[1], "name": name}))
        except Exception:  # noqa: BLE001 - it does not say
            return None
        return {"named": [element for _, element in sorted(told, key=lambda item: item[0])], "more": len(near) - len(told)} if told else None

    def at_path(self, path):
        """The part of that `path` (find(), elements(): atspi_path)."""
        dest, _, rest = str(path or "").rpartition(":/")
        return self.A.bus.node((dest, "/" + rest)) if dest and rest else None

    def do(self, node, interface, method, signature, *values):
        from gi.repository import GLib
        return bool(node._call(interface, method, GLib.Variant(signature, values), "(b)")[0])

    def bring(self, task):
        """Brings a part of a page into view, out of whatever it is scrolled away in: the page does that itself, as for the keyboard
        (2026-12-24: one name of forty in a list of five lines took a model eight steps, the scroll bar among them). What then lies
        under something that stays where it is, a bar at the top or the bottom of the page, goes to the other edge of the view, else
        about to its middle: that takes a part around it (asked for a part in a list, the page scrolls it out of the list)."""
        until = time.monotonic() + float(task.get("seconds") or 2.5)
        frame, off = self.frame(task)
        doc, node = self.document(frame, until) if frame is not None else None, self.at_path(task.get("path"))
        if doc is None or node is None:
            return {"accessible": doc is not None}
        view, glides = self.box(doc) or (0, 0, 1 << 15, 1 << 15), False

        def go(part, how, kind, *where):
            """Has the page scroll: (where the part wanted shows then or None, whether something lies over it there)."""
            nonlocal glides
            was, began = self.box(node), time.monotonic()
            self.do(part, COMPONENT, how, kind, *where)
            while time.monotonic() < min(until, began + 0.25) and self.box(node) == was:
                time.sleep(0.01)
            # A page that glides there says so at once, and then twice a second where it is: what lies over a part is known at its end.
            glides = glides or not self.state(node, "SHOWING")
            last, since = None, 0
            while True:
                b, now, way = self.box(node), time.monotonic(), None
                if b != last:
                    last, since = b, now
                if b is not None and self.state(node, "SHOWING"):
                    way = self.reach(frame, node, b, view)
                    if way.get("at") or not glides and not way.get("old"):
                        return b, "over" in way
                if now > min(until, began + 1.6) or now - since > 0.6:
                    return (None, False) if way is None else (b, "over" in way)
                time.sleep(0.03)
        b, covered = go(node, "ScrollTo", "(u)", 6)                 # ATSPI_SCROLL_ANYWHERE: to the edge it is nearest to
        if covered:
            upper = b[1] + b[3] / 2 < view[1] + view[3] / 2
            b, covered = go(node, "ScrollTo", "(u)", 3 if upper else 2)                 # ATSPI_SCROLL_BOTTOM_EDGE, _TOP_EDGE
        around = self.around(node)
        for part in reversed(around[:around.index(doc)][-3:] if doc in around else []):
            p = self.box(part)
            if not covered or time.monotonic() > until:
                break
            if p is not None:
                down = int(view[1] + (view[3] - b[3]) / 2 - b[1])
                b, covered = go(part, "ScrollToPoint", "(uii)", int(self.A.CoordType.WINDOW), int(p[0]), int(p[1]) + down)
                if b is None:                                       # what it is in has scrolled as well
                    b, covered = go(node, "ScrollTo", "(u)", 6)
        return {"accessible": True, "shown": b is not None, "element": {**self.describe(node, off), "page": True}}

    def choose(self, task):
        """Chooses in a field what it offers, by name: the page does that itself, whether its list is open or shut. A slider offers numbers."""
        until = time.monotonic() + float(task.get("seconds") or 2.5)
        node, wanted = self.at_path(task.get("path")), task.get("name")
        frame, off = self.frame(task)
        if frame is not None and node is not None and self.role(node)[0] == "slider":
            chosen = self.slide(node, float(wanted), until)
            return {"accessible": True, "chosen": chosen, "element": {**self.describe(node, off), **({"page": True} if task.get("web") else {})}}
        if frame is None or node is None or not wanted or self.role(node)[0] != "combo box" or not task.get("web"):
            return {"accessible": frame is not None}
        entry = self.choices([c for c in (node.get_child_at_index(i) for i in range(min(400, node.get_child_count())))
                              if c is not None and self.role(c)[0] in LISTS], until, wanted)
        chosen = False
        if entry is not None:
            self.do(node, COMPONENT, "GrabFocus", "()")
            chosen = self.do(entry, ACTION, "DoAction", "(i)", 0)
            while chosen and not self.state(entry, "SELECTED") and time.monotonic() < until:
                time.sleep(0.03)
            chosen = chosen and self.state(entry, "SELECTED")
        return {"accessible": True, "chosen": chosen, "element": {**self.describe(node, off), "page": True}}

    def leave(self, task):
        until = time.monotonic() + float(task.get("seconds") or 2.0)
        frame, off = self.frame(task)
        page = self.document(frame, until) if frame is not None and task.get("web") else None
        if page is None:
            return {"accessible": frame is not None}
        node, dialog = self.focus_in(page, until), False
        while node is not None and node != page and not dialog and time.monotonic() < until:
            dialog, node = node.get_role_name() in ("dialog", "alert"), node.get_parent()
        return {"accessible": True, "left": self.do(page, COMPONENT, "GrabFocus", "()"), "dialog": dialog}

    def slide(self, node, wanted, until):
        """Puts a slider to a number, or as near to it as its steps go: at once where it takes that, else by its own steps, which are the
        arrow keys to a page that made it itself. Whether it moved, or was there."""
        from gi.repository import GLib
        now = lambda: float(node._prop(VALUE, "CurrentValue"))  # noqa: E731
        near = lambda a, b: abs(a - b) <= 1e-6 * max(1.0, abs(b))  # noqa: E731

        def after(at, aim, seconds):
            """Where it is once it is where that leads (`aim`; one step: anywhere else), or has stood still for so long. A busy page takes
            its steps one by one: what was still on its way was sent once more, and a 6 became a 10 (2026-12-24)."""
            was, since = at, time.monotonic()
            while (near(at, was) if aim is None else not near(at, aim)) and time.monotonic() < min(until, since + seconds):
                time.sleep(0.03)
                last, at = at, now()
                if at != last:
                    since = time.monotonic()
            return at

        at = began = now()
        if near(began, wanted):
            return True
        if self.attributes(node).get("tag") in (None, "input"):         # what a page drew itself never takes a number
            node._call("org.freedesktop.DBus.Properties", "Set", GLib.Variant("(ssv)", (VALUE, "CurrentValue", GLib.Variant("d", wanted))), None)
            at = after(began, wanted, 0.5)
            if at != began:
                return True
        names = [node._call(ACTION, "GetName", GLib.Variant("(i)", (n,)), "(s)")[0] for n in range(int(node._prop(ACTION, "NActions")))]
        step = None
        for _ in range(4):                  # one step says how far a step goes; then all of them; then what was too much
            way, sign = ("increment", 1) if wanted > at else ("decrement", -1)
            many = 1 if step is None else min(1000, round(abs(wanted - at) / step))
            if near(at, wanted) or not many or way not in names:
                break
            for _ in range(many):
                self.do(node, ACTION, "DoAction", "(i)", names.index(way))
            was, at = at, after(at, None if step is None else at + sign * many * step, 1.0)
            if at == was:
                break
            step = step or abs(at - was)
        return at != began

    def attributes(self, node):
        try:
            return dict(node.get_attributes() or {})
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def dates(rows):
        """What a date stands at: its parts, as they are written. (A part that is empty shows what belongs in it.)"""
        for n, row in enumerate(rows):
            if row["role"] != "dateeditor":
                continue
            parts, written, after = [], False, False
            for part in rows[n + 1:]:
                if part["depth"] <= row["depth"] or not contains(row["box"], part["box"][0] + part["box"][2] / 2, part["box"][1] + part["box"][3] / 2):
                    break
                if part["role"] == "spinbutton":
                    written = written or bool(part.get("text"))
                    parts.append((" " if after else "") + (part.get("text") or part.get("placeholder") or "").strip())
                elif part["role"] == "text":
                    parts.append((part.get("name") or part.get("text") or "").strip() or " ")
                after = part["role"] == "spinbutton"
            if parts:
                row["text" if written else "placeholder"] = "".join(parts)[:200]

    def flags(self, node):
        try:
            return node.get_state_set()
        except Exception:  # noqa: BLE001
            return None

    def able(self, node, flags=None):
        """Whether it can be used, as far as it says so. (GTK 4 says it of nothing, not even of its window: nothing there is said to be off.)
        A field that is only read can be pressed all the same: many a page's own list of choices is one."""
        flags = flags or self.flags(node)
        return flags is not None and any(flags.contains(getattr(self.A.StateType, state)) for state in ("ENABLED", "SENSITIVE", "READ_ONLY"))

    def filled(self, task):
        """What stands in the fields of the page, wherever they are in it."""
        until = time.monotonic() + float(task.get("seconds") or 2.0)
        frame, _ = self.frame(task)
        doc = self.document(frame, until) if frame is not None else None
        out = {"accessible": doc is not None, "texts": [], "secret": False, "ticked": False}
        stack = [doc] if doc is not None else []
        while stack:
            if time.monotonic() > until:
                return out
            node = stack.pop()
            raw = node.get_role_name() or ""
            if raw == "password text":
                out["secret"] |= bool(self.A.Text.get_character_count(node.get_text_iface()))
            elif raw in ("check box", "radio button"):
                out["ticked"] |= self.state(node, "CHECKED")
            elif self.state(node, "EDITABLE"):
                text = self.text(node, raw)
                out["texts"] += [text] if text else []
            else:
                stack += [c for c in (node.get_child_at_index(i) for i in range(node.get_child_count())) if c is not None]
        out["whole"] = doc is not None
        return out

    def words(self, task):
        """What is written in what is visible, in document order, word by word."""
        until = time.monotonic() + float(task.get("seconds") or 2.0)
        frame, off = self.frame(task)
        if frame is None:
            return {"accessible": False}
        with self.ahead(task, frame, off, until):
            doc = self.document(frame, until) if task.get("web") else None
            return {"accessible": doc is not None or not task.get("web") or self.asks(frame),
                    **self.spell(frame, off, doc, task.get("size") or [1 << 15, 1 << 15], until, task.get("menus") or [])}

    def spell(self, frame, off, doc, size, until, menus=()):
        # (what to look at, where it can be seen, where the page it is in begins in its window, how far the menu it is in lies elsewhere)
        rows, out, stack, moved = [], {}, [(frame, (0, 0, *size), None, None)], {}
        while stack:
            if time.monotonic() > until or len(rows) >= MOST_WORDS:
                out["truncated"] = True
                break
            node, clip, inside, by = stack.pop()
            try:
                raw, role = self.role(node)
                b = self.shown(node, raw, frame, inside is not None)
                by = by or (self.moved(b, off, menus) if menus and node is not frame and inside is None else None)
                b = (b[0] + by[0], b[1] + by[1], *b[2:]) if b and by else b
                box = (b[0] + off[0], b[1] + off[1], b[2], b[3]) if b else None
                if raw == "password text" or (box is not None and node is not frame and not overlaps(box, clip)):
                    continue
                if node == doc and box is not None:
                    clip, inside = both(clip, box), b[:2]   # what is scrolled out of the page lies behind the browser's bars
                # (what is written in the parts of a rich text they say themselves: of a letter only the first line was read)
                field = raw in ("entry", "text", "terminal", "spin button") and role == "textbox" and not self.has_parts(node)
                count = 0 if field else node.get_child_count()
                children = [node.get_child_at_index(i) for i in range(min(400, count))]
                if count > 400 or any(c is None for c in children):
                    out["truncated"] = True
                if not children and box is not None and self.state(node, "SHOWING") and not self.secret(node):
                    self.spell_out(node, raw, off, box, clip, inside, moved, rows, until)
            except Exception:  # noqa: BLE001 - it went away meanwhile
                out["truncated"] = True
                continue
            stack += [(c, clip, inside, by) for c in reversed(children) if c is not None]
        # The last leaf can run out of budget with an empty stack, too.
        if time.monotonic() > until or len(rows) >= MOST_WORDS:
            out["truncated"] = True
        out["words"] = rows[:MOST_WORDS]
        return out

    def spell_out(self, node, raw, off, box, clip, inside, moved, rows, until):
        """The words of one text, each with its place, as far as they are visible."""
        iface = node.get_text_iface()
        n = self.A.Text.get_character_count(iface) if iface is not None else 0
        line, of_page = (rows[-1]["line"] + 1 if rows else 0), ({"page": True} if inside is not None else {})
        if not n:
            name = re.sub(r"\s+", " ", self.name(node)).strip()
            if raw == "spin button":        # a part of a date: what is seen is what stands in it, not what it is called
                attributes = dict(node.get_attributes() or {})
                name = str(self.stands(node, attributes).get("text") or attributes.get("placeholder") or name)
            # a button without a text in it is a picture: its name is written nowhere (an element has it)
            if name and raw not in ("image", "icon", "filler", "panel", "section", "push button", "toggle button", "separator"):
                rows.append({"text": name[:200], "box": list(box), "line": line, **of_page})
            return
        place = self.letters(node, iface, n, off, box, inside, moved)
        if place is None:               # it does not say where its letters are (GTK 4): a label as one; of a text of many
            whole = self.A.Text.get_text(iface, 0, min(n, MOST_TEXT)) or ""       # lines no word is said to be anywhere
            if box[3] <= LABEL and "\n" not in whole.strip() and whole.strip():
                rows.append({"text": re.sub("[\ufffc\u200b\\s]+", " ", whole).strip(), "box": list(box), "line": line,
                             **of_page})
            return
        start, end = 0, n
        if n > LONG:
            start = first_after(0, n, lambda i: bottom(place, i, n) > clip[1])
            end = first_after(start, n, lambda i: top(place, i, n) >= clip[1] + clip[3])
        text = self.A.Text.get_text(iface, start, end) or ""
        low, last = None, None

        def put(a, z, joined):
            nonlocal low, line, last
            at = place(start + a, start + z)
            if at is None:
                return
            if low is None or at[3] < low:
                one = place(start + a, start + a + 1)
                low = one[3] if one else at[3]
            if at[3] > 1.6 * low and z - a > 1:               # it goes on in the next line
                put(a, (a + z) // 2, joined)
                put((a + z) // 2, z, True)
                return
            visible = both(at, clip)
            if visible is None or visible[2] * visible[3] * 2 < at[2] * at[3]:
                return
            if last is not None and abs(at[1] + at[3] / 2 - last) > 0.5 * at[3]:
                line += 1
            last = at[1] + at[3] / 2
            rows.append({"text": text[a:z], "box": list(at), "line": line, **of_page, **({"joined": True} if joined else {})})
        for found in WORD.finditer(text):
            for a, z in pieces(found.group()):
                if time.monotonic() > until or len(rows) >= MOST_WORDS:
                    return
                put(found.start() + a, found.start() + z, a > 0)

    def letters(self, node, iface, n, off, box, inside, moved):
        """A function that says where the letters from..to of a text are on the card, or None. Chrome gives their places
        in the page's own part of the window, GTK in the window: what is right puts the text where its element is."""
        def place(a, z):
            try:
                r = self.A.Text.get_range_extents(iface, a, z, self.A.CoordType.WINDOW)
            except Exception:  # noqa: BLE001 - not said here
                return None
            return (r.x + shift[0], r.y + shift[1], r.width, r.height) if r.width > 0 and r.height > 0 else None
        shift = moved.get(inside)
        if shift is None:
            shift = (0, 0)
            whole = place(0, min(n, LONG))
            if whole is None:
                return None
            shift = min(([off] + ([(off[0] + inside[0], off[1] + inside[1])] if inside else [])),
                        key=lambda by: abs(whole[1] + by[1] - box[1]))
            if abs(whole[1] + shift[1] - box[1]) > 24:
                return None
            if self.role(node)[0] == "static":
                moved[inside] = shift
        return place

    def secret(self, node):
        # If the attribute lookup fails, spell must skip this leaf and report an
        # incomplete result. An unreadable privacy marker is not clearance.
        return (node.get_attributes() or {}).get("text-input-type") == "password"

    def spoken(self, node, x, y, off, inside):
        """(the line, the word) of a text under a point of the card. (Not asked as "what is at this point": Chrome took
        1.4 s to say so in a long text, and stood still meanwhile.)"""
        try:
            iface, b = node.get_text_iface(), self.box(node)
            n = self.A.Text.get_character_count(iface)
            place = self.letters(node, iface, n, off, (b[0] + off[0], b[1] + off[1], b[2], b[3]), inside, {}) if n and b else None
            if place is None:
                return None, None
            start = first_after(0, n, lambda i: bottom(place, i, n) > y)
            here = letter(place, start, n)
            if here is None or here[1] > y + 2:
                return None, None
            end = first_after(start, min(n, start + 4000), lambda i: top(place, i, n) >= here[1] + here[3] - 2)
            line = self.A.Text.get_text(iface, start, end) or ""
            at = first_after(start, end, lambda i: right(place, i, n) > x) - start
            found = next((m for m in WORD.finditer(line) if m.start() <= at < m.end()), None)
            word = None
            if found:
                word = next((found.group()[a:z] for a, z in pieces(found.group()) if a <= at - found.start() < z), found.group())
            line = re.sub("[\ufffc\u200b\\s]+", " ", line).strip()
            return line[:MOST_TEXT] or None, word[:200] if word else None
        except Exception:  # noqa: BLE001 - it does not say
            return None, None


def first_after(low, high, holds):
    """The first number from low on for which it holds, when from there on it always does; high when for none."""
    while low < high:
        middle = (low + high) // 2
        if holds(middle):
            high = middle
        else:
            low = middle + 1
    return low


def letter(place, i, n):
    """Where the first letter from i on is that has a place (the end of a line has none)."""
    for k in range(i, min(i + 4, n)):
        at = place(k, k + 1)
        if at is not None:
            return at
    return None


def top(place, i, n):
    at = letter(place, i, n)
    return at[1] if at else 1 << 20


def bottom(place, i, n):
    at = letter(place, i, n)
    return at[1] + at[3] if at else 1 << 20


def right(place, i, n):
    at = place(i, i + 1)
    return at[0] + at[2] if at else 1 << 20


def pieces(token):
    """A run of letters without a blank, cut where a script without blanks begins and ends, and that into short pieces."""
    out, at = [], 0
    for found in WIDE.finditer(token):
        if found.start() > at:
            out.append((at, found.start()))
        out += [(a, min(a + PIECE, found.end())) for a in range(found.start(), found.end(), PIECE)]
        at = found.end()
    return out + ([(at, len(token))] if at < len(token) else [])


def both(a, b):
    """What two boxes have in common, or None."""
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return (x0, y0, x1 - x0, y1 - y0) if x1 > x0 and y1 > y0 else None


def serve():
    """Answers one question after the other, until nobody asks any more."""
    tree, began, waiting = None, time.monotonic(), b""
    while True:
        while b"\n" not in waiting:
            more = os.read(0, 1 << 16) if select.select([0], [], [], IDLE)[0] else b""
            if not more:
                return
            waiting += more
        line, waiting = waiting.split(b"\n", 1)
        task, since = {}, time.monotonic()
        try:
            task = json.loads(line)
            tree = tree or Tree()
            tree.anew = bool(task.get("anew"))
            answer = {"about": tree.about, "at": tree.at, "page": tree.elements, "words": tree.words, "who": tree.who,
                      "where": tree.where, "filled": tree.filled, "find": tree.find, "bring": tree.bring, "choose": tree.choose, "leave": tree.leave,
                      "press": tree.press, "reading": tree.reading}[task["op"]](task)
        except Exception as error:  # noqa: BLE001 - no accessibility here: said so
            answer = {"accessible": False, "error": f"{type(error).__name__}: {error}"[:200]}
        if "told" in task:
            answer["windows"] = task["told"]
        if "by_keyboard" in task:
            answer["by_keyboard"] = True
        if time.monotonic() - since > float(task.get("seconds") or LONGEST):
            answer["late"] = True               # it ended because its time did
        sys.stdout.write(json.dumps({**answer, "id": task.get("id")}) + "\n")
        sys.stdout.flush()
        if time.monotonic() - began > AGE:
            return


if __name__ == "__main__" and "--serve" in sys.argv:
    try:
        serve()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
