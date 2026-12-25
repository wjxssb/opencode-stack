#!/usr/bin/python3
"""The control bar of one agent window on the agent screen (:418): who operates it now, what the agent is doing, and
the buttons that change it. agent_screens.py keeps it directly above the window it controls, as that window's header,
and shows it with its window: the bar of the window on the stage is visible, the others wait behind the curtain.

Who operates a window changes only by a button (2026-11-09, the user: "有按键让人自己点击辅助还是agent继续好，而不是程序
自动判断"): 「我来操作」 hands the window to the user, 「交还 Agent」 hands it back. While the agent holds a window the
user's clicks and keys do not reach it (agent_screens.py covers it with a shield); a click there only points at
「我来操作」 here. Every change bumps the window's control epoch, so what the agent saw before it is stale.

Same arguments and files as capkit's control_bar.py, plus optional ones; the protocol is capkit's (gui_host.py):
  control_bar.py --session DIR --title T [--card ID]
  DIR/control.json  {"mode": "agent"|"human"|"paused", "by", "ts", "epoch"?, "reason"?, "note"?, "outcome"?}
                    read, and written on a click (capkit readers look only at "mode")
  DIR/activity.json {"op", "ts", "step"?, "lasts"?}                  read: the agent's latest step (lasts: how it is until the next)
  DIR/card.json     {"caps": {"zoom"}, "zoom"?, ...}                  read: what this window offers (its server writes it)
  DIR/view.json     {"zoom": {"op", "seq"}, "by", "ts"}               written: the user's zoom requests
  DIR/hint.json     {"ts", "what"}                                    read: the user clicked the shielded window
The bar never touches the app and takes the keyboard only while the user types a note for the agent. Its window is
titled "控制 · T" (paired with the window T) and, with --card, carries _OPENCODE_CARD=ID like the window it controls.

Symbols, not words (2026-11-12, the user: "借鉴图标表示一切的风格，不需要那么多文字"): who holds the window is one
symbol in its colour at the bar's left (glyphs.py: the agent's pointer, green, bright while it acts; the user's hand,
blue; the hand in amber when the agent asks for a step; two bars when paused), and the buttons are symbols on their
colours: 我来操作 a hand on red, 交还 Agent the agent's pointer on green (a check when the asked step is done), 做不了
a barred circle, 继续 a play sign. Words beside them are only what the agent does or asks and the user's note; every
sentence that explained the bar is its symbol's tooltip.
"""
import argparse
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

# realpath: callers start the bar through ~/.local/bin/opencode-agent-control-bar (a link) with python -I, which puts
# no directory on sys.path, and the link's directory has no screen_settings.py (2026-11-10: 0.6.0's bar died on this
# import in every sandbox of visual-sandbox 1.7.0, which had no 我来操作 / 交还 Agent bar since)
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import glyphs  # noqa: E402
import screen_settings  # noqa: E402

LABEL = {"agent": "Agent 操作中", "human": "你在操作", "ask": "Agent 请你帮忙", "paused": "已暂停", "unknown": "状态未知"}
ACTING = 4.0          # an activity this recent is the step in progress
RECENT = 120.0        # older activities are not shown
HINT = 3.5            # how long a click on the shielded window keeps the hint up


def scaled(css, scale):
    """The bar's style at the screen's interface scale (screen_settings.py). The sizes below were drawn for twice the
    pixels shown at three quarters (the view before 2026-11-09), 1.5 times on the user's monitor: at 100% the bar
    looks as it did then, and it grows with the scale like the pages do. The view is 1:1 now, so nothing else
    makes the bars larger."""
    k = 1.5 * (scale or 100) / 100
    return re.sub(rb"(\d+(?:\.\d+)?)px", lambda m: b"%.1fpx" % (float(m.group(1)) * k), css)


