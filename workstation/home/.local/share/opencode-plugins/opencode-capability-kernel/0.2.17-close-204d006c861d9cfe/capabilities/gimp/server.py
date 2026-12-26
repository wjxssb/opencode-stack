#!/usr/bin/env python3
"""GIMP capability: typed image editing in GIMP 3.2 for OpenCode, always in a GUI session on the agent screen that the
person sees in OpenCode's side panel and can take over (2026-11-30, the user: no agent work out of sight; headless GIMP is
no longer offered, and while the agent screen is down GIMP does not start). No code execution; it writes only inside its roots and reads inputs from there or from
the folders other tools leave their output in.

env: OPENCODE_CAP_STATE (state dir), OPENCODE_CAP_ROOTS (JSON list of writable roots), OPENCODE_CAP_READ_ROOTS (JSON list of
folders inputs may also be read from), OPENCODE_CAP_VERSION
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))
from capkit import imageqa  # noqa: E402
from capkit.docengine import Adapter, AppDied, DocEngine  # noqa: E402
from capkit.effects import Outputs, guarded_output, once  # noqa: E402
from capkit.gui import HOST_DISPLAY, HOST_XAUTH, ControlRefused, resolve_geometry  # noqa: E402
from capkit.mcp_stdio import CONTEXT, Result, Server, ToolError, result_text, validate  # noqa: E402
from capkit.paths import Roots  # noqa: E402
from capkit.say import listed  # noqa: E402
from capkit.store import Idempotency, atomic_write_json, read_json, sha256_file  # noqa: E402
import brushwork  # noqa: E402
import faces  # noqa: E402
import things  # noqa: E402
import gimp_host  # noqa: E402
from gimp_host import GimpWorker, WorkerDown, WorkerError  # noqa: E402

VERSION = os.environ.get("OPENCODE_CAP_VERSION", "dev")
STATE = Path(os.environ.get("OPENCODE_CAP_STATE", os.path.expanduser("~/.local/state/opencode-capabilities/gimp")))
PATHS = Roots.from_env()  # writes stay in the work folders; inputs may also come from the other tools' output folders
STATE.mkdir(parents=True, exist_ok=True)
WORKER_ROOTS = PATHS.write + [str(STATE.resolve())]


ROLLOVER_NOTES: dict[str, str] = {}
CALLER = threading.local()      # the OpenCode session of the tool call this thread serves (its GIMP window is that session's card)
SESSION_ID = re.compile(r"ses_[0-9A-Za-z]{8,64}")
AGENT_SCREEN_WAIT = float(os.environ.get("OPENCODE_GIMP_AGENT_SCREEN_WAIT", "20"))
# Only the kernel's own tests set this (in the server's environment, which no agent writes): GIMP headless as before 0.1.18,
# so that they run real GIMP without a screen.
TEST_HEADLESS = os.environ.get("OPENCODE_GIMP_TEST_HEADLESS") == "1"
# What a session gets that nobody asked for another size: about the shape of the side panel it is seen in, where a picture is a third larger than
# in a wide window.
GUI_DEFAULT = resolve_geometry(None, 1440, 1080, 2.0)


def agent_screen_up() -> bool:
    return os.path.exists(f"/tmp/.X11-unix/X{HOST_DISPLAY.lstrip(':')}") and os.path.exists(HOST_XAUTH)


def require_agent_screen() -> None:
    """GIMP starts only where the person sees it: the agent screen, waited for a little (its service restarts in seconds)."""
    deadline = time.monotonic() + max(0.0, AGENT_SCREEN_WAIT)
    while not agent_screen_up():
        if time.monotonic() >= deadline:
            raise ToolError("AGENT_SCREEN_DOWN", f"The agent screen ({HOST_DISPLAY}) is not running, so GIMP would work where the user "
                            "cannot see it; nothing was started. It comes back with the agent-screens service (systemctl --user restart "
                            "opencode-agent-screens): tell the user, or try again in a minute.")
        time.sleep(1)


def gui_mode(mode: str | None) -> str:
    """Every session is a GUI session: 'headless' is refused when asked for, and one remembered from before is shown now."""
    if TEST_HEADLESS:
        return mode or "headless"
    if mode == "headless":
        raise ToolError("IN_SIGHT", "GIMP works in its window on the agent screen, in the user's side panel, where they see each edit and "
                        "can take over; headless GIMP is not offered. Use mode 'gui' (the default) or leave mode out.")
    return "gui"


class Sessions:
    def __init__(self):
        self.workers: dict[str, GimpWorker] = {}

    def spec(self, name: str) -> dict:
        return read_json(STATE / "sessions" / f"{name}.json", {}) or {}

    def get(self, name: str, *, mode: str | None = None, geometry=None, start=True) -> GimpWorker:
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise ToolError("SESSION_INVALID", "session names are letters, digits, - or _")
        spec = self.spec(name)
        mode = gui_mode(mode or (spec.get("mode") if TEST_HEADLESS else None))
        default = GUI_DEFAULT if mode == "gui" else (1920, 1080, 1.0)
        geometry = geometry or (tuple(spec["asked"]) if spec.get("mode") == mode and spec.get("asked") else default)
        w = self.workers.get(name)
        if w is None or w.gui != (mode == "gui") or (w.gui and tuple(w.geometry) != tuple(geometry)):
            w = GimpWorker(STATE / "sessions" / name, name, WORKER_ROOTS, read_roots=PATHS.read, gui=(mode == "gui"), geometry=geometry)
            self.workers[name] = w
        atomic_write_json(STATE / "sessions" / f"{name}.json", {"mode": mode, **({"asked": list(geometry)} if tuple(geometry) != default else {}), "ts": time.time()})
        if start and not w.alive():
            self.launch(w)
        elif start and not getattr(w, "code_checked", False):
            self._roll_over(name, w)
        w.code_checked = True
        return w

    def launch(self, w: GimpWorker) -> None:
        """Every start of a GIMP (a session's first, a version roll-over, a recovery after a crash or a server restart): on the
        agent screen only, and carrying the calling session, so that its window is a card of that session's panel."""
        if w.gui:
            require_agent_screen()
        session = getattr(CALLER, "session", None)
        w.caller_session = session if isinstance(session, str) and SESSION_ID.fullmatch(session) else None
        w.start()

    def _roll_over(self, name: str, w: GimpWorker) -> None:
        """A running GIMP started by another capability version runs that version's worker code: restart it so the
        fixes of this version apply. Documents reopen at their committed revisions (every edit is a revision). A GUI
        session a person controls is left alone."""
        try:
            ping = w.call("ping", {}, timeout=15)
        except WorkerDown:
            return
        if ping.get("worker_sha256") == gimp_host.WORKER_SHA256:
            return
        if w.gui and (w.session.control() or {}).get("mode") != "agent":
            ROLLOVER_NOTES[name] = "the GIMP window runs an older worker; it restarts when the person hands control back"
            return
        w.stop()
        self.launch(w)
        ROLLOVER_NOTES[name] = f"GIMP session {name!r} restarted to run this capability version's code; documents reopen at their committed revisions"

    def close_all(self):
        # Headless workers belong to this server; GUI sessions belong to the person watching and stay (12 h limit).
        for w in self.workers.values():
            if not w.gui:
                try:
                    w.stop()
                except Exception:  # noqa: BLE001
                    pass


SESS = Sessions()


class GimpAdapter(Adapter):
    ext = "xcf"
    app = "GIMP"

    def worker(self, doc):
        return SESS.get(ENGINE.meta(doc)["session"])

    def _call(self, doc, op, args):
        w = SESS.get(ENGINE.meta(doc)["session"], start=False)
        try:
            return w.call(op, args)
        except WorkerDown as e:
            raise AppDied(str(e)) from e

    def save_revision(self, doc, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        w = SESS.workers.get((read_json(ENGINE.ddir(doc) / "doc.json") or {}).get("session") or PENDING.get(doc))
        try:
            w.call("save_xcf", {"doc": doc, "path": str(path)})
        except WorkerDown as e:
            raise AppDied(str(e)) from e

    def load_revision(self, doc, path):
        w = SESS.get(ENGINE.meta(doc)["session"])
        w.call("doc_close", {"doc": doc})
        w.call("doc_open", {"doc": doc, "path": str(path)})

    def fingerprint(self, doc):
        sess = (read_json(ENGINE.ddir(doc) / "doc.json") or {}).get("session") or PENDING.get(doc)
        w = SESS.workers.get(sess)
        if not w or not w.alive():
            return None
        try:
            return w.call("fingerprint", {"doc": doc}, timeout=60)["fingerprint"]
        except (WorkerDown, WorkerError):
            return None

    def is_open(self, doc):
        sess = ENGINE.meta(doc)["session"]
        w = SESS.workers.get(sess) or SESS.get(sess, start=False)  # re-attaches to a GIMP that outlived a server swap
        if not w.alive():
            return False
        try:
            return doc in w.call("ping", {}, timeout=15)["docs"]
        except WorkerDown:
            return False

    def recover(self, doc):
        w = SESS.get(ENGINE.meta(doc)["session"], start=False)
        try:
            w.stop()
        except Exception:  # noqa: BLE001
            pass
        SESS.launch(w)

    def control_mode(self, doc):
        w = SESS.workers.get(ENGINE.meta(doc)["session"])
        if w and w.gui:
            return w.session.control()
        return {"mode": "agent"}


PENDING: dict[str, str] = {}  # doc -> session while a document is being registered
ADAPTER = GimpAdapter()
ENGINE = DocEngine(STATE, ADAPTER, version=VERSION, capability="gimp")
EFFECTS = Idempotency(STATE / "effects")
OUTPUTS = Outputs(STATE)
srv = Server("gimp", VERSION, instructions=(
    "GIMP 3.2 image editing. GIMP works in its window on the agent screen, which the user sees in OpenCode's side panel "
    "and can take over; it comes up with the first document. Edit with typed tools, look at the preview each write returns, fix what "
    "is wrong, checkpoint good states, and finish with image_validate before claiming the image is done. "
    "To paint or draw by hand, use image_paint (real brushes with pressure: strokes, washes, textures), not shapes and lines. "
    "When there is a picture to be like, give it to image_create as reference: every preview then shows it beside your "
    "work with a likeness score, image_study numbers its areas and lines, and image_paint paints by those names. Tell the user what you are doing in their language."))
_register = srv.tool


def _tool(name, description, schema, **kw):
    """srv.tool, and each call records its OpenCode session for the thread that serves it (CALLER): a GIMP window it
    starts belongs to that session's side panel."""
    register = _register(name, description, schema, **kw)

    def wrap(fn):
        def called(args, ctx):
            CALLER.session = getattr(ctx, "session_id", None)        # a property of capkit's CallContext
            try:
                return fn(args, ctx)
            finally:
                CALLER.session = None
        called.__name__, called.__doc__ = fn.__name__, fn.__doc__
        register(called)
        return fn
    return wrap


srv.tool = _tool

DOC = {"type": "string", "minLength": 1, "maxLength": 64, "description": "document id you chose at create/open"}
LAYER = {"type": ["string", "integer"], "description": "layer name (unique) or id"}
COLOR = {"type": "string", "maxLength": 40, "description": "#rrggbb, #rrggbbaa or CSS colour name"}
PREVIEW = {"type": "integer", "minimum": 0, "maximum": 2048, "description": "long side of the returned preview, 0 = none (default 1024)"}
SEEN = {**PREVIEW, "minimum": 512, "description": "long side of the whole picture in the answer (default 1024)"}      # nobody paints without looking


def obj(props, required=()):
    return {"type": "object", "additionalProperties": False, "properties": {**props, "context": CONTEXT}, "required": list(required)}


SHOWN: dict[str, dict] = {}      # of each document: which unclear places were already put before the model, and how often


def next_place(doc, places) -> list | None:
    """The unclear place shown least often so far, the worst of them first: the furthest place alone was the same one every time (2026-12-25)."""
    seen = SHOWN.setdefault(doc, {})
    if not places:
        return None
    area = min(places, key=lambda p: seen.get(tuple(p["area"]), 0))["area"]
    seen[tuple(area)] = seen.get(tuple(area), 0) + 1
    return area


def closeups(doc) -> list:
    """The areas painted from close up so far, once for each time."""
    return (read_json(ENGINE.ddir(doc) / "closeups.json") or {}).get("areas", [])


def worked_on(doc, area) -> None:
    if area and (area[2] - area[0]) * (area[3] - area[1]) < 160_000:             # a part, not the sheet
        atomic_write_json(ENGINE.ddir(doc) / "closeups.json", {"areas": [*closeups(doc), list(area)][-400:]})


def still_unclear(doc, places) -> list:
    """Those not yet gone over twice from close up: more than that a brush of this kind does not give, and a sheet of washes would never be done."""
    def over(a, b):
        w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
        return w > 0 and h > 0 and w * h > 0.5 * (a[2] - a[0]) * (a[3] - a[1])
    done = closeups(doc)
    return [p for p in places if sum(over(p["area"], d) for d in done) < 2]


FINE = 75                        # from this likeness on the large forms stand, and what is missing is drawing


def to_clear(shot, layer=None) -> list[str]:
    """What the model is told of the places whose drawing is lost, and what to do there."""
    places = shot.get("unclear") or []
    if not places or shot["likeness"] < FINE:
        return []
    where = json.dumps({"area": places[0]["area"], "step": "details", **({"layer": layer} if layer else {})})
    return [f"NOT CLEAR YET, {len(places)} place{'s' if len(places) > 1 else ''} beside the reference (how much of its fine drawing is there): "
            + "; ".join(f"{p['area']} {p['clear']:.0%}" for p in places),
            f"At the size of the whole you cannot see this. Look at each from close up (image_compare with its area), and what is a face, an eye, a hand or a tree top first; then paint it there: image_paint_from {where}, "
            "then step lines with the same area (a part is painted with finer brushes than the whole). The picture is not finished before these are done."]


def preview(doc, args, rev, part=None, marks=None, places=1):
    """What the document looks like now: at the size the model asked for, and (`seen`) as large as the person may want to look at it. With `part`
    (a box, or "worst": where it is furthest from its reference) that part follows, large: a stroke is judged where it can be seen. marks: the ops
    painted by hand, shown on the reference where they came to lie. places: how many unclear parts follow."""
    side = args.get("preview", 1024)
    out = ENGINE.ddir(doc) / "previews" / f"rev{rev:06d}-{side}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    w = SESS.workers[ENGINE.meta(doc)["session"]]
    whole = out.with_name(f"rev{rev:06d}.png")
    r = w.call("snapshot", {"doc": doc, "path": str(whole), "max_side": max(PANEL_SIDE, int(side))})
    with brushwork.Image.open(whole) as picture:
        k = int(side) / max(picture.size)
        if k == 0:
            out = None
        elif k < 1:
            size = tuple(max(1, round(n * k)) for n in picture.size)
            picture.resize(size, brushwork.Image.Resampling.LANCZOS).save(out)
            r.update(width=size[0], height=size[1], scale=r["scale"] * k)
        else:
            shutil.copyfile(whole, out)
        r["seen"] = str(whole)
        if "A" not in picture.getbands() or picture.getextrema()[-1][0] == 255:  # a painting is ten times smaller this way
            r["seen"] = str(whole.with_suffix(".jpg"))
            picture.convert("RGB").save(r["seen"], quality=94, subsampling=0)
    if r["seen"] != str(whole):
        whole.unlink()
    if out is None:
        return [], None, r
    ref = reference_of(doc)
    if ref is None and part in (None, "worst"):
        return [("image/png", out.read_bytes())], str(out), r
    big = brushwork.Image.open(r["seen"]).convert("RGB")
    now = big.resize(brushwork.Image.open(out).size, brushwork.Image.Resampling.LANCZOS)
    panels, large = [(f"your picture, rev {rev}", now)], [("yours, larger", big)]
    if ref is not None:
        then = ref.resize(now.size, brushwork.Image.Resampling.LANCZOS)
        x, y = array(then), array(now)
        drawn = is_drawn(wcall(doc, "inspect", {}))
        r["likeness"] = round(brushwork.likeness(x, y, drawn), 1)
        r["differences"] = brushwork.differences(x, y, drawn=drawn)
        panels.insert(0, ("reference", then))
        large.insert(0, ("reference, larger", ref))
        near = big.resize(ref.size, brushwork.Image.Resampling.LANCZOS) if big.size != ref.size else big
        r["unclear"] = still_unclear(doc, brushwork.unclear(array(ref), array(near), drawn=drawn)) if drawn is not True else []
        if part == "worst":
            worst, fine = r["differences"][:1], r["likeness"] >= FINE and r["unclear"]
            area = next_place(doc, r["unclear"]) if fine and not (worst and worst[0]["difference"] > 0.1) else worst[0]["area"] if worst else None
            r["why"] = "unclear" if fine and area else "worst"
            part = brushwork.pixels(area, big.size) if area else None
    shown = [brushwork.side_by_side(panels)]
    if part:
        r["part"], r["own"] = brushwork.in_units(part, big.size), brushwork.units((part[2] - part[0], part[3] - part[1]))
        if marks and ref is not None:
            k = max(ref.size) / 1000
            box = brushwork.pixels(r["part"], ref.size)
            large.insert(1, ("your strokes on it (red x: left out)", brushwork.pointed_out(ref, [(op, [[x * k, y * k] for x, y in way], off) for op, way, off in marks], box)))
        beside = lambda area: brushwork.side_by_side([(title, brushwork.enlarged(p, brushwork.pixels(area, p.size), len(large))) for title, p in large])
        shown.append(beside(r["part"]))
        r["also"] = [area for area in (next_place(doc, r.get("unclear")) for _ in range(places - 1)) if area and area != r["part"]]
        shown += map(beside, r["also"])
    imgs = []
    for n, p in enumerate(shown):
        file = out.with_name(f"{out.stem}-{'whole' if n == 0 else 'part' if n == 1 else f'part{n}'}.png")
        p.save(file)
        imgs.append(("image/png", file.read_bytes()))
    return imgs, str(out), r


PANEL_SIDE = 2400  # the person looks closer than the model does


def titled(doc) -> str:
    return (ENGINE.meta(doc) or {}).get("title") or doc


def did(doc, came) -> dict:
    """What the call came to, in the line the person reads of it."""
    return {"ai.opencode/did": f"{titled(doc)} → {came}"}


def in_the_panel(doc, path, same=False):
    """The person sees this file in OpenCode's side panel as the newest version of the document, beside its reference (`same`: the newest version,
    written there)."""
    reference = ENGINE.ddir(doc) / "reference.png"
    return {"ai.opencode/panel": {"path": str(path), "of": str(ENGINE.ddir(doc)), "title": titled(doc),
                                  **({"beside": str(reference)} if reference.exists() else {}), **({"same": True} if same else {})}}


def array(picture):
    return brushwork.np.asarray(picture.convert("RGB"), brushwork.np.float32) / 255


def reference_of(doc):
    """The picture this document is to look like, at the canvas's size; None when it has none."""
    p = ENGINE.ddir(doc) / "reference.png"
    return brushwork.Image.open(p).convert("RGB") if p.exists() else None


# Asked for one picture in the manner of another, a model gave only the first; every stroke in the other's colours was then left out, and it
# threw the reference away (2026-12-26).
def otherwise(doc, path) -> str:
    return ("\nIS IT TO BE IN THE STYLE OF ANOTHER PICTURE? Then call this before anything else: image_compare "
            + json.dumps({"doc": doc, "reference": str(path), "style": "<that other picture's file>"}, ensure_ascii=False) + ". Now only the reference's own colours count as right, and strokes in others are taken back")


def set_reference(doc, path, size, style=None) -> str:
    """Keep a copy of the picture with the document (its own file may go) and say what a painter wants to know of it. With style, another picture
    whose manner it is to be painted in, what is painted after and checked against is a colour study: this picture in that one's light and colours."""
    same = lambda p, im: p.exists() and brushwork.np.array_equal(brushwork.np.asarray(brushwork.Image.open(p).convert("RGB")), brushwork.np.asarray(im.convert("RGB")))
    kept, content = ENGINE.ddir(doc) / "reference.png", ENGINE.ddir(doc) / "reference-content.png"
    with brushwork.Image.open(path) as picture:
        fit, note = brushwork.fitted(picture, *size)
        note = f". NOTE: {note}" if note else ""
        if style:
            with brushwork.Image.open(style) as manner:
                study = brushwork.restyled(fit.convert("RGB"), manner)
            facts = (f"reference: a colour study, what is on {path} in the light and colours of {style}; main colours {', '.join(brushwork.palette_of(study))}. "
                     "Paint after the study and take every colour from it: your work is held against it. " + brushwork.MANNER)
            fit.save(content)
            fit = study
        else:
            facts = f"reference {path} ({picture.width}x{picture.height}); paper {brushwork.paper_of(picture)}, main colours {', '.join(brushwork.palette_of(picture))}"
            if same(content, fit):
                return "the reference stays the colour study made of this picture" + note
            content.unlink(missing_ok=True)
    # Named again to compare with, it is the same picture: its under-drawing stays, and so does what is painted of it (2026-12-23).
    if same(kept, fit):
        return facts + note
    fit.save(kept)
    (ENGINE.ddir(doc) / "study.json").unlink(missing_ok=True)       # an under-drawing of another picture
    return facts + note + "\nimage_study numbers its areas and lines, so that image_paint can put strokes exactly where they are" + ("" if style else otherwise(doc, path))


LIKENESS: dict[str, float] = {}      # of each document at its last revision


def wide(units) -> str:
    return "{} x {} units".format(*units)


def write_result(doc, args, out, summary, part=None, marks=None):
    """`summary` is for the model; its first line is also what the person reads of the call."""
    imgs, ppath, panel = [], None, {}
    came = summary.splitlines()[0]
    try:
        imgs, ppath, shot = preview(doc, args, out["rev"], part, marks)
        panel = in_the_panel(doc, shot["seen"])
        if "likeness" in shot:
            out["likeness"] = shot["likeness"]
            before, LIKENESS[doc] = LIKENESS.get(doc), shot["likeness"]
            summary += f"; likeness to the reference {shot['likeness']} of 100" + (f" ({before} before)" if before is not None else "")
            came += f", likeness {shot['likeness']:.0f} of 100"
            if before is not None and args.get("ops"):
                if said := judged(doc, args, shot["likeness"] - before, shot.get("part")):
                    summary += said
                    out["advice"] = said.lstrip(". ")           # a program that calls this reads the fields, not the words
        if "part" in shot:
            summary += (f"\nThe second picture is the part {shot['part']}, larger (given as area it is itself {wide(shot['own'])})" + ({"unclear": ": there the reference's fine drawing is lost", "worst": ": where it is furthest from the reference"}.get(shot.get("why"), "") if part == "worst" else "")
                        + ". Look there before you go on: is it what you meant?")
        summary += "".join(f"\n- {d['where']} {d['area']}: {d['say']}" for d in (shot.get("differences") or [])[:3] if part)
        if part and (said := to_clear(shot, args.get("layer"))):
            summary += "\n" + "\n".join(said)
            out["unclear"] = shot["unclear"]
    except (WorkerDown, WorkerError) as e:
        out.setdefault("notes", []).append(f"preview failed: {e}")
    text = f"{summary}\nrev {out['rev']} committed (op {out['op_id']}); revision file {out['revision_file']}" + (f"; the sheet is {wide(out['sheet'])}" if "sheet" in out else "")
    if ppath:
        text += f"\npreview {ppath}"
    sess = (ENGINE.meta(doc) or {}).get("session")
    if sess in ROLLOVER_NOTES:
        out.setdefault("notes", []).append(ROLLOVER_NOTES.pop(sess))
    for n in out.get("notes") or []:
        text += f"\nNOTE: {n}"
    if out.get("idempotent_replay"):
        text += "\n(retry of a call that already completed: recorded result returned, nothing applied twice)"
    return Result(text, {**out, "preview": ppath}, imgs, meta={"why": {"intent": summary[:200], "source": "gimp-capability"}, **did(doc, came), **panel})


def call_by_name(doc, layer, area) -> str:
    """The image_paint call that paints a part of the reference from its under-drawing."""
    return "image_paint " + json.dumps({"doc": doc, "layer": layer, **({"area": area} if area else {}), "ops": [{"do": "wash", "names": "S"}, {"do": "stroke", "names": "L"}]}, ensure_ascii=False)


def judged(doc, args, gained, part) -> str:
    """What a painting call did for the likeness, when it did little or harm (2026-12-23: ten areas painted by name in one pale colour wiped a mountain
    out, and the answer was a number)."""
    ops = args["ops"]
    own = sorted({k for o in ops if "names" in o for k in ("color", "opacity", "edge") if k in o})
    if gained >= 1 or gained > -1 and not own and all("names" in o for o in ops):       # a small thing by its names (a boat) adds little and is right
        return ""
    said = ". That took it further from the reference: image_undo takes it back" if gained <= -1 else ". That brought it no closer"
    if own:
        return said + f". Painted by name with your own {listed(own)}: without them each name has the reference's"
    if any("names" in o for o in ops) or not part:
        return said
    seen, drawing = wcall(doc, "inspect", {}), drawing_of(doc)
    if drawing and not brushwork.lying_in(drawing, brushwork.pixels(part, (seen["width"], seen["height"])), names_painted(seen)):
        return said
    return said + (". " if drawing else ". image_study finds the reference's own areas and lines; then ") + f"{call_by_name(doc, args['layer'], part)} paints this place as the reference has it"


def ensure_open(doc) -> GimpWorker:
    """The worker for this document's session, re-attached after a server restart or a capability version swap (the
    GIMP process outlives this server), and the document reopened at its committed revision if the worker does not
    hold it (a crashed GIMP was restarted). Reads and writes never depend on the agent noticing (2026-11-08)."""
    m = ENGINE.meta(doc)
    w = SESS.get(m["session"])
    try:
        held = w.call("ping", {}, timeout=15)["docs"]
    except WorkerDown as e:
        raise AppDied(str(e)) from e
    if doc not in held:
        with ENGINE.lock(doc):
            m = ENGINE.meta(doc)
            rev = ENGINE.rev_path(doc, m["rev"])
            if rev.exists() and sha256_file(rev) == m["rev_sha256"].get(str(m["rev"])):
                w.call("doc_open", {"doc": doc, "path": str(rev)})
                m["fingerprint"] = ADAPTER.fingerprint(doc)
                atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
    return w


def wcall(doc, op, args):
    a = {k: v for k, v in args.items() if k not in ("context", "preview")}
    a["doc"] = doc
    w = SESS.workers.get(ENGINE.meta(doc)["session"])
    if w is None or not w.alive():
        w = ensure_open(doc)
    try:
        try:
            return w.call(op, a)
        except WorkerError as e:  # a GIMP started anew for another document runs, and does not hold this one yet (2026-12-24)
            if e.code != "DOC_NOT_OPEN":
                raise
            return ensure_open(doc).call(op, a)
    except WorkerDown as e:
        raise AppDied(str(e)) from e
    except WorkerError as e:
        raise ToolError(e.code, e.message)


def mutating(op_name, worker_op, summary):
    def handler(args, ctx):
        doc = args["doc"]

        def apply():
            return wcall(doc, worker_op, args)
        out = ENGINE.mutate(doc, op_name, dict(args), ctx, apply)
        return write_result(doc, args, out, summary(args, out))
    return handler


# --- session ---------------------------------------------------------------------------------------------------------
@srv.tool("image_session", "Inspect, switch or stop a GIMP session. Nothing has to be started: image_create and image_open bring "
          "GIMP's window up in the user's side panel, in the shape of the panel (mode 'headless' is refused). A person can take over with "
          "the bar's '我来操作' and hand back with '交还 Agent'. size and scale are for another shape the user asked for: op 'switch' "
          "moves open documents to it at their current revision. "
          "op 'control' with control_mode agent|human|paused sets who holds the GUI (normally the person uses the bar).",
          obj({"op": {"type": "string", "enum": ["start", "status", "switch", "stop", "control", "screenshot"]},
               "session": {"type": "string", "maxLength": 40, "default": "default"},
               "mode": {"type": "string", "enum": ["headless", "gui"]},
               "size": {"type": "string", "enum": ["720p", "1080p", "1440p", "2160p"]},
               "scale": {"type": "number", "minimum": 1, "maximum": 2},
               "control_mode": {"type": "string", "enum": ["agent", "human", "paused"]},
               "max_side": {"type": "integer", "minimum": 320, "maximum": 3840}}, ["op"]))
def image_session(args, ctx):
    name = args.get("session", "default")
    op = args["op"]
    if op == "status":
        spec = SESS.spec(name)
        w = SESS.workers.get(name)
        alive = bool(w and w.alive())
        st = {"session": name, "spec": spec, "alive": alive, "docs": [d for d in ENGINE.list_docs() if d["session"] == name]}
        if w and w.gui:
            st.update({"control": w.session.control(), "gui": w.session.info})
        st["breaker"] = ENGINE.breaker.state()
        return st
    if op == "stop":
        w = SESS.workers.pop(name, None) or SESS.get(name, start=False)
        w.stop()
        return {"session": name, "stopped": True, "note": "documents keep their committed revisions; reopen with image_open."}
    if op == "control":
        w = SESS.workers.get(name)
        if not (w and w.gui):
            raise ToolError("NOT_GUI", "control applies to a GUI session")
        return {"session": name, "control": w.session.set_control(args.get("control_mode", "agent"), "agent-tool")}
    if op == "screenshot":
        w = SESS.workers.get(name)
        if not (w and w.gui and w.alive()):
            raise ToolError("NOT_GUI", "screenshot applies to a running GUI session")
        png, meta = w.session.screenshot(int(args.get("max_side", 1600)))
        p = STATE / "sessions" / name / "screens" / f"{int(time.time() * 1000)}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(png)
        return Result(f"GUI screenshot {p} {meta['view']['width']}x{meta['view']['height']} of {meta['source']}",
                      {"path": str(p), **meta, "control": w.session.control()}, [("image/png", png)])
    mode = gui_mode(args.get("mode") or (SESS.spec(name).get("mode") if TEST_HEADLESS else None))
    geometry = resolve_geometry(args.get("size") or "1080p", None, None, args.get("scale", 2.0 if mode == "gui" else 1.0)) if "size" in args or "scale" in args else None
    if op == "switch":
        docs = [d for d in ENGINE.list_docs() if d["session"] == name]
        old = SESS.workers.get(name)
        if old and old.gui and old.session.control().get("mode") != "agent":
            raise ToolError("HUMAN_IN_CONTROL", "a person holds the GUI; switching would close their window")
        for d in docs:  # keep anything a person changed before the window goes away
            ENGINE._absorb_human_edits(d["doc"], ENGINE.meta(d["doc"]), ctx)
        if old:
            old.stop()
        w = SESS.get(name, mode=mode, geometry=geometry)
        for d in docs:
            m = ENGINE.meta(d["doc"])
            w.call("doc_open", {"doc": d["doc"], "path": str(ENGINE.rev_path(d["doc"], m["rev"]))})
            m["fingerprint"] = ADAPTER.fingerprint(d["doc"])
            atomic_write_json(ENGINE.ddir(d["doc"]) / "doc.json", m)
        return {"session": name, "mode": mode, "geometry": list(w.geometry), "reopened": [d["doc"] for d in docs]}
    w = SESS.get(name, mode=mode, geometry=geometry)
    r = {"session": name, "mode": mode, "geometry": list(w.geometry), "ping": w.call("ping", {})}
    return Result(result_text("image_session", r), r, meta={"ai.opencode/did": "GIMP is open"})


# --- documents -------------------------------------------------------------------------------------------------------
def start_over(doc):
    """A canvas nothing was put on can be made anew under its id, in another shape or with a reference; any other document stays as it is.
    (2026-12-23: the canvas had not the reference's shape; refused under its id, the model closed GIMP and left an empty picture among the works.)"""
    m = ENGINE.meta(doc)
    if not (m["rev"] or m["head"] or m.get("native")):
        ensure_open(doc)
        if ADAPTER.fingerprint(doc) == m["fingerprint"]:
            wcall(doc, "doc_close", {})
            return ENGINE.forget(doc)
    raise ENGINE.taken(doc)


STYLE = {"type": "string", "description": "picture file in whose style it is to be painted, when the user says \"this one in the style of that one\" (reference: this one; style: that one): its light, "
                                          "colours and air are laid on the reference's forms before you begin, and that study is the reference then"}


@srv.tool("image_create", "Create a new image document (canvas) in a session. Is it to look like a picture the user gave or showed you (copy, imitate, repaint, in the manner of), or like one you found: "
          "give that file as reference, always. Is one picture to be painted in the style of another? reference: the one that says what is on it; style: the one whose manner it takes, "
          "in this same call: the tool lays that one's light and colours on it first, and you paint after that. Without it places are guessed by eye and nothing can be checked against it. With reference, leave width and "
          "height out unless the user named a size (its shape, 1600 px long: room for fine drawing), the background is its paper colour unless you give one, and every later "
          "preview shows it beside your work.",
          obj({"doc": DOC, "session": {"type": "string", "default": "default"}, "width": {"type": "integer", "minimum": 16, "maximum": 16384},
               "height": {"type": "integer", "minimum": 16, "maximum": 16384}, "background": COLOR,
               "reference": {"type": "string", "description": "picture file this one is to look like: what is on it, and where"},
               "style": STYLE,
               "title": {"type": "string", "maxLength": 60, "description": "what the person calls it, in their language: they follow the picture under this name in their side panel"},
               "preview": PREVIEW},
              ["doc"]))
def image_create(args, ctx):
    sess = args.get("session", "default")
    doc = args["doc"]
    if (ENGINE.ddir(doc) / "doc.json").exists():
        start_over(doc)
    ref = PATHS.readable(args["reference"]) if args.get("reference") else None
    style = PATHS.readable(args["style"]) if args.get("style") else None
    if style:
        if not ref:
            raise ToolError("ARG_MISSING", "style is the manner; reference says what is on the picture: give both files. To copy one picture as it is, give it as reference alone")
        picture_file(style).close()
    if ref:
        with picture_file(ref) as picture:
            k = 1600 / max(picture.size)
            args.setdefault("width", max(16, args["height"] * picture.width // picture.height if args.get("height") else round(picture.width * k)))
            args.setdefault("height", max(16, args["width"] * picture.height // picture.width))
            # Nearly its shape is meant to be its shape: on 1600x1520 for a square picture the clock on the gable was cut in half (2026-12-26).
            if 1 < max(off := args["height"] * picture.width / (args["width"] * picture.height), 1 / off) < 1.15:
                args["height"] = max(16, round(args["width"] * picture.height / picture.width))
            if not style:
                args.setdefault("background", brushwork.paper_of(picture))
        if style:                                                  # what shows between strokes is of the same colours as they are
            with brushwork.Image.open(style) as manner:
                args.setdefault("background", brushwork.palette_of(manner)[0])
    if not (args.get("width") and args.get("height")):
        raise ToolError("ARG_MISSING", "image_create needs width and height, or a reference to take them from")
    w = SESS.get(sess)
    try:
        r = w.call("doc_create", {"doc": doc, "width": args["width"], "height": args["height"], "background": args.get("background")})
    except WorkerError as e:
        raise ToolError(e.code, e.message)
    PENDING[doc] = sess
    try:
        m = ENGINE.register(doc, native=None, mode=SESS.spec(sess).get("mode"), session=sess, ctx=ctx, origin="create",
                            extra={"title": args["title"]} if args.get("title") else None)
    finally:
        PENDING.pop(doc, None)
    told = "\n" + set_reference(doc, ref, (args["width"], args["height"]), style) if ref else ""
    if ref and max(args["width"], args["height"]) < 1400:            # on 800 px the folds and bricks of a picture had no room (2026-12-26)
        told += "\nNOTE: this canvas is small for a painting: its fine drawing will have no room. Unless the user named this size, call image_create once more, now, without width and height"
    return write_result(doc, args, {"ok": True, "doc": doc, "rev": 0, "op_id": "create", "revision_file": str(ENGINE.rev_path(doc, 0)),
                                    "result": r}, f"new canvas {args['width']}x{args['height']}\nplaces on it are told in units, as long across as down, so things keep the proportions you write: "
                        f"it is {wide(brushwork.units((args['width'], args['height'])))}{told or UNGUIDED}")


UNGUIDED = ("\nIt has no reference. Is it to look like a picture the user gave or showed you? Then give it that file now, before you paint: image_compare with reference. Your strokes are then "
            "held against it, and image_study and image_paint_from take places and colours from it")




def picture_file(path):
    try:
        return brushwork.Image.open(path)
    except (OSError, ValueError) as e:
        raise ToolError("PATH_NOT_A_PICTURE", f"{path} cannot be read as a picture (PNG, JPEG, WebP, TIFF): {e}") from e


@srv.tool("image_open", "Open an existing image (XCF, PNG, JPEG, …) as a document: a file in the work folder, or one another tool "
          "produced (a screenshot, a generated image, a render), opened where it is.",
          obj({"doc": DOC, "path": {"type": "string"}, "session": {"type": "string", "default": "default"}, "preview": PREVIEW},
              ["doc", "path"]))
def image_open(args, ctx):
    path = PATHS.readable(args["path"])
    sess = args.get("session", "default")
    w = SESS.get(sess)
    doc = args["doc"]
    if (ENGINE.ddir(doc) / "doc.json").exists():
        m = ENGINE.meta(doc)
        if ADAPTER.is_open(doc):
            return {"doc": doc, "already_open": True, "rev": m["rev"]}
        w.call("doc_open", {"doc": doc, "path": str(ENGINE.rev_path(doc, m["rev"]))})
        m["fingerprint"] = ADAPTER.fingerprint(doc)
        atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
        return {"doc": doc, "reopened_at_rev": m["rev"], "note": "known document: reopened at its last committed revision"}
    try:
        r = w.call("doc_open", {"doc": doc, "path": path})
    except WorkerError as e:
        raise ToolError(e.code, e.message)
    PENDING[doc] = sess
    try:
        ENGINE.register(doc, native=path, mode=SESS.spec(sess).get("mode"), session=sess, ctx=ctx, origin="open",
                        extra={"source_sha256": sha256_file(path)})
    except ToolError:
        try:  # refused (e.g. the file is already another document): do not leave the image open in GIMP
            w.call("doc_close", {"doc": doc})
        except WorkerError:
            pass
        raise
    finally:
        PENDING.pop(doc, None)
    return write_result(doc, args, {"ok": True, "doc": doc, "rev": 0, "op_id": "open", "revision_file": str(ENGINE.rev_path(doc, 0)),
                                    "result": r}, f"opened {path} as {doc}")


@srv.tool("image_inspect", "Read the document: size, every layer (kind, position, size, opacity, mode, mask, filters, "
          "text content/font/size/colour, stored meta such as node boxes and arrow endpoints), selection and revision. "
          "ink=true adds each text layer's real glyph box [x,y,w,h] (its layer box can be larger) for exact centring.",
          obj({"doc": DOC, "ink": {"type": "boolean"}}, ["doc"]), read_only=True)
def image_inspect(args, ctx):
    m = ENGINE.meta(args["doc"])
    ensure_open(args["doc"])
    r = wcall(args["doc"], "inspect", args)
    for l in r["layers"]:
        (l.get("meta") or {}).pop("names", None)        # which names were painted is for image_paint
    r.update({"rev": m["rev"], "head": m["head"], "session": m["session"], "native": m.get("native")})
    return r


@srv.tool("image_layers_list", "List layers compactly: name, kind, layer box, visible, opacity, and for shapes the drawn shape's box "
          "(meta_box [x, y, w, h], what a highlight should surround) and for text layers the text. match filters by name or text "
          "(case-insensitive substring); kinds by meta kind (rect, diamond, arrow, text, ...).",
          obj({"doc": DOC, "match": {"type": "string", "maxLength": 200}, "kinds": {"type": "array", "items": {"type": "string"}}}, ["doc"]), read_only=True)
def image_layers_list(args, ctx):
    r = wcall(args["doc"], "inspect", {k: v for k, v in args.items() if k not in ("match", "kinds")})
    q = (args.get("match") or "").lower()
    kinds = set(args.get("kinds") or [])
    rows = []
    for l in r["layers"]:
        meta = l.get("meta") or {}
        text = (l.get("text") or {}).get("text") if isinstance(l.get("text"), dict) else None
        if q and q not in l["name"].lower() and q not in (text or "").lower():
            continue
        if kinds and meta.get("kind", l["kind"]) not in kinds:
            continue
        row = {k: l.get(k) for k in ("name", "kind", "parent", "x", "y", "width", "height", "visible", "opacity")}
        if meta:
            row["meta_kind"] = meta.get("kind")
            if meta.get("box"):
                row["meta_box"] = meta["box"]
        if text:
            row["text"] = text[:120]
            # the shape this text labels: the smallest drawn shape whose box contains the text's centre (geometry, not
            # naming: what a highlight or an arrow should target)
            cx, cy = l["x"] + l["width"] / 2, l["y"] + l["height"] / 2
            shapes = [(s_["meta"]["box"][2] * s_["meta"]["box"][3], s_) for s_ in r["layers"]
                      if (s_.get("meta") or {}).get("box") and (s_.get("meta") or {}).get("kind") not in ("text", "line", "arrow", None)
                      and s_["name"] != l["name"] and s_["meta"]["box"][0] <= cx <= s_["meta"]["box"][0] + s_["meta"]["box"][2]
                      and s_["meta"]["box"][1] <= cy <= s_["meta"]["box"][1] + s_["meta"]["box"][3]]
            if shapes:
                sh = min(shapes, key=lambda x: x[0])[1]
                row["label_of"] = {"name": sh["name"], "kind": sh["meta"]["kind"], "meta_box": sh["meta"]["box"]}
        rows.append(row)
    return {"count": len(rows), "of": len(r["layers"]), "layers": rows}


LAYER_ADD = obj({
    "doc": DOC, "kind": {"type": "string", "enum": ["rect", "ellipse", "diamond", "hexagon", "parallelogram", "line", "arrow",
                                                    "text", "image", "fill", "group"]},
    "name": {"type": "string", "maxLength": 80}, "parent": LAYER, "position": {"type": "integer", "minimum": 0},
    "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number", "minimum": 1}, "h": {"type": "number", "minimum": 1},
    "fill": COLOR, "stroke": COLOR, "stroke_width": {"type": "number", "minimum": 0, "maximum": 100},
    "radius": {"type": "number", "minimum": 0, "maximum": 1000},
    "points": {"type": "array", "minItems": 2, "maxItems": 64, "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}}},
    "color": COLOR, "width": {"type": "number", "minimum": 0.5, "maximum": 100}, "head": {"type": "string", "enum": ["none", "end", "start", "both"]},
    "head_size": {"type": "number", "minimum": 4, "maximum": 200}, "dash": {"type": "array", "maxItems": 8, "items": {"type": "number", "minimum": 0}},
    "from": {"type": "string", "maxLength": 80, "description": "node layer the arrow starts at (checked by image_validate)"},
    "to": {"type": "string", "maxLength": 80, "description": "node layer the arrow ends at"},
    "text": {"type": "string", "maxLength": 4000}, "font": {"type": "string", "maxLength": 120},
    "size": {"type": "number", "minimum": 4, "maximum": 1000}, "box_w": {"type": "integer", "minimum": 4},
    "box_h": {"type": "integer", "minimum": 4}, "justify": {"type": "string", "enum": ["left", "right", "center", "fill"]},
    "line_spacing": {"type": "number", "minimum": -100, "maximum": 200}, "path": {"type": "string"},
    "opacity": {"type": "number", "minimum": 0, "maximum": 100},
    "meta": {"type": "object", "description": "your labels kept in the XCF, e.g. {role:'node'|'zone'|'legend', zone:'…'}"},
    "preview": PREVIEW}, ["doc"])


def kind_of(args):
    """What a layer is when the call does not say but its parameters do (2026-12-25: x, y, w, h, fill, radius was refused for the missing word)."""
    if args.get("text"):
        return "text"
    if args.get("path"):
        return "image"
    if args.get("points"):
        return "arrow" if {"head", "head_size", "from", "to"} & set(args) and args.get("head") != "none" else "line"
    if args.get("w") and args.get("h") and {"fill", "stroke"} & set(args):
        return "rect"
    raise ToolError("ARG_MISSING", "image_layer_add needs kind: " + listed(LAYER_ADD["properties"]["kind"]["enum"]))


@srv.tool("image_layer_add", "Add a layer: shapes (rect with radius, ellipse, diamond for decisions, hexagon, "
          "parallelogram) with fill/stroke; line/arrow through points (give from/to node names so connections are "
          "checked); text (font e.g. 'Noto Sans CJK SC Bold', size px, colour, optional fixed box box_w/box_h and "
          "justify); image from a file; fill; group. Returns the new layer and a preview.", LAYER_ADD)
def image_layer_add(args, ctx):
    if "kind" not in args:
        args["kind"] = kind_of(args)
    if args.get("path"):
        args["path"] = PATHS.readable(args["path"])
    return mutating("layer_add", "layer_add", lambda a, o: f"added {a['kind']} layer {o['result']['layer']['name']}")(args, ctx)


@srv.tool("image_layer_transform", "Change a layer: move (x,y absolute or dx,dy), opacity, visible, blend mode, "
          "rename, reorder (position: 0 = top of the stack, larger = further down; new layers are added on top) / "
          "raise_to_top, scale (a factor: 1.4 is larger by two fifths; or {w,h} in pixels), rotate degrees, recolor (keep shape, new colour), meta. Keep backgrounds and zone "
          "underlays above the full-canvas background layer but below nodes, or they disappear.",
          obj({"doc": DOC, "layer": LAYER, "name": {"type": "string", "maxLength": 80}, "x": {"type": "number"}, "y": {"type": "number"},
               "dx": {"type": "number"}, "dy": {"type": "number"}, "opacity": {"type": "number", "minimum": 0, "maximum": 100},
               "visible": {"type": "boolean"}, "mode": {"type": "string", "maxLength": 40}, "position": {"type": "integer", "minimum": 0},
               "raise_to_top": {"type": "boolean"},
               "scale": {"type": ["number", "object"], "minimum": 0.01, "maximum": 50, "properties": {"w": {"type": "integer", "minimum": 1}, "h": {"type": "integer", "minimum": 1}}, "required": ["w", "h"]},
               "rotate": {"type": "number", "minimum": -360, "maximum": 360}, "recolor": COLOR, "meta": {"type": "object"}, "preview": PREVIEW},
              ["doc", "layer"]))
def image_layer_transform(args, ctx):
    return mutating("layer_transform", "layer_set", lambda a, o: f"changed layer {a['layer']}")(args, ctx)


@srv.tool("image_layer_delete", "Delete a layer.", obj({"doc": DOC, "layer": LAYER, "preview": PREVIEW}, ["doc", "layer"]), destructive=True)
def image_layer_delete(args, ctx):
    return mutating("layer_delete", "layer_delete", lambda a, o: f"deleted layer {a['layer']}")(args, ctx)


@srv.tool("image_text_edit", "Edit a text layer: text, font, size, colour, justify, fixed box (box_w, box_h), line_spacing, and its position (x, y).",
          obj({"doc": DOC, "layer": LAYER, "x": {"type": "number"}, "y": {"type": "number"}, "text": {"type": "string", "maxLength": 4000}, "font": {"type": "string", "maxLength": 120},
               "size": {"type": "number", "minimum": 4, "maximum": 1000}, "color": COLOR,
               "justify": {"type": "string", "enum": ["left", "right", "center", "fill"]}, "box_w": {"type": "integer", "minimum": 4},
               "box_h": {"type": "integer", "minimum": 4}, "line_spacing": {"type": "number", "minimum": -100, "maximum": 200}, "preview": PREVIEW},
              ["doc", "layer"]))
def image_text_edit(args, ctx):
    return mutating("text_edit", "text_edit", lambda a, o: f"edited text {a['layer']}")(args, ctx)


@srv.tool("image_mask_apply", "Layer mask: kind white|black|alpha|selection|rect (rect {x,y,w,h} visible) |gradient "
          "(line [x1,y1,x2,y2] fades from visible to hidden); apply=true bakes it in; remove=true drops it.",
          obj({"doc": DOC, "layer": LAYER, "kind": {"type": "string", "enum": ["white", "black", "alpha", "rect", "gradient"]},
               "rect": {"type": "object", "properties": {k: {"type": "number"} for k in ("x", "y", "w", "h")}, "required": ["x", "y", "w", "h"]},
               "line": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "number"}},
               "apply": {"type": "boolean"}, "remove": {"type": "boolean"}, "preview": PREVIEW}, ["doc", "layer"]))
def image_mask_apply(args, ctx):
    return mutating("mask_apply", "mask_apply", lambda a, o: f"mask on {a['layer']}")(args, ctx)


@srv.tool("image_color_adjust", "Colour adjustment on a layer: op brightness_contrast {brightness,contrast in -1..1}, "
          "hue_saturation {hue -180..180, saturation/lightness -100..100, range}, colorize {hue 0..360, saturation, lightness}, "
          "levels {low_in, high_in, gamma, low_out, high_out}, invert, desaturate.",
          obj({"doc": DOC, "layer": LAYER, "op": {"type": "string", "enum": ["brightness_contrast", "hue_saturation", "colorize", "levels", "invert", "desaturate"]},
               "params": {"type": "object"}, "preview": PREVIEW}, ["doc", "layer", "op"]))
def image_color_adjust(args, ctx):
    return mutating("color_adjust", "color_adjust", lambda a, o: f"{a['op']} on {a['layer']}")(args, ctx)


@srv.tool("image_filter_apply", "Apply an allow-listed GEGL filter (non-destructive unless destructive=true): "
          "gaussian_blur {std-dev-x,std-dev-y}, drop_shadow {x,y,radius,opacity} + color, unsharp_mask, pixelize, noise_reduction, vignette.",
          obj({"doc": DOC, "layer": LAYER, "filter": {"type": "string", "enum": ["gaussian_blur", "drop_shadow", "unsharp_mask", "pixelize", "noise_reduction", "vignette"]},
               "params": {"type": "object"}, "color": COLOR, "destructive": {"type": "boolean"}, "preview": PREVIEW}, ["doc", "layer", "filter"]))
def image_filter_apply(args, ctx):
    return mutating("filter_apply", "filter_apply", lambda a, o: f"{a['filter']} on {a['layer']}")(args, ctx)


def fields(schema, without=("doc", "preview", "context")) -> str:
    """The fields of a tool in one line: required ones first (*), choices spelled out."""
    props, need = schema["properties"], schema["required"]
    return ", ".join(k + ("*" if k in need else "") + (f" ({'|'.join(props[k]['enum'])})" if props[k].get("enum") else "")
                     for k in sorted(props, key=lambda k: k not in need) if k not in without)


BATCH_SCHEMAS = {name: srv.tools[f"image_{name}"].input_schema for name in
                 ("layer_add", "layer_transform", "layer_delete", "text_edit", "mask_apply", "color_adjust", "filter_apply")}
BATCH_OPS = {"layer_add": "layer_add", "layer_transform": "layer_set", "layer_delete": "layer_delete", "text_edit": "text_edit",
             "mask_apply": "mask_apply", "color_adjust": "color_adjust", "filter_apply": "filter_apply"}


@srv.tool("image_batch", "Apply many edits as ONE revision with one preview: ops [{op: layer_add|layer_transform|layer_delete|text_edit|"
          "mask_apply|color_adjust|filter_apply, ...the same fields as that tool, without doc}]. All or nothing: if any op fails, the "
          "document goes back to the revision before the batch and the failing op is named. Use it to build a diagram in a few calls. "
          "Fields (* required): " + "; ".join(f"{n}: {fields(x)}" for n, x in BATCH_SCHEMAS.items()) + ".",
          obj({"doc": DOC, "ops": {"type": "array", "minItems": 1, "maxItems": 200, "items": {
              "type": "object", "properties": {"op": {"type": "string", "enum": list(BATCH_SCHEMAS)}}, "required": ["op"]}}, "preview": PREVIEW},
              ["doc", "ops"]))
def image_batch(args, ctx):
    doc = args["doc"]
    wrong = []
    for i, o in enumerate(args["ops"]):
        try:        # each against its own tool's schema: a wrong mask kind used to reach GIMP and count as its failure (2026-12-23)
            validate(BATCH_SCHEMAS[o["op"]], {"doc": doc, **{k: v for k, v in o.items() if k != "op"}}, f"ops[{i}] ({o['op']})")
        except ToolError as e:
            wrong.append(e.message)
    if wrong:
        raise ToolError("BATCH_OP", "; ".join(wrong[:8]) + (f"; and {len(wrong) - 8} more" if len(wrong) > 8 else "") + "; nothing was changed")
    for o in args["ops"]:
        if o.get("path"):
            o["path"] = PATHS.readable(o["path"])

    def apply():
        m = ENGINE.meta(doc)
        done = []
        for i, o in enumerate(args["ops"]):
            a = {k: v for k, v in o.items() if k != "op"}
            try:
                done.append(wcall(doc, BATCH_OPS[o["op"]], a).get("layer", {}).get("name"))
            except ToolError as e:
                ADAPTER.load_revision(doc, ENGINE.rev_path(doc, m["rev"]))  # all or nothing
                raise ToolError(e.code, f"ops[{i}] ({o['op']}): {e.message}; nothing from this batch was kept", fault=e.fault,
                                failed_index=i, applied_before_failure=len(done))
        return {"applied": len(done), "layers": done}
    out = ENGINE.mutate(doc, "batch", dict(args), ctx, apply)
    return write_result(doc, args, out, f"batch of {out['result']['applied']} edits")


# --- painting ---------------------------------------------------------------------------------------------------------------
POINTS = {"type": "array", "minItems": 1, "maxItems": 400, "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}}}
AREA = {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1000}, "minItems": 4, "maxItems": 4,
        "description": "one part of the sheet, [x1, y1, x2, y2] in its units (its longer side is 1000, a unit as long down as across)"}
KIT = "; ".join(f"{n}: {what}" for n, (_, _, what) in brushwork.KIT.items())
PUSH_S = 0.12        # how often the window shows what was painted since
SHOW_S = 2.5         # a call of few strokes is spread over at most this long, so that the person sees them being made


class Easel:
    """One layer taken out of GIMP for the brushes and put back piece by piece while they work."""

    def __init__(self, doc, layer, extra, ctx, inside=None):
        self.doc, self.layer, self.ctx = doc, layer, ctx
        self.raw = ENGINE.ddir(doc) / f"easel-{os.getpid()}-{threading.get_ident()}.rgba"
        self.made = wcall(doc, "paint_layer", {"layer": layer, **extra})["made"]
        size = self.pixels({"layer": layer})
        self.surface = brushwork.Surface(size["width"], size["height"])
        if not self.made:
            self.surface.load8(self.raw.read_bytes(), (0, 0, size["width"], size["height"]))
        self.within = None
        if inside is not None:
            self.pixels({"layer": inside})
            self.within = brushwork.np.frombuffer(self.raw.read_bytes(), brushwork.np.uint8).reshape(size["height"], size["width"], 4)[..., 3:].astype(brushwork.np.float32) / 255
            if not self.within.any():
                raise ToolError("PARAM_PAINT", f"nothing is painted on layer {inside}, so nothing can be painted inside it")
            self.was = self.surface.read()

    def pixels(self, what):
        return wcall(self.doc, "pixels_get", {**what, "path": str(self.raw)})

    def under(self):
        """The picture without this layer, on white where it is empty."""
        size = self.pixels({"hide": self.layer})
        a = brushwork.np.frombuffer(self.raw.read_bytes(), brushwork.np.uint8).reshape(size["height"], size["width"], 4).astype(brushwork.np.float32) / 255
        return a[..., :3] * a[..., 3:] + 1 - a[..., 3:]

    def put(self, box, meta=None):
        if self.within is not None:                                  # what went over the edge of the thing is taken back
            x0, y0, x1, y1 = self.surface.clip(box)
            here = brushwork.np.s_[y0:y1, x0:x1]
            self.surface.write(x0, y0, self.was[here] + (self.surface.read(box) - self.was[here]) * self.within[here])
        self.raw.write_bytes(self.surface.bytes8(box))
        wcall(self.doc, "pixels_put", {"layer": self.layer, "box": list(box), "path": str(self.raw), **({"meta": meta} if meta else {})})

    def work(self, touched, brushes, expected=None, names=()) -> dict:
        """Paint, showing the strokes as they are made. It ends early, keeping what is there, when the person takes over."""
        count, box, shown, stopped = 0, None, time.monotonic(), None
        gui = SESS.workers[ENGINE.meta(self.doc)["session"]].gui
        pause = min(PUSH_S, SHOW_S / expected) if gui and expected else 0
        spare = SHOW_S                          # in all: a texture is thousands of strokes, and a pause at each made one call take minutes (2026-12-23)
        for area in touched:
            count += 1
            box = brushwork.join(box, area)
            if pause and spare > 0:
                time.sleep(pause)
                spare -= pause
            if box and time.monotonic() - shown >= PUSH_S:
                self.ctx.check_cancel()
                self.put(box)
                box, shown = None, time.monotonic()
                if (ADAPTER.control_mode(self.doc) or {}).get("mode", "agent") != "agent":
                    stopped = "the person took over the window, so painting stopped there; what was painted is kept"
                    break
        self.put(box or (0, 0, 1, 1), {"strokes": count, "brushes": sorted(brushes), "names": brushwork.spans(filter(None, names[:count]))})
        return {"layer": self.layer, "new_layer": self.made, "strokes": count, **({"stopped": stopped} if stopped else {})}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.raw.unlink(missing_ok=True)


def painted(doc, op, args, ctx, run, summary, part="worst", more=None, after=None):
    """One painting call as one revision, all or nothing; shown whole, and larger where it painted (or where it is furthest from the reference)."""
    def apply():
        rev = ENGINE.meta(doc)["rev"]
        try:
            return run()
        except (ToolError, brushwork.BrushError) as e:
            ADAPTER.load_revision(doc, ENGINE.rev_path(doc, rev))
            raise e if isinstance(e, ToolError) else ToolError("PARAM_PAINT", f"{e}; nothing was painted") from e
    out = ENGINE.mutate(doc, op, dict(args), ctx, apply)
    r = out["result"]
    if not out.get("idempotent_replay"):
        worked_on(doc, args.get("area"))
    after = after or {}
    if said := [*filter(None, (r.get("stopped"), more, *after.get("notes", ())))]:
        out.setdefault("notes", []).extend(said)
    size = wcall(doc, "inspect", {})
    result = write_result(doc, args, {**out, "sheet": brushwork.units((size["width"], size["height"]))}, summary(r), after.get("part") or part, after.get("marks"))
    if after.get("uses"):
        result.images.append(("image/png", uses_sheet().read_bytes()))
        result.text += "\nThe last picture is not yours: it shows what each kind of stroke is good for, and what it is not."
    return result


def uses_sheet():
    p = STATE / "brush-uses.png"
    brushwork.uses().save(p)
    return p


def paper(doc) -> str:
    """The colour of the sheet as it is now: what a hill or a trunk covers what is behind it with."""
    at = ENGINE.ddir(doc) / "previews" / "paper.png"
    at.parent.mkdir(parents=True, exist_ok=True)
    wcall(doc, "snapshot", {"path": str(at), "max_side": 160})
    with brushwork.Image.open(at) as picture:
        return brushwork.paper_of(picture)


def named_or_drawn(i, op):
    op = {k: v for k, v in op.items() if k not in ("names", "points", "parts") or v}      # a field left empty is a field not given
    if op["do"] == "form" and "points" not in op and len(op.get("parts") or []) > 2 and all(len(p) == 2 and not isinstance(p[0], list) for p in op["parts"]):
        op = {**{k: v for k, v in op.items() if k != "parts"}, "points": op["parts"]}         # places without a radius are its outline (a counter, 2026-12-24)
    if op["do"] == "form" and "parts" in op:
        return {**op, "parts": things.runs(op["parts"])}
    if ("names" in op) == ("points" in op):
        raise brushwork.BrushError(f"op {i + 1} ({op['do']}) needs either names (from image_study) or points ([[x,y],...])")
    return {**{k: v for k, v in op.items() if k != "names"}, "points": op["names"]} if "names" in op else op


def by_hand(ops) -> list:
    """The ops whose places were told by eye, and which are held against the reference."""
    return [o for o in ops if o["do"] in brushwork.Beside.KINDS and "name" not in o and "made" not in o]


def held_beside(doc, layer, asked, off, size) -> dict:
    """What the model is shown and told of its own strokes on a picture that has a reference: where they lie on it, and which were not kept and why."""
    own, gone = by_hand(asked), {f["op"]: f for f in off}
    unit = 1000 / max(size)
    after = {"marks": [(o["op"], [[x * unit, y * unit] for x, y in o["points"]], o["op"] in gone) for o in own][:60]}
    if kept := [o["op"] for o in own if o.get("keep")]:
        after["notes"] = [f"op {listed(kept)} stayed on your word that the user asked for it ({own[[o['op'] for o in own].index(kept[0])]['keep']})"]
    if gone:
        first = max((o for o in own if o["op"] in gone), key=lambda o: gone[o["op"]]["away"])
        x1, y1, x2, y2 = brushwork.reach([first], size)
        cx, cy, side = (x1 + x2) / 2, (y1 + y2) / 2, min(max(1.3 * max(x2 - x1, y2 - y1), 0.2 * max(size)), 0.6 * max(size))
        x1, y1 = (min(max(0, c - side / 2), max(0, n - side)) for c, n in ((cx, size[0]), (cy, size[1])))
        after["part"] = tuple(round(v) for v in (x1, y1, min(size[0], x1 + side), min(size[1], y1 + side)))
        again = json.dumps({"doc": doc, "layer": layer, "step": "details", "area": brushwork.in_units(after["part"], size)}, ensure_ascii=False)
        moved = [f"op {n} fits {brushwork.shifted(f['to'])}" for n, f in gone.items() if f.get("to")]
        after["notes"] = [*after.get("notes", ()), f"left out, because the reference has nothing like it there and the picture was nearer to it before: op {listed(sorted(gone))}. The second picture shows where they came to lie. "
                          + (f"{'; '.join(moved)}. " if moved else "")
                          + f"The same strokes again will miss again. What puts this place right, with the reference's own forms, light and lines: image_paint_from {again}; or names from image_study of that area; "
                          "or points read again off a large view of it (image_compare with area, then image_paint with the same area)"
                          + ("" if (ENGINE.ddir(doc) / "reference-content.png").exists() else ". Were other colours meant, because it is to be in the style of another picture? image_compare with reference and style (that other file) makes the reference so")]
        if doc not in TAUGHT:
            TAUGHT.add(doc)
            after["uses"] = True
    return after


TAUGHT: set[str] = set()         # the documents whose painter was shown what each kind of stroke is good for


@srv.tool("image_paint", "Paint by hand with real brushes: pressure, bristles, water. One call is one revision on one layer (made if "
          "it does not exist); the user watches the strokes appear. ops in order, each {do, names or points or parts, ...}. names: what "
          "image_study called the areas and lines of a reference (\"S3\", \"L1-L12, L15\", \"S\" for all areas); these are exact. points: your own [[x,y],...] in units: the sheet's longer side is 1000, and a unit is as long down as across (a sheet of 3:2: x 0-1000, y 0-667; upright: x 0-667, y 0-1000), "
          "so a circle is as wide as high and a thing keeps the proportions you write. With area the units are that part's own: its longer side is 1000, as you read them off the picture of it. Sizes are canvas pixels.\n"
          "- stroke: a smooth line through points. brush, size (drawn width in px; for several names that of the widest), color, opacity 0-1, pressure taper|press|lift|even|wave "
          "or a list of 0..1 along it, closed, erase (a clean eraser of that size; soft-edged with brush soft).\n"
          "- wash: the area inside points filled as ink or watercolour. color, opacity, edge soft|wet|dry|hard, edge_width, fade "
          "down|up|left|right (runs out towards that side, as a mountain's foot into mist), fade_to, color_to (second colour towards that side), mottle.\n"
          "- dots: a touch of the brush at each of the points (moss, leaves, pebbles). brush, size, color, opacity, vary 0-1. With brush soft each is a round glow as wide as size: a sun and its light, a lamp, a halo.\n"
          "- texture: many short strokes filling the area inside points. brush, size, length, spacing, direction in degrees (90 = "
          "downwards) or follow (along the outline), vary 0-1 (1: in families with bare paper between).\n"
          "- hill: a mountain, a far range, a slope or a rock from its crest (points, left to right, 3 to 30 of them, as uneven as you like): crags, blocks before one another, the side in shade, "
          "strokes hanging on the slopes, the foot lost in mist. It hides what stands behind it. foot (the y where it ends in mist, larger than the y of its crest), color, opacity, detail 0 (far away: washes only) to 1 (near), "
          "light left|right, rough.\n"
          "- form: a solid thing in the light: a body, head, limb, fruit, jar, cloud, stone, wheel. parts: what it is built of, back to front, each a circle [x, y, radius] or a run of circles it is strung on: "
          "[500, 300, 90] is a ball (circles told singly, one after another, that lie in one another are one body); [[420, 620, 50], [400, 760, 38], [405, 900, 30]] a leg that grows out of what stands at its first circle; a small last radius makes a tip. "
          "Or points, its outline (a jar, a cup, a box: with a level top and base; straight keeps every corner). color, color_to (its shadows), light left|right, outline 0-1; brush says how it is painted: watercolor, oil, acrylic, pencil, charcoal, ink-fine, marker (flat, one hard shadow: "
          "cartoon). Light, shade and the shadows of its parts on each other are worked out; markings, eyes, hair and fur go over it with stroke and texture.\n"
          "- face: a person: head, neck and hair, everything in its place, and in a portrait the bust in a plain garment (clothes: its colour, or none). points: the top of the skull and the chin (slanting for a tilted head). "
          "style natural|anime (large eyes, flat colours, one hard shadow: for 二次元, manga, cartoon), hair long|bob|short|tied, painted with it lock by lock (none is a bald head), turn -50 to 50 "
          "(degrees, + looks to the right), mouth -1 to 1 (1 smiles), age, jaw 0 soft to 1 strong, color (lines), color_to (hair), skin (for paint; without it the paper stays), eyes (their colour), brush, light. "
          "A figure is 7 to 8 heads high, the shoulders 2 to 2.6 heads wide; a half-length portrait has a head of about a third of the sheet. Give all of this in one call; then the likeness, a fringe, collar, hands and hat are yours, over it.\n"
          "- hand: an articulated five-fingered hand from [wrist, middle_tip] in points: kind open|pointing|fist|holding|wave|peace, turn -90 to 90 (sign flips thumb side; negative < -20 shows back of hand), skin, color, style natural|anime, brush, light.\n"
          "- figure: a whole or half human figure from [head_top, feet_base] (or multi-point spine) in points: kind standing|walking|sitting|running|reaching|dancing|crouching, turn -90 to 90 (positive faces right), hair, clothes, skin, eyes, age, mouth, jaw, style natural|anime, brush, light. Draws limbs, joints, garments, articulated hands and head together.\n"
          "- animal: kind cat (sitting) | dog (standing) | horse (galloping) | bird | fish, its body, head and eyes in proportion and in the light: points: two corners of the box it is to fill; color, color_to, brush, light, "
          "turn below 0 to face left. Its coat (stripes, spots, tufts of fur, on a layer of their own with inside: the animal's layer), another pose or kind are yours: strokes and texture over it, or form.\n"
          "- flower: kind peony|lotus|daisy|chrysanthemum|plum with petals, leaves and stem: points: the stem from its foot to the middle of the bloom (plum: a branch, root to tip, blossoms along it), size (width of the bloom), "
          "color (petals), color_to (their depth), leaf (colour of leaves and stem; none: no leaves), brush. It brings its own stem. Several of different size and lean make a bunch.\n"
          "- tree: from the line of its trunk (points, root first, 2 or more; a bent line makes a bent tree): kind pine|leafy|willow|bare|bamboo, size (trunk width), color (ink), "
          "color_to (foliage), opacity. Boughs, bark and foliage are painted with it.\n"
          "rough (px) makes any outline craggy or unsteady; a wash and a stroke with the same points and rough stay together. A turn sharper than a right angle is a corner, and so are the ends of level and upright edges; straight keeps every corner (buildings, furniture, vehicles).\n"
          "After a reference: image_study; then thing by thing (far hills, the peak, the pine, the boat), each on a layer of its own: with area only the "
          "names that lie in that part are painted, each once, and none covers what belongs over it; at the end the rest without area; last your own strokes "
          "for what brushes do best (needles, texture, dots, accents).\n"
          "How to get a good picture, of anything: what has a likeness (a face, an animal, a flower, a car, a real place) is painted from a picture of it, as painters do: a photo or old painting of the user's or one you find "
          "(tell them which), given to image_create as reference. From imagination: plan where things stand and one light; work from far to near, one layer for each distance; large pale areas first, then form, then contours "
          "(stroke, pressure wave) and texture, darkest accents and highlights last; build solid things with form, people with face, animals with animal, flowers with flower, land with hill and tree, "
          "several of different size overlapping, not one alone; draw every other thing with 8 or more points; large things reach beyond the sheet's edge; leave empty space. Each answer shows the whole and, larger, the place you painted: correct it before going on.\n"
          "Brushes: " + KIT + ". image_brushes shows them.",
          obj({"doc": DOC, "layer": {"type": "string", "minLength": 1, "maxLength": 80}, "parent": LAYER, "area": AREA,
               "inside": {**LAYER, "description": "a layer whose painted shape these strokes keep to: stripes on the cat, shade on a face, a pattern on a jar"},
               "ops": {"type": "array", "minItems": 1, "maxItems": 300, "items": {
                   "type": "object", "required": ["do"], "additionalProperties": False, "properties": {
                       "do": {"type": "string", "enum": list(brushwork.FIELDS)},
                       "names": {"type": "string", "maxLength": 20000, "description": "areas and lines image_study numbered: \"S\" all areas, \"L\" all lines, \"S3\", \"L1-L12, L15\""},
                       "points": {**POINTS, "minItems": 0, "description": "your own [[x,y],...] in units (longer side of the sheet, or of the area, 1000; a unit as long down as across); not with names"},
                       "brush": {"type": "string", "maxLength": 80}, "size": {"type": "number", "minimum": 0.5, "maximum": 600},
                       "color": {"type": "string", "maxLength": 40}, "opacity": {"type": "number", "minimum": 0, "maximum": 1},
                       "pressure": {"type": ["string", "array"], "items": {"type": "number"}},
                       "rough": {"type": "number", "minimum": 0, "maximum": 300}, "straight": {"type": "boolean"},
                       "closed": {"type": "boolean"}, "erase": {"type": "boolean"},
                       "keep": {"type": "string", "minLength": 4, "maxLength": 200, "description": "only for a thing the user asked for that the reference does not show: what it is, in the user's words (a hat on the statue). It is no way to put a stroke that missed its place, "
                                "nor for a style: the reference's style is in the reference"},
                       "edge": {"type": "string", "enum": list(brushwork.EDGES)}, "edge_width": {"type": "number", "minimum": 0, "maximum": 400},
                       "fade": {"type": "string", "enum": list(brushwork.TOWARDS)}, "fade_to": {"type": "number", "minimum": 0, "maximum": 1},
                       "color_to": {"type": "string", "maxLength": 40}, "mottle": {"type": "number", "minimum": 0, "maximum": 1},
                       "length": {"type": "number", "minimum": 1, "maximum": 2000}, "spacing": {"type": "number", "minimum": 1, "maximum": 2000},
                       "direction": {"type": "number", "minimum": -360, "maximum": 360}, "follow": {"type": "boolean"},
                       "vary": {"type": "number", "minimum": 0, "maximum": 1},
                       "parts": {"type": "array", "maxItems": 60, "items": {"type": "array", "minItems": 1, "maxItems": 40, "items": {"type": ["array", "number"], "items": {"type": "number"}}},
                                 "description": "form: [part, ...]; a part is a run of circles [[x, y, radius], ...] or one circle [x, y, radius], a ball"}, "outline": {"type": "number", "minimum": 0, "maximum": 1},
                       "foot": {"type": "number", "minimum": 0, "maximum": 3000}, "detail": {"type": "number", "minimum": 0, "maximum": 1},
                       "light": {"type": "string", "enum": ["left", "right"]}, "kind": {"type": "string", "enum": [*brushwork.TREES, *brushwork.ANIMALS, *brushwork.FLOWERS, *brushwork.HANDS, *brushwork.FIGURES]},
                       "hair": {"type": "string", "enum": list(brushwork.HAIR)}, "turn": {"type": "number", "minimum": -90, "maximum": 90}, "mouth": {"type": "number", "minimum": -1, "maximum": 1},
                       "age": {"type": "number", "minimum": 0, "maximum": 120}, "jaw": {"type": "number", "minimum": 0, "maximum": 1}, "skin": {"type": "string", "maxLength": 40}, "clothes": {"type": "string", "maxLength": 40}, "eyes": {"type": "string", "maxLength": 40}, "leaf": {"type": "string", "maxLength": 40},
                       "style": {"type": "string", "enum": list(brushwork.STYLES)}}}}, "preview": SEEN}, ["doc", "layer", "ops"]))
def image_paint(args, ctx):
    """names and points are fields of their own: one field for both read as "numbers only" in what some servers show the model of a schema, and it
    weighed for minutes whether the names it was told to use would be refused (2026-12-23)."""
    doc, ops = args["doc"], args["ops"]
    ensure_open(doc)
    seen, drawing = wcall(doc, "inspect", {}), drawing_of(doc)
    size, box = (seen["width"], seen["height"]), None
    done = names_painted(seen)
    # A field that belongs to another kind of op (a wash's brush, a tree's pressure) is no mistake to stop for: left out, and said. erase is: without it the call would paint.
    idle = [{k for k in o if k not in {"do", "names", "erase", "keep", *brushwork.FIELDS[o["do"]]}} for o in ops]
    ops = [{k: v for k, v in o.items() if k not in none} for o, none in zip(ops, idle)]
    unused = sorted({f"{o['do']} has no {k}" for o, given, none in zip(ops, args["ops"], idle) for k in none if given[k] not in ("wash", "watercolor", o["do"])})
    if odd := sorted({str(o["pressure"]) for o in ops if isinstance(o.get("pressure"), str) and o["pressure"] not in brushwork.PRESSURES}):
        unused.append(f"pressure {', '.join(odd)} (there is {', '.join(brushwork.PRESSURES)}, or a list of 0..1)")
        ops = [{k: v for k, v in o.items() if k != "pressure" or v not in odd} for o in ops]
    try:
        box = brushwork.pixels(args.get("area"), size)
        ops = [{**named_or_drawn(i, o), "op": i + 1} for i, o in enumerate(ops)]
        low = [i for i, o in enumerate(ops, 1) if brushwork.hung(o)]
        ops, worn = faces.dressed(brushwork.placed(ops, box), size)
        ops = brushwork.spelled(ops, drawing, args.get("area") and box, done)
        brushwork.check(ops, *size)
    except brushwork.BrushError as e:
        raise ToolError("PARAM_PAINT", f"{e}; nothing was painted") from e
    asked, ops = ops, things.grown(brushwork.grounded(ops, drawing, done, size), paper(doc) if any(o["do"] in things.GROWN for o in ops) else "", size)
    place = {"parent": args["parent"]} if args.get("parent") is not None else {}
    if done and not place and not args.get("area") and {o.get("name") for o in asked}.isdisjoint({*done, None}):     # the rest lies beneath, under strokes made by hand too
        roots = [l for l in seen["layers"] if l.get("parent") is None]
        place["position"] = 1 + max((i for i, l in enumerate(roots) if (l.get("meta") or {}).get("names")), default=-1)

    def run():
        with Easel(doc, args["layer"], place, ctx, args.get("inside")) as easel:
            many = sum(1 for o in ops if o["do"] in ("texture", "dots")) * 40 + len(ops)
            first = next((i for i, o in enumerate(ops) if not o.get("erase")), len(ops))
            bare = first > 0 and not easel.surface.read(brushwork.reach(ops[:first], size))[..., 3].any()
            beside = brushwork.Beside(array(ref), easel.under()) if ref is not None and ref.size == size and not is_drawn(seen) and by_hand(ops) else None
            made = easel.work(brushwork.paint(easel.surface, ops, len(args["layer"]), beside),
                              {o.get("brush") or "ink-brush" for o in ops if o["do"] != "wash"} | {"wash" for o in ops if o["do"] == "wash"}, many,
                              [o.get("name") for o in ops]) | {"bare": bare}
            if beside:
                after.update(held_beside(doc, args["layer"], asked, beside.off, size))
                made["strokes"] = max(0, made["strokes"] - beside.undone)
            return made
    after, ref = {}, reference_of(doc)
    x1, y1, x2, y2 = part = brushwork.reach(asked, size)
    small = (x2 - x1) * (y2 - y1) < 0.4 * size[0] * size[1]
    left = [n for n in drawing if n not in done and n not in {o.get("name") for o in ops}]
    # Said by number alone, the model took the bare gaps for a fault of the washes and painted mist over them by eye (2026-12-23).
    more = (f"of the under-drawing {brushwork.counted(left)} are still to paint, the wide pale washes behind and between among them. Bare paper left between your "
            f"things is theirs: with every thing painted, {call_by_name(doc, 'rest', None)} lays them in underneath") if left and any("name" in o for o in ops) else None
    if ruled := brushwork.stiff(asked, size):
        more = (f"{'op' if len(ruled) == 1 else 'ops'} {listed(ruled)} ran straight as a ruler, which reads as a scratch in a painting. A ridge or a branch bends: "
                "take image_undo, read more points off the picture there, or give rough (straight: true says a line is meant so, as a mast)")
    larger = [(i, *brushwork.texture_of(o)) for i, o in enumerate(asked, 1) if o["do"] == "texture"]
    more = "; ".join(filter(None, (more, "shoulders and a plain garment came with the face: clothes gives its colour, or none" if worn else None, f"left out: {', '.join(unused)}" if unused else None,
                                   f"foot is a y, and that of op {listed(low)} lay above the crest: taken as so far below it" if low else None,
                                   *(f"op {i} would have had over {brushwork.MARKS} marks: painted as full, with size {size:.0f}, length {length:.0f}, spacing {spacing:.0f}"
                                     for i, size, length, spacing, times in larger if times > 1)))) or None
    return painted(doc, "paint", args, ctx, run, lambda r: f"painted {r['strokes']} strokes on layer {r['layer']}" + (
        # On a new layer it rubbed out hooves that lay on another, twice (2026-12-24).
        f"; erase took nothing away: it works on its own layer, and {r['layer']} is bare there. What you see there lies on another: {', '.join([l['name'] for l in seen['layers'] if l['name'] != r['layer']][:6])}" if r.get("bare") else ""), part if small else "worst", more, after)


@srv.tool("image_paint_from", "Paint after the document's reference picture, stroke by stroke: at the places where your picture differs "
          "most, in the reference's colours and along the way its forms run. step tones (large wet washes), forms, details, lines (its "
          "dark lines followed with an ink brush), or all four in turn. Works from whatever is there, so a step can be repeated to come closer. "
          "area limits it to one part, with finer brushes. The step's own brushes fit the sheet and go from broad to fine: leave brush, size and opacity out, unless the user asks for another medium (pencil, watercolor) or looser work; size is then its broadest (px; its finer ones go along). pencil, charcoal, chalk, ink-pen and ink-fine draw: "
          "tones hatched line beside line, contours on top, a plain background left as paper; for that give image_create a light background beside the reference; with color one pencil, without it coloured ones. This is copying with brushes: say so to the user, and put your own hand on top with image_paint.",
          obj({"doc": DOC, "layer": {"type": "string", "minLength": 1, "maxLength": 80},
               "step": {"type": "string", "enum": [*brushwork.STEPS, "all"]}, "area": AREA,
               "brush": {"type": "string", "enum": list(brushwork.KIT)}, "size": {"type": "number", "minimum": 1.5, "maximum": 400},
               "color": COLOR, "opacity": {"type": "number", "minimum": 0.02, "maximum": 1},
               "reference": {"type": "string", "description": "picture file; only needed when the document has none yet"},
               "preview": SEEN},
              ["doc", "layer", "step"]))
def image_paint_from(args, ctx):
    doc = args["doc"]
    ensure_open(doc)
    size = wcall(doc, "inspect", {})
    ref = need_reference(doc, args, size)
    if args.get("color"):
        try:
            brushwork.rgb(args["color"])
        except brushwork.BrushError as e:
            raise ToolError("COLOR_INVALID", str(e)) from e

    painted_over = is_drawn(wcall(doc, "inspect", {})) is False

    def run():
        with Easel(doc, args["layer"], {}, ctx) as easel:
            target, under = array(ref), easel.under()
            x1, y1, x2, y2 = brushwork.around(brushwork.pixels(args["area"], ref.size), ref.size) if args.get("area") else (0, 0, *ref.size)
            allowed = brushwork.mask_of(brushwork.line([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], 4, straight=True, closed=True), (0, 0, *ref.size)) if args.get("area") else None
            total, brushes = {"strokes": 0}, set()
            for n, step in enumerate(brushwork.STEPS if args["step"] == "all" else [args["step"]]):
                ctx.progress(n, 4 if args["step"] == "all" else 1, f"painting {step}")
                brushes |= {args["brush"]} if args.get("brush") else {b[0] for b in brushwork.STEPS[step]}
                r = easel.work(brushwork.follow(easel.surface, target, under, step=step, brush=args.get("brush"), size=args.get("size"),
                                                colour=args.get("color"), allowed=allowed, opacity=args.get("opacity"), seed=n, painted=painted_over), brushes)
                total = {**r, "new_layer": total.get("new_layer", r["new_layer"]), "strokes": total["strokes"] + r["strokes"]}
                if r.get("stopped"):
                    break
            return total
    return painted(doc, "paint_from", args, ctx, run, lambda r: f"painted {r['strokes']} strokes from the reference ({args['step']}) on layer {r['layer']}"
                   + ("" if r["strokes"] else ": nothing there differs enough for a stroke of this size"),
                   brushwork.pixels(args["area"], ref.size) if args.get("area") else "worst")


def is_drawn(seen) -> bool | None:
    """Whether only pencils, chalk and pens lie on the sheet: such a picture is measured as a drawing. None: nothing was painted here yet."""
    used = {b for l in seen["layers"] for b in (l.get("meta") or {}).get("brushes") or []}
    return used <= brushwork.SKETCH if used else None


def names_painted(seen) -> set:
    """The names of the under-drawing that lie on the layers of an inspected document."""
    return {n for l in seen["layers"] for n in brushwork.names_in((l.get("meta") or {}).get("names") or "", {})}


def drawing_of(doc) -> dict:
    """The under-drawing of its reference (image_study): name -> points, colour, line width."""
    return read_json(ENGINE.ddir(doc) / "study.json") or {}


def need_reference(doc, args, size):
    if args.get("reference"):
        path = PATHS.readable(args["reference"])
        picture_file(path).close()
        style = PATHS.readable(args["style"]) if args.get("style") else None
        if style:
            picture_file(style).close()
        set_reference(doc, path, (size["width"], size["height"]), style)
    ref = reference_of(doc)
    if ref is None:
        raise ToolError("ARG_MISSING", "this document has no reference picture yet: give reference (a picture file), or create the document with one")
    if ref.size != (size["width"], size["height"]):
        ref = ref.resize((size["width"], size["height"]), brushwork.Image.Resampling.LANCZOS)
    return ref


@srv.tool("image_compare", "Look closely at the picture beside its reference, to check a copy: the whole, and one part of both large (area, or "
          "where they are furthest apart); a likeness score (0-100) and the worst places in words (too dark, too light, detail missing). "
          "reference gives the document its reference or replaces it; with style too, it is to be painted in the manner of that other picture.",
          obj({"doc": DOC, "reference": {"type": "string"}, "style": STYLE, "area": AREA}, ["doc"]), read_only=True)
def image_compare(args, ctx):
    doc = args["doc"]
    ensure_open(doc)
    size, m = wcall(doc, "inspect", {}), ENGINE.meta(doc)
    ref = need_reference(doc, args, size)
    imgs, path, shot = preview(doc, {}, m["rev"], brushwork.pixels(args["area"], ref.size) if args.get("area") else "worst", places=1 if args.get("area") else 3)
    lines = [f"likeness {shot['likeness']} of 100 at rev {m['rev']}" + (f"; the second picture is the part {shot['part']}, larger" if "part" in shot else "")
             + f". Areas in units: the sheet is {wide(brushwork.units((size['width'], size['height'])))}"]
    lines += [f"- {d['where']} {d['area']}: {d['say']}" for d in shot["differences"]] or ["- nothing stands out"]
    lines += [f"The next pictures are the parts {listed(shot['also'])}, larger"] if shot.get("also") else []
    lines += to_clear(shot)
    return Result("\n".join(lines), {"doc": doc, "rev": m["rev"], "likeness": shot["likeness"], "differences": shot["differences"], "unclear": shot["unclear"], "path": path}, imgs,
                  meta=did(doc, f"likeness {shot['likeness']:.0f} of 100"))


@srv.tool("image_study", "Make an under-drawing of the reference, as a painter does before copying by hand: its areas (S1, S2, ... largest first, to be "
          "washed in) and its dark lines (L1, L2, ... longest first), each with its place and colour. image_paint takes them as names, "
          "so your strokes land where the reference has them; the first names alone are a broad lay-in, all of them the whole detail. Without area it "
          "is made of the whole picture. area for a part to look at or do again (a boat, a face, a tree): you see it large, and each of its names "
          "stands on the drawing; new numbers are added, the earlier ones stay.",
          obj({"doc": DOC, "area": AREA, "reference": {"type": "string", "description": "picture file; only needed when the document has none yet"}}, ["doc"]))
def image_study(args, ctx):
    doc = args["doc"]
    ensure_open(doc)
    seen = wcall(doc, "inspect", {})
    ref = need_reference(doc, args, seen)
    have, part = drawing_of(doc), args.get("area")
    # A number is given once in a document: those painted after an earlier reference keep theirs.
    first = tuple(1 + max((int(n[1:]) for n in {*have, *names_painted(seen)} if n[0] == kind), default=0) for kind in "SL")
    out = ENGINE.ddir(doc) / "snapshots" / (f"study-{first[0]}-{first[1]}.png" if part else "study.png")
    new = {} if part or args.get("reference") else {n: it for n, it in have.items() if it.get("whole")}
    if not new or not out.exists():             # the whole is drawn once, in all its detail: a rough lay-in alone looked so poor that the model took it back (2026-12-23)
        new, sheet = brushwork.study(ref, brushwork.pixels(part, ref.size), *((30, 60, first) if part else (540, 1080, first, 3)))
        new = new if part else {n: {**it, "whole": True} for n, it in new.items()}
        atomic_write_json(ENGINE.ddir(doc) / "study.json", {**have, **new})
        out.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(out)
    large = out.with_stem(out.stem + "-reference")
    brushwork.enlarged(ref, brushwork.pixels(part, ref.size)).save(large)

    # In words, not in numbers: given ranges of x and y the model made up outlines of its own from them (2026-12-23).
    def line(name, it):
        return f"{name} {brushwork.where(it['points'], ref.size)}, {it['color']}" + (f", {it['size']:g} px" if "size" in it else "")
    said = f"under-drawing: {brushwork.ranges(new) or 'nothing stands out there'}"
    # Calls to take over as they are: told only the numbers, the model could not tell which were the far hills, and painted by eye instead (2026-12-23).
    todo = (f"To paint a thing, box it as you see it in the picture; you need not know its names: {call_by_name(doc, 'far hills', part or brushwork.in_units((0, 0, ref.width, ref.height // 3), ref.size))} paints every area and line "
            "that lies in that box, as the reference has it, each once. " + ("" if part else "So box by box from far to near, each on a layer of its own, in any order; then once without area for all that is left. ")
            + "Leave color, opacity and edge out: paler or softer, the picture falls apart. Last your own strokes over it (needles, texture, dots, accents), on a layer of their own.")
    head = f"{said}. First picture: the reference" + (f", the part {part} of it, large; own points on it go with the same area, in its own units" if part else "") + f". Second: the under-drawing, {out}"
    return Result("\n".join([head, *([todo] if new else []), *(line(n, it) for n, it in new.items() if part)]),
                  {"doc": doc, "names": brushwork.ranges({**have, **new}), "path": str(out), "next": todo}, [("image/png", p.read_bytes()) for p in (large, out)],
                  meta=did(doc, said))


@srv.tool("image_brushes", "See the brushes of image_paint: one stroke of each. all=true lists the names of the other brushes GIMP has "
          "(about 200; usable by name), match narrows them and shows up to 24 of them.",
          obj({"all": {"type": "boolean"}, "match": {"type": "string", "maxLength": 60}}), read_only=True)
def image_brushes(args, ctx):
    names = list(brushwork.KIT)
    if args.get("match") or args.get("all"):
        names = [n for n in brushwork.every_brush() if (args.get("match") or "").lower() in n.lower()]
        if not names:
            raise ToolError("PARAM_BRUSH", f"no brush has {args['match']!r} in its name; all=true lists them")
    if args.get("all"):
        return {"count": len(names), "brushes": names}
    p = STATE / "brushes.png"
    brushwork.sheet(names[:24]).save(p)
    lines = [f"- {n}: {brushwork.KIT[n][2]}" for n in names if n in brushwork.KIT] or [", ".join(names[:24])]
    return Result(f"brushes, sheet {p}; the second picture shows what each kind of stroke is good for, and what it is not\n" + "\n".join(lines), {"brushes": names[:24], "sheet": str(p)},
                  [("image/png", p.read_bytes()), ("image/png", uses_sheet().read_bytes())])


@srv.tool("image_snapshot", "Render the current document (or a region, or only some top-level layers) to PNG and "
          "return it to look at. max_side up to 3840; use region {x,y,width,height} in canvas pixels for detail.",
          obj({"doc": DOC, "max_side": {"type": "integer", "minimum": 64, "maximum": 3840},
               "region": {"type": "object", "properties": {k: {"type": "integer", "minimum": 0} for k in ("x", "y", "width", "height")},
                          "required": ["x", "y", "width", "height"]},
               "only": {"type": "array", "maxItems": 64, "items": LAYER}}, ["doc"]), read_only=True)
def image_snapshot(args, ctx):
    doc = args["doc"]
    m = ENGINE.meta(doc)
    out = ENGINE.ddir(doc) / "snapshots" / f"rev{m['rev']:06d}-{int(time.time() * 1000)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    a = {"path": str(out), "max_side": args.get("max_side", 1600)}
    if args.get("region"):
        a["region"] = args["region"]
    if args.get("only"):
        a["only"] = args["only"]
    r = wcall(doc, "snapshot", a)
    return Result(f"snapshot of {doc} rev {m['rev']}: {out} ({r['width']}x{r['height']}, scale {r['scale']:.3f})",
                  {**r, "rev": m["rev"]}, [("image/png", out.read_bytes())], meta=did(doc, "looked closer" if a.get("region") else "looked at it"))


@srv.tool("image_save_native", "Save the document as XCF (GIMP's editable format) to a path in the work folder, then reopen "
          "that file in a separate document to prove it loads with the same layers.",
          obj({"doc": DOC, "path": {"type": "string"}}, ["doc", "path"]))
def image_save_native(args, ctx):
    path = PATHS.writable(args["path"])
    if not path.endswith(".xcf"):
        raise ToolError("EXT", "path must end in .xcf")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    doc = args["doc"]
    r = wcall(doc, "save_xcf", {"path": path})
    probe = f"verify-{int(time.time() * 1000) % 10 ** 9}"
    w = SESS.workers[ENGINE.meta(doc)["session"]]
    try:
        w.call("doc_open", {"doc": probe, "path": path, "show": False})
        a, b = w.call("inspect", {"doc": doc}), w.call("inspect", {"doc": probe})
    finally:
        try:
            w.call("doc_close", {"doc": probe})
        except (WorkerDown, WorkerError):
            pass
    same = [l["name"] for l in a["layers"]] == [l["name"] for l in b["layers"]]
    m = ENGINE.meta(doc)
    m["native"] = path
    atomic_write_json(ENGINE.ddir(doc) / "doc.json", m)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "save_native", {"path": path}, None, r["sha256"], m["rev"], "COMMITTED", 0,
                                             reopen_layers=b["layer_count"], reopen_same=same))
    if not same:
        raise ToolError("REOPEN_MISMATCH", "the saved XCF reopened with different layers", saved=r)
    return Result(f"saved {path} sha256 {r['sha256']} ({r['bytes']} bytes); reopened with {b['layer_count']} layers, same names",
                  {**r, "reopen_layer_count": b["layer_count"], "reopen_same_layers": True, "rev": m["rev"]},
                  meta={"why": {"intent": f"save {doc} as {path}", "source": "gimp-capability"},
                        **did(doc, f"saved as {path}"), **in_the_panel(doc, path, same=True)})


@srv.tool("image_export", "Export the flattened document to PNG/JPEG/WebP/TIFF at a path in the work folder. An existing "
          "file there is replaced only if this tool wrote it or overwrite=true (the old one is kept in the state); a "
          "retried call with the same idempotency key returns the first export instead of exporting again.",
          obj({"doc": DOC, "path": {"type": "string"}, "overwrite": {"type": "boolean"}}, ["doc", "path"]))
def image_export(args, ctx):
    path = PATHS.writable(args["path"])
    m0 = ENGINE.meta(args["doc"])

    def run():
        with guarded_output(OUTPUTS, path, overwrite=bool(args.get("overwrite")), tool="image_export") as (tmp, info):
            r = wcall(args["doc"], "export", {"path": str(tmp)})
        r = {**r, "path": path, "sha256": info["sha256"], **{k: v for k, v in info.items() if k != "sha256"}}
        m = ENGINE.meta(args["doc"])
        ENGINE.ledger(args["doc"]).append(ENGINE._record(ctx, args["doc"], "export", {"path": path}, None, r["sha256"], m["rev"], "COMMITTED", 0))
        return Result(f"exported {path} {r['width']}x{r['height']} sha256 {r['sha256']}"
                      + (f"\nreplaced a file (sha256 {r['replaced_sha256'][:12]}), kept at {r['kept_at']}" if r.get("kept_at") else "") + unfinished(args["doc"], path),
                      {**r, "rev": m["rev"]}, meta={"why": {"intent": f"export {args['doc']} to {path}", "source": "gimp-capability"},
                        **did(args["doc"], f"exported to {path}"), **in_the_panel(args["doc"], path, same=True)})

    out = once(EFFECTS, ctx, "image_export", {**args, "path": path}, run, what=f"export of {args['doc']} to {path}", rev=m0["rev"])
    if isinstance(out, dict) and out.get("idempotent_replay"):
        return Result(f"already exported {out.get('path')} sha256 {out.get('sha256')} (same call; nothing exported again)", out)
    return out


@srv.tool("image_undo", "Go back one committed revision (the agent's or a person's).", obj({"doc": DOC, "preview": PREVIEW}, ["doc"]))
def image_undo(args, ctx):
    out = ENGINE.step(args["doc"], -1, ctx)
    return write_result(args["doc"], args, {**out, "op_id": "undo", "revision_file": str(ENGINE.rev_path(args["doc"], out["rev"]))}, "undo")


@srv.tool("image_redo", "Go forward one revision after an undo.", obj({"doc": DOC, "preview": PREVIEW}, ["doc"]))
def image_redo(args, ctx):
    out = ENGINE.step(args["doc"], 1, ctx)
    return write_result(args["doc"], args, {**out, "op_id": "redo", "revision_file": str(ENGINE.rev_path(args["doc"], out["rev"]))}, "redo")


@srv.tool("image_checkpoint", "Make a named, durable checkpoint of the current revision (content-addressed, survives "
          "crashes and restarts). Restore it later with image_restore.", obj({"doc": DOC, "label": {"type": "string", "maxLength": 120}}, ["doc", "label"]))
def image_checkpoint(args, ctx):
    cp = ENGINE.checkpoint(args["doc"], args["label"], ctx)
    return Result(f"checkpoint {cp['id']} '{cp['label']}' at rev {cp['rev']} sha256 {cp['sha256']}\nblob {cp['blob']}", cp,
                  meta={"why": {"intent": f"checkpoint {args['label']}", "source": "gimp-capability"}, **did(args["doc"], f"kept as {cp['label']}")})


@srv.tool("image_restore", "Restore a checkpoint as a new revision (undo can step back over it).",
          obj({"doc": DOC, "checkpoint": {"type": "string", "maxLength": 40}, "preview": PREVIEW}, ["doc", "checkpoint"]))
def image_restore(args, ctx):
    out = ENGINE.restore(args["doc"], args["checkpoint"], ctx)
    return write_result(args["doc"], args, out, f"restored {args['checkpoint']}")


@srv.tool("image_history", "Revisions, checkpoints and the operation ledger (with integrity check) of a document; "
          "without doc, lists all documents.", obj({"doc": DOC, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}), read_only=True)
def image_history(args, ctx):
    if not args.get("doc"):
        return {"docs": ENGINE.list_docs()}
    return ENGINE.history(args["doc"], args.get("limit", 30))


@srv.tool("image_validate", "Check the document like a reviewer: text cut off by its box, text that is not visible "
          "(under a shape in the layer stack or same colour as behind it), empty nodes, text crossing arrows or other text, "
          "overlapping nodes, arrows whose ends do not touch their from/to nodes, low text contrast, text too small for the "
          "canvas, text off-centre in its node, nodes outside or straddling zones (meta.role 'zone'), Chinese text in a font "
          "without Chinese glyphs, layers off the canvas, blank output; legend items (meta.role 'legend' or names with "
          "'leg') are not counted. Counts (nodes, "
          "zones = layers with meta.role 'zone', arrows, decisions) against your expectations. Every finding has a crop "
          "image as evidence. Look at the crops, fix, and validate again. A painting or a collage (as 'artwork'; chosen by itself when "
          "nothing is connected or labelled) is only checked for defects: you get the picture to judge as a viewer would.",
          obj({"doc": DOC, "as": {"type": "string", "enum": ["diagram", "artwork"]}, "expect": {"type": "object", "properties": {
              "width": {"type": "integer"}, "height": {"type": "integer"}, "min_nodes": {"type": "integer"}, "min_zones": {"type": "integer"},
              "min_arrows": {"type": "integer"}, "min_decisions": {"type": "integer"}, "min_contrast": {"type": "number"},
              "connect_tolerance": {"type": "number"}, "ignore_layers": {"type": "array", "items": {"type": "string"}}}},
              "attach": {"type": "integer", "minimum": 0, "maximum": 8, "description": "how many finding crops to return as images (default 4)"}}, ["doc"]),
          read_only=True)
def image_validate(args, ctx):
    doc = args["doc"]
    m = ENGINE.meta(doc)
    vdir = ENGINE.ddir(doc) / "validate" / f"rev{m['rev']:06d}-{int(time.time())}"
    vdir.mkdir(parents=True, exist_ok=True)
    insp = wcall(doc, "inspect", {})
    artwork = args["as"] == "artwork" if args.get("as") else not is_diagram(insp, args.get("expect") or {})
    alpha = wcall(doc, "layer_alpha", {"out_dir": str(vdir / "alpha"), "scale": 0.25})
    tf = wcall(doc, "text_fit", {})
    png = vdir / "full.png"
    wcall(doc, "export", {"path": str(png)})
    def refine(names, box, _n=[0]):
        """Re-measure an overlap found at quarter scale on full-resolution alpha of just those two layers."""
        _n[0] += 1
        rdir = vdir / "refine" / str(_n[0])
        r = wcall(doc, "layer_alpha", {"out_dir": str(rdir), "scale": 1.0, "only": list(names)})
        x0, y0 = int(box[0]) - 8, int(box[1]) - 8
        x1, y1 = int(box[0] + box[2]) + 8, int(box[1] + box[3]) + 8
        masks = []
        for l in r["layers"]:
            a = imageqa.load_alpha(l["alpha"]) > 40
            m = imageqa.np.zeros((y1 - y0, x1 - x0), dtype=bool)
            ax, ay = l["ax"], l["ay"]
            hh, ww = a.shape
            sx0, sy0, sx1, sy1 = max(x0, ax), max(y0, ay), min(x1, ax + ww), min(y1, ay + hh)
            if sx1 > sx0 and sy1 > sy0:
                m[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = a[sy0 - ay:sy1 - ay, sx0 - ax:sx1 - ax]
            masks.append(m)
        return int((masks[0] & masks[1]).sum()) if len(masks) == 2 else None
    rep = imageqa.check(insp, alpha, tf, str(png), vdir / "evidence", expect={**(args.get("expect") or {}), "_refine": refine, "artwork": artwork})
    if artwork:
        return validate_artwork(doc, m, args, ctx, rep, insp, vdir, png)
    rep.update({"doc": doc, "rev": m["rev"], "full_png": str(png), "report": str(vdir / "report.json")})
    atomic_write_json(vdir / "report.json", rep)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "validate", {"expect": args.get("expect")}, None, sha256_file(png), m["rev"],
                                             "PASS" if rep["pass"] else "FAIL", 0, errors=rep["errors"]))
    imgs = []
    for f in [f for f in rep["findings"] if f.get("evidence")][: args.get("attach", 4)]:
        imgs.append(("image/png", Path(f["evidence"]).read_bytes()))
    lines = [f"{'PASS' if rep['pass'] else 'FAIL'}: {rep['errors']} errors, {rep['warnings']} warnings at rev {m['rev']} — stats {json.dumps(rep['stats'], ensure_ascii=False)}"]
    for f in rep["findings"][:30]:
        lines.append(f"- [{f['severity']}] {f['code']}: {f['message']}" + (f" (evidence {f['evidence']})" if f.get("evidence") else ""))
    lines.append(f"report {vdir / 'report.json'}")
    return Result("\n".join(lines), rep, imgs, meta=did(doc, f"checked: {rep['errors']} errors, {rep['warnings']} warnings"))


def unfinished(doc, path) -> str:
    """What is still to do on a painted copy that is being handed over: a model exported a statue at a third of its drawing and called it done (2026-12-26)."""
    ref = reference_of(doc)
    insp = wcall(doc, "inspect", {}) if ref is not None else None
    if ref is None or is_drawn(insp) or not any((l.get("meta") or {}).get("kind") == "paint" for l in insp["layers"]):
        return ""
    with brushwork.Image.open(path) as full:
        near = full.convert("RGB").resize(ref.size, brushwork.Image.Resampling.LANCZOS)
    small = [p.resize((round(p.width * min(1, 900 / max(p.size))), round(p.height * min(1, 900 / max(p.size)))), brushwork.Image.Resampling.LANCZOS) for p in (ref, near)]
    told = to_clear({"likeness": brushwork.likeness(array(small[0]), array(small[1])), "unclear": still_unclear(doc, brushwork.unclear(array(ref), array(near)))})
    return "\nNOT FINISHED, though the file is written. " + "\n".join(told) + " Then export again." if told else ""


def is_diagram(insp, expect) -> bool:
    """Something is connected, labelled or counted; otherwise the shapes are a picture's."""
    metas = [l.get("meta") or {} for l in insp["layers"]]
    if any(m.get("kind") == "paint" for m in metas):
        return False
    return (any(expect.get(k) for k in ("min_nodes", "min_zones", "min_arrows", "min_decisions")) or any(m.get("from") or m.get("to") or m.get("role") for m in metas)
            or any(m.get("kind") == "arrow" for m in metas) or any(l["kind"] == "text" for l in insp["layers"]) and any(m.get("kind") == "rect" for m in metas))


def validate_artwork(doc, m, args, ctx, rep, insp, vdir, png):
    """Defects are listed; whether the picture is good is for eyes, so it comes with the answer, beside its reference."""
    full = brushwork.Image.open(png).convert("RGB")
    ref = reference_of(doc)
    k = min(1.0, 900 / max(full.size))
    small = full.resize((round(full.width * k), round(full.height * k)), brushwork.Image.Resampling.LANCZOS)
    panels, lines = [(f"rev {m['rev']}", small)], []
    if ref is not None:
        then = ref.resize(small.size, brushwork.Image.Resampling.LANCZOS)
        drawn = is_drawn(insp)
        rep["likeness"] = round(brushwork.likeness(array(then), array(small), drawn), 1)
        rep["differences"] = brushwork.differences(array(then), array(small), drawn=drawn)
        panels.insert(0, ("reference", then))
        near = full.resize(ref.size, brushwork.Image.Resampling.LANCZOS) if full.size != ref.size else full
        rep["unclear"] = still_unclear(doc, brushwork.unclear(array(ref), array(near), drawn=drawn)) if not drawn else []
        lines = to_clear(rep) + [f"likeness to the reference {rep['likeness']} of 100"] + [f"- {d['where']} {d['area']}: {d['say']}" for d in rep["differences"]]
    look = vdir / "look.png"
    brushwork.side_by_side(panels).save(look)
    painted_ = [l for l in insp["layers"] if (l.get("meta") or {}).get("kind") == "paint"]
    rep.update({"as": "artwork", "doc": doc, "rev": m["rev"], "full_png": str(png), "report": str(vdir / "report.json"),
                "strokes": sum(int(l["meta"].get("strokes") or 0) for l in painted_)})
    atomic_write_json(vdir / "report.json", rep)
    ENGINE.ledger(doc).append(ENGINE._record(ctx, doc, "validate", {"as": "artwork"}, None, sha256_file(png), m["rev"], "PASS" if rep["pass"] else "FAIL", 0, errors=rep["errors"]))
    head = ("NOT FINISHED: " if ref is not None and to_clear(rep) else "") + (f"{'no defects' if rep['pass'] else str(rep['errors']) + ' defects'} at rev {m['rev']} ({len(insp['layers'])} layers, {rep['strokes']} brush strokes). "
            "This does not say that the picture is good. Judge the picture below as the user will: is every thing recognisable, do forms and distances "
            "hold together, is anything stiff, empty or out of place? Correct that before you call it finished, and tell the user honestly what is weak.")
    return Result("\n".join([head, *lines, *(f"- [{f['severity']}] {f['code']}: {f['message']}" for f in rep["findings"][:20]), f"report {vdir / 'report.json'}"]),
                  rep, [("image/png", look.read_bytes())], meta=did(doc, "looked it over: " + head.split(" at rev")[0]))


def main():
    srv.on_close(SESS.close_all)
    srv.serve()


if __name__ == "__main__":
    main()
