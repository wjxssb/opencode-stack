#!/usr/bin/env python3
"""Record every change on the agent screen (:418), from several angles, into the screen journal (screen_journal.py).

The X server says which rectangles changed (DAMAGE), so nothing is polled and an idle screen costs nothing. A changed
rectangle belongs to the window on top where it changed (one-size sandbox windows larger than their tile overlap their
neighbours), and what our own bars draw is no window's change: a control bar's 「上一步：… （N 秒前）」 ticks every
second, the screen bar shows its settings (2026-11-10: both had been journaled as app changes of every window under
them, once a second each). Each change becomes one event for its card (a window and its control bar) with:
  context   the whole card as the user sees it in Agent 屏幕, bar included (JPEG, at most 1600 px)
  detail    the changed area at full resolution (lossless PNG)
  regions   the changed rectangles, relative to the card, and the share of the card they cover
  previous  the card's previous context frame (the "before" of this change)
  who       the card's owner (sbx_<id> / capkit:<title> / lease:<id> / window:<title>) and OpenCode session (from its
            card.json, when its server wrote one), who held it (control.json) and what caused the change: agent (its
            step from activity.json), human (input arrived through the view) or app
Windows appearing, renaming or closing and control changes (我来操作 / 交还 Agent, with the epoch, the user's note,
how an asked step ended and the server's summary of what changed while the user held it) are events of their own, and
so is a click or key the shield kept off a window the agent holds (refused, actor human: the bar's hint.json).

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
import re
import select
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agent_screens import (BAR_PREFIX, MIN_SIZE, SCREEN_BAR_TITLE, open_display, pair, read_windows,  # noqa: E402
                           session_of, window_pid)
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
GC_EVERY = 3600
SANDBOX = re.compile(r"sbx_[0-9a-f]{8}")
RAW = None             # XI2 raw event struct, see watch_input


def owner_of(title):
    found = SANDBOX.search(title)
    if found:
        return found.group(0)
    if re.search(r" \[\d+x\d+ @[\d.]+x\]$", title):
        return "capkit:" + re.sub(r" \[\d+x\d+ @[\d.]+x\]$", "", title)
    return "window:" + title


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

    def due(self, now):
        if not self.damage:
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
        self.layers = []                     # (rect, card or None for our bars), top of the stack first: see on_top
        self.person_at, self.tokens, self.refill = 0.0, MAX_RATE, time.monotonic()
        from Xlib.ext import damage
        self.stacking = self.d.intern_atom("_NET_CLIENT_LIST_STACKING")
        self.root = self.d.screen().root
        self.screen = (0, 0, self.d.screen().width_in_pixels, self.d.screen().height_in_pixels)
        self.d.damage_query_version()      # the protocol requires this handshake before any other DAMAGE request
        self.damage = self.root.damage_create(damage.DamageReportDeltaRectangles)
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
        windows = read_windows(self.d, self.atoms)
        pairs = pair(windows)
        bars = set(pairs.values())
        seen = {}
        for wid, win in windows.items():
            if wid in bars or win.title.startswith(BAR_PREFIX) or win.w < MIN_SIZE[0] or win.h < MIN_SIZE[1]:
                continue
            bar = windows.get(pairs.get(wid))
            card = self.cards.get(wid)
            if card is None:
                card = Card(win, bar)
                self.journal.event("window", "recorder", t=now, card=win.title, owner=card.owner, actor="app",
                                   change="appeared", rect=list(card.rect), controlled=bar is not None)
            elif card.title != win.title or card.win.x != win.x or card.win.y != win.y or bool(card.bar) != bool(bar):
                if card.title != win.title:
                    self.journal.event("window", "recorder", t=now, card=win.title, owner=owner_of(win.title),
                                       actor="app", change="renamed", before=card.title)
                fresh = Card(win, bar)
                fresh.recent, fresh.previous, fresh.last_keyframe = card.recent, card.previous, card.last_keyframe
                card = fresh
            seen[wid] = card
            if bar is not None:
                self.watch_control(card, bar.wid, now)
                self.watch_hint(card, now)
        for wid, card in self.cards.items():
            if wid not in seen:
                self.journal.event("window", "recorder", t=now, card=card.title, owner=card.owner, actor="app",
                                   change="closed")
        self.cards = seen
        self.sessions = {bar: s for bar, s in self.sessions.items() if bar in bars}
        self.hinted = {wid: ts for wid, ts in self.hinted.items() if wid in seen}
        from Xlib import X
        stacking = self.root.get_full_property(self.stacking, X.AnyPropertyType)
        order = [int(wid) for wid in stacking.value] if stacking else list(windows)     # bottom to top
        self.layers = [((win.x, win.y, win.w, win.h), seen.get(wid)) for wid, win in
                       ((wid, windows.get(wid)) for wid in reversed(order)) if win is not None and
                       (wid in seen or wid in bars or win.title.startswith(BAR_PREFIX) or win.title == SCREEN_BAR_TITLE)]

    def session(self, bar):
        if bar not in self.sessions:
            self.sessions[bar] = session_of(window_pid(self.d, self.atoms, bar))
        return self.sessions[bar]

    def read(self, card, name):
        session = self.session(card.bar.wid) if card.bar else None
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
    def damaged(self, rect, now):
        for card, part in on_top(rect, self.layers):
            if not card.damage:
                card.first = now
                if now - card.last > 2.0:
                    card.streak = now
            card.damage.append(part)
            card.last = now

    def cause(self, card, now):
        # A card the agent holds is shielded (agent_screens.py): input through the view does not reach it, so only a
        # card the user holds, or one without a bar, can be changed by the user.
        state = self.read(card, "control.json")
        if (not state or state.get("mode") == "human") and now - self.person_at < HUMAN_WINDOW:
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
        if not rect:
            return
        x, y, w, h = rect
        raw = self.root.get_image(x, y, w, h, X.ZPixmap, 0xFFFFFFFF).data
        digest = hashlib.blake2b(raw, digest_size=16).digest()
        card.captured = now
        if digest in card.recent:
            return                      # the card went back to a state already stored (a caret blink, a hover)
        card.recent = (card.recent + [digest])[-RECENT:]
        image = Image.frombytes("RGB", (w, h), raw, "raw", "BGRX")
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
            changed_share=round(min(1.0, area / (w * h)), 4), card_rect=[x, y, w, h],
            control={"mode": state.get("mode"), "by": state.get("by"), "epoch": state.get("epoch")} if state else None)
        card.previous = context["sha256"]

    # ---- the loop -----------------------------------------------------------------------------------------------
    def handle(self, event, now):
        if event.type == self.damage_event:
            a = event.area
            self.damaged((a.x, a.y, a.width, a.height), now)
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
            if now - last_refresh > 1.0:
                self.refresh(now)
                last_refresh = now
            mono = time.monotonic()
            self.tokens = min(MAX_RATE, self.tokens + (mono - self.refill) * MAX_RATE)
            self.refill = mono
            for card in sorted(self.cards.values(), key=lambda c: c.first):
                if self.tokens >= 1 and card.due(now):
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
