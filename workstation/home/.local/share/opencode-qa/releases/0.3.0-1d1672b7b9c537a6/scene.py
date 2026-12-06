"""scene_audit: a web page (three.js, SVG, canvas, CSS animation) swept over fixed times × camera views, with
geometric checks from the scene itself (mesh intersections, penetration depth, clearance; SVG overlaps) and
close-ups of the worst findings. Runs web/driver.mjs (visible Chrome on the agent's display, fake clock)."""
from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

from media import _font

HERE = Path(__file__).resolve().parent
NODE = os.environ.get("QA_NODE", "/home/frank/.local/share/node-v22.16.0-linux-x64/bin/node")
DISPLAY = os.environ.get("QA_DISPLAY", ":418")
XAUTH = os.environ.get("QA_XAUTHORITY", "/home/frank/.local/state/opencode-browser-private-display/Xauthority")


class SceneError(Exception):
    pass


def default_times(duration_s: float, count: int) -> list[int]:
    count = max(1, min(int(count), 24))
    return [round(duration_s * 1000 * (k + 0.5) / count) for k in range(count)]


def _sheet(rows: list[list[tuple[str, str]]], out: Path, budget_px: int = 2_200_000, title: str = "") -> dict:
    """rows of (label, png path) tiles → one labelled grid picture."""
    imgs = [[(lab, Image.open(p).convert("RGB")) for lab, p in r if p and Path(p).exists()] for r in rows]
    imgs = [r for r in imgs if r]
    if not imgs:
        return {}
    w0, h0 = imgs[0][0][1].size
    cols = max(len(r) for r in imgs)
    n = sum(len(r) for r in imgs)
    scale = min(1.0, math.sqrt(budget_px / max(1, n * w0 * h0)))
    tw, th = max(64, int(w0 * scale)), max(48, int(h0 * scale))
    lab_h, top = 16, (22 if title else 0)
    canvas = Image.new("RGB", (cols * (tw + 4) + 4, top + len(imgs) * (th + lab_h + 4) + 4), (25, 25, 25))
    d = ImageDraw.Draw(canvas)
    f = _font(12)
    if title:
        d.text((6, 4), title, fill=(255, 255, 255), font=f)
    for ri, r in enumerate(imgs):
        for ci, (lab, im) in enumerate(r):
            x, y = 4 + ci * (tw + 4), top + 4 + ri * (th + lab_h + 4)
            canvas.paste(im.resize((tw, th), Image.LANCZOS), (x, y + lab_h))
            d.text((x + 2, y + 1), lab[: int(tw / 7)], fill=(255, 230, 120), font=f)
    canvas.save(out)
    return {"path": str(out), "size": list(canvas.size), "tile_scale": round(scale, 3)}


