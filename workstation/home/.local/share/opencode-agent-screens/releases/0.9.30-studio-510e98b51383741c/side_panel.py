#!/usr/bin/python3
"""The side panel down the left edge of the agent screen (:418): every agent window as a small live picture, and the
screen's settings (2026-11-10, the user: "旁边有侧栏，能显示各个窗口的缩小画面，然后能手动点叉关闭而不是在那个内部窗口
扒拉过去过来，然后能滚动浏览，然后点击切换放大到这个观察。就和 home 键能看到所有窗口 … 只不过是侧栏滚动显示").

  a card per agent window, in the order they appeared; the list scrolls
    picture   the window as it is now, also while another window is on the stage (the windows are drawn off-screen:
              Composite), refreshed when it changes
    click     puts the window on the stage (stage.py: a request agent_screens.py acts on and journals)
    ×         closes the window, after a second click on 「关闭」 (2026-11-07: a window closed by accident lost an
              Apple checkout tab)
    below     its title, who operates it and the agent's step there; amber when the agent asks the user for a step
  head      a symbol (glyphs.auto) that is the switch 新窗口自动显示: lit blue when a window that just opened goes on
            the stage by itself, grey when not; and the number of windows
  empty     a symbol for the empty list (glyphs.stack); what the list does is its tooltip
  foot      a symbol (glyphs.screen) that opens the screen's resolution and interface scale (screen_settings.py; the
            screen bar of 2026-11-09 moved here, which gives every window its 54 pixels of height back); the current
            size and the last change, who made it and why, are its tooltip; amber when the agent made that change.
            Besides the presets (quick picks) a width x height of one's own (2026-11-12, the user: "不要只是几个选项
            而是可以自己填长宽高，但是有上限下限"): two fields whose placeholders are the bounds, applied with the check
            symbol or Enter; a size outside them, or odd, snaps to the nearest one the screen takes and the fields
            flash red. The last size typed is kept (screen.json "custom"). The panel takes the keyboard only while the
            settings are open.

Symbols, not words (2026-11-12, the user: "借鉴图标表示一切的风格，不需要那么多文字"): what each part does is said in
its tooltip, and every part that takes a click answers the pointer (a raised background, a brighter symbol).

The panel keeps the size of the monitor's own scale whatever the interface scale (as the screen bar did: its buttons
stay under the pointer), never takes the keyboard, and never touches a window itself. agent_screens.py starts it and
keeps it down the left edge; its window is titled TITLE.
"""
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import glyphs  # noqa: E402
import screen_settings  # noqa: E402
import stage  # noqa: E402
from agent_screens import read_pixels  # noqa: E402
from control_bar import ACTING, RECENT, ago, read_json, scaled  # noqa: E402

TITLE = "Agent 屏幕 · 侧栏"
WIDTH = 128            # in the bars' units: 1.5 pixels each at 100%, 2.25 at 150% (288 pixels wide there)
PICTURE = 0.62         # a picture's height over its width
TICK = 200             # milliseconds between looks; at most one picture is taken per look...
GAP = 0.8              # ...and one window's at most this often (seconds)
CONFIRM = 6.0          # how long 「关闭」 waits for the second click
WHO = {"user": "你", "agent": "Agent", "default": "按显示器", "viewer": "窗口"}
WHAT = {"scale": "界面", "resolution": "分辨率"}
LOOK = {"agent": "Agent 操作中", "human": "你在操作", "ask": "Agent 请你帮忙", "paused": "已暂停", "unknown": "状态未知",
        "free": "可直接操作"}

