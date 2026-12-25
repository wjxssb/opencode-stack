#!/usr/bin/env python3
"""The parts of a sandbox's applications that can be operated, read from the sandbox's OWN accessibility bus.

A sandbox runs its programs on a private D-Bus session (dbus-run-session); its accessibility bus is that session's
org.a11y.Bus, which nothing of the user's desktop is on. This reads it one object at a time through atspi_bus.py
(the same bytes as desktop's: never libatspi, never Cache.GetItems), in a process of its own, so a program that
hangs on a call costs this process its timeout and nothing else.

  parts.py list <session bus address> [--max N]          -> JSON {parts: [...], apps: n, nodes: n, ms}
  parts.py at <session bus address> <x> <y>              -> JSON {path, role, name} of the object under a screen point
  parts.py find <session bus address> <dest> <path>      -> JSON {exists, role, name, states, extents} of one object

Coordinates are the sandbox screen's own pixels (Xephyr root = the private screen). A part is listed when it can be
operated or read (buttons, checks, radios, menu items, tabs, entries, combo boxes, spin buttons, sliders, links,
list and table cells, headings and labels near nothing else) and when its application says it is SHOWING and
VISIBLE with a non-empty box on the screen."""
import json, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))   # python -I leaves the script's own directory out
import atspi_bus  # noqa: E402

A = atspi_bus.Atspi
ACTIONABLE = {"push button", "toggle button", "check box", "radio button", "menu item", "check menu item", "radio menu item",
              "page tab", "combo box", "spin button", "slider", "link", "entry", "text", "password text", "list item",
              "table cell", "tree item", "menu", "button", "switch", "editbar", "search box", "heading", "label", "icon",
              "image", "tool bar"}
EDITABLE = {"entry", "text", "password text", "spin button", "search box", "editbar"}
SKIP_SUBTREE = {"scroll bar"}
SHOWING, VISIBLE, FOCUSED, SENSITIVE, CHECKED, SELECTED, EDITABLE_STATE, ENABLED, FOCUSABLE, EXPANDED, MODAL, ACTIVE = (
    int(A.StateType.SHOWING), int(A.StateType.VISIBLE), int(A.StateType.FOCUSED), int(A.StateType.SENSITIVE),
    int(A.StateType.CHECKED), int(A.StateType.SELECTED), int(A.StateType.EDITABLE), int(A.StateType.ENABLED),
    int(A.StateType.FOCUSABLE), int(A.StateType.EXPANDED), int(A.StateType.MODAL), int(A.StateType.ACTIVE))
STATE_WORDS = {FOCUSED: "focused", CHECKED: "checked", SELECTED: "selected", EXPANDED: "expanded"}
SCREEN, WINDOW = int(A.CoordType.SCREEN), int(A.CoordType.WINDOW)


