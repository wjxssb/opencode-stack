#!/usr/bin/python3
"""Settings of the agent screen as a whole (2026-11-09): its resolution and its interface scale.

The user found the Agent 屏幕 view small and blurry: x11vnc drew the 4K screen at three quarters into the view, and a
window kept its default 1279x899 in a corner. Now the view is 1:1 (nothing is scaled, so nothing blurs) and the
screen's size is the user's choice: "follow" makes it the size of the Agent 屏幕 window (agent_screens.py follows the
window as the user resizes it), or a fixed WxH. How large pages and bars are drawn is the interface scale: pages are
zoomed to it (tier1-browser, Chrome's own zoom, so text is drawn sharp at that size) and the bars scale their text.

One JSON file holds both, written by whoever changes them, with who, why and when (the side panel for the user,
tier1-browser for an agent, agent_screens.py for the first default); agent_screens.py applies the resolution and
journals every change it sees (screen journal, events.jsonl), tier1-browser tells each agent what changed before its
next action.

  ~/.local/state/opencode-agent-screens/screen.json
  {"resolution": "follow" | "WxH", "scale": 150, "seq": 7, "by": "user" | "agent" | "default", "who": "...",
   "reason": "...", "ts": 1794...., "history": [{"seq", "ts", "by", "who", "what", "from", "to", "reason"}, ...]}

  screen_settings.py --apply-size WxH      resize the private screen ($DISPLAY, $XAUTHORITY) to WxH (the launcher)
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# The live agent screen's; agent_screens.py points it into its run dir when it runs another X server (a test's)
PATH = Path(os.environ.get("OPENCODE_AGENT_SCREEN_SETTINGS") or
            Path.home() / ".local/state/opencode-agent-screens/screen.json")
SCALES = (100, 110, 125, 150, 175, 200)
RESOLUTIONS = ("follow", "1920x1080", "2560x1440", "3840x2160")
MIN_SIZE = (1280, 720)
HISTORY = 40


def read(path=None):
    """The settings, with defaults for what was never set (scale None: agent_screens.py sets the first one)."""
    try:
        value = json.loads(Path(path or PATH).read_text())
    except (OSError, ValueError):
        value = {}
    value = value if isinstance(value, dict) else {}
    resolution = value.get("resolution")
    scale = value.get("scale")
    return {**value,
            "resolution": resolution if resolution == "follow" or parse_size(resolution) else "follow",
            "scale": scale if isinstance(scale, int) and scale in SCALES else None,
            "seq": value.get("seq") if isinstance(value.get("seq"), int) else 0,
            "history": value.get("history") if isinstance(value.get("history"), list) else []}


def change(path=None, *, by, who=None, reason=None, **values):
    """Set some settings, recording in the history what changed from what, by whom and why; returns the record.
    Nothing is written when nothing changes."""
    path = path or PATH
    current = read(path)
    entries = [{"what": key, "from": current.get(key), "to": value} for key, value in values.items()
               if current.get(key) != value]
    if not entries:
        return current
    now = time.time()
    seq = current["seq"] + 1
    reason = str(reason)[:300] if reason else None
    record = {**current, **values, "seq": seq, "by": by, "who": who, "reason": reason, "ts": now,
              "history": (current["history"] + [{"seq": seq, "ts": now, "by": by, "who": who, "reason": reason,
                                                 **entry} for entry in entries])[-HISTORY:]}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(path).with_name(f"{Path(path).name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False))
    os.replace(tmp, path)
    return record


def parse_size(value):
    """(width, height) of "WxH", or None."""
    m = re.fullmatch(r"(\d{3,5})x(\d{3,5})", value or "") if isinstance(value, str) else None
    return (int(m.group(1)), int(m.group(2))) if m else None


def step_scale(current, direction):
    """The next scale up (+1) or down (-1) on the ladder from current (a value off the ladder starts at its nearest)."""
    index = min(range(len(SCALES)), key=lambda i: abs(SCALES[i] - (current or 100)))
    return SCALES[max(0, min(len(SCALES) - 1, index + direction))]


def default_scale(env):
    """The scale that draws text at its usual physical size on the user's monitor (scale_for its xrandr report)."""
    try:
        return scale_for(subprocess.run(["xrandr", "--current"], env=env, capture_output=True, text=True,
                                        timeout=5).stdout)
    except (OSError, subprocess.SubprocessError):
        return 100


def scale_for(xrandr):
    """The monitor's dots per inch over 96, on the ladder (a 32-inch 4K monitor, 140 dpi: 150%), from xrandr's report
    of its first connected output; 100 when it gives no physical size (a virtual screen)."""
    m = re.search(r" connected (?:primary )?(\d+)x\d+\+\d+\+\d+ .*?(\d+)mm x \d+mm", xrandr or "")
    if not m or not int(m.group(2)):
        return 100
    dpi = int(m.group(1)) / (int(m.group(2)) / 25.4)
    return min(SCALES, key=lambda s: abs(s - dpi / 96 * 100))


def fit(size, limit):
    """A screen size for the private screen: even, at least MIN_SIZE, at most limit (its largest)."""
    width, height = size
    return (max(MIN_SIZE[0], min(limit[0], width)) // 2 * 2, max(MIN_SIZE[1], min(limit[1], height)) // 2 * 2)


def screen_limits(env):
    """The private screen's output name, current and largest size (xrandr), or None."""
    try:
        out = subprocess.run(["xrandr", "--current"], env=env, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    head = re.search(r"current (\d+) x (\d+), maximum (\d+) x (\d+)", out)
    output = re.search(r"^(\S+) connected", out, re.M)
    if not head or not output:
        return None
    modes = set(re.findall(r"^\s+(\d+x\d+)\s", out, re.M))
    return {"output": output.group(1), "current": (int(head.group(1)), int(head.group(2))),
            "maximum": (int(head.group(3)), int(head.group(4))), "modes": modes}


def set_screen_size(env, width, height):
    """Resize the private screen (Xvfb's RandR) to width x height: a mode of that size on its one output (made the
    first time), then the output and the screen to it. Windows stay where they are; returns the new size or None."""
    limits = screen_limits(env)
    if not limits:
        return None
    width, height = fit((width, height), limits["maximum"])
    if (width, height) == limits["current"]:
        return width, height
    name = f"{width}x{height}"

    def xrandr(*args):
        try:
            return subprocess.run(["xrandr", *args], env=env, capture_output=True, text=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    if name not in limits["modes"]:
        xrandr("--newmode", name, "0", str(width), "0", "0", "0", str(height), "0", "0", "0")
        xrandr("--addmode", limits["output"], name)
    if not xrandr("--output", limits["output"], "--mode", name, "--fb", name):
        return None
    return width, height


def main(argv):
    if len(argv) == 2 and argv[0] == "--apply-size" and parse_size(argv[1]):
        done = set_screen_size(dict(os.environ), *parse_size(argv[1]))
        print(f"{done[0]}x{done[1]}" if done else "unchanged")
        return 0 if done else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
