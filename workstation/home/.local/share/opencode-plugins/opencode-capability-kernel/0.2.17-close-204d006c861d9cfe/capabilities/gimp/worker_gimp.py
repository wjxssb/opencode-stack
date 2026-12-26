# Runs INSIDE GIMP 3.2 (python-fu-eval batch), headless (`gimp -i`) or with the GUI on a session screen.
# Serves a fixed set of typed operations over a private Unix socket, one JSON object per line. There is no
# code-execution operation: every request names an op from OPS and passes plain data. All GIMP calls happen on this
# single thread (the plug-in's main thread). Paths are re-checked against the roots given at start.
#
# env: OPENCODE_GIMP_SOCKET, OPENCODE_GIMP_ROOTS (JSON list), OPENCODE_GIMP_READ_ROOTS (JSON list: inputs may also be
# read from these), OPENCODE_GIMP_GUI ("1" to create displays)
import gi

gi.require_version("Gimp", "3.0")
gi.require_version("Gegl", "0.4")
from gi.repository import Gegl, Gimp, Gio  # noqa: E402

import difflib  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import socket  # noqa: E402
import struct  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402

SOCK = os.environ["OPENCODE_GIMP_SOCKET"]
ROOTS = [os.path.realpath(r) for r in json.loads(os.environ.get("OPENCODE_GIMP_ROOTS", "[]"))]
READ_ROOTS = [os.path.realpath(r) for r in json.loads(os.environ.get("OPENCODE_GIMP_READ_ROOTS", "[]"))]
GUI = os.environ.get("OPENCODE_GIMP_GUI") == "1"
META = "opencode-meta"
NI = Gimp.RunMode.NONINTERACTIVE
FRONT = None
DOCS = {}  # doc id -> {"image": Gimp.Image, "display": Gimp.Display|None}


class OpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def need(ok, code, message):
    if not ok:
        raise OpError(code, message)


def listed(items, limit=30):
    items = [str(i) for i in items]
    return ", ".join(items[:limit]) + (f" … and {len(items) - limit} more" if len(items) > limit else "")


def safe_path(p, must_exist=False):
    """An output path (inside the roots), or with must_exist an input (the read-only folders count too). The server
    checked the path before sending it; this is the second check, inside GIMP."""
    need(isinstance(p, str) and os.path.isabs(p), "PATH_INVALID", "absolute path required")
    real = os.path.realpath(p)
    roots = ROOTS + READ_ROOTS if must_exist else ROOTS
    need(any(real == r or real.startswith(r + os.sep) for r in roots), "PATH_OUTSIDE_ROOTS",
         f"{os.path.basename(p)} is not in a folder GIMP may {'read' if must_exist else 'write'}")
    if must_exist:
        need(os.path.isfile(real), "FILE_NOT_FOUND", f"no file named {os.path.basename(p)} there")
    return real


def font_of(name=None):
    """A font by its name as GIMP has it, or by its family ("Noto Sans CJK SC", which GIMP calls "... Regular"): a family installed here was refused
    as not found, and the picture went without its inscription (2026-12-24)."""
    name = name or "Noto Sans CJK SC"
    if font := Gimp.Font.get_by_name(name):
        return font
    fonts, want = {f.get_name(): f for f in Gimp.fonts_get_list("")}, name.casefold()
    plain = [f"{want}{style}" for style in ("", " regular", " book", " roman", " medium", " normal")]
    faces = sorted((n for n in fonts if n.casefold() == want or n.casefold().startswith(want + " ")),
                   key=lambda n: (plain.index(n.casefold()) if n.casefold() in plain else len(plain), len(n)))
    like = difflib.get_close_matches(name, list(fonts), 6, 0.55)
    chinese = [n for n in fonts if re.search(r"CJK SC|Kai|Ming|Song|Hei\b|WenQuan", n) and n not in like][:8]
    need(faces, "FONT_NOT_FOUND", f"no font {name!r} is installed; near it: {', '.join(like) or 'none'}; for Chinese: {', '.join(chinese) or 'none'}")
    return fonts[faces[0]]


def color(c, default="#000000"):
    c = c or default
    need(isinstance(c, str) and len(c) <= 40, "COLOR_INVALID", "colour must be #rrggbb, #rrggbbaa or a CSS name")
    return Gegl.Color.new(c)


def choice(among, value, what):
    """A member of a GIMP enumeration by its name; a name it does not have is the caller's mistake, not GIMP's failure."""
    found = getattr(among, str(value).upper().replace("-", "_"), None)
    if not isinstance(found, among):
        names = sorted(n.lower() for n in dir(among) if n.isupper() and isinstance(getattr(among, n), among))
        raise OpError("PARAM_CHOICE", f"{what} {value!r} does not exist; there are: {listed(names, 60)}")
    return found


def doc(args):
    d = DOCS.get(args.get("doc"))
    need(d is not None, "DOC_NOT_OPEN", f"document {args.get('doc')!r} is not open in this worker")
    need(d["image"].is_valid(), "DOC_GONE", "the image was closed (perhaps in the GUI)")
    return d


def all_layers(image):
    out = []

    def walk(items, parent):
        for it in items:
            out.append((it, parent))
            if it.is_group():
                walk(it.get_children(), it)
    walk(image.get_layers(), None)
    return out


def why() -> str:
    """What GIMP itself says of its last failure, for the end of a sentence."""
    said = (Gimp.get_pdb().get_last_error() or "").strip()
    return f": {said}" if said and said != "success" else ""


def find_layer(image, ref):
    need(ref is not None, "LAYER_REQUIRED", "layer (name or id) is required")
    for lay, _p in all_layers(image):
        if (isinstance(ref, int) and lay.get_id() == ref) or lay.get_name() == ref:
            return lay
    names = [lay.get_name() for lay, _p in all_layers(image)]
    raise OpError("LAYER_NOT_FOUND", f"no layer {ref!r}; from the top there are: {', '.join(names[:30])}" + (f" and {len(names) - 30} more" if len(names) > 30 else ""))


