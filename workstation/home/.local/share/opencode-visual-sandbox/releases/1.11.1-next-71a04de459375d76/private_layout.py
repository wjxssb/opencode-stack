"""Native private X heads and the boundary between a managed root and a nested X server."""
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import time

FIELDS = ("x", "y", "width", "height")
X_SOCKET = re.compile(r"@?/tmp/\.X11-unix/X(\d+)")


def order(head):
    return head["y"], head["x"]


def normalize(server, args):
    if "heads" not in args:
        return args
    if (server.HOST_DISPLAY or not args.get("gui") or args.get("profile", "isolated") != "isolated"
            or args.get("screen", "private") != "private" or args.get("bus", "private") != "private"):
        raise server.ToolError("DISPLAY_LAYOUT_UNAVAILABLE",
                               "Multiple heads require a private headless GUI. A layout cannot change the user presentation or takeover settings.")

    def invalid():
        return server.ToolError("INVALID_ARGUMENT",
                                "Use two to four non-overlapping heads tiling a rectangle starting at (0,0), up to 3800 by 2400 pixels. Any width and height must match.")

    heads = args["heads"]
    if not isinstance(heads, list) or not 2 <= len(heads) <= 4:
        raise invalid()
    rectangles = []
    for head in heads:
        if not isinstance(head, dict) or set(head) != set(FIELDS) or any(type(head[k]) is not int for k in FIELDS):
            raise invalid()
        x, y, width, height = (head[k] for k in FIELDS)
        if min(x, y) < 0 or width < 320 or height < 200:
            raise invalid()
        if any(x < right and left < x + width and y < bottom and top < y + height
               for left, top, right, bottom in rectangles):
            raise invalid()
        rectangles.append((x, y, x + width, y + height))
    width = max(right for _, _, right, _ in rectangles)
    height = max(bottom for _, _, _, bottom in rectangles)
    area = sum((right - left) * (bottom - top) for left, top, right, bottom in rectangles)
    if (width > 3800 or height > 2400 or args.get("width", width) != width
            or args.get("height", height) != height or area != width * height):
        raise invalid()
    return dict(args, screen="private", width=width, height=height, heads=sorted(heads, key=order))


