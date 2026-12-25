"""A Kdenlive capability server that replaces another (version swap, restart) serves the documents it manages from
their committed revision without video_project_open; a file changed while no server held it is left for an explicit
open, which keeps the change as an external-edit revision (who made it is unknown). Run in a PID namespace (it starts server processes)."""
import json, os, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
from mcp_client import McpClient  # noqa: E402

work = tempfile.mkdtemp(dir=os.path.expanduser("~/opencode/work/2026-11-08-self-extending-media-9e2f98/tmp"))
env = {**os.environ, "OPENCODE_CAP_STATE": work + "/state", "OPENCODE_CAP_ROOTS": json.dumps([work]), "PYTHONPATH": str(ROOT)}
argv = [sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")]


def ok(r):
    assert not r.get("isError"), json.dumps(r)[:400]
    return r


c = McpClient(argv, env=env)
ok(c.call("video_project_create", {"doc": "d", "path": work + "/d.kdenlive"}))
ok(c.call("video_media_import", {"doc": "d", "color": "#203040", "duration": 2, "name": "bg"}))
c.close()

c = McpClient(argv, env=env)  # the swap
ok(c.call("video_project_inspect", {"doc": "d"}))
ok(c.call("video_clip_insert", {"doc": "d", "clip": "bg", "track": "V1", "at": 0}))
c.close()

with open(work + "/d.kdenlive", "a") as f:  # someone edits the file while no server holds it
    f.write("<!-- edited -->\n")
c = McpClient(argv, env=env)
r = c.call("video_project_inspect", {"doc": "d"})
assert r.get("isError") and "DOC_NOT_OPEN" in json.dumps(r), json.dumps(r)[:300]
r = ok(c.call("video_project_open", {"doc": "d", "path": work + "/d.kdenlive"}))
h = ok(c.call("video_history", {"doc": "d"}))
assert "external_edit" in json.dumps(h) and "human_edit" not in json.dumps(h), json.dumps(h)[:400]  # nobody held the GUI
c.close()
print("OK")
