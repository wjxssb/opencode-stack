"""What a pointer target is known to be, and on what evidence: confirmed facts apart from inferences.

An input names its target by a picture (x/y, a grid cell, a detail-sheet spot) and says what it means in `intent`. What
the control at that point does is known only when the application says so: an accessible name, a text label drawn
inside the control, a tooltip, or a measured colour for a solid swatch. Otherwise it is inferred from how it looks.
2026-12-08 round 5: a canvas tool icon (a diamond with a drip, the fill tool) was taken for the eraser from its picture,
the click landed exactly where it was aimed, and the task was reported done. The failure was in what the agent believed
about the target, not in where the input went; nothing told it that belief had no evidence.

No application, icon or layout is known here. Every reading is from the private screen's own pixels and X windows."""
import colorsys
import concurrent.futures
import io
import os
import re
import shutil
import subprocess

# Canonical hues (degrees) of colour words; achromatic words are judged by lightness.
HUES = {"red": 0, "orange": 30, "yellow": 58, "green": 120, "cyan": 185, "teal": 180, "blue": 225, "navy": 230,
        "purple": 275, "violet": 275, "magenta": 305, "pink": 320}
ACHROMATIC = {"black", "white", "grey", "gray"}
HUE_TOLERANCE = 40
LABEL_CONFIDENCE = 70
MODES = ("7",)
SHORT = re.compile(r"^(?:[0-9]{1,3}|[+\-*/=.%×÷−]|[A-Z]{2,3})$")
SYMBOLS = str.maketrans({"×": "*", "÷": "/", "−": "-", "x": "*"})


def colour_name(rgb):
    """The colour family of a measured RGB, from hue, saturation and lightness."""
    r, g, b = (v / 255 for v in rgb[:3])
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    if s < 0.18 or max(rgb[:3]) - min(rgb[:3]) < 28:
        return "black" if l < 0.2 else "white" if l > 0.85 else "grey"
    deg = h * 360
    if l < 0.32 and 10 <= deg < 50:
        return "brown"
    for name, top in (("red", 15), ("orange", 45), ("yellow", 70), ("green", 165), ("cyan", 200), ("blue", 255),
                      ("purple", 290), ("pink", 345), ("red", 361)):
        if deg < top:
            return name
    return "red"


CHOOSING_COLOUR = re.compile(r"\b(colou?rs?|swatch(es)?|palette|hue|shade|paint colou?r)\b", re.I)
CONTROL_MAX = (160, 64)        # a key, a tile, a swatch, a button: larger is a region (a canvas, a text area)


def colour_mismatch(intent, rgb):
    """The colour word of the intent when the measured swatch is clearly not that colour; else None. Only an intent
    naming exactly one colour is judged (\"blue, not red\" is not)."""
    words = {w for w in re.findall(r"[a-z]+", (intent or "").lower()) if w in HUES or w in ACHROMATIC}
    # Only an intent about choosing a colour ("pick the blue swatch"), not one that merely mentions one ("draw a red
    # star" while pressing a tool or the canvas).
    if len(words) != 1 or not CHOOSING_COLOUR.search(intent or ""):
        return None
    word = words.pop()
    seen = colour_name(rgb)
    if word in ACHROMATIC:
        return word if seen != ("grey" if word == "gray" else word) else None
    if seen in ACHROMATIC or seen == "brown":
        return word if word not in ("orange", "red") or seen != "brown" else None
    h, _, s = colorsys.rgb_to_hls(*(v / 255 for v in rgb[:3]))
    d = abs(h * 360 - HUES[word]) % 360
    return word if min(d, 360 - d) > HUE_TOLERANCE else None


def wanted_token(intent):
    """The one short key label an intent names (\"press 3\", \"Press * key\", \"press AC\"), or None."""
    tokens = [t.translate(SYMBOLS) for t in re.findall(r"[0-9]+|[A-Z]{2,3}\b|[+\-*/=%×÷−]", intent or "")]
    tokens = [t for t in tokens if SHORT.match(t)]
    return tokens[0] if len(set(tokens)) == 1 else None


