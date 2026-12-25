"""Screen geometry on the gateway (opencode.screen-geometry/1): every picture of a screen source says where it lies on
that screen's X root window, and every transform a picture goes through on its way to the video model is composed here,
once: the source (the sandbox's recording, or the Live preview ring) -> cut_clip's scale or crop -> the model front end's
resize of the video frames; and the still frames (keyframes, close-ups), which the gateway itself sizes onto the image
encoder's grid so that the model's own resize leaves them as they are. What the model saw is recorded per picture
(pipeline._seen), and a point it names in any of those pictures maps back to the root pixel it shows (points()), the
same pixel the visual sandbox's own screenshots and input use (its coordinate_mapping carries the same core).

A picture of a file that is no screen (any other video) gets the same chain with the file's own pixels as its "root"
and no display fingerprint: its points are source pixels and never become screen input.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re

# ---- opencode.screen-geometry/1 core: byte-identical in appsandbox coordinate_mapping.py and the media gateway's
# mediagw/geometry.py (test_screen_geometry_core in each compares the two when both are checked out). Change both. ----
# A stamp says where a picture of a screen lies on that screen's X root window: region_root [x, y, w, h] (root pixels,
# exact, possibly fractional after a resize) is shown by image_rect [x, y, w, h] of the picture (the whole picture unless
# it was padded). Every resize, crop or pad a picture goes through is applied to its stamp by the same operation here, so
# a point read off any picture maps back to the root pixel it shows: to_root; and a root pixel to the picture: from_root.
# Pixel i of a picture covers [i, i+1); its centre (i + 0.5) is what maps (as coordinate_mapping.center always did).
from fractions import Fraction as _Fraction


def _Fr(v, *args):
    # Serialized coordinates are decimals. Preserve exact rational operations
    # inside the mapper without importing binary noise at a JSON boundary.
    return _Fraction(str(v) if isinstance(v, float) else v, *args)
import math as _math

SCREEN_GEOMETRY = "opencode.screen-geometry/1"


def _num(v):
    v = _Fr(v)
    return int(v) if v.denominator == 1 else round(float(v), 6)


def screen_stamp(fingerprint, root_size, region_root, image_size, image_rect=None, cursor_drawn=False, captured_at=None,
                 epoch0=None, pts0=None, basis=None):
    """A stamp. clock: captured_at (epoch s, this picture's moment), epoch0/pts0 (the recorder's clock: frame pts p was
    grabbed at epoch0 + p - pts0), basis (how captured_at was known)."""
    def vector(values, n):
        if not isinstance(values, (tuple, list)) or len(values) != n or any(
                type(v) not in (int, float, _Fraction) or (type(v) is float and not _math.isfinite(v)) for v in values):
            raise ValueError("invalid geometry vector")
    for dims in (image_size, root_size):
        vector(dims, 2)
        if any(x <= 0 or int(x) != x for x in dims):
            raise ValueError("invalid picture size")
    vector(region_root, 4)
    size = [int(v) for v in image_size]
    if image_rect is None:
        image_rect = (0, 0, *size)
    vector(image_rect, 4)
    raw = [_Fr(v) for v in image_rect]
    if any(raw[i] < 0 or raw[i] + raw[i + 2] > size[i] for i in (0, 1)):
        raise ValueError("image rectangle exceeds picture")
    rect = [_num(v) for v in raw]
    for i in (0, 1):
        rect[i + 2] = _num(_Fr(_num(raw[i] + raw[i + 2])) - _Fr(rect[i]))
    region = [_Fr(v) for v in region_root]
    if rect[2] <= 0 or rect[3] <= 0 or region[2] <= 0 or region[3] <= 0:
        raise ValueError("an empty picture or region has no geometry")
    root = [int(v) for v in root_size]
    if any(_Fr(region[i]) < 0 or _Fr(region[i]) + _Fr(region[i + 2]) > root[i] for i in (0, 1)):
        # a picture that shows pixels beyond the root (a window partly off the screen) is stamped with only the part
        # that is on it (image_rect); a region beyond the root would map those pixels onto the root's edge
        raise ValueError(f"region {region} is not on the {root[0]}x{root[1]} root")
    exact = region.copy()
    # Check the original extent first. Round the two endpoints together so
    # independent rounding of origin and width cannot create an overhang.
    for i in (0, 1):
        end = _Fr(_num(region[i] + region[i + 2]))
        region[i] = _num(region[i])
        region[i + 2] = _num(end - _Fr(region[i]))
        if region[i + 2] <= 0:
            raise ValueError("an empty picture or region has no geometry")
    out = {"schema": SCREEN_GEOMETRY, "display_fingerprint": fingerprint, "root_size": [int(v) for v in root_size],
           "region_root": region, "image_size": size,
           "scale": [_num(_Fr(region[2]) / _Fr(rect[2])), _num(_Fr(region[3]) / _Fr(rect[3]))],
           "cursor_drawn": bool(cursor_drawn),
           "clock": {"captured_at": captured_at, "epoch0": epoch0, "pts0": pts0, **({"basis": basis} if basis else {})}}
    # A rounded origin can put a pixel centre just below an integer edge.
    # Retain the exact fraction only for non-representable crop boundaries.
    if any(_Fr(shown) != v for shown, v in zip(region, exact)):
        out["region_ratio"] = [[v.numerator, v.denominator] for v in exact]
    if any(_Fr(shown) != v for shown, v in zip(rect, raw)):
        out["rect_ratio"] = [[v.numerator, v.denominator] for v in raw]
    if rect != [0, 0, size[0], size[1]] or "rect_ratio" in out:
        out["image_rect"] = rect
    return out


def _region(st):
    return _bounds(st["region_root"], st.get("region_ratio"), st["root_size"])


def _rect(st):
    return _bounds(st.get("image_rect", [0, 0, *st["image_size"]]), st.get("rect_ratio"), st["image_size"])


def _bounds(reg, pairs, extent):
    if not isinstance(reg, (list, tuple)) or len(reg) != 4 or any(type(v) not in (float, int) for v in reg):
        raise ValueError("invalid region")
    if pairs is None:
        return reg
    if not isinstance(pairs, list) or len(pairs) != 4 or not all(
            isinstance(p, list) and len(p) == 2 and all(type(n) is int and n.bit_length() <= 128 for n in p)
            and p[1] > 0 for p in pairs):
        raise ValueError("invalid region fractions")
    exact = [_Fr(*p) for p in pairs]
    for i in (0, 1):
        end = exact[i] + exact[i + 2]
        if (exact[i] < 0 or exact[i + 2] <= 0 or end > extent[i] or
                _num(exact[i]) != reg[i] or _Fr(_num(end)) != _Fr(reg[i]) + _Fr(reg[i + 2])):
            raise ValueError("inconsistent region fractions")
    return exact


def _axes(st):
    rect = _rect(st)
    reg = _region(st)
    return [(_Fr(reg[i]), _Fr(reg[i + 2]), _Fr(rect[i]), _Fr(rect[i + 2])) for i in (0, 1)]


def _again(st, region, size, rect, **clock):
    c = dict(st.get("clock") or {}, **clock)
    return screen_stamp(st.get("display_fingerprint"), st["root_size"], region, size, rect, st.get("cursor_drawn"),
                        c.get("captured_at"), c.get("epoch0"), c.get("pts0"), c.get("basis"))


def to_root(point, st):
    """[x, y] of the picture (a pixel index, or a continuous index as a model reads it) -> [X, Y] root pixels. A point
    of the picture that shows no root pixel (padding, a part of a window off the screen) is refused (ValueError), never
    moved onto the nearest pixel that is there."""
    out = []
    for n, (v, (r0, rl, i0, il)) in enumerate(zip(point[:2], _axes(st))):
        v = _Fr(v)
        if not i0 <= v < i0 + il:
            raise ValueError(f"{float(v):g} is outside the part of the picture that shows the screen")
        # the picture pixel v lies in, at its centre: a continuous read in a pixel's far half stays in that pixel
        x = _math.floor(r0 + (_math.floor(v) + _Fr(1, 2) - i0) * rl / il)
        if not 0 <= x < st["root_size"][n] or not _math.floor(r0) <= x < _math.ceil(r0 + rl):
            raise ValueError(f"{float(v):g} maps to root pixel {x}, which this picture does not show")
        out.append(int(x))
    return out


def from_root(point, st):
    """[X, Y] root pixels -> [x, y], the pixel of the picture whose area holds that root pixel's centre."""
    out = []
    for v, (r0, rl, i0, il) in zip(point[:2], _axes(st)):
        x = _math.floor(i0 + (_Fr(v) + _Fr(1, 2) - r0) * il / rl)
        if not i0 <= x < i0 + il:
            raise ValueError(f"root pixel {v} is not in this picture")
        out.append(int(x))
    return out


