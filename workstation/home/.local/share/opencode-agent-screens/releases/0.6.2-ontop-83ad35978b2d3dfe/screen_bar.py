#!/usr/bin/python3
"""The screen bar across the top of the agent screen (:418): the screen's resolution and interface scale, and the
last change of either, who made it and why (2026-11-09, the user: "我能随意放大比例 … 手动调分辨率，清晰度 …
调了要有 trace 相关详细记录").

  分辨率  跟随窗口 | 1920×1080 | 2560×1440 | 3840×2160
          跟随窗口: the screen is as large as the Agent 屏幕 window, 1:1, so the view never scales (nothing blurs);
          a fixed size shows with scroll bars or a border when the window has another size.
  界面    A− 150% A+: how large pages (Chrome's own zoom, drawn sharp) and the cards' bars are drawn.

This bar keeps the size of the monitor's own scale (monitor_scale), whatever the interface scale: its buttons stay under
the pointer (2026-11-09, live: after A+ the bar grew, its buttons moved right and a second click at the same spot
fixed the resolution at 3840×2160 instead).

A click writes screen_settings.py's file (by "user"); agent_screens.py applies the resolution and journals every change,
tier1-browser zooms the pages and tells each agent what changed before its next action. The bar never takes the
keyboard. agent_screens.py starts it and keeps it across the top; its window is titled SCREEN_BAR_TITLE.
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import screen_settings  # noqa: E402
from control_bar import scaled  # noqa: E402

TITLE = "Agent 屏幕 · 屏幕条"
WHO = {"user": "你", "agent": "Agent", "default": "按显示器", "viewer": "窗口"}
WHAT = {"scale": "界面", "resolution": "分辨率"}

CSS = b"""
window.screenbar { background-color: #0f1319; }
.screenbar-row { padding: 2px 8px; border-bottom: 1px solid #262d3a; }
.name { color: #e5e7eb; font-weight: 700; font-size: 10px; }
.size { color: #9aa3b2; font-size: 9.5px; }
.label { color: #7c8597; font-size: 9px; margin-left: 10px; }
.last { color: #7c8597; font-size: 9px; }
.last.agent { color: #fbbf24; }
.sep { color: #3a4252; font-size: 9px; }
button { min-height: 0; min-width: 0; padding: 0 8px; margin: 1px 0 1px 3px; border-radius: 7px; border: none;
         box-shadow: none; background-image: none; font-size: 9.5px; font-weight: 600; text-shadow: none;
         background-color: #1f2632; color: #cbd5e1; }
button:hover { background-color: #2b3445; }
button.on { background-color: #3b82f6; color: #ffffff; }
button.value { background-color: transparent; color: #f3f4f6; padding: 0 4px; }
"""


def label(size):
    return size.replace("x", "×") if size != "follow" else "跟随窗口"


def last_change(settings):
    """The latest change in words: "11:42 你：界面 125% → 150%", with an agent's reason."""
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


def main():
    os.environ.setdefault("GDK_SCALE", "1")
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk, Pango

    settings = screen_settings.read()
    provider = Gtk.CssProvider()
    bar_scale = {"now": settings.get("monitor_scale") or 150}
    provider.load_from_data(scaled(CSS, bar_scale["now"]))
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    win = Gtk.Window(title=TITLE)
    win.set_wmclass("opencode-screen-bar", "OpenCodeScreenBar")
    win.get_style_context().add_class("screenbar")
    win.set_decorated(False)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_type_hint(Gdk.WindowTypeHint.UTILITY)
    win.set_default_size(1200, 20)

    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    row.get_style_context().add_class("screenbar-row")

    def text(content, style):
        widget = Gtk.Label(label=content)
        widget.get_style_context().add_class(style)
        widget.set_valign(Gtk.Align.CENTER)
        return widget

    def button(content, tip, action, style=None):
        b = Gtk.Button(label=content)
        b.set_tooltip_text(tip)
        b.set_can_focus(False)
        b.set_valign(Gtk.Align.CENTER)
        if style:
            b.get_style_context().add_class(style)
        b.connect("clicked", lambda _b: (action(), refresh()))
        return b

    def set_resolution(value):
        screen_settings.change(by="user", who="screen-bar", reason="screen bar", resolution=value)

    def set_scale(direction):
        current = screen_settings.read()["scale"] or 100
        target = 100 if direction == 0 else screen_settings.step_scale(current, direction)
        screen_settings.change(by="user", who="screen-bar", reason="screen bar", scale=target)

    size = text("", "size")
    for widget in (text("Agent 屏幕", "name"), size):
        row.pack_start(widget, False, False, 0)
    row.pack_start(text("分辨率", "label"), False, False, 0)
    sizes = {}
    for value in screen_settings.RESOLUTIONS:
        tip = ("屏幕和 Agent 屏幕窗口一样大，1:1 不缩放，最清楚；拖动窗口大小，屏幕跟着变" if value == "follow" else
               f"屏幕固定为 {label(value)}；窗口大小不同时会出现滚动条或黑边")
        sizes[value] = button(label(value), tip, lambda v=value: set_resolution(v))
        row.pack_start(sizes[value], False, False, 0)
    row.pack_start(text("界面", "label"), False, False, 0)
    smaller = button("A−", "缩小所有页面和控制条（网页用 Chrome 自己的缩放，字是清楚的）", lambda: set_scale(-1))
    value = button("150%", "恢复 100%", lambda: set_scale(0), "value")
    larger = button("A+", "放大所有页面和控制条（网页用 Chrome 自己的缩放，字是清楚的）", lambda: set_scale(1))
    for widget in (smaller, value, larger):
        row.pack_start(widget, False, False, 0)
    last = text("", "last")
    last.set_ellipsize(Pango.EllipsizeMode.END)
    last.set_xalign(1)
    row.pack_end(last, True, True, 0)
    win.add(row)
    shown = {}

    def refresh():
        current = screen_settings.read()
        screen = Gdk.Screen.get_default()
        view = (current["resolution"], current["scale"], current["seq"], screen.get_width(), screen.get_height())
        if view == shown.get("view"):
            return True
        if (current.get("monitor_scale") or 150) != bar_scale["now"]:
            bar_scale["now"] = current.get("monitor_scale") or 150
            provider.load_from_data(scaled(CSS, bar_scale["now"]))
            win.resize(1, 1)
        shown["view"] = view
        size.set_text(f"{view[3]} × {view[4]} · {'1:1 跟随窗口' if current['resolution'] == 'follow' else '固定'}")
        for key, b in sizes.items():
            (b.get_style_context().add_class if key == current["resolution"] else b.get_style_context().remove_class)("on")
        value.set_label(f"{current['scale'] or 100}%")
        words, by_agent = last_change(current)
        last.set_text(words)
        last.set_tooltip_text(words)
        (last.get_style_context().add_class if by_agent else last.get_style_context().remove_class)("agent")
        return True

    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    refresh()
    win.move(0, 0)
    GLib.timeout_add(500, refresh)
    Gtk.main()


if __name__ == "__main__":
    sys.exit(main())
