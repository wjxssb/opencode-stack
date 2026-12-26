"""Painting for the GIMP capability: real brush strokes, washes and marks, rendered here and laid into a GIMP layer.

GIMP ships libmypaint and about 200 natural-media brushes (ink, watercolour, charcoal, oil) that only its own window's
tool could use: its procedures take no pressure and no such brush. This module drives the same library directly, so a
stroke has pressure, taper, bristles and water as if a hand drew it (2026-12-23, the user, of a landscape an agent had to
put together from diamonds and straight lines: 画的烂，工具少).

A Surface is one layer's pixels, premultiplied, in libmypaint's own tiles. Everything here is plain data in and pixels
out: no GIMP, no files but the brushes, the same result for the same call (seeded).
"""
from __future__ import annotations

import colorsys
import ctypes as C
import json
import math
import os
import re
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

GIMP_USR = Path(os.environ.get("OPENCODE_GIMP_APPRUN") or Path.home() / ".local/opt/gimp/3.2.8/root/AppRun").parent / "usr"
LIBRARY = GIMP_USR / "lib/x86_64-linux-gnu/libmypaint-1.5.so.1"
BRUSHES = GIMP_USR / "share/mypaint-data/2.0/brushes"
TILE = 64
ONE = 1 << 15
MAX_PIXELS = 36_000_000

# name -> (file, what the width must be multiplied by so that `size` is the drawn width, what it is for)
KIT = {
    "ink-brush": ("deevad/brush", 0.48, "round ink brush: swells and tapers with pressure (outlines, calligraphy, trunks, 勾线)"),
    "ink-pen": ("ramon/Pen", 1.71, "even dark line, a little life in it (boats, houses, fine contour)"),
    "ink-fine": ("ramon/Thin_Pen", 3.00, "thinnest clean line (needles, rigging, ripples, hair)"),
    "ink-rough": ("classic/textured_ink", 0.36, "blotchy loaded ink with a broken edge (rocks, dots, 点苔)"),
    "dry-brush": ("classic/dry_brush", 0.53, "half-dry brush, paper shows through (rock texture, bark, 皴)"),
    "split-brush": ("tanda/oil-03-paint", 0.75, "stiff split bristles (bark, thatch, rough stone)"),
    "needles": ("tanda/texture-03", 0.35, "fine tapered hairs to both sides of the path, a fan at its end; size is their whole spread (pine needles, fur, feathers)"),
    "grass": ("classic/short_grass", 0.63, "short upright blades along the path"),
    "leaves": ("tanda/charcoal-01", 0.55, "scattered leaf-shaped marks"),
    "wash": ("deevad/detail_brush_large_glazing", 0.60, "large soft transparent wash, builds up in layers (mist, distance, 渲染)"),
    "watercolor": ("deevad/watercolor_glazing", 0.80, "watercolour with a grainy edge"),
    "soft": ("deevad/airbrush", 1.71, "very soft spray, no edge (glow, fog)"),
    "pencil": ("deevad/2B_pencil", 1.09, "soft pencil"),
    "charcoal": ("classic/charcoal", 0.89, "grainy charcoal"),
    "chalk": ("deevad/chalk", 0.21, "broad dusty chalk or pastel"),
    "marker": ("tanda/marker-05", 0.69, "translucent marker, overlaps show"),
    "oil": ("ramon/Classic_Paint", 1.00, "opaque paint that picks up what is under it"),
    "acrylic": ("tanda/acrylic-04-paint", 1.50, "opaque flat brush with crisp sides"),
    "splatter": ("tanda/splatter-02", 0.34, "drops thrown beside the path"),
    "blend": ("deevad/blending", 1.0, "no colour of its own: softens and drags what is on the layer"),
}
# These two are thick where the hand is slow: without a run-up every line began with a blot.
RUN_UP = {"ink-pen", "ink-fine"}
PRESSURES = ("taper", "press", "lift", "even", "wave")


class BrushError(ValueError):
    pass


# --- the library --------------------------------------------------------------------------------------------------------
class _Request(C.Structure):
    _fields_ = [("tx", C.c_int), ("ty", C.c_int), ("readonly", C.c_int), ("buffer", C.POINTER(C.c_uint16)),
                ("context", C.c_void_p), ("thread", C.c_int), ("mipmap", C.c_int)]


class _Rect(C.Structure):
    _fields_ = [("x", C.c_int), ("y", C.c_int), ("w", C.c_int), ("h", C.c_int)]


@lru_cache(1)
def lib():
    if not LIBRARY.exists():
        raise BrushError(f"the brush engine is missing: {LIBRARY}")
    so = C.CDLL(str(LIBRARY))
    ptr, i, f = C.c_void_p, C.c_int, C.c_float
    for name, result, *args in (
            ("mypaint_fixed_tiled_surface_new", ptr, i, i), ("mypaint_fixed_tiled_surface_interface", ptr, ptr),
            ("mypaint_surface_unref", None, ptr), ("mypaint_surface_begin_atomic", None, ptr),
            ("mypaint_surface_end_atomic", None, ptr, C.POINTER(_Rect)),
            ("mypaint_tile_request_init", None, C.POINTER(_Request), i, i, i, i),
            ("mypaint_tiled_surface_tile_request_start", None, ptr, C.POINTER(_Request)),
            ("mypaint_tiled_surface_tile_request_end", None, ptr, C.POINTER(_Request)),
            ("mypaint_brush_new", ptr), ("mypaint_brush_unref", None, ptr), ("mypaint_brush_from_defaults", None, ptr),
            ("mypaint_brush_from_string", i, ptr, C.c_char_p), ("mypaint_brush_reset", None, ptr),
            ("mypaint_brush_new_stroke", None, ptr), ("mypaint_brush_setting_from_cname", i, C.c_char_p),
            ("mypaint_brush_get_base_value", f, ptr, i), ("mypaint_brush_set_base_value", None, ptr, i, f),
            ("mypaint_brush_stroke_to", i, ptr, ptr, f, f, f, f, f, C.c_double)):
        fn = getattr(so, name)
        fn.restype, fn.argtypes = result, list(args)
    return so


# Loaded with this module: it brings GIMP's own GLib, and Pillow's text layout would otherwise load the system's older one
# first, after which this library cannot start (2026-12-23: "undefined symbol: g_sort_array").
if LIBRARY.exists():
    lib()


@lru_cache(None)
def every_brush() -> dict[str, Path]:
    return {f"{p.parent.name}/{p.stem}": p for p in sorted(BRUSHES.glob("*/*.myb"))}


def rgb(colour) -> tuple[float, float, float]:
    from PIL import ImageColor
    try:
        c = ImageColor.getrgb(colour)
    except (ValueError, AttributeError) as e:
        raise BrushError(f"colour {colour!r} is not #rrggbb or a CSS name") from e
    return tuple(v / 255 for v in c[:3])


class Brush:
    """One loaded brush. `size` is the width it draws at a firm pressure, in canvas pixels."""

    def __init__(self, name: str, colour, size: float, opacity: float = 1.0, erase: bool = False):
        file, scale, _ = KIT.get(name, (name, 1.0, ""))
        path = every_brush().get(file)
        if path is None:
            raise BrushError(f"no brush {name!r}; the kit: {', '.join(KIT)}; image_brushes lists the others")
        so = lib()
        self.p = so.mypaint_brush_new()
        so.mypaint_brush_from_defaults(self.p)
        so.mypaint_brush_from_string(self.p, path.read_bytes())
        self.scale, self.name, self.opacity, self.erase = scale, name, opacity, erase
        self.swell = json.loads(path.read_text())["settings"]["radius_logarithmic"]["inputs"].get("pressure") or [[0, 0], [1, 0]]
        if self.get("hardness") > 0.9 and self.get("anti_aliasing") < 1 and self.get("opaque") >= 0.9:
            self.set("anti_aliasing", 1.0)                      # the acrylic's edges were stairs (2026-12-24)
        self.colour(colour)
        self.size(size)
        if opacity < 1:
            self.set("opaque", self.get("opaque") * opacity)
        if erase:
            self.set("eraser", 1.0)

    def colour(self, colour):
        self.tint = np.clip(np.asarray(rgb(colour) if isinstance(colour, str) else colour, np.float32), 0, 1)      # a picture reduced with a sharp filter goes past black
        for key, v in zip(("color_h", "color_s", "color_v"), colorsys.rgb_to_hsv(*map(float, self.tint))):
            self.set(key, v)

    def size(self, size: float):
        self.width = size
        self.set("radius_logarithmic", math.log(max(0.4, size * self.scale / 2)))

    def held(self, press):
        """Makes `size` the width where this stroke is widest. It is that at a pressure of 0.7; a taper goes to 0.89, and a highlight of 16 px came out
        27 wide, a leaf across the car's window (2026-12-24)."""
        at = lambda p: float(np.interp(p, *zip(*self.swell)))
        self.set("radius_logarithmic", math.log(max(0.4, self.width * self.scale / 2)) + min(0.0, at(0.7) - at(float(np.max(press)))))

    def _id(self, key):
        return lib().mypaint_brush_setting_from_cname(key.encode())

    def get(self, key):
        return lib().mypaint_brush_get_base_value(self.p, self._id(key))

    def set(self, key, value):
        lib().mypaint_brush_set_base_value(self.p, self._id(key), float(value))

    def __del__(self):
        if getattr(self, "p", None):
            lib().mypaint_brush_unref(self.p)
            self.p = None