def get_meta(item):
    p = item.get_parasite(META)
    if not p:
        return {}
    try:
        return json.loads(bytes(p.get_data()).decode())
    except Exception:  # noqa: BLE001
        return {}


def set_meta(item, meta):
    data = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode()
    item.attach_parasite(Gimp.Parasite.new(META, Gimp.PARASITE_PERSISTENT | Gimp.PARASITE_UNDOABLE, list(data)))


def layer_info(lay, parent):
    off = lay.get_offsets()
    info = {"id": lay.get_id(), "name": lay.get_name(), "parent": parent.get_name() if parent else None,
            "kind": "group" if lay.is_group() else "text" if lay.is_text_layer() else "layer",
            "x": off.offset_x, "y": off.offset_y, "width": lay.get_width(), "height": lay.get_height(),
            "visible": lay.get_visible(), "opacity": round(lay.get_opacity(), 2), "mode": lay.get_mode().value_nick,
            "has_mask": lay.get_mask() is not None, "filters": [f.get_operation_name() for f in (lay.get_filters() or [])]}
    m = get_meta(lay)
    if m:
        info["meta"] = m
    if lay.is_text_layer():
        t = Gimp.TextLayer.get_by_id(lay.get_id())
        info["text"] = {"text": t.get_text() or "", "font": t.get_font().get_name(), "size": t.get_font_size()[0],
                        "color": "#%02x%02x%02x" % tuple(max(0, min(255, int(round(v * 255)))) for v in tuple(t.get_color().get_rgba_with_space(None))[:3]),
                        "justify": t.get_justification().value_nick}
    return info


def insert(image, layer, args):
    parent = find_layer(image, args["parent"]) if args.get("parent") is not None else None
    if parent is not None:
        need(parent.is_group(), "PARENT_NOT_GROUP", "parent must be a layer group")
    image.insert_layer(layer, parent, int(args.get("position", 0)))


def unique_name(image, name):
    names = {lay.get_name() for lay, _ in all_layers(image)}
    need(name not in names, "LAYER_NAME_TAKEN", f"a layer named {name!r} already exists; names must be unique")
    return name


def new_layer(image, name, x, y, w, h):
    lay = Gimp.Layer.new(image, name, max(1, int(w)), max(1, int(h)), Gimp.ImageType.RGBA_IMAGE, 100.0,
                         Gimp.LayerMode.NORMAL)
    lay.set_offsets(int(x), int(y))
    return lay


class _alpha_as_opacity:
    """The foreground colour carries no alpha in GIMP's paint context: '#rrggbbaa' painted opaque (2026-11-08: a
    35 % highlight became a solid block hiding the node it marked). The colour's alpha becomes the paint opacity."""
    def __init__(self, col):
        self.c = color(col)

    def __enter__(self):
        self.prev = Gimp.context_get_opacity()
        a = tuple(self.c.get_rgba())[3]
        Gimp.context_set_foreground(self.c)
        Gimp.context_set_opacity(max(0.0, min(100.0, float(a) * 100.0)))
        return self

    def __exit__(self, *exc):
        Gimp.context_set_opacity(self.prev)


def stroke_selection(drawable, width, col):
    with _alpha_as_opacity(col):
        Gimp.context_set_stroke_method(Gimp.StrokeMethod.LINE)
        Gimp.context_set_line_width(float(width))
        Gimp.context_set_antialias(True)
        drawable.edit_stroke_selection()


def fill_selection(drawable, col):
    with _alpha_as_opacity(col):
        drawable.edit_fill(Gimp.FillType.FOREGROUND)


def flush(d=None):
    if GUI:
        Gimp.displays_flush()


# --- operations ----------------------------------------------------------------------------------------------------
def op_ping(a):
    return {"pong": True, "gimp": Gimp.version(), "gui": GUI, "docs": sorted(DOCS),
            "worker_sha256": os.environ.get("OPENCODE_GIMP_WORKER_SHA256")}


def op_doc_create(a):
    need(a.get("doc") and a["doc"] not in DOCS, "DOC_ID_TAKEN", "new doc id required")
    w, h = int(a["width"]), int(a["height"])
    need(16 <= w <= 16384 and 16 <= h <= 16384, "SIZE_INVALID", "16..16384 px")
    image = Gimp.Image.new(w, h, Gimp.ImageBaseType.RGB)
    bg = new_layer(image, a.get("background_name", "背景"), 0, 0, w, h)
    image.insert_layer(bg, None, 0)
    if a.get("background"):
        bg.fill(Gimp.FillType.TRANSPARENT)
        Gimp.context_set_foreground(color(a["background"]))
        bg.edit_fill(Gimp.FillType.FOREGROUND)
    else:
        bg.fill(Gimp.FillType.TRANSPARENT)
    image.clean_all() if hasattr(image, "clean_all") else None
    DOCS[a["doc"]] = {"image": image, "display": None}
    show(a["doc"])
    return {"doc": a["doc"], "image_id": image.get_id(), "width": w, "height": h}


def op_doc_open(a):
    need(a.get("doc") and a["doc"] not in DOCS, "DOC_ID_TAKEN", "new doc id required")
    path = safe_path(a["path"], must_exist=True)
    image = Gimp.file_load(NI, Gio.File.new_for_path(path))
    need(image is not None, "LOAD_FAILED", f"GIMP could not read {os.path.basename(path)} as an image{why()}")
    DOCS[a["doc"]] = {"image": image, "display": None}
    if a.get("show", True):
        show(a["doc"])
    return {"doc": a["doc"], "image_id": image.get_id(), "width": image.get_width(), "height": image.get_height(),
            "layers": len(all_layers(image))}


def show(docid):
    if not GUI:
        return
    d = DOCS[docid]
    if d["display"] is None or not d["display"].is_valid():
        d["display"] = Gimp.Display.new(d["image"])
    Gimp.displays_flush()


def front(docid):
    """The picture that is worked on is the one the person sees, where GIMP has several open."""
    global FRONT
    d = DOCS.get(docid)
    if d and d["display"] is not None and docid != FRONT and d["display"].is_valid():
        d["display"].present()
        FRONT = docid


