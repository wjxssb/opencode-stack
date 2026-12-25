"""A clip file changed on disk after it was added: validate reports MEDIA_CHANGED, save refreshes the recorded size/hash
(Kdenlive otherwise asks a person to reload the clips when the project opens). Run in a PID namespace."""
import json, os, sys, tempfile
from pathlib import Path
from PIL import Image
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from mcp_client import McpClient  # noqa: E402

W = Path(os.path.expanduser("~/opencode/work/2026-11-08-self-extending-media-9e2f98"))
work = tempfile.mkdtemp(dir=W / "tmp")
img = Path(work) / "o.png"
Image.new("RGB", (64, 36), (200, 30, 30)).save(img)
env = {**os.environ, "OPENCODE_CAP_STATE": work + "/state", "OPENCODE_CAP_ROOTS": json.dumps([work]), "PYTHONPATH": str(ROOT)}
c = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env=env)


def ok(r):
    assert not r.get("isError"), json.dumps(r)[:500]
    return r.get("structuredContent") or {}


ok(c.call("video_project_create", {"doc": "m", "path": work + "/m.kdenlive"}))
ok(c.call("video_media_import", {"doc": "m", "path": str(img), "name": "o", "duration": 2}))
ok(c.call("video_clip_insert", {"doc": "m", "clip": "o", "track": "V1", "at": 0}))
Image.new("RGB", (64, 36), (30, 200, 30)).save(img)  # regenerated in place, as the round-5 overlays were
prev = ok(c.call("video_preview_render", {"doc": "m", "height": 360}))["preview"]
rep = ok(c.call("video_validate", {"doc": "m", "video": prev, "subtitle_check": False}))
assert any(f["code"] == "MEDIA_CHANGED" for f in rep["findings"]), rep["findings"]
s = ok(c.call("video_project_save", {"doc": "m"}))
assert s.get("media_refreshed") == ["o.png"], s
rep = ok(c.call("video_validate", {"doc": "m", "video": prev, "subtitle_check": False}))
assert not any(f["code"] == "MEDIA_CHANGED" for f in rep["findings"]), rep["findings"]
c.close()
print("OK")
