"""Geometry measured on the sandbox's own X connection. All rectangles are half-open."""
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import shutil
import subprocess
import sys
import tempfile
import time


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def device_identity(backend):
    files = [backend, shutil.which("xdotool"), __file__]
    files.extend(str(Path(__file__).with_name(name)) for name in ("server.py", "pointer_gesture.py", "gesture_sequence.py"))
    identity = []
    for name in files:
        try:
            stat = os.stat(name)
            identity.append((name, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except (TypeError, OSError):
            identity.append((name, None))
    return _binary_identity(tuple(identity))


@lru_cache(maxsize=8)
def _binary_identity(files):
    result = []
    for item in files:
        if len(item) > 2:
            result.append((Path(item[0]).name, hashlib.sha256(Path(item[0]).read_bytes()).hexdigest()))
    return digest(result)


@lru_cache(maxsize=16)
def _file_hash(path,size,mtime,inode):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def file_hash(path):
    if path:
        st = os.stat(path)
        return _file_hash(path,st.st_size,st.st_mtime_ns,st.st_ino)


def probe_matches(report,env):
    if len(env.get("native_heads", [])) > 1:
        return False  # The sibling calibration harness has only a single head.
    screens = report.get("screens") or []
    if (report.get("schema")!="opencode.pointer-canary/1" or report.get("status")!="PASS"
            or report.get("controlledFault") or len(screens)!=1 or report.get("backend")!=env["backend"].lower()):
        return False
    screen = screens[0]
    return (screen.get("status")=="PASS" and screen.get("geometry",{}).get("screen")==env["root_size"]
            and screen.get("backendExecutable",{}).get("sha256")==env["backend_executable_sha256"]
            and screen.get("xdotoolSha256")==env["absolute_driver_sha256"]
            and screen.get("extraSideEffects")==0)


def display_state(d, box, geometry):
    from Xlib import X
    screen = d.screen()
    root = screen.root
    prop = root.get_full_property(d.intern_atom("_NET_CURRENT_DESKTOP"), X.AnyPropertyType)
    desktop = int(prop.value[0]) if prop is not None and len(prop.value) else None
    prop = root.get_full_property(d.intern_atom("RESOURCE_MANAGER"), X.AnyPropertyType)
    match = re.search(rb"(?im)^Xft\.dpi\s*:\s*([\d.]+)", bytes(prop.value)) if prop is not None else None
    monitors = []
    try:
        for m in root.xrandr_get_monitors(True).monitors:
            monitors.append({"name": d.get_atom_name(m.name), "root_rect": [m.x, m.y, m.width_in_pixels, m.height_in_pixels],
                             "mm": [m.width_in_millimeters, m.height_in_millimeters], "primary": bool(m.primary),
                             "outputs": list(m.crtcs)})
    except Exception:
        pass
    outputs = []
    try:
        resources = root.xrandr_get_screen_resources_current()
        for crtc in resources.crtcs:
            c = d.xrandr_get_crtc_info(crtc, resources.config_timestamp)
            if c.mode:
                outputs.append({"crtc": crtc, "root_rect": [c.x,c.y,c.width,c.height], "rotation_mask": c.rotation,
                                "outputs": list(c.outputs)})
    except Exception:
        pass
    backend = "Xephyr" if getattr(box, "on_agent_screen", False) or getattr(box,"head_layout",None) else "Xvfb"
    executable = shutil.which(backend)
    try:
        peer = d.display.socket.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12)
        pid = struct.unpack("3i",peer)[0]
        candidate = Path(os.readlink(f"/proc/{pid}/exe"))
        if candidate.name == backend:
            executable = str(candidate)
    except (AttributeError,OSError,ValueError):
        pass
    result = {"backend": backend, "backend_id": device_identity(executable), "backend_executable_sha256":file_hash(executable),
              "absolute_driver_sha256":file_hash(shutil.which("xdotool")), "screen": d.get_default_screen(),
              "root_xid": root.id, "private_display": box.display, "desktop": desktop,
              "root_size": [geometry.width,geometry.height], "screen_mm": [screen.width_in_mms,screen.height_in_mms],
              "origin": [0,0], "aspect_ratio": [geometry.width,geometry.height], "monitors": monitors, "crtcs": outputs,
              "dpi_resource": match.group(1).decode() if match else None,
              "gtk_scale": box.env.get("GDK_SCALE"), "gtk_dpi_scale": box.env.get("GDK_DPI_SCALE")}
    if getattr(box, "head_layout", None):
        import private_layout
        result["native_heads"] = private_layout.geometry(d)["heads"]
    # The frame buffer is already in the root orientation; adding RandR rotation or DPI again would move input.
    result["fingerprint"] = digest(result)
    return result


def center(index, origin, source, returned):
    if float(index).is_integer():
        offset = ((2 * int(index) + 1) * source) // (2 * returned)
    else:
        offset = math.floor((index + .5) * source / returned)
    return origin + min(source-1,max(0,offset))


def crop(view, region):
    r = view["region"]
    out = []
    for axis, length in (("x","width"), ("y","height")):
        count = view[length]
        left, right = max(0, region[axis]), min(count, region[axis] + region[length])
        if left >= right:
            return None
        native_left = left * r[length] // count
        native_right = (right * r[length] + count - 1) // count
        out.append((r[axis] + native_left, native_right - native_left))
    return {"x":out[0][0],"y":out[1][0],"width":out[0][1],"height":out[1][1]}


def observe_environment(box, env):
    if not env:
        return
    old = getattr(box, "coordinate_environment", None)
    box.coordinate_environment = env
    if old and old["fingerprint"] != env["fingerprint"]:
        box.coordinate_calibration = {"required": True, "trigger": "display_or_backend_changed",
                                      "prior": old["fingerprint"], "current": env["fingerprint"]}


def mismatch(box, wanted, actual):
    if not actual:
        return
    samples = getattr(box, "landing_errors", [])
    samples.append((wanted, actual))
    box.landing_errors = samples[-4:]
    current = (actual[0]-wanted[0], actual[1]-wanted[1])
    if any(p != wanted and max(abs((q[i]-p[i])-current[i]) for i in (0,1)) <= 2 for p,q in samples[:-1]):
        box.coordinate_calibration = {"required": True, "trigger": "repeated_pointer_displacement",
                                      "observations": [{"wanted":p,"actual":q} for p,q in samples[-4:]]}


def _probe_receiver(box):
    nonce = os.environ.get("OPENCODE_POINTER_CANARY_NONCE", "")
    cmd = getattr(box, "command", ())
    script = str(Path(__file__).resolve().with_name("publish_pointer_canary.py"))
    return (os.environ.get("OPENCODE_POINTER_CANARY_CHILD") == "1" and re.fullmatch("[a-f0-9]{32}", nonce)
            and getattr(box, "owner", "") == "ses_private_pointer_canary_" + nonce
            and len(cmd) == 7 and list(cmd[:4]) == [sys.executable, "-B", script, "--receiver"] and cmd[-1] == nonce)


def ensure_calibrated(box, ToolError):
    if getattr(box, "head_layout", None):
        import private_layout
        private_layout.verify(box, ToolError)
    state = getattr(box, "coordinate_calibration", None)
    if not state or not state.get("required") or _probe_receiver(box):
        return
    if getattr(box, "head_layout", None):
        state.update(suspended=True, reason="multihead_calibration_unavailable")
        err = ToolError("COORDINATE_INPUT_PAUSED", "The private heads or their input mapping changed. Take a fresh observation. This layout has no qualified automatic correction.")
        err.receipt = {"phase":"PRE_INPUT", "input_dispatched":False, "calibration":state}
        raise err
    if state.get("suspended"):
        err = ToolError("COORDINATE_INPUT_PAUSED", "The private coordinate probe failed. Inspect its evidence or take over the session.")
        err.receipt = {"phase":"PRE_INPUT","input_dispatched":False,"calibration":state}
        raise err
    env = box.coordinate_environment
    width, height = env["root_size"]
    mm = env["screen_mm"][0]
    dpi = float(env["dpi_resource"] or (25.4 * width / mm if mm else 96))
    scale = env["gtk_scale"] or "1"
    script = Path(__file__).resolve().with_name("publish_pointer_canary.py")
    state["attempts"] = []
    # Only a sibling disposable receiver gets trial input. Never retry a user's click.
    with tempfile.TemporaryDirectory(prefix="pointer-check-", dir=box.root) as temp:
        output = Path(temp) / "probe.json"
        for attempt in range(2):
            output.unlink(missing_ok=True)
            cmd = [sys.executable,"-B",str(script),"--mode","runtime","--output",str(output),
                   "--seed",str(secrets.randbelow(1<<30)),"--resolution",f"{width}x{height}",
                   "--dpi",str(round(dpi)),"--gtk-scale",str(scale),"--backend",env["backend"].lower()]
            try:
                result = subprocess.run(cmd, timeout=65, capture_output=True)
                report = json.loads(output.read_bytes()) if output.exists() else {}
                passed = result.returncode == 0 and probe_matches(report,env)
                state["attempts"].append({"exit":result.returncode,"passed":passed,"evidence":report})
                if passed:
                    fit = correction_verified(report,env)
                    if report.get("calibration",{}).get("status") == "verified" and not fit:
                        continue
                    state.update(required=False, validated_at=time.time(), scope="isolated_backend_probe",
                                 environment=env["fingerprint"], transform=fit)
                    box.landing_errors = []
                    return
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                state["attempts"].append({"error":type(exc).__name__})
    state["suspended"] = True
    ensure_calibrated(box, ToolError)


def fit_axis_aligned(samples):
    """Recover only scale + translation of native absolute input. Anchors are independent observations."""
    if len(samples) < 3 or len(samples) > 64:
        return None
    try:
        pairs = [(tuple(s["command"]),tuple(s["observed"])) for s in samples]
        if any(len(p)!=2 or any(type(v) not in (float,int) or not math.isfinite(v) for v in p)
               for pair in pairs for p in pair):
            return None
    except (KeyError,TypeError):
        return None
    x,y = pairs[0][0]
    area = max(abs((a[0]-x)*(b[1]-y)-(a[1]-y)*(b[0]-x)) for a,_ in pairs for b,_ in pairs)
    if area < 100 or all(max(abs(c[i]-v[i]) for i in (0,1)) <= 2 for c,v in pairs):
        return None
    gains, offsets = [], []
    for i in (0,1):
        command = [c[i] for c,_ in pairs]
        observed = [v[i] for _,v in pairs]
        if max(command)-min(command) < 24:
            return None
        mean = sum(command)/len(command)
        truth = sum(observed)/len(observed)
        gain = sum((c-mean)*(v-truth) for c,v in zip(command,observed))/sum((c-mean)**2 for c in command)
        offset = truth - gain*mean
        if not .25 <= gain <= 4 or any(abs(gain*c+offset-v)>1 for c,v in zip(command,observed)):
            return None
        gains.append(gain)
        offsets.append(offset)
    return {"backend":"xdotool.absolute","gain":gains,"offset":offsets}


def correction_verified(report, env):
    c = report.get("calibration") or {}
    if len(env.get("native_heads", [])) > 1 or report.get("controlledFault") or c.get("status")!="verified" or c.get("backend")!="xdotool.absolute":
        return None
    fit = fit_axis_aligned(c.get("fit_anchors",[]))
    if not fit or fit != c.get("transform") or len(env.get("monitors",[]))>1:
        return None
    training = {tuple(a["command"]) for a in c["fit_anchors"]}
    validation = c.get("validation_anchors") or []
    if not validation:
        return None
    for a in validation:
        try:
            command,actual,expected = a["command"],a["observed"],a["expected"]
            buttons = a.get("buttonEvents",[])
            if (not a.get("nativeMarker",{}).get("atExpected") or len(buttons)!=2 or
                    [(v.get("event"),v.get("root")) for v in buttons] != [("press",actual),("release",actual)]):
                return None
            if (len(command)!=2 or len(actual)!=2 or len(expected)!=2 or tuple(command) in training
                    or not all(0 <= v < limit for v,limit in zip(expected,env["root_size"]))
                    or any(abs(actual[i]-expected[i])>1 or abs(command[i]*fit["gain"][i]+fit["offset"][i]-actual[i])>1 for i in (0,1))):
                return None
        except (KeyError,TypeError,ValueError):
            return None
    return fit


def dispatch(box, x, y):
    """The public intent stays in root pixels. A verified inverse is scoped to this backend and display generation."""
    env = getattr(box,"coordinate_environment",{}) or {}
    state = getattr(box,"coordinate_calibration",{}) or {}
    correction = state.get("transform") if state.get("environment")==env.get("fingerprint") else None
    fault = None
    if len(env.get("native_heads", [])) > 1:
        correction = None
    elif _probe_receiver(box):
        # Private receiver only. This tests a non-identity adapter without changing a real target or display.
        folder = Path(box.command[4])
        try:
            trial = folder / ("pointer-trial-"+box.command[-1]+".json")
            correction = json.loads(trial.read_text()) if trial.is_file() else json.loads(os.environ.get("OPENCODE_POINTER_CANARY_TRIAL","null"))
            fault = json.loads(os.environ.get("OPENCODE_POINTER_CANARY_FAULT","null"))
        except (OSError,ValueError):
            correction = fault = None
    command = [x,y]
    if correction:
        command = [round((v-correction["offset"][i])/correction["gain"][i]) for i,v in enumerate((x,y))]
    physical = command if not fault else [round(v*fault["gain"][i]+fault["offset"][i]) for i,v in enumerate(command)]
    # An inverse which would leave this device is not clamped onto an unrelated control.
    size = env.get("root_size")
    if size and any(not 0 <= v < size[i] for i,v in enumerate(command)):
        raise ValueError("The proven inverse cannot represent this target on the private device.")
    return physical, {"backend":"xdotool.absolute","space":"device-command-pixel","command":command,
                      "expected_root":[x,y],"correction_applied":bool(correction)}


def confirm_view_geometry(view):
    proof = view.get("encoded_geometry")
    if not proof or proof["sha256"] != view.get("sha256"):
        return
    w,h = proof["size"]
    x,y,rw,rh = proof["root_rect"]
    want = {"x":rw/w,"y":rh/h}
    if ((view["width"],view["height"]) != (w,h) or view["source_pixels_per_image_pixel"] != want
            or view["region"] != {"x":x,"y":y,"width":rw,"height":rh}):
        view.update(width=w,height=h,region={"x":x,"y":y,"width":rw,"height":rh},source_pixels_per_image_pixel=want,
                    mapping_repair={"reason":"metadata_disagreed_with_encoded_png_and_native_crop","sha256":proof["sha256"]})
        if view.get("geometry"):
            view["geometry"] = view_stamp(view, view["geometry"].get("display_fingerprint"))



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


def view_stamp(view, fingerprint):
    """The opencode.screen-geometry/1 stamp of a sandbox view: its region of the root, at the size it was returned."""
    r = view["region"]
    return screen_stamp(fingerprint, [view["source_width"], view["source_height"]], [r["x"], r["y"], r["width"], r["height"]],
                        [view["width"], view["height"]], cursor_drawn=False, captured_at=view.get("captured_at"),
                        basis="XGetImage")


def visible_stamp(fingerprint, root_size, region_root, image_size, **clock):
    """The stamp of a picture of region_root [x, y, w, h] (a window's pixels, which may reach past the root's edges)
    returned at image_size: only the part of the region on the root is stamped, as the part of the picture that shows
    it (image_rect); a pixel of the rest maps to no root pixel. (None, reason) when none of it is on the root."""
    size = [int(image_size[0]), int(image_size[1])]
    region, rect = [0, 0, 0, 0], [0, 0, 0, 0]
    for i in (0, 1):
        r0, rl, k = _Fr(region_root[i]), _Fr(region_root[i + 2]), _Fr(size[i]) / _Fr(region_root[i + 2])
        lo, hi = max(r0, _Fr(0)), min(r0 + rl, _Fr(int(root_size[i])))
        if hi <= lo:
            return None, (f"the picture shows root {'xy'[i]} {_num(r0)}..{_num(r0 + rl)}, none of it on the "
                          f"{int(root_size[0])}x{int(root_size[1])} root (off the screen)")
        region[i], region[i + 2] = lo, hi - lo
        rect[i], rect[i + 2] = (lo - r0) * k, (hi - lo) * k
    return screen_stamp(fingerprint, root_size, region, size, rect, **clock), None


def capture_stamp(image):
    """The opencode.screen-geometry/1 stamp of a whole-root capture (Box.capture: an X root image with its display
    environment and capture time in image.info), or None for a picture that does not say its screen."""
    env = image.info.get("display_environment") or {}
    if not env.get("fingerprint"):
        return None
    w, h = image.size
    return screen_stamp(env["fingerprint"], [w, h], [0, 0, w, h], [w, h], cursor_drawn=False,
                        captured_at=image.info.get("captured_at"), basis="XGetImage")


# ---- every picture this sandbox makes says where it lies on the root: one way to carry it, one registry of makers ----
# A picture (PIL image) carries its stamp in image.info: "geometry" (one stamp for the whole picture), "tiles" (a
# composite: [{label, box [x, y, w, h] of the picture, geometry}], each tile's stamp placed where the tile is), or
# "unstamped" (why it has none). picture_meta reads it for the answer (server.png puts it in the image part's _meta and
# the caller's text); PRODUCERS lists every function that makes a picture (test_picture_producers fails on one that is
# not listed), each with how its picture is stamped from what it produced, or why it is exempt.
GEOMETRY_META = "opencode.screen-geometry/1"


def picture_meta(image):
    """{"geometry": stamp} | {"tiles": [...]} | {"unstamped": why} of a picture, from what its maker put in image.info."""
    info = getattr(image, "info", None) or {}
    if info.get("geometry"):
        return {"geometry": info["geometry"]}
    if info.get("tiles"):
        return {"tiles": info["tiles"]}
    return {"unstamped": info.get("unstamped") or NO_STAMP}


NO_STAMP = "its maker did not say where it lies on the screen"


def stamped(image, meta):
    """image with meta (picture_meta's form, or a stamp) put in its info; returns image."""
    meta = {"geometry": meta} if meta and meta.get("schema") == SCREEN_GEOMETRY else (meta or {})
    for k in ("geometry", "tiles", "unstamped"):
        image.info.pop(k, None)
    image.info.update({k: v for k, v in meta.items() if k in ("geometry", "tiles", "unstamped") and v})
    return image


def tile_stamps(image):
    """The stamps a picture holds, as tiles of its own frame: [{box, geometry, label?}] (one tile for a whole stamp)."""
    meta = picture_meta(image)
    if "geometry" in meta:
        return [{"box": [0, 0, image.width, image.height], "geometry": meta["geometry"]}]
    return list(meta.get("tiles") or [])


def compose(size, placed_parts):
    """Tiles of a composite of size from [(picture, (x, y), (w, h), label)]: each part's stamps (each a stamp of that
    whole part, valid in its box), scaled to the size the part was drawn at and placed at (x, y). A part without a
    stamp becomes a tile that says why (never a guessed one)."""
    tiles = []
    for picture, at, drawn, label in placed_parts:
        own = tile_stamps(picture)
        if not own:
            tiles.append({"label": label, "box": [int(at[0]), int(at[1]), int(drawn[0]), int(drawn[1])], "geometry": None,
                          "unstamped": picture_meta(picture).get("unstamped")})
            continue
        kx, ky = _Fr(int(drawn[0]), picture.width), _Fr(int(drawn[1]), picture.height)
        for t in own:
            bx, by, bw, bh = t["box"]
            st = t.get("geometry")
            if st is not None and list(st["image_size"]) != [picture.width, picture.height]:
                st, why = None, "its stamp is of another picture size"
            else:
                why = t.get("unstamped")
            out = {"label": " / ".join(str(x) for x in (label, t.get("label")) if x) or None,
                   "box": [_num(at[0] + bx * kx), _num(at[1] + by * ky), _num(bw * kx), _num(bh * ky)],
                   "geometry": None if st is None else placed(scaled(st, [int(drawn[0]), int(drawn[1])]), list(size), list(at))}
            if out["geometry"] is None:
                out["unstamped"] = why or "no stamp"
            tiles.append(out)
    return tiles


def resized(image, size, resample=None):
    """image resized to size, its stamps with it (picture_meta)."""
    out = image.resize(tuple(size), resample) if resample is not None else image.resize(tuple(size))
    return stamped(out, _rescaled(picture_meta(image), image.size, size))


def _rescaled(meta, old, new):
    if meta.get("geometry"):
        return {"geometry": scaled(meta["geometry"], new)}
    if meta.get("tiles"):
        kx, ky = _Fr(int(new[0]), int(old[0])), _Fr(int(new[1]), int(old[1]))
        return {"tiles": [dict(t, box=[_num(t["box"][0] * kx), _num(t["box"][1] * ky), _num(t["box"][2] * kx), _num(t["box"][3] * ky)],
                               geometry=None if t.get("geometry") is None else scaled(t["geometry"], new))
                          for t in meta["tiles"]]}
    return meta


def cropped_picture(image, box):
    """image.crop(box) ([x0, y0, x1, y1]) with its stamp cropped the same way (a whole stamp only)."""
    out = image.crop(tuple(box))
    meta = picture_meta(image)
    if meta.get("geometry"):
        try:
            meta = {"geometry": cropped(meta["geometry"], [box[0], box[1], box[2] - box[0], box[3] - box[1]])}
        except ValueError as err:
            meta = {"unstamped": str(err)}
    elif meta.get("tiles"):
        meta = {"unstamped": "a crop of a composite"}
    return stamped(out, meta)


def caption(meta):
    """The words said with a picture about where it lies (one place: from the stamp it carries)."""
    if meta.get("geometry"):
        st = meta["geometry"]
        r, c = st["region_root"], st.get("clock") or {}
        return (f"shows root pixels [{r[0]:g}, {r[1]:g}, {r[2]:g}x{r[3]:g}] of the {st['root_size'][0]}x{st['root_size'][1]} "
                f"screen at {max(st['scale']):g} screen px per picture px"
                + (f", captured at {c['captured_at']:.3f}" if c.get("captured_at") is not None else ", moment not known"))
    if meta.get("tiles"):
        return f"{len(meta['tiles'])} tiles, each with its own place on the screen (tiles[].geometry)"
    return "not a stamped picture of the screen: " + meta.get("unstamped", "")


PRODUCERS = {
    # file:function -> "stamp: how" (its picture carries a stamp from what it produced) | "exempt: why"
    "bench_replay.py:show": "exempt: a benchmark paints a test screen onto an Xvfb root; nothing is returned",
    "bench_replay.py:ocr_words": "exempt: a benchmark's OCR input, never returned",
    "bench_replay.py:record": "exempt: a benchmark's recording",
    "replay.py:assemble": "stamp: the kept segments from the first one: the stamp of the clip that begins there (its "
                          "geometry at its first frame), said with the file (submit, replay_history files[].geometry)",
    "watch.py:record": "stamp: the recording's region of the root, x11grab, its first frame's time",
    "watch.py:changes": "exempt: segment keyframes decoded small and grey to measure change, never shown",
    "watch.py:cut": "stamp: the roll's stamp at the cut's first frame (roll.geometry(epoch0 + begins))",
    "watch.py:mux": "stamp: the picture stream copied unchanged: the recording's stamp stays the file's",
    "watch.py:mix_sound": "exempt: sound only",
    "watch.py:sound_levels": "exempt: sound only",
    "watch.py:listen": "exempt: sound only",
    "bench_replay.py:text_sheet": "exempt: a benchmark's test screen",
    "bench_replay.py:measure_text": "exempt: a benchmark's test screens",
    "bench_replay.py:measure_flashes": "exempt: a benchmark's test screens",
    "bench_replay.py:measure_cost": "exempt: a benchmark's test screens",
    "publish_pointer_canary.py:snapshot": "exempt: a release tool's canary read",
    "publish_pointer_canary_fixture.py:native_marker": "exempt: a release fixture's marker",
    "press_popup.py:snapshot": "stamp: the popup's root rect read 1:1 (stamp_of, on the opener's screen)",
    "reflex.py:mask": "exempt: the fast layer's colour mask, measured, never shown",
    "reflex.py:sample": "exempt: the fast layer's colour sample, measured, never shown",
    "quick.py:grab": "exempt: the quick step's reading, told as letters, colours and positions, never shown",
    "replay.py:small_frames": "exempt: small grey frames for dynamics to measure, never shown",
    "scroll_evidence.py:movement": "exempt: rows compared to measure a scroll, never shown",
    "scroll_evidence.py:shift": "exempt: an edge mask to measure a scroll, never shown",
    "motion.py:changed_cells": "exempt: a difference measured per cell, never shown",
    "server.py:capture": "stamp: the root capture, stamped where it is taken (display, root, time: capture_stamp)",
    "server.py:changed_since_view": "exempt: a view's kept pixels compared with the screen now, never shown",
    "server.py:surface": "exempt: a flat-colour mask to measure an aim point, never shown",
    "server.py:target_check": "stamp: the looks' crops keep the view's or their capture's stamp (shown by look_again)",
    "server.py:view_picture": "stamp: a view's kept 1:1 region, with the view's stamp at that size",
    "server.py:already_held": "exempt: two views' pixels compared, never shown",
    "server.py:frame_image": "stamp: a journal frame, with the stamp it was kept with",
    "watch.py:spot": "exempt: the recording's pixels at a point compared then/now for a look's check, never shown",
    "held_pointer.py:observe": "exempt: the popup's pixels handed to the hold's own process; stamped where returned (dispatch)",
    "held_pointer.py:dispatch": "stamp: the popup's root rect, through press_popup.labelled (scaled, placed)",
    "livelink.py:frame": "stamp: the preview frame's own stamp sent as X-Screen-Geometry (watch.Roll.preview_label)",
    "press_popup.py:words": "exempt: OCR input, never returned",
    "press_popup.py:labelled": "stamp: the popup's stamp scaled and placed beside its row numbers",
    "publish_pointer_canary.py:verify_display": "exempt: a release tool's OCR canary",
    "replay.py:frame_at": "stamp: decoder; its caller (seal) stamps the frame at the time it shows",
    "replay.py:frame_no": "stamp: decoder; its caller (seal) stamps the frame at the time it shows",
    "replay.py:seal": "stamp: the clip (roll stamp at its first frame), each event frame and crop",
    "server.py:notice_on_image": "stamp: a banner drawn over an already stamped part; no pixel moves (its _meta kept)",
    "server.py:handback_sheet": "stamp: hands.sheet tiles",
    "server.py:keep_during": "stamp: the capture's stamp scaled to the kept size, stored with the bytes",
    "server.py:landed_view": "stamp: the view's stamp (a ring drawn on the same pixels)",
    "server.py:store": "stamp: every journal frame keeps its stamp",
    "server.py:replay_told": "stamp: the crop's stamp from seal",
    "server.py:png": "stamp: the encoder: puts picture_meta in the part's _meta",
    "server.py:image_view": "stamp: view_stamp of the region at the size returned",
    "server.py:inspection_detail": "stamp: detail_sheet tiles",
    "server.py:focused_change_band": "stamp: one tile per band, scaled with the composite",
    "server.py:watch_sheet": "stamp: watch.sheet tiles (actual frame times)",
    "server.py:t_vision_check": "stamp: the view's stamp (canary drawn on a same-size copy)",
    "server.py:describe_pressed_popup": "stamp: the popup's root rect, through press_popup.labelled",
    "server.py:t_clipboard": "exempt: a clipboard image is no picture of the screen",
    "server.py:_tesseract": "exempt: OCR input, never returned",
    "server.py:t_live": "stamp: the gateway's X-Screen-Geometry of that frame (live_geometry)",
    "server.py:t_history": "stamp: history_views tiles from the journal frames' stamps",
    "server.py:history_views": "stamp: tiles from the journal frames' stamps (strip, outline, zoom pair, as seen)",
    "server.py:compare_steps": "stamp: one tile per recorded frame",
    "server.py:clip_crops": "stamp: the crop's stamp from seal",
    "server.py:archive_after": "stamp: the capture's stamp archived beside the PNG",
    "server.py:look_again": "stamp: motion.strip tiles of the looks (each crop at its capture's time)",
    "server.py:t_window_capture": "stamp: visible_stamp (only the part of the window on the root)",
    "target_evidence.py:read": "exempt: OCR input, never returned",
    "target_evidence.py:read_label": "exempt: OCR input, never returned",
    "vision_gate.py:check": "exempt: a vision test card (canary digits on a copy): readings are answered, never points",
    "visual_context.py:attach": "stamp: the emitted picture is the view's, recorded with its mapping (root_rect)",
    "visual_context.py:history": "stamp: re-emits an archived picture with its record's mapping",
    "watch.py:start": "stamp: preview frames stamped by Roll.preview_label",
    "watch.py:frames": "stamp: each frame stamped at the time it shows (r3)",
    "watch.py:sheet": "stamp: tiles placed where each frame is (r3)",
    "watch.py:captioned": "stamp: tiles padded to the captioned size (r3)",
    "hands.py:sheet": "stamp: tiles from each part's stamp",
    "hands.py:around": "stamp: the part's stamp cropped from the root capture",
    "detail_sheet.py:sheet": "stamp: tiles placed where each crop is",
    "motion.py:strip": "stamp: tiles from each look's stamp",
}