def op_doc_close(a):
    d = DOCS.pop(a.get("doc"), None)
    if d:
        if d["display"] is not None and d["display"].is_valid():
            d["display"].delete()
        elif d["image"].is_valid():
            d["image"].delete()
    return {"closed": bool(d)}


def op_inspect(a):
    d = doc(a)
    image = d["image"]
    layers = [layer_info(lay, p) for lay, p in all_layers(image)]
    if a.get("ink"):
        # where each text's glyphs really are (its box can be wider/taller than the ink): for exact centring
        for info, (lay, _p) in zip(layers, all_layers(image)):
            if lay.is_text_layer() and lay.get_visible():
                bb = alpha_bbox(lay, lay.get_width(), lay.get_height())
                off = lay.get_offsets()
                info["ink"] = [off.offset_x + bb["x"], off.offset_y + bb["y"], bb["w"], bb["h"]] if bb else None
    sel = Gimp.Selection.bounds(image)
    return {"doc": a["doc"], "width": image.get_width(), "height": image.get_height(),
            "base": image.get_base_type().value_nick, "precision": image.get_precision().value_nick,
            "file": image.get_file().get_path() if image.get_file() else None, "dirty": image.is_dirty(),
            "layers": layers, "layer_count": len(layers),
            "selection": {"non_empty": sel.non_empty, "x1": sel.x1, "y1": sel.y1, "x2": sel.x2, "y2": sel.y2}}


def shape_polygon(kind, x, y, w, h):
    if kind == "diamond":
        return [x + w / 2, y, x + w, y + h / 2, x + w / 2, y + h, x, y + h / 2]
    if kind == "hexagon":
        k = min(w / 4, h / 2)
        return [x + k, y, x + w - k, y, x + w, y + h / 2, x + w - k, y + h, x + k, y + h, x, y + h / 2]
    if kind == "parallelogram":
        k = min(w / 5, h)
        return [x + k, y, x + w, y, x + w - k, y + h, x, y + h]
    raise OpError("SHAPE_INVALID", kind)


def op_layer_add(a):
    d = doc(a)
    image = d["image"]
    kind = a.get("kind")
    name = unique_name(image, a.get("name") or f"{kind}-{int(time.time() * 1000) % 100000}")
    meta = dict(a.get("meta") or {})
    meta.setdefault("kind", kind)
    image.undo_group_start()
    try:
        if kind in ("rect", "ellipse", "diamond", "hexagon", "parallelogram"):
            x, y, w, h = (float(a[k]) for k in ("x", "y", "w", "h"))
            need(w >= 1 and h >= 1, "SIZE_INVALID", "w,h >= 1")
            sw = float(a.get("stroke_width", 0) or 0)
            m = math.ceil(sw / 2) + 2
            lay = new_layer(image, name, x - m, y - m, w + 2 * m, h + 2 * m)
            insert(image, lay, a)
            lay.fill(Gimp.FillType.TRANSPARENT)
            if kind == "rect":
                r = float(a.get("radius", 0) or 0)
                if r > 0:
                    image.select_round_rectangle(Gimp.ChannelOps.REPLACE, x, y, w, h, r, r)
                else:
                    image.select_rectangle(Gimp.ChannelOps.REPLACE, x, y, w, h)
            elif kind == "ellipse":
                image.select_ellipse(Gimp.ChannelOps.REPLACE, x, y, w, h)
            else:
                image.select_polygon(Gimp.ChannelOps.REPLACE, shape_polygon(kind, x, y, w, h))
            if a.get("fill"):
                fill_selection(lay, a["fill"])
            if sw > 0:
                stroke_selection(lay, sw, a.get("stroke", "#000000"))
            Gimp.Selection.none(image)
            meta.update({"box": [x, y, w, h], "fill": a.get("fill"), "stroke": a.get("stroke"), "stroke_width": sw})
        elif kind in ("line", "arrow"):
            pts = a.get("points")
            need(isinstance(pts, list) and len(pts) >= 2, "POINTS_INVALID", "points: [[x,y],[x,y],...]")
            pts = [(float(p[0]), float(p[1])) for p in pts]
            width = float(a.get("width", 4))
            head = a.get("head", "end" if kind == "arrow" else "none")
            hs = float(a.get("head_size", max(12.0, width * 4)))
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            m = int(hs + width + 4)
            x0, y0 = int(min(xs)) - m, int(min(ys)) - m
            lay = new_layer(image, name, x0, y0, int(max(xs) - min(xs)) + 2 * m, int(max(ys) - min(ys)) + 2 * m)
            insert(image, lay, a)
            lay.fill(Gimp.FillType.TRANSPARENT)
            line = list(pts)

            def shorten(p_from, p_to, by):
                dx, dy = p_to[0] - p_from[0], p_to[1] - p_from[1]
                L = math.hypot(dx, dy) or 1
                return (p_to[0] - dx / L * by, p_to[1] - dy / L * by)
            heads = []
            if head in ("end", "both"):
                heads.append((line[-2], line[-1]))
                line[-1] = shorten(line[-2], line[-1], hs * 0.8)
            if head in ("start", "both"):
                heads.append((line[1], line[0]))
                line[0] = shorten(line[1], line[0], hs * 0.8)
            path = Gimp.Path.new(image, f"tmp-{name}")
            image.insert_path(path, None, 0)
            cps = []
            for px, py in line:
                cps += [px, py, px, py, px, py]
            path.stroke_new_from_points(Gimp.PathStrokeType.BEZIER, cps, False)
            Gimp.context_set_foreground(color(a.get("color", "#000000")))
            Gimp.context_set_stroke_method(Gimp.StrokeMethod.LINE)
            Gimp.context_set_line_width(width)
            Gimp.context_set_line_cap_style(Gimp.CapStyle.ROUND)
            Gimp.context_set_line_join_style(Gimp.JoinStyle.ROUND)
            if a.get("dash"):
                Gimp.context_set_line_dash_pattern([float(v) for v in a["dash"]])
            else:
                Gimp.context_set_line_dash_pattern([])
            Gimp.context_set_antialias(True)
            lay.edit_stroke_item(path)
            image.remove_path(path)
            for (fx, fy), (tx, ty) in heads:
                ang = math.atan2(ty - fy, tx - fx)
                wing = hs * 0.5
                bx, by = tx - math.cos(ang) * hs, ty - math.sin(ang) * hs
                poly = [tx, ty, bx + math.sin(ang) * wing, by - math.cos(ang) * wing,
                        bx - math.sin(ang) * wing, by + math.cos(ang) * wing]
                image.select_polygon(Gimp.ChannelOps.REPLACE, poly)
                fill_selection(lay, a.get("color", "#000000"))
            Gimp.Selection.none(image)
            meta.update({"points": [list(p) for p in pts], "head": head})
            if a.get("from") or a.get("to"):
                meta.update({"from": a.get("from"), "to": a.get("to")})
        elif kind == "text":
            font = font_of(a.get("font"))
            size = float(a.get("size", 32))
            lay = Gimp.TextLayer.new(image, a.get("text", ""), font, size, Gimp.Unit.pixel())
            lay.set_name(name)
            insert(image, lay, a)
            lay.set_color(color(a.get("color", "#000000")))
            lay.set_justification(choice(Gimp.TextJustification, a.get("justify", "left"), "justify"))
            if a.get("line_spacing") is not None:
                lay.set_line_spacing(float(a["line_spacing"]))
            if a.get("box_w") and a.get("box_h"):
                lay.resize(int(a["box_w"]), int(a["box_h"]))
            lay.set_offsets(int(a.get("x", 0)), int(a.get("y", 0)))
        elif kind == "image":
            path = safe_path(a["path"], must_exist=True)
            lay = Gimp.file_load_layer(NI, image, Gio.File.new_for_path(path))
            lay.set_name(name)
            insert(image, lay, a)
            if a.get("w") and a.get("h"):
                lay.scale(int(a["w"]), int(a["h"]), False)
            lay.set_offsets(int(a.get("x", 0)), int(a.get("y", 0)))
            meta["source_sha256"] = sha256_file(path)
        elif kind == "fill":
            lay = new_layer(image, name, 0, 0, image.get_width(), image.get_height())
            insert(image, lay, a)
            lay.fill(Gimp.FillType.TRANSPARENT)
            Gimp.context_set_foreground(color(a.get("color", "#ffffff")))
            lay.edit_fill(Gimp.FillType.FOREGROUND)
        elif kind == "group":
            lay = Gimp.GroupLayer.new(image, name)
            insert(image, lay, a)
        else:
            raise OpError("KIND_INVALID", f"unknown kind {kind!r}")
        if "opacity" in a:
            lay.set_opacity(float(a["opacity"]))
        set_meta(lay, meta)
    finally:
        image.undo_group_end()
    flush()
    return {"layer": layer_info(lay, lay.get_parent())}