CSS = b"""
window.panel { background-color: #0f1319; }
.panel-box { border-right: 1px solid #262d3a; }
.head { padding: 3px 6px 3px 6px; border-bottom: 1px solid #1c222d; }
.count { color: #7c8597; font-size: 8.5px; padding: 0 3px; }
.cards { padding: 6px 6px 2px 6px; }
.empty { color: #3a4354; padding: 30px 0; }
.card { background-color: #171c26; border-radius: 6px; border: 1.5px solid #262d3a; }
.card.hover { background-color: #1d2431; border-color: #46506a; }
.card.ask { border-color: #f59e0b; }
.card.shown { background-color: #1a2336; border-color: #3b82f6; }
.card-inside { margin: 1.5px; }
.picture { background-color: #0b0e13; }
.card-text { padding: 3px 6px 4px 6px; }
.card-title { color: #cbd5e1; font-size: 9px; font-weight: 600; }
.card.shown .card-title { color: #ffffff; }
.card-state { color: #8691a3; font-size: 8px; }
.card-state.ask { color: #fbbf24; font-weight: 600; }
.card-state.human { color: #93c5fd; }
.dot { font-size: 7px; color: #4b5563; }
.dot.agent { color: #2f9e5b; }
.dot.live { color: #4ade80; }
.dot.human { color: #3b82f6; }
.dot.ask { color: #f59e0b; }
.confirm, .card-state.confirm { color: #fca5a5; font-size: 8.5px; font-weight: 600; }
button { min-height: 0; min-width: 0; padding: 0 7px; margin: 1px 0 1px 3px; border-radius: 7px; border: none;
         box-shadow: none; background-image: none; font-size: 8.5px; font-weight: 600; text-shadow: none;
         background-color: #1f2632; color: #cbd5e1; }
button:hover { background-color: #2b3445; }
button.on { background-color: #3b82f6; color: #ffffff; }
button.value { background-color: transparent; color: #f3f4f6; padding: 0 4px; }
button.close { background-color: rgba(15, 19, 25, 0.82); color: #e5e7eb; border-radius: 8px; padding: 0 4.5px;
               margin: 3px; font-size: 9.5px; font-weight: 700; }
button.close:hover { background-color: #e5484d; color: #ffffff; }
button.danger { background-color: #e5484d; color: #ffffff; }
button.danger:hover { background-color: #f2555a; }
button.icon { background-color: transparent; color: #5d6678; padding: 2px 3px; margin: 0; border-radius: 5px; }
button.icon:hover { background-color: #1f2632; color: #cbd5e1; }
button.icon.on { color: #60a5fa; }
button.icon.on:hover { color: #93c5fd; }
button.icon.agent { color: #f59e0b; }
button.icon.agent:hover { color: #fbbf24; }
button.icon.open { background-color: #1f2632; color: #e5e7eb; }
.foot { padding: 3px 6px 3px 6px; border-top: 1px solid #262d3a; }
.sizes button { padding: 1px 2px; margin: 1px; }
.zoom { margin-top: 2px; }
.own { margin: 2px 1px 0 1px; }
entry { min-height: 0; min-width: 0; padding: 1px 2px; font-size: 8px; font-weight: 600; border-radius: 7px;
        background-color: #0f131a; color: #e5e7eb; border: 1px solid #262d3a; box-shadow: none; }
entry:hover { border-color: #46506a; }
entry:focus { border-color: #3b82f6; }
entry.bad { border-color: #e5484d; background-color: #2a1416; color: #fca5a5; }
.times { color: #5d6678; font-size: 8px; }
button.use { padding: 0 4px; margin: 1px 0; }
"""


def label(size):
    return size.replace("x", "×") if size != "follow" else "跟随窗口"


def last_change(settings):
    """The latest change of the screen in words: "11:42 你：界面 125% → 150%", with an agent's reason."""
    entries = [e for e in settings["history"] if isinstance(e, dict) and e.get("what") in WHAT]
    if not entries:
        return "", False
    e = entries[-1]
    show = (lambda v: f"{v}%") if e["what"] == "scale" else (lambda v: label(v) if isinstance(v, str) else "—")
    change = (f"{show(e['from'])} → {show(e.get('to'))}" if e.get("from") is not None else f"设为 {show(e.get('to'))}")
    text = (f"{time.strftime('%H:%M', time.localtime(e.get('ts') or 0))} {WHO.get(e.get('by'), e.get('by') or '?')}："
            f"{WHAT[e['what']]} {change}")
    if e.get("reason") and e.get("by") == "agent":
        text += f"（{e['reason']}）"
    return text, e.get("by") == "agent"


