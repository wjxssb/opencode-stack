"""What the user did while they held a sandbox: their clicks, scrolls, drags and keys, in order, each with the screen
it was done on, so that the agent can follow them and find its way back.

The user took a sandbox for 18 s on 2026-11-10; the agent was told that 41% of the screen had changed and wrote
"maybe they paused/seeked? I can't know exactly what they did". A box and a share say that something changed, not
what was done.

The sandbox's own X server is listened to with the RECORD extension (device events only). Events count as the
user's only while the control file says the sandbox is theirs; the agent's own input is not kept. What is typed is
counted, never recorded: a user takes a sandbox over for the steps only they can do, a password among them.
Keys that are not characters (Enter, Escape, arrows, F5) and shortcuts (ctrl+w, alt+Left) are named.

Pure parts (acts, back, sheet) work on plain data and PIL images; Hands is the listener.
"""
import threading, time

MOD_SHIFT, MOD_CTRL, MOD_ALT, MOD_SUPER = 1, 4, 8, 64
BUTTONS = {1: "left", 2: "middle", 3: "right"}
WHEEL = {4: "up", 5: "down", 6: "left", 7: "right"}
MODIFIER_KEYS = {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Meta_L", "Meta_R", "Super_L", "Super_R",
                 "Caps_Lock", "Num_Lock", "ISO_Level3_Shift", "Hyper_L", "Hyper_R"}
NAMED = {"Return": "Enter", "KP_Enter": "Enter", "Escape": "Escape", "BackSpace": "Backspace", "Tab": "Tab", "ISO_Left_Tab": "Tab",
         "Delete": "Delete", "Home": "Home", "End": "End", "Prior": "PageUp", "Next": "PageDown", "Left": "Left", "Right": "Right",
         "Up": "Up", "Down": "Down", "Insert": "Insert", "Menu": "Menu", "space": "Space"}
MOST = 40               # actions told; a longer hold says how many more there were
SAME_SPOT, DOUBLE, WHEEL_RUN, TYPE_RUN = 6, 0.4, 1.5, 4.0


def key_of(keysym, state):
    """What a pressed key is to the record: ("shortcut", "ctrl+w"), ("key", "Enter"), ("typed", None), or None for a
    modifier on its own. A character typed with or without shift is only ever counted."""
    if not keysym or keysym in MODIFIER_KEYS:
        return None
    held = [name for bit, name in ((MOD_CTRL, "ctrl"), (MOD_ALT, "alt"), (MOD_SUPER, "super")) if state & bit]
    name = NAMED.get(keysym) or (keysym if keysym.startswith("F") and keysym[1:].isdigit() else None)
    if held:
        shift = ["shift"] if state & MOD_SHIFT else []
        return "shortcut", "+".join(held + shift + [(name or keysym).lower() if len(name or keysym) == 1 else (name or keysym)])
    if name and name != "Space":
        return "key", name
    return "typed", None


