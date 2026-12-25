#!/usr/bin/env python3
"""Record every change on the agent screen (:418), from several angles, into the screen journal (screen_journal.py).

The X server says which rectangles changed (DAMAGE), so nothing is polled and an idle screen costs nothing. A changed
rectangle of the screen belongs to the window on top where it changed, and what our own bars and side panel draw is no
window's change: a control bar's 「上一步：… （N 秒前）」 ticks every second (2026-11-10: it had been journaled as an app
change of every window under it, once a second). One card is on the stage and the others work under the curtain
(agent_screens.py), so every card's window is also watched as a window of its own (each is drawn off-screen:
Composite): what a window draws is its change wherever it is, and putting another window on the stage is nobody's
change. The screen's changes add what is drawn over the card on the stage by windows that are no cards (a menu, a
tooltip). A card on the stage is read from the screen, one under the curtain from its window's and its bar's own
images. A window that reports all of itself as changed (it was just uncovered, or its app repaints everything for a
small change) is compared with its last recorded image, square by square, and the change is where they differ. Each
change becomes one event for its card (a window and its control bar) with:
  context   the whole card as the user sees it in Agent 屏幕 when it is on the stage, bar included (JPEG, at most
            1600 px)
  detail    the changed area at full resolution (lossless PNG)
  regions   the changed rectangles, relative to the card, and the share of the card they cover
  previous  the card's previous context frame (the "before" of this change)
  who       the card's owner (sbx_<id> / capkit:<title> / lease:<id> / window:<title>) and OpenCode session (from its
            card.json, when its server wrote one), who held it (control.json) and what caused the change: agent (its
            step from activity.json), human (input arrived through the view) or app
Windows appearing, renaming or closing and control changes (我来操作 / 交还 Agent, with the epoch, the user's note,
how an asked step ended and the server's summary of what changed while the user held it) are events of their own, and
so is a click or key the shield kept off a window the agent holds (refused, actor human: the bar's hint.json).

A window the user opened in OpenCode's side panel (its card.json says "private") is theirs: while they hold it nothing
of it is recorded, no picture and no title, nor of its dialogs; from a hand-over to an agent until the user has it back it
is recorded like any other. Of a window that is not tagged as anybody's yet nothing is recorded for a second: a window that
a page of the user's opens (a sign-in) is known as theirs only a moment after it is there (2026-11-24, the review: such a
window's title and picture, and the user's file dialogs, were in the journal).

Cost stays bounded: a card is captured once it has been quiet for QUIET seconds, or every INTERVAL seconds while it
keeps changing, and a card that has been changing for a long time (video, spinners) is captured ever more rarely;
frames identical to one of the card's last few are not stored again; at most MAX_RATE captures per second overall;
the process runs at low CPU priority and the journal enforces its retention and size budget every hour.

  agent_recorder.py --display :418 --auth <Xauthority> [--journal DIR]
"""
import argparse
import hashlib
import json
import os
import select
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agent_screens import (MIN_SIZE, PANEL_CARD, is_curtain, open_display, ours, owner_of, pair, panel_cards_dir,  # noqa: E402
                           panel_of, read_pixels, read_windows, session_of, text_property, unsure_property, window_pid)
from screen_journal import Journal  # noqa: E402

QUIET = 0.25           # a card is captured this long after its last change...
INTERVAL = (1.0, 5.0, 30.0)   # ...or at most this often while it keeps changing: first 10 s, up to 2 min, beyond
MAX_RATE = 6.0         # captures per second, all cards together
RECENT = 4             # frames identical to one of a card's last RECENT are not stored again
PAD = 24               # pixels around the changed area in the detail view
HUMAN_WINDOW = 1.5     # a change this soon after input through the view is the user's
AGENT_WINDOW = 2.5     # ... after the agent's step started (activity.json), the agent's
KEYFRAME_EVERY = 600   # one plain change per card per this many seconds is kept when old changes are thinned
HINT_FRESH = 5.0       # a hint.json older than this when its card is first seen was written before the recorder looked
NOBODYS = 1.0          # a window without a tag may turn out to be the user's this long after it came
SETTLE = 0.3           # a change of the screen waits this long for the news that the windows were restacked...
RESTACK = 0.6          # ...and one this close to a restack is the stage changing, nobody's change
SQUARE = 64            # pixels: the squares a window's image is compared by when it says all of it changed
WHOLE = 0.9            # a changed rectangle covering this share of the window counts as all of it
GC_EVERY = 3600
RAW = None             # XI2 raw event struct, see watch_input