def op_layer_set(a):
    d = doc(a)
    image = d["image"]
    lay = find_layer(image, a.get("layer"))
    image.undo_group_start()
    try:
        if a.get("name"):
            lay.set_name(unique_name(image, a["name"]) if a["name"] != lay.get_name() else a["name"])
        off = lay.get_offsets()
        before = (off.offset_x, off.offset_y)
        if "x" in a or "y" in a:
            lay.set_offsets(int(a.get("x", off.offset_x)), int(a.get("y", off.offset_y)))
        if a.get("dx") or a.get("dy"):
            lay.transform_translate(float(a.get("dx", 0)), float(a.get("dy", 0))) if lay.is_group() else \
                lay.set_offsets(off.offset_x + int(a.get("dx", 0)), off.offset_y + int(a.get("dy", 0)))
        if "opacity" in a:
            lay.set_opacity(float(a["opacity"]))
        if "visible" in a:
            lay.set_visible(bool(a["visible"]))
        if a.get("mode"):
            lay.set_mode(choice(Gimp.LayerMode, a["mode"], "blend mode"))
        if a.get("scale"):
            by = a["scale"]
            if isinstance(by, (int, float)):
                by = {"w": max(1, round(lay.get_width() * by)), "h": max(1, round(lay.get_height() * by))}
            lay.scale(int(by["w"]), int(by["h"]), bool(by.get("local_origin", True)))
        if a.get("rotate"):
            lay.transform_rotate(math.radians(float(a["rotate"])), True, 0, 0)
        if a.get("recolor"):
            # shapes: keep the alpha, replace the colour
            need(not lay.is_text_layer() and not lay.is_group(), "RECOLOR_KIND", "recolor applies to raster layers")
            lay.set_lock_alpha(True)
            Gimp.context_set_foreground(color(a["recolor"]))
            lay.edit_fill(Gimp.FillType.FOREGROUND)
            lay.set_lock_alpha(False)
            if get_meta(lay).get("box"):
                set_meta(lay, {**get_meta(lay), "fill": a["recolor"]})
        if a.get("position") is not None:
            image.reorder_item(lay, lay.get_parent(), int(a["position"]))
        if a.get("raise_to_top"):
            image.raise_item_to_top(lay)
        after = lay.get_offsets()
        dx, dy = after.offset_x - before[0], after.offset_y - before[1]
        m = {**get_meta(lay), **(a.get("meta") or {})}
        if (dx or dy) and m:
            # keep the stored geometry (used by the connection checks) in step with the pixels
            if m.get("box"):
                m["box"] = [m["box"][0] + dx, m["box"][1] + dy, m["box"][2], m["box"][3]]
            if m.get("points"):
                m["points"] = [[p[0] + dx, p[1] + dy] for p in m["points"]]
        if m and (a.get("meta") or dx or dy):
            set_meta(lay, m)
    finally:
        image.undo_group_end()
    flush()
    return {"layer": layer_info(lay, lay.get_parent())}


