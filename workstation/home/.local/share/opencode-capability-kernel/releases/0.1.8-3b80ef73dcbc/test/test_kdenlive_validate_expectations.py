"""video_validate holds a video to what the project says it should be: the caller's expect, a chosen profile, else the
video media the render shows; never silently to the unchosen 1920x1080 at 30 fps default (2026-11-11: 13 of 13
production verdicts were FAIL on that default). Refusals carry their fault and say whether a retry helps.
Run in a PID namespace."""
import json, os, subprocess, sys, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "test"), str(ROOT / "capabilities/kdenlive")]
from mcp_client import McpClient  # noqa: E402
import kdenlive_env as K  # noqa: E402

work = Path(tempfile.mkdtemp())
clip = work / "screen.mp4"   # a silent screen recording, as agents validate them: 320x200 at 12 fps
subprocess.run([K.bin("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x200:rate=12:duration=3",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True)
tone = work / "tone.wav"
subprocess.run([K.bin("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(tone)], check=True)
env = {**os.environ, "OPENCODE_CAP_STATE": str(work / "state"), "OPENCODE_CAP_ROOTS": json.dumps([str(work)]), "PYTHONPATH": str(ROOT)}
c = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env=env)


def ok(r):
    assert not r.get("isError"), json.dumps(r)[:600]
    return r.get("structuredContent") or {}


def validate(doc, **more):
    r = c.call("video_validate", {"doc": doc, "video": str(clip), "subtitle_check": False, **more})
    s = ok(r)
    return s, {f["code"]: f for f in s["findings"]}, r["content"][0]["text"]


# default profile, the recording only in the bin: held to the recording, not to 1920x1080 at 30
ok(c.call("video_project_create", {"doc": "d", "path": str(work / "d.kdenlive")}))
ok(c.call("video_media_import", {"doc": "d", "path": str(clip), "name": "rec"}))
s, f, text = validate("d")
assert s["pass"], s["findings"]
assert s["expectations"]["width"] == {"value": 320, "from": "bin_media"}, s["expectations"]
assert f["TIMELINE_EMPTY"]["severity"] == "warning" and "NO_AUDIO" not in f and "SPEC_ACODEC" not in f, f
assert "Expected: 320x200 at 12 fps from bin media" in text, text

# on the timeline: duration from the timeline, picture from the media there
ok(c.call("video_clip_insert", {"doc": "d", "clip": "rec", "track": "V1", "at": 0}))
s, f, _ = validate("d")
assert s["pass"] and "TIMELINE_EMPTY" not in f, s["findings"]
assert s["expectations"]["width"]["from"] == "timeline_media" and s["expectations"]["min_duration"]["from"] == "timeline", s["expectations"]

# the caller's expect wins, and a mismatch with it is an error that says so
s, f, _ = validate("d", expect={"width": 640, "audio_required": True, "colour": "red"})
assert not s["pass"] and f["SPEC_WIDTH"]["severity"] == "error" and f["SPEC_WIDTH"]["expected_from"] == "caller", f
assert f["NO_AUDIO"]["severity"] == "error" and f["EXPECT_IGNORED"]["severity"] == "warning" and "colour" in f["EXPECT_IGNORED"]["message"], f

# nothing in the project but the unchosen default: a mismatch is a warning marked default_expectation
ok(c.call("video_project_create", {"doc": "e", "path": str(work / "e.kdenlive")}))
s, f, _ = validate("e")
assert s["pass"], s["findings"]
assert f["SPEC_WIDTH"]["severity"] == "warning" and f["SPEC_WIDTH"]["cause"] == "default_expectation", f
assert s["expectations"]["fps"] == {"value": 30.0, "from": "project_default", "default": True}, s["expectations"]

# a profile someone chose is held to, even against the media
ok(c.call("video_project_create", {"doc": "g", "path": str(work / "g.kdenlive"), "width": 640, "height": 400, "fps_num": 12}))
ok(c.call("video_media_import", {"doc": "g", "path": str(clip), "name": "rec"}))
s, f, _ = validate("g")
assert not s["pass"] and f["SPEC_WIDTH"]["severity"] == "error" and f["SPEC_WIDTH"]["expected_from"] == "project_profile", f

# refusals: the caller's mistakes say so, with whether a retry helps
r = c.call("video_validate", {"doc": "d", "video": str(tone)})
assert r.get("isError") and r["structuredContent"]["error"]["code"] == "NO_VIDEO", r
assert r["structuredContent"]["error"]["fault"] == "caller" and r["structuredContent"]["error"]["retry"] == "no", r
assert r["content"][0]["text"].startswith("NO_VIDEO: ") and r["content"][0]["text"].endswith("Retrying unchanged fails the same way."), r
r = c.call("video_clip_insert", {"doc": "d", "clip": "nope", "track": "V1", "at": 9})
assert r.get("isError") and r["structuredContent"]["error"]["fault"] == "caller", r
c.close()
print("OK")