def scaled(st, size):
    """The whole picture resized (stretched) to size."""
    k = [_Fr(int(size[i])) / st["image_size"][i] for i in (0, 1)]
    (r0x, rlx, i0x, ilx), (r0y, rly, i0y, ily) = _axes(st)
    return _again(st, [r0x, r0y, rlx, rly], size, [i0x * k[0], i0y * k[1], ilx * k[0], ily * k[1]])


def cropped(st, box):
    """The part box [x, y, w, h] (picture pixels) of the picture, as a picture of its own."""
    region, rect = [0, 0, 0, 0], [0, 0, 0, 0]
    for i, (r0, rl, i0, il) in enumerate(_axes(st)):
        lo, hi = max(i0, _Fr(box[i])), min(i0 + il, _Fr(box[i]) + _Fr(box[i + 2]))
        if hi <= lo:
            raise ValueError("the crop shows nothing of the screen")
        region[i], region[i + 2] = r0 + (lo - i0) * rl / il, (hi - lo) * rl / il
        rect[i], rect[i + 2] = lo - _Fr(box[i]), hi - lo
    return _again(st, region, [int(box[2]), int(box[3])], rect)


def padded(st, size):
    """The picture grown to size, what it showed kept at its top left (an encoder's padding to even sizes)."""
    (r0x, rlx, i0x, ilx), (r0y, rly, i0y, ily) = _axes(st)
    return _again(st, [r0x, r0y, rlx, rly], size, [i0x, i0y, ilx, ily])


