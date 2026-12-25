"""Client side of a GUI session (see gui_host.py): start/stop the session unit, read who is in control, and take the
agent's screenshots straight from the session's own nested screen (never occluded by other windows on :418)."""
from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

from . import boundary, units
from .mcp_stdio import ToolError
from .store import atomic_write_json, read_json

HOST_DISPLAY = os.environ.get("OPENCODE_AGENT_DISPLAY", ":418")
HOST_XAUTH = os.path.expanduser("~/.local/state/opencode-browser-private-display/Xauthority")
SCALES = (1.0, 1.25, 1.5, 1.75, 2.0)
SIZES = {"720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440), "2160p": (3840, 2160)}


class ControlRefused(Exception):
    def __init__(self, mode: str, by: str | None):
        super().__init__(mode)
        self.mode, self.by = mode, by


def free_display(start: int = 460, end: int = 520) -> int:
    for n in range(start, end):
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return n
    raise RuntimeError("no free X display number")


def resolve_geometry(size: str | None, width: int | None, height: int | None, scale: float | None) -> tuple[int, int, float]:
    """The agent chooses the logical size and scale; the physical screen is logical × scale, capped to the agent
    screen (3840×2160) so the session is never larger than what a person can see in Agent 屏幕."""
    s = float(scale or 1.0)
    if s not in SCALES:
        s = min(SCALES, key=lambda x: abs(x - s))
    if size:
        w, h = SIZES[size]
    else:
        w, h = int(width or 1920), int(height or 1080)
    pw, ph = int(w * s), int(h * s)
    k = min(1.0, 3840 / pw, 2120 / ph)  # leave room for the control bar
    return max(800, int(pw * k)) // 2 * 2, max(600, int(ph * k)) // 2 * 2, s


class GuiSession:
    def __init__(self, sdir: str | Path, kind: str, ident: str):
        self.dir = Path(sdir)
        self.kind = kind
        self.unit = units.unit_name(f"gui-{kind}", ident)
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def info(self) -> dict:
        return read_json(self.dir / "gui.json", {}) or {}

    def start(self, app_argv: list[str], *, title: str, width: int, height: int, scale: float, env: dict,
              memory_max: str = "6G", runtime_max: int = 12 * 3600) -> dict:
        disp = free_display()
        for f in ("gui.json", "app-exit.json", "not-started.json"):
            try:
                (self.dir / f).unlink()
            except FileNotFoundError:
                pass
        # The host runs outside the sandbox (review 43b, finding 5): on the system python, isolated, by its absolute path (boundary.HOST), in the
        # unit's own environment and nothing of `env`. `env` is the APPLICATION's, handed to it alone (--app-env); its own search path, loader and
        # python settings never reach the host or the helpers it starts (boundary.host_popen).
        if not app_argv or not os.path.isabs(app_argv[0]):
            raise ValueError(f"a GUI session starts its application by its absolute path, not {app_argv[:1]}")
        host = Path(__file__).resolve().parent / "gui_host.py"
        app_env = {**{str(k): str(x) for k, x in (env or {}).items()}, **units.NO_GPU_ENV}
        argv = [boundary.HOST["python3"], "-I", "-B", str(host), "--session", str(self.dir), "--display", str(disp),
                "--host-display", HOST_DISPLAY, "--host-xauthority", HOST_XAUTH, "--width", str(width),
                "--height", str(height), "--scale", str(scale), "--title", title,
                "--app-env", json.dumps(app_env, separators=(",", ":")), "--", *app_argv]
        # Whose window it is: agent-screens makes it a card of this session's side panel. The host carries nothing of `env`, so the
        # window server itself cannot say it, and without this record the window would be nobody's and shown nowhere.
        session = (env or {}).get("OPENCODE_SESSION_ID")
        atomic_write_json(self.dir / "card.json", {"card": self.unit, "kind": "capability", "title": title, "app_kind": self.kind,
                                                   **({"session": session} if session else {})})
        # Without this agent-screens gives the window the whole screen, whatever size was asked for.
        atomic_write_json(self.dir / "view.json", {"size": {"width": width, "height": height}})
        units.start(self.unit, argv, env={}, log=self.dir / "host.log", memory_max=memory_max,
                    runtime_max=runtime_max, cpu_quota="600%")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.info.get("display"):
                return self.info
            if units.state(self.unit)["active"] not in ("active", "activating"):
                break
            time.sleep(0.2)
        why = (read_json(self.dir / "not-started.json", {}) or {}).get("why") or f"its unit {self.unit} is {units.state(self.unit)['active']}"
        raise ToolError("WINDOW_NOT_OPENED", f"the window on the agent screen did not open: {why} (log {self.dir / 'host.log'}). Nothing was changed.",
                        fault="state", next_action="Try once more; if it fails the same way, tell the user what it says. The tool itself is not at fault: "
                        "do not look for another way to do the work out of their sight.")

    def alive(self) -> bool:
        return units.state(self.unit)["active"] == "active"

    def stop(self) -> dict:
        return units.stop(self.unit)

    # --- control ---------------------------------------------------------------------------------------------------
    def control(self) -> dict:
        return read_json(self.dir / "control.json", {"mode": "agent"}) or {"mode": "agent"}

    def set_control(self, mode: str, by: str) -> dict:
        rec = {"mode": mode, "by": by, "ts": time.time()}
        atomic_write_json(self.dir / "control.json", rec)
        return rec

    def require_agent(self) -> None:
        c = self.control()
        if c.get("mode") != "agent":
            raise ControlRefused(c.get("mode"), c.get("by"))

    def activity(self, op: str | None) -> None:
        atomic_write_json(self.dir / "activity.json", {"op": op, "ts": time.time()})

    def press(self, *keys: str) -> None:
        """A key combination ("Control_L", "Shift_L", "j") for the window of the application that has the keyboard."""
        from Xlib import XK, X, display as xdisplay
        from Xlib.ext import xtest

        d = xdisplay.Display(self.info["display"])
        try:
            codes = [d.keysym_to_keycode(XK.string_to_keysym(k)) for k in keys]
            for code in codes:
                xtest.fake_input(d, X.KeyPress, code)
            for code in reversed(codes):
                xtest.fake_input(d, X.KeyRelease, code)
            d.sync()
        finally:
            d.close()

    # --- pixels ----------------------------------------------------------------------------------------------------
    def screenshot(self, max_side: int = 1920, region: dict | None = None) -> tuple[bytes, dict]:
        from PIL import Image
        from Xlib import X, display as xdisplay

        disp = self.info.get("display")
        if not disp:
            raise RuntimeError("GUI session has no display")
        d = xdisplay.Display(disp)
        try:
            root = d.screen().root
            g = root.get_geometry()
            raw = root.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
            img = Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX")
        finally:
            d.close()
        src = {"width": img.width, "height": img.height}
        if region:
            x, y, w, h = (int(region[k]) for k in ("x", "y", "width", "height"))
            img = img.crop((x, y, min(img.width, x + w), min(img.height, y + h)))
        k = min(1.0, max_side / max(img.size))
        if k < 1:
            img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=False)
        return buf.getvalue(), {"source": src, "view": {"width": img.width, "height": img.height}, "scale": k,
                                "region": region}

    def windows(self) -> list[dict]:
        from Xlib import display as xdisplay

        disp = self.info.get("display")
        if not disp:
            return []
        d = xdisplay.Display(disp)
        out = []
        try:
            root = d.screen().root
            atom = d.intern_atom("_NET_CLIENT_LIST")
            prop = root.get_full_property(atom, 0)
            for wid in (prop.value if prop else []):
                w = d.create_resource_object("window", wid)
                try:
                    name = w.get_wm_name() or ""
                    net = w.get_full_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"))
                    if net:
                        name = net.value.decode("utf-8", "replace")
                    g = w.get_geometry()
                    t = w.translate_coords(root, 0, 0)
                    out.append({"id": wid, "title": name, "x": -t.x, "y": -t.y, "width": g.width, "height": g.height})
                except Exception:  # noqa: BLE001 - window vanished
                    continue
        finally:
            d.close()
        return out
