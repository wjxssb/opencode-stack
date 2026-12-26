"""Side effects under duplicate delivery, retry after a lost result, replay after restart and failure (audit 2026-11-12,
Phase 3.2 / 7.3). Fixtures only: every file is generated here, in a temporary folder.

  python3 -B test/test_side_effects.py [checkout] [--observe out.json]

With --observe it records what happens (used to compare the old kernel with the new one) instead of asserting.
Run in a PID namespace."""
import hashlib, json, os, sys, tempfile, time
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else Path(__file__).resolve().parents[1]
OBSERVE = sys.argv[sys.argv.index("--observe") + 1] if "--observe" in sys.argv else None
sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_client import McpClient  # noqa: E402
from PIL import Image  # noqa: E402

d = Path(tempfile.mkdtemp(prefix="side-effects-"))
work = d / "work"
work.mkdir()
fixture = work / "fixture.png"
Image.radial_gradient("L").convert("RGB").resize((64, 64)).save(fixture)
other = work / "other.png"
Image.new("RGB", (8, 8), (200, 10, 10)).save(other)
env = {"OPENCODE_CAP_ROOTS": json.dumps([str(work)]), "PYTHONPATH": str(ROOT), "OPENCODE_CAP_STATE": str(d / "state-g"), "OPENCODE_CAP_UNITS": "inline",
       "OPENCODE_GIMP_TEST_HEADLESS": "1"}
obs = {}


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest() if Path(p).exists() else None


def gimp():
    return McpClient([sys.executable, "-B", str(ROOT / "capabilities/gimp/server.py")], env=env)


def sc(r):
    return r.get("structuredContent") or {}


def code(r):
    return (sc(r).get("error") or {}).get("code") if r.get("isError") else None


g = gimp()
r = g.call("image_open", {"doc": "d", "path": str(fixture)})
assert not r.get("isError"), r
layer = sc(g.call("image_layers_list", {"doc": "d"})).get("layers", [{}])[0].get("name")
inv = {"doc": "d", "layer": layer, "op": "invert"}

# 1 duplicate delivery of an edit (same key, same arguments)
a = g.call("image_color_adjust", inv, key="k-edit-1")
b = g.call("image_color_adjust", inv, key="k-edit-1")
obs["edit_duplicate"] = {"first_rev": sc(a).get("rev"), "second_rev": sc(b).get("rev"), "second_replayed": bool(sc(b).get("idempotent_replay")),
                         "executed_twice": sc(b).get("rev") != sc(a).get("rev")}
# 2 the same key with other arguments
c = g.call("image_color_adjust", {**inv, "op": "desaturate"}, key="k-edit-1")
obs["edit_key_reused"] = {"error": code(c), "returned_first_result": bool(sc(c).get("idempotent_replay")), "rev": sc(c).get("rev")}
# 3 retry after restart (a new server process on the same state)
g.close()
g = gimp()
e = g.call("image_color_adjust", inv, key="k-edit-1")
obs["edit_after_restart"] = {"replayed": bool(sc(e).get("idempotent_replay")), "error": code(e), "rev": sc(e).get("rev")}
# 4 a crashed call: a RUNNING record from a dead process at the current revision
state = d / "state-g" / "idempotency"
rev_now = sc(g.call("image_history", {"doc": "d"})).get("rev")
key = "k-crashed"
rec = state / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")
real = json.loads((state / (hashlib.sha256(b"k-edit-1").hexdigest()[:32] + ".json")).read_text())  # same tool and arguments
rec.write_text(json.dumps({"key": key, "tool": real.get("tool", "color_adjust"), "args": real.get("args"), "state": "RUNNING",
                           "pid": 999999, "rev": rev_now, "ts": time.time()}))
f = g.call("image_color_adjust", inv, key=key)
obs["edit_after_crash_same_rev"] = {"error": code(f), "ran": not f.get("isError"), "rev_before": rev_now, "rev_after": sc(f).get("rev")}

# 4b undo delivered twice steps back once
u0 = sc(g.call("image_history", {"doc": "d"})).get("rev")
u1 = g.call("image_undo", {"doc": "d"}, key="k-undo-1")
u2 = g.call("image_undo", {"doc": "d"}, key="k-undo-1")
obs["undo_duplicate"] = {"rev_before": u0, "after_first": sc(u1).get("rev"), "after_second": sc(u2).get("rev"),
                         "second_replayed": bool(sc(u2).get("idempotent_replay"))}
assert not g.call("image_redo", {"doc": "d"}).get("isError")

# 5 export: duplicate delivery
out = work / "out.png"
x1 = g.call("image_export", {"doc": "d", "path": str(out)}, key="k-export-1")
m1 = out.stat().st_mtime_ns if out.exists() else None
time.sleep(1.1)
x2 = g.call("image_export", {"doc": "d", "path": str(out)}, key="k-export-1")
m2 = out.stat().st_mtime_ns if out.exists() else None
obs["export_duplicate"] = {"first_ok": not x1.get("isError"), "second_replayed": bool(sc(x2).get("idempotent_replay")),
                           "file_written_twice": m1 != m2, "sha_matches_report": sha(out) == sc(x1).get("sha256")}