def brief(state, activity, now):
    """A window's state in one short line under its picture: (look, text, the agent is acting right now). state is
    its control.json ({}: its server keeps none, the window is anyone's; None: unreadable), activity its
    activity.json."""
    if state is None:
        return "unknown", "状态读不到，Agent 不会再输入", False
    if not state:
        return "free", LOOK["free"], False
    mode = state.get("mode", "agent")
    if mode not in ("agent", "human", "paused"):
        return "unknown", "状态读不到，Agent 不会再输入", False
    held = ago(now - state["ts"]) if isinstance(state.get("ts"), (int, float)) else ""
    if mode == "human":
        if state.get("reason") and state.get("by") == "agent":
            return "ask", f"请你帮忙：{state['reason']}", False
        return "human", f"你在操作 · {held}" if held else "你在操作", False
    if mode == "paused":
        return "paused", f"已暂停 · {held}" if held else "已暂停", False
    op, ts = (activity or {}).get("op"), (activity or {}).get("ts")
    if op and isinstance(ts, (int, float)) and now - ts < ACTING:
        return "agent", f"正在：{op}", True
    if op and isinstance(ts, (int, float)) and now - ts < RECENT:
        return "agent", f"{ago(now - ts)}前：{op}", False
    return "agent", LOOK["agent"], False


def glyph_size(units, monitor_scale):
    """A symbol's size in pixels: units in the panel's CSS pixels (scaled() makes those 1.5 times the monitor's
    scale)."""
    return round(units * 1.5 * (monitor_scale or 150) / 100)


GLYPHS = {"head": 12, "empty": 22, "foot": 12, "size": 9}      # the symbols' sizes, in the panel's CSS pixels


def panel_width(monitor_scale):
    return round(WIDTH * 1.5 * (monitor_scale or 150) / 100)


def picture_size(monitor_scale):
    width = panel_width(monitor_scale) - round(16 * 1.5 * (monitor_scale or 150) / 100)   # the list's and the card's edges
    return width, round(width * PICTURE)