def op_layer_delete(a):
    d = doc(a)
    lay = find_layer(d["image"], a.get("layer"))
    d["image"].remove_layer(lay)
    flush()
    return {"deleted": a.get("layer")}


def op_text_edit(a):
    d = doc(a)
    image = d["image"]
    lay = find_layer(image, a.get("layer"))
    need(lay.is_text_layer(), "NOT_TEXT", "layer is not a text layer")
    t = Gimp.TextLayer.get_by_id(lay.get_id())
    image.undo_group_start()
    try:
        if "text" in a:
            t.set_text(a["text"])
        if a.get("font"):
            t.set_font(font_of(a["font"]))
        if a.get("size"):
            t.set_font_size(float(a["size"]), Gimp.Unit.pixel())
        if a.get("color"):
            t.set_color(color(a["color"]))
        if a.get("justify"):
            t.set_justification(choice(Gimp.TextJustification, a["justify"], "justify"))
        if a.get("box_w") or a.get("box_h"):
            t.resize(int(a.get("box_w") or t.get_width()), int(a.get("box_h") or t.get_height()))
        if a.get("line_spacing") is not None:
            t.set_line_spacing(float(a["line_spacing"]))
        if "x" in a or "y" in a:
            off = t.get_offsets()
            t.set_offsets(int(a.get("x", off.offset_x)), int(a.get("y", off.offset_y)))
    finally:
        image.undo_group_end()
    # post-conditions: a call that reports success must have done what it was asked
    if a.get("box_w"):
        need(t.get_width() == int(a["box_w"]), "EDIT_NOT_APPLIED", f"box width is {t.get_width()}, asked {a['box_w']}")
    if a.get("box_h"):
        need(t.get_height() == int(a["box_h"]), "EDIT_NOT_APPLIED", f"box height is {t.get_height()}, asked {a['box_h']}")
    if "text" in a:
        need((t.get_text() or "") == a["text"], "EDIT_NOT_APPLIED", "text differs after edit")
    flush()
    return {"layer": layer_info(t, t.get_parent())}


def op_mask_apply(a):
    d = doc(a)
    image = d["image"]
    lay = find_layer(image, a.get("layer"))
    image.undo_group_start()
    try:
        if a.get("remove"):
            need(lay.get_mask() is not None, "NO_MASK", "layer has no mask")
            lay.remove_mask(Gimp.MaskApplyMode.DISCARD)
        else:
            kind = a.get("kind", "white")
            if lay.get_mask() is not None:
                lay.remove_mask(Gimp.MaskApplyMode.DISCARD)
            if kind == "rect":
                r = a["rect"]
                image.select_rectangle(Gimp.ChannelOps.REPLACE, r["x"], r["y"], r["w"], r["h"])
                mask = lay.create_mask(Gimp.AddMaskType.SELECTION)
                Gimp.Selection.none(image)
            elif kind == "gradient":
                mask = lay.create_mask(Gimp.AddMaskType.WHITE)
                lay.add_mask(mask)
                off = lay.get_offsets()
                x1, y1, x2, y2 = (float(v) for v in a.get("line", [off.offset_x, 0, off.offset_x + lay.get_width(), 0]))
                Gimp.context_set_foreground(Gegl.Color.new("white"))
                Gimp.context_set_background(Gegl.Color.new("black"))
                Gimp.context_set_gradient_fg_bg_rgb()
                mask.edit_gradient_fill(Gimp.GradientType.LINEAR, 0, False, 1, 0, True, x1 - off.offset_x,
                                        y1 - off.offset_y, x2 - off.offset_x, y2 - off.offset_y)
                mask = None
            else:
                mask = lay.create_mask(choice(Gimp.AddMaskType, kind, "mask kind"))
            if mask is not None:
                lay.add_mask(mask)
            if a.get("apply"):
                lay.remove_mask(Gimp.MaskApplyMode.APPLY)
    finally:
        image.undo_group_end()
    flush()
    return {"layer": layer_info(lay, lay.get_parent())}


def tones(lay, low_in, high_in, gamma, low_out, high_out):
    """GIMP's levels in the values one sees. Its procedures count in linear light: brightness -0.07 made every tone under 80 of 255 black, and a
    dark painting was ruined by "a little darker" (2026-12-26)."""
    f = Gimp.DrawableFilter.new(lay, "gimp:levels", "levels")
    cfg = f.get_config()
    for k, v in (("trc", Gimp.TRCType.NON_LINEAR), ("low-input", low_in), ("high-input", high_in), ("gamma", gamma), ("low-output", low_out), ("high-output", high_out),
                 ("clamp-input", True), ("clamp-output", True)):
        cfg.set_property(k, v)
    f.update()
    lay.merge_filter(f)


def by_sliders(brightness, contrast):
    """What GIMP's brightness and contrast sliders do, as levels: brightness moves towards black or white, contrast turns about the middle."""
    b, s = brightness / 2, math.tan((min(contrast, 0.98) + 1) * math.pi / 4)
    a = s * (1 - abs(b)) or 1e-6
    at = 0.5 - 0.5 * s + max(b, 0) * s                          # x -> a x + at
    return max(0.0, -at / a), min(1.0, (1 - at) / a), 1.0, max(0.0, at), min(1.0, a + at)


def op_color_adjust(a):
    d = doc(a)
    lay = find_layer(d["image"], a.get("layer"))
    p = a.get("params") or {}
    op = a.get("op")
    d["image"].undo_group_start()
    try:
        if op == "brightness_contrast":
            tones(lay, *by_sliders(max(-1.0, min(1.0, float(p.get("brightness", 0)))), max(-1.0, min(1.0, float(p.get("contrast", 0))))))
        elif op == "hue_saturation":
            lay.hue_saturation(choice(Gimp.HueRange, p.get("range", "all"), "range"), float(p.get("hue", 0)),
                               float(p.get("lightness", 0)), float(p.get("saturation", 0)), float(p.get("overlap", 0)))
        elif op == "colorize":
            lay.colorize_hsl(float(p.get("hue", 0)), float(p.get("saturation", 50)), float(p.get("lightness", 0)))
        elif op == "invert":
            lay.invert(False)
        elif op == "desaturate":
            lay.desaturate(Gimp.DesaturateMode.LUMINANCE)
        elif op == "levels":
            tones(lay, *(float(p.get(k, v)) for k, v in (("low_in", 0), ("high_in", 1), ("gamma", 1), ("low_out", 0), ("high_out", 1))))
        else:
            raise OpError("ADJUST_INVALID", f"unknown colour op {op!r}")
    finally:
        d["image"].undo_group_end()
    flush()
    return {"layer": layer_info(lay, lay.get_parent())}