def retimed(st, captured_at, basis=None):
    """The same geometry at another moment (a frame of a video at its own time)."""
    return _again(st, _region(st), st["image_size"], _rect(st), captured_at=captured_at,
                  **({"basis": basis} if basis else {}))


def same_screen(a, b):
    """Whether two stamps are of the same display configuration (a point of one means the same pixel in the other)."""
    return bool(a and b and a.get("display_fingerprint") and a.get("display_fingerprint") == b.get("display_fingerprint")
                and list(a["root_size"]) == list(b["root_size"]))

def placed(st, size, at):
    """The whole picture put at offset at [x, y] of a larger picture of size (a tile of a sheet): its stamp there."""
    (r0x, rlx, i0x, ilx), (r0y, rly, i0y, ily) = _axes(st)
    return _again(st, [r0x, r0y, rlx, rly], size, [i0x + _Fr(at[0]), i0y + _Fr(at[1]), ilx, ily])


def same_transform(a, b):
    """Whether two stamps map every pixel to the same root pixel (the same display, region, picture size and layout):
    frames of one video must, to share one stamp."""
    if not a or not b:
        return a is b
    keys = ("display_fingerprint", "root_size", "region_root", "region_ratio", "image_size", "rect_ratio")
    return all(a.get(k) == b.get(k) for k in keys) and (a.get("image_rect") or [0, 0, *a["image_size"]]) == \
        (b.get("image_rect") or [0, 0, *b["image_size"]])
