"""One quick step for a program that plays or drives something in real time (sandbox_quick): wait for something to show,
press and point, read the screen as numbers. Tens of milliseconds: nothing is settled, photographed or described.

A model step takes seconds to minutes, and what it looks at moves on meanwhile. A program the model writes once (Code
Mode) decides from numbers instead, many times a second; this is the step such a loop is made of. It belongs to no game:
a board read as letters, a few points, where the things of a colour are, and the keys and pointer events a gesture has.

A run of these steps is one input of the agent's, like any other: it has one row in the journal with the screen before
and after, and it runs only
- in a sandbox this session opened itself, for a program with a profile of its own (the user, 2026-12-22): one that uses
  the person's profile, or is not the agent's, still needs the Live grant and sandbox_reflex;
- while the sandbox is the agent's, the same window has the keyboard, and no text field or unread field has it;
- for RUN_S in one step of the model: then the model itself looks before it goes on.
Keys that stay down are let go when the steps stop coming (HOLD_S), and at once when the person takes the sandbox."""
import json
import math
import os
import re
import sys
import threading
import time

from Xlib import error

import coordinate_mapping
import cu_step
import gesture_sequence
import inside as launches
import reflex
from pointer_gesture import Changed

RUN_S = 120.0            # quick control in one step of the model
HOLD_S = 1.5             # a held key without a next step is let go after this
IDLE_S = 3.0             # the run is over when no step came for this long
FIELD_S = 3.0            # how often an application that tells its parts is asked again what has the keyboard
STILL_S, STILL_MAX = 0.1, 2.0
BACK_S = 0.1             # a menu that closes gives the keyboard back within this
AWAY_S = 3.0             # what changes later than this after an input is the program's own doing
DRAWN_MS = 250           # a picture asked for with an input, and no word of when: by then the program has drawn what the input did. (0.1 s after its key a runner stood
                         # where it had stood, and the model tried other names for the space bar, 2026-12-23.)
DEAD_N, DEAD_S = 20, 5.0 # this many steps with input, over this long, and not one pixel of the window changed: nobody is playing any more
SEEN_N = 8               # so many different questions have their last answer kept, for `changed`
WAITED_N, WAITED_S = 3, 12.0  # the same for steps that wait for something and send nothing
OVER = 4                 # an area may reach this many pixels beyond the screen: it is cut there
SAME = 24                # two colours this close in every channel are one (shading, antialiasing)
EVEN = 8                 # and this close where both cells are painted evenly: a field's 1 is #ddfac3 and its 2 #ecedbf, no shading of one another
LETTERS = ".abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
COLUMNS_MAX = 2000                                     # characters: a board of more is for a program to read
FIELD_ROLES = {"entry", "text", "password text", "password", "search box", "unknown field", "spin button", "combo box", "terminal"}
SPACE_PRESSES = {"push button", "button", "toggle button", "check box", "radio button", "switch", "link", "menu", "menu item", "check menu item",
                 "radio menu item", "list item", "tree item", "table cell", "page tab", "combo box", "icon"}
TABS, ARROWS = {"tab", "iso_left_tab"}, {"up", "down", "left", "right", "home", "end"}      # keys that may give the keyboard to another button
COMMIT_KEYS = {"return", "enter", "kp_enter", "delete", "kp_delete"}
STATES = ("shows", "gone", "changes", "still")
INPUTS = ("key_down", "button_down", "wheel", "move")
DEAL = "Look (sandbox_screenshot), deal with what came up, then start the program again."
GEOMETRY = ("view_id", "region", "width", "height", "source_width", "source_height")


class Parts:
    """What an application tells of its parts while fast control runs in it: what has the keyboard, and what lies under a press. Fast keys
    fill in no form, and nothing is sent, bought or deleted by them: that is asked, where it is asked, at an ordinary step. One that draws
    itself tells nothing, and there is no check to make. One that was asked and did not answer in time is not taken for such a one: it is
    asked again, and nothing goes in meanwhile."""

    def __init__(self, s, box, goes_on, check=lambda: None, beside=False):
        """check(): raises when no more input may go. `beside`: do not wait for the first reading (ready)."""
        self.s, self.box, self.goes_on, self.check = s, box, goes_on, check
        self.moved = self.known = 0                         # how often this run moved the keyboard itself, and up to which of these it is known where
        self.on = TABS if a_browser(box) else TABS | ARROWS # (in a page the arrows are the page's own)
        self.risky = None, None
        self.now, self.begun = None, threading.Event()
        reading = threading.Thread(target=self.reread, daemon=True)
        reading.start()
        if not beside:
            self.begun.wait()

    def ready(self):
        """Whether it is known yet what a press here may meet."""
        return self.begun.is_set()

    def reread(self):
        """Beside the loop: a reading takes a good part of a second, which a game does not wait for. Not while the program stands: nothing of it
        changes then, and it would have to go on to say so."""
        try:
            self.now = self.s.read_parts(self.box, "focus")
        except Exception:  # noqa: BLE001 - its end is told by what comes next; what it holds is not known
            self.now = self.s.UNREAD_FOCUS
        self.begun.set()
        while self.now is not None and self.goes_on():
            time.sleep(BACK_S if self.now.get("unread") else FIELD_S)
            waits = getattr(self.box, "still", None)
            if self.goes_on() and (waits is None or waits.since is None):
                moved = self.moved
                got = self.s.read_parts(self.box, "focus", beside=True)
                if got and (not got.get("unread") or self.now.get("unread")):
                    if moved == self.moved:
                        self.known = moved
                    else:                                   # a key or a press moved the keyboard on meanwhile: what is there holds all the same, where it is does not
                        got = {**got, **{k: self.now.get(k) for k in ("focused", "focus_complete")}}
                    self.now = got

    def again(self):
        """A reading this step has to wait for takes up to seconds: what stops the run stops it at once, and a held key goes up."""
        got = []
        reading = threading.Thread(target=lambda: got.append(self.s.read_parts(self.box, "focus")), daemon=True)
        reading.start()
        while reading.is_alive():
            self.check()
            reading.join(0.035)
        return (got[0] or self.now) if got else self.s.UNREAD_FOCUS

    def unread(self):
        return self.s.ToolError("NOT_READ_YET", "this program tells its buttons and fields, but it is busy or still loading and has not told all of them: "
                                "nothing was sent", action="Wait for it (sandbox_quick with when, or sandbox_wait) and go on, or press this with sandbox_key or sandbox_click.")

    def keys(self, names):
        """Quick keys never fill in a form: no text goes into a field, and nothing is submitted or deleted."""
        if self.now is None:
            return
        low = [n.lower() for n in names]
        if "space" in low:
            # It presses what has the keyboard. Where something there sends or deletes, that is read again once a key moved on from where it was.
            before = [n for n in names[:len(low) - 1 - low[::-1].index("space")] if n.lower() in self.on]
            serious = self.serious() if before or self.known != self.moved else None
            if serious and before:
                raise self.s.ToolError("NOT_A_QUICK_KEY", f"space presses what {before[-1]} leads to, and that may be “{serious['name']}”: nothing was sent",
                                       action="Send space in a step of its own.")
            if serious:
                self.now, self.known = self.again(), self.moved
        focus = self.s.focus_of(self.now) or {}
        if focus is self.s.UNKNOWN_FOCUS:
            raise self.unread()
        if focus.get("role") in FIELD_ROLES or "editable" in (focus.get("states") or []):
            raise self.s.ToolError("TEXT_FIELD_HAS_THE_KEYBOARD", f"the keyboard is in a field ({focus.get('role')} “{focus.get('name', '')}”): nothing was sent",
                                   action="Click what should get the keys first (sandbox_click), or type with sandbox_type.")
        serious = [n for n in names if n.lower() in COMMIT_KEYS or n.lower() == "space" and focus and self.asks(focus, SPACE_PRESSES)]
        if serious:
            raise self.s.ToolError("NOT_A_QUICK_KEY", f"{serious[0]} can submit or delete in this application: nothing was sent",
                                   action="Press it with sandbox_key.")

    def sent(self, names):
        """What of this went out moved the keyboard on, to where it is not known before it is read again."""
        self.moved += any(n.lower() in self.on for n in names)

    def serious(self):
        """Something that Space would press, and that sends or deletes: looked for once in each reading."""
        if self.risky[0] is not self.now:
            self.risky = self.now, next((p for p in self.now.get("items", ()) if self.asks(p, SPACE_PRESSES)), None)
        return self.risky[1]

    def asks(self, part, roles=None):
        return (roles is None or part["role"] in roles) and cu_step.risk("click", part["name"], part["role"], self.s.window_context(self.box, part))[0] != "low"

    def press(self, x, y, drop=False):
        if self.now is None:
            return
        if self.now.get("unread"):
            raise self.unread()
        part = self.s.part_at(self.box, x, y)
        if part and self.asks(part):
            raise self.s.ToolError("NOT_A_QUICK_PRESS", f"what is dropped on “{part['name']}” may be sent or deleted by it: nothing was dropped" if drop else
                                   f"“{part['name']}” submits or confirms something: nothing was pressed",
                                   action="Do it with sandbox_drag." if drop else "Press it with sandbox_click.")
        if part and part["role"] in FIELD_ROLES and not drop:
            self.moved += 1
            self.now, self.known = {**self.now, "focused": [part]}, self.moved          # the press puts the keyboard there: known now, not at the next reading