CSS = b"""
window.ocbar { background-color: #161a22; }
.ocbar-row { padding: 0 6px; border-bottom: 2px solid #2b3240; }
.ocbar-row.agent { border-bottom-color: #2f9e5b; }
.ocbar-row.human { border-bottom-color: #3b82f6; }
.ocbar-row.ask { border-bottom-color: #f59e0b; }
.ocbar-row.paused, .ocbar-row.unknown { border-bottom-color: #8b93a1; }
.state { color: #8b93a1; }
.state.agent { color: #2f9e5b; }
.state.agent.live { color: #4ade80; }
.state.human { color: #60a5fa; }
.state.ask { color: #fbbf24; }
.state.unknown { color: #f59e0b; }
.dot { font-size: 9px; color: #4b5563; }
.title { color: #f3f4f6; font-weight: 700; font-size: 10px; }
.where { color: #8b93a1; font-size: 9.5px; }
.seg { background-color: #202734; border-radius: 7px; border: 1px solid #2b3240; margin: 2px 0 2px 6px; padding: 0 1px; }
.seg button.tool { margin: 1px 0; padding: 0 6px; border-radius: 6px; }
.detail { color: #c3cad6; font-size: 9.5px; margin-left: 6px; }
.detail.ask { color: #fbbf24; font-weight: 600; }
.detail.hint { color: #fca5a5; font-weight: 700; }
.zoom { color: #cbd5e1; font-size: 9px; }
entry { min-height: 0; padding: 0 6px; font-size: 9.5px; border-radius: 6px; background-color: #0f131a;
        color: #e5e7eb; border: 1px solid #3a4354; }
button { min-height: 0; min-width: 0; padding: 0 9px; margin: 1px 0 1px 4px; border-radius: 7px; border: none;
         box-shadow: none; background-image: none; font-size: 9.5px; font-weight: 600; text-shadow: none; }
button.take { background-color: #e5484d; color: #ffffff; }
button.take:hover { background-color: #f2555a; }
button.take.flash { background-color: #fbbf24; color: #111827; }
button.glyph { padding: 1px 10px; }
button.give { background-color: #2f9e5b; color: #ffffff; }
button.give:hover { background-color: #37b169; }
button.plain { background-color: #2b3240; color: #e5e7eb; }
button.plain:hover { background-color: #3a4354; }
button.tool { background-color: transparent; color: #cbd5e1; padding: 0 5px; margin: 1px 0 1px 1px; }
button.tool:hover { background-color: #2b3240; }
"""


def read_json(path):
    try:
        with open(path) as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def write_json(path, record):
    """The whole file replaced at once (as capkit's store writes it), so a reader never sees half a state."""
    tmp = path.with_name(f"{path.name}.bar-{os.getpid()}-{threading.get_ident()}.tmp")      # (the feed writes from many threads)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def control_record(state, mode, note=None, outcome=None, now=None):
    """The next control.json after a click: the new holder, a bumped epoch, and what it replaced (for the record).
    A hand-back carries the user's note and how the asked step ended ("done" or "declined")."""
    state = state if isinstance(state, dict) else {}
    epoch = state.get("epoch") if isinstance(state.get("epoch"), int) else 0
    record = {"mode": mode, "by": "human-bar", "ts": now if now is not None else time.time(), "epoch": epoch + 1,
              "previous": {k: state[k] for k in ("mode", "by", "ts", "reason") if k in state}}
    if mode == "agent":
        if note:
            record["note"] = note[:500]
        if outcome:
            record["outcome"] = outcome
        if state.get("mode") == "human" and state.get("reason"):
            record["answered"] = state["reason"]
    return record


def write_control(path, mode, note=None, outcome=None):
    write_json(path, control_record(read_json(path), mode, note, outcome))


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    return f"{seconds // 3600} 小时 {seconds % 3600 // 60} 分"


