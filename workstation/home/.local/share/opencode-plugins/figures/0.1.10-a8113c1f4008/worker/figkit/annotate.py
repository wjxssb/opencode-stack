"""Draw teaching marks on a picture and retouch it.

One entry point, `annotate()`: it opens a picture, applies `ops` (crop, rotate,
adjust, ...) in order, draws `marks` (boxes, arrows, numbered pins, labels,
spotlight, ...) and writes the result. Mark and op coordinates are normalized
0-1000 in both axes (x right, y down) relative to the picture at that moment.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import secrets
import stat
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Callable, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageStat

__all__ = ["annotate", "AnnotateError"]

# ---- Limits, palette, fonts --------------------------------------------------

MAX_PIXELS = 60_000_000
MAX_BYTES = 40 * 1024 * 1024
MAX_SIDE = 8192
NOTE_SHARE = 0.05  # a text note larger than this share of the picture gets a warning
MAX_MARKS = 60
MAX_OPS = 20
MAX_TEXT = 200
MAX_SPOT_BOXES = 20
CLAMP_SLACK = 100  # coordinates this far outside 0-1000 are clamped to the edge, with a note, not refused
BUSY_DETAIL = 4.0  # mean grey-level step per pixel above which a spot counts as detailed
INK = 90  # summed channel difference from the ground above which a pixel counts as drawn (as in _snapped)
PLAIN_GROUND = 0.35  # the commonest colour covers this share: plain ground (a diagram, a page, a chart), not a photo
EDGE_REACH = 0.25  # how far, as a share of the picture's side, a suggested edge may move

RGB = tuple[int, int, int]
RGBA = tuple[int, int, int, int]
Point = tuple[float, float]
Rect = tuple[float, float, float, float]

PALETTE: dict[str, RGB] = {
    "red": (239, 68, 68), "orange": (249, 115, 22), "yellow": (250, 204, 21),
    "green": (34, 197, 94), "blue": (59, 130, 246), "purple": (168, 85, 247),
    "pink": (236, 72, 153), "cyan": (6, 182, 212), "white": (255, 255, 255),
    "black": (17, 24, 39), "gray": (107, 114, 128),
}
# Other names a request uses for a colour (seen: "amber", the explainer kit's word for "under comparison").
_COLOR_NAMES: dict[str, RGB] = {
    "amber": (245, 158, 11), "grey": PALETTE["gray"], "teal": (20, 184, 166), "violet": PALETTE["purple"],
    "magenta": PALETTE["pink"], "gold": (234, 179, 8), "lime": (132, 204, 22), "indigo": (99, 102, 241),
    "navy": (30, 58, 138), "brown": (146, 64, 14),
}
_DARK, _WHITE = PALETTE["black"], PALETTE["white"]
_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
_SAVE_OPTIONS: dict[str, dict[str, Any]] = {
    "PNG": {}, "JPEG": {"quality": 92, "subsampling": 0, "optimize": True},
    "WEBP": {"quality": 92, "method": 4},
}
_CJK_FONTS = {  # index 2 of each collection is the Simplified Chinese face
    True: "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    False: "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
}
_FALLBACK_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_LANCZOS = Image.Resampling.LANCZOS


class AnnotateError(ValueError):
    """A request that cannot be carried out; the message is one plain sentence."""


@lru_cache(maxsize=48)
def _font(px: int, bold: bool) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """The label font at a pixel size: Noto Sans CJK, else DejaVu, else PIL's own."""
    for path, index in ((_CJK_FONTS[bold], 2), (_FALLBACK_FONT, 0)):
        try:
            return ImageFont.truetype(path, px, index=index)
        except OSError:
            continue
    return ImageFont.load_default(px)


# ---- Request validation ------------------------------------------------------
# A field spec is (kind, default, *limits); `_REQUIRED` as default means the field must be given.

_REQUIRED: Any = object()
_BOX, _POINT = ("box", _REQUIRED), ("point", _REQUIRED)
_ENHANCERS = {
    "brightness": ImageEnhance.Brightness, "contrast": ImageEnhance.Contrast,
    "saturation": ImageEnhance.Color, "sharpness": ImageEnhance.Sharpness,
}
_COMMON = {"color": ("color", PALETTE["red"]), "label": ("text", ""), "width": ("num", 1.0, 0.25, 4)}
_MARKS: dict[str, dict[str, tuple]] = {name: {**_COMMON, **fields} for name, fields in {
    **dict.fromkeys(("box", "ellipse"), {"box": _BOX, "dash": ("flag", False)}),
    "highlight": {"box": _BOX},
    **dict.fromkeys(("blur", "pixelate"), {"box": _BOX, "exact": ("flag", False)}),
    "arrow": {"from": _POINT, "to": _POINT},
    "line": {"from": _POINT, "to": _POINT, "dash": ("flag", False)},
    "point": {"at": _POINT, "n": ("int", None, 1, 99)},
    "text": {"at": _POINT, "text": ("text", _REQUIRED), "size": ("num", 1.0, 0.4, 4),
             "max_width": ("num", 400.0, 0, 1000), "style": ("choice", "dark", ("dark", "light")),
             "color": ("color", None)},
    "spotlight": {"box": ("box", None), "boxes": ("boxes", None), "outline": ("flag", True),
                  "color": ("color", PALETTE["white"])},
    "zoom": {"box": _BOX, "to": _BOX},
}.items()}
# A text mark is its own words and takes no tag: a `label` on one is its text (see _ALIASES).
del _MARKS["text"]["label"]
_OPS: dict[str, dict[str, tuple]] = {
    "crop": {"box": _BOX},
    "resize": {"width": ("int", None, 1, MAX_SIDE), "height": ("int", None, 1, MAX_SIDE),
               "scale": ("num", None, 0.05, 8)},
    "rotate": {"degrees": ("num", _REQUIRED, -3600, 3600)},
    "flip": {"axis": ("choice", _REQUIRED, ("horizontal", "vertical"))},
    "adjust": {**{name: ("num", None, 0, 4) for name in _ENHANCERS}, "gamma": ("num", None, 0.2, 5)},
    "auto": {"what": ("choice", _REQUIRED, ("contrast", "white_balance", "levels"))},
    "grayscale": {},
    "blur": {"radius": ("num", _REQUIRED, 0, 200), "box": ("box", None)},
    "sharpen": {"amount": ("num", 1.0, 0, 3)},
    "pad": {"px": ("int", _REQUIRED, 0, 512), "color": ("color", PALETTE["white"])},
    "round": {"radius": ("num", None, 0, MAX_SIDE)},
}


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


