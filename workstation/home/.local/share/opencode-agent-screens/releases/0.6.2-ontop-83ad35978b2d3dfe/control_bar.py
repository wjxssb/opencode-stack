#!/usr/bin/python3
"""The control bar of one agent window on the agent screen (:418): who operates it now, what the agent is doing, and
the buttons that change it. agent_screens.py keeps it directly above the window it controls, as that window's header.

Who operates a window changes only by a button (2026-11-09, the user: "有按键让人自己点击辅助还是agent继续好，而不是程序
自动判断"): 「我来操作」 hands the window to the user, 「交还 Agent」 hands it back. While the agent holds a window the
user's clicks and keys do not reach it (agent_screens.py covers it with a shield); a click there only points at
「我来操作」 here. Every change bumps the window's control epoch, so what the agent saw before it is stale.

Same arguments and files as capkit's control_bar.py, plus optional ones; the protocol is capkit's (gui_host.py):
  control_bar.py --session DIR --title T [--card ID]
  DIR/control.json  {"mode": "agent"|"human"|"paused", "by", "ts", "epoch"?, "reason"?, "note"?, "outcome"?}
                    read, and written on a click (capkit readers look only at "mode")
  DIR/activity.json {"op", "ts", "step"?}                            read: the agent's latest step
  DIR/card.json     {"caps": {"maximize", "zoom"}, "zoom"?, ...}      read: what this window offers (its server writes it)
  DIR/view.json     {"maximized", "zoom": {"op", "seq"}, "by", "ts"}  written: the user's size and zoom requests
  DIR/hint.json     {"ts", "what"}                                    read: the user clicked the shielded window
The bar never touches the app and takes the keyboard only while the user types a note for the agent. Its window is
titled "控制 · T" (paired with the window T) and, with --card, carries _OPENCODE_CARD=ID like the window it controls.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# realpath: callers start the bar through ~/.local/bin/opencode-agent-control-bar (a link) with python -I, which puts
# no directory on sys.path, and the link's directory has no screen_settings.py (2026-11-10: 0.6.0's bar died on this
# import in every sandbox of visual-sandbox 1.7.0, which had no 我来操作 / 交还 Agent bar since)
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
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
.chip { border-radius: 8px; padding: 0 7px; font-weight: 700; font-size: 9.5px; color: #ffffff; }
.chip.agent { background-color: #2f9e5b; }
.chip.human { background-color: #3b82f6; }
.chip.ask { background-color: #d97706; }
.chip.paused, .chip.unknown { background-color: #6b7280; }
.dot { font-size: 9px; color: #4b5563; }
.dot.live { color: #4ade80; }
.title { color: #f3f4f6; font-weight: 600; font-size: 10px; }
.detail { color: #9aa3b2; font-size: 9.5px; }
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
    tmp = path.with_name(f"{path.name}.bar-{os.getpid()}.tmp")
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
    if op and isinstance(ts, (int, float)) and now - ts < ACTING:
        return "agent", f"正在：{op}", "", True
    if op and isinstance(ts, (int, float)) and now - ts < RECENT:
        return "agent", f"上一步：{op}（{ago(now - ts)}前）", "", False
    if state.get("by") == "human-bar" and state.get("note"):
        return "agent", f"你交还时留言：{state['note']}", "", False
    return "agent", "要自己动手先点「我来操作」；做完点「交还 Agent」，Agent 会看到你改了什么再继续", "", False


# Which buttons show in each look (pack_end: the first is rightmost).
ORDER = {"agent": ("take",), "human": ("give", "note"), "ask": ("give", "decline", "note"),
         "paused": ("resume", "take"), "unknown": ("give", "take")}


def view_request(path, **change):
    """The user's size or zoom request for this window: its server (zoom) and agent_screens.py (size) act on it."""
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
    from gi.repository import Gdk, GLib, Gtk, Pango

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
    win.set_keep_above(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)          # a click on the bar never takes the keyboard from the app window...
    win.set_focus_on_map(False)
    win.set_type_hint(Gdk.WindowTypeHint.UTILITY)
    win.set_default_size(900, 20)
    win.set_size_request(240, 20)

    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    row.get_style_context().add_class("ocbar-row")
    dot = Gtk.Label(label="●")
    dot.get_style_context().add_class("dot")
    chip = Gtk.Label()
    chip.get_style_context().add_class("chip")
    title = Gtk.Label(label=a.title)
    title.get_style_context().add_class("title")
    title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    title.set_max_width_chars(40)
    detail = Gtk.Label()
    detail.get_style_context().add_class("detail")
    detail.set_ellipsize(Pango.EllipsizeMode.END)
    detail.set_xalign(0)
    for widget, expand in ((dot, False), (chip, False), (title, False), (detail, True)):
        widget.set_valign(Gtk.Align.CENTER)
        row.pack_start(widget, expand, expand, 0)

    note = Gtk.Entry()
    note.set_placeholder_text("给 Agent 留言（可选）")
    note.set_width_chars(22)
    note.set_valign(Gtk.Align.CENTER)

    def click(mode, outcome=None):
        text = note.get_text().strip() if mode == "agent" else ""
        write_control(ctl, mode, text or None, outcome)
        note.set_text("")
        refresh()

    buttons = {}
    for key, text, style, action, tip in (
            ("take", "我来操作", "take", lambda: click("human"),
             "Agent 立刻停手（正在做的这一步做完就停，不再发送任何输入），这个窗口交给你"),
            ("give", "交还 Agent", "give", lambda: click("agent", "done"),
             "Agent 从当前画面接着做：它先看你改了什么（前后画面和页面变化），再决定下一步"),
            ("decline", "做不了", "plain", lambda: click("agent", "declined"),
             "告诉 Agent 这一步你没做或做不了；它会停下来在对话里问你"),
            ("resume", "继续", "give", lambda: click("agent", "done"), "让 Agent 从当前画面继续")):
        b = Gtk.Button(label=text)
        b.get_style_context().add_class(style)
        b.set_tooltip_text(tip)
        b.set_can_focus(False)
        b.set_valign(Gtk.Align.CENTER)
        b.connect("clicked", lambda _b, f=action: f())
        buttons[key] = b
    buttons["note"] = note
    note.connect("activate", lambda _e: click("agent", "done"))

    tools = {}
    for key, text, tip, action in (
            ("max", "⤢", "设为主窗口：占屏幕左边 2/3，其他窗口在右边照常可见 / 还原（Agent 下一步前会知道窗口变了）",
             lambda: view_request(view_file, maximized=not bool((read_json(view_file) or {}).get("maximized")))),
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
    separator = Gtk.Label(label="│")
    separator.get_style_context().add_class("dot")
    for key in ("zoom_in", "zoom_reset", "zoom_out"):
        row.pack_end(tools[key], False, False, 0)
    row.pack_end(tools["max"], False, False, 0)
    row.pack_end(separator, False, False, 0)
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
            win.resize(1, 1)       # shrink to the new natural height; agent_screens.py sets the width again
        state = read_json(ctl)
        look, text, style, live = describe(state, read_json(act), now, read_json(hint_file))
        card = read_json(card_file) or {}
        caps = card.get("caps") if isinstance(card.get("caps"), dict) else {}
        maximized = bool((read_json(view_file) or {}).get("maximized"))
        zoom = card.get("zoom") if isinstance(card.get("zoom"), str) else None
        view = (look, text, style, live, bool(caps.get("maximize")), bool(caps.get("zoom")), maximized, zoom)
        if view == last.get("view"):
            return True
        last["view"] = view
        for ctx in (row.get_style_context(), chip.get_style_context()):
            for m in LABEL:
                ctx.remove_class(m)
            ctx.add_class(look)
        chip.set_text(LABEL.get(look, "状态未知"))
        detail.set_text(text)
        detail.set_tooltip_text(text)
        for s in ("ask", "hint"):
            (detail.get_style_context().add_class if style == s else detail.get_style_context().remove_class)(s)
        (buttons["take"].get_style_context().add_class if style == "hint"
         else buttons["take"].get_style_context().remove_class)("flash")
        (dot.get_style_context().add_class if live else dot.get_style_context().remove_class)("live")
        for key, b in buttons.items():
            b.set_visible(key in ORDER[look])
        buttons["give"].set_label("完成，交还 Agent" if look == "ask" else "交还 Agent")
        # Typing a note needs the keyboard: the bar accepts focus only while a note can be written.
        win.set_accept_focus(look in ("human", "ask"))
        tools["max"].set_visible(bool(caps.get("maximize")))
        tools["max"].set_label("⤡" if maximized else "⤢")
        for key in ("zoom_in", "zoom_reset", "zoom_out"):
            tools[key].set_visible(bool(caps.get("zoom")))
        tools["zoom_reset"].set_label(zoom or "100%")
        separator.set_visible(bool(caps.get("maximize") or caps.get("zoom")))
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