def describe(state, activity, now, hint=None):
    """(look, detail text, detail style, agent acting right now). look: agent | human | ask | paused | unknown."""
    if state is None:
        return "unknown", "控制状态读不到：Agent 不会再输入，请选择谁来操作", "ask", False
    mode = state.get("mode", "agent") if state else "agent"
    if mode not in ("agent", "human", "paused"):
        return "unknown", "控制状态读不到：Agent 不会再输入，请选择谁来操作", "ask", False
    held = ago(now - state["ts"]) if isinstance(state.get("ts"), (int, float)) else ""
    if mode == "human":
        if state.get("reason") and state.get("by") == "agent":
            return "ask", f"Agent 请你：{state['reason']}", "ask", False
        return "human", f"Agent 已停手（{held}），你直接在窗口里操作；做完点「交还 Agent」，它从当前画面接着做", "", False
    if mode == "paused":
        return "paused", f"Agent 暂停中（{held}），不会输入任何东西", "", False
    if hint and isinstance(hint.get("ts"), (int, float)) and now - hint["ts"] < HINT:
        return "agent", "Agent 正在操作这个窗口，你的点击没有送进去 · 要自己动手先点「我来操作」", "hint", False
    op, ts = (activity or {}).get("op"), (activity or {}).get("ts")
    if op and (activity or {}).get("lasts") is True:
        return "agent", op, "", False                 # how the program is until the agent's next step
    if op and isinstance(ts, (int, float)) and now - ts < ACTING:
        return "agent", f"正在：{op}", "", True
    if op and isinstance(ts, (int, float)) and now - ts < RECENT:
        return "agent", f"上一步：{op}（{ago(now - ts)}前）", "", False
    if str(state.get("by")).startswith("human") and state.get("note"):
        return "agent", f"你交还时留言：{state['note']}", "", False
    return "agent", "要自己动手先点「我来操作」；做完点「交还 Agent」，Agent 会看到你改了什么再继续", "", False


def headline(state, activity, now):
    """The words the bar shows beside its symbols: what the agent does or did last (its step), the step it asks for,
    the user's note on a hand-back; otherwise none (describe()'s sentence is the tooltip)."""
    if not isinstance(state, dict):
        return ""
    mode = state.get("mode", "agent") if state else "agent"
    if mode == "human":
        return state["reason"] if state.get("reason") and state.get("by") == "agent" else ""
    if mode != "agent":
        return ""
    op, ts = (activity or {}).get("op"), (activity or {}).get("ts")
    if op and isinstance(ts, (int, float)) and (now - ts < RECENT or (activity or {}).get("lasts") is True):
        return op
    if str(state.get("by")).startswith("human") and state.get("note"):
        return f"“{state['note']}”"
    return ""


# The symbol of who holds the window, by look.
STATE_GLYPH = {"agent": "cursor", "human": "hand", "ask": "hand", "paused": "pause", "unknown": "question"}

# Which buttons show in each look (pack_end: the first is rightmost).
ORDER = {"agent": ("take",), "human": ("give", "note"), "ask": ("give", "decline", "note"),
         "paused": ("resume", "take"), "unknown": ("give", "take")}


def view_request(path, **change):
    """The user's zoom request for this window, which its server acts on (an agent's own requests go the same way:
    "size", and "maximized" to have its window shown on the stage, which agent_screens.py acts on)."""
    current = read_json(path) or {}
    record = {**current, **change, "by": "human-bar", "ts": time.time()}
    if "zoom" in change:
        seq = (current.get("zoom") or {}).get("seq", 0) if isinstance(current.get("zoom"), dict) else 0
        record["zoom"] = {"op": change["zoom"], "seq": seq + 1}
    write_json(path, record)


