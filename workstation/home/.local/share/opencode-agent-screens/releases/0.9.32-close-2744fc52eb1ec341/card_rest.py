#!/usr/bin/env python3
"""What the side panel held ends when the panel is closed, and what nobody has looked at for long ends by itself, unless
something would be lost.

2026-12-26, the user: "侧栏关掉了但是后台不会关，会无头一直占资源 … 侧栏关了，要求程序也关，不能占资源". Every card of a conversation,
the user's and the agent's, ends (panel_open.py says how its panel stands):

  - CLOSED after its panel was closed; GONE after the last OpenCode window went (it may only be starting anew);
  - not while an agent is at work in that conversation, only once its turn has ended; and what the user has not seen of an
    agent's work is left for UNSEEN, so that whoever comes for it finds it;
  - REST after the user turned to another conversation, as below.

The agents' browser ends too once no page is left in it (Browser): its blank first window kept it running for good, because
only the browser agent itself ended an idle one and that is not running most of the time (13 processes, 480 MB, measured
2026-12-26).

2026-12-22: a window of the user's that nobody has looked at for long, and with which nothing would be lost, ends by itself.

The user, of OpenCode's side panel: "侧栏要记得自己开了什么，而不是关了就忘，然后冲突，后台堆积". Its tab stays: it knows the address or
the program, and opens it again when the user comes back to it. The editors of the panel go the same way (OpenCode's
core/src/pty.ts). The answer to {"op": "cards"} says which windows went like that ("rested"), so that a panel that is open
keeps their tabs; a window its own button or the user closed takes its tab along, as before.

Looked at is a card whose session a side panel shows (panel_watchers.py), or that a client asks for or acts in through the
feed. It stays, however long nobody looks:

  - while an agent works in it, while an agent waits there for the user, and until the user has seen what an agent did last;
  - with something in a field of its page that is not in its address, once anybody typed in it; with a ticked box, once
    anybody pressed something in it; and when the page does not say (what nobody touched has nothing to lose);
  - when nobody knows the address it could be opened at again;
  - while its program works (BUSY); a panel that was closed ends that too, but not a render of Blender's;
  - when it asks something before it closes (unsaved work): what it asks is taken back, and it is left alone as long again.

"""
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote_plus

import blender_card
import card_end
from panel_open import GRACE, Panels, Turns
from card_host import descendants
from cards import Refused, alive
from control_bar import read_json, write_json

REST = float(os.environ.get("OPENCODE_SCREEN_REST_SECONDS") or 30 * 60)      # this long without a look at it
CLOSED = float(os.environ.get("OPENCODE_SCREEN_CLOSED_SECONDS") or 10)       # after its panel was closed (it may only be out of the way for a moment)
GONE = float(os.environ.get("OPENCODE_SCREEN_GONE_SECONDS") or 120)          # after the last OpenCode window went
UNSEEN = float(os.environ.get("OPENCODE_SCREEN_UNSEEN_SECONDS") or 300)      # the same, for what an agent did that the user has not seen
EVERY = min(2.0, REST / 4)              # how often this looks
AGAIN = min(60.0, REST / 4)             # one that has a reason to stay is asked for it again this much later
SILENT = 120.0                          # an agent whose turns nobody tells of (Turns.known) is done this long after its last step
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
    def __init__(self, deck, opener, inputs, about, path=None, panels=None, turns=None):
        super().__init__(daemon=True, name="rest")
        self.deck, self.opener, self.inputs, self.about = deck, opener, inputs, about
        self.panels, self.turns = panels or Panels(), turns or Turns()
        self.browser = Browser(deck, self.turns)
        self.path = Path(path) if path else None            # outlives this feed: whoever asks after a restart hears it, too
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.looked, self.used = {}, {}                     # card id -> when anybody but an agent looked; ... an agent acted
        self.worked = {}                                    # card id -> (when, its program's clock ticks then)
        self.shown = set()                                  # card ids a panel has shown
        self.stands = {}                                    # card id -> (how its panel stands, since when)
        self.later = {}                                     # card id -> not before then (it has a reason to stay)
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
        self.later.pop(card.id, None)
        self.shown.discard(card.id)
        if card.owner == "user" and card.kind != "desktop" and not card.opener and since is not None and \
                time.monotonic() - since > 2 * EVERY + GRACE:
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
        now = time.monotonic()
        with self.deck.lock:
            cards = [c for c in self.deck.cards.values() if c.kind != "desktop"]
        stands = {}
        for card in cards:
            state, before = self.panels.state(card.session, card.id), self.stands.get(card.id)
            stands[card.id] = before if before and before[0] == state else (state, now)
        self.stands = stands
        for card in cards:
            if stands[card.id][0] == "shown":
                self.looked[card.id] = now
                self.worked.pop(card.id, None)
                self.later.pop(card.id, None)
                self.shown.add(card.id)
            elif card.id not in self.looked:
                self.looked[card.id] = now
        for card in cards:
            if self.stopped.is_set():
                return
            if now < self.later.get(card.id, 0.0) or not self.due(card):
                continue
            since = self.looked.get(card.id)
            if since is None:                                       # it closed meanwhile
                continue
            if self.holds(card, since, stands[card.id][0]):
                self.later[card.id] = time.monotonic() + AGAIN
            elif self.due(card):                                    # (what it holds may have taken a while to find out)
                self.end(card, since)
        self.browser.look()

    def acted(self, card):
        """When an agent last did something in it."""
        at = (card.step or {}).get("at") if card.owner == "agent" else None
        return max(self.used.get(card.id, 0.0), time.monotonic() - max(0.0, time.time() - at) if at else 0.0)

    def due(self, card):
        """Whether its time has come: its panel was closed, OpenCode is gone, or the user has long been elsewhere."""
        state = self.panels.state(card.session, card.id)
        since = self.looked.get(card.id)
        if state == "shown" or since is None:
            return False
        relatives, acted, now = self.panels.relatives(card.session, card.id), self.acted(card), time.monotonic()
        if card.owner == "agent" and not any(one.startswith("ses_") for one in relatives) and self.turns.running():
            return False                                    # nobody knows whose it is: whoever works may be at work in it
        if self.turns.running(relatives) or not self.turns.known() and card.owner == "agent" and acted and now - acted < SILENT:
            return False
        begun = max(since, self.turns.last(relatives), acted)
        if state == "away":
            return now - begun >= REST
        before, at = self.stands.get(card.id, (state, now))
        wait = CLOSED if state == "closed" else GONE
        if self.unseen(card, since) or (card.holder or {}).get("state") == "waiting":
            wait = max(wait, UNSEEN)
        return before == state and now - max(begun, at) >= wait

    def unseen(self, card, since):
        """An agent did something in it that the user has not seen (or has not seen it at all)."""
        return card.owner == "agent" and card.id not in self.shown or self.acted(card) > since + 2 * EVERY

    def holds(self, card, since, state="away"):
        """Why it stays, or None; nobody has looked at it `since`, and its panel stands like `state`."""
        holder, away = card.holder or {}, state == "away"
        if (card.info or {}).get("kind") == "blender":
            return "Blender works" if card.session and blender_card.running_work(card.session) else None
        if away and (holder.get("state") == "waiting" or holder.get("who") == "agent" and not self.turns.known()):
            return "an agent has it"
        if away and card.owner == "user" and self.used.get(card.id, 0.0) > since:
            return "the user has not seen what an agent did there"
        if card.kind == "web":
            return self.unsaved(card)
        if (card.info or {}).get("mirror"):         # the program goes on where it is, on the desktop
            return None
        return "it works" if away and self.works(card) else None

    def unsaved(self, card):
        mine = card.owner == "user"
        if mine and (not card.url or card.url_from == "asked" or not card.url.startswith(("http:", "https:", "file:"))):
            return "nobody knows where it is"
        done = self.deck.done.get(card.id, EVERYTHING)
        if not done:
            return None
        found = self.about.filled(card)
        if found is None:           # (an agent's page of which nothing is known: the agent can open it again)
            return "its page does not say what is in it" if mine else None
        if "typed" in done and any(not in_address(text, card.url) for text in found["texts"]) or "typed" in done and found["secret"]:
            return "something is written in it"
        return "something is ticked in it" if "pressed" in done and found["ticked"] else None

    def works(self, card):
        host = (read_json(Path(card.dir) / "host.json") if card.dir else None) or {}
        pid = host.get("pid") if alive(host.get("pid"), host.get("start")) else card.pid if card.owner == "agent" else None
        if not pid:
            return False
        now, used = time.monotonic(), ticks(pid)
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
        self.later[card.id] = time.monotonic() + REST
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