def label_mismatch(intent, label):
    want = wanted_token(intent)
    got = (label or "").strip().translate(SYMBOLS)
    if not want or not SHORT.match(got) or want == got:
        return None
    # Tesseract reads small symbols unreliably (a "." as "+", an "e" as "="): only letters and digits read on both
    # sides contradict an intent. A symbol can still confirm one (confirms()), never refuse it.
    if not (got.isalnum() and want.isalnum()):
        return None
    return want


def read_label(image):
    """The text drawn inside a control (a PIL crop at screen scale), or None: tesseract, one line, confident words only."""
    exe = shutil.which("tesseract")
    if not exe or image.width < 4 or image.height < 4 or image.width * image.height > 400 * 120:
        return None
    from PIL import Image, ImageOps
    gray = image.convert("L")
    hist = gray.histogram()
    if hist.index(max(hist)) < 128:       # light text on a dark control
        gray = ImageOps.invert(gray)
    base = max(1, min(6, round(60 / max(1, gray.height))))
    # Two renderings: a reading both agree on is the label. One alone (or two that differ) only says what the label
    # might be: enough to confirm an intent that names exactly that, never to contradict one (a "." taken for "+").
    readings = []
    for scale, resample in ((base, Image.Resampling.BICUBIC), (base + 2, Image.Resampling.NEAREST)):
        page = ImageOps.expand(gray.resize((gray.width * scale, gray.height * scale), resample), 12, 255)
        buf = io.BytesIO()
        page.save(buf, "PNG")
        readings.append(next((t for t in (_tesseract(exe, buf.getvalue(), mode) for mode in MODES) if t), None))
    if readings[0] and readings[0] == readings[1]:
        return readings[0]
    LAST_UNSURE[:] = [r for r in readings if r]
    return None


LAST_UNSURE = []       # the readings of the last read_label that did not agree (one thread: the operation lock)