FILTERS = {  # name -> (gegl op, allowed params with bounds)
    "gaussian_blur": ("gegl:gaussian-blur", {"std-dev-x": (0, 200), "std-dev-y": (0, 200)}),
    "drop_shadow": ("gegl:dropshadow", {"x": (-200, 200), "y": (-200, 200), "radius": (0, 200), "opacity": (0, 2)}),
    "unsharp_mask": ("gegl:unsharp-mask", {"std-dev": (0, 50), "scale": (0, 10), "threshold": (0, 1)}),
    "pixelize": ("gegl:pixelize", {"size-x": (1, 512), "size-y": (1, 512)}),
    "noise_reduction": ("gegl:noise-reduction", {"iterations": (1, 20)}),
    "vignette": ("gegl:vignette", {"radius": (0, 3), "softness": (0, 1), "gamma": (1, 20)}),
}


def op_filter_apply(a):
    d = doc(a)
    lay = find_layer(d["image"], a.get("layer"))
    name = a.get("filter")
    need(name in FILTERS, "FILTER_NOT_ALLOWED", f"{name} is not a filter here; filters: {listed(sorted(FILTERS))}")
    gop, allowed = FILTERS[name]
    if name == "drop_shadow" and not lay.is_text_layer() and not lay.is_group():
        # a raster layer clips its filters to its own bounds: grow it so the shadow is not cut off
        p = a.get("params") or {}
        pad = int(abs(p.get("x", 0)) + abs(p.get("y", 0)) + 2 * p.get("radius", 10) + 4)
        lay.resize(lay.get_width() + 2 * pad, lay.get_height() + 2 * pad, pad, pad)
    f = Gimp.DrawableFilter.new(lay, gop, a.get("label", name))
    cfg = f.get_config()
    for k, v in (a.get("params") or {}).items():
        need(k in allowed, "FILTER_PARAM", f"{name} has no parameter {k}; it accepts: {listed(sorted(allowed))}")
        lo, hi = allowed[k]
        need(isinstance(v, (int, float)) and lo <= v <= hi, "FILTER_PARAM_RANGE", f"{k} in [{lo},{hi}]")
        cfg.set_property(k, v)
    if a.get("color") and name == "drop_shadow":
        cfg.set_property("color", color(a["color"]))
    f.update()
    if a.get("destructive", False):
        lay.merge_filter(f)
    else:
        lay.append_filter(f)
    flush()
    return {"layer": layer_info(lay, lay.get_parent())}


def merged_copy(image, region=None, only=None):
    dup = image.duplicate()
    if only:
        keep = set(only)
        for lay, _p in all_layers(dup):
            if lay.get_parent() is None and lay.get_name() not in keep and lay.get_id() not in keep:
                lay.set_visible(False)
    if region:
        dup.crop(int(region["width"]), int(region["height"]), int(region["x"]), int(region["y"]))
    merged = dup.merge_visible_layers(Gimp.MergeType.CLIP_TO_IMAGE)
    return dup, merged


def op_snapshot(a):
    d = doc(a)
    out = safe_path(a["path"])
    dup, _m = merged_copy(d["image"], a.get("region"), a.get("only"))
    try:
        ms = int(a.get("max_side", 1600))
        w, h = dup.get_width(), dup.get_height()
        k = min(1.0, ms / max(w, h))
        if k < 1:
            dup.scale(max(1, round(w * k)), max(1, round(h * k)))
        Gimp.file_save(NI, dup, Gio.File.new_for_path(out), None)
        return {"path": out, "width": dup.get_width(), "height": dup.get_height(), "scale": k,
                "sha256": sha256_file(out)}
    finally:
        dup.delete()


def op_save_xcf(a):
    d = doc(a)
    out = safe_path(a["path"])
    need(out.endswith(".xcf"), "EXT", ".xcf required")
    tmp = out + ".part.xcf"
    ok = Gimp.file_save(NI, d["image"], Gio.File.new_for_path(tmp), None)
    need(ok and os.path.getsize(tmp) > 0, "SAVE_FAILED", f"GIMP wrote nothing for {os.path.basename(out)}{why()}")
    os.replace(tmp, out)
    d["image"].set_file(Gio.File.new_for_path(out))
    d["image"].clean_all()
    return {"path": out, "sha256": sha256_file(out), "bytes": os.path.getsize(out)}


def op_export(a):
    d = doc(a)
    out = safe_path(a["path"])
    ext = out.rsplit(".", 1)[-1].lower()
    need(ext in ("png", "jpg", "jpeg", "webp", "tif", "tiff"), "EXT", "png/jpg/webp/tif")
    dup, _m = merged_copy(d["image"])
    try:
        if ext in ("jpg", "jpeg"):
            dup.flatten()
        tmp = f"{out}.part.{ext}"
        ok = Gimp.file_save(NI, dup, Gio.File.new_for_path(tmp), None)
        need(ok and os.path.getsize(tmp) > 0, "EXPORT_FAILED", f"GIMP wrote nothing for {os.path.basename(out)}{why()}")
        os.replace(tmp, out)
        return {"path": out, "sha256": sha256_file(out), "bytes": os.path.getsize(out), "width": dup.get_width(),
                "height": dup.get_height()}
    finally:
        dup.delete()


RGBA8 = "R'G'B'A u8"


