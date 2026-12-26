"""Which pages a Chrome has open, read from its own record of them: <profile>/Sessions/Session_* (what it restores its
windows from). Chrome appends to it within about three seconds of a change.

The side panel shows a Chrome window the user drives and says which page is in it (2026-11-24, the user: the agent must
know "打开了什么文件，相关文件相关信息，位置 … 侧栏的网页和打开的软件 … 都要有知晓这些信息的能力"). Nothing else tells it
without touching the page: the X window carries only the page's title, BrowserSkill answers only for a task's own
session and the debugging port is off. Reading this file takes no focus, opens nothing and works on the Chrome that
already runs. Only addresses and titles are read; the form contents Chrome keeps beside them are skipped unread.

The format is Chrome's (components/sessions: command_storage_backend.cc, session_service_commands.cc): "SNSS", a
version, then commands: their length (16 bits), a number, their contents. Only the commands that say which window has
which tab at which page are used; one that cannot be read is skipped. A record that is not understood gives no pages.
"""
import struct
from pathlib import Path

SET_TAB_WINDOW, TAB_INDEX, NAVIGATION, SELECTED_NAVIGATION, SELECTED_TAB = 0, 2, 6, 7, 8
WINDOW_TYPE, WINDOW_BOUNDS, TAB_CLOSED, WINDOW_CLOSED = 9, 14, 16, 17
LARGEST = 64 << 20


def words(body, at):
    """A length-prefixed string of a pickle: (text bytes, where the next value starts)."""
    (size,) = struct.unpack_from("<i", body, at)
    at += 4
    if size < 0 or at + size > len(body):
        raise ValueError("string")
    return body[at:at + size], at + (size + 3) // 4 * 4


def navigation(body):
    """(tab, place in its history, address, title) of an UpdateTabNavigation command."""
    tab, index = struct.unpack_from("<ii", body, 4)
    url, at = words(body, 12)
    (count,) = struct.unpack_from("<i", body, at)
    at += 4
    if count < 0 or at + count * 2 > len(body):
        raise ValueError("title")
    return tab, index, url.decode("utf-8", "replace"), body[at:at + count * 2].decode("utf-16-le", "replace")


class Record:
    """What the commands of one session file say, kept as they are appended."""

    def __init__(self):
        self.window_of, self.place, self.pages, self.at = {}, {}, {}, {}     # by tab; pages: {place in history: (url, title)}
        self.selected, self.bounds = {}, {}                                 # by window

    def take(self, command, body):
        ints = lambda n: struct.unpack_from(f"<{n}i", body, 0)               # noqa: E731
        if command == SET_TAB_WINDOW:
            window, tab = ints(2)
            self.window_of[tab] = window
        elif command == TAB_INDEX:
            tab, place = ints(2)
            self.place[tab] = place
        elif command == NAVIGATION:
            tab, index, url, title = navigation(body)
            self.pages.setdefault(tab, {})[index] = (url, title)
        elif command == SELECTED_NAVIGATION:
            tab, index = ints(2)
            self.at[tab] = index
        elif command == SELECTED_TAB:
            window, place = ints(2)
            self.selected[window] = place
        elif command == WINDOW_BOUNDS:
            window, x, y, width, height = ints(5)
            self.bounds[window] = (x, y, width, height)
        elif command == TAB_CLOSED:
            (tab,) = ints(1)
            self.window_of.pop(tab, None)
            self.pages.pop(tab, None)
        elif command == WINDOW_CLOSED:
            (window,) = ints(1)
            self.window_of = {tab: w for tab, w in self.window_of.items() if w != window}

    def windows(self):
        """[{"window", "bounds", "tabs": [{"url", "title", "shown", "of": how many tabs the window has}, ...]}] of the
        windows that are open."""
        found = {}
        for tab, window in self.window_of.items():
            pages = self.pages.get(tab)
            if not pages:
                continue
            url, title = pages.get(self.at.get(tab, max(pages)), pages[max(pages)])
            found.setdefault(window, []).append((self.place.get(tab, 0), url, title))
        out = []
        for window, tabs in sorted(found.items()):
            tabs.sort(key=lambda t: t[0])
            shown = self.selected.get(window, 0)
            out.append({"window": window, "bounds": self.bounds.get(window),
                        "tabs": [{"url": url, "title": title, "shown": place == shown, "of": len(tabs)}
                                 for place, url, title in tabs]})
        return out