def _words_on(exe, png, mode):
    """The words read on a picture, in its order: (line, left, top, width, height, confidence, word); [] when there is no answer in time."""
    try:
        run = subprocess.run([exe, "stdin", "stdout", "--psm", mode, "tsv"], input=png, capture_output=True,
                             timeout=1.5, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    except (OSError, subprocess.TimeoutExpired):
        return []
    words = []
    for line in run.stdout.decode(errors="replace").splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 12 or not f[11].strip():
            continue
        try:
            words.append((tuple(f[1:5]), *map(int, f[6:10]), float(f[10]), f[11].strip()))
        except ValueError:
            continue
    return words


def _tesseract(exe, png, mode):
    words = _words_on(exe, png, mode)
    if any(w[5] < LABEL_CONFIDENCE for w in words):
        return None                  # one unsure word makes the whole label unsure
    text = " ".join(w[6] for w in words)
    return text[:60] if text and re.search(r"[0-9A-Za-z+\-*/=%×÷−]", text) else None


LINE = 160, 26            # half the width and half the height of what is read around a point
LINE_READINGS = (3, "BICUBIC", "11"), (4, "LANCZOS", "6")


def line_at(picture, x, y):
    """The words of the line of text at a point, for what has no frame of its own (a row of a game's menu, a link on a canvas); None when there is
    none or two readings of it differ. On 54 rows of two games' menus 42 were read and none wrongly, and at 369 other places of 41 pictures nothing
    was read that was not there. A press one row too low had opened another menu, and the agent looked for the reason for seven steps (2026-12-24)."""
    exe = shutil.which("tesseract")
    if not exe:
        return None
    from PIL import Image, ImageOps, ImageStat
    left, top = max(0, x - LINE[0]), max(0, y - LINE[1])
    crop = picture.crop((left, top, min(picture.width, x + LINE[0]), min(picture.height, y + LINE[1]))).convert("L")
    seen = ImageStat.Stat(crop)
    if crop.width < 8 or crop.height < 8 or seen.stddev[0] < 4:          # nothing is drawn there
        return None
    crop = ImageOps.autocontrast(ImageOps.invert(crop) if seen.mean[0] < 128 else crop)

    def read(how):
        scale, resample, mode = how
        buf = io.BytesIO()
        crop.resize((crop.width * scale, crop.height * scale), getattr(Image.Resampling, resample)).save(buf, "PNG", compress_level=1)
        lines = {}
        for line, *box, _, word in _words_on(exe, buf.getvalue(), mode):
            lines.setdefault(line, []).append((box[0], box[1], box[0] + box[2], box[1] + box[3], word))
        px, py = (x - left) * scale, (y - top) * scale
        for words in lines.values():
            upper, lower = min(w[1] for w in words), max(w[3] for w in words)
            if not upper - 3 * scale <= py <= lower + 3 * scale:
                continue
            words.sort()
            away = [max(w[0] - px, px - w[2], 0) for w in words]
            first = last = away.index(min(away))
            if away[first] > 12 * scale:
                continue
            gap = max(8 * scale, 1.2 * (lower - upper))                  # further apart than that is another column
            while first and words[first][0] - words[first - 1][2] <= gap:
                first -= 1
            while last < len(words) - 1 and words[last + 1][0] - words[last][2] <= gap:
                last += 1
            edge = 0.4 * (lower - upper)                                 # nearer to the edge of what is looked at than a space is wide: it may be half a word
            if first < last and left and words[first][0] < edge:
                first += 1
            if first < last and left + crop.width < picture.width and words[last][2] > crop.width * scale - edge:
                last -= 1
            return re.sub(r"^[^\w!<(]+|[^\w!?>):.]+$", "", " ".join(w[4] for w in words[first:last + 1]))
        return ""
    with concurrent.futures.ThreadPoolExecutor(2) as both:
        one, two = both.map(read, LINE_READINGS)
    same = [re.sub(r"\W", "", text).lower() for text in (one, two)]
    return one[:60] if same[0] == same[1] and len(same[0]) >= 2 else None


def x_control(display_number, x, y, screen):
    """The deepest X window at root (x, y) when it is a control-sized child (a toolkit button), as [x, y, w, h]."""
    from Xlib import display, error
    try:
        d = display.Display(f":{display_number}")
    except Exception:  # noqa: BLE001
        return None
    try:
        root = d.screen().root
        window, found = root, None
        for _ in range(32):
            child = window.translate_coords(root, x, y).child
            if not getattr(child, "id", None) or child == window:
                break
            window = child
            g = window.get_geometry()
            at = root.translate_coords(window, 0, 0)
            found = [at.x, at.y, g.width, g.height]
        if found and 6 <= found[2] <= screen[0] / 4 and 6 <= found[3] <= screen[1] / 6:
            return found
        return None
    except (error.XError, AttributeError):
        return None
    finally:
        d.close()


def drawn_control(picture, x, y):
    """The smallest bounded shape around (x, y) in a screen-scale picture (a tile, a key, a swatch) as [x, y, w, h]."""
    import detail_sheet
    r = 90
    left, top = max(0, x - r), max(0, y - r)
    crop = picture.crop((left, top, min(picture.width, x + r + 1), min(picture.height, y + r + 1)))
    best = None
    for l, t, right, bottom in detail_sheet.rectangles(crop):
        if l <= x - left < right and t <= y - top < bottom and right - l >= 6 and bottom - t >= 6:
            if best is None or (right - l) * (bottom - t) < (best[2] - best[0]) * (best[3] - best[1]):
                best = (l, t, right, bottom)
    return [left + best[0], top + best[1], best[2] - best[0], best[3] - best[1]] if best else None


def uniform(picture, rect):
    """The colour of a solid control (its whole interior inside a 2 px inset: any glyph or texture disqualifies)."""
    x, y, w, h = rect
    inset = max(2, min(w, h) // 8)
    inner = picture.convert("RGB").crop((x + inset, y + inset, x + w - inset, y + h - inset))
    if inner.width < 2 or inner.height < 2:
        return None
    ext = inner.getextrema()
    if any(hi - lo > 6 for lo, hi in ext):
        return None
    return [(lo + hi) // 2 for lo, hi in ext]


def basis(picture, x, y, *, part=None, rect=None, display=None, intent=None):
    """How the control at screen (x, y) is known. `picture`: the screen as it is before the input (screen pixels)."""
    if part and (part.get("name") or "").strip():
        return {"known_by": "name", "name": part["name"][:80], **({"role": part["role"]} if part.get("role") else {})}
    found = rect or (x_control(display, x, y, picture.size) if type(display) is int else None) or drawn_control(picture, x, y)
    if not found or found[2] > CONTROL_MAX[0] or found[3] > CONTROL_MAX[1]:
        line = line_at(picture, x, y)
        return {"known_by": "label", "label": line, "read": "line"} if line else {"known_by": "picture_only"}
    got = {"control_rect": found}
    fill = uniform(picture, found)
    if fill:
        got.update(known_by="colour", rgb=fill, colour=colour_name(fill))
        wrong = colour_mismatch(intent, fill)
        if wrong:
            got["mismatch"] = f"your intent names {wrong}; the control there is {got['colour']} (RGB {tuple(fill)})"
        return got
    fx, fy, fw, fh = found
    # inside the frame: a focus or hover border (2-3 px) is not part of the label
    inset = max(1, min(4, min(fw, fh) // 6))
    LAST_UNSURE.clear()
    label = read_label(picture.crop((fx + inset, fy + inset, fx + fw - inset, fy + fh - inset)))
    want = wanted_token(intent)
    if not label and want and any(r.strip().translate(SYMBOLS) == want for r in LAST_UNSURE):
        # one rendering read exactly what the intent names: that confirms it (it never refuses one)
        got.update(known_by="glyph", glyph=want, read="one_of_two")
        return got
    word = next((r for r in LAST_UNSURE if len(re.findall(r"[0-9A-Za-z]", r)) >= 3 and tooltip_agrees(intent, r)), None)
    if not label and word:
        got.update(known_by="label", label=word, read="one_of_two")      # the same: a confirmation only
        return got
    if label and len(re.findall(r"[0-9A-Za-z]", label)) >= 2:
        got.update(known_by="label", label=label)
    elif label:
        # One character-like glyph: a key labelled 3, or an icon that only looks like a letter (a circle reads as O, a
        # star as *). It identifies the control only for an intent that names that very character.
        got.update(known_by="glyph", glyph=label)
    else:
        got["known_by"] = "picture_only"
        return got
    wrong = label_mismatch(intent, label)
    if wrong:
        got["mismatch"] = f"your intent names {wrong}; the control there shows “{label}”"
    return got


def _words(text):
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in re.findall(r"[a-z]{3,}", (text or "").lower())}


def tooltip_agrees(intent, tooltip):
    """Whether the text the application shows for a control (its tooltip) speaks of what the intent names: a shared
    word. None when there is no intent to judge."""
    if not intent:
        return None
    return bool(_words(tooltip) & _words(intent))


def confirms(found, intent):
    """Whether the evidence identifies the control for this intent: a name, a label or colour that agrees with it."""
    if not found or found.get("mismatch"):
        return False
    kind = found.get("known_by")
    if kind == "tooltip":
        return bool(tooltip_agrees(intent, found.get("tooltip")))
    if kind in ("name", "label"):
        text = found.get(kind) or ""
        if found.get("read") == "line":              # the row above it may well share a word with it
            return bool(_words(text)) and _words(text) <= _words(intent)
        want = wanted_token(intent)
        return bool(tooltip_agrees(intent, text)) or (bool(want) and want == text.strip().translate(SYMBOLS))
    if kind == "colour":
        return colour_mismatch(intent, found["rgb"]) is None and bool(
            {w for w in re.findall(r"[a-z]+", (intent or "").lower()) if w in HUES or w in ACHROMATIC})
    if kind == "glyph":
        want = wanted_token(intent)
        return bool(want) and want == found["glyph"].strip().translate(SYMBOLS)
    return False
