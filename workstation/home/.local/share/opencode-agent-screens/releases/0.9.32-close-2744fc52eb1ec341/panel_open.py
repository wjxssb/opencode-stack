#!/usr/bin/env python3
"""How a conversation's side panel stands now, and whether an agent is at work in it: what card_rest.py needs to end what a
closed panel held (2026-12-26, the user: "侧栏关掉了但是后台不会关，会无头一直占资源 … 侧栏关了，要求程序也关，不能占资源").

Panels: every OpenCode window asks the feed for the cards in one long poll after another ({"op": "cards", "sessions": what its
open panel shows, "present": what it has open even with the panel closed, "panel": {"open", "cards": the windows with a tab
in it}}). The last tells of what belongs to no conversation: what was opened on OpenCode's home screen, also once it was taken
along into one. An OpenCode that does not say it (before 2026-12-26) counts as open on its home screen. A panel's word holds
while its poll lasts and GRACE after: it asks again at once, and one that closed its panel lets go of its poll to say so.

Turns: the in-sight plugin (server-plugin/server.js) says which conversations run now, at every change and every 20 s
({"op": "turns", "from", "running"}). One that is silent for FRESH is no longer believed (its OpenCode ended).

Kept in memory only: whoever starts this anew hears both again within seconds.
"""
import threading
import time

GRACE = 5.0         # between two polls of a panel; a feed or an OpenCode that starts anew has this long to say where it is
FRESH = 60.0        # what a plugin said about the turns holds this long
MOST = 256          # conversations of one word


def names(value):
    return frozenset(item for item in (value or [])[:MOST] if isinstance(item, str) and len(item) <= 100)


class Panels:
    def __init__(self, clock=time.monotonic):
        self.clock, self.lock = clock, threading.Lock()
        self.polls = {}                         # poll -> (shown, open with its panel closed): conversations and card ids
        self.shown_at, self.closed_at = {}, {}  # conversation or card id -> when a poll that said so ended
        self.any_at = clock()
        self.family = {}                        # conversation -> all those of its window (its subagents)

    def begin(self, poll, sessions, present=None, panel=None):
        shown = names(sessions)
        behind = names(present) - shown
        home = not shown and not behind         # OpenCode's home screen, whose panel belongs to no conversation
        told = isinstance(panel, dict)
        cards = names(panel.get("cards")) if told and isinstance(panel.get("cards"), list) else frozenset()
        whole = shown | behind | cards
        if told and not panel.get("open"):
            behind |= cards
        elif home:
            shown = cards | {""}
        elif shown:
            shown |= cards
        elif told:                              # open, with another page of OpenCode in front of it
            behind = frozenset()
        with self.lock:
            self.polls[poll] = shown, behind
            for one in whole:
                self.family[one] = whole
            while len(self.family) > 4 * MOST:
                self.family.pop(next(iter(self.family)))

    def end(self, poll):
        with self.lock:
            shown, behind = self.polls.pop(poll, ((), ()))
            now = self.any_at = self.clock()
            for at, those in ((self.shown_at, shown), (self.closed_at, behind)):
                at.update(dict.fromkeys(those, now))
                for old in [k for k, t in at.items() if now - t > 2 * GRACE]:
                    del at[old]

    def state(self, session, card=None):
        """How the panel stands that shows this conversation or has this card in it: "shown", "closed" (its window is there,
        its panel is not), "away" (OpenCode shows something else) or "gone" (no OpenCode window is open)."""
        mine = {one for one in (session, card) if one}
        with self.lock:
            now = self.clock()

            def said(keys, at, which):
                return any(keys & poll[which] for poll in self.polls.values()) or \
                    any(now - at.get(one, -1e9) < GRACE for one in keys)
            if said(mine, self.shown_at, 0):
                return "shown"
            if said(mine, self.closed_at, 1):
                return "closed"
            if not session and said({""}, self.shown_at, 0):    # nobody's, and the home screen's panel is open
                return "shown"
            return "away" if self.polls or now - self.any_at < GRACE else "gone"

    def relatives(self, session, card=None):
        """The conversations of the same window (its subagents); of a card that has none, those of the panel it is in."""
        with self.lock:
            return frozenset().union(*(self.family.get(one, frozenset()) | {one} for one in (session, card) if one))


class Turns:
    def __init__(self, clock=time.monotonic):
        self.clock, self.lock = clock, threading.Lock()
        self.words = {}             # who said it -> (when, the conversations that run)
        self.ended = {}             # conversation -> when it last ran

    def say(self, who, running):
        with self.lock:
            now = self.clock()
            running = names(running)
            before = self.words.get(who, (0.0, frozenset()))[1]
            self.ended.update(dict.fromkeys(before | running, now))
            self.words[who] = now, running
            while len(self.ended) > 4 * MOST:
                self.ended.pop(next(iter(self.ended)))

    def current(self):
        now = self.clock()
        return [(at, running) for at, running in self.words.values() if now - at < FRESH]

    def known(self):
        """Whether anybody says which conversations run."""
        with self.lock:
            return bool(self.current())

    def running(self, sessions=None):
        """Whether one of these conversations (any at all: None) runs."""
        with self.lock:
            return any(running if sessions is None else running & sessions for _, running in self.current())

    def last(self, sessions):
        """When one of them last ran, or 0.0."""
        with self.lock:
            return max((self.ended.get(one, 0.0) for one in sessions), default=0.0)
