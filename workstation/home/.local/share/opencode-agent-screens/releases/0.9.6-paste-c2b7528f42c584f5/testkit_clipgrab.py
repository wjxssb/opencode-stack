#!/usr/bin/env python3
"""A program for the tests that takes the clipboard whenever somebody else took it (as clipboard managers do), on $DISPLAY:

  testkit_clipgrab.py other TEXT LOG     it offers TEXT instead (the clipboard is changed under a paste)
  testkit_clipgrab.py same LOG           it reads what was offered and offers the same (a manager that keeps the clipboard)

One line of JSON per take in LOG ({"what": "took", "text"}); {"what": "ready"} once it watches."""
import json
import select
import sys
import time


def main():
    from Xlib import X, display, protocol
    from Xlib.ext import xfixes
    mode = sys.argv[1]
    text = sys.argv[2].encode() if mode == "other" else b""
    log = open(sys.argv[3 if mode == "other" else 2], "a", buffering=1)
    d = display.Display()
    d.xfixes_query_version()
    clipboard, targets, utf8 = d.intern_atom("CLIPBOARD"), d.intern_atom("TARGETS"), d.intern_atom("UTF8_STRING")
    into = d.intern_atom("_GRAB_INTO")
    w = d.screen().root.create_window(-5, -5, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent, event_mask=X.PropertyChangeMask)
    d.xfixes_select_selection_input(w, clipboard, xfixes.XFixesSetSelectionOwnerNotifyMask)
    d.flush()
    log.write(json.dumps({"what": "ready"}) + "\n")
    while True:
        if not d.pending_events():
            select.select([d.fileno()], [], [], 0.5)
            continue
        e = d.next_event()
        if type(e).__name__ == "SetSelectionOwnerNotify":   # (python-xlib registers a copy of the class)
            owner = getattr(e.owner, "id", e.owner) if e.owner else 0
            if owner in (0, w.id):
                continue
            if mode == "same":                  # what it offers, read first
                w.convert_selection(clipboard, utf8, into, X.CurrentTime)
                d.flush()
                deadline = time.time() + 2
                while time.time() < deadline:
                    n = d.next_event()
                    if n.type == X.SelectionNotify:
                        got = w.get_full_property(into, X.AnyPropertyType) if n.property else None
                        text = bytes(got.value) if got is not None else b""
                        break
            w.set_selection_owner(clipboard, X.CurrentTime)
            d.flush()
            log.write(json.dumps({"what": "took", "text": text.decode("utf-8", "replace")}, ensure_ascii=False) + "\n")
        elif e.type == X.SelectionRequest:
            prop = e.property or e.target
            if e.target == targets:
                e.requestor.change_property(prop, 4, 32, [targets, utf8])
            elif e.target == utf8:
                e.requestor.change_property(prop, utf8, 8, text)
            else:
                prop = X.NONE
            d.send_event(e.requestor, protocol.event.SelectionNotify(time=e.time, requestor=e.requestor, selection=e.selection,
                                                                    target=e.target, property=prop), event_mask=0)
            d.flush()


if __name__ == "__main__":
    main()