def _read(where: str, key: str, spec: tuple, raw: dict, warnings: list[str]) -> Any:
    """Check one field against its spec and return the cleaned value; errors name the field."""
    kind, default, *limits = spec
    value, good = raw.get(key), None
    if kind in ("num", "int"):
        lo, hi = limits
        need = f"a {'whole ' if kind == 'int' else ''}number from {lo:g} to {hi:g}"
        if key in _ENHANCERS:
            need += " (a multiplier: 1 leaves it unchanged, 1.15 is 15% more, 0.8 is 20% less)"
        if _is_number(value) and lo <= value <= hi and (kind == "num" or value == int(value)):
            good = int(value) if kind == "int" else float(value)
    elif kind in ("point", "box"):
        need = ("a point [x, y]" if kind == "point" else "a box [x1, y1, x2, y2]") + " with values from 0 to 1000"
        if isinstance(value, (list, tuple)) and any(_is_number(v) and v > 1000 + CLAMP_SLACK for v in value):
            need += " (thousandths of the picture's width and height, not pixels)"
        if (isinstance(value, (list, tuple)) and len(value) == (2 if kind == "point" else 4)
                and all(_is_number(v) and -CLAMP_SLACK <= v <= 1000 + CLAMP_SLACK for v in value)):
            if not all(0 <= v <= 1000 for v in value):
                warnings.append(f'{where}: "{key}" was outside 0-1000 and was clamped to the edge')
            good = tuple(min(max(float(v), 0.0), 1000.0) for v in value)
            if kind == "box":
                x1, y1, x2, y2 = good
                if x1 == x2 or y1 == y2:
                    raise AnnotateError(f'{where}: "{key}" has no area; x1 must differ from x2 and y1 from y2')
                good = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
    elif kind == "boxes":
        need = f"a list of 1 to {MAX_SPOT_BOXES} boxes [x1, y1, x2, y2]"
        if isinstance(value, (list, tuple)) and 1 <= len(value) <= MAX_SPOT_BOXES:
            good = [_read(where, key, _BOX, {key: box}, warnings) for box in value]
    elif kind == "color":
        need = f"one of {', '.join(PALETTE)} or #rrggbb"
        if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            good = (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
        elif isinstance(value, str):
            good = PALETTE.get(value.strip().lower()) or _COLOR_NAMES.get(value.strip().lower())
    elif kind == "text":
        need = f"a text of 1 to {MAX_TEXT} characters"
        if isinstance(value, str) and len(value) <= MAX_TEXT and (value.strip() or default is not _REQUIRED):
            good = value.replace("\r", "").replace("\t", " ").strip()
    elif kind == "choice":
        need = "one of " + ", ".join(f'"{option}"' for option in limits[0])
        good = value if isinstance(value, str) and value in limits[0] else None
    else:
        need = "true or false"
        good = value if isinstance(value, bool) else None
    if value is None:
        if default is _REQUIRED:
            raise AnnotateError(f'{where}: "{key}" is required and must be {need}')
        return default
    if good is None:
        raise AnnotateError(f'{where}: "{key}" must be {need}, got {repr(value)[:40]}')
    return good


# Names a request commonly uses for a field, by what it means (seen from models): taken as the field when this
# kind has the field, does not take the alias itself, and the field is not given. `px` is round's radius; `scale`
# and `font_size` are a text's size; `label`, `caption` and `content` on a text mark are its text, and `text` on any
# other mark is its tag.
_ALIASES = (("colour", "color"), ("scale", "size"), ("font_size", "size"), ("px", "radius"), ("dashed", "dash"),
            ("caption", "label"), ("caption", "text"), ("label", "text"), ("content", "text"), ("text", "label"),
            ("position", "at"), ("point", "at"), ("start", "from"), ("end", "to"))


def _aliased(kind: str, fields: dict[str, tuple], raw: dict) -> dict:
    out = dict(raw)
    for alias, name in _ALIASES:
        if alias in out and alias not in fields and name in fields and name not in out:
            out[name] = out.pop(alias)
    return out


# A mark's type from the fields it carries, most specific first.
_INFERRED = ((("from", "to"), "arrow"), (("at", "text"), "text"), (("at",), "point"), (("boxes",), "spotlight"), (("box",), "box"))
_INFERRED = tuple((name, set(fields)) for fields, name in _INFERRED)


def _check(group: str, key: str, table: dict[str, dict[str, tuple]], index: int, raw: Any,
           warnings: list[str]) -> dict[str, Any]:
    """Validate one mark or op and return it with every field present and cleaned."""
    where = f"{group}[{index}]"
    if not isinstance(raw, dict):
        raise AnnotateError(f'{where} must be an object with a "{key}" field')
    kind = raw.get(key)
    if kind is None and key == "type":
        # A mark without its type is still plain from its fields (seen: a box with dash and label but no type).
        kind = next((name for name, fields in _INFERRED if fields <= raw.keys()), None)
        if kind:
            warnings.append(f'{where}: no "type"; drew it as a {kind} from its fields')
            raw = {**raw, key: kind}
    if not isinstance(kind, str) or kind not in table:
        raise AnnotateError(f'{where}: unknown {key} {str(kind)[:40]!r}; allowed: {", ".join(table)}')
    where, fields = f"{where} ({kind})", table[kind]
    raw = _aliased(kind, fields, raw)
    # A field this kind does not take is left out and said, not refused: the tool's schema lists every field of
    # every kind, and a model that sends `dash` on an ellipse should get its picture, with a note, in one call.
    extra = sorted(str(k) for k in raw if k != key and k not in fields)
    if extra:
        warnings.append(f'{where}: ignored {", ".join(repr(name[:40]) for name in extra)}; this kind takes {", ".join(fields)}')
    item = {key: kind, **{name: _read(where, name, spec, raw, warnings) for name, spec in fields.items()}}
    if kind in ("arrow", "line") and item["from"] == item["to"]:
        raise AnnotateError(f'{where}: "from" and "to" are the same point')
    if kind == "spotlight":
        item["boxes"] = (item["boxes"] or []) + ([item["box"]] if item["box"] else [])
        if not item["boxes"]:
            raise AnnotateError(f'{where}: give "box" or "boxes" with the region(s) to keep bright')
    if kind == "resize" and sum(item[name] is not None for name in fields) != 1:
        raise AnnotateError(f'{where}: give exactly one of "width", "height" or "scale"')
    if kind == "adjust" and all(item[name] is None for name in fields):
        raise AnnotateError(f'{where}: give at least one of {", ".join(fields)}')
    return item


def _check_list(group: str, key: str, table: dict[str, dict[str, tuple]], items: Any, limit: int,
                warnings: list[str]) -> list[dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise AnnotateError(f"{group} must be a list")
    if len(items) > limit:
        raise AnnotateError(f"too many {group}: {len(items)} given, at most {limit} allowed")
    return [_check(group, key, table, index, raw, warnings) for index, raw in enumerate(items)]


# ---- Geometry and pixel helpers ----------------------------------------------

def _pixel_rect(box: Rect, size: tuple[int, int]) -> tuple[int, int, int, int]:
    """A normalized box as whole pixels, at least one pixel wide and high."""
    w, h = size
    x1, y1 = min(round(box[0] / 1000 * w), w - 1), min(round(box[1] / 1000 * h), h - 1)
    return (x1, y1, max(round(box[2] / 1000 * w), x1 + 1), max(round(box[3] / 1000 * h), y1 + 1))


def _grow(box: Rect, by: float) -> Rect:
    return (box[0] - by, box[1] - by, box[2] + by, box[3] + by)


def _overlap(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _luma(color: RGB) -> float:
    """Relative luminance, 0 (black) to 1 (white)."""
    r, g, b = ((c / 255) ** 2.2 for c in color)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _supersample(size: tuple[int, int]) -> int:
    """How much larger overlays are drawn before they are scaled down smoothly."""
    pixels = size[0] * size[1]
    return 3 if pixels <= 2_500_000 else 2 if pixels <= 10_000_000 else 1


def _rounded(draw: ImageDraw.ImageDraw, box: Sequence[float], radius: float, **style: Any) -> None:
    """Draw a rounded rectangle whose far edge is exclusive, in the whole numbers Pillow needs."""
    x1, y1, x2, y2 = (round(v) for v in box)
    x2, y2 = max(x2 - 1, x1), max(y2 - 1, y1)
    draw.rounded_rectangle((x1, y1, x2, y2), int(min(radius, (x2 - x1) / 2, (y2 - y1) / 2)), **style)


def _rounded_mask(size: tuple[int, int], boxes: Sequence[Rect], radii: Sequence[float]) -> Image.Image:
    """A smooth-edged L mask that is white inside the given rounded rectangles."""
    ss = _supersample(size)
    mask = Image.new("L", (size[0] * ss, size[1] * ss), 0)
    for box, radius in zip(boxes, radii):
        _rounded(ImageDraw.Draw(mask), [v * ss for v in box], radius * ss, fill=255)
    return mask.reduce(ss)


def _on_rgb(im: Image.Image, change: Callable[[Image.Image], Image.Image]) -> Image.Image:
    """Apply a colour change to the RGB part of an RGBA picture, keeping its alpha."""
    out = change(im.convert("RGB")).convert("RGBA")
    out.putalpha(im.getchannel("A"))
    return out


def _blur_rect(im: Image.Image, rect: tuple[int, int, int, int], radius: float, feather: float = 0.0) -> None:
    """Gaussian-blur one pixel rectangle in place; `feather` softens and rounds its edge."""
    x1, y1, x2, y2 = rect
    reach = math.ceil(3 * radius)
    outer = (max(x1 - reach, 0), max(y1 - reach, 0), min(x2 + reach, im.width), min(y2 + reach, im.height))
    soft = im.crop(outer).filter(ImageFilter.GaussianBlur(radius))
    soft = soft.crop((x1 - outer[0], y1 - outer[1], x2 - outer[0], y2 - outer[1]))
    mask = None
    feather = min(feather, (min(soft.size) - 1) / 4)
    if feather >= 0.5:
        mask = Image.new("L", soft.size, 0)
        far = 4 * feather + max(soft.size)  # sides that lie on the picture edge get no soft border
        inner = (feather if x1 else -far, feather if y1 else -far,
                 soft.width - feather if x2 < im.width else far, soft.height - feather if y2 < im.height else far)
        _rounded(ImageDraw.Draw(mask), inner, 2 * feather, fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(feather / 2))
    im.paste(soft, (x1, y1), mask)


def _pixelate_rect(im: Image.Image, rect: tuple[int, int, int, int], block: float) -> None:
    """Replace one pixel rectangle with a mosaic of `block`-sized squares, in place."""
    region = im.crop(rect)
    small = (max(1, round(region.width / block)), max(1, round(region.height / block)))
    im.paste(region.resize(small, Image.Resampling.BOX).resize(region.size, Image.Resampling.NEAREST), rect[:2])


# ---- Loading and saving ------------------------------------------------------

def _load(src: str | os.PathLike) -> Image.Image:
    """Open a picture as upright RGBA with no metadata; refuse oversized input."""
    path = os.fspath(src)
    try:
        if os.path.getsize(path) > MAX_BYTES:
            raise AnnotateError(f"the picture file is larger than {MAX_BYTES // 2**20} MB")
        with Image.open(path, formats=("PNG", "JPEG", "WEBP", "GIF")) as opened:
            if opened.width * opened.height > MAX_PIXELS:
                raise AnnotateError(f"the picture has more than {MAX_PIXELS // 10**6} megapixels")
            im = ImageOps.exif_transpose(opened)
            if im.mode.startswith("I"):  # 16- and 32-bit greys: keep the top eight bits
                im = im.point(lambda v: v * (1 / 256)).convert("L")
            keeps_alpha = im.mode in ("RGBA", "LA", "PA", "P", "L") or "transparency" in im.info
            im = im.convert("RGBA") if keeps_alpha else im.convert("RGB").convert("RGBA")
    except AnnotateError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise AnnotateError(f"cannot open {path!r} as a PNG, JPEG, WebP or GIF picture") from exc
    im.info.clear()
    return im


def _out_format(out: str | os.PathLike) -> str:
    """The output format for a path, after checking that it can be written there."""
    path = os.fspath(out)
    ext = os.path.splitext(path)[1].lower()
    if ext not in _FORMATS:
        raise AnnotateError(f'the output name must end in {", ".join(_FORMATS)}, got {os.path.basename(path)!r}')
    if not os.path.isdir(os.path.dirname(os.path.realpath(path))):
        raise AnnotateError(f"the output folder does not exist: {os.path.dirname(path)!r}")
    return _FORMATS[ext]


def _save(im: Image.Image, out: str | os.PathLike, fmt: str) -> None:
    """Write the picture atomically: a temp file beside the target, then a rename."""
    path = os.path.realpath(out)
    alpha = im.getchannel("A")
    if fmt == "JPEG" or alpha.getextrema()[0] == 255:
        flat = Image.new("RGB", im.size, _WHITE)
        flat.paste(im, mask=alpha)
        im = flat
    tmp = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.{secrets.token_hex(6)}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), "wb") as handle:
            im.save(handle, format=fmt, **_SAVE_OPTIONS[fmt])
            handle.flush()
            os.fsync(handle.fileno())
        if os.path.exists(path):
            os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
        os.replace(tmp, path)
    except BaseException as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        if isinstance(exc, OSError):
            raise AnnotateError(f"cannot write the picture to {path!r}: {exc.strerror or exc}") from exc
        raise


# ---- Audit: what an edge cuts through, what a label covers -------------------
# Positions read off the ruler grid come out a little off (seen: a box 60 px left of the encoder it named, cutting
# "Positional Encoding" in two; a label over the diagram's own words; a capture missing its top line; each called
# correct by the model that drew it). On plain ground (a diagram, a page, a chart) this is visible in the pixels: a
# box's outline lying on what is drawn, or a crop line with drawing on both sides of it, over more rows than a line
# crossing it is thick, cuts through something. A photo has no plain ground and is not judged.

def _flat(im: Image.Image) -> Image.Image:
    """The picture as RGB, see-through parts on its own ground: they are nothing drawn (seen: a picture's rounded
    corners, flattened on white over a red ground, taken for something cut off at its sides)."""
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        rgba = im.convert("RGBA")
        ground = _ground(Image.alpha_composite(Image.new("RGBA", im.size, (*_WHITE, 255)), rgba).convert("RGB"))[0]
        return Image.alpha_composite(Image.new("RGBA", im.size, (*ground, 255)), rgba).convert("RGB")
    return im.convert("RGB")


def _ground(rgb: Image.Image) -> tuple[RGB, float]:
    """The commonest colour and the share of the picture near it (within a step of 16 per channel), read from at most
    64k pixels. The colour itself, not its step's middle: on white, a step's middle (248) left a pale box fill
    (213, 232, 212) under INK."""
    small = rgb
    if rgb.width * rgb.height > 65_536:
        scale = math.sqrt(65_536 / (rgb.width * rgb.height))
        small = rgb.resize((max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale))), Image.Resampling.NEAREST)
    count, step = max(small.point(lambda v: v // 16).getcolors(small.width * small.height))
    color = max((n, c) for n, c in small.getcolors(small.width * small.height) if tuple(v // 16 for v in c) == step)[1]
    return color, count / (small.width * small.height)


def _drawn(rgb: Image.Image, ground: RGB) -> Image.Image:
    """An L mask of what is drawn on the ground: 255 where a pixel differs from it by more than INK."""
    r, g, b = ImageChops.difference(rgb, Image.new("RGB", rgb.size, ground)).split()
    return ImageChops.add(ImageChops.add(r, g), b).point(lambda v: 255 if v > INK else 0)


def _letter_space(size: tuple[int, int]) -> tuple[int, int]:
    """(gap, thin): a letter space at this size (as in _snapped), and the thickness of a line crossing an edge. Not
    read from the picture's own strokes: a wider "thin" lets a walk stop between two letters, and a picture that is
    mostly one fill reads as one wide stroke (tried 2026-11-23). An enlarged picture's blurred lines count as shapes."""
    return max(6, round(min(size) * 0.008)), max(3, round(min(size) * 0.004))


def _shifted(image: Image.Image, dx: int, dy: int) -> Image.Image:
    out = Image.new("L", image.size, 0)
    out.paste(image, (dx, dy))
    return out


def _any_within(mask: Image.Image, n: int, dx: int) -> Image.Image:
    """255 at x where `mask` is drawn somewhere 1..n pixels away, at x - dx * k (dx = 1: on the left)."""
    out, have = _shifted(mask, dx, 0), 1
    while have < n:  # doubling: n moves in log2(n) steps
        step = min(have, n - have)
        out, have = ImageChops.lighter(out, _shifted(out, dx * step, 0)), have + step
    return out


def _thick(image: Image.Image, thin: int) -> Image.Image:
    """255 where `image` starts a run down a column longer than `thin` (a line crossing is thinner)."""
    out, have = image, 0
    while have < thin:
        step = min(have + 1, thin - have)
        out, have = ImageChops.darker(out, _shifted(out, 0, -step)), have + step
    return out


def _cuts(mask: Image.Image, gap: int, thin: int) -> Image.Image:
    """Where a vertical edge through each column cuts what is drawn: drawing within `gap` on both sides of it."""
    return _thick(ImageChops.darker(_any_within(mask, gap, 1), _any_within(mask, gap, -1)), thin)


def _near(mask: Image.Image, clear: int, thin: int) -> Image.Image:
    """Where a vertical edge through each column would touch what is drawn: drawing within `clear` of it."""
    return _thick(ImageChops.lighter(mask, ImageChops.lighter(_any_within(mask, clear, 1), _any_within(mask, clear, -1))), thin)


def _runs(column: Image.Image, thin: int, offset: int) -> list[tuple[int, int]]:
    """The stretches of a one-pixel column of _thick output, as (start, end) from `offset`."""
    return [(offset + run.start, offset + run.stop + thin) for run in _true_runs([value > 0 for value in column.getdata()])]


def _edge(rgb: Image.Image, at: int, span: tuple[int, int], vertical: bool, outward: int, gap: int, thin: int,
          clear: int, stroke: int | None = None, band: int = 1) -> tuple[list[tuple[int, int]], int | None]:
    """Whether a straight edge at `at` (a column when `vertical`, else a row) along `span` cuts what is drawn: the
    stretches it cuts, and the nearest place moving `outward` (+1 or -1) where it would stand on plain ground (nothing
    drawn within `clear` of it but lines crossing it); the picture's edge when the drawing runs into it, None when
    there is no such place within EDGE_REACH. A box's outline (`stroke`: its half-width) cuts where it would lie on
    what is drawn; a crop line, where drawing runs across it (within a letter space on both sides). An outline beside
    the drawing, close but not on it, is fine: snug around a block is how a box is meant (seen: an edge running in a
    gap narrower than a letter space was called a cut, and its "fix" swallowed the input stack below the block).
    `band`: the plain ground must run on that far past the place (leaving something out: a space between two words is
    plain for a few pixels, and an edge stopped there splits the label)."""
    limit = rgb.width if vertical else rgb.height
    a, b = max(0, span[0]), min(rgb.height if vertical else rgb.width, span[1])
    if b - a < 2 or not 0 < at < limit:
        return [], None

    def strip(lo: int, hi: int) -> Image.Image:
        """The picture from lo to hi across the edge, along its span, turned so the edge runs down a column."""
        part = rgb.crop((lo, a, hi, b) if vertical else (a, lo, b, hi))
        return part if vertical else part.transpose(Image.Transpose.TRANSPOSE)

    reach = round(EDGE_REACH * limit)
    ground = _ground(strip(max(0, at - reach), min(limit, at + reach + 1)))[0]
    side = max(gap, stroke or 0)
    lo = max(0, at - side - 1)
    small = _drawn(strip(lo, min(limit, at + side + 2)), ground)
    cut = _near(small, stroke, thin) if stroke else _cuts(small, gap, thin)
    stretches = _runs(cut.crop((at - lo, 0, at - lo + 1, cut.height)), thin, a)
    if not stretches:
        return [], None
    end = at + outward * reach
    lo, hi = max(0, min(at, end) - gap - clear - band - 1), min(limit, max(at, end) + gap + clear + band + 2)
    mask = _drawn(strip(lo, hi), ground)
    cuts, near = (None if stroke else _cuts(mask, gap, thin)), _near(mask, clear, thin)
    column = lambda image, p: image.crop((p - lo, 0, p - lo + 1, image.height)).getbbox()  # noqa: E731
    plain = lambda p: lo <= p < hi and not column(near, p) and not (cuts and column(cuts, p))  # noqa: E731
    for p in range(at, end + outward, outward):
        if not 0 <= p < limit:
            return stretches, 0 if outward < 0 else limit  # it runs into the picture's edge: take it in up to there
        if plain(p) and all(plain(p + outward * k) for k in range(1, band) if 0 <= p + outward * k < limit):
            return stretches, p
    return stretches, None


def _border_cuts(rgb: Image.Image, gap: int, thin: int, sides: dict[str, tuple[int, int]] | None = None) -> dict[str, list[tuple[int, int]]]:
    """The picture's own sides that cut through what is drawn, with the stretches along each: several strokes running
    into the side close together (a word), or one wide one (a shape). A line that crosses it, or a frame along it, is
    not a cut. `sides` limits the check to those sides, each along a span."""
    mask = _drawn(rgb, _ground(rgb)[0])
    w, h = rgb.size
    found = {}
    for side, span in (sides or {"top": (0, w), "bottom": (0, w), "left": (0, h), "right": (0, h)}).items():
        a, b = max(0, span[0]), min(w if side in ("top", "bottom") else h, span[1])
        if b - a < 2:
            continue
        band = {"top": (a, 0, b, 3), "bottom": (a, h - 3, b, h), "left": (0, a, 3, b), "right": (w - 3, a, w, b)}[side]
        strip = mask.crop(band)
        if side in ("left", "right"):
            strip = strip.transpose(Image.Transpose.TRANSPOSE)
        # Drawn in all three outermost rows: a stroke that runs into the side, not one that ends just short of it.
        touching = [v >= 250 for v in strip.resize((strip.width, 1), Image.Resampling.BOX).getdata()]
        if sum(touching) >= 0.7 * len(touching):
            continue  # a frame or a bar along the side
        strokes = [(s.start, s.stop) for s in _true_runs(touching)]
        groups: list[list[tuple[int, int]]] = []
        for stroke in strokes:  # a word's strokes lie within a few letter spaces of each other; lines crossing, apart
            if groups and stroke[0] - groups[-1][-1][1] <= 3 * gap:
                groups[-1].append(stroke)
            else:
                groups.append([stroke])
        cut = [(a + group[0][0], a + group[-1][1]) for group in groups
               if len(group) >= 3 or sum(e - s for s, e in group) >= 2 * gap]
        if cut:
            found[side] = cut
    return found


def _true_runs(values: Sequence[bool]) -> list[range]:
    runs, start = [], None
    for i, value in enumerate([*values, False]):
        if value and start is None:
            start = i
        elif not value and start is not None:
            runs.append(range(start, i))
            start = None
    return runs


def _along(stretches: list[tuple[int, int]], side: str, size: tuple[int, int]) -> str:
    """Where along a side the stretches are, in 0-1000: "at 560-610 and 820-850 of 1000 down"."""
    length = size[1] if side in ("left", "right") else size[0]
    merged: list[list[int]] = []
    for s, e in stretches:
        s, e = round(s * 1000 / length), min(1000, round(e * 1000 / length))
        if merged and s - merged[-1][1] <= 15:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    shown = [f"{s}-{e}" for s, e in merged[:3]] + (["more"] if len(merged) > 3 else [])
    return "at " + (", ".join(shown[:-1]) + " and " + shown[-1] if len(shown) > 1 else shown[0]) + \
        f" of 1000 {'down' if side in ('left', 'right') else 'across'}"


def _moved_box(box: Sequence[float], side: str, to: int, size: tuple[int, int]) -> list[int]:
    """`box` in 0-1000 with one side moved to pixel `to`."""
    out = [round(v) for v in box]
    index = {"left": 0, "top": 1, "right": 2, "bottom": 3}[side]
    out[index] = round(to * 1000 / (size[0] if index % 2 == 0 else size[1]))
    return out


def _box_cuts(cv: "_Canvas", m: dict, pen: "_Pen") -> str | None:
    """Where a box's outline lies on what is drawn, with two boxes to choose from: the one that takes in what it lies
    on (each such edge moved out to the first plain line, snug) and the one that leaves it out (moved in past it, to
    plain ground a few letter spaces wide). Which is meant is the caller's to know: the nearest plain line either way
    was wrong both ways (seen: an edge moved in by 12 px split "Positional | Encoding"; an edge on the line between two
    blocks, moved out, took in the whole neighbouring block). None when it lies on nothing."""
    x1, y1, x2, y2 = (round(v) for v in cv.rect(m["box"]))
    gap, thin = _letter_space(cv.size)
    # The outline's own width, halo included, is what must lie on plain ground: no margin beyond it (seen: on a soft
    # picture, whose lines blur a few pixels wide, a margin left no plain row between a block and the "+" under it).
    stroke = clear = max(1, round(pen.w / 2 + pen.edge))
    given = [round(v) for v in m["box"]]
    cut, stuck, take, leave = [], [], list(given), list(given)
    sides = (("left", x1, (y1, y2), x2), ("right", x2, (y1, y2), x1), ("top", y1, (x1, x2), y2), ("bottom", y2, (x1, x2), y1))
    for name, at, span, other in sides:
        vertical, outward = name in ("left", "right"), -1 if name in ("left", "top") else 1
        stretches, out = _edge(cv.rgb, at, span, vertical, outward, gap, thin, clear, stroke)
        if not stretches:
            continue
        cut.append(f"its {name} edge ({_along(stretches, name, cv.size)})")
        inward = _edge(cv.rgb, at, span, vertical, -outward, gap, thin, clear, stroke, band=3 * gap)[1]
        if inward is not None and (inward - other) * outward >= 2 * clear + 8:  # still inside, not closed up
            leave = _moved_box(leave, name, inward, cv.size)
        if out is None:
            stuck.append(name)
        else:
            take = _moved_box(take, name, out, cv.size)
    if not cut:
        return None
    one = len(cut) == 1
    said = f"{' and '.join(cut)} run{'s' if one else ''} over what is drawn"
    options = [f'to take in what {"it lies" if one else "they lie"} on, use "box": {take}' if take != given else "",
               f'to leave it out, use "box": {leave}' if leave != given else ""]
    said += "".join(f"; {option}" for option in options if option)
    if stuck:
        said += f"; the drawing runs on past the {' and '.join(stuck)} edge{'s' if len(stuck) > 1 else ''}: move {'it' if len(stuck) == 1 else 'them'} onto plain ground"
    return said


def _tag_note(cv: "_Canvas", m: dict, pen: "_Pen") -> str:
    """What to do about a tag (or note) that covers part of a plain picture."""
    x1, y1, x2, y2 = cv.last_tag
    w, h = x2 - x1, y2 - y1
    if m["type"] == "text":
        spot = cv.calm_near(w, h, ((x1 + x2) / 2, (y1 + y2) / 2))
        where = f', "at": [{round((spot[0] - w / 2) * 1000 / cv.size[0])}, {round((spot[1] - h / 2) * 1000 / cv.size[1])}]' if spot else ""
        return f"it covers part of the picture; put it where the picture is plain{where}, or say it in the answer"
    if m["type"] == "arrow":
        # The tag goes beyond the arrow's tail: a tail moved so that its tag lands on calm ground near the old one.
        head = cv.point(m["to"])
        spot = cv.calm_near(w, h, ((x1 + x2) / 2, (y1 + y2) / 2))
        if spot:
            dx, dy = head[0] - spot[0], head[1] - spot[1]
            length = math.hypot(dx, dy) or 1.0
            ux, uy = dx / length, dy / length
            reach = min(w / 2 / abs(ux) if ux else math.inf, h / 2 / abs(uy) if uy else math.inf) + pen.w / 2 + 3 * pen.edge
            if length > reach + 6 * pen.w:
                tail = (spot[0] + ux * reach, spot[1] + uy * reach)
                return (f'its label covers part of the picture; start the arrow where there is room for it, "from": '
                        f"[{round(tail[0] * 1000 / cv.size[0])}, {round(tail[1] * 1000 / cv.size[1])}], or shorten the label")
    return "its label covers part of the picture (there was no plain spot beside it); shorten it, or say it in the answer"


def _border_notes(rgb: Image.Image, sides: dict[str, tuple[int, int]] | None = None) -> list[str]:
    """What the picture's own sides cut through, said (a plain picture only; see _border_cuts for `sides`)."""
    if _ground(rgb)[1] < PLAIN_GROUND:
        return []
    return [f"the picture's {side} edge cuts through what is drawn ({_along(cut, side, rgb.size)}): part of it may have been "
            "cut off when it was captured; if it came from a page, capture a little more there"
            for side, cut in _border_cuts(rgb, *_letter_space(rgb.size), sides).items()]


def picture_notes(src: str | os.PathLike) -> list[str]:
    """What a picture just brought in cuts off at its sides (seen: a capture missing its top line of text)."""
    return _border_notes(_flat(_load(src)))


# ---- Ops ---------------------------------------------------------------------

def _op_resize(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    w, h = im.size
    scale = o["scale"] or (o["width"] / w if o["width"] else o["height"] / h)
    if max(w, h) * scale > MAX_SIDE:  # also the limit for pictures that rotate or pad made larger
        scale = MAX_SIDE / max(w, h)
        warnings.append(f"the picture was limited to {MAX_SIDE} px on its long side")
    return im.resize((max(1, round(w * scale)), max(1, round(h * scale))), _LANCZOS)


def _op_rotate(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    """Rotate clockwise; quarter turns are exact, other angles grow a white canvas."""
    degrees = o["degrees"] % 360
    exact = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
    if degrees in exact:
        return im.transpose(exact[degrees])
    if degrees == 0:
        return im
    return im.rotate(-degrees, Image.Resampling.BICUBIC, expand=True, fillcolor=(*_WHITE, 255))


def _op_adjust(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    def change(rgb: Image.Image) -> Image.Image:
        for key, enhancer in _ENHANCERS.items():
            if o[key] is not None and o[key] != 1:
                rgb = enhancer(rgb).enhance(o[key])
        if o["gamma"] is not None and o["gamma"] != 1:  # above 1 brightens the mid-tones
            rgb = rgb.point([round(255 * (i / 255) ** (1 / o["gamma"])) for i in range(256)] * 3)
        return rgb
    return _on_rgb(im, change)


def _op_auto(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    def change(rgb: Image.Image) -> Image.Image:
        if o["what"] == "contrast":
            return ImageOps.autocontrast(rgb, cutoff=1, preserve_tone=True)
        if o["what"] == "levels":
            return ImageOps.autocontrast(rgb, cutoff=0.5)
        means = ImageStat.Stat(rgb).mean  # gray-world white balance: every channel brought to the common mean
        grey = sum(means) / 3
        gains = [min(2.0, max(0.5, grey / max(mean, 1.0))) for mean in means]
        return Image.merge("RGB", [band.point(lambda v, gain=gain: min(255, int(v * gain + 0.5))) for band, gain in zip(rgb.split(), gains)])
    return _on_rgb(im, change)


def _op_blur(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    radius = o["radius"] * min(im.size) / 1000
    _blur_rect(im, _pixel_rect(o["box"] or (0, 0, 1000, 1000), im.size), radius, feather=radius)
    return im


def _op_sharpen(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    mask = ImageFilter.UnsharpMask(radius=max(1.0, min(im.size) / 500), percent=round(100 * o["amount"]), threshold=2)
    return _on_rgb(im, lambda rgb: rgb.filter(mask))


def _op_round(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    # Pixels of the picture as it is at this op, as a person (and a model) says it: "60 px corners". Without a
    # radius, a twelfth of the short side; never more than half of it (a pill or a circle).
    radius = min(im.size) / 12 if o["radius"] is None else o["radius"]
    if radius > min(im.size) / 2:
        warnings.append(f'round: radius {radius:g} px is more than half the picture\'s short side; used {min(im.size) / 2:g}')
        radius = min(im.size) / 2
    mask = _rounded_mask(im.size, [(0, 0, *im.size)], [radius])
    im.putalpha(ImageChops.multiply(im.getchannel("A"), mask))
    return im


def _op_crop(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    """Crop to the box; on plain ground, say where an edge of it cuts through what is drawn, with the box that keeps
    that whole and the one that leaves it out (seen: a crop that cut a diagram's top line of text in half)."""
    rect = _pixel_rect(o["box"], im.size)
    rgb = _flat(im)
    if _ground(rgb)[1] >= PLAIN_GROUND:
        gap, thin = _letter_space(im.size)
        x1, y1, x2, y2 = rect
        for name, at, span in (("left", x1, (y1, y2)), ("right", x2, (y1, y2)), ("top", y1, (x1, x2)), ("bottom", y2, (x1, x2))):
            vertical, outward = name in ("left", "right"), -1 if name in ("left", "top") else 1
            if not 0 < at < (im.width if vertical else im.height):
                warnings += _border_notes(rgb, {name: span})
                continue
            stretches, out = _edge(rgb, at, span, vertical, outward, gap, thin, gap // 2)
            if not stretches:
                continue
            inward = _edge(rgb, at, span, vertical, -outward, gap, thin, gap // 2, band=3 * gap)[1]
            options = [f'to {what} use "box": {_moved_box(o["box"], name, to, im.size)}'
                       for what, to in (("keep that whole", out), ("leave it out", inward)) if to is not None]
            warnings.append(f"crop: its {name} edge cuts through what is drawn ({_along(stretches, name, im.size)})"
                            + ("; " + ", ".join(options) if options else "; move it to where the picture is plain"))
    return im.crop(rect)


_RUN_OP: dict[str, Callable[[Image.Image, dict, list[str]], Image.Image]] = {
    "crop": _op_crop,
    "resize": _op_resize,
    "rotate": _op_rotate,
    "flip": lambda im, o, w: im.transpose(
        Image.Transpose.FLIP_LEFT_RIGHT if o["axis"] == "horizontal" else Image.Transpose.FLIP_TOP_BOTTOM),
    "adjust": _op_adjust,
    "auto": _op_auto,
    "grayscale": lambda im, o, w: _on_rgb(im, lambda rgb: ImageOps.grayscale(rgb).convert("RGB")),
    "blur": _op_blur,
    "sharpen": _op_sharpen,
    "pad": lambda im, o, w: ImageOps.expand(im, o["px"], (*o["color"], 255)),
    "round": _op_round,
}


def _apply_op(im: Image.Image, o: dict, warnings: list[str]) -> Image.Image:
    out = _RUN_OP[o["op"]](im, o, warnings)
    if max(out.size) > max(MAX_SIDE, *im.size):  # rotate and pad may grow the picture
        out = _op_resize(out, {"scale": 1.0}, warnings)
    return out


# ---- Canvas: a supersampled overlay with drawing helpers in picture pixels ---

@dataclass(frozen=True)
class _Pen:
    """How one mark is stroked: colour, stroke width, halo width and colour, text ink."""
    color: RGB
    w: float
    edge: float
    halo: RGBA
    ink: RGB


class _Canvas:
    """A transparent overlay drawn larger than the picture and scaled down smoothly.

    Every method takes coordinates and sizes in final picture pixels.
    """

    def __init__(self, base: Image.Image) -> None:
        self.base = base
        self.size = base.size
        self.unit = min(base.size)
        self.stroke = max(3, round(self.unit / 220))
        self.font_px = max(14.0, self.unit / 38)
        self.ss = _supersample(base.size)
        self.im = Image.new("RGBA", (base.width * self.ss, base.height * self.ss), (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.im)
        self.placed: list[Rect] = []
        self.last_plate: Rect | None = None
        self.rgb = _flat(base)
        # Plain ground (a diagram, a page, a chart): what a mark cuts or a label covers can be seen and is said.
        self.plain = _ground(self.rgb)[1] >= PLAIN_GROUND
        self.last_tag: Rect | None = None  # where the last tag or note went, when it covers detail

    def point(self, at: Point) -> Point:
        return (at[0] / 1000 * self.size[0], at[1] / 1000 * self.size[1])

    def rect(self, box: Rect) -> Rect:
        return (*self.point(box[:2]), *self.point(box[2:]))

    def pen(self, m: dict) -> _Pen:
        color = m["color"] or PALETTE["red"]
        w = self.stroke * m["width"]
        halo = (*_DARK, 225) if _luma(color) > 0.6 else (*_WHITE, 235)
        return _Pen(color, w, max(1.0, 0.26 * w), halo, _DARK if _luma(color) > 0.45 else _WHITE)

    def _scaled(self, values: Sequence[float]) -> list[float]:
        return [v * self.ss for v in values]

    def _oval(self, box: Rect, **style: Any) -> None:
        x1, y1, x2, y2 = (round(v) for v in self._scaled(box))
        self.draw.ellipse((x1, y1, max(x2 - 1, x1), max(y2 - 1, y1)), **style)

    def dot(self, at: Point, radius: float, fill: tuple) -> None:
        self._oval(_grow((*at, *at), radius), fill=fill)

    def line(self, a: Point, b: Point, width: float, fill: tuple, caps: bool = True) -> None:
        self.draw.line(self._scaled((*a, *b)), fill=fill, width=max(1, round(width * self.ss)))
        if caps:
            self.dot(a, width / 2, fill)
            self.dot(b, width / 2, fill)

    def polygon(self, points: Sequence[Point], fill: tuple, grow: float = 0.0) -> None:
        """A filled polygon, optionally fattened by `grow` with round corners."""
        self.draw.polygon([tuple(self._scaled(p)) for p in points], fill=fill)
        if grow:
            for a, b in zip(points, (*points[1:], points[0])):
                self.line(a, b, 2 * grow, fill)

    def plate(self, box: Rect, radius: float, fill: tuple) -> None:
        _rounded(self.draw, self._scaled(box), radius * self.ss, fill=fill)

    def outline(self, box: Rect, radius: float, width: float, fill: tuple, oval: bool = False) -> None:
        """A rounded-rectangle (or ellipse) outline of `width`, centred on the box edge."""
        outer, px = _grow(box, width / 2), max(1, round(width * self.ss))
        if oval:
            self._oval(outer, outline=fill, width=px)
        else:
            _rounded(self.draw, self._scaled(outer), (radius + width / 2) * self.ss, outline=fill, width=px)

    def ring(self, box: Rect, radius: float, pen: _Pen, oval: bool = False) -> None:
        """A mark outline: a thin contrasting halo first, then the colour."""
        self.outline(box, radius, pen.w + 2 * pen.edge, pen.halo, oval)
        self.outline(box, radius, pen.w, pen.color, oval)

    def glass(self, box: Rect, radius: float, fill: RGBA, outline: RGBA | None = None,
              width: float = 0.0, blur: float = 0.0) -> None:
        """Blend a translucent (optionally blurred) rounded rectangle over what is drawn."""
        ss, reach = self.ss, math.ceil(3 * blur * self.ss) + 2
        bx1, by1, bx2, by2 = (round(v) for v in self._scaled(box))
        x1, y1 = max(bx1 - reach, 0), max(by1 - reach, 0)
        x2, y2 = min(bx2 + reach, self.im.width), min(by2 + reach, self.im.height)
        if x2 <= x1 or y2 <= y1:
            return
        patch = Image.new("RGBA", (x2 - x1, y2 - y1), (*fill[:3], 0))
        _rounded(ImageDraw.Draw(patch), (bx1 - x1, by1 - y1, bx2 - x1, by2 - y1), radius * ss,
                 fill=fill, outline=outline, width=max(1, round(width * ss)))
        if blur:
            patch = patch.filter(ImageFilter.GaussianBlur(blur * ss))
        self.im.alpha_composite(patch, (x1, y1))

    def paste(self, picture: Image.Image, box: Rect) -> None:
        """Put an opaque picture into the overlay, scaled to fill `box`."""
        x1, y1, x2, y2 = (round(v) for v in self._scaled(box))
        self.im.paste(picture.resize((max(1, x2 - x1), max(1, y2 - y1)), _LANCZOS), (x1, y1))

    def text_width(self, text: str, px: float, bold: bool) -> float:
        return _font(round(px * self.ss), bold).getlength(text) / self.ss

    def text(self, at: Point, text: str, px: float, bold: bool, fill: tuple, anchor: str = "ls") -> None:
        self.draw.text(self._scaled(at), text, font=_font(round(px * self.ss), bold), fill=fill, anchor=anchor)

    def covers_marks(self, box: Rect) -> bool:
        """True when `box` would sit on a reserved spot or on something already drawn."""
        inner = [round(v * self.ss) for v in _grow(box, -2)]
        drawn = self.im.crop(inner).getchannel("A").getextrema()[1] > 128  # shadows and fills do not count
        return drawn or any(_overlap(box, other) for other in self.placed)

    def covers_detail(self, box: Rect) -> bool:
        """True when the picture under any part of `box` has edges or text that a tag would hide. Judged square by
        square: a tag half on empty ground and half on a word would average out as calm (seen: a label over a
        diagram's "Feed-Forward Network", taken for calm ground)."""
        x1, y1, x2, y2 = (round(v) for v in box)
        x1, y1, x2, y2 = max(x1, 0), max(y1, 0), min(x2, self.size[0]), min(y2, self.size[1])
        if x2 - x1 < 2 or y2 - y1 < 2:
            return False  # a tag larger than a tiny picture: nothing under it to judge
        side = max(8, min(x2 - x1, y2 - y1))
        grey = self.base.crop((x1, y1, x2, y2)).convert("L")
        for tx in range(0, x2 - x1, side):
            for ty in range(0, y2 - y1, side):
                tile = grey.crop((tx, ty, min(tx + side, x2 - x1), min(ty + side, y2 - y1)))
                w, h = tile.size
                if min(w, h) < 2:
                    continue
                # The mean grey-level step to the next pixel, down plus across: the picture against itself moved by one.
                down = ImageStat.Stat(ImageChops.difference(tile.crop((0, 1, w, h)), tile.crop((0, 0, w, h - 1)))).mean[0]
                across = ImageStat.Stat(ImageChops.difference(tile.crop((1, 0, w, h)), tile.crop((0, 0, w - 1, h)))).mean[0]
                if down + across > BUSY_DETAIL:
                    return True
        return False

    def place(self, w: float, h: float, spots: Sequence[Point]) -> Point:
        """Pick a spot for a w x h tag: inside the picture, off other marks, on calm ground, then where it was asked
        for (a spot pushed back inside the picture counts as moved). Calm ground comes before the asked-for spot: a
        tag beside its mark on empty ground reads as its own, one in place over the picture hides what it names."""
        margin = 2.0
        fitted = [(min(max(x, margin), max(self.size[0] - w - margin, margin)),
                   min(max(y, margin), max(self.size[1] - h - margin, margin))) for x, y in spots]

        def cost(i: int) -> tuple[bool, bool, bool, int]:
            (x, y), (fx, fy) = spots[i], fitted[i]
            box = (fx, fy, fx + w, fy + h)
            moved = abs(fx - x) + abs(fy - y) > margin + 0.5
            return (self.covers_marks(box), self.covers_detail(box), moved, i)

        costs = [cost(i) for i in range(len(spots))]
        best = min(range(len(spots)), key=costs.__getitem__)
        x, y = fitted[best]
        self.placed.append((x, y, x + w, y + h))
        self.last_tag = (x, y, x + w, y + h) if self.plain and costs[best][1] else None
        return (x, y)

    def calm_near(self, w: float, h: float, at: Point) -> Point | None:
        """The centre of the nearest w x h spot around `at` that is off other marks and on calm ground, within a
        third of the picture's long side; None when there is none."""
        step, reach = max(4.0, h / 2), max(self.size) / 3
        for ring in range(1, int(reach / step) + 1):
            count = min(32, max(8, round(2 * math.pi * ring)))
            for i in range(count):
                angle = 2 * math.pi * i / count
                cx, cy = at[0] + ring * step * math.cos(angle), at[1] + ring * step * math.sin(angle)
                box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
                if box[0] < 2 or box[1] < 2 or box[2] > self.size[0] - 2 or box[3] > self.size[1] - 2:
                    continue
                if not self.covers_detail(box) and not self.covers_marks(box):
                    return (cx, cy)
        return None

    def onto(self, picture: Image.Image) -> Image.Image:
        """Composite the overlay over an RGBA picture of the final size."""
        picture.alpha_composite(self.im.reduce(self.ss))  # exact area average: smooth edges, true colours
        return picture


# ---- Text layout: wrapping, tags and plates ----------------------------------

_CJK = "\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef"  # CJK, Hangul, full-width forms
_TOKEN = re.compile(rf"\s+|[{_CJK}]|[^\s{_CJK}]+")  # a space run, one CJK character, or a Latin word
_NO_LINE_START = frozenset("，。、；：！？）》」』】,.;:!?)]}")
_LINE_PITCH = 1.34  # line distance in font sizes
_CAP_MIDDLE = 0.36  # baseline to the optical middle of a line, in font sizes


def _wrap(text: str, width_of: Callable[[str], float], max_width: float) -> list[str]:
    """Break text into lines: Chinese per character, Latin per word, long words by letter."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        line = ""
        for token in _TOKEN.findall(paragraph):
            if width_of(line + token) <= max_width or (line and token in _NO_LINE_START):
                line += token
                continue
            if line.strip():
                lines.append(line.rstrip())
            line = token.lstrip()
            while len(line) > 1 and width_of(line) > max_width:
                cut = next((i for i in range(len(line) - 1, 0, -1) if width_of(line[:i]) <= max_width), 1)
                lines.append(line[:cut])
                line = line[cut:]
        lines.append(line.rstrip())
    return lines


def _measure(cv: _Canvas, text: str, px: float, bold: bool, max_width: float) -> tuple[list[str], float, float]:
    """Wrap a text for a plate and return its lines and the plate's width and height."""
    pad_x, pad_y = 0.5 * px, 0.3 * px
    lines = _wrap(text, lambda s: cv.text_width(s, px, bold), max(max_width - 2 * pad_x, 2 * px))
    width = max(cv.text_width(line, px, bold) for line in lines) + 2 * pad_x
    return lines, width, px * (1 + _LINE_PITCH * (len(lines) - 1)) + 2 * pad_y


def _write(cv: _Canvas, at: Point, lines: list[str], px: float, bold: bool, ink: tuple) -> None:
    """Write wrapped lines into a plate whose top-left corner is `at`."""
    for i, line in enumerate(lines):
        baseline = at[1] + px * (0.3 + 0.5 + _CAP_MIDDLE + _LINE_PITCH * i)
        cv.text((at[0] + 0.5 * px, baseline), line, px, bold, ink)


def _tag(cv: _Canvas, text: str, pen: _Pen, spots: Callable[[float, float], Sequence[Point]]) -> None:
    """Draw a label tag in the mark colour at the best of the offered spots."""
    if not text:
        return
    px = cv.font_px
    lines, w, h = _measure(cv, text, px, True, 0.6 * cv.size[0])
    x, y = cv.place(w, h, spots(w, h))
    cv.plate(_grow((x, y, x + w, y + h), pen.edge), 0.3 * px + pen.edge, pen.halo)
    cv.plate((x, y, x + w, y + h), 0.3 * px, pen.color)
    _write(cv, (x, y), lines, px, True, pen.ink)


def _corner_spots(box: Rect, pen: _Pen) -> Callable[[float, float], list[Point]]:
    """Tag spots for a box: above its top-left, inside it, below it, then the same on the right; then beside it,
    outside, level with its top, middle and bottom (seen: a box as tall as the picture, whose every spot above, inside
    and below lay on the diagram, with empty ground beside it)."""
    x1, y1, x2, y2 = _grow(box, pen.w / 2)
    gap, inset = pen.edge, pen.w + pen.edge
    return lambda w, h: [(x1, y1 - h - gap), (x1 + inset, y1 + inset), (x1, y2 + gap),
                         (x2 - w, y1 - h - gap), (x2 - w, y2 + gap), (x2 - w - inset, y1 + inset),
                         *[(x, y) for y in (y1, (y1 + y2 - h) / 2, y2 - h) for x in (x1 - w - gap, x2 + gap)]]


def _around_spots(box: Rect, gap: float, above_first: bool = False) -> Callable[[float, float], list[Point]]:
    """Tag spots beside a round shape, centred on it: right, left, below, above (or reversed)."""
    x1, y1, x2, y2 = _grow(box, gap)
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    order = -1 if above_first else 1
    return lambda w, h: [(x2, cy - h / 2), (x1 - w, cy - h / 2), (cx - w / 2, y2), (cx - w / 2, y1 - h)][::order]


def _line_spots(at: Point, along: Point, gap: float, beyond: bool) -> Callable[[float, float], list[Point]]:
    """Tag spots near a point of a line: past its end (if `beyond`), then on either side."""
    ux, uy = along

    def spots(w: float, h: float) -> list[Point]:
        reach = min(w / 2 / abs(ux) if ux else math.inf, h / 2 / abs(uy) if uy else math.inf) + gap
        aside = w / 2 * abs(uy) + h / 2 * abs(ux) + gap
        centres = [(at[0] - uy * aside, at[1] + ux * aside), (at[0] + uy * aside, at[1] - ux * aside)]
        if beyond:
            centres.insert(0, (at[0] + ux * reach, at[1] + uy * reach))
        return [(cx - w / 2, cy - h / 2) for cx, cy in centres]

    return spots


# ---- Marks -------------------------------------------------------------------

def _outline_path(box: Rect, radius: float, oval: bool) -> list[Point]:
    """Points along the centre of a mark's outline, closed, about one pixel apart."""
    x1, y1, x2, y2 = box
    if oval:
        cx, cy, rx, ry = (x1 + x2) / 2, (y1 + y2) / 2, (x2 - x1) / 2, (y2 - y1) / 2
        count = max(24, round(math.pi * (rx + ry)))
        return [(cx + rx * math.cos(2 * math.pi * i / count), cy + ry * math.sin(2 * math.pi * i / count)) for i in range(count + 1)]
    r = max(0.0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    points: list[Point] = []
    corners = ((x2 - r, y1 + r, -90), (x2 - r, y2 - r, 0), (x1 + r, y2 - r, 90), (x1 + r, y1 + r, 180))
    for cx, cy, start in corners:
        steps = max(1, round(r * math.pi / 2))
        points += [(cx + r * math.cos(math.radians(start + 90 * i / steps)), cy + r * math.sin(math.radians(start + 90 * i / steps)))
                   for i in range(steps + 1)]
    return points + [points[0]]


def _dashed_ring(cv: _Canvas, box: Rect, radius: float, pen: _Pen, oval: bool) -> None:
    """A mark outline in dashes of even length all the way round: halo first, then the colour."""
    path = _outline_path(box, radius, oval)
    lengths = [0.0]
    for a, b in zip(path, path[1:]):
        lengths.append(lengths[-1] + math.dist(a, b))
    total = lengths[-1]
    on = 2.6 * pen.w
    count = max(4, round(total / (5.8 * pen.w)))
    period = total / count

    def at(d: float) -> Point:
        i = min(range(1, len(lengths)), key=lambda k: (lengths[k] < d, lengths[k]))
        a, b, span = path[i - 1], path[i], lengths[i] - lengths[i - 1] or 1.0
        t = (d - lengths[i - 1]) / span
        return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)

    dashes = []
    for n in range(count):
        start = n * period
        marks = [start + on * k / 6 for k in range(7)]
        dashes.append([at(d) for d in marks])
    for extra, fill in ((pen.edge, pen.halo), (0.0, pen.color)):
        for dash in dashes:
            for a, b in zip(dash, dash[1:]):
                cv.line(a, b, pen.w + 2 * extra, fill)


def _draw_box(cv: _Canvas, m: dict, pen: _Pen) -> None:
    box = cv.rect(m["box"])
    radius = min(2.0 * pen.w, min(box[2] - box[0], box[3] - box[1]) / 3)
    if m["dash"]:
        _dashed_ring(cv, box, radius, pen, oval=False)
    else:
        cv.ring(box, radius, pen)
    _tag(cv, m["label"], pen, _corner_spots(box, pen))


def _draw_ellipse(cv: _Canvas, m: dict, pen: _Pen) -> None:
    box = cv.rect(m["box"])
    if m["dash"]:
        _dashed_ring(cv, box, 0, pen, oval=True)
    else:
        cv.ring(box, 0, pen, oval=True)
    _tag(cv, m["label"], pen, _around_spots(box, pen.w / 2 + 2 * pen.edge, above_first=True))


def _draw_line(cv: _Canvas, m: dict, pen: _Pen) -> None:
    a, b = cv.point(m["from"]), cv.point(m["to"])
    length = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    dashes = [(a, b)]
    if m["dash"]:
        on, step = 2.6 * pen.w, 5.8 * pen.w
        count = max(1, round((length + step - on) / step))
        step = (length - on) / (count - 1) if count > 1 else 0.0
        dashes = [((a[0] + ux * i * step, a[1] + uy * i * step),
                   (a[0] + ux * (i * step + on), a[1] + uy * (i * step + on))) for i in range(count)]
    for extra, fill in ((pen.edge, pen.halo), (0.0, pen.color)):
        for p, q in dashes:
            cv.line(p, q, pen.w + 2 * extra, fill)
    middle = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    _tag(cv, m["label"], pen, _line_spots(middle, (ux, uy), pen.w / 2 + 3 * pen.edge, beyond=False))


def _draw_arrow(cv: _Canvas, m: dict, pen: _Pen) -> None:
    a, b = cv.point(m["from"]), cv.point(m["to"])
    length = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    head = min(4.6 * pen.w, 0.6 * length)
    half = head * 0.46
    neck = (b[0] - ux * head, b[1] - uy * head)
    shaft_end = (neck[0] + ux * head * 0.2, neck[1] + uy * head * 0.2)
    triangle = [b, (neck[0] - uy * half, neck[1] + ux * half), (neck[0] + uy * half, neck[1] - ux * half)]
    for extra, fill in ((pen.edge, pen.halo), (0.0, pen.color)):
        cv.line(a, shaft_end, pen.w + 2 * extra, fill, caps=False)
        cv.dot(a, pen.w / 2 + extra, fill)
        cv.polygon(triangle, fill, grow=extra)
    _tag(cv, m["label"], pen, _line_spots(a, (-ux, -uy), pen.w / 2 + 3 * pen.edge, beyond=True))


def _pin_radius(cv: _Canvas, m: dict) -> float:
    return (0.62 * cv.font_px if m["n"] else 1.7 * cv.stroke) * m["width"]


def _draw_point(cv: _Canvas, m: dict, pen: _Pen) -> None:
    at, radius = cv.point(m["at"]), _pin_radius(cv, m)
    ring = max(1.5, 0.45 * cv.stroke)
    cv.dot(at, radius + ring + 1, (0, 0, 0, 70))
    cv.dot(at, radius + ring, pen.halo[:3])
    cv.dot(at, radius, pen.color)
    if m["n"]:
        px = radius * (1.25 if m["n"] < 10 else 1.02)
        cv.text((at[0], at[1] + _CAP_MIDDLE * px), str(m["n"]), px, True, pen.ink, anchor="ms")
    around = _grow((*at, *at), radius + ring)
    _tag(cv, m["label"], pen, _around_spots(around, 2 * pen.edge + 3))


def _draw_text(cv: _Canvas, m: dict, pen: _Pen) -> None:
    px = cv.font_px * m["size"]
    dark = m["style"] == "dark"
    lines, w, h = _measure(cv, m["text"], px, False, min(m["max_width"] / 1000, 1.0) * cv.size[0] - 4)
    x, y = cv.place(w, h, [cv.point(m["at"])])
    box = (x, y, x + w, y + h)
    cv.last_plate = box
    cv.plate(_grow(box, 1), 0.36 * px + 1, (*_WHITE, 70) if dark else (*_DARK, 70))
    cv.plate(box, 0.36 * px, (*_DARK, 232) if dark else (*_WHITE, 240))
    if m["color"]:
        cv.plate((x + 0.2 * px, y + 0.3 * px, x + 0.34 * px, y + h - 0.3 * px), 0.07 * px, m["color"])
    _write(cv, (x, y), lines, px, False, _WHITE if dark else _DARK)


def _draw_highlight(cv: _Canvas, m: dict, pen: _Pen) -> None:
    box = cv.rect(m["box"])
    radius = min(1.2 * pen.w, min(box[2] - box[0], box[3] - box[1]) / 4)
    cv.glass(box, radius, (*pen.color, 72), (*pen.color, 235), max(1.5, 0.4 * pen.w))
    _tag(cv, m["label"], pen, _corner_spots(box, pen))


def _draw_zoom(cv: _Canvas, m: dict, pen: _Pen) -> None:
    src, room = cv.rect(m["box"]), cv.rect(m["to"])
    crop = cv.base.crop(_pixel_rect(m["box"], cv.size))
    scale = min((room[2] - room[0]) / crop.width, (room[3] - room[1]) / crop.height)
    w, h = crop.width * scale, crop.height * scale
    x, y = (room[0] + room[2] - w) / 2, (room[1] + room[3] - h) / 2
    dst = (x, y, x + w, y + h)
    thin = _Pen(pen.color, max(1.5, 0.4 * pen.w), max(1.0, 0.2 * pen.w), pen.halo, pen.ink)
    border = max(3.0, 0.8 * pen.w)

    def crossing(corner: tuple[int, int]) -> bool:
        """True when the connector between this corner of both boxes runs through one of them."""
        i, j = corner
        steps = [(src[i] + (dst[i] - src[i]) * t / 24, src[j] + (dst[j] - src[j]) * t / 24) for t in range(1, 24)]
        return any(_overlap((x, y, x, y), _grow(box, -2)) for x, y in steps for box in (src, dst))

    corners = sorted(((0, 1), (2, 1), (0, 3), (2, 3)), key=crossing)[:2]
    cv.ring(src, min(pen.w, min(src[2] - src[0], src[3] - src[1]) / 4), thin)
    for extra, fill in ((thin.edge, thin.halo), (0.0, thin.color)):
        for i, j in corners:
            cv.line((src[i], src[j]), (dst[i], dst[j]), thin.w + 2 * extra, fill)
    cv.glass(_grow((dst[0], dst[1] + border, dst[2], dst[3] + border), border), 2 * border,
             (0, 0, 0, 120), blur=1.6 * border)
    cv.plate(_grow(dst, border + thin.w), 1.4 * border + thin.w, pen.color)
    cv.plate(_grow(dst, border), 1.4 * border, _WHITE)
    cv.paste(crop.convert("RGB"), dst)
    _tag(cv, m["label"], pen, _corner_spots(_grow(dst, border + thin.w - pen.w / 2), pen))


def _spotlight(cv: _Canvas, picture: Image.Image, spots: list[dict]) -> Image.Image:
    """Dim and slightly desaturate everything outside the union of the spotlight boxes."""
    regions = [(m, cv.rect(box)) for m in spots for box in m["boxes"]]
    radii = [min(max(8.0, 2.5 * cv.stroke), min(b[2] - b[0], b[3] - b[1]) / 4) for _, b in regions]
    mask = _rounded_mask(cv.size, [b for _, b in regions], radii)
    dimmed = _on_rgb(picture, lambda rgb: ImageEnhance.Brightness(ImageEnhance.Color(rgb).enhance(0.6)).enhance(0.45))
    picture = Image.composite(picture, dimmed, mask)
    for (m, box), radius in zip(regions, radii):
        if m["outline"]:
            cv.outline(box, radius, max(1.5, 0.4 * cv.stroke * m["width"]), (*m["color"], 215))
    for m in spots:
        pen = cv.pen(m)
        _tag(cv, m["label"], pen, _corner_spots(cv.rect(m["boxes"][0]), pen))
    return picture


_DRAW_MARK: dict[str, Callable[[_Canvas, dict, _Pen], None]] = {
    "box": _draw_box, "ellipse": _draw_ellipse, "arrow": _draw_arrow, "line": _draw_line,
    "point": _draw_point, "text": _draw_text, "highlight": _draw_highlight, "zoom": _draw_zoom,
}


def _snapped(im: Image.Image, rect: tuple[int, int, int, int]) -> tuple[tuple[int, int, int, int], dict[str, int]]:
    """A hiding box grown to the ends of the text it cuts through. A box placed a little off (seen: an email's first
    three characters left readable beside a pixelated field) must not leak what it was meant to hide. An edge grows
    only when it cuts through ink, only until a gap wider than a letter space, and at most a tenth of the picture; an
    edge that would run on further (a photo, not text on a plain field) stays where it was."""
    width, height = im.size
    px = im.convert("RGB").load()
    x1, y1, x2, y2 = rect
    ring = [px[x, y] for x in range(max(0, x1 - 4), min(width, x2 + 4), 2) for y in (max(0, y1 - 3), min(height - 1, y2 + 2))]
    ring += [px[x, y] for y in range(max(0, y1 - 4), min(height, y2 + 4), 2) for x in (max(0, x1 - 3), min(width - 1, x2 + 2))]
    if not ring:
        return rect, {}
    from collections import Counter
    bg = Counter((r // 16, g // 16, b // 16) for r, g, b in ring).most_common(1)[0][0]
    bg = tuple(16 * v + 8 for v in bg)

    def ink(x: int, y: int) -> bool:
        r, g, b = px[x, y]
        return abs(r - bg[0]) + abs(g - bg[1]) + abs(b - bg[2]) > 90

    gap = max(6, round(min(width, height) * 0.008))

    def reach(start: int, step: int, limit: int, inked, crossed) -> int:
        """How far ink runs on from `start` (the box's own edge line) in direction `step`; `start` when no strokes
        cross the edge, or when the ink is still running a tenth of the picture away."""
        beyond = start + step
        if not 0 <= beyond < limit or not crossed(start, beyond):
            return start
        last, run, at, cap = start, 0, beyond, round(limit * 0.1)
        while abs(at - start) <= cap:
            if not 0 <= at < limit:
                return last  # the text runs into the picture's edge: grow to it
            if inked(at):
                last, run = at, 0
            else:
                run += 1
                if run > gap:
                    return last
            at += step
        return start

    grown = {}
    for _ in range(2):
        # A line across the whole box (a field's border, a table rule) is not text: it would carry the box along it.
        xs, ys = range(x1, x2, 3), range(y1, y2, 3)
        lines = {y for y in range(y1, y2) if sum(ink(x, y) for x in xs) >= 0.9 * len(xs)}
        rules = {x for x in range(x1, x2) if sum(ink(x, y) for y in ys) >= 0.9 * len(ys)}
        band_rows = [y for y in range(y1, y2) if y not in lines]
        band_cols = [x for x in range(x1, x2) if x not in rules]
        column = lambda x: any(ink(x, y) for y in band_rows)
        row = lambda y: any(ink(x, y) for x in band_cols)
        # Text the edge cuts or stops short of has ink within a letter space on both sides of it, on the same lines
        # (seen: the edge fell between "li." and "ming", in the gap after the dot); a field's border beside a box
        # placed with room has ink on one side only.
        def across_x(a: int, b: int) -> bool:
            inside, outside = range(a, a - gap * (b - a), a - b), range(b, b + gap * (b - a), b - a)
            hits = sum(any(0 <= x < width and ink(x, y) for x in inside) and any(0 <= x < width and ink(x, y) for x in outside) for y in band_rows)
            return hits >= max(2, len(band_rows) // 40)

        def across_y(a: int, b: int) -> bool:
            inside, outside = range(a, a - gap * (b - a), a - b), range(b, b + gap * (b - a), b - a)
            hits = sum(any(0 <= y < height and ink(x, y) for y in inside) and any(0 <= y < height and ink(x, y) for y in outside) for x in band_cols)
            return hits >= max(2, len(band_cols) // 100)
        left, right = reach(x1, -1, width, column, across_x), reach(x2 - 1, 1, width, column, across_x)
        top, bottom = reach(y1, -1, height, row, across_y), reach(y2 - 1, 1, height, row, across_y)
        new = (max(0, left - 2) if left < x1 else x1, max(0, top - 2) if top < y1 else y1,
               min(width, right + 3) if right > x2 - 1 else x2, min(height, bottom + 3) if bottom > y2 - 1 else y2)
        for name, before, after in (("left", x1, new[0]), ("top", y1, new[1]), ("right", x2, new[2]), ("bottom", y2, new[3])):
            if after != before:
                grown[name] = grown.get(name, 0) + abs(after - before)
        if new == (x1, y1, x2, y2):
            break
        x1, y1, x2, y2 = new
    return (x1, y1, x2, y2), grown


def _draw_marks(im: Image.Image, marks: list[dict], warnings: list[str] | None = None) -> Image.Image:
    """Alter pixels (blur, pixelate), dim for spotlights, then draw the marks in order."""
    unit = min(im.size)
    for index, m in enumerate(marks):
        if m["type"] in ("blur", "pixelate"):
            rect = _pixel_rect(m["box"], im.size)
            if not m["exact"]:
                rect, grown = _snapped(im, rect)
                if grown and warnings is not None:
                    box = [round(rect[0] * 1000 / im.width), round(rect[1] * 1000 / im.height), round(rect[2] * 1000 / im.width), round(rect[3] * 1000 / im.height)]
                    warnings.append(f"marks[{index}] ({m['type']}): grown to the ends of the text its box cut through "
                                    f"({', '.join(f'{side} {amount} px' for side, amount in grown.items())}), now {box}")
            side = min(rect[2] - rect[0], rect[3] - rect[1])
            if m["type"] == "blur":
                _blur_rect(im, rect, max(unit / 60, side / 6), feather=max(1.0, unit / 400))
            else:
                _pixelate_rect(im, rect, max(8.0, unit / 70, side / 9))
    if not any(m["type"] == "spotlight" or m["type"] in _DRAW_MARK for m in marks):
        return im
    cv = _Canvas(im)
    for m in marks:
        if m["type"] == "point":
            cv.placed.append(_grow((*cv.point(m["at"]), *cv.point(m["at"])), _pin_radius(cv, m)))
    spots = [m for m in marks if m["type"] == "spotlight"]
    if spots:
        im = _spotlight(cv, im, spots)
    for index, m in enumerate(marks):
        name = f'marks[{index}] ({m["type"]}{" " + chr(34) + m["label"] + chr(34) if m.get("label") else ""})'
        if m["type"] == "box" and cv.plain and warnings is not None:
            cut = _box_cuts(cv, m, cv.pen(m))
            if cut:
                warnings.append(f"{name}: {cut}")
        cv.last_tag = None
        if m["type"] in _DRAW_MARK:
            _DRAW_MARK[m["type"]](cv, m, cv.pen(m))
        if cv.last_tag and warnings is not None:
            warnings.append(f"{name}: {_tag_note(cv, m, cv.pen(m))}")
        if m["type"] == "text" and warnings is not None and cv.last_plate:
            # A note big enough to hide part of the picture is an explanation that belongs in the answer.
            share = (cv.last_plate[2] - cv.last_plate[0]) * (cv.last_plate[3] - cv.last_plate[1]) / (im.width * im.height)
            if share > NOTE_SHARE:
                warnings.append(f"marks[{index}] (text): this note covers {share:.0%} of the picture; keep notes to a few words "
                                "(a label, a number) and put the explanation in the answer")
            cv.last_plate = None
    return cv.onto(im)


# ---- Guide -------------------------------------------------------------------

def _draw_guide(im: Image.Image) -> Image.Image:
    """Overlay a 0-1000 grid with numbers along the top and left edges."""
    cv = _Canvas(im)
    w, h = im.size
    thin = max(1, round(cv.unit / 700))
    px = max(11.0, cv.unit / 50)
    ticks = [(u, min(round(u / 1000 * w), w - thin) + thin / 2, min(round(u / 1000 * h), h - thin) + thin / 2)
             for u in range(0, 1001, 100)]
    strokes = ((3 * thin, (0, 0, 0, 95), (0, 0, 0, 170)), (thin, (*_WHITE, 175), (*_WHITE, 255)))
    for width, minor, major in strokes:  # a dark stroke under a light one reads on any background
        for u, x, y in ticks:
            fill = major if u % 500 == 0 else minor
            cv.line((x, 0), (x, h), width, fill, caps=False)
            cv.line((0, y), (w, y), width, fill, caps=False)
    plate_h = 1.3 * px
    last_x, last_y = -math.inf, plate_h + 1
    for u, x, y in ticks:
        plate_w = cv.text_width(str(u), px, True) + 0.6 * px
        left = min(max(x - plate_w / 2, 1), w - plate_w - 1)
        top = min(max(y - plate_h / 2, 1), h - plate_h - 1)
        spots = []
        if left >= last_x + 2:
            spots.append((left, 1.0))
            last_x = left + plate_w
        if u and top >= last_y + 2:
            spots.append((1.0, top))
            last_y = top + plate_h
        for sx, sy in spots:
            cv.plate((sx, sy, sx + plate_w, sy + plate_h), 0.25 * px, (*_DARK, 225))
            cv.text((sx + plate_w / 2, sy + plate_h / 2 + _CAP_MIDDLE * px), str(u), px, True, _WHITE, anchor="ms")
    return cv.onto(im)


# ---- Entry point -------------------------------------------------------------

def annotate(src: str | os.PathLike, out: str | os.PathLike, *, ops: list[dict] | None = None,
             marks: list[dict] | None = None, guide: bool = False) -> dict:
    """Retouch `src` with `ops`, draw `marks` on it and write the result to `out`.

    Everything is checked before any pixel work; nothing is written when a
    request is refused. Returns the final size, the output path, the number of
    marks and ops, and warnings (for example clamped coordinates).
    """
    warnings: list[str] = []
    fmt = _out_format(out)
    op_list = _check_list("ops", "op", _OPS, ops, MAX_OPS, warnings)
    mark_list = _check_list("marks", "type", _MARKS, marks, MAX_MARKS, warnings)
    im = _load(src)
    for o in op_list:
        im = _apply_op(im, o, warnings)
    if not any(o["op"] == "crop" for o in op_list):  # a crop says what its own edges cut
        warnings += _border_notes(_flat(im))
    im = _draw_marks(im, mark_list, warnings)
    if guide:
        im = _draw_guide(im)
    _save(im, out, fmt)
    return {"width": im.width, "height": im.height, "out": os.path.abspath(out),
            "marks": len(mark_list), "ops": len(op_list), "warnings": list(dict.fromkeys(warnings))}