def acts(events):
    """Raw device events (dicts with t, type press|release|key, and button/x/y or keysym/state) as what was done, in
    order: click (count 1..3), drag, scroll (ticks), key (times), shortcut, typed (characters). `at` is seconds
    since the first event's hold began (t0 in the events, else the first event)."""
    out, down = [], {}
    for e in events:
        t = e["t"]
        last = out[-1] if out else None
        if e["type"] == "press" and e["button"] in WHEEL:
            way = WHEEL[e["button"]]
            if last and last["what"] == "scroll" and last["direction"] == way and t - last["_t"] <= WHEEL_RUN:
                last["ticks"] += 1
                last["_t"] = t
            else:
                out.append({"what": "scroll", "direction": way, "ticks": 1, "x": e["x"], "y": e["y"], "t": t, "_t": t, "shot": e.get("shot")})
        elif e["type"] == "press" and e["button"] in BUTTONS:
            down[e["button"]] = e
        elif e["type"] == "release" and e["button"] in down:
            began = down.pop(e["button"])
            name = BUTTONS[e["button"]]
            if abs(e["x"] - began["x"]) > SAME_SPOT or abs(e["y"] - began["y"]) > SAME_SPOT:
                out.append({"what": "drag", "button": name, "x": began["x"], "y": began["y"], "to_x": e["x"], "to_y": e["y"],
                            "t": began["t"], "_t": t, "shot": began.get("shot")})
            elif last and last["what"] == "click" and last["button"] == name and began["t"] - last["_t"] <= DOUBLE and \
                    abs(began["x"] - last["x"]) <= SAME_SPOT and abs(began["y"] - last["y"]) <= SAME_SPOT and last["count"] < 3:
                last["count"] += 1
                last["_t"] = t
            else:
                out.append({"what": "click", "button": name, "count": 1, "x": began["x"], "y": began["y"], "t": began["t"], "_t": t,
                            "shot": began.get("shot")})
        elif e["type"] == "key":
            kind = key_of(e.get("keysym"), e.get("state", 0))
            if kind is None:
                continue
            what, name = kind
            if what == "typed":
                if last and last["what"] == "typed" and t - last["_t"] <= TYPE_RUN:
                    last["characters"] += 1
                    last["_t"] = t
                else:
                    out.append({"what": "typed", "characters": 1, "t": t, "_t": t})
            elif last and last["what"] == what and last.get("key") == name and t - last["_t"] <= WHEEL_RUN:
                last["times"] += 1
                last["_t"] = t
            else:
                out.append({"what": what, "key": name, "times": 1, "t": t, "_t": t})
    return out


def told(actions, began):
    """The actions as the agent reads them: numbered, timed from the take-over, without the bookkeeping."""
    rows = []
    for n, a in enumerate(actions[:MOST], 1):
        row = {"n": n, "at_seconds": round(max(0.0, a["t"] - began), 1), **{k: v for k, v in a.items() if k not in ("t", "_t", "shot")}}
        if row.get("count") == 1:
            del row["count"]
        if row.get("times") == 1:
            del row["times"]
        rows.append(row)
    return rows


OPPOSITE = {"up": "down", "down": "up", "left": "right", "right": "left"}
# shortcuts whose opposite is another shortcut, in the programs that use them this way (browsers, editors)
REVERSE = {"alt+Left": "alt+Right goes forward again (they went Back)", "alt+Right": "alt+Left goes back (they went Forward)",
           "ctrl+w": "ctrl+shift+t reopens the tab a browser just closed", "ctrl+t": "ctrl+w closes the tab they opened",
           "ctrl+Tab": "ctrl+shift+Tab returns to the tab before", "ctrl+shift+Tab": "ctrl+Tab returns to the tab after",
           "ctrl+z": "ctrl+shift+z (or ctrl+y) redoes what they undid", "ctrl+plus": "ctrl+minus zooms back out",
           "ctrl+equal": "ctrl+minus zooms back out", "ctrl+minus": "ctrl+plus zooms back in"}
BROWSERS = ("Google Chrome", "Chromium", "Mozilla Firefox", "Microsoft Edge", "Brave")