def backing(server, box):
    """A second managed X process hosts head windows. Applications and input connect to the inner root."""
    if not all(shutil.which(exe) for exe in ("Xvfb", "Xephyr", "xauth")):
        raise server.ToolError("DISPLAY_LAYOUT_UNAVAILABLE", "The private multiple-head provider is unavailable.")
    number, box.backing_display_lease = server.lease_display(box.display + 1)
    auth = Path(box.root, "backing.auth")
    auth.touch(mode=0o600, exist_ok=False)
    env = dict(server.base_env(), DISPLAY=f":{number}", XAUTHORITY=str(auth))
    subprocess.run(["xauth", "-q", "-f", str(auth)], input=f"add :{number} . {secrets.token_hex(16)}\n",
                   env=env, text=True, check=True, timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    argv = ["Xvfb", f":{number}", "-screen", "0", f"{box.width}x{box.height}x24", "-nolisten", "tcp", "-auth", str(auth)]
    with Path(box.root, "backing.log").open("wb") as log:
        process = box.spawn("backing", argv, env, log=log, memory_max="1G")
    box.procs.append(process)
    deadline = time.monotonic() + 10
    while process.poll() is None and time.monotonic() < deadline:
        if server.display_started(process, number):
            return env
        time.sleep(0.05)
    raise server.ToolError("DISPLAY_LAYOUT_UNAVAILABLE", "The backing server for the requested private heads did not start.")


def command(number, heads):
    cmd = ["Xephyr", f":{number}", "-nolisten", "tcp", "-no-host-grab", "+xinerama"]
    for head in heads:
        x, y, width, height = (head[k] for k in FIELDS)
        cmd += ["-origin", f"{x},{y}", "-screen", f"{width}x{height}+{x}+{y}"]
    return cmd


def geometry(d):
    from Xlib.ext import xinerama
    if d.screen_count() != 1:
        raise ValueError("the private heads have independent root coordinate systems")
    bounds = d.screen().root.get_geometry()
    heads = [{key: int(getattr(head, key)) for key in FIELDS} for head in xinerama.query_screens(d).screens]
    return {"provider": "private_xinerama", "root_size": [bounds.width, bounds.height], "heads": sorted(heads, key=order)}


def verify(box, error):
    from Xlib import display
    try:
        d = display.Display(f":{box.display}")
        try:
            layout = geometry(d)
        finally:
            d.close()
        if layout["heads"] == box.head_layout and layout["root_size"] == [box.width, box.height]:
            return layout
    except Exception:
        pass
    failure = error("DISPLAY_LAYOUT_UNAVAILABLE", "The live private heads and root no longer match this sandbox's layout.")
    failure.receipt = {"phase": "PRE_INPUT", "input_dispatched": False}
    raise failure


def nested_listener_inodes(number):
    """An open listening X socket binds a transport to the kernel inode held by its process."""
    found = set()
    with open("/proc/net/unix", encoding="ascii", errors="replace") as sockets:
        for line in sockets:
            row = line.split()
            if len(row) == 8 and row[3:6] == ["00010000", "0001", "01"]:
                match = X_SOCKET.fullmatch(row[7])
                if match and int(match[1]) != number:
                    found.add("socket:[" + row[6] + "]")
    return found


def nested_surface(display_number, x, y):
    """Recognize a local display server's window by native ownership, independent of client-supplied labels."""
    from Xlib import display, error
    from Xlib.ext import res
    try:
        sockets = nested_listener_inodes(display_number)
        if not sockets:
            return False
        d = display.Display(f":{display_number}")
        try:
            root = d.screen().root
            window = root
            path = []
            for _ in range(32):
                child = window.translate_coords(root, x, y).child
                if not getattr(child, "id", None) or child == window:
                    break
                window = child
                path.append({"client": child.id, "mask": res.LocalClientPIDMask})
            if not path:
                return False
            ids = d.res_query_client_ids(path).ids
            pids = {int(item.value[0]) for item in ids if len(item.value) == 1}
        finally:
            d.close()
        for pid in pids:
            try:
                for fd in Path("/proc", str(pid), "fd").iterdir():
                    try:
                        if os.readlink(fd) in sockets:
                            return True
                    except FileNotFoundError:
                        continue
            except OSError:
                continue
    except (OSError, ValueError, AttributeError, error.XError, error.DisplayError):
        pass
    return False


def window_at(display_number, x, y):
    """(True, []) when the X server reports a mapped top-level window containing root point (x, y): a window manager
    frame, a client or an override-redirect popup. (False, frames) when the point is the bare root background, with
    the viewable InputOutput top-level rectangles [x, y, width, height] (border included) in stacking order. The answer
    is the server's own XTranslateCoordinates child, not a client list or a guess; any failure reads as a hit, so the
    caller keeps its ordinary behaviour."""
    from Xlib import X, display, error
    try:
        d = display.Display(f":{display_number}")
        try:
            root = d.screen().root
            if getattr(root.translate_coords(root, x, y).child, "id", None):
                return True, []
            frames = []
            for window in root.query_tree().children:
                try:
                    attr = window.get_attributes()
                    if attr.map_state != X.IsViewable or attr.win_class != X.InputOutput:
                        continue
                    g = window.get_geometry()
                    at = root.translate_coords(window, 0, 0)
                except error.XError:
                    continue  # unmapped or destroyed while the tree was read
                b = g.border_width
                frames.append([at.x - b, at.y - b, g.width + 2 * b, g.height + 2 * b])
            return False, frames
        finally:
            d.close()
    except Exception:  # noqa: BLE001 - unknown is not evidence of bare background
        return True, []


def require_direct(box, x, y, error):
    if (getattr(box, "gui", False) and type(getattr(box, "display", None)) is int
            and nested_surface(box.display, x, y)):
        failure = error("NESTED_COORDINATES_UNVERIFIED",
                        "The target window presents a different local X display. Its input mapping cannot be "
                        "verified by this sandbox. Open the application on a managed private root or take over.")
        failure.receipt = {"phase": "PRE_INPUT", "input_dispatched": False}
        raise failure
