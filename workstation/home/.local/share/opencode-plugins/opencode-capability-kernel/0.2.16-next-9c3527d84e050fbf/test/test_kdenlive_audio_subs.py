"""Real render checks for kdenlive audio ducking and subtitle styles (bundled melt): the music is measurably lower
inside the duck span, and white subtitle text renders white. Run in a PID namespace."""
import json, os, subprocess, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test")); sys.path.insert(0, str(ROOT))
from mcp_client import McpClient  # noqa: E402
from capkit import mediaqa  # noqa: E402

W = Path(os.path.expanduser("~/opencode/work/2026-11-08-self-extending-media-9e2f98"))
work = tempfile.mkdtemp(dir=W / "tmp")
music = W / "deliverables/kdenlive/assets/music_bed.wav"
env = {**os.environ, "OPENCODE_CAP_STATE": work + "/state", "OPENCODE_CAP_ROOTS": json.dumps([work, str(W / "deliverables")]), "PYTHONPATH": str(ROOT)}
c = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env=env)


def ok(r):
    assert not r.get("isError"), json.dumps(r)[:500]
    return r.get("structuredContent") or {}


ok(c.call("video_project_create", {"doc": "a", "path": work + "/a.kdenlive"}))
ok(c.call("video_media_import", {"doc": "a", "color": "#000000", "duration": 8, "name": "bg"}))
ok(c.call("video_media_import", {"doc": "a", "path": str(music), "name": "music"}))
ok(c.call("video_clip_insert", {"doc": "a", "clip": "bg", "track": "V1", "at": 0}))
ok(c.call("video_clip_insert", {"doc": "a", "clip": "music", "track": "A1", "at": 0, "duration": 8}))
ok(c.call("video_audio_adjust", {"doc": "a", "track": "A1", "at": 1, "duck": {"spans": [[3, 5]], "db": -12, "ramp": 0.2}}))
ok(c.call("video_subtitle_add", {"doc": "a", "events": [{"start": 0.5, "end": 7.5, "text": "白色字幕 WHITE"}],
                                  "style": {"color": "#FFFFFF", "outline_color": "#000000", "size": 80, "box": False}}))
r = ok(c.call("video_preview_render", {"doc": "a", "start": 0, "end": 8, "height": 360}))
c.close()
mp4 = r["preview"]
a = mediaqa.analyze_audio(str(mp4))
per = a["rms_db_per_second"]
outside, inside = (per[1] + per[2] + per[6]) / 3, (per[3] + per[4]) / 2
print("rms per second", per, "outside", round(outside, 1), "inside", round(inside, 1))
assert outside - inside > 8, "duck not audible"
# subtitle pixels: the brightest text pixels on the black background are white, not tinted
fr = Path(work) / "f.png"
subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "4", "-i", str(mp4), "-frames:v", "1", str(fr)], check=True)
from PIL import Image  # noqa: E402
im = Image.open(fr).convert("RGB")
px = sorted(im.getdata(), key=sum)[-200:]
avg = [sum(p[i] for p in px) / len(px) for i in range(3)]
print("brightest subtitle pixels", [round(x) for x in avg])
assert min(avg) > 200 and max(avg) - min(avg) < 30, "subtitle text is not white"
print("OK")
