#!/usr/bin/env python3
"""A window of the user's that nobody has looked at for long, and with which nothing would be lost, ends by itself (2026-12-22).

The user, of OpenCode's side panel: "侧栏要记得自己开了什么，而不是关了就忘，然后冲突，后台堆积". Its tab stays: it knows the address or
the program, and opens it again when the user comes back to it. The editors of the panel go the same way (OpenCode's
core/src/pty.ts). The answer to {"op": "cards"} says which windows went like that ("rested"), so that a panel that is open
keeps their tabs; a window its own button or the user closed takes its tab along, as before.

Looked at is a card whose session a side panel shows (panel_watchers.py), or that a client asks for or acts in through the
feed. It stays, however long nobody looks:

  - while an agent has it, while an agent waits there for the user, and until the user has seen what an agent did last;
  - with something in a field of its page that is not in its address, once anybody typed in it; with a ticked box, once
    anybody pressed something in it; and when the page does not say (what nobody touched has nothing to lose);
  - when nobody knows the address it could be opened at again;
  - while its program works (BUSY);
  - when it asks something before it closes (unsaved work): what it asks is taken back, and it is left alone as long again.

Only what the user opened: an agent's page stays until the user or an agent closes it (2026-11-14, the user).
"""
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote_plus

import panel_watchers
from card_host import descendants
from cards import Refused, alive
from control_bar import read_json, write_json

REST = float(os.environ.get("OPENCODE_SCREEN_REST_SECONDS") or 30 * 60)      # this long without a look at it
EVERY = min(20.0, REST / 4)             # how often this looks
CLOSES = 12.0                           # a program that saves its state may take this long to go
BUSY = 0.05                             # a program that uses more of a processor than this is at work
TOLD = 24 * 3600.0                      # a panel that was away hears of it this long
EVERYTHING = frozenset({"typed", "pressed"})        # done in a card this feed did not open itself, as far as anybody knows


def ticks(pid):
    """The processor time a program and all it started have used, in clock ticks."""
    total = 0
    for each in (pid, *descendants(pid)):
        try:
            fields = Path(f"/proc/{each}/stat").read_text().rsplit(")", 1)[1].split()
            total += int(fields[11]) + int(fields[12])
        except (OSError, IndexError, ValueError):
            continue
    return total


def in_address(text, url):
    """Whether what stands in a field is in the page's address, too: the words that were searched for."""
    return bool(url) and " ".join(text.split()) in " ".join(unquote_plus(url).split())