# 6 export over a file the tool did not write
before = sha(other)
y = g.call("image_export", {"doc": "d", "path": str(other)})
obs["export_over_foreign_file"] = {"error": code(y), "file_unchanged": sha(other) == before}
z = g.call("image_export", {"doc": "d", "path": str(other), "overwrite": True})
kept = sc(z).get("kept_at")
obs["export_overwrite_true"] = {"ok": not z.get("isError"), "replaced": sha(other) != before,
                                "old_kept": bool(kept) and sha(kept) == before}
# 7 a failing export over an existing file leaves it as it was and no part file behind
bad = work / "bad.xyz"
bad.write_bytes(b"keep me")
w = g.call("image_export", {"doc": "d", "path": str(bad), "overwrite": True})
obs["export_failure"] = {"error": bool(w.get("isError")), "file_unchanged": bad.read_bytes() == b"keep me",
                         "part_files_left": sorted(p.name for p in work.glob(".*part-*"))}
# 8 outside the work folder
outside = d / "outside.png"
v = g.call("image_export", {"doc": "d", "path": str(outside)})
obs["export_outside_work"] = {"error": code(v), "written": outside.exists()}
g.close()

# 9 Kdenlive: a render start delivered twice, and a render onto a file it did not write
k = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env={**env, "OPENCODE_CAP_STATE": str(d / "state-k")})
assert not k.call("video_project_create", {"doc": "v", "path": str(work / "v.kdenlive")}).get("isError")
assert not k.call("video_media_import", {"doc": "v", "path": str(fixture), "name": "img", "duration": 1}).get("isError")
assert not k.call("video_clip_insert", {"doc": "v", "clip": "img", "track": "V1", "at": 0}).get("isError")
mp4 = work / "v.mp4"
s1 = k.call("video_render", {"doc": "v", "op": "start", "output": str(mp4), "preset": "ultrafast", "wait": 300}, key="k-render-1")
s2 = k.call("video_render", {"doc": "v", "op": "start", "output": str(mp4), "preset": "ultrafast", "wait": 300}, key="k-render-1")
jobs = sc(k.call("video_render", {"doc": "v", "op": "list"})).get("jobs", [])
obs["render_duplicate"] = {"first_state": sc(s1).get("state"), "same_job": sc(s1).get("id") == sc(s2).get("id"),
                           "second_replayed": bool(sc(s2).get("idempotent_replay")), "jobs": len(jobs),
                           "output_sha_matches": sha(mp4) == ((sc(s1).get("result") or {}).get("sha256"))}
foreign = work / "foreign.mp4"
foreign.write_bytes(b"not a render")
s3 = k.call("video_render", {"doc": "v", "op": "start", "output": str(foreign), "preset": "ultrafast", "wait": 300})
obs["render_over_foreign_file"] = {"error": code(s3), "file_unchanged": foreign.read_bytes() == b"not a render"}
k.close()

text = json.dumps(obs, indent=1)
print(text)
if OBSERVE:
    Path(OBSERVE).write_text(text + "\n")
else:
    assert obs["edit_duplicate"]["second_replayed"] and not obs["edit_duplicate"]["executed_twice"], obs
    assert obs["edit_key_reused"]["error"] == "IDEMPOTENCY_KEY_REUSED" and not obs["edit_key_reused"]["returned_first_result"], obs
    assert obs["edit_after_restart"]["replayed"], obs
    assert obs["edit_after_crash_same_rev"]["ran"], obs
    assert obs["undo_duplicate"]["after_first"] == obs["undo_duplicate"]["after_second"] and obs["undo_duplicate"]["second_replayed"], obs
    assert obs["export_duplicate"]["second_replayed"] and not obs["export_duplicate"]["file_written_twice"], obs
    assert obs["export_duplicate"]["sha_matches_report"], obs
    assert obs["export_over_foreign_file"] == {"error": "OUTPUT_EXISTS", "file_unchanged": True}, obs
    assert obs["export_overwrite_true"] == {"ok": True, "replaced": True, "old_kept": True}, obs
    assert obs["export_failure"]["error"] and obs["export_failure"]["file_unchanged"] and not obs["export_failure"]["part_files_left"], obs
    assert obs["export_outside_work"]["error"] and not obs["export_outside_work"]["written"], obs
    assert obs["render_duplicate"]["same_job"] and obs["render_duplicate"]["second_replayed"] and obs["render_duplicate"]["jobs"] == 1, obs
    assert obs["render_duplicate"]["first_state"] == "DONE" and obs["render_duplicate"]["output_sha_matches"], obs
    assert obs["render_over_foreign_file"] == {"error": "OUTPUT_EXISTS", "file_unchanged": True}, obs
    print("OK")
