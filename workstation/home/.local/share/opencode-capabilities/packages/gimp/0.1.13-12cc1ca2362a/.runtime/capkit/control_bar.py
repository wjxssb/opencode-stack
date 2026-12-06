#!/usr/bin/env python3
"""Small always-on-top bar on the agent screen: who is in control of this GUI session, and one click to change it.

"我来操作" sets mode=human: the agent's GUI writes stop at the next step boundary and wait or report HUMAN_IN_CONTROL.
"交还 Agent" sets mode=agent: before its next write the agent re-reads the document and records what the person changed
as a revision of its own. "暂停" sets mode=paused (nobody writes through the agent). The bar never touches the app.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from capkit.store import atomic_write_json, read_json  # noqa: E402

LABEL = {"agent": "Agent 操作中", "human": "人工接管中", "paused": "已暂停"}
COLOR = {"agent": "#2e7d32", "human": "#c62828", "paused": "#9e9e9e"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--title", default="OpenCode")
    a = ap.parse_args()
    sdir = Path(a.session)
    ctl = sdir / "control.json"

    win = Gtk.Window(title=f"控制 · {a.title}")
    win.set_keep_above(True)
    win.set_decorated(True)
    win.set_default_size(560, 44)
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, margin=6)
    status = Gtk.Label()
    status.set_xalign(0)
    box.pack_start(status, True, True, 0)

    def setmode(mode):
        atomic_write_json(ctl, {"mode": mode, "by": "human-bar", "ts": time.time()})
        refresh()

    for text, mode in (("我来操作", "human"), ("交还 Agent", "agent"), ("暂停", "paused")):
        b = Gtk.Button(label=text)
        b.connect("clicked", lambda _b, m=mode: setmode(m))
        box.pack_start(b, False, False, 0)
    win.add(box)

    last = {"v": None}

    def refresh():
        st = read_json(ctl, {}) or {}
        mode = st.get("mode", "agent")
        busy = read_json(sdir / "activity.json", {}) or {}
        act = busy.get("op") if busy.get("ts", 0) > time.time() - 5 else None
        text = f"<b><span foreground='{COLOR.get(mode, '#000')}'>{LABEL.get(mode, mode)}</span></b>  {a.title}"
        if act:
            text += f"  · 正在执行 {GLib.markup_escape_text(str(act))}"
        if text != last["v"]:
            status.set_markup(text)
            last["v"] = text
        return True

    refresh()
    GLib.timeout_add(500, refresh)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    win.move(0, 0)
    Gtk.main()


if __name__ == "__main__":
    main()