def union(rects):
    xs = [r[0] for r in rects] + [r[0] + r[2] for r in rects]
    ys = [r[1] for r in rects] + [r[1] + r[3] for r in rects]
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


def clip(rect, bounds):
    x, y, w, h = rect
    bx, by, bw, bh = bounds
    x0, y0, x1, y1 = max(x, bx), max(y, by), min(x + w, bx + bw), min(y + h, by + bh)
    return (x0, y0, x1 - x0, y1 - y0) if x1 > x0 and y1 > y0 else None


def subtract(rect, cut):
    """The parts of rect outside cut: at most four rectangles."""
    inside = clip(cut, rect)
    if not inside:
        return [rect]
    x, y, w, h = rect
    cx, cy, cw, ch = inside
    parts = ((x, y, w, cy - y), (x, cy + ch, w, y + h - cy - ch), (x, cy, cx - x, ch), (cx + cw, cy, x + w - cx - cw, ch))
    return [p for p in parts if p[2] > 0 and p[3] > 0]


def within(rect, box):
    return bool(box) and rect[0] >= box[0] and rect[1] >= box[1] and rect[0] + rect[2] <= box[0] + box[2] \
        and rect[1] + rect[3] <= box[1] + box[3]


def squares(image):
    """{(column, row): digest} of an image cut into SQUARE-pixel squares."""
    width, height = image.size
    return {(cx, cy): hashlib.blake2b(image.crop((cx * SQUARE, cy * SQUARE, min(width, (cx + 1) * SQUARE),
                                                  min(height, (cy + 1) * SQUARE))).tobytes(), digest_size=8).digest()
            for cy in range(-(-height // SQUARE)) for cx in range(-(-width // SQUARE))}


def differing(before, after, size):
    """Where two images' squares differ, as rectangles (runs of squares along each row)."""
    width, height = size
    found = []
    for cy in sorted({cy for _, cy in after}):
        run = None
        for cx in range(-(-width // SQUARE) + 1):
            differs = (cx, cy) in after and before.get((cx, cy)) != after[(cx, cy)]
            if differs and run is None:
                run = cx
            elif not differs and run is not None:
                found.append((run * SQUARE, cy * SQUARE, min(width, cx * SQUARE) - run * SQUARE,
                              min(height, (cy + 1) * SQUARE) - cy * SQUARE))
                run = None
    return found


def on_top(rect, layers):
    """[(card, part)]: whose change a changed rectangle is. layers are (rect, card or None) from the top of the stack
    down, and each takes what is left of the rectangle inside it; None is one of our bars, whose drawing is nobody's
    change. What lies under no layer (the backdrop, a menu over it) is nobody's either."""
    left, found = [rect], []
    for area, card in layers:
        inside = [p for p in (clip(r, area) for r in left) if p]
        if not inside:
            continue
        if card is not None:
            found += [(card, p) for p in inside]
        left = [q for r in left for q in subtract(r, area)]
        if not left:
            break
    return found


class Card:
    """One window on the agent screen with its bar (if any): where it is, what it is, its capture state."""

    def __init__(self, win, bar):
        self.win, self.bar = win, bar
        self.title = win.title
        self.owner = owner_of(win.title)
        self.rect = (win.x, win.y - (bar.h if bar else 0), win.w, win.h + (bar.h if bar else 0))
        self.damage, self.first, self.last, self.captured = [], 0.0, 0.0, 0.0
        self.streak = 0.0                     # since when the card has been changing without a pause
        self.recent, self.previous, self.last_keyframe = [], None, 0.0
        self.hidden, self.watch = False, None  # under the curtain; the DAMAGE of its own window
        self.own, self.before = [], (None, 0.0)   # what its window drew since the last capture; the area before that
        self.squares = None                    # its last recorded image, by squares: (size, {(column, row): digest})
        self.came, self.told = 0.0, False      # when it was first seen; whether the journal knows that it is there

    @property
    def inside(self):
        """Where the window's own content begins (the frame less the window manager's decoration)."""
        return self.win.x + self.win.extents[0], self.win.y + self.win.extents[2]

    def due(self, now):
        if not self.damage or not self.told:
            return False
        if now - self.last >= QUIET:
            return True
        busy = now - self.streak
        interval = INTERVAL[0] if busy < 10 else INTERVAL[1] if busy < 120 else INTERVAL[2]
        return now - self.captured >= interval


class Recorder:
    def __init__(self, display_name, auth, journal):
        self.d, self.atoms = open_display(display_name, auth)
        self.journal = journal
        self.cards, self.sessions, self.control, self.hinted = {}, {}, {}, {}
        self.windows, self.looked = {}, {}   # every window at the last look; what never changes of them (read_windows)
        self.unsure = set()                  # windows that may be the user's (cards.mark_unsure): nothing of them is recorded
        self.layers = []                     # (rect, card or None for our bars), top of the stack first: see on_top
        self.stacked = None                  # the windows' stacking order the layers were read from
        self.restacked, self.waiting = 0.0, []   # when the stacking last changed; the screen's changes not yet looked at
        self.person_at, self.tokens, self.refill = 0.0, MAX_RATE, time.monotonic()
        from Xlib.ext import composite, damage
        self.stacking = self.d.intern_atom("_NET_CLIENT_LIST_STACKING")
        self.root = self.d.screen().root
        self.screen = (0, 0, self.d.screen().width_in_pixels, self.d.screen().height_in_pixels)
        self.d.set_error_handler(lambda *_: None)      # a window that closed between two requests
        try:
            # Every window drawn off-screen (as agent_screens.py asks too): a card under the curtain is whole
            self.d.composite_query_version()
            self.root.composite_redirect_subwindows(composite.RedirectAutomatic)
        except Exception:  # noqa: BLE001 - no Composite: only what is on the screen is recorded
            pass
        self.d.damage_query_version()      # the protocol requires this handshake before any other DAMAGE request
        self.level = damage.DamageReportDeltaRectangles
        self.damage = self.root.damage_create(self.level)
        from Xlib import X
        self.root.change_attributes(event_mask=X.PropertyChangeMask)     # the stacking order is a property of the root
        self.property_event = X.PropertyNotify
        self.damage_event = self.d.extension_event.DamageNotify
        self.xi = self.watch_input()
        self.d.flush()
        self.refresh(time.time())

    def watch_input(self):
        """Input through the Agent 屏幕 view reaches :418 as XTEST events from x11vnc; agents never send input here
        (sandboxes use their own screens, the agent Chrome its debugging protocol), so any input here is the user's."""
        from Xlib.ext import xinput
        from Xlib.protocol import rq
        global RAW
        RAW = rq.Struct(rq.Card16("deviceid"), rq.Card32("time"), rq.Card32("detail"), rq.Card16("sourceid"),
                        rq.Card16("valuators_len"), rq.Card32("flags"), rq.Pad(4))
        try:
            opcode = self.d.query_extension("XInputExtension").major_opcode
            for evtype in (xinput.RawButtonPress, xinput.RawKeyPress):
                self.d.ge_add_event_data(opcode, evtype, RAW)
            self.root.xinput_select_events([(xinput.AllMasterDevices, xinput.RawButtonPressMask | xinput.RawKeyPressMask)])
            return opcode
        except Exception:  # noqa: BLE001 - no XInput2: changes are then attributed to the agent or the app only
            return None

    # ---- what is on the screen ----------------------------------------------------------------------------------
    def refresh(self, now):
        self.windows = windows = read_windows(self.d, self.atoms, self.looked)
        pairs = pair(windows)
        bars = set(pairs.values())
        seen = {}
        owned = {wid: panel_of(win, windows) for wid, win in windows.items()}
        for wid, win in windows.items():
            if wid in bars or ours(win) or win.w < MIN_SIZE[0] or win.h < MIN_SIZE[1]:
                continue
            bar = windows.get(pairs.get(wid))
            card = self.cards.get(wid)
            own = owned[wid]
            tagged = bool(own or win.card or bar)
            if own:
                win.card = own                      # known as that from here on, whatever it is called
                if self.private(own):
                    win.title = f"panel:{own}"      # what the user looks at there is not told
            if card is not None and card.win.frame != win.frame:
                self.gone(card, now)                # the X server gave its id to another window
                card = None
                self.unsure.discard(wid)
            if not tagged and (card is None or not card.told) and self.marked_unsure(wid):
                self.unsure.add(wid)
            if wid in self.unsure and not tagged:
                win.title = f"unsure:{wid:x}"       # it may be the user's: what it is called is not told
            if card is None:
                card = Card(win, bar)
                card.came = now
            elif card.title != win.title or card.win.x != win.x or card.win.y != win.y or bool(card.bar) != bool(bar):
                if card.title != win.title and card.told:
                    self.journal.event("window", "recorder", t=now, card=win.title, owner=owner_of(win.title),
                                       actor="app", change="renamed", before=card.title)
                fresh = Card(win, bar)
                fresh.recent, fresh.previous, fresh.last_keyframe = card.recent, card.previous, card.last_keyframe
                fresh.hidden, fresh.watch, fresh.squares = card.hidden, card.watch, card.squares
                fresh.came, fresh.told = card.came, card.told
                fresh.damage, fresh.first, fresh.last, fresh.streak = \
                    ([], 0.0, 0.0, 0.0) if card.told else (card.damage, card.first, card.last, card.streak)
                card = fresh
            if not card.told and (tagged or now - card.came >= NOBODYS):
                card.told = True
                self.journal.event("window", "recorder", t=card.came, card=win.title, owner=card.owner, actor="app",
                                   change="appeared", rect=list(card.rect), controlled=bar is not None)
            if card.watch is None:
                try:
                    card.watch = self.d.create_resource_object("window", wid).damage_create(self.level)
                except Exception:  # noqa: BLE001 - closed
                    pass
            seen[wid] = card
            if bar is not None:
                self.watch_control(card, bar.wid, now)
                self.watch_hint(card, now)
        for wid, card in self.cards.items():
            if wid not in seen:
                self.gone(card, now)
        self.cards = seen
        self.unsure &= set(seen)
        self.sessions = {bar: s for bar, s in self.sessions.items() if bar in bars}
        self.hinted = {wid: ts for wid, ts in self.hinted.items() if wid in seen}
        # What is on the screen, from the top of the stack down to the curtain: what lies under it is not visible
        self.stacked = self.stacking_now()
        order = list(self.stacked) if self.stacked is not None else list(windows)       # bottom to top
        self.layers, visible = [], set()
        for wid in reversed(order):
            win = windows.get(wid)
            if win is None or not (wid in seen or ours(win)):
                continue
            self.layers.append(((win.x, win.y, win.w, win.h), seen.get(wid)))
            visible.add(wid)
            if is_curtain(win):
                break
        for wid, card in seen.items():
            card.hidden = wid not in visible

    def gone(self, card, now):
        if card.told:
            self.journal.event("window", "recorder", t=now, card=card.title, owner=card.owner, actor="app", change="closed")
        if card.watch is not None:
            self.d.damage_destroy(card.watch)

    def marked_unsure(self, wid):
        try:
            w = self.d.create_resource_object("window", wid)
            return unsure_property(w, self.d.intern_atom("_OPENCODE_UNSURE"))
        except Exception:  # noqa: BLE001 - gone
            return True

    def stacking_now(self):
        from Xlib import X
        stacking = self.root.get_full_property(self.stacking, X.AnyPropertyType)
        return tuple(int(wid) for wid in stacking.value) if stacking else None

    def session(self, bar):
        if bar not in self.sessions:
            self.sessions[bar] = session_of(window_pid(self.d, self.atoms, bar))
        return self.sessions[bar]

    @staticmethod
    def private(own, control=None):
        """Whether a window the user opened in the panel is theirs now (its control.json, whoever holds it)."""
        try:
            directory = panel_cards_dir() / own
            info = json.loads((directory / "card.json").read_text())
            control = json.loads((directory / "control.json").read_text())
            return bool(info.get("private")) and control.get("mode") != "agent"
        except (OSError, ValueError, AttributeError):
            return True                     # not said yet, or not any more: not recorded

    def own(self, card):
        """The card of the user's that a window (or the one its dialog belongs to) is, asked anew: it may have got its tag
        since the last look."""
        win, own = card.win, panel_of(card.win, self.windows)
        for _ in range(6):
            if own or win is None:
                break
            tag = text_property(self.d.create_resource_object("window", win.wid), self.atoms["_OPENCODE_CARD"])
            own = tag if tag and PANEL_CARD.fullmatch(tag) else None
            win = self.windows.get(win.leader)
        return own

    def read(self, card, name):
        own = panel_of(card.win, self.windows)
        session = self.session(card.bar.wid) if card.bar else panel_cards_dir() / own if own else None
        if not session:
            return {}
        try:
            value = json.loads((session / name).read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def identity(self, card):
        """(owner, OpenCode session) of a card: its card.json when its server wrote one, else from the title."""
        info = self.read(card, "card.json")
        owner = info.get("owner") if isinstance(info.get("owner"), str) else card.owner
        session = info.get("session") if isinstance(info.get("session"), str) else None
        return owner, session

    def watch_control(self, card, bar, now):
        state = self.read(card, "control.json")
        key = (state.get("mode"), state.get("by"), state.get("ts"), state.get("epoch"))
        if state and self.control.get(card.win.wid) not in (None, key):
            owner, session = self.identity(card)
            extra = {k: state[k] for k in ("epoch", "note", "outcome", "answered", "previous", "handback")
                     if state.get(k) is not None}
            self.journal.event("control", "recorder", t=state.get("ts") or now, card=card.title, owner=owner,
                               session=session,
                               actor="human" if str(state.get("by", "")).startswith("human") else "agent",
                               mode=state.get("mode"), by=state.get("by"), reason=state.get("reason"), **extra)
        if state:
            self.control[card.win.wid] = key

    def watch_hint(self, card, now):
        """The shield over a window the agent holds caught a click or key of the user's (agent_screens.py wrote
        hint.json and the bar points at 「我来操作」): the user's input, refused. The bar's hint is not a change of the
        window, so this event is its record."""
        hint = self.read(card, "hint.json")
        ts = hint.get("ts")
        if not isinstance(ts, (int, float)) or self.hinted.get(card.win.wid) == ts:
            return
        first = card.win.wid not in self.hinted
        self.hinted[card.win.wid] = ts
        if first and now - ts > HINT_FRESH:
            return
        owner, session = self.identity(card)
        state = self.read(card, "control.json")
        self.journal.event("refused", "recorder", t=ts, card=card.title, owner=owner, session=session, actor="human",
                           what=hint.get("what"), reason="SHIELDED", mode=state.get("mode"), epoch=state.get("epoch"))

    # ---- changes ------------------------------------------------------------------------------------------------
    def damaged(self, card, part, now):
        if not card.damage:
            card.first = now
            if now - card.last > 2.0:
                card.streak = now
        card.damage.append(part)
        card.last = now

    def drawn(self, card, rect, now):
        """A card's own window drew in rect (relative to the window): its change, on the stage or under the curtain."""
        x, y = card.inside
        part = (x + rect[0], y + rect[1], rect[2], rect[3])
        card.own.append(part)
        self.damaged(card, part, now)

    def settle(self, now):
        """The screen's changes that waited SETTLE: what a card's own window drew is known already (drawn); the rest
        of a visible card's part was drawn over it by a window that is no card (a menu, a tooltip). A change of the
        screen next to a restack is the stage showing another window."""
        ready = [(rect, t) for rect, t in self.waiting if now - t >= SETTLE]
        self.waiting = self.waiting[len(ready):]
        for rect, t in ready:
            if abs(t - self.restacked) < RESTACK:
                continue
            for card, part in on_top(rect, self.layers):
                known = union(card.own) if card.own else None
                earlier = card.before[0] if t - card.before[1] < 1.0 else None
                if not card.hidden and not within(part, known) and not within(part, earlier):
                    self.damaged(card, part, t)

    def cause(self, card, now):
        # A card the agent holds is shielded (agent_screens.py): input through the view does not reach it, so only a
        # card the user holds, or one without a bar, can be changed by the user.
        state = self.read(card, "control.json")
        hand = self.read(card, "person.json").get("ts")       # text that went straight into a nested screen
        hand = hand if isinstance(hand, (int, float)) else 0.0
        if (not state or state.get("mode") == "human") and now - max(self.person_at, hand) < HUMAN_WINDOW:
            return "human", None
        activity = self.read(card, "activity.json")
        if isinstance(activity.get("ts"), (int, float)) and now - activity["ts"] < AGENT_WINDOW:
            return "agent", activity.get("step")
        return "app", None

    def capture(self, card, now):
        from PIL import Image
        from Xlib import X
        g = self.root.get_geometry()           # the screen follows the Agent 屏幕 window (RandR): its size now
        self.screen = (0, 0, g.width, g.height)
        rect = clip(card.rect, self.screen)
        damage, card.damage = card.damage, []
        card.own, card.before = [], (union(card.own) if card.own else None, now)
        own_card = self.own(card)
        if own_card and self.private(own_card) or not (own_card or card.win.card or card.bar) and (
                card.win.wid in self.unsure or self.marked_unsure(card.win.wid)):
            card.captured, card.previous, card.squares = now, None, None
            return
        if not rect:
            return
        x, y, w, h = rect
        card.captured = now

        def pixels(drawable, box, origin):
            """box (screen coordinates) of a drawable whose top left is at origin, as an image."""
            raw = read_pixels(drawable, box[0] - origin[0], box[1] - origin[1], box[2], box[3])
            return Image.frombytes("RGB", (box[2], box[3]), raw, "raw", "BGRX")

        own = clip((card.win.x, card.win.y, card.win.w, card.win.h), self.screen)     # the window without its bar
        try:
            if card.hidden:
                # Under the curtain: the card as it would look on the stage, from its window's and its bar's own images
                image = Image.new("RGB", (w, h))
                bar = clip((card.bar.x, card.bar.y, card.bar.w, card.bar.h), self.screen) if card.bar else None
                for box, window, origin in ((own, self.frame_of(card.win.wid), (card.win.x, card.win.y)),
                                            (bar, card.bar and self.d.create_resource_object("window", card.bar.wid),
                                             card.bar and (card.bar.x, card.bar.y))):
                    if box:
                        image.paste(pixels(window, box, origin), (box[0] - x, box[1] - y))
            else:
                image = pixels(self.root, rect, (0, 0))
        except Exception:  # noqa: BLE001 - the window closed
            return
        # Compared without the bar: its text changes by itself, and the card looks the same on the stage and under
        # the curtain (a card that only changed places is not stored again)
        seen = image.crop((own[0] - x, own[1] - y, own[0] - x + own[2], own[1] - y + own[3])) if own else image
        digest = hashlib.blake2b(seen.tobytes(), digest_size=16).digest()
        if digest in card.recent:
            return                      # the card went back to a state already stored (a caret blink, a hover)
        card.recent = (card.recent + [digest])[-RECENT:]
        earlier, card.squares = card.squares, (seen.size, squares(seen))
        if own and earlier and earlier[0] == seen.size:
            whole = [r for r in damage if (clip(r, own) or (0, 0, 0, 0))[2] * (clip(r, own) or (0, 0, 0, 0))[3]
                     >= WHOLE * own[2] * own[3]]
            if whole:
                # It said all of it changed: the change is where it differs from its last recorded image
                damage = [r for r in damage if r not in whole] + [
                    (own[0] + r[0], own[1] + r[1], r[2], r[3]) for r in differing(earlier[1], card.squares[1], seen.size)]
        if not damage:
            return
        changed = union(damage)
        box = clip((changed[0] - PAD, changed[1] - PAD, changed[2] + 2 * PAD, changed[3] + 2 * PAD), rect)
        context = self.journal.put_image(image, lossless=False, max_side=1600)
        detail = self.journal.put_image(image.crop((box[0] - x, box[1] - y, box[0] - x + box[2], box[1] - y + box[3])))
        area = sum(r[2] * r[3] for r in damage[:200])
        actor, step = self.cause(card, now)
        state = self.read(card, "control.json")
        owner, session = self.identity(card)
        keyframe = actor != "app" or now - card.last_keyframe >= KEYFRAME_EVERY or area > 0.3 * w * h
        if keyframe:
            card.last_keyframe = now
        self.journal.event(
            "change", "recorder", t=card.first, card=card.title, owner=owner, session=session, actor=actor, step=step,
            keyframe=keyframe, until=now,
            frames={"context": context, "detail": {**detail, "at": [box[0] - x, box[1] - y]},
                    **({"previous": {"sha256": card.previous}} if card.previous else {})},
            regions=[[r[0] - x, r[1] - y, r[2], r[3]] for r in damage[:50]], regions_total=len(damage),
            changed_share=round(min(1.0, area / (w * h)), 4), card_rect=[x, y, w, h], on_stage=not card.hidden,
            control={"mode": state.get("mode"), "by": state.get("by"), "epoch": state.get("epoch")} if state else None)
        card.previous = context["sha256"]

    # ---- the loop -----------------------------------------------------------------------------------------------
    def frame_of(self, wid):
        """The window manager's frame of a window (the root's child that holds it): drawn off-screen as one image."""
        window = self.d.create_resource_object("window", wid)
        for _ in range(8):
            parent = window.query_tree().parent
            if not parent or parent.id in (0, self.root.id):
                return window
            window = parent
        return window

    def handle(self, event, now):
        if event.type == self.damage_event:
            a = event.area
            if event.drawable.id == self.root.id:
                self.waiting.append(((a.x, a.y, a.width, a.height), now))
            elif event.drawable.id in self.cards:
                self.drawn(self.cards[event.drawable.id], (a.x, a.y, a.width, a.height), now)
        elif event.type == self.property_event and event.atom == self.stacking:
            self.restacked = now
            self.refresh(now)
        elif self.xi is not None and getattr(event, "extension", None) == self.xi:
            self.person_at = now

    def run(self, stop):
        fd = self.d.fileno()
        last_refresh = last_gc = 0.0
        while not stop:
            select.select([fd], [], [], 0.1)
            now = time.time()
            while self.d.pending_events():
                self.handle(self.d.next_event(), now)
            self.d.damage_subtract(self.damage)   # clear: report only what changes from here on
            for card in self.cards.values():
                if card.watch is not None:
                    self.d.damage_subtract(card.watch)
            if now - last_refresh > 1.0:
                self.refresh(now)
                last_refresh = now
            self.settle(now)
            mono = time.monotonic()
            self.tokens = min(MAX_RATE, self.tokens + (mono - self.refill) * MAX_RATE)
            self.refill = mono
            for card in sorted(self.cards.values(), key=lambda c: c.first):
                if self.tokens >= 1 and card.due(now):
                    if self.stacking_now() != self.stacked:
                        self.restacked = now
                        self.refresh(now)     # the stage changed: where this card is read from is looked at again
                    self.tokens -= 1
                    self.capture(card, now)
            if now - last_gc > GC_EVERY:
                last_gc = now
                self.journal.event("note", "recorder", t=now, actor="app", gc=self.journal.gc())


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--display", default=os.environ.get("OPENCODE_AGENT_DISPLAY", ":418"))
    ap.add_argument("--auth", default=os.environ.get(
        "OPENCODE_AGENT_XAUTHORITY", str(Path.home() / ".local/state/opencode-browser-private-display/Xauthority")))
    ap.add_argument("--journal", default=None)
    a = ap.parse_args(argv)
    try:
        os.nice(10)
    except OSError:
        pass
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    Recorder(a.display, a.auth, Journal(a.journal)).run(stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