def set_card_property(win, card):
    """_OPENCODE_CARD on the bar's X window: agent_screens.py pairs it with the window that carries the same id."""
    try:
        from Xlib import X, display
        gdk_window = win.get_window()
        d = display.Display()
        try:
            w = d.create_resource_object("window", gdk_window.get_xid())
            w.change_property(d.intern_atom("_OPENCODE_CARD"), d.intern_atom("UTF8_STRING"), 8, card.encode())
            d.flush()
        finally:
            d.close()
        return X
    except Exception:  # noqa: BLE001 - without the property the bar still pairs by its title
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--title", default="OpenCode")
    ap.add_argument("--card", default=None)
    a = ap.parse_args()
    os.environ.setdefault("GDK_SCALE", "1")        # sizes come from the interface scale (scaled()), not GDK
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango
    Glyph = glyphs.widget_class()

    sdir = Path(a.session)
    ctl, act, card_file, view_file, hint_file = (sdir / n for n in
                                                 ("control.json", "activity.json", "card.json", "view.json", "hint.json"))

    provider = Gtk.CssProvider()
    scale = {"now": screen_settings.read()["scale"]}
    provider.load_from_data(scaled(CSS, scale["now"]))
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    win = Gtk.Window(title=f"控制 · {a.title}")
    win.set_wmclass("opencode-control-bar", "OpenCodeControlBar")
    win.get_style_context().add_class("ocbar")
    win.set_decorated(False)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)          # a click on the bar never takes the keyboard from the app window...
    win.set_focus_on_map(False)
    win.set_type_hint(Gdk.WindowTypeHint.UTILITY)
    win.set_default_size(900, 20)
    win.set_size_request(240, 20)

    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    row.get_style_context().add_class("ocbar-row")
    def units(n):
        """n of the bar's CSS pixels (scaled() makes those 1.5 times the interface scale), in pixels."""
        return round(n * 1.5 * (scale["now"] or 100) / 100)

    chip = Glyph("cursor", units(11))         # who holds the window
    chip.get_style_context().add_class("state")
    chip.set_has_tooltip(True)
    # The window's title as every card shows it (2026-11-14, the user: Blender's bar and the web page's bar differ,
    # 「修复统一化。要好看ui审美」): what it is in bold ("Blender", "Chrome"), where or whose in a quieter tone
    # ("gu7RmFJc", "www.apple.com"), the agent's step after them.
    app, _, where_text = a.title.partition(" · ")
    title = Gtk.Label(label=app)
    title.get_style_context().add_class("title")
    title.set_ellipsize(Pango.EllipsizeMode.END)
    title.set_max_width_chars(24)
    title.set_tooltip_text(a.title)
    where = Gtk.Label(label=where_text)
    where.get_style_context().add_class("where")
    where.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    where.set_max_width_chars(36)
    where.set_no_show_all(not where_text)
    detail = Gtk.Label()
    detail.get_style_context().add_class("detail")
    detail.set_ellipsize(Pango.EllipsizeMode.END)
    detail.set_xalign(0)
    for widget, expand in ((chip, False), (title, False), (where, False), (detail, True)):
        widget.set_valign(Gtk.Align.CENTER)
        row.pack_start(widget, expand, expand, 0)

    note = Gtk.Entry()
    note.set_width_chars(18)
    note.set_valign(Gtk.Align.CENTER)
    note.set_tooltip_text("给 Agent 留言（可选）；回车 = 交还 Agent")

    def note_symbol():
        picture = glyphs.image("bubble", units(9), "#7c8597")
        note.set_icon_from_pixbuf(Gtk.EntryIconPosition.PRIMARY, GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(picture.tobytes()), GdkPixbuf.Colorspace.RGB, True, 8, picture.width, picture.height,
            picture.width * 4))
    note_symbol()

    def click(mode, outcome=None):
        text = note.get_text().strip() if mode == "agent" else ""
        write_control(ctl, mode, text or None, outcome)
        note.set_text("")
        refresh()

    buttons, glyph_of = {}, {}
    for key, name, style, action, tip in (
            ("take", "hand", "take", lambda: click("human"),
             "我来操作\nAgent 立刻停手（正在做的这一步做完就停，不再发送任何输入），这个窗口交给你"),
            ("give", "cursor", "give", lambda: click("agent", "done"),
             "交还 Agent\nAgent 从当前画面接着做：它先看你改了什么（前后画面和页面变化），再决定下一步"),
            ("decline", "decline", "plain", lambda: click("agent", "declined"),
             "做不了\n告诉 Agent 这一步你没做或做不了；它会停下来在对话里问你"),
            ("resume", "play", "give", lambda: click("agent", "done"), "继续\n让 Agent 从当前画面继续")):
        b = Gtk.Button()
        glyph_of[key] = Glyph(name, units(10))
        b.add(glyph_of[key])
        for cls in (style, "glyph"):
            b.get_style_context().add_class(cls)
        b.set_tooltip_text(tip)
        b.set_can_focus(False)
        b.set_valign(Gtk.Align.CENTER)
        b.connect("clicked", lambda _b, f=action: f())
        buttons[key] = b
    buttons["note"] = note
    note.connect("activate", lambda _e: click("agent", "done"))

    tools = {}
    for key, text, tip, action in (
            ("zoom_out", "A−", "缩小页面（Agent 下一步前会知道缩放变了）", lambda: view_request(view_file, zoom="out")),
            ("zoom_reset", "100%", "恢复 100%", lambda: view_request(view_file, zoom="reset")),
            ("zoom_in", "A+", "放大页面，字更清楚（Agent 截图也更清楚）", lambda: view_request(view_file, zoom="in"))):
        b = Gtk.Button(label=text)
        b.get_style_context().add_class("tool")
        b.set_tooltip_text(tip)
        b.set_can_focus(False)
        b.set_valign(Gtk.Align.CENTER)
        b.connect("clicked", lambda _b, f=action: (f(), refresh()))
        tools[key] = b
    for key in ("give", "decline", "resume", "take", "note"):
        row.pack_end(buttons[key], False, False, 0)
    # The page's zoom as one control (A− · 150% · A+), shown only for a window that offers it.
    seg = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
    seg.get_style_context().add_class("seg")
    seg.set_valign(Gtk.Align.CENTER)
    for key in ("zoom_out", "zoom_reset", "zoom_in"):
        seg.pack_start(tools[key], False, False, 0)
    seg.set_no_show_all(True)
    row.pack_end(seg, False, False, 0)
    win.add(row)
    last = {}

    def refresh():
        if not sdir.is_dir():
            Gtk.main_quit()  # the session ended (its host removed it): nothing left to control
            return False
        now = time.time()
        wanted = screen_settings.read()["scale"]
        if wanted != scale["now"]:
            scale["now"] = wanted
            provider.load_from_data(scaled(CSS, wanted))
            chip.set_size(units(11))
            for glyph in glyph_of.values():
                glyph.set_size(units(10))
            note_symbol()
            last.pop("view", None)
            win.resize(1, 1)       # shrink to the new natural height; agent_screens.py sets the width again
        state = read_json(ctl)
        activity = read_json(act)
        look, text, style, live = describe(state, activity, now, read_json(hint_file))
        words = headline(state, activity, now)
        card = read_json(card_file) or {}
        caps = card.get("caps") if isinstance(card.get("caps"), dict) else {}
        zoom = card.get("zoom") if isinstance(card.get("zoom"), str) else None
        view = (look, text, words, style, live, bool(caps.get("zoom")), zoom)
        if view == last.get("view"):
            return True
        last["view"] = view
        for ctx in (row.get_style_context(), chip.get_style_context()):
            for m in LABEL:
                ctx.remove_class(m)
            ctx.add_class(look)
        chip.set_name(STATE_GLYPH.get(look, "question"))
        chip.set_tooltip_text(f"{LABEL.get(look, '状态未知')}\n{text}")
        detail.set_text(words)
        detail.set_tooltip_text(text if words else None)
        for s in ("ask", "hint"):
            (detail.get_style_context().add_class if style == s else detail.get_style_context().remove_class)(s)
        (buttons["take"].get_style_context().add_class if style == "hint"
         else buttons["take"].get_style_context().remove_class)("flash")
        (chip.get_style_context().add_class if live else chip.get_style_context().remove_class)("live")
        for key, b in buttons.items():
            b.set_visible(key in ORDER[look])
        glyph_of["give"].set_name("check" if look == "ask" else "cursor")
        buttons["give"].set_tooltip_text(
            ("完成，交还 Agent\n你做完了 Agent 请你做的这一步；" if look == "ask" else "交还 Agent\n")
            + "Agent 从当前画面接着做：它先看你改了什么（前后画面和页面变化），再决定下一步")
        # Typing a note needs the keyboard: the bar accepts focus only while a note can be written.
        win.set_accept_focus(look in ("human", "ask"))
        for key in ("zoom_in", "zoom_reset", "zoom_out"):
            tools[key].set_visible(bool(caps.get("zoom")))
        tools["zoom_reset"].set_label(zoom or "100%")
        seg.set_visible(bool(caps.get("zoom")))
        return True

    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    if a.card:
        set_card_property(win, a.card)
    refresh()
    win.move(0, 0)
    GLib.timeout_add(300, refresh)
    Gtk.main()


if __name__ == "__main__":
    sys.exit(main())