def op_pixels_get(a):
    """The pixels of one layer over the whole canvas, or (hide=layer) of the picture without that layer, written raw for the
    brushes, which work outside GIMP."""
    d = doc(a)
    image, out = d["image"], safe_path(a["path"])
    w, h = image.get_width(), image.get_height()
    area = Gegl.Rectangle.new(0, 0, w, h)
    if a.get("layer") is not None:
        lay = find_layer(image, a["layer"])
        off = lay.get_offsets()
        data = lay.get_buffer().get(Gegl.Rectangle.new(-off.offset_x, -off.offset_y, w, h), 1.0, RGBA8, Gegl.AbyssPolicy.NONE)
        with open(out, "wb") as f:
            f.write(bytes(data))
        return {"width": w, "height": h}
    dup = image.duplicate()
    try:
        for lay, _p in all_layers(dup):
            if lay.get_name() == a.get("hide"):
                lay.set_visible(False)
        if not any(lay.get_visible() for lay in dup.get_layers()):
            data = bytes(w * h * 4)
        else:
            m = dup.merge_visible_layers(Gimp.MergeType.CLIP_TO_IMAGE)
            off = m.get_offsets()
            data = m.get_buffer().get(Gegl.Rectangle.new(-off.offset_x, -off.offset_y, w, h), 1.0, RGBA8, Gegl.AbyssPolicy.NONE)
        with open(out, "wb") as f:
            f.write(bytes(data))
    finally:
        dup.delete()
    return {"width": w, "height": h}


def op_paint_layer(a):
    """The layer the brushes paint on: made transparent over the whole canvas, or an existing raster layer grown to it."""
    d = doc(a)
    image, name = d["image"], a["layer"]
    lay = next((l for l, _p in all_layers(image) if l.get_name() == name), None)
    made = lay is None
    if made:
        need(isinstance(name, str) and name, "LAYER_REQUIRED", "layer (a name) is required")
        lay = new_layer(image, name, 0, 0, image.get_width(), image.get_height())
        insert(image, lay, a)
        lay.fill(Gimp.FillType.TRANSPARENT)
        set_meta(lay, {"kind": "paint", "strokes": 0, "brushes": []})
    need(not lay.is_group() and not lay.is_text_layer(), "LAYER_KIND", f"{name} is a {'group' if lay.is_group() else 'text layer'}; paint on a layer of its own")
    if (lay.get_width(), lay.get_height()) != (image.get_width(), image.get_height()) or any((lay.get_offsets().offset_x, lay.get_offsets().offset_y)):
        lay.resize_to_image_size()
    if not lay.has_alpha():
        lay.add_alpha()
    return {"made": made, "layer": layer_info(lay, lay.get_parent())}


def op_pixels_put(a):
    """Pixels the brushes painted, put into the layer where they belong; the window shows them at once."""
    d = doc(a)
    lay = find_layer(d["image"], a["layer"])
    x0, y0, x1, y1 = (int(v) for v in a["box"])
    with open(safe_path(a["path"], must_exist=True), "rb") as f:
        data = f.read()
    need(len(data) == (x1 - x0) * (y1 - y0) * 4, "PIXELS_SIZE", f"{len(data)} bytes for a {x1 - x0}x{y1 - y0} area")
    buf = lay.get_buffer()
    buf.set(Gegl.Rectangle.new(x0, y0, x1 - x0, y1 - y0), RGBA8, data)
    buf.flush()
    lay.update(x0, y0, x1 - x0, y1 - y0)
    if a.get("meta"):
        old = get_meta(lay)
        set_meta(lay, {**old, "kind": old.get("kind", "paint"), "strokes": int(old.get("strokes") or 0) + int(a["meta"]["strokes"]),
                       "brushes": sorted({*(old.get("brushes") or []), *a["meta"]["brushes"]})[:24],
                       **({"names": names} if (names := ", ".join(filter(None, (old.get("names"), a["meta"].get("names"))))) else {})})
    flush()
    return {"bytes": len(data)}


def op_layer_alpha(a):
    """Alpha of each layer at a reduced scale, written as raw u8 for the host's overlap checks."""
    d = doc(a)
    image = d["image"]
    scale = float(a.get("scale", 0.25))
    out_dir = safe_path(a["out_dir"])
    os.makedirs(out_dir, exist_ok=True)
    res = []
    only = set(a.get("only") or [])
    for lay, parent in all_layers(image):
        if lay.is_group() or not lay.get_visible() or (only and lay.get_name() not in only):
            continue
        off = lay.get_offsets()
        w, h = max(1, int(lay.get_width() * scale)), max(1, int(lay.get_height() * scale))
        buf = lay.get_buffer()
        data = buf.get(Gegl.Rectangle.new(0, 0, w, h), scale, "A u8", Gegl.AbyssPolicy.NONE)
        fn = os.path.join(out_dir, f"{lay.get_id()}.a8")
        with open(fn, "wb") as f:
            f.write(struct.pack("<II", w, h))
            f.write(bytes(data))
        info = layer_info(lay, parent)
        info.update({"alpha": fn, "ax": int(off.offset_x * scale), "ay": int(off.offset_y * scale), "aw": w, "ah": h})
        res.append(info)
    return {"scale": scale, "layers": res, "width": int(image.get_width() * scale),
            "height": int(image.get_height() * scale)}


def alpha_bbox(drawable, w, h):
    data = bytes(drawable.get_buffer().get(Gegl.Rectangle.new(0, 0, w, h), 1.0, "A u8", Gegl.AbyssPolicy.NONE))
    rows = [y for y in range(h) if any(data[y * w:(y + 1) * w])]
    if not rows:
        return None
    cols = [x for x in range(w) if any(data[x::w])]  # strided slices run in C
    return {"x": cols[0], "y": rows[0], "w": cols[-1] - cols[0] + 1, "h": rows[-1] - rows[0] + 1}