class Surface:
    """A layer's pixels in libmypaint tiles. Read and written as straight-alpha RGBA arrays of a rectangle."""

    def __init__(self, width: int, height: int):
        if width * height > MAX_PIXELS:
            raise BrushError(f"{width}x{height} is too large to paint on; up to {MAX_PIXELS // 10 ** 6} megapixels")
        self.w, self.h = width, height
        so = lib()
        self.p = so.mypaint_fixed_tiled_surface_new(width, height)
        self.i = so.mypaint_fixed_tiled_surface_interface(self.p)
        self.nx, self.ny = (width + TILE - 1) // TILE, (height + TILE - 1) // TILE
        for ty in range(self.ny):
            for tx in range(self.nx):
                self._tile(tx, ty, lambda t: t.fill(0), write=True)       # the library hands out white tiles

    def __del__(self):
        if getattr(self, "p", None):
            lib().mypaint_surface_unref(self.i)
            self.p = None

    def _tile(self, tx, ty, fn, write=False):
        so, r = lib(), _Request()
        so.mypaint_tile_request_init(C.byref(r), 0, tx, ty, 0 if write else 1)
        so.mypaint_tiled_surface_tile_request_start(self.i, C.byref(r))
        try:
            return fn(np.ctypeslib.as_array(r.buffer, (TILE, TILE, 4)))
        finally:
            so.mypaint_tiled_surface_tile_request_end(self.i, C.byref(r))

    def clip(self, box):
        x0, y0, x1, y1 = box
        return max(0, int(math.floor(x0))), max(0, int(math.floor(y0))), min(self.w, int(math.ceil(x1))), min(self.h, int(math.ceil(y1)))

    def read(self, box=None) -> np.ndarray:
        """Premultiplied float RGBA of box (x0, y0, x1, y1)."""
        x0, y0, x1, y1 = self.clip(box or (0, 0, self.w, self.h))
        out = np.zeros((max(0, y1 - y0), max(0, x1 - x0), 4), np.float32)
        for ty in range(y0 // TILE, (y1 + TILE - 1) // TILE):
            for tx in range(x0 // TILE, (x1 + TILE - 1) // TILE):
                ax0, ay0, ax1, ay1 = max(x0, tx * TILE), max(y0, ty * TILE), min(x1, tx * TILE + TILE), min(y1, ty * TILE + TILE)
                self._tile(tx, ty, lambda t: out.__setitem__(
                    (slice(ay0 - y0, ay1 - y0), slice(ax0 - x0, ax1 - x0)),
                    t[ay0 - ty * TILE:ay1 - ty * TILE, ax0 - tx * TILE:ax1 - tx * TILE] / ONE))
        return out

    def write(self, x0: int, y0: int, px: np.ndarray) -> None:
        """Replace a rectangle with premultiplied float RGBA."""
        x1, y1 = min(self.w, x0 + px.shape[1]), min(self.h, y0 + px.shape[0])
        q = np.clip(px * ONE + 0.5, 0, ONE).astype(np.uint16)
        for ty in range(max(0, y0) // TILE, (y1 + TILE - 1) // TILE):
            for tx in range(max(0, x0) // TILE, (x1 + TILE - 1) // TILE):
                ax0, ay0, ax1, ay1 = max(x0, tx * TILE, 0), max(y0, ty * TILE, 0), min(x1, tx * TILE + TILE), min(y1, ty * TILE + TILE)
                self._tile(tx, ty, lambda t: t.__setitem__(
                    (slice(ay0 - ty * TILE, ay1 - ty * TILE), slice(ax0 - tx * TILE, ax1 - tx * TILE)),
                    q[ay0 - y0:ay1 - y0, ax0 - x0:ax1 - x0]), write=True)

    def over(self, x0: int, y0: int, colour: np.ndarray, alpha: np.ndarray) -> None:
        """Lay colour (h, w, 3 or 3) at alpha (h, w) over what is there."""
        bx = self.clip((x0, y0, x0 + alpha.shape[1], y0 + alpha.shape[0]))
        a = alpha[bx[1] - y0:bx[3] - y0, bx[0] - x0:bx[2] - x0, None]
        c = colour if colour.ndim == 1 else colour[bx[1] - y0:bx[3] - y0, bx[0] - x0:bx[2] - x0]
        self.write(bx[0], bx[1], np.concatenate([np.broadcast_to(c, (*a.shape[:2], 3)) * a, a], 2) + self.read(bx) * (1 - a))

    def bytes8(self, box) -> bytes:
        """Straight-alpha RGBA, eight bits: what GIMP's layer takes."""
        p = self.read(box)
        a = p[..., 3:]
        return (np.clip(np.concatenate([p[..., :3] / np.maximum(a, 1e-6), a], 2), 0, 1) * 255 + 0.5).astype(np.uint8).tobytes()

    def load8(self, raw: bytes, box) -> None:
        x0, y0, x1, y1 = box
        a = np.frombuffer(raw, np.uint8).reshape(y1 - y0, x1 - x0, 4).astype(np.float32) / 255
        self.write(x0, y0, np.concatenate([a[..., :3] * a[..., 3:], a[..., 3:]], 2))


# --- lines --------------------------------------------------------------------------------------------------------------
def wander(points: np.ndarray, amount: float) -> np.ndarray:
    """The points moved by up to about `amount` pixels, as uneven ground or an unsteady hand would. The shift belongs to
    the place, not to the line: a wash and the outline drawn along it stay together, and so do two lines that meet."""
    if amount <= 0 or not len(points):
        return points
    out, amp, reach = np.array(points, float), 0.62 * amount, 9.0 * amount
    for octave in range(5):
        q = points / max(reach, 2.0)
        i = np.floor(q).astype(np.int64)
        f = q - i
        f = f * f * (3 - 2 * f)
        for axis in (0, 1):
            def at(dx, dy):
                n = (i[:, 0] + dx) * 374761393 + (i[:, 1] + dy) * 668265263 + (octave * 2 + axis) * 2246822519
                n = (n ^ (n >> 13)) * 1274126177 & 0xffffffff
                return ((n ^ (n >> 16)) & 0xffffffff) / 0x7fffffff - 1
            top = at(0, 0) * (1 - f[:, 0]) + at(1, 0) * f[:, 0]
            low = at(0, 1) * (1 - f[:, 0]) + at(1, 1) * f[:, 0]
            out[:, axis] += amp * (top * (1 - f[:, 1]) + low * f[:, 1])
        amp, reach = amp * 0.55, reach / 2
    return out


def spline(points, step: float, closed: bool = False) -> np.ndarray:
    """A smooth curve through every point (centripetal Catmull-Rom), as points about `step` apart."""
    p = np.asarray(points, float)
    keep = np.r_[True, np.any(np.diff(p, axis=0) != 0, axis=1)]
    p = p[keep]
    if len(p) == 1:
        return np.repeat(p, 2, 0)
    if len(p) == 2:
        n = max(2, int(np.hypot(*(p[1] - p[0])) / step) + 1)
        return p[0] + np.linspace(0, 1, n)[:, None] * (p[1] - p[0])
    ext = np.vstack([p[-1], p, p[0], p[1]]) if closed else np.vstack([2 * p[0] - p[1], p, 2 * p[-1] - p[-2]])
    out = []
    for a, b, c, d in zip(ext, ext[1:], ext[2:], ext[3:]):
        t1 = max(1e-6, np.hypot(*(b - a)) ** 0.5)
        t2 = t1 + max(1e-6, np.hypot(*(c - b)) ** 0.5)
        t3 = t2 + max(1e-6, np.hypot(*(d - c)) ** 0.5)
        n = max(2, int(np.hypot(*(c - b)) / step) + 1)
        t = np.linspace(t1, t2, n, endpoint=False)[:, None]
        a1 = (t1 - t) / t1 * a + t / t1 * b
        a2 = (t2 - t) / (t2 - t1) * b + (t - t1) / (t2 - t1) * c
        a3 = (t3 - t) / (t3 - t2) * c + (t - t2) / (t3 - t2) * d
        b1 = (t2 - t) / t2 * a1 + t / t2 * a2
        b2 = (t3 - t) / (t3 - t1) * a2 + (t - t1) / (t3 - t1) * a3
        out.append((t2 - t) / (t2 - t1) * b1 + (t - t1) / (t2 - t1) * b2)
    return np.vstack(out + ([] if closed else [p[-1:]]))


CORNER = math.cos(math.radians(85))


def line(points, step: float, *, rough: float = 0, straight: bool = False, closed: bool = False) -> np.ndarray:
    """What the hand follows: a smooth curve through the points, points `step` apart. Where the points turn by more than 85
    degrees there is a corner (a peak, the foot of a hill, a gable); with straight every point is one. The outline of an
    area and a stroke through some of the same points are the same line there."""
    p = np.asarray(points, float)
    p = p[np.r_[True, np.any(np.diff(p, axis=0) != 0, axis=1)]]
    if closed and len(p) > 1 and np.all(p[0] == p[-1]):
        p = p[:-1]
    n = len(p)
    if n < 3:
        return wander(spline(np.vstack([p, p[:1]]) if closed else p, step), rough)
    before, after = p - np.roll(p, 1, 0), np.roll(p, -1, 0) - p
    turn = (before * after).sum(1) / np.maximum(np.hypot(*before.T) * np.hypot(*after.T), 1e-9)
    corner = np.full(n, True) if straight or (closed and n <= 4) else turn < CORNER         # four points are four corners: a sign, a wall seen aslant
    # A level or an upright edge is somebody's wall, table or window: it stays one. Drawn through as a curve, a house of right angles swelled like a
    # balloon and its gable became a cap (2026-12-24).
    level = np.min(np.abs(after), 1) < 0.004 * np.maximum(np.max(np.abs(after), 1), 1)
    if not closed:
        level[-1] = False
    if level.sum() >= 2 or (closed and n <= 5 and level.any()):
        corner = corner | level | np.roll(level, 1)
    if closed:
        at = np.flatnonzero(corner)
        if not len(at):
            path = spline(p, step, closed=True)
            return wander(np.vstack([path, path[:1]]), rough)
        p, corner = np.roll(p, -at[0], 0), np.roll(corner, -at[0])
        p, corner = np.vstack([p, p[:1]]), np.r_[corner, True]
    corner[0] = corner[-1] = True
    at = np.flatnonzero(corner)
    parts = [spline(p[i:j + 1], step) for i, j in zip(at, at[1:])]
    return wander(np.vstack([q[:-1] for q in parts] + [parts[-1][-1:]]), rough)


def pressures(kind, path: np.ndarray, size: float, rng) -> np.ndarray:
    """How hard the brush is held along the path. A brush lands and leaves over about its own width, so that a thick
    stroke does not begin with a round blot."""
    n = len(path)
    u = np.linspace(0, 1, n)
    if isinstance(kind, (list, tuple)):
        return np.clip(np.interp(u, np.linspace(0, 1, len(kind)), np.asarray(kind, float)), 0, 1)
    run = np.r_[0, np.cumsum(np.hypot(*np.diff(path, axis=0).T))]
    land = np.clip(0.3 + run / max(size, 1), 0, 1)
    leave = np.clip(0.15 + (run[-1] - run) / max(size, 1), 0, 1)
    if kind == "press":                                   # set down firmly, drawn out thin (钉头鼠尾, branches)
        return np.clip(0.95 * (1 - u) ** 0.75 + 0.03, 0, 1) * land
    if kind == "lift":
        return np.clip(0.95 * u ** 0.75 + 0.03, 0, 1) * leave
    if kind == "even":
        return np.full(n, 0.7)
    if kind == "wave":                                    # 提按: the hand presses and lifts as it goes
        knots = max(4, int(run[-1] / max(size * 7, 30)) + 2)
        return np.clip(0.55 + 0.24 * np.interp(u, np.linspace(0, 1, knots), rng.standard_normal(knots)), 0.12, 1) * land * leave
    return np.sin(math.pi * u) ** 0.55 * 0.85 + 0.04      # taper


def hairs(surface: Surface, brush: Brush, path: np.ndarray, press: np.ndarray):
    """Tapered hairs to both sides of the path and a fan where it ends, as a pine's needles stand on their twig. The brush
    file for it (tanda/texture-03) left no ink at all below 12 px and 7 % at 20, the sizes a tree is painted with."""
    size = brush.width
    thick, reach_ = min(4.0, max(0.8, size * 0.045)), size * 0.6
    rng = np.random.default_rng([int(abs(v) * 8) for v in (*path[0], *path[-1], size)])
    run = np.r_[0, np.cumsum(np.hypot(*np.diff(path, axis=0).T))]
    at = np.arange(0, run[-1] + 1e-6, thick * 1.5)
    along = np.gradient(path, axis=0) if len(path) > 1 else np.array([[1.0, 0.0]])
    heading = np.interp(at, run, np.unwrap(np.arctan2(along[:, 1], along[:, 0])))
    roots = np.stack([np.interp(at, run, path[:, k]) for k in (0, 1)], 1)
    held = np.interp(at, run, press)
    grown = [(roots[i] + rng.normal(0, size * 0.04, 2), heading[i] + side * math.radians(52 + 22 * rng.standard_normal()), held[i]) for i in range(len(at)) for side in (-1, 1)]
    grown += [(roots[-1], heading[-1] + math.radians(a), held.max()) for a in np.linspace(-80, 80, 15) + rng.normal(0, 5, 15)]
    x0, y0, x1, y1 = surface.clip((path[:, 0].min() - size, path[:, 1].min() - size, path[:, 0].max() + size, path[:, 1].max() + size))
    if x1 <= x0 or y1 <= y0:
        return None
    fine = 3 if (x1 - x0) * (y1 - y0) < 4_000_000 else 2
    ink = Image.new("L", ((x1 - x0) * fine, (y1 - y0) * fine), 0)
    pen = ImageDraw.Draw(ink)
    for root, turn, p in grown:
        long, bend = reach_ * (0.5 + 0.5 * rng.random()) * (0.45 + 0.55 * p), 0.25 * (rng.random() - 0.5)
        ways = [turn, turn + bend, turn + 2 * bend]
        spine = root + np.cumsum([[0, 0], *[[math.cos(w) * long / 3, math.sin(w) * long / 3] for w in ways]], 0)
        side = np.array([-math.sin(turn), math.cos(turn)]) * thick / 2
        outline = [*(spine[:3] + side * [[0.7], [1], [0.8]]), spine[3], *(spine[2::-1] - side * [[0.8], [1], [0.7]])]
        pen.polygon([(float((x - x0) * fine), float((y - y0) * fine)) for x, y in outline], fill=int(255 * (0.72 + 0.28 * rng.random())))
    alpha = np.asarray(ink.resize((x1 - x0, y1 - y0), Image.Resampling.BOX), np.float32) / 255 * brush.opacity
    if brush.erase:
        surface.write(x0, y0, surface.read((x0, y0, x1, y1)) * (1 - alpha[..., None]))
    else:
        surface.over(x0, y0, brush.tint, alpha)
    return x0, y0, x1, y1


def draw(surface: Surface, brush: Brush, path: np.ndarray, press: np.ndarray, speed: float = 900.0):
    """One stroke; returns the rectangle it touched."""
    if brush.name == "needles":
        return hairs(surface, brush, path, press)
    if brush.name in RUN_UP and len(path) > 1:
        path, press = np.r_[path[0] + (path[0] - path[1]) * np.arange(40, 0, -1)[:, None], path], np.r_[np.zeros(40), press]
    so = lib()
    so.mypaint_brush_reset(brush.p)
    so.mypaint_brush_new_stroke(brush.p)
    so.mypaint_surface_begin_atomic(surface.i)
    x, y = path[0]
    so.mypaint_brush_stroke_to(brush.p, surface.i, x, y, 0.0, 0, 0, 10.0)
    last = path[0]
    for (x, y), p in zip(path, press):
        dt = max(0.001, math.hypot(x - last[0], y - last[1]) / speed)
        so.mypaint_brush_stroke_to(brush.p, surface.i, x, y, float(p), 0, 0, dt)
        last = (x, y)
    r = _Rect()
    so.mypaint_surface_end_atomic(surface.i, C.byref(r))
    x0, y0, x1, y1 = surface.clip((r.x, r.y, r.x + r.w, r.y + r.h))
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None      # beside the sheet: nothing to show, and no reason to lose the call


# --- areas --------------------------------------------------------------------------------------------------------------
def field(h: int, w: int, rng, scale: float, octaves: int = 4) -> np.ndarray:
    """Smooth random values about 0 (roughly -1..1) over an area; `scale` is the size of its largest patches."""
    out, amp, total = np.zeros((h, w), np.float32), 1.0, 0.0
    for k in range(octaves):
        s = max(1.5, scale / 2 ** k)
        small = rng.standard_normal((max(2, int(h / s) + 2), max(2, int(w / s) + 2))).astype(np.float32)
        out += amp * np.asarray(Image.fromarray(small).resize((w, h), Image.Resampling.BICUBIC))
        total += amp
        amp *= 0.55
    return out / total


def blurred(a: np.ndarray, r: float) -> np.ndarray:
    if r <= 0.3:
        return a
    k = max(1, int(r / 4))                                # a wide blur of a smaller copy looks the same and costs far less
    img = Image.fromarray(a.astype(np.float32))
    if k > 1:
        img = img.resize((max(1, a.shape[1] // k), max(1, a.shape[0] // k)), Image.Resampling.BOX)
    b = np.asarray(img, np.float32)
    n = max(1, int(round(r / k * 0.6)))                   # three box passes stand in for a Gaussian of float values
    for _ in range(3):
        for axis in (0, 1):
            pad = [(0, 0), (0, 0)]
            pad[axis] = (n + 1, n)
            c = np.cumsum(np.pad(b, pad, mode="edge"), axis=axis, dtype=np.float64)
            hi, lo = [slice(None)] * 2, [slice(None)] * 2
            hi[axis], lo[axis] = slice(2 * n + 1, None), slice(None, -(2 * n + 1))
            b = ((c[tuple(hi)] - c[tuple(lo)]) / (2 * n + 1)).astype(np.float32)
    return np.asarray(Image.fromarray(b).resize((a.shape[1], a.shape[0]), Image.Resampling.BICUBIC)) if k > 1 else b


def mask_of(outline: np.ndarray, box) -> np.ndarray:
    x0, y0, x1, y1 = box
    big = Image.new("L", ((x1 - x0) * 2, (y1 - y0) * 2), 0)
    ImageDraw.Draw(big).polygon([(float((x - x0) * 2), float((y - y0) * 2)) for x, y in outline], fill=255)
    return np.asarray(big.resize((x1 - x0, y1 - y0), Image.Resampling.BOX), np.float32) / 255


TOWARDS = {"down": (0, 1), "up": (0, -1), "right": (1, 0), "left": (-1, 0)}


def wash(surface: Surface, points, colour, *, opacity=0.6, edge="soft", edge_width=None, rough=0.0, fade=None, fade_to=0.0,
         color_to=None, mottle=0.35, grain=0.15, straight=False, erase=False, within=None, shown=None, rng=None):
    """A filled area as water and pigment leave it. edge: soft (diffuses over edge_width px), wet (a darker rim where the
    water dried), dry (broken by the paper), hard. fade: the side its strength runs out towards (down/up/left/right), to
    fade_to of it: a mountain whose foot goes into mist fades down. within (x0, y0, x1, y1, margin) is the part of the canvas
    it was drawn for: it runs out over that part's margin, so that no seam shows between two parts. shown (h, w): where of the canvas it is laid."""
    pts = np.array(points, float)
    if len(pts) < 3:
        raise BrushError("a wash needs an outline of at least 3 points")
    size = max(8.0, float(min(np.ptp(pts[:, 0]), np.ptp(pts[:, 1])) or 8))
    ew = float(edge_width) if edge_width is not None else {"soft": 0.10 * size, "wet": 3.0, "dry": 4.0, "hard": 0.0}[edge]
    m = int(ew * 3 + rough * 2 + 4)
    # What is told up to the sheet's edge goes on beyond it, as a painter's brush does: a sky from 0 to 1000 had a pale frame round it (2026-12-24).
    if shown is None and not straight:
        for k, end in enumerate((surface.w, surface.h)):
            v = pts[:, k].copy()
            if v.max() > 0.005 * end:                                             # what lies wholly beyond an edge stays there
                pts[v <= 0.005 * end, k] = np.minimum(v[v <= 0.005 * end], -m - ew)
            if v.min() < 0.995 * end:
                pts[v >= 0.995 * end, k] = np.maximum(v[v >= 0.995 * end], end + m + ew)
    outline = line(pts, 3.0, rough=rough, straight=straight, closed=True)
    box = surface.clip((outline[:, 0].min() - m, outline[:, 1].min() - m, outline[:, 0].max() + m, outline[:, 1].max() + m))
    x0, y0, x1, y1 = box
    if x1 <= x0 or y1 <= y0:
        raise BrushError("the wash lies outside the canvas")
    if shown is not None:                       # only where it is seen: a large ground under a small thing costs what the thing does
        rows, columns = (np.nonzero(shown[y0:y1, x0:x1].any(axis))[0] for axis in (1, 0))
        if not len(rows):
            return x0, y0, x0 + 1, y0 + 1
        box = x0, y0, x1, y1 = (max(x0, x0 + int(columns[0]) - 4), max(y0, y0 + int(rows[0]) - 4), min(x1, x0 + int(columns[-1]) + 5), min(y1, y0 + int(rows[-1]) + 5))
    # drawn on a margin beyond the canvas too, so that a soft edge does not form along the paper's border
    wide = (x0 - m, y0 - m, x1 + m, y1 + m)
    a = blurred(mask_of(outline, wide), ew if edge in ("soft", "wet") else 0.0)
    h, w = a.shape
    if edge == "wet":
        inner = blurred(mask_of(outline, wide), 5 + 0.02 * size)
        a = a * (0.72 + 0.55 * np.clip(1 - np.abs(inner - 0.5) * 2.4, 0, 1))
    if edge == "dry":
        a = a * np.clip(blurred(a, 9) * 2.6 - 0.75 + field(h, w, rng, 7, 2) * 0.55, 0, 1)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    if fade:
        d = TOWARDS.get(fade)
        if d is None:
            raise BrushError(f"fade is one of {', '.join(TOWARDS)}, not {fade!r}")
        along = xx * d[0] + yy * d[1]
        lo, hi = along[a > 0.05].min(), along[a > 0.05].max()
        t = np.clip((along - lo) / max(1, hi - lo) + field(h, w, rng, size / 2, 3) * 0.10, 0, 1)
        a = a * (1 + (fade_to - 1) * t ** 1.25)
    # As deep in half a sheet as in a leaf, the pools of a wash read as fog: over a third of the sheet they grow shallower.
    mottle *= min(1.0, min(surface.w, surface.h) / 3 / size)
    a = a * np.clip(1 + mottle * field(h, w, rng, size / 2.5) + grain * field(h, w, rng, 3, 2), 0, 1.6) * opacity
    c = np.array(rgb(colour), np.float32)
    if color_to:
        d = TOWARDS.get(fade or "down")
        along = xx * d[0] + yy * d[1]
        t = np.clip((along - along.min()) / max(1, np.ptp(along)), 0, 1)[..., None]
        c = c * (1 - t) + np.array(rgb(color_to), np.float32) * t
    if within:
        wx0, wy0, wx1, wy1, margin = within
        far = lambda v, lo, hi, end: np.minimum((v - lo) / margin if lo > 0 else 1.0, (hi - v) / margin if hi < end else 1.0)
        a = a * np.clip(np.minimum(far(xx + x0 - m, wx0, wx1, surface.w), far(yy + y0 - m, wy0, wy1, surface.h)), 0, 1)
    a = np.clip(a, 0, 1)[m:h - m, m:w - m]
    if shown is not None and not shown[y0:y1, x0:x1].all():
        a = a * blurred(shown[y0:y1, x0:x1].astype(np.float32), 0.8)
    if erase:
        surface.write(x0, y0, surface.read(box) * (1 - a[..., None]))
    else:
        surface.over(x0, y0, c if c.ndim == 1 else c[m:h - m, m:w - m], a)
    return box


MARKS = 12000                                                  # the most places one texture has for its strokes


def texture_of(o: dict) -> tuple:
    """(size, length, spacing, by how much they were made larger) of a texture's strokes. One that would take more marks than a texture holds is
    painted with fewer and larger ones, as full as asked: refused, a whole call of 8 ops was lost for a spacing 4 % too close (2026-12-24)."""
    size, tuft = float(o.get("size") or 12), o.get("brush") == "needles"                                      # a tree's foliage is tufts beside tufts, not long sweeps
    length = float(o.get("length") or size * (1.2 if tuft else 5))
    spacing = float(o.get("spacing") or (size * 0.75 if tuft else max(size * 1.6, length * 0.45)))
    more = max(1.0, math.sqrt(float(np.prod(np.ptp(np.asarray(o["points"], float), axis=0) / spacing + 1)) / MARKS))
    return size * more, length * more, spacing * more, more


def marks_in(points, *, size, length, spacing, direction, follow, vary, rng, rough=0.0, straight=False, patchy=True):
    """Short strokes filling an outline: [(path, scale of the pressure)]. direction: degrees, 0 right, 90 down; `follow`
    turns them with the outline instead (texture that hugs a rock face, fur along a back)."""
    pts = np.asarray(points, float)
    if len(pts) < 3:
        raise BrushError("a texture needs an outline of at least 3 points")
    outline = line(pts, 6.0, rough=rough, straight=straight, closed=True)
    x0, y0, x1, y1 = outline[:, 0].min(), outline[:, 1].min(), outline[:, 0].max(), outline[:, 1].max()
    box = (int(x0) - 1, int(y0) - 1, int(x1) + 2, int(y1) + 2)
    inside = mask_of(outline, box)
    nx, ny = int((x1 - x0) / spacing) + 1, int((y1 - y0) / spacing) + 1
    tangent = np.gradient(outline, axis=0)
    # in families with bare paper between them, close here and thin there: an even field of short strokes reads as fur (2026-12-23)
    close = field(*inside.shape, rng, max(4 * spacing, 0.3 * min(inside.shape)), 3) * 1.6 * vary * patchy + 1 - 0.55 * vary * patchy
    found = []
    for j in range(ny):
        for i in range(nx):
            c = np.array([x0 + (i + 0.5 + 0.9 * (rng.random() - 0.5) + 0.5 * (j % 2)) * spacing, y0 + (j + 0.5 + 0.9 * (rng.random() - 0.5)) * spacing])
            ix, iy = int(c[0]) - box[0], int(c[1]) - box[1]
            if not (0 <= iy < inside.shape[0] and 0 <= ix < inside.shape[1]) or inside[iy, ix] < 0.5 or rng.random() > close[iy, ix]:
                continue
            if follow:
                t = tangent[np.argmin(((outline - c) ** 2).sum(1))]
                ang = math.atan2(t[1], t[0])
                ang = ang if math.sin(ang) >= 0 else ang + math.pi
            else:
                ang = math.radians(direction)
            ang += rng.normal() * 0.35 * vary
            ln = length * (1 + 0.7 * vary * (rng.random() - 0.5) * 2)
            half = np.array([math.cos(ang), math.sin(ang)]) * ln / 2
            bend = np.array([-half[1], half[0]]) * rng.normal() * 0.22 * (0.3 + vary)
            ends = [c - half, c + bend, c + half]
            held = [q for q in ends if 0 <= int(q[1]) - box[1] < inside.shape[0] and 0 <= int(q[0]) - box[0] < inside.shape[1]
                    and inside[int(q[1]) - box[1], int(q[0]) - box[0]] > 0.3]
            if len(held) >= 2:
                found.append((spline(held, max(1.5, size / 5)), float(np.clip(min(1.0, 0.4 + 0.6 * close[iy, ix]) - 0.5 * vary * rng.random(), 0.2, 1))))
    return found


# --- painting what a picture shows ------------------------------------------------------------------------------------------
def grey(a: np.ndarray) -> np.ndarray:
    return a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114


def flow_of(img: np.ndarray, r: float) -> tuple[np.ndarray, np.ndarray]:
    """The direction things run at each pixel (along edges, not across them), smoothed over r pixels."""
    g = blurred(grey(img), max(0.6, r * 0.25))
    gy, gx = np.gradient(g)
    xx, yy, xy = blurred(gx * gx, r), blurred(gy * gy, r), blurred(gx * gy, r)
    ang = 0.5 * np.arctan2(2 * xy, xx - yy) + math.pi / 2
    return np.cos(ang), np.sin(ang)


def blended(surface: Surface, target: np.ndarray, *, width: float, shift, allowed=None, block: float = 400):
    """The edges of the dabs taken out with a dry brush, as a painter blends, where what is painted has none at that size: still water, a sky, mist, a
    cheek. Firm dabs of oil side by side had made fish scales of a lake (2026-12-25). Yields the rectangle of each part."""
    pad, h, w = int(4 * width) + 2, *target.shape[:2]
    stray = np.max([np.sqrt(np.maximum(blurred((v - blurred(v, width)) ** 2, width), 0)) for v in (target[..., k] for k in range(3))], 0)
    still = np.clip(2 - stray / 0.008, 0, 1)
    still = blurred(still * (allowed if allowed is not None else 1), width / 2)
    block = int(max(64, block))
    whole = surface.read((int(shift[0]), int(shift[1]), int(shift[0]) + w, int(shift[1]) + h))
    for y in range(0, h, block):
        for x in range(0, w, block):
            m = still[y:y + block, x:x + block, None]
            if m.max() < 0.05:
                continue
            y0, x0 = max(0, y - pad), max(0, x - pad)
            part = whole[y0:y + block + pad, x0:x + block + pad]
            soft = np.stack([blurred(part[..., k], width) for k in range(4)], 2)[y - y0:y - y0 + m.shape[0], x - x0:x - x0 + m.shape[1]]
            surface.write(int(shift[0]) + x, int(shift[1]) + y, whole[y:y + block, x:x + block] * (1 - m) + soft * m)
            yield (int(shift[0]) + x, int(shift[1]) + y, int(shift[0]) + x + m.shape[1], int(shift[1]) + y + m.shape[0])


def strokes_from(target: np.ndarray, have: np.ndarray, *, size: float, error: float, reach: float, rng, allowed=None, limit=2500):
    """Where a painter with a brush of this size would touch the canvas so that it comes to look like target: at the
    places that differ most, along the way things run there, for as long as the colour holds. [(path, colour)]"""
    ref = np.stack([blurred(target[..., k], size * 0.35) for k in range(3)], 2)
    # What lies in the dark is told apart by smaller steps than what lies in the light: a face in shadow was left a dark patch (2026-12-25).
    diff = np.sqrt(((ref - have) ** 2).sum(2)) * np.clip(1.9 - 2.6 * blurred(grey(target), size), 1, 1.7)
    if allowed is not None:
        diff = diff * allowed
    fx, fy = flow_of(target, size * 0.8)
    h, w = diff.shape
    g = max(2, int(size * 0.55))
    near = blurred(diff, g * 0.5)
    ny, nx = h // g, w // g
    if not ny or not nx:
        return []
    cells = near[:ny * g, :nx * g].reshape(ny, g, nx, g)
    mean = cells.mean((1, 3))
    todo = np.argwhere(mean > error)
    if len(todo) > limit:
        todo = todo[np.argsort(-mean[todo[:, 0], todo[:, 1]])[:limit]]
    rng.shuffle(todo)
    out, step = [], max(1.5, size * 0.4)
    for cy, cx in todo:
        block = diff[cy * g:cy * g + g, cx * g:cx * g + g]
        oy, ox = np.unravel_index(block.argmax(), block.shape)
        x = x0 = float(cx * g + ox)
        y = y0 = float(cy * g + oy)
        colour = ref[int(y), int(x)]
        path = [(x, y)]
        for sign in (1, -1):
            x, y, last = x0, y0, None
            side = []
            for _ in range(int(reach / 2)):
                ix, iy = int(x), int(y)
                dx, dy = fx[iy, ix] * sign, fy[iy, ix] * sign
                if last and dx * last[0] + dy * last[1] < 0:
                    dx, dy = -dx, -dy
                if last:
                    dx, dy = 0.6 * dx + 0.4 * last[0], 0.6 * dy + 0.4 * last[1]
                n = math.hypot(dx, dy) or 1
                last = (dx / n, dy / n)
                x, y = x + last[0] * step, y + last[1] * step
                if not (0 <= x < w and 0 <= y < h):
                    break
                here = ref[int(y), int(x)]
                if np.abs(here - colour).sum() > np.abs(here - have[int(y), int(x)]).sum() or (allowed is not None and allowed[int(y), int(x)] < 0.5):
                    break
                side.append((x, y))
            path = path + side if sign == 1 else side[::-1] + path
        out.append((np.array(path, float), tuple(float(v) for v in colour)))
    return out


# Dry points: they do not cover, their tone is how close and how often their lines lie. Used like paint they filled a cat after its photo with one
# solid black (2026-12-23).
SKETCH = {"pencil", "charcoal", "chalk", "ink-pen", "ink-fine"}
HATCH = {"tones": (0.0090, 0.55, (-52,)), "forms": (0.0052, 0.85, (-52, -30, 38)), "details": (0.0034, 1.0, (-60, -44, 30, 68)), "lines": (0, 0, ())}


def behind(target: np.ndarray) -> np.ndarray:
    """0..1: the plain ground behind the subject, reached from the picture's border without crossing an edge."""
    h, w = target.shape[:2]
    k = 220 / max(h, w)
    g = blurred(np.asarray(Image.fromarray(grey(target).astype(np.float32)).resize((max(8, round(w * k)), max(8, round(h * k))), Image.Resampling.BOX)), 1.0)
    gy, gx = np.gradient(g)
    steep = np.hypot(gx, gy)
    # A wall is of one tone: where a thing is as light as the wall there is no edge between them and it ran on into the thing, and a sky that goes
    # from night to dawn, or a dark wood, is no wall but part of the picture.
    ring = np.concatenate([g[0], g[-1], g[:, 0], g[:, -1]])
    calm = (steep < max(0.006, 0.16 * float(np.percentile(steep, 98)))) & (np.abs(g - float(np.median(ring))) < 0.17)
    here = np.zeros_like(calm)
    here[0], here[-1], here[:, 0], here[:, -1] = calm[0], calm[-1], calm[:, 0], calm[:, -1]
    for _ in range(3 * max(g.shape)):
        p = np.pad(here, 1)
        more = (here | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]) & calm
        if (more == here).all():
            break
        here = more
    return np.clip(np.asarray(Image.fromarray(blurred(here.astype(np.float32), 1.6)).resize((w, h), Image.Resampling.BICUBIC)) * 1.6 - 0.3, 0, 1)


def darkness(target: np.ndarray, paper, coloured: bool = False) -> np.ndarray:
    """0 (bare paper) to 1 (as dark as the pencil gets) of each place of a picture, for a sheet of its own: what is as light as the ground behind the
    subject stays paper, as nobody hatches a wall behind a portrait full."""
    g = blurred(grey(target), max(target.shape) / 900)
    ring = np.concatenate([g[:4].ravel(), g[-4:].ravel(), g[:, :4].ravel(), g[:, -4:].ravel()])
    low, high = np.percentile(g, 1.5), max(float(np.percentile(g, 97)), float(grey(np.array(paper, np.float32))) - 0.05)
    ground = float(np.percentile(ring, 15))
    ground = ground if ground > (low + high) / 2 else high - 0.35 * (high - ground)
    dark = np.clip((ground - g) / max(0.05, ground - low), 0, 1) ** 0.75
    if coloured:                                        # a yellow field is light and still wants its yellow pencil
        c = np.stack([blurred(target[..., i], max(target.shape) / 900) for i in range(3)], -1)
        strong = c.max(-1) - c.min(-1)
        return np.maximum(dark, np.clip(1.15 * strong, 0, 0.85)) * (1 - 0.95 * behind(target) * np.clip(1.3 - 4 * strong, 0, 1))         # and a wall of a strong colour has it
    return dark * (1 - 0.95 * behind(target))


def contours(target: np.ndarray) -> np.ndarray:
    """A picture of its edges as dark lines on white: what a pencil goes round, also where a light thing stands before a light wall."""
    g = blurred(grey(target), max(target.shape) / 650)
    gy, gx = np.gradient(g)
    steep = np.hypot(gx, gy)
    e = np.clip(steep / max(1e-4, float(np.percentile(steep, 98.5))), 0, 1) ** 0.8
    return np.repeat((1 - 0.8 * e)[..., None], 3, 2).astype(np.float32)


def fair(target: np.ndarray, now: np.ndarray, drawn: bool | None = None) -> np.ndarray:
    """What a painting is measured against: the reference; for a drawing (pencil, chalk, pen: `drawn`, or by itself on a sheet lighter than the
    reference's ground) the reference as it looks drawn on that sheet. A good pencil drawing of a photo had 0 of 100 (2026-12-24)."""
    sheet = np.array(rgb(paper_of(Image.fromarray((np.clip(now, 0, 1) * 255).astype(np.uint8)))), np.float32)
    if drawn is None:
        own = np.array(rgb(paper_of(Image.fromarray((np.clip(target, 0, 1) * 255).astype(np.uint8)))), np.float32)
        drawn = float(grey(sheet) - grey(own)) >= 0.12
    if not drawn:
        return target
    off = np.abs((now - now.mean(-1, keepdims=True)) - (sheet - sheet.mean())).max(-1)
    coloured = float((off > 0.06).mean()) > 0.02
    d = 0.8 * darkness(target, sheet, coloured)[..., None]
    return (sheet * (1 - d) + d * (np.clip(target.mean(-1, keepdims=True) * 0.8 + 1.5 * (target - target.mean(-1, keepdims=True)), 0, 1) if coloured else 0)).astype(np.float32)


def hatching(dark: np.ndarray, gap: float, angles, rng, allowed=None):
    """Parallel strokes over whatever is dark enough, a second and third layer crossing them only where it is darker still: [(path, strength)]."""
    h, w = dark.shape
    out = []
    for k, angle in enumerate(angles):
        least = 0.10 + 0.72 * k / max(1, len(angles))
        a = math.radians(angle + rng.normal(0, 2))
        way, across = np.array([math.cos(a), math.sin(a)]), np.array([-math.sin(a), math.cos(a)])
        reach, middle = 0.5 * math.hypot(w, h), np.array([w / 2, h / 2])
        t = np.arange(-reach, reach, 2.0)
        for off in np.arange(-reach, reach, gap):
            bend = rng.normal(0, 0.012) * gap
            line_ = middle + (off + rng.normal(0, 0.16 * gap)) * across + t[:, None] * way + (bend * np.sin(t / reach * 3 + rng.uniform(0, 6)))[:, None] * across
            x, y = line_[:, 0].astype(int), line_[:, 1].astype(int)
            inside = (x >= 0) & (x < w) & (y >= 0) & (y < h)
            d = np.zeros(len(t))
            d[inside] = dark[y[inside], x[inside]] * (1 if allowed is None else allowed[y[inside], x[inside]])
            on = np.flatnonzero(np.diff(np.r_[False, d > least + rng.uniform(-0.07, 0.07), False]))
            for i, j in zip(on[::2], on[1::2]):
                while j - i > 4:                                     # a hand's stroke is so long and no longer; the next begins a little within it
                    n = min(j - i, int(rng.uniform(22, 60) * gap / 2 / 2))
                    piece = line_[i:i + max(5, n)]
                    out.append((piece, float(np.clip(0.30 + 1.1 * (d[i:i + n].mean() - least), 0.22, 1))))
                    i += max(4, int(0.93 * n))
    return out


def thin(b: np.ndarray) -> np.ndarray:
    """Zhang-Suen: a line drawing reduced to lines one pixel wide."""
    b = np.pad(b.astype(np.uint8), 1)
    while True:
        gone = 0
        for phase in (0, 1):
            n = [np.roll(b, s, (0, 1)) for s in ((1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1))]
            total = sum(x.astype(np.uint8) for x in n)
            turns = sum(((n[k] == 0) & (n[(k + 1) % 8] == 1)).astype(np.uint8) for k in range(8))
            p2, p4, p6, p8 = n[0], n[2], n[4], n[6]
            sides = (p2 * p4 * p6 == 0) & (p4 * p6 * p8 == 0) if phase == 0 else (p2 * p4 * p8 == 0) & (p2 * p6 * p8 == 0)
            kill = (b == 1) & (total >= 2) & (total <= 6) & (turns == 1) & sides
            gone += int(kill.sum())
            b[kill] = 0
        if not gone:
            return b[1:-1, 1:-1].astype(bool)


def lines_of(target: np.ndarray, *, width: float, contrast: float, allowed=None, limit=2500, shortest=None, dim=False):
    """dim: a line counts by how much darker it is than what is round it, so that those within a shadow are found too. The dark lines a picture is drawn with, as a pen would follow them: [(path, width at each point, colour)], longest first."""
    g = grey(target)
    around = blurred(g, width * 1.6)
    dark = (around - blurred(g, 0.5)) > (contrast * np.clip(around / 0.4, 0.3, 1) if dim else contrast)
    if allowed is not None:
        dark &= allowed > 0.5
    # how far each dark pixel is from the paper: half the line's width there
    depth, cur = np.zeros(g.shape, np.float32), dark.copy()
    for _ in range(int(width) + 2):
        depth += cur
        p = np.pad(cur, 1)
        cur = cur & p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
        if not cur.any():
            break
    sk = thin(dark)
    ys, xs = np.nonzero(sk)
    left = {(int(x), int(y)) for x, y in zip(xs, ys)}
    ring = [(1, 0), (0, 1), (-1, 0), (0, -1), (1, 1), (-1, 1), (-1, -1), (1, -1)]
    degree = {p: sum((p[0] + a, p[1] + b) in left for a, b in ring) for p in left}
    out = []
    for start in sorted(left, key=lambda p: (degree[p] != 1, p)):
        if start not in left:
            continue
        path, p = [start], start
        left.discard(start)
        heading = None
        while True:
            nxt = [(p[0] + a, p[1] + b) for a, b in ring if (p[0] + a, p[1] + b) in left]
            if not nxt:
                break
            if heading:
                nxt.sort(key=lambda q: -((q[0] - p[0]) * heading[0] + (q[1] - p[1]) * heading[1]))
                if (nxt[0][0] - p[0]) * heading[0] + (nxt[0][1] - p[1]) * heading[1] < -0.2:
                    break                                 # the line turns back on itself: another stroke begins there
            p = nxt[0]
            left.discard(p)
            path.append(p)
            tail = path[-6] if len(path) > 6 else path[0]
            n = math.hypot(p[0] - tail[0], p[1] - tail[1]) or 1
            heading = ((p[0] - tail[0]) / n, (p[1] - tail[1]) / n)
        if len(path) >= (shortest if shortest is not None else max(4, width)):
            q = np.array(path, float)
            wide = np.array([depth[y, x] for x, y in path]) * 2
            k = min(9, len(q))
            smooth = np.stack([np.convolve(np.pad(v, (k // 2, k - 1 - k // 2), mode="edge"), np.ones(k) / k, "valid") for v in (q[:, 0], q[:, 1], wide)], 1)
            colour = np.median([target[y, x] for x, y in path], axis=0)
            out.append((smooth[:, :2] + 0.5, smooth[:, 2], tuple(float(v) for v in colour)))
    out.sort(key=lambda s: -len(s[0]))
    return out[:limit]


def simpler(points: np.ndarray, off: float) -> np.ndarray:
    """The same way with only the points that matter (Douglas-Peucker): none left out lies further than `off` from it."""
    keep, spans = {0, len(points) - 1}, [(0, len(points) - 1)]
    while spans:
        a, b = spans.pop()
        if b - a < 2:
            continue
        p, d = points[a], points[b] - points[a]
        rest = points[a + 1:b] - p
        n = math.hypot(*d)
        far = np.abs(rest[:, 0] * d[1] - rest[:, 1] * d[0]) / n if n else np.hypot(rest[:, 0], rest[:, 1])
        k = int(far.argmax())
        if far[k] > off:
            keep.add(a + 1 + k)
            spans += [(a, a + 1 + k), (a + 1 + k, b)]
    return points[sorted(keep)]


def patches(kinds: np.ndarray) -> np.ndarray:
    """Every connected patch of one kind gets a number of its own (by the runs of each row)."""
    h, w = kinds.shape
    parent, rows, out = [], [], np.zeros((h, w), np.int32)

    def root(i):
        while parent[i] != i:
            parent[i] = i = parent[parent[i]]
        return i
    for y in range(h):
        cuts = [0, *(np.nonzero(np.diff(kinds[y]))[0] + 1).tolist(), w]
        runs, above, k = [], rows[-1] if rows else [], 0
        for a, b in zip(cuts, cuts[1:]):
            me, kind = len(parent), int(kinds[y, a])
            parent.append(me)
            while k < len(above) and above[k][1] <= a:
                k += 1
            j = k
            while j < len(above) and above[j][0] < b:
                if above[j][3] == kind:
                    parent[root(me)] = root(above[j][2])
                j += 1
            runs.append((a, b, me, kind))
        rows.append(runs)
    for y, runs in enumerate(rows):
        for a, b, me, _ in runs:
            out[y, a:b] = root(me)
    return out


def rim(mask: np.ndarray) -> np.ndarray:
    """The outer edge of a patch, walked once round it."""
    m = np.pad(mask, 1)
    y, x = (int(v) for v in np.argwhere(m)[0])
    ring = [(0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1)]
    start, at, came, path = (y, x), (y, x), 0, [(x, y)]
    for _ in range(4 * int(mask.sum()) + 8):
        for s in range(1, 9):
            k = (came + s) % 8
            q = (at[0] + ring[k][0], at[1] + ring[k][1])
            if m[q]:
                # the next search begins behind: at the neighbour looked at just before this one
                at, came = q, (k + 5) % 8 if k % 2 == 0 else (k + 4) % 8
                break
        else:
            break
        if at == start:
            break
        path.append((at[1], at[0]))
    return np.array(path, float) - 0.5


def shapes_of(target: np.ndarray, count: int, paper, fine: int = 1) -> list[tuple[np.ndarray, tuple]]:
    """What a picture is built of, as a painter lays it in on the sheet `paper`: areas of one colour as (outline, colour),
    largest first, each lying on those before it. Of all its areas these are the `count` that bring the sheet closest to it.
    `fine`: how many times smaller than usual the things are that still count."""
    h, w = target.shape[:2]
    long = max(w, h) / fine
    picture = Image.fromarray((target * 255).astype(np.uint8))
    for _ in range(2):              # detail goes, edges stay where they are
        picture = picture.filter(ImageFilter.MedianFilter(2 * max(1, round(long / 250)) + 1))        # of 1 it ends the whole process
    seen = np.asarray(picture).astype(np.float32) / 255
    kinds = np.asarray(picture.quantize(9, method=Image.Quantize.MEDIANCUT, kmeans=3, dither=Image.Dither.NONE)).astype(np.int32)
    tone = grey(seen)
    steps = np.sort([tone[kinds == k].mean() for k in np.unique(kinds)])
    # One colour each, and everything darker or lighter than each step between them: a whole mountain as well as its shaded side.
    ways = [kinds, *((tone < (a + b) / 2).astype(np.int32) for a, b in zip(steps, steps[1:]))]
    masks = []                      # each in its own rectangle: a fine study has thousands
    for ids in map(patches, ways):
        flat = ids.ravel()
        order = np.argsort(flat, kind="stable")
        for own in np.split(order, np.nonzero(np.diff(flat[order]))[0] + 1):
            if len(own) >= 0.0004 * w * h / fine ** 2:
                ys, xs = own // w, own % w
                mask = np.zeros((ys.max() + 1 - ys.min(), xs.max() + 1 - xs.min()), bool)
                mask[ys - ys.min(), xs - xs.min()] = True
                masks.append((mask, int(ys.min()), int(xs.min())))
    found = []
    for mask, top, left in masks:
        edge = rim(mask) + (left, top)
        if len(edge) < 8:
            continue
        colour = np.median(seen[top:top + mask.shape[0], left:left + mask.shape[1]][mask], axis=0)
        half = len(edge) // 2
        way = np.concatenate([simpler(edge[:half + 1], long / 450)[:-1], simpler(edge[half:], long / 450)])
        x0, y0 = (max(0, int(v)) for v in way.min(0))
        full = Image.new("1", (min(w, int(way[:, 0].max()) + 2) - x0, min(h, int(way[:, 1].max()) + 2) - y0))
        ImageDraw.Draw(full).polygon([(x - x0, y - y0) for x, y in way], fill=1, outline=1)
        found.append((way, tuple(float(v) for v in colour), np.asarray(full), np.s_[y0:y0 + full.height, x0:x0 + full.width]))
    found.sort(key=lambda f: -int(f[2].sum()))

    def laid(least: float):
        """The areas that are worth at least this much, laid one on the other."""
        off = np.abs(seen - np.array(paper, np.float32)).mean(2)
        out = []
        for way, colour, full, part in found:
            better = np.abs(seen[part][full] - np.array(colour, np.float32)).mean(1)
            if float((off[part][full] - better).sum()) > least:
                off[part][full] = better
                out.append((way, colour))
        return out
    low, high = 0.0, float(w * h)
    if len(laid(low)) > count:
        for _ in range(16):
            middle = math.sqrt(max(low, 0.05) * high)
            low, high = (low, middle) if len(laid(middle)) <= count else (middle, high)
        return laid(high)
    return laid(low)


def study(picture: Image.Image, box, shapes: int, lines: int, first: tuple[int, int] = (1, 1), fine: int = 1) -> tuple[dict, Image.Image]:
    """An under-drawing of one part of a picture: its areas (S1, S2, ...) and lines (L1, ...) in canvas pixels, by name, and the
    sheet that shows them numbered. `first` are the numbers they begin with. `fine` looks 2 or 3 times as closely, for as many
    times more of them each way; with parts of their own instead, a seam showed where two of them met."""
    margin = 0
    if tuple(box) != (0, 0, *picture.size):         # a part is studied a little beyond its edge, and runs out there (wash: within)
        margin = max(8, round(0.07 * min(box[2] - box[0], box[3] - box[1])))
        box = (max(0, box[0] - margin), max(0, box[1] - margin), min(picture.width, box[2] + margin), min(picture.height, box[3] + margin))
    part = picture.crop(box).convert("RGB")
    long = max(part.size)

    def past(points, k):
        """Where an area meets the edge of the part it goes on beyond it, so that no rim dries there."""
        w, h, out = part.width * k, part.height * k, 0.12 * long * k
        return [(x - out if x <= 0.5 else x + out if x >= w - 1.5 else x, y - out if y <= 0.5 else y + out if y >= h - 1.5 else y) for x, y in points]

    def at(side):
        k = min(1.0, side / long) if long > side else min(side / long, 4.0)
        return k, np.asarray(part.resize((max(8, round(part.width * k)), max(8, round(part.height * k))), Image.Resampling.LANCZOS)).astype(np.float32) / 255
    out, sheets = {}, []
    side = (0.46 * SEEN / (part.width * part.height)) ** 0.5
    size = (max(8, round(part.width * side)), max(8, round(part.height * side)))
    place = lambda points, k: [[round(float(x) / k + box[0], 1), round(float(y) / k + box[1], 1)] for x, y in points]
    on_sheet = lambda points: [((x - box[0]) * side, (y - box[1]) * side) for x, y in points]
    ink = lambda colour: "#%02x%02x%02x" % tuple(int(round(max(0.0, min(1.0, v)) * 255)) for v in colour)
    marks = []

    def write(d, spots):
        for name, x, y in spots:
            d.text((min(max(x, 12), size[0] - 14), min(max(y, 8), size[1] - 10)), name, fill="black", font=font(13), anchor="mm", stroke_width=2, stroke_fill="white")
    if shapes:
        k, target = at(420 * fine)
        paper = paper_of(part)
        flat, ids = Image.new("RGB", size, paper), Image.new("I", size, -1)
        for n, (points, colour) in enumerate(shapes_of(target, shapes, rgb(paper), fine)):
            name = f"S{first[0] + n}"
            out[name] = {"points": place(past(points, k), k), "color": ink(colour), **({"within": [*box, margin]} if margin else {})}
            way = on_sheet(out[name]["points"])
            ImageDraw.Draw(flat).polygon(way, fill=out[name]["color"], outline="#ffffff" if grey(np.array(colour)) < 0.45 else "#555555")
            ImageDraw.Draw(ids).polygon(way, fill=n)
        seen = np.asarray(ids)
        for n in range(len(out)):
            ys, xs = np.nonzero(seen == n)
            if len(xs):                 # the number stands on a place where its area can be seen
                i = int(np.argmin((xs - xs.mean()) ** 2 + (ys - ys.mean()) ** 2))
                marks.append((f"S{first[0] + n}", int(xs[i]), int(ys[i])))
        if fine == 1:               # a thousand numbers would hide what they name
            write(ImageDraw.Draw(flat), marks)
        sheets.append(("areas S, largest first", flat))
    if lines:
        k, target = at(760 * fine)
        drawn, spots = Image.new("RGB", size, "#fbfaf7"), []
        d = ImageDraw.Draw(drawn)
        for n, (path, wide, colour) in enumerate(lines_of(target, width=3.6, contrast=0.04, limit=lines)):
            name, w = f"L{first[1] + n}", max(1.0, float(np.percentile(wide, 80)))
            kept = simpler(path, 0.8)
            press = np.interp(np.linspace(0, len(wide) - 1, 9), np.arange(len(wide)), wide) / w * 0.7
            out[name] = {"points": place(kept, k), "color": ink(colour), "size": round(max(1.4, w / k * 1.1), 1),
                         "pressure": [round(float(v), 2) for v in np.clip(press, 0.12, 1)]}
            way = on_sheet(out[name]["points"])
            d.line(way, fill=out[name]["color"], width=max(1, round(out[name]["size"] * side)))
            spots.append((name, *way[len(way) // 2]))
        if fine == 1:
            write(d, spots)
        sheets.append(("lines L, longest first", drawn))
    return out, side_by_side(sheets or [("nothing asked for", part)])


NAMED = re.compile(r"([SL])(?:(\d+)(?:-([SL]?)(\d+))?)?")


def names_in(said: str, drawing: dict) -> list[str]:
    """The names a list of them stands for: "S3", "L1-L12, L15", and "S" or "L" for all of that kind."""
    out = []
    for word in filter(None, re.split(r"[,\s]+", said.strip())):
        m = NAMED.fullmatch(word)
        if not m or m[3] and m[3] != m[1]:
            raise BrushError(f"{word!r} is no name of the under-drawing; points are [x, y] pairs, or names like \"S3\", \"L1-L12, L15\" or \"S\" for all areas")
        out += [f"{m[1]}{n}" for n in range(int(m[2]), int(m[4] or m[2]) + 1)] if m[2] else [n for n in drawing if n[0] == m[1]]
    return out


def lying_in(drawing: dict, box, done=()) -> list[str]:
    """The names that lie in the box, most of each, and are not painted yet. One that reaches far out of it waits for the rest: painted with a cliff,
    the large pale area below it looked like a mistake, and the model cut it away (2026-12-23)."""
    out = []
    for n, it in drawing.items():
        if n in done:
            continue
        lo, hi = np.min(it["points"], axis=0), np.max(it["points"], axis=0)
        within = np.maximum(0, np.minimum(hi, box[2:]) - np.maximum(lo, box[:2]) + 1) / (hi - lo + 1)
        if within[0] * within[1] >= 0.6:
            out.append(n)
    return out


def spelled(ops: list, drawing: dict, box=None, done=()) -> list:
    """The ops with every name of the under-drawing replaced by what it stands for: one op for each, in the reference's colour and
    line width unless the op says its own. With a box only the names that lie in it; those in `done` are left out unless the op
    gives them a look of its own. So a picture is painted thing by thing, and nothing twice."""
    out, wrong = [], []
    for i, o in enumerate(ops):
        said = o.get("points")
        if isinstance(said, list) and any(isinstance(p, str) for p in said):
            said = ", ".join(map(str, said))
        if not isinstance(said, str):
            out.append(o)
            continue
        try:
            names = names_in(said, drawing)
        except BrushError as e:
            wrong.append(f"ops[{i}].points: {e}")
            continue
        missing = [n for n in names if n not in drawing]
        if missing or not names:
            wrong.append(f"ops[{i}].points: the under-drawing has no {', '.join(missing[:6]) or said}" + (
                "; image_study makes one" if not drawing else f"; it has {ranges(drawing)}"))
            continue
        here = set(lying_in(drawing, box)) if box else drawing
        names = [n for n in names if n in here]
        left = [n for n in names if not (n in done and set(o) <= {"do", "points", "op"})]
        # Areas said one by one that are all painted are meant once more: a statue under a lay-in of everything could not be gone over (2026-12-26).
        names = left or (names if re.search(r"\d", said) else [])
        widest = max((drawing[n]["size"] for n in names if n[0] == "L"), default=0)
        for n in names:
            it = drawing[n]
            own = {"points": it["points"], "color": it["color"], **({"straight": True} if n[0] == "S" and "straight" in FIELDS.get(o.get("do"), ("straight",)) else {})}
            if n[0] == "L":
                own |= {k: it[k] for k in (("size", "pressure") if o.get("do") == "stroke" else ())}
            elif o.get("do") == "wash":
                own |= {"opacity": 0.9, "edge": "wet", **({"within": it["within"]} if "within" in it else {})}
            else:                       # an area's edge or its texture: darker than the area itself
                own |= {"color": "#%02x%02x%02x" % tuple(int(v * 0.5 * 255) for v in rgb(it["color"])), **({"closed": True} if o["do"] == "stroke" else {})}
            asked = {k: v for k, v in o.items() if k != "points"}
            # A look asked for many at once keeps what makes them different: one width for a thousand lines, or one wide soft edge for areas
            # large and small, had smeared a whole mountain (2026-12-23).
            if n[0] == "L" and "size" in asked and o["do"] == "stroke":
                asked["size"] = max(0.5, it["size"] * asked["size"] / widest)
            if n[0] == "S" and o["do"] == "wash" and asked.get("edge_width"):
                asked["edge_width"] = min(asked["edge_width"], 0.06 * min(np.ptp(np.array(it["points"], float), axis=0)))
            out.append({"name": n, **own, **asked})
    if wrong:
        raise BrushError("; ".join(wrong[:6]))
    if not out:
        raise BrushError("none of these names is left to paint there: each is painted once, where it lies" + (", and those you said may lie outside this area" if box else "")
                         + "; say the ones you mean one by one (S12, S15-S20) or give a color to go over them again")
    return out


def tops(drawing: dict, names, size) -> np.ndarray:
    """Of each pixel the number, in the order of the under-drawing, of the last of these names that lies on it; 0 where none does."""
    sheet = Image.new("I", size, 0)
    pen = ImageDraw.Draw(sheet)
    for i, (n, it) in enumerate(drawing.items(), 1):
        points = [(float(x), float(y)) for x, y in it["points"]] if n in names else []
        if n[0] == "L" and points:
            pen.line(points, fill=i, width=max(1, round(it["size"])))
        elif len(points) > 2:
            pen.polygon(points, fill=i)
    return np.asarray(sheet)


def grounded(ops: list, drawing: dict, done, size) -> list:
    """The ops so that the parts of a picture can be painted in any order and look as if painted at once: a wash painted late goes round what lies
    there already and belongs over it, and a thing gets the larger washes it stands on, as far as it reaches. Without its ground a cliff was too pale;
    with the whole of it, a large grey area stood under the cliff and the model cut it away (2026-12-23)."""
    new = {o["name"] for o in ops if "name" in o}
    if not new:
        return ops
    order = {n: i for i, n in enumerate(drawing, 1)}
    before, now = tops(drawing, done, size), tops(drawing, new, size)
    out = [{**o, "shown": before < order[o["name"]]} if o.get("name", "L")[0] == "S" and o["name"] not in done and o["do"] == "wash" else o for o in ops]
    plain = [i for i, o in enumerate(out) if "shown" in o and o["color"] == drawing[o["name"]]["color"]]
    if not plain:
        return out
    like = {k: v for k, v in out[plain[0]].items() if k not in ("name", "points", "color", "shown", "within")}
    ground = []
    for n, it in drawing.items():
        if n[0] == "L" or n in new or n in done:
            continue
        x0, y0, x1, y1 = (int(v) for f, side in ((np.min, 0), (np.max, 1)) for v in np.clip(f(it["points"], axis=0) + side, 0, size))
        if (now[y0:y1, x0:x1] > order[n]).any():
            shown = (now > order[n]) & (before < order[n])
            if shown.any():
                ground.append((order[n], {**like, "points": it["points"], "color": it["color"], "shown": shown, **({"within": it["within"]} if "within" in it else {})}))
    washes = sorted([*ground, *((order[out[i]["name"]], out[i]) for i in plain)], key=lambda w: w[0])
    rest = [o for i, o in enumerate(out) if i not in set(plain)]
    return [*rest[:plain[0]], *(o for _, o in washes), *rest[plain[0]:]]


def counted(names) -> str:
    """12 areas and 30 lines."""
    n = [sum(1 for x in names if x[0] == kind) for kind in "SL"]
    return " and ".join(f"{k} {what}{'s' if k != 1 else ''}" for k, what in zip(n, ("area", "line")) if k)


def spans(names) -> str:
    """S1-S4, S9, L2-L40: exactly these names."""
    names, out = list(names), []
    for kind in "SL":
        have = sorted({int(n[1:]) for n in names if n[0] == kind})
        starts = [n for n in have if n - 1 not in set(have)]
        ends = [n for n in have if n + 1 not in set(have)]
        out += [f"{kind}{a}" if a == b else f"{kind}{a}-{kind}{b}" for a, b in zip(starts, ends)]
    return ", ".join(out)


def where(points, size) -> str:
    """Upper left, large: the place and extent of an area or a line on a canvas of this size, in words."""
    lo, hi = ([min(max(f(p[i] for p in points), 0), size[i]) for i in (0, 1)] for f in (min, max))
    row, column = (names[min(2, int(3 * (lo[i] + hi[i]) / 2 / size[i]))] for i, names in ((1, ("top", "middle", "bottom")), (0, ("left", "centre", "right"))))
    share = max((hi[i] - lo[i]) / size[i] for i in (0, 1))
    return f"{row} {column}, " + ("right across" if share > 0.8 else "large" if share > 0.4 else "medium" if share > 0.15 else "small")


def ranges(names) -> str:
    """S1-S30, L1-L40."""
    out = []
    for kind in "SL":
        have = sorted(int(n[1:]) for n in names if n[0] == kind)
        if have:
            out.append(f"{kind}{have[0]}-{kind}{have[-1]}" if len(have) > 1 else f"{kind}{have[0]}")
    return ", ".join(out)


# --- what a call asks for --------------------------------------------------------------------------------------------------
FIELDS = {
    "stroke": {"points", "brush", "size", "color", "opacity", "pressure", "rough", "straight", "closed", "erase"},
    "wash": {"points", "color", "opacity", "edge", "edge_width", "fade", "fade_to", "color_to", "rough", "straight", "mottle", "erase"},
    "dots": {"points", "brush", "size", "color", "opacity", "vary", "erase"},
    "texture": {"points", "brush", "size", "color", "opacity", "pressure", "length", "spacing", "direction", "follow", "vary", "rough", "straight", "erase"},
    "hill": {"points", "foot", "color", "opacity", "size", "rough", "detail", "light"},                    # these are made of the others: things.py, faces.py, animals.py, flowers.py
    "tree": {"points", "kind", "color", "color_to", "opacity", "size"},
    "face": {"points", "hair", "turn", "mouth", "age", "jaw", "color", "color_to", "skin", "clothes", "eyes", "style", "brush", "size", "opacity", "light"},
    "flower": {"points", "kind", "color", "color_to", "leaf", "size", "brush", "opacity"},
    "animal": {"points", "kind", "turn", "color", "color_to", "brush", "opacity", "light", "outline"},
    "hand": {"points", "kind", "turn", "skin", "color", "style", "brush", "size", "opacity", "light"},
    "figure": {"points", "kind", "hair", "turn", "mouth", "age", "jaw", "color", "color_to", "skin", "clothes", "eyes", "style", "brush", "size", "opacity", "light"},
    "form": {"points", "parts", "color", "color_to", "opacity", "size", "brush", "light", "outline", "rough", "straight"},
}
TREES = ("pine", "leafy", "willow", "bare", "bamboo")
FLOWERS = ("peony", "lotus", "daisy", "chrysanthemum", "plum")
ANIMALS = ("cat", "dog", "horse", "bird", "fish")
HANDS = ("open", "pointing", "fist", "holding", "wave", "peace")
FIGURES = ("standing", "walking", "sitting", "running", "reaching", "dancing", "crouching")
STYLES = ("natural", "anime")
HAIR = ("long", "bob", "short", "tied", "none")
EDGES = ("soft", "wet", "dry", "hard")


def unsteady(o: dict) -> bool:
    """A line told by its two ends, or as good as that, is not meant to be ruled: glints on the sea came out as the rungs of a ladder (2026-12-25)."""
    if o["do"] != "stroke" or "name" in o or len(o["points"]) > 4 or any(o.get(k) for k in ("straight", "rough", "closed", "erase")):
        return False
    p = np.asarray(o["points"], float)
    way = p[-1] - p[0]
    long = float(np.hypot(*way))
    return long > 12 and np.abs((p - p[0]) @ np.array([-way[1], way[0]])).max() / long < 0.03 * long


def stiff(ops: list, size) -> list:
    """The numbers of the strokes made by hand that run as if along a ruler: over a mountain three such lines read as scratches, and the model that
    had read four points of a ridge off the picture took them for its bones (2026-12-23)."""
    out = []
    for i, o in enumerate(ops, 1):
        if o["do"] != "stroke" or "name" in o or any(o.get(k) for k in ("straight", "rough", "closed", "erase")):
            continue
        p = np.asarray(o["points"], float)
        way = p[-1] - p[0]
        long = float(np.hypot(*way))
        if long > 0.08 * max(size) and np.abs((p - p[0]) @ np.array([-way[1], way[0]])).max() / long < 0.03 * long:
            out.append(i)
    return out


def check(ops: list, width: int, height: int) -> None:
    """Every mistake of a call, in the caller's terms, before anything is painted."""
    wrong, beside = [], "lies wholly beside the sheet, which is {} x {} units".format(*units((width, height)))

    def on_it(pts, pad=0.0) -> bool:
        lo, hi = np.min(pts, 0) - pad, np.max(pts, 0) + pad
        return bool(np.all(hi > 0) and np.all(lo < (width, height)))
    for i, o in enumerate(ops):
        at = f"ops[{i}]"
        do = o.get("do")
        if do not in FIELDS:
            wrong.append(f"{at}.do is one of {', '.join(FIELDS)}, not {do!r}")
            continue
        extra = sorted(set(o) - FIELDS[do] - {"do", "within", "name", "made", "keep", "op"})
        if extra:
            wrong.append(f"{at} ({do}) has no {', '.join(extra)}; it takes {', '.join(sorted(FIELDS[do]))}")
        if "parts" in FIELDS[do] and o.get("parts"):
            if not isinstance(o["parts"], list) or not all(isinstance(part, list) and part and all(isinstance(c, list) and len(c) == 3 and all(isinstance(v, (int, float)) for v in c) and c[2] > 0
                                                                                                for c in part) for part in o["parts"]):
                wrong.append(f"{at}.parts is a list of parts, each a list of circles [x, y, radius]")
            elif not on_it([[x + k * r, y + k * r] for part in o["parts"] for x, y, r in part for k in (-1, 1)]):
                wrong.append(f"{at} {beside}")
            continue
        pts = o.get("points")
        least = 1 if do in ("stroke", "dots") else 2 if do in ("hill", "tree", "face", "hand", "figure", "animal", "flower") else 3
        if not isinstance(pts, list) or len(pts) < least or not all(
                isinstance(p, list) and len(p) == 2 and all(isinstance(v, (int, float)) for v in p) for p in pts):
            wrong.append(f"{at}.points is a list of at least {least} [x, y] pair{'s' if least > 1 else ''}")
        elif not on_it(pts, float(o.get("size") or 12)):
            wrong.append(f"{at} {beside}")
        if do != "wash" and o.get("brush", "ink-brush") not in KIT and o.get("brush") not in every_brush():
            wrong.append(f"{at}.brush {o.get('brush')!r} does not exist; brushes: {', '.join(KIT)}")
        if do != "wash" and not isinstance(o.get("pressure", "taper"), list) and o.get("pressure", "taper") not in PRESSURES:
            wrong.append(f"{at}.pressure is one of {', '.join(PRESSURES)} or a list of numbers 0..1")
        for key, among in (("edge", EDGES), ("fade", tuple(TOWARDS)), ("kind", {"animal": ANIMALS, "flower": FLOWERS, "hand": HANDS, "figure": FIGURES}.get(do, TREES)), ("hair", HAIR), ("style", STYLES), ("light", ("left", "right"))):
            if o.get(key) is not None and o[key] not in among:
                wrong.append(f"{at}.{key} is one of {', '.join(among)}")
        for key in ("color", "color_to", "skin", "clothes", "eyes", "leaf"):
            if o.get(key) is not None and not (key in ("leaf", "clothes") and o[key] == "none"):
                try:
                    rgb(o[key])
                except BrushError as e:
                    wrong.append(f"{at}.{key}: {e}")
    if wrong:
        raise BrushError("; ".join(wrong[:6]) + (f"; and {len(wrong) - 6} more" if len(wrong) > 6 else ""))


def glow(surface: Surface, x: float, y: float, r: float, tint, opacity: float, erase: bool):
    """Light about a point: full in its middle, nothing at r."""
    x0, y0, x1, y1 = box = surface.clip((x - r, y - r, x + r + 1, y + r + 1))
    if x1 <= x0 or y1 <= y0:
        return None
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    a = np.clip(1 - ((xx - x) ** 2 + (yy - y) ** 2) / max(r, 1) ** 2, 0, 1) ** 2 * opacity
    if erase:
        surface.write(x0, y0, surface.read(box) * (1 - a[..., None]))
    else:
        surface.over(x0, y0, tint, a)
    return box


def rubbed(surface: Surface, path, size: float, opacity: float, soft: bool = False):
    """A clean eraser drawn along path, soft towards its edge if asked. With the grain of the watercolour brush, five calls went after what it had left, and
    with the airbrush three saw nothing change (2026-12-24)."""
    lo, hi = path.min(0) - size / 2 - 1, path.max(0) + size / 2 + 1
    x0, y0, x1, y1 = box = surface.clip((*lo, *hi))
    if x1 <= x0 or y1 <= y0:
        return None
    m = Image.new("L", (2 * (x1 - x0), 2 * (y1 - y0)))
    d, pts = ImageDraw.Draw(m), [(2 * (x - x0), 2 * (y - y0)) for x, y in path]
    d.line(pts, fill=255, width=max(1, round(2 * size)), joint="curve")
    for x, y in (pts[0], pts[-1]):
        d.ellipse((x - size, y - size, x + size, y + size), fill=255)
    gone = np.asarray(m.resize((x1 - x0, y1 - y0), Image.Resampling.BOX), np.float32) / 255
    if soft:
        gone = np.clip(2 * blurred(gone, size / 6) - 1, 0, 1)
    gone = gone[..., None] * opacity
    surface.write(x0, y0, surface.read(box) * (1 - gone))
    return box


def join(a, b):
    return b if a is None else a if b is None else (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


class Beside:
    """Holds each op painted by hand against the reference as soon as it is there, and takes back what plainly spoils it: highlights set by eye ran
    beside a face and a collar as white wires, and thick short dabs went over still water (2026-12-25). The call answered with one number for all of
    them, and they stayed. Ops by name are exact and what is built (a face, a hill) is another thing than the reference: neither is judged."""
    KINDS = {"stroke", "dots", "texture", "wash"}
    AWAY, SEEN, NEAR = 0.5, 0.025, 0.13      # share of the change that leads away; how much of it is visible; how near the place has to be to the reference already

    def __init__(self, target: np.ndarray, under: np.ndarray):
        self.target, self.under, self.off, self.undone = target, under, [], 0

    def judges(self, o: dict) -> bool:
        return o["do"] in self.KINDS and not o.get("keep") and "name" not in o and "made" not in o

    def seen(self, layer, box):
        x0, y0, x1, y1 = box
        return layer[..., :3] + self.under[y0:y1, x0:x1] * (1 - layer[..., 3:])

    def spoils(self, was, now, box) -> dict | None:
        x0, y0, x1, y1 = box
        t, a, b = self.target[y0:y1, x0:x1], self.seen(was, box), self.seen(now, box)
        change = np.abs(b - a)
        m = change.max(2) > 0.01
        if m.sum() < 4:
            return None
        before, after = np.abs(a - t).mean(2)[m], np.abs(b - t).mean(2)[m]
        away = float((after - before).sum() / change.mean(2)[m].sum())
        if away < self.AWAY or np.percentile(change.max(2)[m], 95) < self.SEEN or before.mean() > self.NEAR:
            return None
        return {"away": round(away, 2), "to": self.where(b, m, box, float(after.mean()))}

    def where(self, b, m, box, err) -> list | None:
        """How far off it is, in units (across, down), when the reference has just this close by."""
        h, w = self.target.shape[:2]
        ys, xs = np.nonzero(m)
        pick = np.random.default_rng(0).permutation(len(ys))[:400]
        ys, xs = ys[pick], xs[pick]
        c, far = b[ys, xs], 0.03 * max(w, h)
        best, at = 0.45 * err, None
        for dy in np.linspace(-far, far, 25).round().astype(int):
            for dx in np.linspace(-far, far, 25).round().astype(int):
                y, x = ys + box[1] + dy, xs + box[0] + dx
                if y.min() < 0 or x.min() < 0 or y.max() >= h or x.max() >= w:
                    continue
                e = float(np.abs(c - self.target[y, x]).mean())
                if e < best:
                    best, at = e, [round(1000 * int(dx) / max(w, h)), round(1000 * int(dy) / max(w, h))]
        return at if at and any(at) else None


def paint(surface: Surface, ops: list, seed: int = 0, beside: Beside | None = None, first: int = 0):
    """Carry out the ops in order; yields the rectangle each stroke touched."""
    if beside:
        for i, o in enumerate(ops):
            if not beside.judges(o):
                yield from paint(surface, [o], seed, first=i)
                continue
            before, box, n = surface.read(), None, 0
            for area in paint(surface, [o], seed, first=i):
                box, n = join(box, area), n + 1
                yield area
            box = box and surface.clip(box)
            if not box or box[2] <= box[0] or box[3] <= box[1]:
                continue
            was = before[box[1]:box[3], box[0]:box[2]]
            if bad := beside.spoils(was, surface.read(box), box):
                surface.write(*box[:2], was)
                beside.off.append({"op": o.get("op", i + 1), **bad})
                beside.undone += n + 1
                yield box
        return
    for i, o in enumerate(ops, first):
        rng = np.random.default_rng([seed, i])
        if o["do"] == "tones":                                 # what a form is worked out to look like, by dabs or by hatching
            if "target" in o:
                was = surface.read(o["box"])
                yield from follow(surface, o["target"], np.full_like(o["target"], 1.0), step="forms", brush=o["brush"], size=o.get("size"), allowed=o["allowed"], opacity=o.get("opacity"),
                                  seed=int(rng.integers(1 << 30)), box=o["box"], long=2.4 * o["long"])
                # Its edge is cut in, as painters do, uneven by a hair: dabs as wide as a window frame hung over the car's roof like fringes (2026-12-24).
                edge = np.clip(5 * (blurred(o["cover"], 0.8 + 0.002 * o["long"]) - 0.5 + 0.10 * field(*o["cover"].shape, rng, 7, 2)) + 0.5, 0, 1)[..., None]
                surface.write(*o["box"][:2], was * (1 - edge) + surface.read(o["box"]) * edge)
                yield tuple(o["box"])
                continue
            for gap, most, angles in (HATCH["forms"], HATCH["details"]):
                gap = 2.4 * float(o["size"]) if o.get("size") else max(3.0, 1.5 * gap * o["long"])
                hand = Brush(o["brush"], o["color"], gap / 2.4, 1.0)
                for path, k in hatching(o["dark"] * most if most < 1 else np.where(o["dark"] > 0.45, o["dark"], 0), gap, angles, rng):
                    yield draw(surface, hand, path + o["box"][:2], np.interp(np.linspace(0, 1, len(path)), [0, 0.12, 0.7, 1], [0.35, 0.8, 0.7, 0.15]) * k * 0.9 * o["opacity"])
            continue
        size, length, spacing, _ = texture_of(o) if o["do"] == "texture" else (float(o.get("size") or 12), 0, 0, 1)
        opacity = float(o.get("opacity", 0.6 if o["do"] == "wash" else 1.0))
        thinly = min(1.0, 2.5 * (1 - opacity))                 # water runs unevenly, paint that is to cover does not: a window at 0.95 let the car's red through in blotches (2026-12-24)
        colour = o.get("color") or "#1f1c1a"
        shape = {"rough": float(o.get("rough") or 0), "straight": bool(o.get("straight"))}
        if o["do"] == "wash":
            p = np.asarray(o["points"], float)
            if "made" in o and (p.max(0).min() < 0 or p[:, 0].min() > surface.w or p[:, 1].min() > surface.h):
                continue                                       # a petal of a flower that grows out of the sheet: the rest of it is painted
            yield wash(surface, o["points"], colour, opacity=opacity, edge=o.get("edge") or "soft", edge_width=o.get("edge_width"),
                       fade=o.get("fade"), fade_to=float(o.get("fade_to") or 0), color_to=o.get("color_to"),
                       mottle=float(o.get("mottle", 0.35 * thinly)), grain=0.15 * thinly, erase=bool(o.get("erase")), within=o.get("within"), shown=o.get("shown"), rng=rng, **shape)
            continue
        brush = o.get("brush") or "ink-brush"
        if o["do"] == "stroke" and o.get("erase"):
            yield rubbed(surface, line(o["points"], max(1.5, size / 6), closed=bool(o.get("closed")), **shape), size, opacity, brush in ("soft", "wash", "blend"))
            continue
        brush = Brush(brush, colour, size, opacity, bool(o.get("erase")))
        if o["do"] == "stroke":
            if "made" not in o and unsteady(o) and math.dist(o["points"][0], o["points"][-1]) < 0.15 * max(surface.w, surface.h):       # a horizon is level
                shape["rough"] = min(1.0 + 0.35 * size, 0.02 * math.dist(o["points"][0], o["points"][-1]))
            path = line(o["points"], max(1.5, size / 6), closed=bool(o.get("closed")), **shape)
            press = pressures(o.get("pressure") or "taper", path, size, rng)
            if "made" not in o:                                # hills and trees are tuned to the brush as it is
                brush.held(press)
            yield draw(surface, brush, path, press)
            continue
        if o["do"] == "dots":                                  # each point a touch of its own: moss, leaves, pebbles, lights
            vary = float(o.get("vary", 0.5))
            for x, y in o["points"]:
                k, turn, long = 1 + vary * (rng.random() - 0.6), rng.normal(1.0, 0.2 + 0.5 * vary), 0.25 + 0.7 * vary * rng.random()
                if o.get("brush") == "soft":                   # a glow: a sun, a lamp, a light in the mist. The airbrush left a tenth of the colour, so suns got square halos (2026-12-24)
                    yield glow(surface, x, y, size * k / 2, brush.tint, opacity, bool(o.get("erase")))
                    continue
                brush.size(size * k)
                path = np.array([x, y]) + np.linspace(-long, long, 9)[:, None] * size * k * np.array([math.cos(turn), math.sin(turn)])
                yield draw(surface, brush, path, np.array([0.3, 0.65, 0.9, 1, 1, 0.95, 0.75, 0.5, 0.3]) * (1 - 0.3 * vary * rng.random()))
            continue
        for path, hold in marks_in(o["points"], size=size, length=length, spacing=spacing, direction=float(o.get("direction", 90)), follow=bool(o.get("follow")),
                                   vary=float(o.get("vary", 0.5)), rng=rng, patchy=o.get("brush") != "needles", **shape):
            yield draw(surface, brush, path, pressures(o.get("pressure") or "press", path, size, rng) * hold)


# Each step of painting from a picture: (brush, width as a share of the canvas's long side, difference that is worth a stroke,
# opacity, how far a stroke may run in brush widths). Large and wet first, then smaller and firmer, as a painter works.
STEPS = {
    "tones": [("wash", 0.070, 0.025, 1.0, 10), ("wash", 0.036, 0.03, 1.0, 10), ("oil", 0.021, 0.045, 0.8, 10)],
    "forms": [("oil", 0.0125, 0.05, 0.8, 10), ("oil", 0.0075, 0.055, 0.85, 12)],
    "details": [("oil", 0.0045, 0.055, 0.9, 12), ("oil", 0.0028, 0.055, 0.95, 12), ("ink-pen", 0.0012, 0.05, 1.0, 14), ("ink-pen", 0.0012, 0.05, 1.0, 14)],
    "lines": [("ink-brush", 0.0045, 0.045, 0.9, 0), ("ink-brush", 0.0024, 0.05, 0.9, 0)],
}


FIRM = {"oil", "acrylic", "split-brush"}                    # brushes whose dabs keep an edge


WET = {"watercolor": {"tones": (70, 1), "forms": (540, 3)}, "wash": {"tones": (70, 1), "forms": (540, 3)}}          # how many areas, how fine


def part_edge(allowed) -> float:
    """How wide the seam is in which a part painted finer goes over into what lies around it."""
    ys, xs = (np.nonzero(allowed.max(k) > 0.5)[0] for k in (1, 0))
    return max(4.0, 0.06 * min(np.ptp(ys), np.ptp(xs))) if len(ys) else 4.0


def around(box, size) -> list[int]:
    """The box and its seam: a part repainted up to its very border stood in a coarse picture as a rectangle (2026-12-26)."""
    x0, y0, x1, y1 = box
    e = max(4, round(0.06 * min(x1 - x0, y1 - y0)))
    return [max(0, x0 - e), max(0, y0 - e), min(size[0], x1 + e), min(size[1], y1 + e)]


def broader(step, size, long) -> float:
    """How many times its own a step's brushes are, when the broadest is to be `size`. The finer ones after it go along: one broad brush for a whole
    step left no brush that could draw a face or a fold (a statue made mush of, 2026-12-26). For fine drawing there is an end to it."""
    return min(float(size) / (max(s[1] for s in STEPS[step]) * long), 4 if step in ("tones", "forms") else 2) if size else 1.0


def follow(surface: Surface, target: np.ndarray, under: np.ndarray, *, step: str, brush=None, size=None, colour=None, allowed=None, opacity=None, seed=0, box=None, long=None, painted=False):
    """Paint what target (h, w, 3) shows onto the layer that lies over `under`. Yields the rectangle of each stroke. box: they are this part of
    the canvas; long: the size of what is painted, which its strokes are measured by. painted: colour lies there already, so a pen adds the
    lines it lacks; on bare paper it goes round everything."""
    sketch = brush in SKETCH and not painted
    rng = np.random.default_rng(seed)
    whole = max(surface.w, surface.h)
    if long is None and allowed is not None and not sketch and brush not in SKETCH:       # close up a painter takes finer brushes
        ys, xs = (np.nonzero(allowed.max(k) > 0.5)[0] for k in (1, 0))
        if len(ys) and len(xs):
            long = min(whole, max(whole / 4, 2.2 * max(np.ptp(ys), np.ptp(xs))))
    long = long or whole
    shift = np.array(box[:2] if box else (0, 0), float)

    def now():
        a = surface.read(box) if box else surface.read()
        return a[..., :3] + under * (1 - a[..., 3:])
    if brush in SKETCH and step != "lines":
        gap, most, angles = HATCH[step]
        gap = 2.4 * float(size) if size else max(3.2, (1.0 if colour else 0.85) * gap * long)          # colour is laid closer and pressed harder than graphite
        width = float(size) if size else max(1.2, (0.42 if colour else 0.55) * gap)
        paper = np.median(under.reshape(-1, 3)[::97], axis=0)
        have = now()
        there = np.clip((grey(np.array(paper)) - blurred(grey(have), 1.5 * gap)) / max(0.1, float(grey(np.array(paper))) - 0.12), 0, 1)
        if not colour:
            there = np.maximum(there, 0.7 * blurred(have.max(-1) - have.min(-1), 1.5 * gap))
        want = darkness(target, paper, not colour)
        hand = Brush(brush, colour or "#2b2927", width, 1.0)
        for path, k in hatching(np.clip(want * most - 0.8 * there, 0, 1) if step != "details" else np.where(want > there + 0.12, want, 0), gap, angles, rng, allowed):
            if not colour:                       # coloured pencils
                x, y = path[len(path) // 2].astype(int)
                c = target[y, x]
                hand.colour(tuple(float(v) for v in np.clip(c.mean() * 0.8 + 1.5 * (c - c.mean()), 0, 1)))
            yield draw(surface, hand, path + shift, np.interp(np.linspace(0, 1, len(path)), [0, 0.12, 0.7, 1], [0.35, 0.8, 0.7, 0.15]) * (k if colour else min(1.0, 1.3 * k)) * float(opacity or 0.9))
        return
    if brush in WET and step in WET[brush] and not size and not colour:          # water runs into areas; ten thousand small wet strokes looked like oil
        shapes, fine = WET[brush][step]
        picture = Image.fromarray((np.clip(target, 0, 1) * 255).astype(np.uint8))
        ys, xs = (np.nonzero(allowed.max(a) > 0.5)[0] for a in (1, 0)) if allowed is not None else ((0, surface.h - 1), (0, surface.w - 1))
        drawing, _ = study(picture, (int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1), shapes, 0, fine=fine)
        washes = grounded(spelled([{"do": "wash", "points": "S"}], drawing, None, set()), drawing, set(), (surface.w, surface.h))
        yield from paint(surface, [{**o, **({"opacity": float(opacity)} if opacity is not None else {})} for o in washes], seed)
        return
    times = broader(step, size, long)
    soft = None if allowed is None or allowed.min() > 0.5 or sketch else np.clip(2 * blurred(allowed.astype(np.float32), part_edge(allowed) / 2) - 0.5, 0, 1)[..., None]
    for name, share, error, strength, reach in STEPS[step]:
        # The pen that ends the fine drawing stays a pen: with one oil brush for all of it no fold or brick came out (2026-12-26).
        pen = step == "details" and name == "ink-pen"
        width = max(2.0 if long == whole else 1.2, (1 if pen else times) * share * long)
        strength = float(opacity) if opacity is not None else strength
        error *= (long / whole) ** 0.8                          # and sees smaller differences
        limit = int(min(9000 if share > 0.002 or size else 16000, max(600, 0.9 * target.shape[0] * target.shape[1] / (width * 0.55) ** 2)))
        if step == "lines":
            found = [(p, c, np.clip(w / max(1.0, float(np.percentile(w, 80))) * 0.7, 0.12, 1), max(1.4, float(np.percentile(w, 80)) * 1.1))
                     for p, w, c in lines_of(contours(target) if sketch else target, width=width, contrast=0.09 if sketch else error, allowed=allowed, limit=limit, dim=not sketch,
                                              shortest=None if sketch else 2.5 * width)]
        else:
            found = [(spline(p, max(1.5, width / 6)) if len(p) > 1 else np.array([p[0], p[0] + 1.0]), c, None, width)
                     for p, c in strokes_from(target, now(), size=width, error=error, reach=reach, rng=rng, allowed=allowed, limit=limit)]
        # area by area, as a hand works, rather than all over the sheet at once
        block = long / 5
        found.sort(key=lambda f: (int(f[0][0][1] / block), int(f[0][0][0] / block) * (-1 if int(f[0][0][1] / block) % 2 else 1)))
        hand = Brush(name if pen else brush or name, colour or "#000000", width, strength)
        found_it = surface.read(box) if found and not sketch and not colour and step != "lines" else None
        for path, c, press, w in found:
            if sketch:
                c = target[tuple(np.clip(path[len(path) // 2][::-1].astype(int), 0, np.array(target.shape[:2]) - 1))] * 0.45
            if not colour:
                hand.colour(tuple(float(v) for v in c))
            hand.size(w)
            about = surface.clip((*(path.min(0) + shift - 2 * w - 4), *(path.max(0) + shift + 2 * w + 4))) if step == "lines" and not sketch and not colour else None
            was = surface.read(about) if about else None
            touched = draw(surface, hand, path + shift, pressures("taper", path, w, rng) * 0.4 + 0.5 if press is None else press)
            if about:                                          # a line the brushes had drawn already is not gone over: 97 of 100 became 95 by it
                x0, y0, x1, y1 = (int(v - shift[k % 2]) for k, v in enumerate(about))
                off = [np.abs(a[..., :3] + under[y0:y1, x0:x1] * (1 - a[..., 3:]) - target[y0:y1, x0:x1]).sum() for a in (was, surface.read(about))]
                if off[1] >= off[0]:
                    surface.write(*about[:2], was)
                    continue
            yield touched
        if found and (name if pen else brush or name) in FIRM and not colour:
            yield from blended(surface, target, width=width, shift=shift, allowed=allowed, block=block)
        if found_it is not None:
            # No pass leaves a place worse than it found it: large tones laid once more over a finished statue had blurred it, 84 of 100 to 79 (2026-12-26).
            seen = lambda a: blurred(np.abs(a[..., :3] + under * (1 - a[..., 3:]) - target).mean(2), max(1.0, 0.3 * width))
            is_now = surface.read(box)
            back = blurred((seen(is_now) > seen(found_it) + 0.004).astype(np.float32), max(1.0, 0.3 * width))[..., None]
            if soft is not None:
                back = np.maximum(back, 1 - soft)
            surface.write(int(shift[0]), int(shift[1]), is_now * (1 - back) + found_it * back)
            yield int(shift[0]), int(shift[1]), int(shift[0]) + target.shape[1], int(shift[1]) + target.shape[0]
        if size or sketch:
            return


# --- looking ----------------------------------------------------------------------------------------------------------------
def fitted(picture: Image.Image, width: int, height: int) -> tuple[Image.Image, str | None]:
    """The reference at the canvas's size; a different shape is cropped about its centre, and said."""
    p = picture.convert("RGB")
    k = max(width / p.width, height / p.height)
    note = None
    if abs(width / height - p.width / p.height) > 0.02 * (width / height):
        note = (f"the reference is {p.width}x{p.height} and the canvas {width}x{height}: the reference is cropped to the canvas's shape. "
                f"A canvas of {round(p.width * height / p.height)}x{height} would hold all of it")
    big = p.resize((max(width, round(p.width * k)), max(height, round(p.height * k))), Image.Resampling.LANCZOS)
    x, y = (big.width - width) // 2, (big.height - height) // 2
    return big.crop((x, y, x + width, y + height)), note


def paper_of(picture: Image.Image) -> str:
    """The colour of the sheet: the most common light colour."""
    a = np.asarray(picture.convert("RGB").resize((160, 160), Image.Resampling.BOX)).reshape(-1, 3).astype(int)
    light = a[grey(a / 255.0) >= np.percentile(grey(a / 255.0), 60)]
    q, n = np.unique(light // 8, axis=0, return_counts=True)
    near = light[(np.abs(light // 8 - q[n.argmax()]) <= 1).all(1)]
    return "#%02x%02x%02x" % tuple(int(v) for v in np.median(near, axis=0))


def palette_of(picture: Image.Image, n: int = 6) -> list[str]:
    """Its main colours, the most used first."""
    q = picture.convert("RGB").resize((200, 200), Image.Resampling.BOX).quantize(n, method=Image.Quantize.MEDIANCUT)
    p = q.getpalette()
    return ["#%02x%02x%02x" % tuple(p[i * 3:i * 3 + 3]) for _, i in sorted(q.getcolors(), reverse=True)]


def likeness(target: np.ndarray, now: np.ndarray, drawn: bool | None = None) -> float:
    """0..100: how alike two pictures are in tone and structure (SSIM of brightness, with the colour difference taken off)."""
    against = fair(target, now, drawn)
    drawn = against is not target
    a, b = grey(against), grey(now)
    r = max(1.5, max(a.shape) / 170) * (2.5 if drawn else 1)          # lines beside lines are a tone only from a little further away
    ma, mb = blurred(a, r), blurred(b, r)
    va, vb, ab = blurred(a * a, r) - ma * ma, blurred(b * b, r) - mb * mb, blurred(a * b, r) - ma * mb
    s = ((2 * ma * mb + 1e-4) * (2 * ab + 9e-4)) / ((ma * ma + mb * mb + 1e-4) * (np.maximum(va, 0) + np.maximum(vb, 0) + 9e-4))
    return float(np.clip((s.mean() - (np.abs(ma - mb) if drawn else np.abs(target - now)).mean()) * 100, 0, 100))


ROWS, COLUMNS = ("top", "upper middle", "lower middle", "bottom"), ("left", "centre left", "centre right", "right")


def differences(target: np.ndarray, now: np.ndarray, worst: int = 5, drawn: bool | None = None) -> list[dict]:
    """Where the painting is furthest from the reference and in what way, worst first; areas in units."""
    h, w = target.shape[:2]
    against = fair(target, now, drawn)
    drawn, target = against is not target, against
    ga, gb = grey(target), grey(now)
    detail = lambda g: np.abs(g - blurred(g, max(w, h) / 200))
    da, db = detail(ga), detail(gb)
    out = []
    for r in range(4):
        for c in range(4):
            cut = (slice(h * r // 4, h * (r + 1) // 4), slice(w * c // 4, w * (c + 1) // 4))
            tone = float((gb[cut] - ga[cut]).mean())
            off = float(np.abs(now[cut] - target[cut]).mean())
            lines = float(db[cut].mean() / max(1e-4, da[cut].mean()))
            tint = (now[cut] - target[cut]).reshape(-1, 3).mean(0) - tone
            say = []
            if abs(tone) > 0.03:
                say.append(f"{'too light' if tone > 0 else 'too dark'} by {abs(tone):.0%}")
            if da[cut].mean() > 0.008 and lines < 0.65:
                say.append(f"has {lines:.0%} of the reference's detail")
            elif db[cut].mean() > 0.012 and lines > 1.6 and not drawn:             # hatching is lines everywhere
                say.append(f"busier than the reference ({lines:.1f}x the detail)")
            if np.abs(tint).max() > 0.03:
                k = int(np.abs(tint).argmax())
                say.append(f"{'too' if tint[k] > 0 else 'not'} {('red', 'green', 'blue')[k]}{'' if tint[k] > 0 else ' enough'}")
            if off > 0.05 and not say:
                say.append("shapes are elsewhere")
            if say:
                out.append({"where": f"{ROWS[r]}, {COLUMNS[c]}", "area": in_units((w * c / 4, h * r / 4, w * (c + 1) / 4, h * (r + 1) / 4), (w, h)),
                            "difference": round(off, 3), "say": ", ".join(say)})
    return sorted(out, key=lambda d: -d["difference"])[:worst]


def unclear(target: np.ndarray, now: np.ndarray, most: int = 6, drawn: bool | None = None) -> list[dict]:
    """The places whose fine drawing did not come across, the worst first: how much of the reference's fine structure is there *at its place*
    (dabs elsewhere are no detail), told by what the eye sees in that light, so that a face in shadow counts as one in the sun does. Large
    differences in tone are what `differences` finds: by them alone a forearm was shown again and again and the face never (2026-12-25)."""
    h, w = target.shape[:2]
    against = fair(target, now, drawn)
    a, b, r = grey(against), grey(now), max(1.5, max(w, h) / 200)
    light = blurred(a, 4 * r)
    # each line counts alike: one lit cheekbone had outweighed an ear, a hairline and a beard that were not there (2026-12-26)
    fine = lambda g: np.clip((blurred(g, 0.7) - blurred(g, r)) / (light + 0.12), -0.15, 0.15)
    fa, fb = fine(a), fine(b)
    side = max(w, h) / 8
    found = []
    ys, xs = (np.linspace(0, n - min(side, n), max(1, round(2 * n / side) - 1)) for n in (h, w))
    for y in ys:
        for x in xs:
            cut = np.s_[int(y):int(y + side), int(x):int(x + side)]
            has = float((fa[cut] ** 2).mean())
            there = float(np.clip((fa[cut] * fb[cut]).mean() / max(has, 1e-9), 0, 1))
            if has ** 0.5 > 0.02 and there < (0.78 if has ** 0.5 > 0.03 else 0.6):           # more is asked where the drawing is rich
                found.append({"area": in_units((x, y, min(w, x + side), min(h, y + side)), (w, h)), "clear": round(there, 2), "weight": has ** 0.5 * (1 - there)})
    out = []
    for f in sorted(found, key=lambda f: -f["weight"]):
        if all(min(f["area"][2], o["area"][2]) - max(f["area"][0], o["area"][0]) <= 30 or min(f["area"][3], o["area"][3]) - max(f["area"][1], o["area"][1]) <= 30 for o in out):
            out.append(f)
    return [{"area": f["area"], "clear": f["clear"], "weight": round(f["weight"], 3)} for f in out[:most]]


def lab(a: np.ndarray) -> np.ndarray:
    """OKLab of sRGB 0..1: equal steps look equal, so that colours can be moved and mixed as a painter means them."""
    x = np.where(a <= 0.04045, a / 12.92, ((np.clip(a, 0, 1) + 0.055) / 1.055) ** 2.4)
    m = np.cbrt(x @ np.array([[0.4122214708, 0.2119034982, 0.0883024619], [0.5363325363, 0.6806995451, 0.2817188376], [0.0514459929, 0.1073969566, 0.6299787005]]))
    return (m @ np.array([[0.2104542553, 1.9779984951, 0.0259040371], [0.7936177850, -2.4285922050, 0.7827717662], [-0.0040720468, 0.4505937099, -0.8086757660]])).astype(np.float32)


def unlab(a: np.ndarray) -> np.ndarray:
    m = (a @ np.array([[1, 1, 1], [0.3963377774, -0.1055613458, -0.0894841775], [0.2158037573, -0.0638541728, -1.2914855480]])) ** 3
    x = np.clip(m @ np.array([[4.0767416621, -1.2684380046, -0.0041960863], [-3.3077115913, 2.6097574011, -0.7034186147], [0.2309699292, -0.3413193965, 1.7076147010]]), 0, 1)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055).astype(np.float32)


MANNER = ("Its brushwork too: look at the other picture large (image_open) and say what its strokes do (broad or fine, hard or lost edges, where it leaves "
          "things out in the dark), then choose brush and size by that")


def restyled(picture: Image.Image, style: Image.Image, own: float = 0.4) -> Image.Image:
    """What is on `picture`, lit and coloured as the painter of `style` would: a colour study, made before the first stroke. Its tones take the
    range of the other's and its large light (from which side, how far it reaches); each tone gets the colour the other gives it, and at an edge the
    colour of the other's lit edges (a rose rim); own: how much of its own hues stays, so that a sky is still told from the ground."""
    small = style.convert("RGB")
    small.thumbnail((700, 700), Image.Resampling.LANCZOS)
    t, s = (lab(np.asarray(p.convert("RGB"), np.float32) / 255) for p in (picture, small))
    (h, w), long = t.shape[:2], max(t.shape[:2])
    each = lambda a, r: np.stack([blurred(a[..., k], r) for k in range(a.shape[2])], 2)
    # A file's own grain and blocks are no drawing, and more light would bring them out: still places are made even, edges stay.
    r = long / 160
    mean = blurred(t[..., 0], r)
    var = np.maximum(blurred(t[..., 0] ** 2, r) - mean ** 2, 0)
    a = var / (var + 0.012 ** 2)
    t[..., 0] = blurred(a, r) * t[..., 0] + blurred(mean * (1 - a), r)
    t[..., 1:] = each(t[..., 1:], long / 400)

    def edge(L):                                                   # how much lighter a place is than what lies beside it
        return np.clip((L - blurred(L, max(L.shape) / 90)) / 0.12, 0, 1)
    # tones: rank for rank, and part of the way only stretched, so that their drawing is not crushed
    q = np.linspace(0, 1, 257)
    tq, sq = np.quantile(t[::3, ::3, 0], q), np.quantile(s[..., 0], q)
    tq = np.maximum.accumulate(tq + np.arange(257) * 1e-6)
    x = np.linspace(tq[0], tq[-1], 257)
    y = 0.6 * np.interp(x, tq, sq) + 0.4 * np.interp(x, [tq[2], tq[-3]], [sq[2], sq[-3]])
    # Never so steep that the soft foot of a thin light line on a plain ground becomes as light as the line, nor so flat that dark drawing goes.
    steps = np.clip(np.diff(y), 0.8 * np.diff(x), 2 * np.diff(x))
    curve = np.concatenate([[0], np.cumsum(steps)])
    L = np.interp(t[..., 0], x, curve + np.median(sq) - np.interp(tq[128], x, curve))
    # the large light
    far = np.asarray(Image.fromarray(np.uint8(np.clip(unlab(s), 0, 1) * 255)).resize((90, max(1, round(90 * h / w))), Image.Resampling.BICUBIC), np.float32) / 255
    far = each(lab(far), 9)
    light = (far[..., 0] - far[..., 0].min()) / max(0.05, float(np.ptp(far[..., 0])))
    large = lambda m: np.asarray(Image.fromarray(m.astype(np.float32)).resize((w, h), Image.Resampling.BICUBIC), np.float32)
    light = np.clip(large(light), 0, 1)
    L = np.clip(L * (0.74 + 0.42 * light), 0, 1)
    # colour by tone and by edge
    bins, eb, (lo, hi) = 24, 4, (float(sq[0]), float(sq[-1]) + 1e-6)
    cell = np.clip(((s[..., 0] - lo) / (hi - lo) * bins).astype(int), 0, bins - 1) * eb + np.clip((edge(s[..., 0]) * eb).astype(int), 0, eb - 1)
    count = lambda v=None: np.bincount(cell.ravel(), None if v is None else v.ravel(), bins * eb).reshape(bins, eb)
    soft = lambda m: np.stack([np.convolve(np.pad(m[:, j], 3, mode="edge"), np.array([1, 4, 8, 10, 8, 4, 1]) / 36, "valid") for j in range(eb)], 1)
    total, tint = soft(count()) + 1e-3, np.stack([soft(count(s[..., k])) for k in (1, 2)], 2)
    few = 0.0004 * cell.size
    tint = ((tint + few * tint.sum(1, keepdims=True) / total.sum(1)[:, None, None]) / (total + few)[..., None]).astype(np.float32)
    at, e = np.clip((L - lo) / (hi - lo) * bins - 0.5, 0, bins - 1.001), np.clip(edge(L) * eb - 0.5, 0, eb - 1.001)
    i, j = at.astype(int), e.astype(int)
    u, v = (at - i)[..., None], (e - j)[..., None]
    c = (tint[i, j] * (1 - u) + tint[i + 1, j] * u) * (1 - v) + (tint[i, j + 1] * (1 - u) + tint[i + 1, j + 1] * u) * v
    # its own hues, from its own middle, brought to the other's strength
    away = lambda m: m - np.median(m[::3, ::3].reshape(-1, 2), 0)
    strong = lambda m: float(np.percentile(np.hypot(m[::3, ::3, 0], m[::3, ::3, 1]), 90))
    ab = away(t[..., 1:])
    c = c + own * min(1.5, strong(away(s[..., 1:])) / max(1e-3, strong(ab))) * ab
    # the haze where the light comes from
    haze = 0.38 * np.clip(light * 1.6 - 0.6, 0, 1)[..., None]
    out = np.concatenate([L[..., None], c], 2)
    out = out * (1 - haze) + np.stack([large(far[..., k]) for k in range(3)], 2) * haze
    return Image.fromarray((unlab(out) * 255 + 0.5).astype(np.uint8))


def shifted(to) -> str:
    """12 units further left and 3 lower."""
    x, y = to
    return " and ".join(filter(None, (x and f"{abs(x)} units further {'left' if x < 0 else 'right'}", y and f"{abs(y)} {'higher' if y < 0 else 'lower'}")))


def pointed_out(picture: Image.Image, marks: list, box) -> Image.Image:
    """The reference with the way of each op on it and its number, so that whoever told the points sees where they came to lie. marks: [(op, points, left out)]."""
    out = picture.convert("RGB")
    d = ImageDraw.Draw(out)
    wide = max(1, round(max(box[2] - box[0], box[3] - box[1]) / 260))
    for op, points, off in marks:
        ink_, way = ("#ff2020" if off else "#20e0ff"), [tuple(p) for p in points]
        if len(way) > 1:
            d.line(way, fill=ink_, width=wide, joint="curve")
        for x, y in way if len(way) < 40 else way[:1]:
            d.ellipse((x - 1.6 * wide, y - 1.6 * wide, x + 1.6 * wide, y + 1.6 * wide), outline=ink_, width=wide)
        at = next((p for p in way if box[0] <= p[0] < box[2] and box[1] <= p[1] < box[3]), None)
        if at:
            size = max(9, 9 * wide)
            d.text((min(at[0] + 3 * wide, box[2] - size), max(at[1] - size - 2 * wide, box[1])), f"{op}{'x' if off else ''}", fill=ink_, font=font(size), stroke_width=wide, stroke_fill="black")
    return out


def uses() -> Image.Image:
    """What a kind of stroke is good for, painted with the brushes themselves: each thing as it comes out well and as it does not."""
    w, h, top, gap = 250, 170, 22, 8
    flat = lambda y0, y1: [[0, y0], [w, y0], [w, y1], [0, y1]]
    wash_ = lambda c, y0, y1, **k: {"do": "wash", "points": flat(y0, y1), "color": c, "opacity": 1.0, "edge": "soft", "edge_width": 14, "mottle": 0.0, **k}
    lake = [wash_("#27496b", -40, h + 40, color_to="#0d2234")]
    dusk = [wash_("#3a3138", -40, h + 40)]
    head = [[70, 168], [78, 120], [62, 92], [70, 58], [104, 34], [150, 40], [176, 80], [168, 128], [186, 168]]
    dark = [wash_("#5a4030", -40, h + 40), {"do": "wash", "points": head, "color": "#2a1a12", "opacity": 1.0, "edge": "hard"}]
    edge = [[77, 118], [63, 93], [70, 60], [103, 35]]
    rng = np.random.default_rng(4)
    glints = [{"do": "stroke", "brush": "ink-brush", "color": "#e8b070", "opacity": float(0.55 + 0.4 * rng.random()), "size": float(5 - 3 * i / 22),
               "points": [[125 + x - n, 168 - 6.6 * i], [125 + x, 167 - 6.6 * i], [125 + x + n, 168.5 - 6.6 * i]]}
              for i in range(22) for x, n in [(rng.normal(0, 9 - 0.3 * i), rng.uniform(4, 15) * (1 - 0.03 * i))]]
    crown = [[30, 130], [40, 80], [85, 45], [130, 38], [180, 60], [215, 100], [205, 135], [120, 145]]
    sky = [wash_("#a9c4da", -40, h + 40)]
    locks = [[[60 + 13 * i, 20 + 0.09 * (i - 5) ** 2], [52 + 14 * i + rng.normal(0, 4), 80], [44 + 15.5 * i + rng.normal(0, 7), 140 + rng.normal(0, 9)]] for i in range(11)]
    mass = {"do": "wash", "points": [[50, 26], [190, 24], [214, 142], [36, 144]], "color": "#33221b", "opacity": 1.0, "edge": "soft", "edge_width": 5}
    pairs = [
        ("still water, sky, mist: soft washes", lake + [{"do": "stroke", "brush": "soft", "color": "#9db9d0", "opacity": 0.5, "size": 16, "points": [[20, 70], [120, 68], [240, 71]]}],
         "not short dabs of oil", lake + [{"do": "texture", "brush": "oil", "color": "#b9c9d7", "size": 6, "length": 18, "spacing": 11, "direction": 0, "opacity": 0.5, "points": flat(0, h)}]),
        ("light on an edge: on its line, broken, tapered", dark + [{"do": "stroke", "brush": "ink-brush", "color": c, "size": n, "opacity": 0.9, "points": p} for c, n, p in
                                                         (("#e08a6a", 6, [[79, 122], [68, 106], [63, 92]]), ("#f4b79c", 5, [[63, 84], [66, 70], [72, 58]]), ("#e08a6a", 5, [[78, 52], [90, 42], [106, 34]]))],
         "not one even wire beside it", dark + [{"do": "stroke", "brush": "ink-pen", "color": "#ffdcc6", "size": 3, "pressure": "even", "points": [[x - 15, y - 6] for x, y in edge]}]),
        ("light on moving water: uneven, wider near", dusk + glints, "not rungs of one length",
         dusk + [{"do": "stroke", "brush": "ink-fine", "color": "#e8b070", "size": 3, "straight": True, "pressure": "even", "points": [[100, y], [150, y]]} for y in range(30, 170, 20)]),
        ("leaves, tree tops: many touches, dark then light", sky + [{"do": "texture", "brush": "ink-rough", "color": c, "size": n, "spacing": g, "length": n, "opacity": 0.95, "vary": 0.7, "points": p} for c, n, g, p in
                                                       (("#1f3a2c", 13, 7, crown), ("#4c7048", 8, 12, [[60, 90], [90, 52], [150, 48], [190, 80], [130, 105]]))],
         "not a filled outline", sky + [{"do": "wash", "points": crown, "color": "#1f3a2c", "opacity": 1.0, "edge": "hard"}]),
        ("hair, fur: a dark mass, then long tapered strands", [wash_("#cdb9a5", -40, h + 40), mass] + [{"do": "stroke", "brush": "ink-brush", "color": c, "size": n, "opacity": 0.8, "points": [[x + d, y] for x, y in p]}
                                                         for p in locks for d, c, n in ((0, "#6b4633", 5), (5, "#a87555", 2))],
         "not dots or short dabs", [wash_("#cdb9a5", -40, h + 40), mass, {"do": "texture", "brush": "oil", "color": "#a87555", "size": 6, "length": 9, "spacing": 13, "points": mass["points"]}]),
        ("a sky from dark to light: one wash with color_to", [wash_("#3b2c36", -60, h + 60, color_to="#d99a6c", fade="down", fade_to=1.0)],
         "not bands laid over one another", [wash_(c, y - 6, y + 40, edge_width=3) for c, y in (("#3b2c36", 0), ("#5f4444", 42), ("#94685a", 84), ("#d99a6c", 126))]),
    ]
    out = Image.new("RGB", (4 * w + 3 * gap, 3 * (h + top) + 2 * gap), "#f4f4f2")
    d = ImageDraw.Draw(out)
    for i, (good, ops, bad, others) in enumerate(pairs):
        for k, (title, what) in enumerate(((good, ops), (bad, others))):
            s = Surface(w, h)
            for _ in paint(s, what, i):
                pass
            a = s.read()
            x, y = (2 * (i % 2) + k) * (w + gap), i // 2 * (h + top + gap)
            out.paste(Image.fromarray((np.clip(a[..., :3] + 1 - a[..., 3:], 0, 1) * 255).astype(np.uint8)), (x, y + top))
            d.text((x + 2, y + 5), title, fill="#a02020" if k else "#1a5a2a", font=font(10))
            if k:
                d.line((x + w - 20, y + top + 6, x + w - 6, y + top + 20), fill="#ff3030", width=3)
                d.line((x + w - 6, y + top + 6, x + w - 20, y + top + 20), fill="#ff3030", width=3)
    return out


def font(px: int):
    from PIL import ImageFont
    for f in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        if os.path.exists(f):
            return ImageFont.truetype(f, px)
    return ImageFont.load_default()


SEEN = 1 << 20        # pixels of one picture that reach a model as they are (Qwen, GLM and Claude all take in about a megapixel)


def side_by_side(panels: list[tuple[str, Image.Image]]) -> Image.Image:
    """Pictures of one size beside each other, each with its title, as large as a model takes them in."""
    w, h, n, gap, top = *panels[0][1].size, len(panels), 12, 24
    k = min(1.0, ((SEEN * 0.98 - top * w * n) / (w * h * n)) ** 0.5) if w * h * n > SEEN * 0.9 else 1.0
    w, h = max(8, int(w * k)), max(8, int(h * k))
    out = Image.new("RGB", (w * n + gap * (n - 1), h + top), "#f4f4f2")
    for i, (title, p) in enumerate(panels):
        out.paste(p.convert("RGB").resize((w, h), Image.Resampling.LANCZOS) if p.size != (w, h) else p.convert("RGB"), (i * (w + gap), top))
        ImageDraw.Draw(out).text((i * (w + gap) + 4, 3), title, fill="#222", font=font(14))
    return out


def enlarged(picture: Image.Image, box, n: int = 1) -> Image.Image:
    """A part of it, as large as n of them side by side are taken in, at most four times its size."""
    part = picture.convert("RGB").crop(box)
    k = min(4.0, (0.9 * SEEN / n / (part.width * part.height)) ** 0.5)
    return part.resize((max(8, round(part.width * k)), max(8, round(part.height * k))), Image.Resampling.LANCZOS)


# Where something is on a picture is said in units: a thousandth of its longer side, as long across as down. Vision models read places well in numbers of
# that size, and in pixels not at all (2026-12-23: 3 to 35 % off). Until 2026-12-24 it was a thousandth of the width across and of the height down, as
# they say it by themselves. But what a model thinks up it writes with one measure: on a sheet of 1600x1000 its clocks came out 1.5 to 1.7 times as wide
# as high, a car's body 5:1 and a face 1.1:1. In these units the same requests gave 1.0, 3.1 and 0.7, and it read places off a picture as exactly (1.5
# units, median) with nothing to convert.
def units(size) -> tuple[int, int]:
    """How many units a picture of this size, or a part of one, is wide and high."""
    return tuple(round(1000 * v / max(size)) for v in size)


def pixels(area, size) -> tuple[int, int, int, int]:
    """[x1, y1, x2, y2] in units -> the box in canvas pixels, at least 16 of them wide and high."""
    if not area:
        return (0, 0, *size)
    ends = [sorted(min(max(area[i + k] * max(size) / 1000, 0), size[i]) for k in (0, 2)) for i in (0, 1)]
    start = [min(round(ends[i][0]), size[i] - 16) for i in (0, 1)]
    return (*start, *(max(start[i] + 16, round(ends[i][1])) for i in (0, 1)))


def in_units(box, size) -> list[int]:
    """The other way round."""
    return [round(1000 * v / max(size)) for v in box]


def hung(o: dict) -> bool:
    """A hill whose foot would stand above its own crest: the number says how far below the crest it is, not where. Taken as a place, the
    hill came out as boxes of fog, and its painter gave hills up (2026-12-24)."""
    heights = [p[1] for p in o.get("points") or [] if isinstance(p, list) and len(p) == 2 and isinstance(p[1], (int, float))]
    return o.get("do") == "hill" and o.get("foot") is not None and bool(heights) and o["foot"] < sum(heights) / len(heights)


def placed(ops: list, box) -> list:
    """The ops with their own points, units of this part, in canvas pixels."""
    unit = max(box[2] - box[0], box[3] - box[1]) / 1000
    at = lambda p, i: box[i] + p[i] * unit if isinstance(p[i], (int, float)) else p[i]
    ops = [{**o, "foot": max(o["foot"] + sum(p[1] for p in o["points"]) / len(o["points"]), max(p[1] for p in o["points"]))} if hung(o) else o for o in ops]
    ops = [{**o, "foot": at([0, o["foot"]], 1)} if o.get("foot") is not None else o for o in ops]
    circle = lambda c: [at(c, 0), at(c, 1), c[2] * unit] if isinstance(c, list) and len(c) == 3 and all(isinstance(v, (int, float)) for v in c) else c
    ops = [{**o, "parts": [[circle(c) for c in part] if isinstance(part, list) else part for part in o["parts"]]} if isinstance(o.get("parts"), list) else o for o in ops]
    return [{**o, "points": [[at(p, 0), at(p, 1)] if isinstance(p, list) and len(p) == 2 else p for p in o["points"]]}
            if isinstance(o.get("points"), list) and not any(isinstance(p, str) for p in o["points"]) else o for o in ops]


def reach(ops: list, size) -> tuple[int, int, int, int]:
    """The part of the canvas these ops paint on, with a little around it."""
    points = [p for o in ops for p in o.get("points") or []] + [[c[0] + k * c[2], c[1] + k * c[2]] for o in ops for part in o.get("parts") or [] for c in part for k in (-1, 1)]
    for o in ops:                                                     # a hill goes down to its foot, a tree has a crown about its trunk
        p = np.array(o.get("points") or [[0, 0]], float)
        if o["do"] == "hill":
            points.append([p[0, 0], o.get("foot") or p[:, 1].max() + 0.2 * np.ptp(p[:, 0])])
        elif o["do"] == "face":                                       # hair to both sides, neck and long hair below
            down, side = p[-1] - p[0], np.array([p[-1][1] - p[0][1], p[0][0] - p[-1][0]])
            low, wide = (2.8, 1.45) if (o.get("clothes") or "none") != "none" else (1.7 if (o.get("hair") or "long") == "long" else 1.3, 0.62)
            if o.get("style") == "anime":                              # more hair, and two tails of it
                low, wide = max(low, 1.75), max(wide, 0.95)
            points += [(p[0] + a * down + b * side).tolist() for a in (-0.2, low) for b in (-wide, wide)]
        elif o["do"] == "hand":
            along = p[-1] - p[0]
            tall = max(18.0, float(np.hypot(*along)))
            side = np.array([-along[1], along[0]]) / tall if np.hypot(*along) > 1e-6 else np.array([1.0, 0.0])
            points += [(p[0] + u * along + s * side * tall).tolist() for u in (-0.15, 1.15) for s in (-0.65, 0.65)]
        elif o["do"] == "figure":
            down = p[-1] - p[0]
            tall = max(60.0, float(np.hypot(*down)))
            side = np.array([down[1], -down[0]]) / tall if np.hypot(*down) > 1e-6 else np.array([1.0, 0.0])
            points += [(p[0] + u * down + s * side * tall).tolist() for u in (-0.12, 1.12) for s in (-0.62, 0.62)]
        elif o["do"] == "flower":                                     # the bloom about its last point, leaves to both sides
            long = np.hypot(*np.diff(p, axis=0).T).sum() if len(p) > 1 else 0
            half = (o.get("size") or (0.14 if o.get("kind") == "plum" else 0.55) * long) / 2
            points += [(q + [k * half, m * half]).tolist() for q in (p[-1], p.mean(0)) for k in ((-2.9, 2.9) if o.get("kind") == "lotus" else (-1.2, 1.2)) for m in (-1.2, 1)]
            points += [(q + [k * long, m * long]).tolist() for q in p for k in (-0.3, 0.3) for m in (-0.3, 0)] if o.get("kind") == "plum" else []
        elif o["do"] == "tree":
            tall, top = np.hypot(*(p[-1] - p[0])), p[p[:, 1].argmin()]
            points += [(top + [k * tall, -0.15 * tall]).tolist() for k in (-0.45, 0.45)]
    points = np.array(points, dtype=float)
    pad = max([0.02 * max(size), *(0.6 * (o.get("size") or 0) for o in ops)])
    lo, hi = np.clip(points.min(0) - pad, 0, size), np.clip(points.max(0) + pad, 0, size)
    return pixels([1000 * v / max(size) for v in (*lo, *hi)], size)


def sheet(names: list[str]) -> Image.Image:
    """One firm stroke and one light stroke of each brush, to choose from."""
    cw, ch, cols = 300, 92, 3
    rows = -(-len(names) // cols)
    s = Surface(cw * cols, ch * rows)
    for i, n in enumerate(names):
        x, y = i % cols * cw, i // cols * ch
        path = spline([[x + 24, y + 62], [x + 100, y + 48], [x + 190, y + 66], [x + 276, y + 46]], 2)
        rng = np.random.default_rng(i)
        if n == "blend":
            draw(s, Brush("ink-pen", "#2a2622", 10), path, np.full(len(path), 0.7))
        draw(s, Brush(n, "#2a2622", 22), path, pressures("taper", path, 22, rng))
    a = s.read()
    out = Image.fromarray((np.clip(a[..., :3] + np.array(rgb("#f3ecdc")) * (1 - a[..., 3:]), 0, 1) * 255).astype(np.uint8))
    d = ImageDraw.Draw(out)
    for i, n in enumerate(names):
        d.text((i % cols * cw + 10, i // cols * ch + 6), n, fill="#8a3b2a", font=font(14))
    return out