class Browser:
    """The agents' Chrome, ended once nothing is open in it but its blank first window. The browser agent's next call starts it
    again (it keeps its profile: cookies, passwords); the user's own Chrome is another profile and never meant here."""
    EMPTY = float(os.environ.get("OPENCODE_SCREEN_BROWSER_SECONDS") or 20)      # nothing open in it, and no call to it
    AT_WORK = 300.0             # the same, while an agent's turn runs: it may open its next page
    QUITS = 15.0                # it writes its profile before it goes
    BLANK = ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/")

    def __init__(self, deck, turns, state=None):
        self.deck, self.turns, self.since, self.pid = deck, turns, None, None
        self.state = Path(state or os.environ.get("BROWSER_AGENT_STATE") or Path.home() / ".local/state/opencode-browser-agent")
        self.profile = self.state / "chrome"

    def process(self):
        """The browser of the agents' profile, or None: the process its lock names, when it is ours and has that profile."""
        try:
            pid = int(os.readlink(self.profile / "SingletonLock").rsplit("-", 1)[1])
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").split()
        except (OSError, ValueError, IndexError):
            return None
        return pid if f"--user-data-dir={self.profile}" in argv and card_end.mine(pid) else None

    def called(self):
        """How long ago the browser agent was last called (it marks this file at every call)."""
        try:
            return max(0.0, time.time() - (self.state / "browser-activity").stat().st_mtime)
        except OSError:
            return 0.0

    def used(self, pid):
        """Whether a page is open in it, or something is still being fetched."""
        with self.deck.lock:
            cards = [c for c in self.deck.cards.values() if c.pid == pid]
            fetching = any(item.get("state") == "downloading" for item in self.deck.download_list)
        return fetching or any(c.dir or (c.url or "") not in self.BLANK for c in cards)

    def look(self):
        pid = self.process()
        if pid is None or pid != self.pid or self.used(pid):
            self.pid, self.since = pid, time.monotonic()
            return
        wait = self.AT_WORK if self.turns.running() or not self.turns.known() else self.EMPTY
        if min(time.monotonic() - self.since, self.called()) >= wait and self.deck.refresh_for_close() and not self.used(pid):
            self.quit(pid, card_end.process_start(pid))

    def quit(self, pid, start):
        """Asked to end as the browser agent ends an idle one (release_idle_browser)."""
        for sig, wait in ((signal.SIGTERM, self.QUITS), (signal.SIGKILL, 2.0)):
            if not card_end.running(pid, start):
                break
            try:
                os.kill(pid, sig)
            except OSError:
                break
            deadline = time.monotonic() + wait
            while card_end.running(pid, start) and time.monotonic() < deadline:
                time.sleep(0.1)
        self.pid = self.since = None
        print(json.dumps({"agent_browser": "ended", "pid": pid, "why": "no page was open in it"}), file=sys.stderr, flush=True)