# ---- end of the opencode.screen-geometry/1 core ----


# ---- the gateway's side

# The 9B's image encoder (mtmd, Qwen2-VL family) resizes every picture it is given onto its grid within its token limits.
# Those limits are the worker's: it starts the runner with them and says them in /v1/capabilities (profile "image":
# {"align", "min_tokens", "max_tokens"}, mediaworker engine.image_contract). The gateway never assumes them: a worker
# that does not say them leaves the model's pictures of unknown size, and no point read off them is given a root pixel.


def encoder(model):
    """The image encoder contract of the worker profile the pipeline uses (Pipeline.model()), or None when it is not
    known (a worker that does not say it)."""
    img = (model or {}).get("image")
    if not isinstance(img, dict):
        return None
    try:
        out = {k: img[k] for k in ("align", "min_tokens", "max_tokens")}
        if any(type(value) is not int for value in out.values()):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return out if out["align"] > 0 and 0 < out["min_tokens"] <= out["max_tokens"] else None


def parse(raw):
    """A stamp from JSON (a query parameter, a header) or a dict; None when it is not one."""
    try:
        st = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return None
    if not isinstance(st, dict) or st.get("schema") != SCREEN_GEOMETRY:
        return None
    try:
        clock = st.get("clock", {})
        if not isinstance(clock, dict) or any(
                v is not None and (type(v) not in (int, float) or not math.isfinite(v))
                for v in (clock.get(k) for k in ("captured_at", "epoch0", "pts0"))):
            return None
        return screen_stamp(st.get("display_fingerprint"), st["root_size"], _region(st), st["image_size"],
                            _rect(st), st.get("cursor_drawn"), **{k: clock.get(k)
                                                                            for k in ("captured_at", "epoch0", "pts0", "basis")})
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError):
        return None


def dumps(st):
    return json.dumps(st, separators=(",", ":"))


def source(size):
    """The stamp of a file that is no screen: its own pixels are its root."""
    return screen_stamp(None, size, [0, 0, size[0], size[1]], size)