class Rest(threading.Thread):
    def __init__(self, deck, opener, inputs, about, path=None):
        super().__init__(daemon=True, name="rest")
        self.deck, self.opener, self.inputs, self.about = deck, opener, inputs, about
        self.path = Path(path) if path else None            # outlives this feed: whoever asks after a restart hears it, too
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.looked, self.used = {}, {}                     # card id -> when anybody but an agent looked; ... an agent acted
        self.worked = {}                                    # card id -> (when, its program's clock ticks then)
        said = read_json(self.path) if self.path else None
        self.rested = {k: v for k, v in (said or {}).items() if isinstance(v, (int, float))}
        self.held = None

    # ---- for the feed's threads ----------------------------------------------------------------------------------
    def seen(self, ident, by="user"):
        """A client asks for a card, or acts in it."""
        if not isinstance(ident, str):
            return
        if by == "agent":
            self.used[ident] = time.monotonic()
            return
        self.looked[ident] = time.monotonic()

    def gone(self, card):
        """A card closed. One that nobody was looking at went by itself (its program ended, the browser did): the user did not
        close it. A page's own small window (a sign-in) closes itself when it is done."""
        since = self.looked.pop(card.id, None)
        self.used.pop(card.id, None)
        self.worked.pop(card.id, None)
        if card.owner == "user" and card.kind != "desktop" and not card.opener and since is not None and \
                time.monotonic() - since > 2 * EVERY + panel_watchers.GRACE:
            self.tell(card.id)

    def tell(self, ident):
        with self.lock:
            now = time.time()
            self.rested = {k: v for k, v in self.rested.items() if now - v < TOLD}
            self.rested[ident] = now
            self.keep()

    def untell(self, ident):
        with self.lock:
            if self.rested.pop(ident, None) is not None:
                self.keep()

    def keep(self):
        if self.path is None:
            return
        try:
            write_json(self.path, self.rested)
        except OSError:
            pass

    def listed(self):
        """Those that went (one that is only being asked to is still there)."""
        with self.lock:
            now = time.time()
            return sorted(k for k, v in self.rested.items() if now - v < TOLD and k not in self.deck.cards)

    # ---- the thread ----------------------------------------------------------------------------------------------
    def run(self):
        while not self.stopped.wait(EVERY):
            try:
                self.look()
            except Exception as error:  # noqa: BLE001 - said, tried again
                print(json.dumps({"card_rest": "failed", "error": f"{type(error).__name__}: {error}"[:200]}),
                      file=sys.stderr, flush=True)

    def stop(self):
        self.stopped.set()

    def look(self):
        watching, now = panel_watchers.watched(), time.monotonic()
        with self.deck.lock:
            cards = [c for c in self.deck.cards.values() if c.owner == "user" and c.kind != "desktop"]
        for card in cards:
            if (card.session or "") in watching or card.id not in self.looked:
                self.looked[card.id] = now
                self.worked.pop(card.id, None)
        for card in cards:
            since = self.looked.get(card.id)
            if since is None or self.stopped.is_set():              # it closed meanwhile
                continue
            if time.monotonic() - max(since, self.used.get(card.id, 0.0)) >= REST and not self.holds(card, since):
                self.end(card, since)

    def holds(self, card, since):
        """Why it stays, or None; nobody has looked at it `since`."""
        holder = card.holder or {}
        if holder.get("who") == "agent" or holder.get("state") == "waiting":
            return "an agent has it"
        if self.used.get(card.id, 0.0) > since:
            return "the user has not seen what an agent did there"
        if card.kind == "web":
            return self.unsaved(card)
        if (card.info or {}).get("mirror"):         # the program goes on where it is, on the desktop
            return None
        return "it works" if self.works(card) else None

    def unsaved(self, card):
        if not card.url or card.url_from == "asked" or not card.url.startswith(("http:", "https:", "file:")):
            return "nobody knows where it is"
        done = self.deck.done.get(card.id, EVERYTHING)
        if not done:
            return None
        found = self.about.filled(card)
        if found is None:
            return "its page does not say what is in it"
        if "typed" in done and any(not in_address(text, card.url) for text in found["texts"]) or "typed" in done and found["secret"]:
            return "something is written in it"
        return "something is ticked in it" if "pressed" in done and found["ticked"] else None

    def works(self, card):
        host = (read_json(Path(card.dir) / "host.json") if card.dir else None) or {}
        if not alive(host.get("pid"), host.get("start")):
            return False
        now, used = time.monotonic(), ticks(host["pid"])
        before = self.worked.get(card.id)
        self.worked[card.id] = now, used
        return before is None or used - before[1] > BUSY * (now - before[0]) * os.sysconf("SC_CLK_TCK")

    def end(self, card, since):
        """Asked to close as its own close button asks. The tab is told of it before the window goes."""
        self.tell(card.id)
        closed = False
        try:
            closed = self.opener.close({"card": card.id}).get("closed") is True or self.opener.until_gone(card, CLOSES)
        except Refused as refused:
            closed = refused.code == "NO_CARD"
        if closed:
            return
        # It asks something first, or does not answer: it stays, as it was.
        self.untell(card.id)
        self.opener.unanswered.pop(self.opener.window_key(card), None)
        if card.dir:
            (Path(card.dir) / "closing").unlink(missing_ok=True)
        if self.looked.get(card.id) == since:
            self.looked[card.id] = time.monotonic()
            self.take_back(card)

    def take_back(self, card):
        from card_input import Held
        if self.held is None:
            self.held = Held()
            self.inputs.helds.add(self.held)
        try:
            self.inputs.keyboard({"op": "key", "card": card.id, "key": "Escape"}, self.held, tell=False)
        except Exception:  # noqa: BLE001 - it went after all, or stands still
            pass