class Pages:
    """The pages of one Chrome profile directory, read again only where its record grew."""

    def __init__(self, profile):
        self.profile = Path(profile)
        self.path, self.read, self.rest, self.record = None, 0, b"", Record()
        self.written = 0.0              # when Chrome last wrote what is known here

    def newest(self):
        try:
            return max(self.profile.glob("Sessions/Session_*"), key=lambda p: p.stat().st_mtime)
        except (ValueError, OSError):
            return None

    def windows(self):
        path = self.newest()
        if path is None:
            return []
        try:
            now = path.stat()
            size = now.st_size
            if path != self.path or size < self.read or size > LARGEST:
                self.path, self.read, self.rest, self.record = path, 0, b"", Record()
            if size > LARGEST:
                return []
            with open(path, "rb") as f:
                f.seek(self.read)
                data = self.rest + f.read()
                self.read = f.tell()
            self.written = now.st_mtime
        except OSError:
            return []
        at = 0
        if self.read == len(data):                                          # from the beginning: past the header
            if data[:4] != b"SNSS":
                self.path = None
                return []
            at = 8
        while at + 2 <= len(data):
            (size,) = struct.unpack_from("<H", data, at)
            if size < 1:
                at += 2
                continue
            if at + 2 + size > len(data):
                break                                                       # still being written
            try:
                self.record.take(data[at + 2], data[at + 3:at + 2 + size])
            except (struct.error, ValueError, UnicodeError):
                pass
            at += 2 + size
        self.rest = data[at:]
        self.read_header = True
        return self.record.windows()


def shown_page(windows, title, size=None, asked=None, box=None, others=()):
    """The page a Chrome X window shows: of the windows whose shown tab has that title (the X window's, without
    Chrome's name), the only one, else the one with the X window's size, else the one at the address it was opened
    at. None when it stays open which one it is. `asked`: where the window was opened, for a page without a title. Chrome
    does not always write a title down: such a page is the one at the place of the X window (box), if no other X window of
    this Chrome (others: its title and box) can be meant. "by": how it was found, "title", "asked" or "place". "only": no
    other window shows the same (else it is not known which of them the X window is)."""
    shown = [(w, next((t for t in w["tabs"] if t["shown"]), None)) for w in windows]
    shown = [(w, t) for w, t in shown if t]
    by = "title"
    match = [(w, t) for w, t in shown if (t["title"] or t["url"]) == title or t["title"] == title]
    if len(match) <= sum(1 for name, _ in others if name == title):        # more windows than pages with that title: a page
        match = [(w, t) for w, t in match if t["url"] == asked]            # may call itself what another one is called
    if not match and asked:
        theirs = {name for name, _ in others if name}         # what another window is called is another window's page
        by, match = "asked", [(w, t) for w, t in shown if t["url"] == asked and t["title"] not in theirs]
    if not match and box:
        named = {t["title"] for _, t in shown if t["title"]}
        rivals = [at for name, at in others if tuple(at) == tuple(box) and name not in named]
        here = [(w, t) for w, t in shown if not t["title"] and w["bounds"] and tuple(w["bounds"]) == tuple(box)]
        by, match = "place", here if len(here) == 1 and not rivals else []
    if len(match) > 1 and size:
        match = [(w, t) for w, t in match if w["bounds"] and tuple(w["bounds"][2:]) == tuple(size)] or match
    if len({t["url"] for _, t in match}) > 1 and asked:
        match = [(w, t) for w, t in match if t["url"] == asked] or match
    return {**match[0][1], "only": len(match) == 1, "by": by} if len({t["url"] for _, t in match}) == 1 else None


def page_title(window_title):
    """A Chrome window's title without the browser's name."""
    for tail in (" - Google Chrome", " - Chromium"):
        if window_title.endswith(tail):
            return window_title[:-len(tail)]
    return window_title
