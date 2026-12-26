"""A keyframed pan survives a split (real render, bundled melt): the second piece keeps moving and continues from where
the first piece stopped. 2026-11-08: the second piece kept the original filter in-point and showed a frozen picture.
Run in a PID namespace."""
import json, os, subprocess, sys, tempfile
from pathlib import Path
import numpy as np
from PIL import Image
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from mcp_client import McpClient  # noqa: E402

W = Path(os.path.expanduser("~/opencode/work/2026-11-08-self-extending-media-9e2f98"))
work = tempfile.mkdtemp(dir=W / "tmp")
img = W / "deliverables/gimp/workflow-final.png"
env = {**os.environ, "OPENCODE_CAP_STATE": work + "/state", "OPENCODE_CAP_ROOTS": json.dumps([work, str(W / "deliverables")]), "PYTHONPATH": str(ROOT)}
c = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env=env)


def ok(r):
    assert not r.get("isError"), json.dumps(r)[:600]
    return r.get("structuredContent") or {}


ok(c.call("video_project_create", {"doc": "s", "path": work + "/s.kdenlive"}))
ok(c.call("video_media_import", {"doc": "s", "path": str(img), "name": "img", "duration": 4}))
ok(c.call("video_clip_insert", {"doc": "s", "clip": "img", "track": "V1", "at": 0}))
ok(c.call("video_effect_apply", {"doc": "s", "effect": "pan_zoom", "track": "V1", "at": 0.5,
                                 "params": {"transition.rect": [[0, "0% 0% 100% 100%", ""], [119, "-100% -100% 300% 300%", ""]]}}))
ok(c.call("video_clip_split", {"doc": "s", "track": "V1", "at": 2.0}))
# what the model then did: new clip-relative keyframes on the second piece (frames 0..59 of that piece)
ok(c.call("video_keyframe_edit", {"doc": "s", "track": "V1", "at": 2.5, "effect": "pan_zoom", "param": "transition.rect",
                                  "keyframes": [[0, "-50% -50% 200% 200%", ""], [59, "-150% -150% 400% 400%", ""]]}))
prev = ok(c.call("video_preview_render", {"doc": "s", "height": 360}))["preview"]
c.close()


def frame(t):
    out = Path(work) / f"f{t}.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", prev, "-frames:v", "1", str(out)], check=True)
    return np.asarray(Image.open(out).convert("L"), dtype=np.float32)


f = {t: frame(t) for t in (1.9, 2.05, 2.5, 3.0, 3.8)}
d = lambda a, b: float(np.abs(f[a] - f[b]).mean())
print("change 2.05->3.8", round(d(2.05, 3.8), 2), "| step across the cut 1.9->2.05", round(d(1.9, 2.05), 2), "| step 2.5->3.0", round(d(2.5, 3.0), 2))
assert d(2.05, 3.8) > 5, "second piece does not move"
assert d(2.5, 3.0) > 3, "second piece frozen between 2.5 and 3.0 s"
print("OK")