def connect(session_address, timeout_ms=800):
    """The sandbox's accessibility bus, by asking its own session bus's org.a11y.Bus (never the user's)."""
    from gi.repository import Gio, GLib
    session = Gio.DBusConnection.new_for_address_sync(session_address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
                                                      Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
    where = session.call_sync("org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None,
                              GLib.VariantType("(s)"), Gio.DBusCallFlags.NONE, 3000, None).unpack()[0]
    return atspi_bus.connect(timeout_ms, where), where


def states(node):
    try:
        st = node.get_state_set()
        return {int(s) for s in range(0, 64) if st.contains(s)}
    except Exception:  # noqa: BLE001
        return set()


def box_of(node, kind=SCREEN):
    try:
        r = node.get_extents(kind)
        return [int(r.x), int(r.y), int(r.width), int(r.height)]
    except Exception:  # noqa: BLE001
        return None


def text_of(node, role):
    """The words a person reads on a part: its name, else (labels, cells, entries) its text, short; else what a control with only a
    picture on it says when the pointer rests on it: a game's play button is "Start a new game" to a person, and was "no words" here."""
    try:
        name = (node.get_name() or "").strip()
        if not name and role in TOLD_WITHOUT_WORDS:
            name = (node.get_description() or "").strip().split("\n")[0][:80]
    except Exception:  # noqa: BLE001
        name = ""
    if not name and role in ENTRIES:
        return label_of(node)
    if name or role not in ("label", "table cell", "list item", "text", "heading", "tree item"):
        return name
    try:
        if atspi_bus.TEXT in node.get_interfaces():
            n = A.Text.get_character_count(node)
            return (A.Text.get_text(node, 0, min(n, 80)) or "").strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


# An entry of a GTK 4 menu says no name of its own: it points to the label it is called by, whose words are its text.
ENTRIES = ("menu item", "check menu item", "radio menu item")


def label_of(node):
    try:
        for relation in node.get_relation_set():
            if relation.get_relation_type() == A.RelationType.LABELLED_BY:
                return " ".join(filter(None, (text_of(t, "label") for t in map(relation.get_target, range(relation.get_n_targets())))))
    except Exception:  # noqa: BLE001 - it does not say
        pass
    return ""


# A control without words is still one to operate: a program's play button with a picture on it was in no list, and a model zoomed twice and
# aimed by a cell to press it (2026-12-22).
TOLD_WITHOUT_WORDS = ("check box", "radio button", "combo box", "slider", "spin button", "push button", "toggle button", "button")
BIG = 60


def visible_children(node, count, screen):
    """The indexes of a node's children worth walking: all of them in a small container; in a big one, from the first
    child whose box reaches the screen's top down to a few past the screen's bottom."""
    if count <= BIG or not screen:
        return list(range(count))
    top, bottom = 0, screen[1]

    def y_of(j):
        try:
            b = box_of(node.get_child_at_index(j))
        except Exception:  # noqa: BLE001
            return None
        return None if not b or b[3] <= 0 else (b[1], b[1] + b[3])

    lo, hi = 0, count - 1
    while lo < hi:                       # the first child that ends below the screen's top
        mid = (lo + hi) // 2
        y = y_of(mid)
        if y is None:                    # no box: the order cannot be trusted, walk them all
            return list(range(count))
        if y[1] <= top:
            lo = mid + 1
        else:
            hi = mid
    out, past = [], 0
    for j in range(lo, count):
        out.append(j)
        y = y_of(j)
        if y is not None and y[0] >= bottom:
            past += 1
            if past >= 3:
                break
    return out


def intersect_box(first, second):
    """AT-SPI SCREEN rectangles in x/y/width/height form."""
    if not first or not second:
        return None
    x, y = max(first[0], second[0]), max(first[1], second[1])
    right = min(first[0] + first[2], second[0] + second[2])
    bottom = min(first[1] + first[3], second[1] + second[3])
    return [x, y, right - x, bottom - y] if x < right and y < bottom else None


FOCUS_KEPT = 16
# What is called by the label on it. GTK 4 lists that label as a part of its own as well, and half of what an answer listed was said twice.
LABELLED = ("push button", "toggle button", "button", "check box", "radio button", "page tab", "link", "switch", *ENTRIES)


def walk(bus, deadline, most, screen=None, graphics=None, unbounded=None, focus=None, popups=None):
    """The parts on the screen, at most `most` of them for the list. The walk goes on past that, to its deadline, for what the
    input guard needs whatever the list holds (Codex round 32): every part on the screen that has the focus (`focus`, with
    focus["complete"] whether the whole tree was walked, so that none found means none) and every text destination with no
    place (`unbounded`). `popups`: the menus on the screen, which are windows of their own ([x, y, width, height]): each part in one
    says so (`menu`), and each says what it scrolls in (`panes`), for the windows that tell no places (place_within)."""
    if focus is not None:
        focus.setdefault("items", [])
        focus["complete"] = True
    desktop = bus.get_desktop(0)
    out, nodes, apps = [], 0, 0
    try:
        n_apps = desktop.get_child_count()
    except Exception:  # noqa: BLE001
        return out, 0, 0
    for i in range(n_apps):
        try:
            app = desktop.get_child_at_index(i)
        except Exception:  # noqa: BLE001
            continue
        if app is None:
            continue
        apps += 1
        stack = [(app, 0, None, [], None, None, None, (None, (), None))]
        while stack and time.monotonic() < deadline:
            node, depth, window, chain, tab_parent, frame, document, (menu, panes, on) = stack.pop()
            full = len(out) >= most
            nodes += 1
            try:
                role = node.get_role_name()
            except Exception:  # noqa: BLE001
                continue
            st = states(node) if depth else set()
            if depth and not (SHOWING in st and VISIBLE in st) and role not in ("application",):
                continue           # not on the screen: neither it nor its children are
            if role in ("frame", "dialog", "window", "alert", "file chooser"):
                window = {"role": role, "name": text_of(node, role), "modal": MODAL in st, "active": ACTIVE in st,
                          "dest": node.dest, "path": node.path, "box": box_of(node)}
                frame = box_of(node) if graphics is not None else None
                document = None
                menu, panes = None, ()
            elif popups and depth:
                b = box_of(node)
                here = [p for p in popups if b and p[2:4] == b[2:]]
                if len(here) == 1:
                    menu, panes = {"dest": node.dest, "path": node.path, "at": here[0][:2]}, ()
            # Every node on the screen that text goes into, whatever its role (Codex round 32: an editable paragraph is no
            # listed role, so a focus moved into it was seen by nothing): a field for the guard before any input. One that is
            # editable only as a piece of an editable whole (a paragraph of a document; it takes no focus of its own) is that
            # whole's, which is the field (Codex round 33).
            takes_text = bool(depth) and (role in EDITABLE or (EDITABLE_STATE in st and FOCUSABLE in st))
            has_focus = bool(depth) and FOCUSED in st and focus is not None
            if (role in ACTIONABLE or takes_text or has_focus) and depth and (not full or takes_text or has_focus):
                b = box_of(node)
                words = text_of(node, role)
                placed = bool(b and b[2] > 0 and b[3] > 0)
                if takes_text and unbounded is not None and not placed:
                    unbounded.append(role)   # a field on the screen whose place its toolkit does not say: where a change is, is not known
                item = part_item(node, role, st, words, b, takes_text, window, chain, tab_parent)   # one, in both lists
                item.update(menu=menu, panes=panes)
                if has_focus and len(focus["items"]) < FOCUS_KEPT:
                    focus["items"].append(item)
                if not full and placed and (role in ACTIONABLE or takes_text) and (words or takes_text or role in TOLD_WITHOUT_WORDS):
                    if (role not in ("label", "heading", "icon", "image", "tool bar") or words) and not (role == "label" and words == on):
                        out.append(item)
                if role in LABELLED and words:
                    on = words
            if role in SKIP_SUBTREE:
                continue
            try:
                count = node.get_child_count()
            except Exception:  # noqa: BLE001
                continue
            if graphics is not None and screen and frame and not window["modal"]:
                if role in ("document web", "document frame"):
                    parent = document["viewport"] if document else intersect_box([0, 0, *screen], frame)
                    viewport = intersect_box(parent, box_of(node))
                    document = {"viewport": viewport, "web_focus": role == "document web" and FOCUSED in st}
                elif document and role in ("scroll pane", "viewport"):
                    document = dict(document, viewport=intersect_box(document["viewport"], box_of(node)))
                elif document and not count and role in ("canvas", "drawing area", "chart") and len(graphics) < 4:
                    surface = box_of(node)
                    visible = intersect_box(document["viewport"], surface)
                    if visible and min(visible[2:]) >= 32:
                        try:
                            pid = bus.bus.pid(window["dest"])
                        except Exception:
                            continue  # A leaf with no provable window owner is not useful here.
                        # A toolkit can synthesize a canvas name from text that is not on screen.
                        # Only its role and extents describe this surface.
                        x, y, w, h = visible
                        sx, sy, sw, sh = surface
                        clipped = [edge for edge, cut in (("left", sx < x), ("top", sy < y),
                                   ("right", sx + sw > x + w), ("bottom", sy + sh > y + h)) if cut]
                        graphics.append({"role": role, "visible": visible, "clipped": clipped,
                                         "web_focus": document["web_focus"], "frame": frame, "pid": pid})
            # tables, lists and long pages can be huge: only the children that are on the screen matter. Children come
            # in layout order, so in a big container the first one on the screen is found by halving, and the walk
            # stops once they are past its bottom edge (a few beyond, in case the order is not strictly top-down).
            label = text_of(node, role) if role in ("panel", "filler", "page tab", "list", "table", "tree table", "menu bar", "tool bar") else ""
            sub = chain + ([f"{role}:{label}"] if label else [])
            child_tab = (node.dest, node.path) if role == "page tab" else tab_parent
            if role in ("scroll pane", "viewport"):
                panes += ((node.dest, node.path),)
            for j in reversed(visible_children(node, min(count, 20000), screen)):
                try:
                    child = node.get_child_at_index(j)
                except Exception:  # noqa: BLE001
                    continue
                if child is not None:
                    stack.append((child, depth + 1, window, sub, child_tab, frame, document, (menu, panes, on)))
        if stack and focus is not None:
            focus["complete"] = False          # the deadline came first: a focus may be where the walk did not get
    return out, nodes, apps


def part_item(node, role, st, words, b, takes_text, window, chain, tab_parent):
    return {"dest": node.dest, "path": node.path, "role": role, "name": words[:80], "box": b,
            "states": sorted(STATE_WORDS[s] for s in st if s in STATE_WORDS)
            + (["disabled"] if (SENSITIVE not in st and role not in ("label", "heading", "text", "table cell")) else [])
            + (["editable"] if takes_text and EDITABLE_STATE in st else []),
            "window": window, "chain": chain[-3:], "tab_parent": tab_parent}


SCALES = (1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0)


def scale_of(frame, xwins):
    """The device scale of a window that reports logical pixels: GTK 3 under GDK_SCALE=2 (2026-12-09, the bench grid)
    gives its frame as 609x488 while its X toplevel is 1216x950, and every part in screen pixels divided by 2 (a click
    on 'Move PDF' landed on the button 200 logical pixels above it). A frame whose size is an X toplevel's is in
    device pixels (None). A scale is taken only when one dimension matches within 1 % and the other within 6 % (a
    window manager may clip the height to the screen), and only from the usual factors."""
    if not frame or frame[2] <= 0 or frame[3] <= 0 or not xwins:
        return None
    if any(abs(x[2] - frame[2]) <= 2 and abs(x[3] - frame[3]) <= 2 for x in xwins):
        return None
    for x in xwins:
        for s in SCALES:
            ew, eh = abs(x[2] / (frame[2] * s) - 1), abs(x[3] / (frame[3] * s) - 1)
            if min(ew, eh) <= 0.01 and max(ew, eh) <= 0.06:
                return s
    return None


def place_scaled(parts, xwins=None):
    """Parts of a window that reports logical pixels, moved to the screen's pixels (x, y, width and height times the
    scale: such toolkits give screen positions divided by it). Each moved part says scale; the window's box too."""
    by = {}
    for p in parts:
        w = p.get("window") or {}
        if w.get("dest") is None and w.get("path") is None:
            continue
        by.setdefault((w.get("dest"), w.get("path")), []).append(p)
    for group in by.values():
        win = group[0].get("window") or {}
        s = scale_of(win.get("box"), xwins)
        if not s:
            continue
        sb = lambda b: [round(b[0] * s), round(b[1] * s), round(b[2] * s), round(b[3] * s)]
        seen = set()
        for p in group:
            p["box"] = sb(p["box"])
            p["scale"] = s
            w = p.get("window")
            if w is not None and id(w) not in seen and w.get("box"):
                seen.add(id(w))
                w["box"] = sb(w["box"]); w["scale"] = s
    return parts


def mark_unlocated(parts, xwins=None):
    """Parts whose window does not tell where they are. Some toolkits (GTK 4 over AT-SPI, seen 2026-12-09 with
    gnome-calculator: every control, panel and the frame itself at [0, 0, w, h] while the X window sat at +420+165) give
    each object's size but not its place; a box from such a window would send the pointer to the screen's corner.

    Decisive, with the X toplevels (xwins, [x, y, w, h] in screen pixels): the window's own AT-SPI box has the size of
    an X toplevel but not its place, and no toplevel of that size is where the frame says it is. Without X geometry,
    or with no toplevel of that size: at least 3 parts, and at least half, start at the frame's own reported origin.
    Parts outside any window are never judged together. Those parts keep words and size, with located: false."""
    by = {}
    for p in parts:
        w = p.get("window") or {}
        if w.get("dest") is None and w.get("path") is None:
            continue
        by.setdefault((w.get("dest"), w.get("path")), []).append(p)
    for group in by.values():
        frame = (group[0].get("window") or {}).get("box")
        if not frame or frame[2] <= 0 or frame[3] <= 0:
            continue
        same_size = [x for x in (xwins or []) if abs(x[2] - frame[2]) <= 2 and abs(x[3] - frame[3]) <= 2]
        if same_size:
            unlocated = not any(abs(x[0] - frame[0]) <= 2 and abs(x[1] - frame[1]) <= 2 for x in same_size)
            # (one that fills the screen is where such a window says it is; its parts are not all in its corner)
            unlocated = unlocated or len(group) >= 3 and frame[:2] == [0, 0] and all(p["box"][:2] == [0, 0] for p in group)
        else:
            at_origin = sum(1 for p in group if (p["box"][0], p["box"][1]) == (frame[0], frame[1]))
            unlocated = len(group) >= 3 and at_origin >= 3 and at_origin * 2 >= len(group)
        if unlocated:
            for p in group:
                p["located"] = False
    return parts


def place_within(node_of, parts, xwins, deadline):
    """The parts of a window that does not tell where it is on the screen, put there: GTK 4 says of each where it is in its window, and X
    where the window is (2026-12-24: in a clock, a calculator, a text editor no control could be pressed by its name, and every
    day of an alarm took a call of its own). A menu is a window of its own, whose parts are told as if it began where the button is
    that opened it. What has scrolled out of its list, or of the window, is not on the screen: it is said to be `beyond`."""
    by = {}
    for p in parts:
        if p.get("located") is False:
            by.setdefault((p["window"]["dest"], p["window"]["path"]), []).append(p)
    for window, group in by.items():
        frame, name = group[0]["window"]["box"], group[0]["window"].get("name")
        at = [x for x in xwins or [] if abs(x[2] - frame[2]) <= 2 and abs(x[3] - frame[3]) <= 2]
        if len(at) > 1:
            at = [x for x in at if len(x) > 4 and name and x[4] == name]
        if len(at) != 1:
            continue
        told = {}

        def own(key):
            if key not in told:
                told[key] = box_of(node_of(*key), WINDOW) if time.monotonic() < deadline else None
            return told[key]
        rows = [(p, own((p["dest"], p["path"]))) for p in group]
        if not any(b and b[:2] != [0, 0] for _, b in rows):
            continue                          # it does not tell that either
        inset = inset_of(node_of(*window))
        for p, b in rows:
            if b is None:
                continue
            view, x, y = [0, 0, *frame[2:]], at[0][0] + inset, at[0][1] + inset
            if p.get("menu"):
                menu = own((p["menu"]["dest"], p["menu"]["path"]))
                if menu is None:
                    continue
                view, x, y = menu, p["menu"]["at"][0] - menu[0], p["menu"]["at"][1] - menu[1]
            whole = b
            for pane in p.get("panes") or ():
                view = view and intersect_box(view, own(pane) or view)
            b = view and intersect_box(b, view)
            if b is None or b[2] * 2 < min(whole[2], view[2]) or b[3] * 2 < min(whole[3], view[3]):
                p["beyond"] = True
                b = whole
            p["box"] = [b[0] + x, b[1] + y, b[2], b[3]]
            del p["located"]
    return parts


def inset_of(frame):
    """GTK 4 leaves the border it draws around a window (its shadow) out of the places in it: all it has begins at 0, 0 and is
    smaller than the window by the same on every side."""
    try:
        whole, inner = box_of(frame, WINDOW), box_of(frame.get_child_at_index(0), WINDOW)
        wide, high = whole[2] - inner[2], whole[3] - inner[3]
        return wide // 2 if inner[:2] == [0, 0] and wide == high and 0 < wide <= 120 else 0
    except Exception:  # noqa: BLE001 - it has nothing in it, or is gone
        return 0


def main():
    cmd, address = sys.argv[1], sys.argv[2]
    t = time.monotonic()
    try:
        bus, _ = connect(address)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"error": "NO_ACCESSIBILITY", "detail": str(e)[:300]})); return
    if cmd == "list":
        most = int(sys.argv[sys.argv.index("--max") + 1]) if "--max" in sys.argv else 400
        budget = float(sys.argv[sys.argv.index("--budget") + 1]) if "--budget" in sys.argv else 6.0
        screen = tuple(int(v) for v in sys.argv[sys.argv.index("--screen") + 1].split("x")) if "--screen" in sys.argv else None
        end = time.monotonic() + budget
        graphics = [] if "--graphics" in sys.argv else None
        unbounded, focus = [], {}
        xwins, popups = (json.loads(sys.argv[sys.argv.index(k) + 1]) if k in sys.argv else None for k in ("--windows", "--popups"))
        parts, nodes, apps = walk(bus, end, most, screen, graphics, unbounded, focus, popups)
        listed = {id(p) for p in parts}
        every = parts + [p for p in focus["items"] if id(p) not in listed and p.get("box")]   # each placed once
        place_scaled(every, xwins)
        mark_unlocated(every, xwins)
        place_within(lambda dest, path: atspi_bus.Node(bus.bus, dest, path), every, xwins, end)
        parts = [p for p in parts if not p.pop("beyond", False)]
        for p in every:
            p.pop("menu", None); p.pop("panes", None)
        print(json.dumps({"parts": parts, **({"graphics": graphics} if graphics else {}), "unbounded": len(unbounded),
                          "focused": focus["items"], "focus_complete": bool(focus["complete"]) and len(focus["items"]) < FOCUS_KEPT, "apps": apps, "nodes": nodes, "ms": round((time.monotonic() - t) * 1000),
                          "partial": time.monotonic() >= end or len(parts) >= most}, ensure_ascii=False))
    elif cmd == "find":
        node = atspi_bus.Node(bus.bus, sys.argv[3], sys.argv[4])
        try:
            role = node.get_role_name(); st = states(node)
            print(json.dumps({"exists": True, "role": role, "name": text_of(node, role), "box": box_of(node),
                              "showing": SHOWING in st and VISIBLE in st, "sensitive": SENSITIVE in st,
                              "states": sorted(STATE_WORDS[s] for s in st if s in STATE_WORDS)}, ensure_ascii=False))
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"exists": False, "detail": str(e)[:200]}))
    elif cmd == "at":
        x, y = int(sys.argv[3]), int(sys.argv[4])
        desktop = bus.get_desktop(0); hits = []
        for i in range(desktop.get_child_count()):
            app = desktop.get_child_at_index(i)
            try:
                for k in range(app.get_child_count()):
                    win = app.get_child_at_index(k)
                    node = win
                    for _ in range(40):
                        if atspi_bus.COMPONENT not in node.get_interfaces():
                            break
                        under = node.get_accessible_at_point(x, y, SCREEN)
                        if under is None or under == node:
                            break
                        node = under
                    if node is not win:
                        hits.append({"dest": node.dest, "path": node.path, "role": node.get_role_name(), "name": text_of(node, node.get_role_name())})
            except Exception:  # noqa: BLE001
                continue
        print(json.dumps({"hits": hits}, ensure_ascii=False))


if __name__ == "__main__":
    main()
