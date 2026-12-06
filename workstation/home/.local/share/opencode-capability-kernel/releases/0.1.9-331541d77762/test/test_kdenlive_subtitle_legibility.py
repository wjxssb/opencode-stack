"""video_validate's subtitle legibility check on real renders: white text with a transparent outline over a light
picture fails; the same text with an opaque black outline, or on a dark picture, passes. Run in a PID namespace."""
import json, os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from mcp_client import McpClient  # noqa: E402

W = Path(os.path.expanduser("~/opencode/work/2026-11-08-self-extending-media-9e2f98"))
work = tempfile.mkdtemp(dir=W / "tmp")
env = {**os.environ, "OPENCODE_CAP_STATE": work + "/state", "OPENCODE_CAP_ROOTS": json.dumps([work, str(W / "deliverables")]), "PYTHONPATH": str(ROOT)}
c = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env=env)


def ok(r):
    assert not r.get("isError"), json.dumps(r)[:500]
    return r.get("structuredContent") or {}


def case(name, bg, style, pan=False):
    ok(c.call("video_project_create", {"doc": name, "path": f"{work}/{name}.kdenlive"}))
    if pan:  # a moving shot: every pixel changes from frame to frame (the case that once gave a false SUBTITLE_ILLEGIBLE)
        ok(c.call("video_media_import", {"doc": name, "path": str(W / "deliverables/gimp/workflow-final.png"), "duration": 3, "name": "bg"}))
        ok(c.call("video_clip_insert", {"doc": name, "clip": "bg", "track": "V1", "at": 0}))
        ok(c.call("video_effect_apply", {"doc": name, "effect": "pan_zoom", "track": "V1", "at": 0.5,
                                         "params": {"transition.rect": [[0, "0% 0% 100% 100%", ""], [89, "-60% -60% 220% 220%", ""]]}}))
    else:
        ok(c.call("video_media_import", {"doc": name, "color": bg, "duration": 3, "name": "bg"}))
        ok(c.call("video_clip_insert", {"doc": name, "clip": "bg", "track": "V1", "at": 0}))
    ok(c.call("video_subtitle_add", {"doc": name, "events": [{"start": 0.5, "end": 2.5, "text": "字幕可读性 Legibility"}], "style": style}))
    # the synchronous preview (video_render starts a systemd unit, which a PID-namespaced test cannot reach)
    prev = ok(c.call("video_preview_render", {"doc": name, "height": 720}))["preview"]
    rep = ok(c.call("video_validate", {"doc": name, "video": prev}))
    codes = [f["code"] for f in rep["findings"] if f["code"].startswith("SUBTITLE")]
    print(name, codes)
    return codes


bad = case("light_noline", "#F4F6FA", {"color": "#FFFFFF", "outline_color": "#FF000000", "outline": 2, "size": 60})
good = case("light_outline", "#F4F6FA", {"color": "#FFFFFF", "outline_color": "#000000", "outline": 3, "size": 60})
dark = case("dark_noline", "#101418", {"color": "#FFFFFF", "outline_color": "#FF000000", "outline": 2, "size": 60})
boxed_pan = case("pan_boxed", None, {"color": "#FFFFFF", "outline_color": "#000000", "box": True, "outline": 4, "size": 60}, pan=True)
c.close()
assert any(x in ("SUBTITLE_ILLEGIBLE", "SUBTITLE_INVISIBLE") for x in bad), bad
assert not [x for x in good if x != "SUBTITLE_OVER_DETAIL"], good
assert not [x for x in dark if x != "SUBTITLE_OVER_DETAIL"], dark
assert not [x for x in boxed_pan if x not in ("SUBTITLE_OVER_DETAIL", "SUBTITLE_VIDEO_DIFFERS")], boxed_pan
print("OK")