def jpeg_size(data):
    """(width, height) from a JPEG's frame header, or None."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def encoder_fit(size, enc):
    """The size the image encoder's front end brings a picture to (mtmd's Qwen2-VL resize: each side rounded to the
    grid, within the token limits, aspect kept). A picture already that size is taken as it is: the gateway resizes
    still frames to it itself, so the stamp of a still is the picture the model encodes."""
    e = enc
    a, w, h = int(e["align"]), int(size[0]), int(size[1])
    lo, hi = int(e["min_tokens"]) * a * a, int(e["max_tokens"]) * a * a
    hb, wb = max(a, round(h / a) * a), max(a, round(w / a) * a)
    if hb * wb > hi:
        beta = math.sqrt(h * w / hi)
        hb, wb = max(a, math.floor(h / beta / a) * a), max(a, math.floor(w / beta / a) * a)
    elif hb * wb < lo:
        beta = math.sqrt(lo / (h * w))
        hb, wb = math.ceil(h * beta / a) * a, math.ceil(w * beta / a) * a
    return wb, hb


def crop_box(size, frac):
    """cut_clip's crop of fractions [x, y, w, h] of the frame as whole source pixels (even width and height, inside)."""
    W, H = int(size[0]), int(size[1])
    x, y, fw, fh = (min(max(float(v), 0.0), 1.0) for v in frac)
    cw, ch = max(2, int(W * fw) // 2 * 2), max(2, int(H * fh) // 2 * 2)
    cx, cy = min(int(W * x), W - cw), min(int(H * y), H - ch)
    return [max(0, cx), max(0, cy), min(cw, W), min(ch, H)]


def scale_width(size, max_width):
    """cut_clip's scale of a whole frame: at most max_width wide, both sides even, aspect kept."""
    W, H = int(size[0]), int(size[1])
    w = min(int(max_width), W)
    w -= w % 2
    return w, max(2, int(H * w / W / 2 + 0.5) * 2)


def clip_plan(size, max_width=1280, detail=False, crop=None):
    """(crop box in source px or None, the clip's frame size): what cut_clip makes of a source of `size`."""
    if crop:
        box = crop_box(size, crop)
        return box, (box[2], box[3])
    W, H = int(size[0]), int(size[1])
    if detail or W <= max_width:
        # at its own size: an odd side loses its last column/row (the encoder takes even sizes), nothing is stretched
        return ([0, 0, W - W % 2, H - H % 2] if (W % 2 or H % 2) else None), (W - W % 2, H - H % 2)
    return None, scale_width(size, max_width)


def clip_stamp(asset, box, clip_size):
    """The stamp of a clip frame: the asset's, cropped (box, source px) and scaled to the clip's own size."""
    st = cropped(asset, box) if box else asset
    return scaled(st, clip_size)


def model_frame(clip, frame_size, enc):
    """The stamp of a video frame the model encodes: the clip frame as the front end resized it; None when the image
    encoder would resize it again (or its limits are not known): then what the model saw is not known exactly."""
    if enc is None or tuple(encoder_fit(frame_size, enc)) != tuple(int(v) for v in frame_size):
        return None
    return scaled(clip, frame_size)


def box_root(box, st):
    """A box [x, y, w, h] of a picture as the root pixels it covers [x, y, w, h] (whole pixels, outward)."""
    r = cropped(st, box)["region_root"]
    x0, y0 = math.floor(r[0]), math.floor(r[1])
    return [x0, y0, math.ceil(r[0] + r[2]) - x0, math.ceil(r[1] + r[3]) - y0]


def box_in(root_box, st):
    """Root pixels [x, y, w, h] as the pixels [x, y, w, h] of the picture st describes that show them, or None."""
    x, y, w, h = (int(v) for v in root_box)
    (r0x, rlx, i0x, ilx), (r0y, rly, i0y, ily) = _axes(st)
    xs = [i0x + (_Fr(v) - r0x) * ilx / rlx for v in (x, x + w)]
    ys = [i0y + (_Fr(v) - r0y) * ily / rly for v in (y, y + h)]
    x0, x1 = max(i0x, xs[0]), min(i0x + ilx, xs[1])
    y0, y1 = max(i0y, ys[0]), min(i0y + ily, ys[1])
    if x1 <= x0 or y1 <= y0:
        return None
    return [math.floor(x0), math.floor(y0), max(1, math.ceil(x1) - math.floor(x0)), max(1, math.ceil(y1) - math.floor(y0))]


# ---- what the model is asked in its own pictures' pixels, and what it answers
# A region of the screen in a question is written in root pixels as a token, ⟦root:x,y,w,h⟧, wherever the question is
# made (before anyone knows what size the model's frames will be); once the front end has prepared the frames the
# pipeline renders it in the pixels of the frames the model sees (render). ⟦video_size⟧ is that frame size.
TOKEN = re.compile(r"⟦(root:(-?\d+),(-?\d+),(\d+),(\d+)|video_size)⟧")


def root_token(box):
    return "⟦root:{},{},{},{}⟧".format(*(int(v) for v in box))


def render(text, video):
    """Tokens in `text` written in the pixels of the model's video frames (stamp `video`); without one, in root px."""
    def sub(m):
        if m.group(1) == "video_size":
            return "{}x{}".format(*video["image_size"]) if video else "the video's own size"
        box = [int(m.group(i)) for i in range(2, 6)]
        got = box_in(box, video) if video else None
        if video is None:
            return "[{}, {}, {}, {}] (screen pixels)".format(*box)
        if got is None:
            return "(outside the picture)"
        return "[{}, {}, {}, {}] ([x, y, width, height] in pixels of the {}x{} video frames)".format(*got, *video["image_size"])
    return TOKEN.sub(sub, text or "")


ANSWER = ("For every place you mention, also give its position on a line of its own: 'POINT n: [x, y] in image k - <what "
          "is there>' (x, y: pixels of that image, as given to you: x to the right, y down), or 'POINT n: [x, y] in the "
          "video at <seconds> s - <what is there>' (pixels of the video frames, ⟦video_size⟧, at that time of the clip). Only "
          "for what you can see.")
# WeMM uses both elapsed seconds and subtitle timestamps, including "[00:01] s".
# Match a whole value. Reading just the leading 00 of 00:61 could sign an unrelated frame.
_CLOCK = r"(?:[0-9]{1,4}:)?[0-5]?[0-9]:[0-5][0-9](?:\.[0-9]{1,6})?"
_TIME = rf"(?:\[{_CLOCK}\]|{_CLOCK}|[0-9]{{1,9}}(?:\.[0-9]{{1,9}})?)"
# A colon after a bare value could still belong to a broken clock. Only
# permit it after a closing bracket or explicit unit. A range is not a point
# in time; descriptions such as "2 red crosses" or "3D cube" remain valid.
_UNIT = r"(?:seconds?|sec|s)"
_RANGE_END = rf"(?:\[?{_CLOCK}|[0-9]+(?:\.[0-9]+)?\s*(?:{_UNIT}\b|$|[-–—:：]))"
_END_TIME = (rf"(?=\s*$|(?<=[\]sc])\s*[:：]\s*\S|"
             rf"\s*[-–—](?!\s*{_RANGE_END}))")
POINT = re.compile(r"(?i)^\s*[-*•]?\s*\**\s*POINT\s+(\d+)\s*\**\s*[:：]\s*\[\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*\]"
                   r"\s*(?:\(?\s*(?P<frac>fractions?|normali[sz]ed)\s*\)?\s*)?(?:(?:in|of|on)\s+)?(?:(?:the\s+)?(image|picture)\s*#?\s*(\d+)|(?:the\s+)?video(?:\s+(?:at|@)\s*"
                   rf"({_TIME})(?:\s*{_UNIT})?{_END_TIME})?)?\s*[-–—:：]?\s*(.*)$")


SIGNED = ("x", "y", "fingerprint", "at", "f", "session", "source", "epoch0")


def sign(point, key):
    """What the visual sandbox checks before it shows a point as the video model's: HMAC of the gateway token over the
    point and whom it is for (the Live session, the source, the recording generation epoch0): a point of another
    session, sandbox or recording does not verify there."""
    msg = json.dumps({k: point.get(k) for k in SIGNED}, sort_keys=True, separators=(",", ":"))
    return hmac.new(key if isinstance(key, bytes) else str(key).encode(), msg.encode(), hashlib.sha256).hexdigest()


def video_moment(video, t):
    """The moment of the video the model was given that a time it named stands for: the temporal pair of sampled frames
    (the encoder merges two frames into one; the prompt marks each pair with its mean time) whose span, widened by half
    the gap to its neighbours, holds t. (pair index, its clip times) or None: a time no given frame shows."""
    pairs = (video or {}).get("pairs") or []
    if t is None or not pairs:
        return None
    means = [sum(p) / len(p) for p in pairs]
    for i, p in enumerate(pairs):
        lo = p[0] - ((p[0] - pairs[i - 1][-1]) / 2 if i else (means[1] - means[0]) / 2 if len(means) > 1 else 0.25)
        hi = p[-1] + ((pairs[i + 1][0] - p[-1]) / 2 if i + 1 < len(pairs) else (means[-1] - means[-2]) / 2 if len(means) > 1 else 0.25)
        if lo - 1e-6 <= t <= hi + 1e-6:
            return i, p
    return None


def points(text, seen, key=None, session=None, source=None):
    """Every 'POINT n: [x, y] in image k / in the video at t s' of an answer, resolved through what the model was given
    (`seen`: pipeline._seen's geometry): the picture, the point in it (pixels; 0-1 only when the line says fraction),
    the root pixel it shows (point_root) with the display fingerprint and the moment (at: the still's own, or the
    sampled frames the named time falls on). A point in a picture the model was not given, outside it, at a time no given
    frame shows, or in a picture whose encoded size is not known is kept with an error and no root pixel. key (the
    gateway token), session and source: sign the screen point for that session's sandbox."""
    out = []
    geo = (seen or {}).get("geometry") or {}
    stills = {s["image"]: s for s in geo.get("stills") or []}
    video = geo.get("video")
    for line in (text or "").splitlines():
        m = POINT.match(line)
        if not m:
            continue
        n, x, y = int(m.group(1)), float(m.group(2)), float(m.group(3))
        p = {"n": n, "said": m.group(8).strip()[:300], "point_model": [x, y]}
        if m.group(5):
            p["image"] = int(m.group(6))
            pic = stills.get(p["image"])
            st = (pic or {}).get("geometry")
            at = ((st or {}).get("clock") or {}).get("captured_at")          # the still's own moment
        else:
            p["video_t"] = None
            if m.group(7):
                seconds = 0.0
                for part in m.group(7).strip("[]").split(":"):
                    seconds = seconds * 60 + float(part)
                p["video_t"] = seconds
            pic = video
            st = (pic or {}).get("geometry")
            at = None
            if pic is not None and st:
                got = video_moment(pic, p["video_t"])
                if got is None:
                    out.append(dict(p, error="no frame the model was given shows that time" if p["video_t"] is not None
                                    else "a point in the video needs its time"))
                    continue
                p["video_frames_t"] = [round(v, 3) for v in got[1]]
                base = pic.get("wall0")
                at = None if base is None else round(base + sum(got[1]) / len(got[1]), 3)
        if not st:
            out.append(dict(p, error="no such picture was given to the model" if pic is None else
                            (pic.get("unknown") or "that picture has no geometry")))
            continue
        size = st["image_size"]
        if m.group("frac"):
            if not (0 <= x <= 1 and 0 <= y <= 1):
                out.append(dict(p, error="a fraction of the picture is between 0 and 1"))
                continue
            x, y, p["as_fraction"] = min(x * size[0], size[0] - 0.5), min(y * size[1], size[1] - 0.5), True
        p["picture_size"] = size
        try:
            p["point_root"] = to_root([x, y], st)
        except ValueError as err:
            out.append(dict(p, error=f"refused, no root pixel: {err} (the picture is {size[0]}x{size[1]})"))
            continue
        clock = st.get("clock") or {}
        p.update(fingerprint=st.get("display_fingerprint"), at=at, f=round(max(st["scale"]), 4),
                 root_size=st["root_size"], cursor_drawn=st.get("cursor_drawn"))
        if p["fingerprint"] and at is not None:
            sp = {"x": p["point_root"][0], "y": p["point_root"][1], "fingerprint": p["fingerprint"], "at": at, "f": p["f"],
                  "epoch0": clock.get("epoch0")}
            if key and session and source:
                sp.update(session=session, source=source)
                sp["sig"] = sign(sp, key)
            p["screen_point"] = sp
        out.append(p)
    return out


# ---- every function of the gateway, its capability and the worker that makes a picture (encodes, composes, decodes,
# runs ffmpeg to write one, or answers with one), with how its picture is stamped from what was produced, or why it is
# exempt. tests/test_picture_producers.py fails on a maker that is not listed (Codex cu3, 12-18: each round found one).
PRODUCERS = {
    "capability/media/server.py:media_check": "stamp: frames with the gateway's X-Screen-Geometry (frame_geometry), in the job named",
    "capability/media/server.py:media_evidence": "stamp: frames with the gateway's X-Screen-Geometry, in the job named or the analysis's",
    "capability/media/server.py:media_look": "stamp: each image's provenance.geometry from the gateway's look, in the job named",
    "capability/media/server.py:frame_at": "stamp: reads the X-Screen-Geometry the gateway sent with the frame",
    "gateway/mediagw/attend.py:grid": "exempt: a Live frame decoded small and grey to measure where attention goes; the regions "
                                      "found are mapped through that frame's own stamp (Watcher.root)",
    "gateway/mediagw/avsync.py:visual_onsets": "exempt: frames decoded small to time picture changes; no picture or position leaves it",
    "gateway/mediagw/canary.py:make": "exempt: a synthetic qualification video of no screen",
    "gateway/mediagw/coverage.py:measure_static": "exempt: frames decoded to measure coverage, never shown",
    "gateway/mediagw/features.py:decode": "exempt: sound only",
    "gateway/mediagw/features.py:loudness": "exempt: sound only",
    "gateway/mediagw/ingest.py:frame_at": "stamp: returns the time of the frame written; pipeline._prepare stamps the still with it",
    "gateway/mediagw/live.py:_encode_in": "stamp: the Live clip's stamp from its frames' (clip_span: one transform, the first "
                                          "frame's time, padded to even)",
    "gateway/mediagw/look.py:frame": "stamp: the look's frame at its pts: the asset's stamp retimed (look(stamp=))",
    "gateway/mediagw/look.py:ocr": "exempt: OCR input, never returned",
    "gateway/mediagw/look.py:_encode": "stamp: each image's provenance.geometry (overview scaled, tiles placed on their sheet)",
    "gateway/mediagw/look.py:look": "stamp: as _encode",
    "gateway/mediagw/look.py:moments": "exempt: a grey scan to measure change, never shown",
    "gateway/mediagw/motion.py:rgb_of_jpeg": "exempt: a Live frame decoded for the tracker; its positions are that frame's pixels, "
                                            "mapped through the frame's stamp by its caller",
    "gateway/mediagw/motion.py:from_clip": "exempt: the tracker's decode; its positions (clip pixels) are said in the stills' "
                                          "pixels by sampling.render from the stills' stamps",
    "gateway/mediagw/plan.py:scene_cuts": "exempt: measurement",
    "gateway/mediagw/plan.py:quiet_points": "exempt: sound only",
    "gateway/mediagw/plan.py:cut_clip": "stamp: the model's clip; pipeline._prepare composes its stamp (clip_plan, clip_stamp, "
                                       "model_frame from the front end's own sizes)",
    "gateway/mediagw/prepare.py:prepare": "stamp: the model's front end; its frame size is read back (native_video_metadata) "
                                         "into the video's stamp",
    "gateway/mediagw/pipeline.py:_prepare": "stamp: every still from the frame shown and the job's contract; the words said of "
                                           "them from those stamps (sampling.say_stills / render)",
    "gateway/mediagw/server.py:_frame": "stamp: X-Screen-Geometry, the asset's stamp at the frame's own time and size",
    "gateway/mediagw/server.py:_look": "stamp: look.look with the asset's stamp",
    "gateway/mediagw/server.py:frame_of": "stamp: the Live frame's own stamp (X-Screen-Geometry)",
    "gateway/mediagw/server.py:write": "stamp: each multipart frame's own stamp (X-Screen-Geometry)",
    "gateway/mediagw/server.py:make": "exempt: a playback copy for the person's player (the proxy); no point is read off it: "
                                     "frames and looks are cut from the original and stamped there",
    "gateway/mediagw/verify.py:probe": "exempt: measured facts of an edited file (blackdetect, freezedetect), no picture",
    "gateway/mediagw/verify.py:picture_sound": "exempt: measurement",
    "gateway/mediagw/verify.py:_motion_envelope": "exempt: measurement",
}