def run(target: str, out_dir: Path, times_ms: list[int] | None = None, duration_s: float | None = None, count: int = 6,
        viewport=(1280, 720), dpr: float = 1, seek_js: str | None = None, three: dict | bool | None = None,
        svg: dict | bool | None = None, serve_root: str | None = None, settle_ms: int = 800, timeout_s: int = 300, closeups: int = 4,
        viewports: list | None = None, layout: dict | bool | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    if times_ms is None:
        times_ms = default_times(duration_s or 2.0, count)
    req = {"out_dir": str(out_dir), "times_ms": [int(t) for t in times_ms], "viewport": list(viewport), "dpr": dpr,
           "display": DISPLAY, "xauthority": XAUTH, "settle_ms": settle_ms, "three": three if three is not None else {}, "svg": svg if svg is not None else {},
           "layout": layout if layout is not None else {}}
    if target.startswith(("http://", "https://")):
        req["url"] = target
    else:
        p = Path(target).expanduser().resolve()
        if not p.is_file():
            raise SceneError(f"{p}: not a file (give an http(s) URL or a local .html file)")
        from paths import archive_dir
        if archive_dir().resolve() in p.parents and not serve_root:
            # an archived page is served alone from a private folder: never the whole media archive (review)
            import shutil
            alone = out_dir / "serve"; alone.mkdir(parents=True, exist_ok=True)
            p = Path(shutil.copy2(p, alone / ("index" + p.suffix)))
        req["file"] = str(p)
        if serve_root:
            req["serve_root"] = str(Path(serve_root).expanduser().resolve())
    if seek_js:
        req["seek_js"] = seek_js
    vps = []
    for v in (viewports or [viewport]):
        if list(v) not in vps:
            vps.append(list(v))
    vps = vps[:4]
    req["viewport"] = vps[0]
    if len(vps) > 1:
        req["out_dir"] = str(out_dir / f"vp-{vps[0][0]}x{vps[0][1]}")
    import time as _t
    deadline = _t.time() + 560          # the whole call stays under the host's 600 s MCP limit
    left = lambda: max(30, min(timeout_s, int(deadline - _t.time())))  # noqa: E731
    raw = _drive(req, left())
    res = summarise(raw, Path(req["out_dir"]))
    # the same page at the other window sizes (phone, tablet, …): page pictures and layout, no 3D work again
    others = []
    for vp in vps[1:]:
        d = out_dir / f"vp-{vp[0]}x{vp[1]}"
        if deadline - _t.time() < 40:
            res.setdefault("viewports_not_checked", []).append(vp); continue
        others.append(_drive(dict(req, viewport=vp, out_dir=str(d), three=False, svg=False), left()))
        sheet = _sheet([[(f"{vp[0]}x{vp[1]} t={t['t_ms']/1000:.2f}s", t.get("page")) for t in others[-1].get("times", [])]], d / "coverage-sheet.png",
                       title=f"viewport {vp[0]}x{vp[1]}: sampled times")
        res.setdefault("coverage_sheets_other_viewports", []).append(sheet)
    lay = layout_summary([raw] + others)
    if lay:
        res["layout"] = lay
    # second pass: the same page at the same fake times, cameras around the top-ranked findings
    targets = []
    for k, f in enumerate((res.get("three") or {}).get("findings", [])[:closeups]):
        w = f.get("worst") or {}
        if not w.get("centre"):
            continue
        b = w["box"]
        ext = max(b[3] - b[0], b[4] - b[1], b[5] - b[2])
        fd = ((res.get("three") or {}).get("focus") or {}).get("diagonal") or 1
        targets.append({"id": k, "t_ms": w["t_ms"], "centre": w["centre"], "radius": max(ext * 2.5, fd * 0.06), "a": f["a"], "b": f["b"]})
    if targets:
        req2 = dict(req, times_ms=sorted({t["t_ms"] for t in targets}), closeups=targets, svg=False, layout=False,
                    three=dict(req["three"] or {}, views=False) if isinstance(req["three"], dict) else req["three"])
        raw2 = _drive(req2, left())
        rows = []
        by_id = {c["id"]: (t["t_ms"], c) for t in raw2.get("times", []) for c in t.get("closeups", [])}
        for k in sorted(by_id):
            t_ms, c = by_id[k]
            f = res["three"]["findings"][k]
            f["closeup_row"] = len(rows) + 1
            rows.append([(f"#{k+1} t={t_ms/1000:.2f}s {f['a_label']} × {f['b_label']} {p['view']}", p["png"]) for p in c["pngs"]])
        if rows:
            res["closeup_sheet"] = _sheet(rows, out_dir / "closeups.png", title="close-ups of the ranked findings (row = finding #, columns = directions; the contact is at the centre)")
    return res


def _drive(req: dict, timeout_s: int) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENCODE_", "LD_"))}
    try:
        proc = subprocess.run([NODE, str(HERE / "web" / "driver.mjs")], input=json.dumps(req).encode(), capture_output=True,
                              timeout=timeout_s, env=env, cwd=str(HERE / "web"))
    except subprocess.TimeoutExpired:
        # the driver's browser goes with it (Playwright's pipe closes); say what to do instead of a generic error
        raise SceneError(f"the scene did not finish within {timeout_s} s: ask for fewer times_ms/views, or pairs=[[a, b]] to check fewer parts")
    try:
        raw = json.loads(proc.stdout.decode() or "{}")
    except json.JSONDecodeError:
        raise SceneError(f"driver failed ({proc.returncode}): {proc.stderr.decode(errors='replace')[-1500:]}")
    if raw.get("fatal") and not raw.get("times"):
        raise SceneError(raw["fatal"])
    return raw


def layout_summary(raws: list) -> dict | None:
    """Page layout/design findings over every viewport and time: each distinct finding once, with where it shows."""
    kinds = {"text_overlaps": ("a", "b"), "clipped_text": ("el",), "broken_images": ("el",), "low_contrast": ("el",), "small_targets": ("el",)}
    found = {k: {} for k in kinds}
    wide, per_vp = [], []
    for raw in raws:
        for t in raw.get("times", []):
            lay = t.get("layout")
            if not lay:
                continue
            vp = f"{lay['viewport'][0]}x{lay['viewport'][1]}"
            per_vp.append({"viewport": vp, "t_ms": t["t_ms"], "text_overlaps": lay["text_overlap_count"], "clipped": lay["clipped_count"],
                           "low_contrast": lay["low_contrast_count"], "small_targets": lay["small_target_count"], "broken_images": len(lay["broken_images"]),
                           "wider_than_window_by": (lay["wider_than_window"] or {}).get("by_css_px", 0)})
            if lay.get("wider_than_window"):
                wide.append({"viewport": vp, "t_ms": t["t_ms"], **lay["wider_than_window"]})
            for k, keys in kinds.items():
                for item in lay.get(k, []):
                    key = tuple(item.get(x) for x in keys)
                    e = found[k].setdefault(key, dict(item, seen=[]))
                    e["seen"].append(f"{vp}@{t['t_ms']}ms")
    if not per_vp:
        return None
    out = {"per_viewport_and_time": per_vp, "wider_than_window": wide[:8]}
    for k in kinds:
        items = list(found[k].values())
        for e in items:
            e["seen"] = e["seen"][:8]
        out[k] = items[:25]
    out["how_to_read"] = ("text_overlaps: text painted over other text (the box is where); clipped_text: text cut off by its own box; "
                          "wider_than_window: the page scrolls sideways at that size; low_contrast: WCAG ratio below 4.5 (3 for large text); "
                          "small_targets: links/buttons under 24 CSS px. Element names are CSS paths; look at the page picture of that viewport and time.")
    return out


def summarise(raw: dict, out_dir: Path) -> dict:
    times = raw.get("times", [])
    res = {"url": raw.get("url"), "times_ms": [t["t_ms"] for t in times], "page_errors": raw.get("errors", [])[:10]}
    if raw.get("fatal"):
        res["fatal"] = raw["fatal"][:600]
    # coverage sheet: one row per time — the page as the user sees it, then each camera view
    rows = []
    for t in times:
        r = [(f"t={t['t_ms']/1000:.2f}s page", t.get("page"))]
        r += [(f"t={t['t_ms']/1000:.2f}s {v['view']}", v["png"]) for v in t.get("views", [])]
        rows.append(r)
    res["coverage_sheet"] = _sheet(rows, out_dir / "coverage-sheet.png", title="rows = sampled times, columns = page + fixed camera views")
    three = raw.get("three_present")
    if three and three.get("scenes"):
        pairs = {}
        for t in times:
            a = t.get("audit") or {}
            for h in a.get("intersections", []):
                k = (h["a"], h["b"])
                e = pairs.setdefault(k, {"a": h["a"], "b": h["b"], "a_label": h.get("a_label"), "b_label": h.get("b_label"), "same_group": h["same_group"],
                                         "times_ms": [], "rels": set(), "ca": [], "cb": [], "in_focus": h.get("in_focus", True), "max_depth": 0.0, "depth_of_smaller": 0.0, "worst": None})
                if h.get("centre_in_a"):
                    e["ca"].append(h["centre_in_a"]); e["cb"].append(h["centre_in_b"])
                e["times_ms"].append(t["t_ms"])
                e["rels"].add(tuple(h.get("rel", [])))
                if h["depth"] >= e["max_depth"]:
                    e["max_depth"], e["depth_of_smaller"] = h["depth"], h.get("depth_of_smaller", 0)
                    e["worst"] = {"t_ms": t["t_ms"], "centre": h["centre"], "box": h["box"], "curve_length": h["curve_length"], "deepest": h.get("deepest")}
        n_times = len(times)
        found = []
        def spread(pts):
            if len(pts) < 2:
                return 0.0
            return max(math.dist(p, q) for p in pts for q in pts)
        diag = next(((t.get("audit") or {}).get("scene_diagonal") for t in times if t.get("audit")), 1) or 1
        for e in pairs.values():
            moving = len(e.pop("rels")) > 1
            partial = len(e["times_ms"]) < n_times
            ca, cb = e.pop("ca"), e.pop("cb")
            # contact moving over a part by more than its own depth (and > 0.2 % of the scene) = sliding through it
            slide = max(spread(ca), spread(cb))
            e["contact_travel"] = round(slide, 4)
            sliding = moving and slide > max(2 * e["max_depth"], 0.002 * diag)
            if sliding:
                e["kind"] = "sliding through (contact moves over a part: clipping)"
            elif partial:
                e["kind"] = "appears only at some times"
            elif moving:
                e["kind"] = "joint (moving parts, contact fixed in both: often an articulation)"
            else:
                e["kind"] = "rigid overlap (same at every time: often how the model was built)"
            e["max_depth"] = round(e["max_depth"], 4)
            found.append(e)
        rank = {"sliding through (contact moves over a part: clipping)": 0, "appears only at some times": 1,
                "joint (moving parts, contact fixed in both: often an articulation)": 2, "rigid overlap (same at every time: often how the model was built)": 3}
        # repeated parts (16 spokes against one rim) are one finding with a count
        groups = {}
        for e in found:
            k = (e["a_label"], e["b_label"], e["kind"])
            g = groups.get(k)
            if g is None:
                groups[k] = dict(e, instances=1, examples=[(e["a"], e["b"])])
            else:
                g["instances"] += 1
                if len(g["examples"]) < 3:
                    g["examples"].append((e["a"], e["b"]))
                if e["max_depth"] > g["max_depth"]:
                    for f_ in ("max_depth", "depth_of_smaller", "worst", "a", "b"):
                        g[f_] = e[f_]
                g["times_ms"] = sorted(set(g["times_ms"]) | set(e["times_ms"]))
        found = sorted(groups.values(), key=lambda e: (not e.get("in_focus", True), rank.get(e["kind"], 3), -e["depth_of_smaller"], -e["max_depth"]))
        a0 = next((t.get("audit") for t in times if t.get("audit")), {}) or {}
        res["three"] = {"meshes": a0.get("meshes"), "scene_diagonal": a0.get("scene_diagonal"), "focus": a0.get("focus"),
                        "in_focus_findings": sum(1 for e in found if e.get("in_focus", True)), "pairs_tested_per_time": a0.get("pairs_tested"),
                        "truncated": any((t.get("audit") or {}).get("truncated") for t in times),
                        "intersecting_pairs": sum(e["instances"] for e in found), "findings_total": len(found),
                        "sliding": sum(e["kind"].startswith("sliding") for e in found), "joints": sum(e["kind"].startswith("joint") for e in found),
                        "partial": sum(e["kind"].startswith("appears") for e in found), "rigid": sum(e["kind"].startswith("rigid") for e in found),
                        "findings": found[:60],
                        "clearance": [c for t in times for c in ((t.get("audit") or {}).get("clearance") or []) if c.get("ok") is False][:20],
                        "how_to_read": "depth = how far a vertex of one part is inside the other (scene units); depth_of_smaller = that depth / the smaller part's size. "
                                       "A rigid overlap can be intended construction (a beak cone sunk into a head) or a defect (spokes through a tyre): look at its close-up. "
                                       "Pass allow=[[regexA, regexB]] for intended contacts and pairs=[[...]] to restrict; name your objects (obj.name) to make reports readable."}
    elif three is not None:
        res["three"] = {"present": False}
    svg_pairs = {}
    for t in times:
        s = t.get("svg") or {}
        for o in s.get("overlaps", []):
            e = svg_pairs.setdefault((o["a"], o["b"]), {"a": o["a"], "b": o["b"], "times_ms": [], "max_overlap_css_px2": 0, "on_top": o["on_top"], "box_css": o["box_css"]})
            e["times_ms"].append(t["t_ms"])
            if o["overlap_css_px2"] > e["max_overlap_css_px2"]:
                e["max_overlap_css_px2"], e["box_css"] = o["overlap_css_px2"], o["box_css"]
    if svg_pairs:
        lst = list(svg_pairs.values())
        for e in lst:
            e["kind"] = "appears only at some times (moving parts meet)" if len(e["times_ms"]) < len(times) else "at every time"
        lst.sort(key=lambda e: (e["kind"].startswith("at every"), -e["max_overlap_css_px2"]))
        res["svg"] = {"elements": max((t.get("svg") or {}).get("elements", 0) for t in times), "overlapping_pairs": len(lst), "findings": lst[:30],
                      "how_to_read": "overlap in CSS px² of painted area (fill or stroke) shared by two elements with ids; layering may be intended — dynamic ones first"}
    (out_dir / "scene-audit.json").write_text(json.dumps(raw, indent=1))
    res["raw"] = str(out_dir / "scene-audit.json")
    res["next"] = "read the coverage sheet and the close-ups (read with image:{grid} or regions to zoom); rerun with times_ms around a finding to sample it densely"
    return res