def fit_picture(image, size, background=(11, 14, 19)):
    """A window's image as its picture in the panel: scaled down to fit, centered on the picture's background."""
    from PIL import Image
    image = image.copy()
    image.thumbnail(size, Image.BILINEAR, reducing_gap=2.0)
    canvas = Image.new("RGB", size, background)
    canvas.paste(image, ((size[0] - image.width) // 2, (size[1] - image.height) // 2))
    return canvas


class Pictures:
    """The agent windows' images, read from the X server: each window is drawn off-screen (Composite), so its image is
    whole also while another window covers it; DAMAGE says which windows changed since their last picture."""

    def __init__(self):
        from Xlib import display
        from Xlib.ext import composite, damage
        self.d = display.Display()
        self.d.set_error_handler(lambda *_: None)        # a window that closed between two requests
        self.root = self.d.screen().root
        self.d.composite_query_version()
        self.root.composite_redirect_subwindows(composite.RedirectAutomatic)
        self.d.damage_query_version()
        self.level = damage.DamageReportNonEmpty
        self.watched, self.changed, self.taken = {}, set(), {}
        self.d.sync()

    def follow(self, wids):
        """Watch these windows (and no others) for changes; a window not seen before counts as changed."""
        for wid in [w for w in self.watched if w not in wids]:
            self.d.damage_destroy(self.watched.pop(wid))
            self.changed.discard(wid)
            self.taken.pop(wid, None)
        for wid in wids:
            if wid not in self.watched:
                try:
                    self.watched[wid] = self.d.create_resource_object("window", wid).damage_create(self.level)
                    self.changed.add(wid)
                except Exception:  # noqa: BLE001 - closed already
                    pass

    def look(self):
        while self.d.pending_events():
            event = self.d.next_event()
            if event.type == self.d.extension_event.DamageNotify:
                self.changed.add(event.drawable.id)
                self.d.damage_subtract(event.damage)     # report the next change again
        self.d.flush()

    def due(self, now, first=()):
        """The changed window whose picture is the oldest (those in first before the others), or None."""
        ready = [w for w in self.changed if w in self.watched and now - self.taken.get(w, 0.0) >= GAP]
        return min(ready, key=lambda w: (w not in first, self.taken.get(w, 0.0)), default=None)

    def take(self, wid, now):
        """The window's image now (what of it lies on the screen), or None."""
        from PIL import Image
        from Xlib import X
        self.changed.discard(wid)
        self.taken[wid] = now
        try:
            window = self.d.create_resource_object("window", wid)
            g, at, screen = window.get_geometry(), window.translate_coords(self.root, 0, 0), self.root.get_geometry()
            x0, y0 = max(0, at.x), max(0, at.y)          # the window's part right of / below the screen's origin...
            w, h = min(g.width, screen.width + at.x) - x0, min(g.height, screen.height + at.y) - y0   # ...and inside it
            if w <= 0 or h <= 0:
                return None
            raw = read_pixels(window, x0, y0, w, h)
            return Image.frombytes("RGB", (w, h), raw, "raw", "BGRX")
        except Exception:  # noqa: BLE001 - closed, or not viewable yet
            return None


def feed_ask(request, timeout):
    """One request to the agent-screens feed (its socket in this service's runtime directory); its answer, or None."""
    path = Path(os.environ.get("XDG_RUNTIME_DIR") or "/nonexistent") / "feed.sock"
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            s.connect(str(path))
            s.sendall(json.dumps(request).encode() + b"\n")
            return json.loads(s.makefile("rb").readline() or b"null")
    except (OSError, ValueError):
        return None


def feed_close(wid, frame):
    """The feed closes the card of window `wid`; True when it took the request (a refusal is said in the card, not overruled
    by the window manager's close)."""
    listing = feed_ask({"op": "cards"}, 3.0) or {}
    identity = {"wid": wid, "window_frame": frame}
    card = next((c.get("id") for c in listing.get("cards") or []
                 if stage.matches_window(identity, c.get("xid"), c.get("window_frame"))), None)
    if card is None:
        return False
    # Once dispatched even a lost reply is ambiguous. Never send another WM close.
    feed_ask({"op": "close", "card": card, "xid": wid, "window_frame": frame}, 30.0)
    return True


def main():
    os.environ.setdefault("GDK_SCALE", "1")
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

    provider = Gtk.CssProvider()
    scale = {"now": screen_settings.read().get("monitor_scale") or 150}
    provider.load_from_data(scaled(CSS, scale["now"]))
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    layout_file = os.environ.get("OPENCODE_AGENT_PANEL_LAYOUT")     # tests: where the panel's parts are on the screen

    win = Gtk.Window(title=TITLE)
    win.set_wmclass("opencode-side-panel", "OpenCodeSidePanel")
    win.get_style_context().add_class("panel")
    win.set_decorated(False)
    win.set_keep_above(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_type_hint(Gdk.WindowTypeHint.UTILITY)

    def set_width():
        width = panel_width(scale["now"])
        hints = Gdk.Geometry()
        hints.min_width = hints.max_width = width
        hints.min_height, hints.max_height = 200, 16384
        win.set_geometry_hints(None, hints, Gdk.WindowHints.MIN_SIZE | Gdk.WindowHints.MAX_SIZE)
        win.set_default_size(width, 720)
        win.resize(width, max(200, win.get_size()[1]))

    def text(content, style, **options):
        widget = Gtk.Label(label=content)
        widget.get_style_context().add_class(style)
        widget.set_xalign(options.get("xalign", 0))
        if options.get("ellipsize", True):
            widget.set_ellipsize(Pango.EllipsizeMode.END)
        return widget

    def button(content, tip, action, style=None):
        b = Gtk.Button()
        b.words = Gtk.Label(label=content)      # its own label: Gtk.Button.set_label would make a new one each time,
        b.words.set_ellipsize(Pango.EllipsizeMode.END)            # and a label must never widen the panel
        b.add(b.words)
        b.words.show()
        if tip:
            b.set_tooltip_text(tip)
        b.set_can_focus(False)
        b.set_valign(Gtk.Align.CENTER)
        for name in (style or "").split():
            b.get_style_context().add_class(name)
        b.connect("clicked", lambda _b: (action(), refresh()))
        return b

    def classed(widget, name, on):
        (widget.get_style_context().add_class if on else widget.get_style_context().remove_class)(name)

    Glyph = glyphs.widget_class()
    symbols = []                  # (Glyph, its size in GLYPHS): sized again when the monitor's scale changes

    def symbol(name, kind):
        glyph = Glyph(name, glyph_size(GLYPHS[kind], scale["now"]))
        symbols.append((glyph, kind))
        return glyph

    def icon(name, kind, tip, action, style="icon"):
        """A button that is one symbol in its CSS colour (the colour follows :hover and the state classes)."""
        b = Gtk.Button()
        b.glyph = symbol(name, kind)
        b.add(b.glyph)
        if tip:
            b.set_tooltip_text(tip)
        b.set_can_focus(False)
        b.set_valign(Gtk.Align.CENTER)
        for name in style.split():
            b.get_style_context().add_class(name)
        b.connect("clicked", lambda _b: (action(), refresh()))
        return b

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.get_style_context().add_class("panel-box")

    # ---- the head: whether new windows show by themselves (a switch), how many windows ----------------------------
    head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    head.get_style_context().add_class("head")
    count = text("", "count", xalign=1, ellipsize=False)
    follow = icon("auto", "head", None, lambda: stage.request("follow_new", value=not stage.read_state()["follow_new"]))
    follow.set_halign(Gtk.Align.START)
    head.pack_start(follow, False, False, 0)
    head.pack_end(count, False, False, 0)
    box.pack_start(head, False, False, 0)

    # ---- the cards -----------------------------------------------------------------------------------------------
    scroller = Gtk.ScrolledWindow()
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroller.set_overlay_scrolling(True)
    cards_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=round(4 * 1.5))
    cards_box.get_style_context().add_class("cards")
    empty = symbol("stack", "empty")
    empty.get_style_context().add_class("empty")
    empty.set_tooltip_text("还没有窗口\nAgent 打开的窗口会排在这里：点缩略图换到右边放大看，点 × 关闭那个窗口。")
    cards_box.pack_start(empty, False, False, 0)
    scroller.add(cards_box)
    box.pack_start(scroller, True, True, 0)
    cards = {}                    # window id -> its widgets and what they show
    shown = {}

    def make_card(wid, frame):
        outer = Gtk.EventBox()
        outer.get_style_context().add_class("card")
        outer.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        column.get_style_context().add_class("card-inside")       # inside the card's border
        over = Gtk.Overlay()
        picture = Gtk.Image()
        picture.get_style_context().add_class("picture")
        picture.set_size_request(*picture_size(scale["now"]))
        over.add(picture)
        close = button("×", "关闭这个窗口（会再问一次）", lambda: ask_close(wid), "close")
        close.set_halign(Gtk.Align.END)
        close.set_valign(Gtk.Align.START)
        over.add_overlay(close)
        column.pack_start(over, False, False, 0)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        words.get_style_context().add_class("card-text")
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        dot = text("●", "dot", ellipsize=False)
        title = text("", "card-title")
        line.pack_start(dot, False, False, 0)
        line.pack_start(title, True, True, 0)
        state = text("", "card-state")
        for words_cut in (title, state):          # the whole text, only where it is cut short
            words_cut.set_has_tooltip(True)
            words_cut.connect("query-tooltip", lambda w, _x, _y, _keyboard, tip: (
                tip.set_text(w.get_text()), w.get_layout().is_ellipsized())[1])
        confirm = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        question = text("关闭？", "confirm")
        confirm.pack_start(question, True, True, 0)
        sure = button("关闭", "关闭窗口；Agent 在这个窗口里的工作到此结束", lambda: do_close(wid, frame), "danger")
        confirm.pack_end(button("取消", None, lambda: cards[wid].update(asked=0.0), ""), False, False, 0)
        confirm.pack_end(sure, False, False, 0)
        confirm.set_no_show_all(True)
        words.pack_start(line, False, False, 0)
        words.pack_start(state, False, False, 0)
        words.pack_start(confirm, False, False, 0)
        column.pack_start(words, False, False, 0)
        outer.add(column)

        def pressed(_widget, event):
            if event.button == 1:
                stage.request("select", wid=wid, window_frame=frame)
            return True

        outer.connect("button-press-event", pressed)
        outer.connect("enter-notify-event", lambda w, _e: classed(w, "hover", True))
        outer.connect("leave-notify-event", lambda w, event: event.detail != Gdk.NotifyType.INFERIOR and classed(
            w, "hover", False))
        cards_box.pack_start(outer, False, False, 0)
        outer.show_all()
        return {"outer": outer, "picture": picture, "close": close, "dot": dot, "title": title, "state": state,
                "confirm": confirm, "sure": sure, "asked": 0.0, "closing": 0.0, "view": None, "window_frame": frame}

    def ask_close(wid):
        cards[wid].update(asked=time.time())

    def do_close(wid, frame):
        if not frame or cards.get(wid, {}).get("window_frame") != frame:
            return
        # Through the feed: what an agent started ends with its window, as when its tab is closed in OpenCode (card_end.py);
        # the window manager's close when the feed is not there.
        def send():
            if not feed_close(wid, frame):
                stage.request("close", wid=wid, window_frame=frame)
        threading.Thread(target=send, daemon=True).start()
        cards[wid].update(asked=0.0, closing=time.time())

    # ---- the foot: the screen's settings -------------------------------------------------------------------------
    foot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    foot.get_style_context().add_class("foot")
    opened = {"on": False}
    summary = icon("screen", "foot", None, lambda: opened.update(on=not opened["on"]))   # its tooltip only while closed:
    summary.set_halign(Gtk.Align.START)                                                    # it would cover the controls
    controls = Gtk.Revealer()
    controls.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
    inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)

    def set_resolution(value):
        screen_settings.change(by="user", who="side-panel", reason="side panel", resolution=value)

    def set_scale(direction):
        current = screen_settings.read()["scale"] or 100
        target = 100 if direction == 0 else screen_settings.step_scale(current, direction)
        screen_settings.change(by="user", who="side-panel", reason="side panel", scale=target)

    grid = Gtk.Grid()
    grid.get_style_context().add_class("sizes")
    grid.set_column_homogeneous(True)
    sizes = {}
    for index, value in enumerate(screen_settings.RESOLUTIONS):
        tip = ("屏幕和 Agent 屏幕窗口一样大，1:1 不缩放，最清楚；拖动窗口大小，屏幕跟着变" if value == "follow" else
               f"屏幕固定为 {label(value)}；窗口大小不同时会出现滚动条或黑边")
        sizes[value] = (icon("fit", "size", f"跟随窗口：{tip}", lambda v=value: set_resolution(v), "") if value == "follow"
                        else button(label(value), tip, lambda v=value: set_resolution(v)))
        grid.attach(sizes[value], index % 2, index // 2, 1, 1)
    inner.pack_start(grid, False, False, 0)

    # A size of one's own: width x height, within the screen's bounds (only the placeholders say them).
    limits = screen_settings.screen_limits(dict(os.environ)) or {}
    low, high = screen_settings.bounds(limits.get("maximum"))
    own = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
    own.get_style_context().add_class("own")
    fields = []
    for what, lo, hi in (("宽", low[0], high[0]), ("高", low[1], high[1])):
        field = Gtk.Entry()
        field.set_placeholder_text(f"{lo}–{hi}")
        field.set_width_chars(4)
        field.set_max_length(4)
        field.set_alignment(0.5)
        field.set_input_purpose(Gtk.InputPurpose.DIGITS)
        field.set_tooltip_text(f"{what}：{lo}–{hi} 像素（偶数）\n回车或点 ✓：屏幕固定为这个尺寸")
        field.connect("activate", lambda _f: (apply_own(), refresh()))
        # the click into a field that is not the one being typed in selects what is there: typing replaces it
        field.fresh = False
        field.connect("button-press-event", lambda f, _e: setattr(f, "fresh", not f.is_focus()) or False)
        field.connect_after("button-release-event", lambda f, _e: f.fresh and GLib.idle_add(
            lambda: (f.select_region(0, -1), setattr(f, "fresh", False), False)[2]) and False)
        fields.append(field)

    def unflag():
        for field in fields:
            classed(field, "bad", False)
        return False

    def apply_own():
        size, exact = screen_settings.typed_size(fields[0].get_text(), fields[1].get_text(), limits.get("maximum"))
        if size is None or not exact:          # out of bounds, odd, or not a number: red, then the size it snaps to
            for field in fields:
                classed(field, "bad", True)
            GLib.timeout_add(900, unflag)
        if size is None:
            return
        fields[0].set_text(str(size[0]))
        fields[1].set_text(str(size[1]))
        value = f"{size[0]}x{size[1]}"
        screen_settings.change(by="user", who="side-panel", reason="side panel: a size typed", resolution=value,
                               custom=value)

    times = Gtk.Label(label="×")
    times.get_style_context().add_class("times")
    use = icon("check", "size", "用这个尺寸：屏幕固定为你填的宽 × 高", apply_own, "use")
    own.pack_start(fields[0], True, True, 0)
    own.pack_start(times, False, False, 0)
    own.pack_start(fields[1], True, True, 0)
    own.pack_start(use, False, False, 0)
    inner.pack_start(own, False, False, 0)

    zoom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
    zoom.get_style_context().add_class("zoom")
    zoom.set_homogeneous(True)
    value = button("150%", "界面比例：点一下恢复 100%", lambda: set_scale(0), "value")
    for widget in (button("A−", "界面缩小：所有页面和控制条（网页用 Chrome 自己的缩放，字是清楚的）", lambda: set_scale(-1)),
                   value,
                   button("A+", "界面放大：所有页面和控制条（网页用 Chrome 自己的缩放，字是清楚的）", lambda: set_scale(1))):
        zoom.pack_start(widget, True, True, 0)
    inner.pack_start(zoom, False, False, 0)
    controls.add(inner)
    foot.pack_start(controls, False, False, 0)      # opens upward: the line that was clicked stays under the pointer
    foot.pack_start(summary, False, False, 0)
    box.pack_start(foot, False, False, 0)
    win.add(box)

    try:
        pictures = Pictures()
    except Exception:  # noqa: BLE001 - no Composite or DAMAGE: the cards still switch and close windows
        pictures = None

    def on_screen(widget):
        """Whether a card lies in the part of the list that is scrolled into view."""
        adjustment, area = scroller.get_vadjustment(), widget.get_allocation()
        return area.y + area.height > adjustment.get_value() and area.y < adjustment.get_value() + adjustment.get_page_size()

    def reveal(widget):
        adjustment, area = scroller.get_vadjustment(), widget.get_allocation()
        if area.y < adjustment.get_value():
            adjustment.set_value(area.y)
        elif area.y + area.height > adjustment.get_value() + adjustment.get_page_size():
            adjustment.set_value(area.y + area.height - adjustment.get_page_size())
        return False

    def place_of(widget):
        at = widget.translate_coordinates(win, 0, 0)
        area = widget.get_allocation()
        return [at[0], at[1], area.width, area.height] if at else None

    def write_layout():
        record = {"cards": {str(wid): {"card": place_of(c["outer"]), "close": place_of(c["close"]),
                                       "confirm": place_of(c["sure"]) if c["confirm"].get_visible() else None,
                                       "on_screen": on_screen(c["outer"]), "state": c["state"].get_text(),
                                       "title": c["title"].get_text(), "pictured": c["picture"].get_pixbuf() is not None}
                              for wid, c in cards.items()},
                  "summary": place_of(summary), "follow": place_of(follow),
                  "sizes": {k: place_of(b) for k, b in sizes.items()} if opened["on"] else None,
                  "own": {"width": place_of(fields[0]), "height": place_of(fields[1]), "use": place_of(use),
                          "texts": [f.get_text() for f in fields],
                          "bad": [f.get_style_context().has_class("bad") for f in fields]} if opened["on"] else None}
        if record != shown.get("layout"):
            shown["layout"] = record
            stage.write_json(layout_file, record)

    def refresh():
        now = time.time()
        settings = screen_settings.read()
        if (settings.get("monitor_scale") or 150) != scale["now"]:
            scale["now"] = settings.get("monitor_scale") or 150
            provider.load_from_data(scaled(CSS, scale["now"]))
            set_width()
            for glyph, kind in symbols:
                glyph.set_size(glyph_size(GLYPHS[kind], scale["now"]))
            for card in cards.values():
                card["picture"].set_size_request(*picture_size(scale["now"]))
            if pictures:
                pictures.changed |= set(pictures.watched)
        state = stage.read_state()
        listed = [c["wid"] for c in state["cards"]]
        for wid in [w for w in cards if w not in listed]:
            cards.pop(wid)["outer"].destroy()
        for position, entry in enumerate(state["cards"]):
            wid = entry["wid"]
            frame = entry.get("window_frame")
            if wid in cards and cards[wid]["window_frame"] != frame:
                # The confirmation and its button callbacks belong to the old window.
                cards.pop(wid)["outer"].destroy()
                shown.pop("order", None)
            if wid not in cards:
                cards[wid] = make_card(wid, frame)
            card = cards[wid]
            if shown.get("order") != listed:          # only then: reordering lays the whole list out again
                cards_box.reorder_child(card["outer"], position)
            session = Path(entry["session"]) if entry.get("session") else None
            control = read_json(session / "control.json") if session else {}
            look, words, live = brief(control, read_json(session / "activity.json") if session else {}, now)
            asking = bool(card["asked"]) and now - card["asked"] < CONFIRM
            closing = bool(card["closing"]) and now - card["closing"] < CONFIRM
            view = (entry.get("title"), look, words, live, wid == state["selected"], asking, closing)
            if view == card["view"]:
                continue
            card["view"] = view
            card["title"].set_text(entry.get("title") or "")
            card["state"].set_text("正在关闭…" if closing else "Agent 还在用这个窗口" if asking and look == "agent"
                                   else words)
            for name in ("agent", "human", "ask"):
                classed(card["dot"], name, look == name)
                classed(card["state"], name, look == name and not asking)
            classed(card["state"], "confirm", asking)
            classed(card["dot"], "live", live)
            classed(card["outer"], "shown", wid == state["selected"])
            classed(card["outer"], "ask", look == "ask")
            card["confirm"].set_visible(asking)
            for child in card["confirm"].get_children():
                child.set_visible(asking)
            if asking:                     # the question may lie below the list's edge: bring the card into view
                GLib.timeout_add(80, reveal, card["outer"])
        shown["order"] = listed
        if shown.get("selected") != state["selected"]:
            shown["selected"] = state["selected"]
            if state["selected"] in cards:
                GLib.idle_add(reveal, cards[state["selected"]]["outer"])
        screen = Gdk.Screen.get_default()
        frame = (len(listed), state["follow_new"], screen.get_width(), screen.get_height(), settings["scale"],
                 settings["resolution"], settings["seq"], opened["on"])
        if frame != shown.get("frame"):               # nothing is drawn again while nothing changed
            shown["frame"] = frame
            empty.set_visible(not listed)
            count.set_text(str(len(listed)) if listed else "")
            count.set_tooltip_text(f"{len(listed)} 个窗口" if listed else None)
            follow.set_tooltip_text(
                "新窗口自动显示：开\nAgent 新打开的窗口自动换到右边显示（你正在操作的窗口不会被换走）。点一下关掉。"
                if state["follow_new"] else "新窗口自动显示：关\n只有你点缩略图才换到右边。点一下打开。")
            classed(follow, "on", state["follow_new"])
            change, by_agent = last_change(settings)
            summary.set_tooltip_text(f"屏幕 {frame[2]}×{frame[3]} · 界面 {settings['scale'] or 100}%"
                                     + (f"\n{change}" if change else "") + "\n点一下调分辨率和界面比例")
            summary.set_has_tooltip(not opened["on"])
            classed(summary, "open", opened["on"])
            classed(summary, "agent", by_agent and not opened["on"])
            controls.set_reveal_child(opened["on"])
            win.set_accept_focus(opened["on"])       # the size fields take typing; closed, the panel never takes keys
            for key, b in sizes.items():
                classed(b, "on", key == settings["resolution"])
            classed(use, "on", settings["resolution"] not in screen_settings.RESOLUTIONS)
            remembered = screen_settings.parse_size(settings.get("custom"))
            if remembered and not any(f.has_focus() for f in fields):
                fields[0].set_text(str(remembered[0]))
                fields[1].set_text(str(remembered[1]))
            value.words.set_text(f"{settings['scale'] or 100}%")
        if pictures:
            pictures.follow(listed)
            pictures.look()
            wid = pictures.due(now, [w for w, c in cards.items() if on_screen(c["outer"])])
            if wid in cards and on_screen(cards[wid]["outer"]):
                image = pictures.take(wid, now)
                if image is not None:
                    small = fit_picture(image, picture_size(scale["now"]))
                    cards[wid]["picture"].set_from_pixbuf(GdkPixbuf.Pixbuf.new_from_bytes(
                        GLib.Bytes.new(small.tobytes()), GdkPixbuf.Colorspace.RGB, False, 8, small.width, small.height,
                        small.width * 3))
        if layout_file:
            write_layout()
        return True

    win.connect("destroy", Gtk.main_quit)
    set_width()
    win.show_all()
    refresh()
    win.move(0, 0)
    GLib.timeout_add(TICK, refresh)
    Gtk.main()


if __name__ == "__main__":
    sys.exit(main())
