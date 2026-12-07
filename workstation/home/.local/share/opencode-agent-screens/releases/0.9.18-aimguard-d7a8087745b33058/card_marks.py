"""The states of our own viewer cards (「Blender 后台」, a device, 「整个桌面」) as symbols, not sentences (side-panel audit
2026-12-04 B2; the user: 「第二批视觉改造直接做，注意交互体验和感官体验要流畅」). One row says one thing:

  idle     a quiet symbol (glyphs.check, grey) and how long ago the last thing ended: 「上次 · 3 分钟前」; nothing yet:
           the symbol alone
  working  a thin bar (its fraction where the work says n/m, a faint track otherwise), the step, the time it has run
  failed   an amber mark (glyphs.decline) and what failed
  yours    glyphs.hand in blue: the user operates it
  no picture yet: a calm symbol in the middle of the picture's place (placeholder())

The symbols are agent-screens' own (glyphs.py: 24-unit square, round caps, one colour), the ones the Agent 屏幕 window and
Blender's panel use. Drawn with PIL on the host's canvas; a symbol is made once per name, size and colour."""
import functools
import re

import glyphs

BACKDROP = (0x14, 0x18, 0x21)
ROW_BG = (0x1E, 0x24, 0x30)
TEXT = (0xEE, 0xF1, 0xF5)
DIM = (0x9A, 0xA4, 0xB2)
QUIET = (0x5C, 0x66, 0x75)          # a symbol that only says "nothing is happening"
TRACK = (0x2C, 0x34, 0x42)
RED = (0xD6, 0x3E, 0x3E)
GREEN = (0x3F, 0xB9, 0x6B)
LIVE = (0x4A, 0xDE, 0x80)           # the agent at work (frost tones: live #4ade80)
AMBER = (0xF5, 0x9E, 0x0B)          # #f59e0b
BLUE = (0x60, 0xA5, 0xFA)           # the user (#60a5fa)


def row_height(width):
    """A calm row, its text as large as the panel's own (a terminal cell at 14 pt is about 23 px high), whatever the window's size."""
    return max(34, min(48, round(width / 20)))


def clock(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds < 3600 else f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def ago(seconds):
    seconds = max(0, int(seconds))
    return "刚才" if seconds < 60 else f"{seconds // 60} 分钟前" if seconds < 3600 else f"{seconds // 3600} 小时前" if seconds < 86400 \
        else f"{seconds // 86400} 天前"


FRACTION = re.compile(r"第?\s*(\d+)\s*/\s*(\d+)\s*次?")


def fraction(words):
    """(done, words without the bare "n/m") of a progress text such as 「第 3/8 次采样」; (None, words) without one."""
    if not isinstance(words, str) or not words:
        return None, None
    m = FRACTION.search(words)
    if not m or int(m.group(2)) <= 0:
        return None, words
    rest = re.sub(r"\s+", " ", words[:m.start()] + words[m.end():]).strip()
    return min(1.0, int(m.group(1)) / int(m.group(2))), rest or None


@functools.lru_cache(maxsize=64)
def _symbol(name, size, colour):
    return glyphs.image(name, size, "#%02x%02x%02x" % colour, stroke=2.2)


def symbol(canvas, name, size, colour, at):
    """The symbol `name`, `size` pixels square, its top-left corner at `at`."""
    picture = _symbol(name, max(8, int(size)), tuple(colour))
    canvas.paste(picture, (int(at[0]), int(at[1])), picture)


def placeholder(canvas, box, name="screen"):
    """No picture yet: one calm symbol in the middle of the picture's place (x0, y0, x1, y1)."""
    x0, y0, x1, y1 = box
    side = max(16, min(96, (x1 - x0) // 6, (y1 - y0) // 3))
    symbol(canvas, name, side, QUIET, ((x0 + x1 - side) // 2, (y0 + y1 - side) // 2))


def thin_bar(draw, x0, x1, y, done, colour=LIVE, height=3):
    """A thin bar from x0 to x1 at y: its track, and `done` of it (0..1) in colour; None: the track alone."""
    draw.rounded_rectangle((x0, y, x1, y + height - 1), radius=height // 2, fill=TRACK)
    if done is not None and done > 0:
        draw.rounded_rectangle((x0, y, x0 + max(height, round((x1 - x0) * done)), y + height - 1), radius=height // 2, fill=colour)


def fitted(draw, text, font, most):
    if not text or draw.textlength(text, font=font) <= most:
        return text or ""
    while text and draw.textlength(text + "…", font=font) > most:
        text = text[:-1]
    return text + "…"


# Each state's mark: done green, failed amber, nothing happening quiet, the user's (holding, or having stopped the agent) their
# blue hand, called off a pause in grey, an outcome nobody named the quiet mark too (not a check that claims it was done).
MARKS = {"done": ("check", GREEN), "failed": ("decline", AMBER), "idle": ("check", QUIET), "yours": ("hand", BLUE),
         "stopped": ("hand", BLUE), "cancelled": ("pause", DIM), "unknown": ("check", QUIET)}


def row(canvas, draw, fonts, box, state, words="", right="", done=None, bold=False):
    """One row (x0, y0, x1, y1) of a viewer card: its state's mark at the left, the words, `right` (a time) at the right.
    state: "working" (thin bar under the words: `done` of it), one of MARKS, "none"."""
    x0, y0, x1, y1 = box
    h = y1 - y0
    pad = max(8, round(h * 0.4))
    side = max(12, round(h * 0.55))
    cy = (y0 + y1) // 2
    font = fonts.get(max(16, round(h * 0.5)), bold=bold)
    small = fonts.get(max(14, round(h * 0.44)))
    x = x0 + pad
    if state == "working":
        draw.ellipse((x + side // 2 - 4, cy - 4, x + side // 2 + 4, cy + 4), fill=LIVE)
    elif state in MARKS:
        name, colour = MARKS[state]
        symbol(canvas, name, side, colour, (x, cy - side // 2))
    tx = x + side + pad // 2 + 2
    room = draw.textlength(right, font=small) + pad if right else 0
    if right:
        draw.text((x1 - pad, cy), right, fill=DIM, font=small, anchor="rm")
    if words:
        draw.text((tx, cy), fitted(draw, words, font, x1 - pad - room - tx), fill=TEXT if state == "working" else DIM, font=font, anchor="lm")
    if state == "working":
        thin_bar(draw, tx, x1 - pad, y1 - max(4, h // 7), done)


def put(dst, window, canvas, put_bytes=192 << 10):
    """The canvas into the window in one step: drawn into a pixmap off the screen first, then copied at once. Whoever reads
    the window between two of its pieces (the feed's capture) sees the old picture or the new one, never half of each,
    and a window that just got larger is filled in the same step (no band of bare ground while it is drawn)."""
    from Xlib import X
    w, h = canvas.size
    depth = dst.screen().root_depth
    data = canvas.tobytes("raw", "BGRX")
    pixmap = window.create_pixmap(w, h, depth)
    gc = pixmap.create_gc()
    try:
        rows = max(1, put_bytes // (w * 4))
        for top in range(0, h, rows):
            n = min(rows, h - top)
            pixmap.put_image(gc, 0, top, w, n, X.ZPixmap, depth, 0, data[top * w * 4:(top + n) * w * 4])
        window.copy_area(gc, pixmap, 0, 0, w, h, 0, 0)
    finally:
        gc.free()
        pixmap.free()
    # A round trip, not a flush: when this returns the X server has run every request above, so a host that now says it drew this
    # size (host.json "drawn") is never ahead of what another connection (the feed's capture) can read (reviewer of PR 88, N7).
    dst.sync()