def op_text_fit(a):
    """For every text layer: how big its text really renders (same font, size, spacing, wrap width) compared with its
    box. A fixed box smaller than the rendered text clips it in the output."""
    d = doc(a)
    image = d["image"]
    out = []
    for lay, parent in all_layers(image):
        if not lay.is_text_layer() or not lay.get_visible():
            continue
        t = Gimp.TextLayer.get_by_id(lay.get_id())
        bw, bh = t.get_width(), t.get_height()
        probe_h = max(bh * 4 + 200, 400)
        tmp = Gimp.TextLayer.new(image, t.get_text() or " ", t.get_font(), t.get_font_size()[0], Gimp.Unit.pixel())
        image.insert_layer(tmp, None, 0)
        try:
            tmp.set_justification(t.get_justification())
            tmp.set_line_spacing(t.get_line_spacing())
            tmp.set_letter_spacing(t.get_letter_spacing())
            tmp.resize(bw, probe_h)
            bb = alpha_bbox(tmp, bw, probe_h)
            natural = Gimp.TextLayer.new(image, t.get_text() or " ", t.get_font(), t.get_font_size()[0], Gimp.Unit.pixel())
            image.insert_layer(natural, None, 0)
            nw, nh = natural.get_width(), natural.get_height()
            image.remove_layer(natural)
        finally:
            image.remove_layer(tmp)
        need_h = (bb["y"] + bb["h"]) if bb else 0
        off = lay.get_offsets()
        out.append({"name": lay.get_name(), "id": lay.get_id(), "box": [off.offset_x, off.offset_y, bw, bh],
                    "rendered_height": need_h, "natural": [nw, nh], "clipped": need_h > bh + 1,
                    "wrapped": nw > bw + 1, "text": (t.get_text() or "")[:200], "font": t.get_font().get_name(),
                    "size": t.get_font_size()[0]})
    return {"text_layers": out}


def op_text_extents(a):
    font = font_of(a.get("font"))
    r = Gimp.text_get_extents_font(a.get("text", ""), float(a.get("size", 32)), font)
    return {"width": r[1], "height": r[2], "ascent": r[3], "descent": r[4]} if len(r) > 4 else {"raw": list(r)}


def op_fingerprint(a):
    """Deterministic state hash for 'did anyone change this document': layer structure without ids (ids change on
    reopen) and each layer's pixels read from its buffer at a fixed scale. Not the display thumbnail: in GUI mode it
    depends on when the projection was last rendered, which recorded a false person's edit (2026-11-08)."""
    d = doc(a)
    image = d["image"]
    h = hashlib.sha256()
    n = 0
    for lay, parent in all_layers(image):
        info = layer_info(lay, parent)
        info.pop("id", None)
        h.update(json.dumps(info, sort_keys=True, default=str).encode())
        if not lay.is_group():
            w, hh = max(1, lay.get_width() // 8), max(1, lay.get_height() // 8)
            px = lay.get_buffer().get(Gegl.Rectangle.new(0, 0, w, hh), 0.125, "R'G'B'A u8", Gegl.AbyssPolicy.NONE)
            h.update(bytes(px))
        n += 1
    h.update(f"{image.get_width()}x{image.get_height()}".encode())
    return {"fingerprint": h.hexdigest(), "dirty": image.is_dirty(), "layer_count": n}


def op_display(a):
    d = doc(a)
    if a.get("show", True):
        show(a["doc"])
    elif d["display"] is not None and d["display"].is_valid():
        d["display"].delete()
        d["display"] = None
    return {"display": bool(d["display"])}


def op_quit(a):
    raise SystemExit(0)


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


OPS = {k[3:]: v for k, v in globals().items() if k.startswith("op_")}


def serve():
    try:
        os.unlink(SOCK)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o600)
    srv.listen(4)
    with open(SOCK + ".ready", "w") as f:
        f.write(json.dumps({"pid": os.getpid(), "gimp": Gimp.version(), "gui": GUI, "ts": time.time()}))
    while True:
        conn, _ = srv.accept()
        conn.settimeout(600)
        f = conn.makefile("rwb")
        try:
            for line in f:
                try:
                    req = json.loads(line)
                    op = OPS.get(req.get("op"))
                    if op is None:
                        raise OpError("OP_UNKNOWN", f"unknown op {req.get('op')!r}")
                    t0 = time.time()
                    front((req.get("args") or {}).get("doc"))
                    res = {"id": req.get("id"), "ok": True, "result": op(req.get("args") or {}),
                           "ms": int((time.time() - t0) * 1000)}
                except OpError as e:
                    res = {"id": req.get("id") if isinstance(req, dict) else None, "ok": False,
                           "error": {"code": e.code, "message": str(e)}}
                except KeyError as e:
                    # a key the caller did not send is a missing argument (their mistake, said plainly); a key that is
                    # present in the arguments failed somewhere inside: that stays a GIMP_ERROR (2026-11-08: a rect
                    # without "h" was a GIMP_ERROR three times and the breaker quarantined the capability)
                    k = e.args[0] if e.args else None
                    args_ = req.get("args") if isinstance(req, dict) else None
                    missing = (isinstance(k, str) and isinstance(args_, dict) and k not in args_
                               and k not in [v for v in args_.values() if isinstance(v, str)])  # not a lookup by a value they sent
                    res = {"id": req.get("id") if isinstance(req, dict) else None, "ok": False,
                           "error": {"code": "ARG_MISSING", "message": f"{req.get('op')}{' kind ' + str(args_.get('kind')) if args_.get('kind') else ''} needs {k!r}"}
                           if missing else {"code": "GIMP_ERROR", "message": f"KeyError: {e}"[:800], "trace": traceback.format_exc(limit=4)[-1500:]}}
                except SystemExit:
                    f.write(b'{"ok":true,"result":{"quit":true}}\n')
                    f.flush()
                    raise
                except Exception as e:  # noqa: BLE001
                    res = {"id": req.get("id") if isinstance(req, dict) else None, "ok": False,
                           "error": {"code": "GIMP_ERROR", "message": f"{type(e).__name__}: {e}"[:800],
                                     "trace": traceback.format_exc(limit=4)[-1500:]}}
                f.write(json.dumps(res, ensure_ascii=False, default=str).encode() + b"\n")
                f.flush()
        except (ConnectionError, socket.timeout, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


serve()