class Run:
    def __init__(self, s, box, epoch):
        self.s, self.box, self.epoch, self.owner = s, box, epoch, s.caller()
        self.lock = threading.RLock()
        self.began = self.last = time.monotonic()
        self.noted = -1e9
        self.busy = False
        self.steps = self.sent = 0
        self.over = self.journal = None
        self.why, self.sizes_told = {}, set()          # intent and expect, as with every other input
        self.dead = self.other = self.grabbed = self.beyond = self.beside = self.short = self.shot = self.part = None
        self.hand = gesture_sequence.CompositePointer(box.display, follows=True)
        try:
            with self.hand.locked():
                self.hand.initialize()
                over = self.hand.client.get_wm_transient_for()
            self.place, self.parent = (self.hand.client.id, self.hand.bounds), over and over.id            # its window, and the one that it is a dialog of
            self.eye = reflex.Eye(self.hand.display, self.hand.root, (0, 0, *box.geometry()))
            self.parts = Parts(s, box, lambda: self.over is None, self.authorize)
        except BaseException:
            self.hand.display.close()
            raise
        threading.Thread(target=self.watch, daemon=True).start()

    # ---- may it go on ----
    def stopped(self):
        """Why no more input may go, or None. Cheap: asked between events and at every look."""
        cancel = getattr(self.s.CALL, "cancel", None)
        if cancel is not None and cancel.is_set():
            return "cancelled"
        if getattr(self.box, "closed", False):
            return "closed"
        if taken_back(self.box):
            return "taken_back"
        state = self.s.read_control(self.box)
        if state.get("mode") != "agent" or self.s.epoch_of(state) != self.epoch:
            return "user"
        return None

    def authorize(self):
        why = self.stopped()
        if why is None:
            return
        self.over = why
        self.release()
        receipt = {"phase": "POST_INPUT" if self.sent else "PRE_INPUT", "input_dispatched": bool(self.sent), "replay_safe": False}
        if why == "user":
            state = self.s.read_control(self.box)
            if state.get("mode") != "agent":
                raise self.s.took_over(state, receipt, f"{self.sent} quick inputs had gone" if self.sent else None)
        err = self.s.ToolError(*{
            "cancelled": ("CANCELLED_BY_CLIENT", "the call was cancelled; no further input was sent"),
            "closed": ("SANDBOX_EXITED", "the sandbox closed"),
            "taken_back": ("NO_GRANT", TAKEN_BACK),
            "user": ("USER_USED_IT", "the user had this sandbox while the program ran; no further input was sent")}[why],
            action={"user": "End the program and look (sandbox_screenshot) before you go on.", "taken_back": ASK_AGAIN}.get(why))
        err.receipt = receipt
        raise err

    # ---- one step ----
    def step(self, args, where):
        with self.lock:
            self.busy = True
            began = time.monotonic()
            try:
                self.steps += 1
                self.why.update({k: args[k] for k in ("intent", "expect") if args.get(k)})
                self.authorize()
                self.tell()
                self.resolve(args, where)
                answer, met = {}, True
                if args.get("when"):
                    met, answer["waited_ms"] = self.wait_for(args["when"], where)
                    answer["met"] = met
                events = self.events(args, where) if met else []
                if events:
                    self.send(events)
                    if self.short:
                        answer["let_go_early"] = self.short
                part, wait = args.get("region"), args.get("wait")
                if wait is None and events and (args.get("screenshot") or part) and (args.get("events") or [{}])[-1].get("op") != "wait":
                    wait = DRAWN_MS
                self.pause(wait, args, where)
                answer["at_ms"] = own_time(self.box)                                 # (first: the motion tracker looks at a picture for 20 ms)
                self.part = where.area(part, cut=True) if part else None
                self.shot = self.s.see(self.box) if args.get("screenshot") or part else None
                answer.update(self.look(args, where))
                if self.other is None and self.elsewhere(BACK_S):         # (after what only waited and looked, too: a game that was over put its scores over the board, and five
                    self.left_window()                                    #  readings of the covered board said nothing of it, 2026-12-23)
                if self.other is None:
                    self.alive(events, answer.get("changed"), met)
                else:
                    answer["window_changed"] = self.other
                answer["ms"] = round((time.monotonic() - began) * 1000)
                return answer
            finally:
                self.last = time.monotonic()
                self.busy = False

    def tell(self):
        """The run is one act of many short calls: told again while they come (server.note_activity does it within one call)."""
        if self.journal is not None and time.monotonic() - self.noted >= self.s.TELL_S:
            self.noted = time.monotonic()
            self.s.note_activity(self.box, "快速操作", self.journal["id"])

    def alive(self, events, changed, met=True):
        """A program that plays on a game that is over sends keys at a picture that stands still, for as long as it may (100 s of a run
        of 115 s, 2026-12-22), or waits there for what never comes (54 s, 2026-12-23); and the person watches that. Looked at only while
        what the program itself reads does not change."""
        now, dead, sent = time.monotonic(), self.dead, bool(events or self.held())
        if changed:
            self.dead = None
            return
        shot = self.eye.grab(self.window())[0] if dead is None or dead["steps"] >= DEAD_N // 2 or not sent and now - dead["seen"] >= 0.1 else None
        if dead is None or shot is not None and shot != dead["shot"]:
            dead = self.dead = {"shot": shot, "seen": now, "steps": 0, "sent": (0, now, {}), "waited": (0, now, False)}     # how many, since when (and what was sent, in how many of them; whether what one waited for did not come)
        dead["steps"] += 1
        (sent_n, first, names), (waited_n, since, unmet) = dead["sent"], dead["waited"]
        if sent:
            names = {**names, **{name: names.get(name, 0) + 1 for name in {e.get("key") or f"{e['button']} button": 1 for e in events if e["op"] in ("key_down", "button_down")} or self.held()}}
            dead["sent"], dead["waited"] = (sent_n + 1, first if sent_n else now, names), (0, now, False)
        else:
            dead["waited"] = waited_n + 1, since, (unmet := unmet or not met)
        if shot is None:
            return
        dead["seen"] = now
        if sent and sent_n >= DEAD_N and now - first >= DEAD_S:
            # By their names, and one key alone as what it is: twice a bot pressed Down over and over where its own rules had it move something, and its
            # model looked for the fault in the keyboard's focus, and once "mended" it with a click (2026-12-23).
            did, key = f"the last {sent_n + 1} steps that sent something, {now - first:.0f} s, changed nothing in the window", " ".join(names)
            alone = len(names) == 1 and names[key] > sent_n
            did += f" (all of them {key})" if alone else f" ({', '.join(list(names)[:6])})" if names else ""
            why = (f"{key} does nothing the way it stands now (if your program's rules say that it moves something, they are wrong), or what you play is over or paused"
                   if alone and not key.endswith(" button") else "what you play may be over or paused, or it does not take these")
        elif not sent and waited_n + 1 >= WAITED_N and now - since >= WAITED_S:
            did = (f"the last {waited_n + 1} steps sent nothing" + (" (what they waited for did not come: met is false)" if unmet else ", they waited and looked")
                   + f", and in these {now - since:.0f} s nothing in the window changed")
            why = "what you play may be over or paused, or waits for you"
        else:
            return
        self.dead = None
        err = self.s.ToolError("REPEATED_NO_EFFECT", f"{did}: {why}",
                               action="Look (sandbox_screenshot) before you go on." + ("" if sent else " (For something slow, such as an opponent who thinks: sandbox_wait.)"))
        err.receipt = {"phase": "POST_INPUT" if sent else "PRE_INPUT", "input_dispatched": sent, "replay_safe": False}
        raise err

    def held(self, kind="key"):
        return self.hand.held_keys() if kind == "key" else [name for name, code in gesture_sequence.BUTTONS.items() if (kind, code) in self.hand.held]

    def events(self, args, where):
        """What this step sends, as the gesture's own events: keys let go and pressed for hold, the taps, then the events."""
        out, held = [], {self.hand.key_of(k): k for k in self.held()}           # (by the key itself: "W" and "w" are one, and so are "?" and "/")
        if args.get("hold") is not None:
            want = {self.hand.key_of(k): k for k in map(self.name, args["hold"])}
            out += [{"op": "key_up", "key": k} for code, k in held.items() if code not in want]
            out += [{"op": "key_down", "key": k} for code, k in want.items() if code not in held]
            held = want
        taps = args.get("keys") or []
        for chord in [taps] if isinstance(taps, str) else taps:
            *mods, key = self.name(chord).split("+")
            mods = [self.name(k) for k in mods] + (["Shift_L"] if self.hand.shifted(key) else [])
            mods = [k for k in dict.fromkeys(mods) if self.hand.key_of(k) not in held]          # (what is down is not pressed again)
            out += [{"op": "key_down", "key": k} for k in (*mods, key)] + [{"op": "key_up", "key": k} for k in (key, *reversed(mods))]
        beside = self.beyond
        for given in args.get("events") or []:
            for event in gesture_sequence.spelled_out([given]):
                op = event.get("op") if isinstance(event, dict) else None
                if op == "move":              # (it goes as far as the window; a press after it was meant for what lies beyond, and so is a release that names its place)
                    window = on_screen(self.hand.bounds, self.box)
                    to, beyond = where.reach(event.get("x"), event.get("y"), window)
                    event = {**event, **dict(zip("xy", to))}
                    beside = beyond and where.beside(*beyond, window)
                elif beside and (op in ("button_down", "wheel") or op == "button_up" and "x" in given):
                    raise beside
                out.append(event)
        self.beside = beside            # (so it is once this has gone: send)
        return out

    @staticmethod
    def resolve(args, where):
        """Every place and colour of the step before any of it is sent: one that is none told of itself when the keys had gone already. (That they have the
        form that is asked for, two numbers for a size: Core checks it before the call.)"""
        for spec in args.get("find") or []:
            where.color(spec["color"])
        for spec in (*(args.get("find") or []), args):
            if spec.get("region"):
                where.area(spec["region"], cut=True)
        for spot in args.get("points") or []:
            where.native(*spot)
        if args.get("grid"):
            where.area(args["grid"])

    def name(self, key):
        return gesture_sequence.ALIASES.get(key.strip().lower()) or self.s.xkey(key)

    def elsewhere(self, within=0.0):
        """Whether the window this run is bound to lost the keyboard, moved, changed its size or is gone: for good, not on the way back
        from a menu that has just closed."""
        until = time.monotonic() + within
        while True:
            try:
                if self.hand.focus_matches() and self.hand.client_bounds() == self.hand.bounds:
                    return False
            except (error.XError, error.ConnectionClosedError):
                return True
            if time.monotonic() >= until:
                return True
            time.sleep(0.02)

    def left_window(self):
        """This run sends nothing more. What came up was not there when the program was written: the agent sees it first."""
        self.over = "changed"
        self.release()
        self.other = [w.get("title") or "?" for w in self.box.windows()]

    def send(self, events):
        plan, state = [], [("key", k) for k in self.held()] + [("button", b) for b in self.held("button")]
        for at in range(0, len(events), 48):          # the gesture's own bounds, for as many events as the taps make
            try:
                part = gesture_sequence.compile_events(events[at:at + 48], self.s.xkey, initial=state, positioned=True, allow_held=True)
            except ValueError as err:
                raise self.s.ToolError("INVALID_ARGUMENT", f"events: {err}") from err
            for e in part:
                if e["op"].endswith(("_down", "_up")):
                    kind = e["op"].split("_")[0]
                    state = [t for t in state if t != (kind, e[kind])] + ([(kind, e[kind])] if e["op"].endswith("_down") else [])
            plan += part
        keys = [e["key"] for e in plan if e["op"] == "key_down"]
        self.parts.keys(keys)
        if self.journal is None:
            self.box.cu_step = None
            self.journal = self.s.begin_step(self.box, "sandbox_quick", self.why)
            self.tell()

        def validate(event, _index):
            if event["op"] == "button_down":
                self.parts.press(*self.hand.position)
                self.s.point_at(self.box, *self.hand.position)

        went, self.short, drops = [], None, set()
        sends = lambda i: plan[i]["op"] in INPUTS or i in drops                         # noqa: E731 - (a drop goes to a place, like a press; any other end of one is only its end)
        try:
            if self.hand.position is None:             # where the pointer is now: a press needs no move first
                pointer = self.hand.root.query_pointer()
                self.hand.position = (pointer.root_x, pointer.root_y)
            drops = self.drops(plan)
            with self.hand.locked():
                self.hand.prepare(plan)
            self.hand.execute(plan, self.authorize, validate, lambda _e, i: went.append(i))
            self.beyond = self.beside
        except (Changed, error.XError) as err:
            left = sum(map(sends, range(len(went), len(plan))))
            if left:
                self.left_window()
                raise self.cut_off(err, sum(map(sends, range(len(plan)))), left) from err
            early = self.hand.cut_short(plan[len(went):])
            early = [k for k in self.held() if ("key", self.hand.codes[k]) in early] + [f"the {b} button" for b in self.held("button") if ("button", gesture_sequence.BUTTONS[b]) in early]
            if self.elsewhere(BACK_S):
                self.left_window()
            self.over = "changed"                      # all had gone: the step is done, and the next one takes the window up anew
            if early:
                self.short = f"{', '.join(early)}: {err if isinstance(err, Changed) else 'The window closed.'}"
            self.release()
        except ValueError as err:
            raise self.s.ToolError("INVALID_ARGUMENT", str(err)) from err
        finally:
            self.sent += sum(map(sends, went))
            self.parts.sent(keys)

    def drops(self, plan):
        """Where the button would come up after a move is looked at before any of it is sent: a drop is what a press is there. Which events are drops."""
        with self.hand.locked():
            self.hand.read_transitions()
        at, grabbed, which = self.hand.pointer(), self.grabbed, set()
        if self.held("button") and self.hand.position == grabbed and not self.hand.moved:
            at = grabbed                    # a program that takes the pointer at the press puts it elsewhere: nothing was dragged there
        for i, e in enumerate(plan):
            if e["op"] == "move":
                at = e["x"], e["y"]
            elif e["op"] == "button_down":
                grabbed = at
            elif e["op"] == "button_up" and grabbed not in (None, at):
                which.add(i)
                try:
                    self.parts.press(*at, drop=True)
                except self.s.ToolError:
                    self.release(refused=True)
                    raise
        self.grabbed = grabbed
        return which

    def carried_back(self, refused):
        """What is let go because the run stops, or no step follows, is no drop the program asked for: where that would send or delete it, it goes back
        to where it was taken. So does what may not be dropped where it was to go."""
        if not self.grabbed or not self.held("button") or (at := self.hand.pointer()) == self.grabbed:
            return
        if not refused:
            try:
                return self.parts.press(*at, drop=True)
            except self.s.ToolError:
                pass
        back = [{"op": "move", "x": self.grabbed[0], "y": self.grabbed[1], "ms": 0}]         # (at once: it may be the person's by now)
        with self.hand.locked():
            if not self.stopped():             # (what another mouse has moved is not left there; what the person has in hand is)
                self.hand.read_transitions()
                self.hand.moved = False
            self.hand.prepare(back)
        self.hand.execute(back, lambda: None, lambda *_: None, lambda *_: None)

    def cut_off(self, why, asked, left):
        """The error of a step of which not all went: how much had, and what is there now."""
        gone, unsure = asked - left, self.hand.receipt.get("input_dispatched") == "UNKNOWN"
        err = self.s.ToolError("WINDOW_CHANGED", f"{why if isinstance(why, Changed) else 'The window closed.'} Windows now: {', '.join(self.other) or 'none'}. "
                               "The program's keys were let go; " + (f"{gone} of the {asked} presses and moves of this step had gone through"
                               if gone or unsure else "nothing of this step was sent") + (", the next one may have." if unsure else "."), action=DEAL)
        err.receipt = {"phase": "POST_INPUT" if self.sent + gone or unsure else "PRE_INPUT",
                       "input_dispatched": True if self.sent + gone else "UNKNOWN" if unsure else False, "replay_safe": False}
        return err

    # ---- the screen as numbers ----
    def read(self, area):
        """The pixels of an area as the eye gives them; where the agent gets a picture of this step, those of that very picture. The one came some
        seconds after the other: in the reading a cactus was ahead, in the picture the game was over, and a model took from it that its keys did
        not arrive (three steps, 2026-12-23)."""
        if self.shot is None:
            return self.eye.grab(area)
        x, y, w, h = area
        return self.shot.crop((x, y, x + w, y + h)).tobytes("raw", "BGRX"), area

    def grab(self, area):
        from PIL import Image
        data, _ = self.read(area)
        return Image.frombytes("RGB", area[2:], bytes(data), "raw", "BGRX")

    def window(self):
        return window(self.hand, self.box)

    def wait_for(self, when, where):
        """Up to 120 looks a second at one area until it is as asked: (met, milliseconds)."""
        state = when.get("state") or ("shows" if when.get("color") else "changes")
        if state in ("shows", "gone") and not when.get("color"):
            raise self.s.ToolError("INVALID_ARGUMENT", f"when: state {state} needs a color")
        area = where.area(when["region"], cut=True) if when.get("region") else self.window()
        color, tol = where.color(when["color"]) if when.get("color") else None, when.get("tolerance", 32)
        began = since = time.monotonic()
        first = last = None
        while True:
            now = time.monotonic()
            data, _ = self.eye.grab(area)
            if state in ("shows", "gone"):
                ok = (self.eye.mask(data, color, tol, area[2], area[3]).histogram()[255] >= 4) == (state == "shows")
            elif state == "changes":
                first = data if first is None else first
                ok = data != first
            else:
                if data != last:
                    last, since = data, now
                ok = now - since >= STILL_S
            if ok or now - began >= when.get("within_ms", 2000) / 1000:
                return ok, round((time.monotonic() - began) * 1000)
            self.authorize()
            time.sleep(max(0.0, 1 / reflex.MAX_HZ - (time.monotonic() - now)))

    def pause(self, wait, args, where):
        if wait == "still":
            self.wait_for({"state": "still", "within_ms": STILL_MAX * 1000, **({"region": args["grid"]} if args.get("grid") else {})}, where)
        elif wait:
            self.hand.timed += 1
            until = time.monotonic() + wait / 1000
            while (left := until - time.monotonic()) > 0:
                self.authorize()
                time.sleep(min(0.035, left))

    def look(self, args, where):
        out, legend, looked = {}, {}, []
        if args.get("grid"):
            out["grid"] = self.board(where.area(args["grid"]), args["grid"], legend)
            looked.append(out["grid"])
            if (at := columns(out["grid"])) and sum(map(len, at.values())) <= COLUMNS_MAX:
                out["columns"] = at
        if args.get("points"):
            spots = [where.native(*p) for p in args["points"]]
            left, top = min(p[0] for p in spots), min(p[1] for p in spots)
            shot = self.grab((left, top, max(p[0] for p in spots) - left + 1, max(p[1] for p in spots) - top + 1))
            out["points"] = [hexed(shot.getpixel((x - left, y - top))) for x, y in spots]
            looked.append(out["points"])
        if args.get("find"):
            out["found"] = [self.things(spec, where) for spec in args["find"]]
            looked.append(out["found"])
            other = [{"find": n, "of_this_color_there_are": there} for n, spec in enumerate(args["find"]) if not out["found"][n] and (there := self.other_sizes(spec, where))]
            if other:
                out["none_of_that_size"] = other
        if legend:
            out["legend"] = legend
        if looked:
            # Against the last time the same was asked, whatever came between; the first time there is nothing to say. Every first look of a run was
            # told as changed, and a model took a key that did nothing for one that the click before it had brought to life (2026-12-23).
            asked = json.dumps([where.x0, where.y0, where.kx, where.ky, *(args.get(k) for k in ("grid", "points", "find"))])
            seen = self.box.__dict__.setdefault("quick_seen", {})
            if asked in seen:
                out["changed"] = seen.pop(asked) != looked
            seen[asked] = looked
            if len(seen) > SEEN_N:
                del seen[next(iter(seen))]
        return out

    def board(self, area, spec, legend):
        """Each cell's main colour as a letter: 25 samples from its middle, what most of them are. A cell is painted evenly
        where half of the samples are one colour to the last bit; a shaded block has as many as it has rows."""
        columns, rows = spec["columns"], spec["rows"]
        k = 7                                          # seven samples a side; the outer ones are the cell's edge
        pixels = self.grab(area).resize((columns * k, rows * k), 0).load()
        cells = []
        for r in range(rows):
            for c in range(columns):
                shades = {}
                for j in range(1, k - 1):
                    for i in range(1, k - 1):
                        p = pixels[c * k + i, r * k + j]
                        shades.setdefault((p[0] >> 4, p[1] >> 4, p[2] >> 4), []).append(p)
                most = most_of(shades)
                one = max(set(most), key=most.count)
                even = most.count(one) * 2 > (k - 2) ** 2
                cells.append((one[:3] if even else tuple(sum(v) // len(most) for v in zip(*most))[:3], even))
        table = self.box.__dict__.setdefault("quick_colours", [])
        if not table:                                  # "." is what most of the first board is: its empty cells
            near = lambda a: sum(alike(a, b) for b in cells)
            table.append(max(set(cells), key=near))
        letters = "".join(self.letter(table, c, legend) for c in cells)
        return [letters[at:at + columns] for at in range(0, len(letters), columns)]

    @staticmethod
    def letter(table, colour, legend):
        """The letter this shade first got: the same for as long as the sandbox is open."""
        i = next((n for n, c in enumerate(table) if alike(c, colour)), None)
        if i is None and len(table) < len(LETTERS):
            table.append(colour)
            i = len(table) - 1
        if i is None:
            i = min(range(len(table)), key=lambda n: sum(abs(a - b) for a, b in zip(table[n][0], colour[0])))
        legend[LETTERS[i]] = hexed(table[i][0])
        return LETTERS[i]

    def things(self, spec, where):
        area = where.area(spec["region"], cut=True) if spec.get("region") else self.window()
        least = spec.get("min_size", 3)
        found = self.eye.parts(where.color(spec["color"]), spec.get("tolerance", 32), most=None, grabbed=self.read(area))
        # by the longer side: with both, a paddle of 92 x 14 was not there for a model that asked for things of 40 (2026-12-22)
        things = (where.box(b) for *_, b in found)
        about = spec.get("size")                       # as sandbox_reflex takes it: a ball among bricks of its colour
        return [thing for thing in things if max(thing["width"], thing["height"]) >= least and (
            not about or all(a / 2 <= thing[side] <= a * 2 for a, side in zip(about, ("width", "height"))))][:spec.get("most", 8)]

    def other_sizes(self, spec, where):
        """What there is of that colour where nothing had the size: said once in a run. A paddle was looked for as 90 x 16, of its colour there was a
        stripe, and an empty list told nothing of it: two more looks (2026-12-23)."""
        named = json.dumps(spec, sort_keys=True)
        if "size" not in spec and "min_size" not in spec or named in self.sizes_told:
            return None
        self.sizes_told.add(named)
        there = self.things({k: v for k, v in spec.items() if k not in ("size", "min_size", "most")} | {"most": 40}, where)
        return sorted(there, key=lambda thing: -thing["width"] * thing["height"])[:3]

    # ---- the end ----
    def release(self, refused=False):
        try:
            self.carried_back(refused)
        except Exception as err:  # noqa: BLE001 - its window is gone: nothing is there to take it back to
            print(f"visual-sandbox: quick drag: {type(err).__name__}: {err}", file=sys.stderr, flush=True)
        try:
            self.hand.cleanup()
        except Exception as err:  # noqa: BLE001 - said by the next look; the next run starts from what is really held
            print(f"visual-sandbox: quick keys: {type(err).__name__}: {err}", file=sys.stderr, flush=True)

    def watch(self):
        """Lets go of held keys when the steps stop coming or the person takes over, and ends the run when it is over."""
        while self.over != "ended":
            time.sleep(0.05)
            if self.busy:
                continue
            idle = time.monotonic() - self.last
            if self.hand.held and (idle > HOLD_S or self.stopped()):
                with self.lock:
                    if time.monotonic() - self.last > HOLD_S or self.stopped():
                        self.release()
            if idle > IDLE_S:
                with self.box.operation_lock:
                    if time.monotonic() - self.last > IDLE_S:
                        end(self.s, self.box, self)

    def finish(self):
        """The run's row in the journal gets its end: how much went, for how long, and the screen after it."""
        with self.lock:
            if self.over == "ended":
                return
            self.over = "ended"
            self.release()
            try:
                self.hand.display.close()
            except Exception:  # noqa: BLE001 - the display went first: nothing is left to close
                pass
        if self.journal is None or getattr(self.box, "step", None) is not self.journal:
            return
        session, self.s.CALL.session = self.s.caller(), self.owner
        content = [{"type": "text", "text": json.dumps({"action_receipt": {
            "phase": "POST_INPUT", "input_dispatched": True, "replay_safe": False, "quick_steps": self.steps, "inputs": self.sent,
            "seconds": round(self.last - self.began, 1)}})}]
        try:
            self.s.finish_step(self.box, content)
            self.s.end_guarded(self.box, content)
        except Exception as err:  # noqa: BLE001 - the run is over whatever its record says
            print(f"visual-sandbox: quick run not journaled: {type(err).__name__}: {err}", file=sys.stderr, flush=True)
        finally:
            self.s.CALL.session = session


class Where:
    """The picture the caller read its numbers from, and the screen under it."""

    def __init__(self, s, box, view):
        self.s, self.view = s, view
        self.w, self.h = box.geometry()
        r = view["region"]
        self.x0, self.y0, self.kx, self.ky = r["x"], r["y"], r["width"] / view["width"], r["height"] / view["height"]

    def told(self):
        """(As "numbers_on": {"view_id"} it was taken for the picture that had been read, an old one: in 5 of 32 trials, 2026-12-23.)"""
        v, part = self.view, (self.kx, self.ky) != (1, 1)
        return (f"x and y are pixels of the picture {v['view_id']} ({v['width']} x {v['height']}" + (f", for {v['region']['width']} x {v['region']['height']} of the screen" if part else "")
                + "). It only sets the places: what is read is the screen as it is now.")

    def at(self, x, y):
        if type(x) not in (int, float) or type(y) not in (int, float) or not (math.isfinite(x) and math.isfinite(y)):
            raise self.s.ToolError("INVALID_ARGUMENT", "a point is x and y in the picture's pixels")
        r, v = self.view["region"], self.view
        # (center() keeps to the picture; what find told of a thing beside a zoomed part lies beyond it, at the same scale)
        return tuple(coordinate_mapping.center(n, r[o], r[side], v[side]) if 0 <= n < v[side] else math.floor(r[o] + (n + .5) * r[side] / v[side])
                     for n, o, side in ((x, "x", "width"), (y, "y", "height")))

    def native(self, x, y):
        """A pixel of the screen."""
        px, py = self.at(x, y)
        if not (0 <= px < self.w and 0 <= py < self.h):
            raise self.outside(f"({x:g}, {y:g})")
        return px, py

    def reach(self, x, y, window):
        """Where the pointer gets to on its way there, and the point itself if that lies beyond: it stops at the edge of the program's window, for a
        paddle that follows a ball to the wall goes that far. (What is a picture's size away is no such point but a mistake.)"""
        (px, py), v, (left, top, w, h) = self.at(x, y), self.view, window
        if not (-v["width"] < x < 2 * v["width"] and -v["height"] < y < 2 * v["height"]):
            raise self.outside(f"({x:g}, {y:g})")
        to = min(left + w - 1, max(left, px)), min(top + h - 1, max(top, py))
        return to, None if to == (px, py) else (x, y)

    def beside(self, x, y, window):
        """A press that was meant for a point beyond the program's window."""
        px, py = self.at(x, y)
        if not (0 <= px < self.w and 0 <= py < self.h):
            return self.outside(f"({x:g}, {y:g})")
        left, right = (round((window[0] + n * window[2] - self.x0) / self.kx) for n in (0, 1))
        top, bottom = (round((window[1] + n * window[3] - self.y0) / self.ky) for n in (0, 1))
        return self.s.ToolError("OUT_OF_BOUNDS", f"({x:g}, {y:g}) is beside the program's window, which is at x {left} to {right}, y {top} to {bottom} of the picture "
                                f"{self.view['view_id']}: nothing was sent", action="Press there with sandbox_click.")

    def area(self, spec, cut=False):
        """Not cut to the screen but for a pixel or two at its edge: half a board read as a whole one gives wrong cells, and a program that
        measured on a picture made smaller took the screen's own size for its (2026-12-23). `cut`: to look for something in, all of it that there is."""
        x, y, w, h = (spec[k] for k in ("x", "y", "width", "height"))
        left, top = round(self.x0 + x * self.kx), round(self.y0 + y * self.ky)
        right, bottom = round(self.x0 + (x + w) * self.kx), round(self.y0 + (y + h) * self.ky)
        out = max(-left, -top, right - self.w, bottom - self.h)
        left, top, right, bottom = max(0, left), max(0, top), min(self.w, right), min(self.h, bottom)
        if right <= left or bottom <= top or not cut and out > max(OVER, 0.02 * max(right - left, bottom - top)):
            raise self.outside(f"the area {x:g}, {y:g}, {w:g} x {h:g}")
        return left, top, right - left, bottom - top

    def outside(self, what):
        v = self.view
        return self.s.ToolError("OUT_OF_BOUNDS", f"{what} goes beyond the screen: your numbers are taken on the picture {v['view_id']}, {v['width']} x {v['height']} pixels"
                                + (f" for {v['region']['width']} x {v['region']['height']} of the screen" if (self.kx, self.ky) != (1, 1) else ""),
                                action="Give them in that picture's pixels, or name the picture you read them from (view_id).")

    def box(self, b):
        """A thing on the screen, in the picture's pixels: its middle and its size."""
        return {"x": round((b[0] + b[2] / 2 - self.x0) / self.kx, 1), "y": round((b[1] + b[3] / 2 - self.y0) / self.ky, 1),
                "width": round(b[2] / self.kx, 1), "height": round(b[3] / self.ky, 1)}

    def color(self, value):
        try:
            return reflex.parse_color(value)
        except ValueError:
            raise self.s.ToolError("INVALID_ARGUMENT", f"{value!r} is not a colour like #rrggbb") from None


def alike(a, b):
    """Whether two cells of a board, each a colour and whether it is painted evenly, are of one kind."""
    return max(abs(x - y) for x, y in zip(a[0], b[0])) <= (EVEN if a[1] and b[1] else SAME)


def most_of(shades):
    """The samples of a cell that are one thing. Shades close to each other count together: a shaded block that covered three fifths of its cell lost to
    the even ground beside it, on every other board that was measured by eye, and the letters contradicted the picture (2026-12-23)."""
    if len(shades) == 1:
        return next(iter(shades.values()))
    means = [([sum(v) / len(ps) for v in zip(*ps)], ps) for ps in shades.values()]
    return max(([p for other, ps in means if max(abs(a - b) for a, b in zip(mean, other)) <= SAME for p in ps] for mean, _ in means), key=len)


def columns(board):
    """In which columns of each row of a board its letters are. A model miscounts the characters of a row: at a glance it knew where a colour is in
    21 of 40 rows of a Tetris pile and in 3 of 14 of an 8 x 8 board, with this next to them in 39 and 14. One took "gggg.dd..." three times for
    columns 4-5, and then no longer believed a reading that was right (2026-12-24)."""
    out = {}
    for n, row in enumerate(board):
        runs = {}
        for c, letter in enumerate(row):
            if letter == ".":
                continue
            at = runs.setdefault(letter, [])
            if at and at[-1][1] == c - 1:
                at[-1][1] = c
            else:
                at.append([c, c])
        if runs:
            out[f"row {n}"] = " ".join(f"{letter}:" + ",".join(f"{a}-{b}" if b > a else f"{a}" for a, b in at) for letter, at in runs.items())
    return out


def hexed(colour):
    return "#%02x%02x%02x" % tuple(colour[:3])


def window(hand, box):
    """The part of the screen the window with the keyboard covers."""
    return on_screen(hand.client_bounds(), box)


def on_screen(bounds, box):
    (x, y, w, h), (W, H) = bounds, box.geometry()
    left, top = max(0, x), max(0, y)
    return left, top, max(1, min(W, x + w) - left), max(1, min(H, y + h) - top)


TAKEN_BACK = "the person took fast control of this sandbox back in the Live panel: no further input was sent"
# Its clock hears that it stood only if it was opened to. Two games whose agent asked for it later, and was told so in that step's answer, "reached" 385 and
# 1984 points while nobody played: the clock made up for the time the model had thought, and its program had thrown the answer away (2026-12-23).
CLOCK_GOES_ON = ("this program was not opened with waits_for_you, so its clock would go on while it stands: what counts by the clock (most games do) makes up at "
                 "once for all the time you think, and is lost, or shows a score nobody played. Nothing was sent.")
OPEN_AGAIN = "Close it (what it holds by now is lost) and open it again: sandbox_open with the same command and waits_for_you: true. To go on without (it runs on while you think), leave waits_for_you out."
ORDINARY = "Go on with ordinary steps (sandbox_act, sandbox_key, sandbox_click)."
ASK_AGAIN = "Go on with ordinary steps (sandbox_act, sandbox_key), or ask again (sandbox_live ask_control), say what you will do, and wait for the grant."


def taken_back(box):
    """What the person took back in the Live panel stays taken back, in every sandbox of this session's own too, until they give it again."""
    return bool(getattr(getattr(box, "live", None), "taken_back", False))


def own(s, box):
    """Whether fast control may run here without the person's grant: a sandbox of this session's own, whose program was
    started with a profile of its own on the private bus (the user's decision, 2026-12-22). Anything else keeps the grant."""
    return bool(s.PRIVATE_ONLY and box.gui and getattr(box, "own_profile", False) and s.caller() and s.owned_by_caller(box))


def a_browser(box):
    """Whether its command starts a browser (or an editor or office program): by itself, or behind a shell or a launcher."""
    if "browser" not in box.__dict__:
        words = (word for part in getattr(box, "command", None) or [] for word in re.split(r"""[\s'";|&()=]+""", part))
        box.browser = any(launches.family(word) for word in words if word and not word.startswith("-"))
    return box.browser


NEW = set()              # folders that held nothing when a program of an agent's was first given them for its profile, and where no person has been since


def begins(box, folders):
    """Before the program starts, with the folders its command names for its settings (server.named_profiles)."""
    box.profiles = folders
    for folder in folders:
        try:
            nothing = not os.listdir(folder)
        except FileNotFoundError:
            nothing = True
        except OSError:
            nothing = False
        if nothing:
            NEW.add(folder)


USED, TYPED, LOGIN = "你用过「{}」", "Agent 在「{}」里输入过文字", "Agent 在「{}」里登录过"
UNSEEN, ANOTHER = "看不出「{}」用的是谁的资料", "「{}」里连着别的电脑或别的会话"


def they_had_it(box, held, handed_over=False):
    """The person gives the agent's program back, or it ends. What they are signed in to keeps their yes to fast control (the user, 2026-12-22), and nothing
    tells for sure whether they signed in: a list of what looks like it had gaps, and so had one of what is only play (four reviews, 2026-12-23). So they
    are asked, once, wherever they had it; not where they only stopped the agent for a moment. held: the record of it (hands.take); None: nobody listened."""
    if handed_over or held is None or held["actions"] or held.get("operated", True):
        may_be_signed_in(box, USED)


# What a model calls itself where a game asks who plays (each run of one did, and then stopped to ask the person), or a single key's worth. All else typed into a
# program that tells no parts may be an account's: whatever looks like a name may be the password of one whose name is filled in already (reviews, 2026-12-23).
WHO_PLAYS = re.compile(r"(?:player|agent|ai|bot|robot|gamer|guest|hero|p|aaa|玩家|智能体|机器人|助手)[ _-]?\d{0,2}|.?", re.I)


def may_be_signed_in(box, how):
    box.how = getattr(box, "how", None) or how
    for folder in getattr(box, "profiles", ()):         # in every other sandbox too that keeps its settings there, open or opened again, by whatever name
        NEW.difference_update([other for other in list(NEW) if (other + os.sep).startswith(folder + os.sep) or (folder + os.sep).startswith(other + os.sep)])


def why_ask(box):
    """Why the person may be signed in to this program of the agent's; None: they are not, or have said yes to fast control there."""
    if getattr(box, "fast", None) == "yes":
        return None
    how = getattr(box, "how", None) or next(("「{}」用的是已有的资料 " + folder for folder in getattr(box, "profiles", ()) if folder not in NEW), None)
    return how and how.replace("{}", getattr(box, "title", None) or box.id, 1)


def ask_first(s, box):
    """Asked once for each time a program is opened, and what they answer stands for as long. (A grant in the Live panel is none for this: it names places
    and kinds of input, and no keys.)"""
    why = why_ask(box)
    if why is None:
        return
    if getattr(box, "fast", None) is None:
        choice, none_came = s.ask_user(f"{why}。允许 Agent 在里面快速按键和点击吗？（里面登录着的账号它也会用到；发送、付款、删除这类操作仍会逐次问你。"
                                       "这次打开期间不再为此问你。）", "快速操作", [("yes", "允许"), ("no", "不允许")])
        if choice not in ("yes", "no"):
            raise s.ToolError("AUTH_UNAVAILABLE", "the user may be signed in to this program: fast control here needs "
                              f"their yes, and none came ({none_came}); nothing was sent", action=ORDINARY)
        box.fast = choice
    if box.fast == "no":
        raise s.ToolError("AUTH_DECLINED", "the user said no to fast control here, where they may be signed in; nothing was sent", action=ORDINARY)


def end(s, box, run=None):
    """The run is over: before any other tool acts or looks here, when it idles, and before the sandbox closes."""
    current = getattr(box, "quick", None)
    if current is not None and run in (None, current):
        box.quick = None
        current.finish()


def meanwhile(s, box, now):
    """Seconds since the last input here, if the program went on by itself since: the screen as that input left it, and as it is.
    Whoever thinks for minutes between two calls does not know it: a model read a finished game for a wrong reading (2026-12-22)."""
    left = getattr(box, "left", None)
    if left is None or now is None:
        return None
    at, epoch, then, stood = left
    away = time.monotonic() - at - (box.still.stood() - stood if getattr(box, "still", None) else 0)       # it was not away while it waited
    if away < AWAY_S or epoch != s.control_epoch(box) or then.size != now.size:
        return None
    changed = s.changed_boxes(then, now)
    return away if changed and changed["regions"] and not changed["caret_only"] else None


def played(box):
    """Whether the program here is played rather than operated: it stands still for its agent, or quick steps went to it. What shows and
    goes on its screen is then its own course, not what a step did."""
    return getattr(box, "still", None) is not None or getattr(box, "quick_turn", None) is not None


def waits(box):
    return bool(getattr(getattr(box, "still", None), "on", False))


def own_time(box):
    """The program's clock, which stands while the program does."""
    waits = getattr(box, "still", None)
    return time.monotonic() - (waits.stood() if waits else 0.0)


def went_on(s, box, now, waited=None):
    """Before an input and in a look: how long the program was on its own; the first time, also how to play one that does not wait."""
    away = meanwhile(s, box, now)
    if away is None:
        return None
    if waits(box) if waited is None else waited:
        return f"it ran for {away:.0f} s since your last input, in your own steps: they waited or looked, and sent nothing (it stands still only between your programs)"
    # When: a model that read "21 s passed since your last input" behind its key took them for the time after it, and doubted the keyboard (2026-12-23).
    said, held = f"when this call came, {away:.0f} s had passed since your last input and the program had gone on by itself", getattr(box, "clock", None)
    if not own(s, box):
        return said
    if getattr(box, "quick_known", False):
        # The long words come once. A model that had read them before its first move lost the game nine steps later, while it read the help (2026-12-23).
        return said + ("; sandbox_quick with waits_for_you: true pauses it while you think" if held else
                       "; opened with waits_for_you: true it would be paused while you think")
    box.quick_known = True
    box.quick_note = (f"In the {away:.0f} s since your last input this program went on by itself. If it is a game, or anything else that "
                      "should wait for you: " + ("sandbox_quick with waits_for_you: true, once" if held else
                                                 "close it (what it holds by now is lost) and open it again with sandbox_open waits_for_you: true") +
                      ", and from then on it is paused while you think. "
                      "Do not play it one call at a time: write one program that loops over sandbox_quick (it reads the screen as letters, "
                      "colours and positions and sends keys and clicks, about 50 ms a step).")
    return said


def told(box):
    note = box.__dict__.pop("quick_note", None)
    return [{"type": "text", "text": json.dumps({"goes_on_by_itself": note}, ensure_ascii=False)}] if note else []


MOVE, BY_EYE = re.compile(r"(arrow)?(left|right|up|down)|space|[a-z0-9]", re.I), 3
PLAYS = ("do not play move by move: write one execute program that plays many moves with tools.appsandbox.sandbox_quick, about 50 ms a step: "
         "keys, hold and events act, grid reads a board as letters, find where the things of a colour are, points single colours "
         "(all of it: search({query: \"tools.appsandbox.sandbox_quick\"})). It compares what each move did with what "
         "it expected and returns where they differ; then look at the picture, and write the next")


def moves(name, args):
    """What a call is to a game that is played with keys: "by eye" (moves and no more), "read" (its program reads the screen), None (something else)."""
    if name == "sandbox_quick" and any(args.get(k) for k in ("grid", "points", "find")):
        return "read"
    keys = []
    for one in args.get("steps") or [] if name == "sandbox_act" else [{**args, "do": "key"}]:
        if not isinstance(one, dict) or one.get("do") not in ("key", "gesture"):
            return None
        said = next((one[k] for k in ("keys", "key", "value") if one.get(k)), [])          # (a step says it with any of them: act_step)
        keys += [said] if isinstance(said, str) else said
        for e in one.get("events") or []:
            if e.get("op") not in ("wait", "observe"):
                keys.append(e.get("key") or "a click")
    return "by eye" if keys and all(MOVE.fullmatch(k) for key in keys for k in str(key).split() or [""]) else None


def by_eye(s, box, name, args):
    """Told once, at the third step in a row that is moves and no more: each costs a thought and a picture, and a program can read the board. (Of twelve
    games of 2048 the seven that were told so when they opened it, for they had it wait for them, wrote a program, and all won. The five that needed
    no waiting were not told, played by eye, and one of them won: 2026-12-24.)"""
    seen = box.__dict__.setdefault("quick_eye", [])                     # None: it was told, or knows
    if seen is None or not own(s, box):
        return None
    kind = moves(name, args)
    if kind == "read":
        box.quick_eye = None
    if kind != "by eye":
        seen.clear()
        return None
    turn = (getattr(s.CALL, "context", None) or {}).get("messageID")
    if not seen or turn is None or seen[-1][0] != turn:
        seen.append((turn, time.monotonic()))
    if len(seen) < BY_EYE:
        return None
    box.quick_eye = None
    return f"your steps with moves come {(time.monotonic() - seen[0][1]) / (BY_EYE - 1):.0f} s apart. If this is a game or a puzzle, {PLAYS}"


def places(args):
    """Whether this call gives or asks for places: pixels of a picture. Keys alone, a wait, the whole window as it changes are none."""
    return bool(args.get("view_id") or (args.get("when") or {}).get("region") or any(args.get(k) for k in ("grid", "points", "find", "region"))
                or any(isinstance(e, dict) and ("x" in e or "y" in e) for e in args.get("events") or []))


def seen_in(s, box, view_id, turn):
    """The picture the numbers of this call were read from: the one named; else the one this program used last; else the last one of the
    whole screen. A look at a part often comes after that, and a board's edges on the whole picture were then taken for places in the
    enlarged part: a grid of the wrong thing, and a step of the model to find out (2026-12-22)."""
    kept = box.__dict__.setdefault("quick_views", {})
    last, whole = getattr(box, "quick_view", None), getattr(box, "displayed_full", None)
    wanted = view_id or (last[1] if last and last[0] == turn else whole[2] if whole and whole[0] == s.caller() else getattr(box, "returned_view", None))
    view = kept.get(wanted) or getattr(box, "views", {}).get(wanted)
    if view is None or (view["source_width"], view["source_height"]) != box.geometry():
        raise s.ToolError("VIEW_REQUIRED", "the picture these numbers were read from is not kept, or the screen has another size now: nothing was sent",
                          action="Take sandbox_screenshot, read the numbers from it, and give its image.view_id.")
    kept[wanted] = {k: view[k] for k in GEOMETRY}
    while len(kept) > 8:
        kept.pop(next(iter(kept)))
    box.quick_view = turn, wanted
    return kept[wanted]


def step(s, box, args):
    args = s.in_twos(args)
    if taken_back(box):
        raise s.ToolError("NO_GRANT", TAKEN_BACK, action=ASK_AGAIN)
    run = getattr(box, "quick", None)
    if run is None or run.over or run.epoch != s.control_epoch(box):        # the next one goes to the window that has the keyboard now
        s.as_it_runs(box)
    if not own(s, box):
        word = getattr(box, "persons", None)
        raise s.ToolError("NOT_QUICK_HERE", "quick control runs only in a gui sandbox you opened yourself, with a profile of its own (the default)"
                          + (f"; this one runs with {word}, where the user's own settings are" if word else ""),
                          action="Use sandbox_key, sandbox_act and sandbox_click here, or ask for control in the Live panel (sandbox_live ask_control) and use sandbox_reflex.")
    if args.get("waits_for_you") and not getattr(box, "clock", None):
        raise s.ToolError("NOT_OPENED_TO_WAIT", CLOCK_GOES_ON, action=OPEN_AGAIN)
    def seen():
        """It is the agent's, and the agent has been told of every time it was not."""
        epoch = s.epoch_of(s.require_agent(box))
        if s.untold_handback(box) or getattr(box, "observed_epoch", epoch) != epoch:
            raise s.ToolError("USER_USED_IT", "the user used this sandbox since you last saw it; nothing was sent",
                              action="Look (sandbox_screenshot) before you go on.")
        return epoch

    seen()
    if any(args.get(k) for k in ("hold", "keys", "events")):
        ask_first(s, box)
    box.quick_known, waited = True, waits(box)
    if args.get("waits_for_you") is not None:
        s.waits_for_agent(box, args["waits_for_you"])
    s.require_app(box)
    epoch = seen()
    turn = (getattr(s.CALL, "context", None) or {}).get("messageID")
    began, passed = getattr(box, "quick_turn", None), None
    if began is None or began[0] != turn or turn is None and time.monotonic() - began[2] > IDLE_S:
        passed = went_on(s, box, box.capture(), waited)
        began = [turn, time.monotonic(), 0.0, own_time(box)]
    if time.monotonic() - began[1] > RUN_S:
        end(s, box)
        raise s.ToolError("LOOK_FIRST", f"this program has had its {RUN_S:g} s of quick control; nothing was sent",
                          action="End the program (pause what runs on without you), look at the screen, then start the next one.")
    known, W, H = getattr(box, "quick_view", None), *box.geometry()
    where = Where(s, box, seen_in(s, box, args.get("view_id"), turn) if places(args) else
                  {"region": {"x": 0, "y": 0, "width": W, "height": H}, "width": W, "height": H})
    # which picture the numbers were taken to be on, once in a program that did not say
    on = {} if args.get("view_id") or known and known[0] == turn or not places(args) else {"coordinates": where.told()}
    run, other, gone = getattr(box, "quick", None), box.__dict__.get("quick_other"), None
    if run is not None and (run.over or run.epoch != epoch or run.owner != s.caller()):
        end(s, box)
        run = None
    if run is None:
        try:
            run = box.quick = Run(s, box, epoch)
        except Changed as err:
            gone = err
    if other and any(args.get(k) for k in ("hold", "keys", "events")):
        box.quick_other = None                         # once: a program that expects it, and goes on all the same, may
        # Not when the window it was in is there again, or the one that the dialog it was in belongs to: a program read the answer, pressed the
        # dialog's button with sandbox_click and played on, and was refused and ended for the window it had just closed (2026-12-23).
        if other[0] == turn and (run is None or run.place != other[2] and run.place[0] != other[3]):
            raise s.ToolError("WINDOW_CHANGED", f"the last step's answer said it (window_changed): now there are {', '.join(other[1]) or 'no windows'}. "
                              "Nothing was sent.", action="The picture with that step shows them: deal with what came up, then start the program again.")
    if run is None:
        raise s.ToolError("NOT_READY", str(gone), action="Look (sandbox_screenshot): the program's window must be open and have the keyboard.") from gone
    try:
        answer = run.step(args, where)
        answer["at_ms"] = round((answer["at_ms"] - began[3]) * 1000)
        if answer.get("window_changed") is not None:
            told = box.__dict__.get("quick_other")          # (nothing was sent since the last one: where it was before that)
            box.quick_other = turn, answer["window_changed"], *(told[2:] if told and told[0] == turn else (run.place, run.parent))
        eye = by_eye(s, box, "sandbox_quick", args) if any(args.get(k) for k in ("keys", "events", "grid", "points", "find")) else None
        return {**({"meanwhile": passed} if passed else {}), **on, **answer, **({"move_by_move": eye} if eye else {}), "left_s": round(RUN_S - (time.monotonic() - began[1]))}, run.shot, run.part
    finally:
        began[2] = time.monotonic()
        box.quick_turn = began