def back(rows, windows):
    """How to get back to where the agent was, newest action first: only what follows from the record. A scroll is
    undone by the same ticks the other way; a window that opened is closed; a browser page that became another one
    is left with Back; what cannot be undone from here is said under `cannot_undo`."""
    ways, cannot = [], []
    for w in windows.get("opened", []):
        ways.append({"undoes": "a window opened", "window": w, "how": "close that window (its own close control); the one you were in is underneath"})
    for w in windows.get("retitled", []):
        if any(str(w.get("now", "")).endswith(b) or str(w.get("was", "")).endswith(b) for b in BROWSERS):
            ways.append({"undoes": "the page changed", "was": w.get("was"), "now": w.get("now"),
                         "how": "the browser's Back returns to the page before, once per page they went through; "
                               "check the title after each"})
        else:
            ways.append({"undoes": "a window's title changed", "was": w.get("was"), "now": w.get("now"),
                         "how": "look at the screenshot: the window shows something else than before"})
    for w in windows.get("closed", []):
        cannot.append({"what": "a window was closed", "window": w, "how": "it has to be opened again the way it was opened first"})
    for row in reversed(rows):
        if row["what"] == "scroll":
            ways.append({"undoes": row["n"], "how": f"sandbox_scroll {OPPOSITE[row['direction']]} by {row['ticks']} "
                                                     f"tick{'s' if row['ticks'] != 1 else ''} at ({row['x']}, {row['y']})"})
        elif row["what"] == "typed":
            cannot.append({"what": row["n"], "how": f"{row['characters']} characters were typed and are not recorded: "
                                                    "look at the field they are in before you type there"})
        elif row["what"] == "drag":
            ways.append({"undoes": row["n"], "how": f"if it moved something (a slider, a progress bar, a window): drag it "
                                                     f"back from ({row['to_x']}, {row['to_y']}) to ({row['x']}, {row['y']})"})
        elif row["what"] == "click":
            ways.append({"undoes": row["n"], "how": f"picture {row['n']} of the sheet shows what was clicked; what it "
                         "started is undone by that control's own opposite (play/pause, close, Back, the item before)"})
        elif row["what"] == "shortcut" and row["key"] in REVERSE:
            ways.append({"undoes": row["n"], "how": REVERSE[row["key"]]})
        elif row["what"] in ("key", "shortcut"):
            cannot.append({"what": row["n"], "how": f"{row['key']} acted on whatever had the keyboard then: compare the "
                                                    "screenshot with your last step's (before.see_it)"})
    return ways, cannot


def window_changes(before, after):
    """Windows by id -> title, before and after a hold: what opened, closed and took another title."""
    out = {"opened": [after[w] for w in after if w not in before], "closed": [before[w] for w in before if w not in after],
           "retitled": [{"was": before[w], "now": after[w]} for w in before if w in after and before[w] != after[w]]}
    return {k: v for k, v in out.items() if v}


def label(row):
    if row["what"] == "click":
        times = {2: "double ", 3: "triple "}.get(row.get("count", 1), "")
        return f"{row['n']}  {times}{row['button']} click at {row['x']},{row['y']}"
    if row["what"] == "drag":
        return f"{row['n']}  drag {row['x']},{row['y']} -> {row['to_x']},{row['to_y']}"
    if row["what"] == "scroll":
        return f"{row['n']}  scroll {row['direction']} x{row['ticks']} at {row['x']},{row['y']}"
    if row["what"] == "typed":
        return f"{row['n']}  typed {row['characters']} characters (not recorded)"
    return f"{row['n']}  {row['what']} {row['key']}" + (f" x{row['times']}" if row.get("times", 1) > 1 else "")


SHEET_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


CELL = (400, 250)       # the area kept around a pointer action
SHOTS = 12              # pointer actions of one hold that keep their picture


