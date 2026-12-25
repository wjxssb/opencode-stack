"""Learn a named native control only when its distinctive pre-click appearance and selected state are both observed."""
from collections import Counter
import hashlib
import time

from PIL import Image

from verified_nav import digest, key

ROLES = {"check box", "radio button", "toggle button", "switch"}


def eligible(box, parts):
    return (getattr(box, "nav_program", None) and parts and not parts.get("partial") and not parts.get("modal")
            and any(p.get("role") in ROLES for p in parts["items"]))


def sample(box, parts, image):
    if not eligible(box, parts) or not (scene := image.info.get("detail_scene")):
        return None
    windows = {(w.get("dest"), w.get("path"), w.get("name")) for p in parts["items"]
               if (w := p.get("window")) and w.get("name")}
    if len(windows) != 1:
        return None
    window = next(iter(windows))
    if not all(window):
        return None
    controls = [p for p in parts["items"] if p["role"] in ROLES]
    if not 1 <= len(controls) <= 24:
        return None
    left, top, right, bottom = scene["bounds"]
    rows = []
    for p in controls:
        label, states = key(p.get("name")), p.get("states", [])
        x, y, w, h = p["box"]
        if (not label or "disabled" in states or not p.get("dest") or not p.get("path") or
                not (8 <= w <= 300 and 8 <= h <= 150) or x < left or y < top or x+w > right or y+h > bottom or
                any(x < r and l < x+w and y < b and t < y+h for l,t,r,b in scene['overlays'])):
            continue
        # Only the inside of the already-visible control. The reduced shape discards position and native scale.
        patch = image.crop((x,y,x+w,y+h)).convert("RGB").resize((8,8), Image.Resampling.BOX)
        marks = bytes(v >> 4 for v in patch.tobytes())
        rows.append({"part":p["id"],"label":label,"role":p["role"],"identity":(p["dest"],p["path"],p["role"]),
                     "selected":bool(set(states) & {"checked","selected"}),"marks":marks,
                     "feature":hashlib.sha256(marks).hexdigest()})
    counts = Counter((r["role"],r["label"]) for r in rows)
    # Exact cross-session fingerprint matching is further restricted by local ambiguity, including near colours.
    for row in rows:
        row["distinct"] = counts[row["role"],row["label"]] == 1 and not any(
            other is not row and sum(abs(a-b) for a,b in zip(other["marks"],row["marks"])) <= len(row["marks"])
            for other in rows)
    return {"app":digest(box.nav_program+"\0"+window[2]),"window":window,"owner":scene["identity"],
            "epoch":image.info.get("gesture_owner",(None,))[0],"gen":parts["gen"],"rows":rows}


def observe(s, box, image, note):
    if (not s.caller() or not s.owned_by_caller(box) or s.read_control(box).get("mode") != "agent" or
            not (ref := (note.get("image") or {}).get("view_id")) or not (view := box.views.get(ref))):
        return
    if view["region"] != {"x":0,"y":0,"width":image.width,"height":image.height}:
        return
    snap = sample(box, getattr(box,"parts",None), image)
    if not snap:
        return
    for row in snap["rows"]:
        del row["marks"]
    snap.update(view=ref, sha256=view["sha256"])
    view["visual_selection"] = snap
    if getattr(s.CALL,"request_tool",None) != "sandbox_screenshot":
        return
    wanted = key(getattr(s.CALL,"find_control",None))
    choices = [{k:r[k] for k in ("label","role","part","feature")}
               for r in snap["rows"] if r["distinct"] and not r["selected"] and (not wanted or wanted==r["label"])]
    if choices:
        s.CALL.navigation = {**(getattr(s.CALL,"navigation",None) or {}), "session":s.caller(), "sandbox":box.id,
                             "visual_candidates":{"app":snap["app"],"items":choices}}


def before(s, box, args, item):
    view = getattr(box,"views",{}).get(args.get("view_id") or getattr(box,"returned_view",None)) or {}
    old = view.get("visual_selection")
    if not old or s.snapshot_expired(view["time"], time.monotonic()):
        return None
    target = next((r for r in old["rows"] if r["identity"]==(item["dest"],item["path"],item["role"])),None)
    if not target or target["selected"] or not target["distinct"]:
        return None
    try:
        now = sample(box, box.parts, box.capture_detail())
    except (OSError, RuntimeError):
        return None
    if not now or any(now[k]!=old[k] for k in ("app","epoch","window","owner")):
        return None
    live = next((r for r in now["rows"] if r["identity"]==target["identity"]),None)
    if not live or any(live[k]!=target[k] for k in ("feature","role","label","distinct","selected")):
        return None
    return old, target


def verified(box, before, note):
    now = ((getattr(box,"views",{}).get((note.get("image") or {}).get("view_id")) or {}).get("visual_selection"))
    old,target = before
    if (not now or any(now[k]!=old[k] for k in ("app","window","owner","epoch")) or now["gen"]<=old["gen"]
            or now["view"]==old["view"] or old["sha256"]==now["sha256"]):
        return None
    current = next((r for r in now["rows"] if r["identity"]==target["identity"]),None)
    if not current or current["label"]!=target["label"] or not current["selected"]:
        return None
    previous = {r["identity"]:r["selected"] for r in old["rows"]}
    if any(r["selected"] and r is not current and not previous.get(r["identity"]) for r in now["rows"]):
        return None
    return {"app":old["app"], "role":target["role"], "label":target["label"], "feature":target["feature"],
            "verification":"native_checked_after_named_click", "before_view":old["view"],"after_view":now["view"],
            "before_sha256":old["sha256"],"after_sha256":now["sha256"]}