def around(image, x, y, cell=CELL):
    """The part of a screen around a point, with where it lies: (picture, left, top). The picture carries its
    opencode.screen-geometry/1 in picture.info["geometry"], cut from the capture's own (None for a capture that does not
    say its screen)."""
    import coordinate_mapping
    w, h = image.size
    left = min(max(0, x - cell[0] // 2), max(0, w - cell[0]))
    top = min(max(0, y - cell[1] // 2), max(0, h - cell[1]))
    part = image.crop((left, top, min(w, left + cell[0]), min(h, top + cell[1])))
    whole = coordinate_mapping.capture_stamp(image)
    part.info["geometry"] = None if whole is None else coordinate_mapping.cropped(whole, [left, top, *part.size])
    return part, left, top


def sheet(actions, rows, columns=4, cell=CELL, most=SHOTS):
    """The user's pointer actions on the screen as it was when each was done: one picture per click, drag or scroll
    (the area around it, the spot ringed), numbered as in the record. None when no action has a picture."""
    from PIL import Image, ImageDraw, ImageFont
    shown = [(row, a["shot"]) for row, a in zip(rows, actions) if a.get("shot") is not None][:most]
    if not shown:
        return None
    try:
        font = ImageFont.truetype(SHEET_FONT, 15)
    except OSError:
        font = ImageFont.load_default()
    columns = min(columns, len(shown))
    lines = -(-len(shown) // columns)
    gap, band = 6, 24
    import coordinate_mapping
    page = Image.new("RGB", (columns * cell[0] + (columns - 1) * gap, lines * (cell[1] + band) + (lines - 1) * gap), (18, 18, 18))
    draw = ImageDraw.Draw(page)
    tiles = []
    for i, (row, image) in enumerate(shown):
        x0, y0 = (i % columns) * (cell[0] + gap), (i // columns) * (cell[1] + band + gap)
        part, left, top = image               # the area around the spot, at the screen's own scale
        page.paste(part, (x0, y0 + band))
        stamp = part.info.get("geometry")
        tiles.append({"n": row.get("n"), "box": [x0, y0 + band, *part.size],
                      "geometry": None if stamp is None else coordinate_mapping.placed(stamp, page.size, (x0, y0 + band))})
        cx, cy = x0 + row["x"] - left, y0 + band + row["y"] - top
        for r, colour in ((16, (0, 0, 0)), (14, (255, 204, 0)), (12, (0, 0, 0))):
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=colour, width=2)
        if row["what"] == "drag":
            draw.line((cx, cy, x0 + row["to_x"] - left, y0 + band + row["to_y"] - top), fill=(255, 204, 0), width=3)
        draw.rectangle((x0, y0, x0 + cell[0], y0 + band - 1), fill=(255, 204, 0))
        draw.text((x0 + 6, y0 + 3), label(row)[:46], fill=(0, 0, 0), font=font)
    # where each picture lies on the sheet and on the screen, at the moment of the look it was cut from
    page.info["tiles"] = tiles
    return page


class Hands:
    """Listens to a private X display's device events and keeps those made while holding() says the user has the
    sandbox. look() is asked for the screen about twice a second during a hold and right at its start, so each
    pointer action is kept with the screen it was done on."""

    def __init__(self, display, holding, look=None, windows=None):
        self.display, self.holding, self.look, self.windows = display, holding, look, windows      # (holding() says "paused" where they only stopped the agent)
        self.events, self.frames, self.before, self.problem = [], [], None, None
        self._lock, self._halt, self._ctl, self._ctx = threading.Lock(), threading.Event(), None, None
        self._held, self._shots = False, 0

    def start(self):
        try:
            from Xlib import display
            from Xlib.ext import record  # noqa: F401
            self._ctl = display.Display(f":{self.display}")
            if not self._ctl.has_extension("RECORD"):
                self.problem = "the sandbox's screen cannot be listened to (no RECORD extension)"
                return False
        except Exception as err:  # noqa: BLE001 - the hold is still reported, without the actions
            self.problem = f"the sandbox's screen cannot be listened to ({type(err).__name__})"
            return False
        threading.Thread(target=self._listen, name="hands-listen", daemon=True).start()
        threading.Thread(target=self._mind, name="hands-mind", daemon=True).start()
        return True

    def _listen(self):
        from Xlib import X, XK, display
        from Xlib.ext import record
        from Xlib.protocol import rq
        try:
            conn = display.Display(f":{self.display}")
            self._ctx = conn.record_create_context(0, [record.AllClients], [{
                "core_requests": (0, 0), "core_replies": (0, 0), "ext_requests": (0, 0, 0, 0), "ext_replies": (0, 0, 0, 0),
                "delivered_events": (0, 0), "device_events": (X.KeyPress, X.ButtonRelease), "errors": (0, 0),
                "client_started": False, "client_died": False}])
            field = rq.EventField(None)

            def got(reply):
                if reply.category != record.FromServer or reply.client_swapped or not len(reply.data) or reply.data[0] < 2:
                    return
                data = reply.data
                while len(data):
                    event, data = field.parse_binary_value(data, conn.display, None, None)
                    if not self._held:
                        continue                      # the agent's own input, or nobody's
                    now = time.time()
                    if event.type == X.KeyPress:
                        sym = conn.keycode_to_keysym(event.detail, 1 if event.state & MOD_SHIFT else 0) or conn.keycode_to_keysym(event.detail, 0)
                        # keys above 0xfe00 are not characters (Return, Left, F5, the modifiers): they have names
                        name = self._name(XK, sym) if sym >= 0xfe00 else (XK.keysym_to_string(sym) or self._name(XK, sym))
                        row = {"t": now, "type": "key", "keysym": name, "state": event.state}
                    elif event.type in (X.ButtonPress, X.ButtonRelease):
                        row = {"t": now, "type": "press" if event.type == X.ButtonPress else "release", "button": event.detail,
                               "x": event.root_x, "y": event.root_y}
                        if event.type == X.ButtonPress:
                            self._picture(row)
                    else:
                        continue
                    with self._lock:
                        if len(self.events) < 4000:
                            self.events.append(row)
            conn.record_enable_context(self._ctx, got)
            conn.record_free_context(self._ctx)
        except Exception as err:  # noqa: BLE001
            self.problem = f"listening to the sandbox's screen ended ({type(err).__name__})"

    def _picture(self, row):
        """The last look before a press, cut to the area around it: what the user pressed on. A run of wheel ticks
        keeps the first one's."""
        with self._lock:
            last = self.events[-1] if self.events else None
            if self._shots >= SHOTS or not self.frames or \
                    (row["button"] in WHEEL and last and last.get("button") == row["button"] and row["t"] - last["t"] <= WHEEL_RUN):
                return
            self._shots += 1
            image = self.frames[-1][1]
        try:
            row["shot"] = around(image, row["x"], row["y"])
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _name(XK, sym):
        """The keysym's name for keys keysym_to_string has no character for (Return, Left, F5)."""
        for name in dir(XK):
            if name.startswith("XK_") and getattr(XK, name) == sym:
                return name[3:]
        return None

    def _mind(self):
        """Follows who holds the sandbox: at the take-over the windows and the screen are kept, during the hold a
        look every 0.4 s (the two newest are kept: an action's picture is cut from the last look before it)."""
        while not self._halt.is_set():
            try:
                held = self.holding()
            except Exception:  # noqa: BLE001
                held = False
            if held and not self._held:
                with self._lock:
                    if self.before is None:             # else nobody has been told of the hold before: this one goes on from it
                        self.events, self.frames, self._shots = [], [], 0
                        self.before = {"t": time.time(), "windows": self._windows(), "operated": False}
                self._see()
                self._held = True
            elif held:
                self._see()
            elif self._held:
                self._held = False
            if held and held != "paused":
                with self._lock:
                    if self.before is not None:
                        self.before["operated"] = True
            self._halt.wait(0.4 if held else 0.15)

    def _windows(self):
        try:
            return dict(self.windows()) if self.windows else {}
        except Exception:  # noqa: BLE001
            return {}

    def _see(self):
        if self.look is None:
            return
        try:
            image = self.look()
        except Exception:  # noqa: BLE001
            return
        if image is not None:
            with self._lock:
                self.frames = self.frames[-1:] + [(time.time(), image)]

    def take(self):
        """What the last hold held, once it is over: {"began", "windows_before", "operated", "actions"}; a pointer action's
        `shot` is the screen around it as it was. operated: it was theirs, not only paused. The record is then emptied."""
        with self._lock:
            events, before = self.events, self.before
            self.events, self.frames, self.before = [], [], None
        began = before["t"] if before else (events[0]["t"] if events else time.time())
        return {"began": began, "windows_before": (before or {}).get("windows", {}), "operated": (before or {}).get("operated", True), "actions": acts(events)}

    def stop(self):
        self._halt.set()
        try:
            if self._ctl is not None and self._ctx is not None:
                self._ctl.record_disable_context(self._ctx)
                self._ctl.flush()
            if self._ctl is not None:
                self._ctl.close()
        except Exception:  # noqa: BLE001
            pass
