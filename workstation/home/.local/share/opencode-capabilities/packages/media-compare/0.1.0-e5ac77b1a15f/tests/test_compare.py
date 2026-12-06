#!/usr/bin/env python3
"""capkit.compare on synthetic media with known differences: identical inputs pass with high scores, every planted
difference fails with the right finding at the right place (region, time range, band), time offsets are recovered.

Runs on the host (PYTHONPATH = the capkernel source) inside a PID namespace, and as the capability's `tests.unit`
inside its sandbox, where it also leaves fixtures in the smoke root ({smoke}/fixtures) for the smoke cases that follow.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
try:
    from capkit import compare as C
except ImportError:  # in the source tree: capkernel/capabilities/media-compare/tests
    sys.path.insert(0, str(HERE.parents[2]))
    from capkit import compare as C
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

FF = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
FIX = Path(os.environ.get("MEDIA_COMPARE_FIXTURES") or tempfile.mkdtemp(prefix="media-compare-fix-"))
OUT = FIX / "out"
FIX.mkdir(parents=True, exist_ok=True)


def ff(*args, timeout=180):
    """ffmpeg with few threads: the sandbox's task limit (systemd TasksMax) counts threads, and x264 alone would start
    one and a half per core (2026-11-08: "Resource temporarily unavailable" in the capctl unit stage)."""
    args = [str(a) for a in args]
    r = subprocess.run([FF, "-v", "error", "-nostdin", "-y", "-filter_threads", "1", "-filter_complex_threads", "1", *args[:-1],
                        "-threads", "2", args[-1]], capture_output=True, text=True, timeout=timeout)
    assert r.returncode == 0, r.stderr[-800:]


# --- fixtures ------------------------------------------------------------------------------------------------------
def scene(w=640, h=400) -> Image.Image:
    im = Image.new("RGB", (w, h), (245, 245, 240))
    d = ImageDraw.Draw(im)
    d.rectangle([40, 40, 260, 180], fill=(40, 90, 200))
    d.ellipse([340, 60, 560, 280], fill=(220, 60, 50))
    d.polygon([(80, 360), (200, 220), (320, 360)], fill=(30, 160, 80))
    for x in range(380, 620, 12):
        d.line([x, 300, x + 20, 390], fill=(60, 60, 60), width=2)
    try:
        f = ImageFont.truetype(C.mediaqa.FONT, 40)
    except OSError:
        f = ImageFont.load_default()
    d.text((60, 90), "REF 42", fill=(255, 255, 255), font=f)
    return im


def outline(w=600, h=400, sx=1.0, sy=1.0, dx=0, dy=0, canvas=None) -> Image.Image:
    """A line drawing (an orbiter-like side view): black outline on white, no fill."""
    W, H = canvas or (w, h)
    im = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(im)
    cx, cy = W / 2 + dx, H / 2 + dy
    pts = [(-250, 10), (-200, -40), (150, -45), (230, -10), (250, 10), (230, 30), (-200, 40)]
    d.polygon([(cx + x * sx, cy + y * sy) for x, y in pts], outline=(0, 0, 0), width=3)
    d.polygon([(cx - 120 * sx, cy + 40 * sy), (cx + 40 * sx, cy + 40 * sy), (cx - 160 * sx, cy + 110 * sy)], outline=(0, 0, 0), width=3)
    return im


def image_fixtures():
    ref = scene()
    ref.save(FIX / "ref.png")
    ref.save(FIX / "ref_q92.jpg", quality=92)
    dark = scene()
    px = dark.load()
    for y in range(0, 200):
        for x in range(320, 640):
            r, g, b = px[x, y]
            px[x, y] = (int(r * 0.55), int(g * 0.55), int(b * 0.55))
    dark.save(FIX / "cand_dark_topright.png")
    tint = scene()
    px = tint.load()
    for y in range(200, 400):
        for x in range(0, 320):
            r, g, b = px[x, y]
            px[x, y] = (min(255, r + 60), max(0, g - 25), max(0, b - 25))
    tint.save(FIX / "cand_red_bottomleft.png")
    gone = scene()
    ImageDraw.Draw(gone).ellipse([340, 60, 560, 280], fill=(245, 245, 240))
    gone.save(FIX / "cand_no_circle.png")
    scene().resize((320, 200), Image.Resampling.LANCZOS).save(FIX / "cand_half.png")
    outline().save(FIX / "outline_ref.png")
    outline(sy=0.5).save(FIX / "outline_squashed.png")
    outline(sx=0.6, sy=0.6, dx=-60, dy=30, canvas=(800, 600)).save(FIX / "outline_moved.png")


def video_fixtures():
    s = "320x180"
    srcs = [f"testsrc2=s={s}:r=25:d=2", f"smptehdbars=s={s}:r=25:d=1.5", f"mandelbrot=s={s}:r=25:end_scale=0.3",
            f"rgbtestsrc=s={s}:r=25", f"testsrc=s={s}:r=25:d=2.5"]
    durs = [2, 1.5, 2, 2, 2.5]
    args = []
    for src, d in zip(srcs, durs):
        args += ["-f", "lavfi", "-t", d, "-i", src]
    args += ["-f", "lavfi", "-t", 10, "-i", "sine=f=440:r=48000,volume=0.3"]
    fc = "".join(f"[{i}:v]setsar=1,format=yuv420p[v{i}];" for i in range(5)) + "".join(f"[v{i}]" for i in range(5)) + "concat=n=5:v=1:a=0[v]"
    ff(*args, "-filter_complex", fc, "-map", "[v]", "-map", "5:a", "-c:v", "libx264", "-preset", "ultrafast", "-crf", 16, "-g", 25,
       "-c:a", "aac", "-b:a", "128k", "-shortest", FIX / "ref.mp4")
    ff("-i", FIX / "ref.mp4", "-c:v", "libx264", "-preset", "ultrafast", "-crf", 26, "-c:a", "copy", FIX / "cand_same.mp4")
    ff("-f", "lavfi", "-t", 1, "-i", f"color=black:s={s}:r=25", "-i", FIX / "ref.mp4", "-filter_complex",
       "[0:v]setsar=1,format=yuv420p[b];[b][1:v]concat=n=2:v=1:a=0[v];[1:a]adelay=1000:all=1[a]", "-map", "[v]", "-map", "[a]",
       "-c:v", "libx264", "-preset", "ultrafast", "-crf", 18, "-c:a", "aac", FIX / "cand_late1s.mp4")
    ff("-ss", 1.5, "-i", FIX / "ref.mp4", "-c:v", "libx264", "-preset", "ultrafast", "-crf", 18, "-c:a", "aac", FIX / "cand_trim1.5s.mp4")
    ff("-i", FIX / "ref.mp4", "-vf", "lutyuv=y=val*0.35:enable='between(t,4,6)'", "-c:v", "libx264", "-preset", "ultrafast", "-crf", 18,
       "-c:a", "copy", FIX / "cand_dark4-6.mp4")
    ff("-i", FIX / "ref.mp4", "-t", 9.3, "-c:v", "libx264", "-preset", "ultrafast", "-crf", 18, "-c:a", "aac", FIX / "cand_short.mp4")


BEAT = "0.5*sin(2*PI*1000*t)*exp(-30*mod(t,{p}))+0.25*sin(2*PI*60*t)+0.08*sin(2*PI*3000*t)"
ENV = "(0.75+0.25*sin(2*PI*0.13*t)*sin(2*PI*0.31*t+1))"


def audio_fixtures():
    def gen(name, period=0.5, af=None, d=12):
        expr = f"({BEAT.format(p=period)})*{ENV}"
        ff("-f", "lavfi", "-i", f"aevalsrc='{expr}':s=48000:d={d}", *(["-af", af] if af else []), "-ac", 2, FIX / name)
    gen("ref.wav")
    ff("-i", FIX / "ref.wav", "-c:a", "aac", "-b:a", "192k", FIX / "cand_aac.m4a")
    gen("cand_quiet6.wav", af="volume=-6dB")
    gen("cand_nobass.wav", af="highpass=f=250:poles=2,highpass=f=250:poles=2,highpass=f=250:poles=2")
    gen("cand_fast.wav", period=0.47)
    gen("cand_late.wav", af="adelay=750:all=1")
    gen("cand_dropout.wav", af="volume=enable='between(t,5,7)':volume=0")


REF_BRIEF = """# Poster brief

Deliverables:
- Export the poster as PNG at 1920x1080.
- The title must read "Night Market 2026".
- Include the venue address and the opening hours.
- Do not use red in the logo.
1. Provide a dark-mode variant of the poster.
2. 页脚需要包含主办方名称和联系电话。

The final file should be smaller than 5 MB. Thanks for your help with this.
"""
CAND_FULL = """Poster delivered as PNG, 1920x1080.
The title reads "Night Market 2026" in large letters.
The venue address and the opening hours are listed at the bottom.
The logo is teal and gold; no red is used anywhere in the logo.
A dark-mode variant of the poster is included.
页脚包含主办方名称和联系电话。
The final file is smaller than 5 MB (3.2 MB).
"""
CAND_GAPS = """Poster delivered as PNG at 1280x720.
The title reads "Night Market 2026" in large letters.
The logo uses red accents.
A dark-mode variant of the poster is included.
页脚包含主办方名称。
The final file is smaller than 5 MB (3.2 MB).
"""
EXPECTED = "Line one stays.\nThe second line is the same.\nThis third line will be changed.\nFourth line here.\n"
EXPECTED_CAND = "Line one stays.\nThe second line is the same.\nThis third line was edited by hand.\nFourth line here.\n"


# --- helpers -------------------------------------------------------------------------------------------------------
def sig(res):
    s = res["acceptance"][0]
    assert set(s) >= {"key", "pass", "summary", "measure", "modality", "findings"}, s.keys()
    assert len(s["findings"]) <= 8
    for f in s["findings"]:
        assert set(f) == {"where", "what", "severity", "measure"}, f
        assert f["severity"] in ("error", "warning", "info")
    for k in ("diff", "reference", "evidence"):
        for p in (s.get(k) or {}).get("media", []):
            assert os.path.isabs(p) and os.path.isfile(p), p
    return s


def box_of(where):
    m = re.search(r"x (\d+)–(\d+), y (\d+)–(\d+)", where)
    return tuple(map(int, m.groups())) if m else None


def overlaps(b, x0, x1, y0, y1, need=0.3):
    if not b:
        return False
    ix = max(0, min(b[1], x1) - max(b[0], x0))
    iy = max(0, min(b[3], y1) - max(b[2], y0))
    return ix * iy >= need * (x1 - x0) * (y1 - y0) and ix * iy >= 0.3 * (b[1] - b[0]) * (b[3] - b[2])


def span_of(where):
    m = re.match(r"(?:audio )?(\d+(?:\.\d+)?)–(\d+(?:\.\d+)?) s", where)
    return (float(m.group(1)), float(m.group(2))) if m else None


def img(a, b, **kw):
    return C.compare_image(str(FIX / a), str(FIX / b), OUT, **kw)


# --- image ---------------------------------------------------------------------------------------------------------
def test_image_identical():
    r = img("ref.png", "ref.png", allow_reference_material=True)
    s = sig(r)
    assert r["pass"] is True and r["metrics"]["ssim"] > 0.999 and r["metrics"]["edge_f1"] > 0.99, r["summary"]
    assert s["key"] == "media_compare:image:ref.png" and s["measure"]["comparator"] == ">="
    assert s["state"].startswith("sha256:") and s["reference"]["media"] == [str(FIX / "ref.png")]
    assert Image.open(s["diff"]["media"][0]).size[0] <= 1600
    r = img("ref.png", "ref_q92.jpg", key="ref:abc123")
    assert r["pass"] is True and r["metrics"]["ssim"] > 0.95, r["summary"]
    assert r["acceptance"][0]["key"] == "ref:abc123"


def test_image_darker_region():
    r = img("ref.png", "cand_dark_topright.png", threshold=0.95)
    s = sig(r)
    assert r["pass"] is False, r["summary"]
    regions = [f for f in s["findings"] if box_of(f["where"])]
    assert regions and "darker" in regions[0]["what"], regions
    assert overlaps(box_of(regions[0]["where"]), 320, 640, 0, 200), regions[0]
    assert "top-right" in regions[0]["where"], regions[0]


def test_image_colour_shift():
    r = img("ref.png", "cand_red_bottomleft.png", threshold=0.95)
    regions = [f for f in sig(r)["findings"] if box_of(f["where"])]
    assert regions and "redder" in regions[0]["what"], regions
    assert overlaps(box_of(regions[0]["where"]), 0, 320, 200, 400), regions[0]


def test_image_missing_structure():
    r = img("ref.png", "cand_no_circle.png")
    s = sig(r)
    assert r["metrics"]["edge_recall"] < 0.9, r["metrics"]
    regions = [f for f in s["findings"] if box_of(f["where"])]
    hit = [f for f in regions if "missing structure" in f["what"] and overlaps(box_of(f["where"]), 340, 560, 60, 280, need=0.2)]
    assert hit, regions


def test_image_resized_candidate():
    r = img("ref.png", "cand_half.png")
    s = sig(r)
    assert r["pass"] is True and r["metrics"]["ssim"] > 0.9, r["summary"]
    assert any("size 320x200" in f["what"] for f in s["findings"]), s["findings"]


def test_image_silhouette():
    r = img("outline_ref.png", "outline_squashed.png")
    s = sig(r)
    sil = r["metrics"]["silhouette"]
    assert sil and sil["iou"] < 0.7 and 0.4 < sil["height_ratio"] < 0.6 and 0.95 < sil["width_ratio"] < 1.05, sil
    f = [x for x in s["findings"] if x["where"].startswith("silhouette")]
    assert f and "0.5" in f[0]["what"] and "height" in f[0]["what"], f
    same = img("outline_ref.png", "outline_ref.png", allow_reference_material=True)
    assert same["metrics"]["silhouette"]["iou"] > 0.99
    # the shuttle case: high SSIM on a mostly-paper drawing must not pass a wrong shape
    assert s["pass"] is False and r["metrics"]["gates"]["shape"] is False, (s["pass"], r["metrics"]["gates"], r["metrics"]["ssim"])
    assert same["acceptance"][0]["pass"] is True if "acceptance" in same else sig(same)["pass"] is True


def test_image_align_content():
    plain = img("outline_ref.png", "outline_moved.png")
    aligned = img("outline_ref.png", "outline_moved.png", align="content")
    # a line drawing is mostly paper: SSIM stays high (0.91 measured) for a moved, shrunk outline, so the silhouette
    # and edge findings are what show it; pass follows the SSIM threshold
    assert plain["metrics"]["edge_f1"] < 0.5 and plain["metrics"]["silhouette"]["iou"] < 0.5, plain["summary"]
    assert any(f["where"].startswith("silhouette") and f["severity"] == "error" for f in plain["acceptance"][0]["findings"])
    assert aligned["pass"] is True and aligned["metrics"]["silhouette"]["iou"] > 0.85, aligned["summary"]
    assert aligned["metrics"]["ssim"] > plain["metrics"]["ssim"] and aligned["metrics"]["edge_f1"] > 0.8, aligned["summary"]
    assert aligned["metrics"]["content_bbox"]["scale_x"] > 1.5, aligned["metrics"]["content_bbox"]


def test_image_region():
    r = img("ref.png", "cand_dark_topright.png", region={"x": 0, "y": 200, "w": 320, "h": 200}, source=str(FIX / "cand_dark_topright.png"))
    assert r["pass"] is True and r["metrics"]["ssim"] > 0.99, r["summary"]
    r = img("ref.png", "cand_dark_topright.png", region={"x": 320, "y": 0, "w": 320, "h": 200}, threshold=0.95)
    regions = [f for f in sig(r)["findings"] if box_of(f["where"])]
    assert r["pass"] is False and regions and box_of(regions[0]["where"])[0] >= 320, regions


def test_image_pasted():
    # 2026-11-08 live: a "fix" made of the reference's own material measured a perfect match
    r = img("ref.png", "ref.png")
    s = sig(r)
    assert r["pass"] is False and r["metrics"]["gates"]["independent"] is False and r["metrics"]["reference_pixel_share"] == 1.0, r["summary"]
    assert s["findings"][0]["severity"] == "error" and "pasted from the reference" in s["findings"][0]["what"], s["findings"][0]
    # a JPEG of the reference is not bit-exact, and a defective copy fixed from its source is the work's own
    assert img("ref.png", "ref_q92.jpg")["metrics"]["gates"]["independent"] is True
    r = img("ref.png", "cand_dark_topright.png", source=str(FIX / "cand_dark_topright.png"))
    assert r["metrics"]["gates"]["independent"] is True, r["metrics"]
    # a source that lacked the top-right, and a candidate that pastes it from the reference
    r = img("ref.png", "ref.png", source=str(FIX / "cand_dark_topright.png"))
    assert r["metrics"]["gates"]["independent"] is False, r["metrics"]
    r = img("ref.png", "ref.png", allow_reference_material=True)
    assert r["pass"] is True and "allowed by the call" in sig(r)["findings"][0]["what"], sig(r)["findings"]


def test_image_errors():
    for args, code in (((str(FIX / "nope.png"), str(FIX / "ref.png")), "FILE_NOT_FOUND"), (("ref.png", str(FIX / "ref.png")), "PATH_INVALID"),
                       (("https://example.com/a.png", str(FIX / "ref.png")), "PATH_INVALID"), ((str(FIX / "ref.wav"), str(FIX / "ref.png")), "UNREADABLE_MEDIA")):
        try:
            C.compare_image(*args, OUT)
        except C.ToolError as e:
            assert e.code == code, (args, e.code, e.message)
        else:
            raise AssertionError(f"{args} accepted")
    try:
        img("ref.png", "ref.png", region={"x": 600, "y": 0, "w": 100, "h": 100})
    except C.ToolError as e:
        assert e.code == "INVALID_ARGUMENT" and "640x400" in e.message
    else:
        raise AssertionError("region outside accepted")


# --- video ---------------------------------------------------------------------------------------------------------
def vid(b, **kw):
    return C.compare_video(str(FIX / "ref.mp4"), str(FIX / b), OUT, **kw)


def test_video_identical():
    r = vid("cand_same.mp4", allow_reference_material=True)   # its audio is the reference's stream, copied
    s = sig(r)
    m = r["metrics"]
    assert r["pass"] is True and m["mean_aligned_ssim"] > 0.9 and abs(m["offset_s"]) < 0.1, r["summary"]
    assert m["cuts"]["agreement"] == 1.0 and len(m["cuts"]["reference"]) >= 3, m["cuts"]
    assert m["audio"] and m["audio"]["pass"] is True, m["audio"]
    assert not [f for f in s["findings"] if f["severity"] == "error"], s["findings"]
    assert Image.open(s["diff"]["media"][0]).size[0] <= 1600


def test_video_copied():
    ff("-i", FIX / "ref.mp4", "-c", "copy", FIX / "cand_remux.mkv")
    r = vid("cand_remux.mkv")
    assert r["pass"] is False and r["metrics"]["independent"] is False and r["metrics"]["reference_frame_share"] >= 0.9, r["summary"]
    assert "copied from the reference" in r["summary"], r["summary"]
    r = vid("cand_same.mp4")   # a re-encode moves the pixels
    assert r["metrics"]["independent"] is True, r["metrics"]["reference_frame_share"]


def test_video_offset_late():
    r = vid("cand_late1s.mp4")
    s = sig(r)
    m = r["metrics"]
    assert abs(m["offset_s"] - 1.0) <= 0.15, m["offset_s"]
    assert m["mean_aligned_ssim"] > 0.85, r["summary"]
    assert r["pass"] is False and m["duration_s"]["delta_pct"] > 5, r["summary"]  # 11 s vs 10 s
    assert any(f["where"].startswith("candidate 0.00–1.0") and "extra material" in f["what"] for f in s["findings"]), s["findings"]
    assert any("duration" in f["what"] and f["severity"] == "error" for f in s["findings"]), s["findings"]
    assert abs(m["audio"]["offset_s"] - 1.0) <= 0.05, m["audio"]


def test_video_offset_trimmed():
    r = vid("cand_trim1.5s.mp4")
    m = r["metrics"]
    assert abs(m["offset_s"] + 1.5) <= 0.15, m["offset_s"]
    assert any(f["where"].startswith("0.00–1.5") and "no counterpart" in f["what"] for f in sig(r)["findings"]), r["acceptance"][0]["findings"]


def test_video_dark_segment():
    r = vid("cand_dark4-6.mp4")
    s = sig(r)
    spans = [(span_of(f["where"]), f) for f in s["findings"] if f["what"].startswith("candidate differs")]
    assert spans, s["findings"]
    (a, b), f = spans[0]
    assert abs(a - 4.0) <= 0.5 and abs(b - 6.0) <= 0.5, spans
    assert "darker" in f["what"], f
    assert r["metrics"]["mean_aligned_ssim"] < r["metrics"]["threshold"] or r["metrics"]["min_ssim"] < 0.6


def test_video_duration_rule():
    r = vid("cand_short.mp4")
    m = r["metrics"]
    assert r["pass"] is False and m["duration_s"]["delta_pct"] < -5, r["summary"]
    assert any("no counterpart" in f["what"] and f["where"].startswith("9.") for f in sig(r)["findings"]), r["acceptance"][0]["findings"]


def test_video_errors():
    try:
        C.compare_video(str(FIX / "ref.wav"), str(FIX / "ref.mp4"), OUT)
    except C.ToolError as e:
        assert e.code == "NO_VIDEO", e.code
    else:
        raise AssertionError("audio file accepted as video")


# --- audio ---------------------------------------------------------------------------------------------------------
def aud(b, **kw):
    return C.compare_audio(str(FIX / "ref.wav"), str(FIX / b), OUT, **kw)


def test_audio_identical():
    r = aud("cand_aac.m4a")
    s = sig(r)
    m = r["metrics"]
    assert r["pass"] is True, r["summary"]
    assert abs(m["lufs_delta"]) < 0.3 and m["band_distance_db"] < 1.0 and m["windows_differing"] == 0, m
    assert m["tempo_bpm"]["reference"] and abs(m["tempo_bpm"]["reference"] - 120) < 2.4, m["tempo_bpm"]
    assert abs(m["tempo_bpm"]["delta_pct"]) < 1, m["tempo_bpm"]
    assert Image.open(s["diff"]["media"][0]).size[0] <= 1600


def test_audio_copied():
    r = aud("cand_quiet6.wav")
    assert r["metrics"]["checks"]["independent"] is True, r["metrics"]   # a gain change is not a copy
    r = C.compare_audio(str(FIX / "ref.wav"), str(FIX / "ref.wav"), OUT)
    assert r["pass"] is False and r["metrics"]["checks"]["independent"] is False and r["metrics"]["reference_material_share"] == 1.0, r["summary"]
    # undoing the gain from the source is the work's own, though it lands within one level of the reference
    ff("-i", FIX / "cand_quiet6.wav", "-af", "volume=6dB", "-c:a", "pcm_s16le", FIX / "fixed_gain.wav")
    r = aud("fixed_gain.wav", source=str(FIX / "cand_quiet6.wav"))
    assert r["metrics"]["checks"]["independent"] is True, (r["metrics"]["reference_material_share"], r["summary"])
    # the source ends at 6 s; reference sound after that cannot come from it
    ff("-i", FIX / "cand_quiet6.wav", "-t", 6, "-af", "volume=6dB", "-c:a", "pcm_s16le", FIX / "src_short.wav")
    ff("-i", FIX / "cand_quiet6.wav", "-i", FIX / "ref.wav", "-filter_complex",
       "[0:a]atrim=0:6,volume=6dB[a];[1:a]atrim=6,asetpts=PTS-STARTPTS,volume=0.5dB[b];[a][b]concat=n=2:v=0:a=1", "-c:a", "pcm_s16le", FIX / "fixed_tail.wav")
    r = aud("fixed_tail.wav", source=str(FIX / "src_short.wav"))
    f = [x for x in sig(r)["findings"] if x["measure"]["metric"] == "reference_material_share"]
    assert r["metrics"]["checks"]["independent"] is False and f and "source does not have" in f[0]["what"], (r["summary"], f)
    r = C.compare_audio(str(FIX / "ref.wav"), str(FIX / "ref.wav"), OUT, allow_reference_material=True)
    assert r["pass"] is True, r["summary"]


def test_audio_loudness():
    r = aud("cand_quiet6.wav")
    s = sig(r)
    m = r["metrics"]
    assert r["pass"] is False and abs(m["lufs_delta"] + 6.0) < 0.3, m["lufs_delta"]
    assert m["band_distance_db"] < 1.0 and m["windows_differing"] == 0, m
    assert s["measure"]["metric"] == "lufs_delta"
    assert any(f["measure"]["metric"] == "lufs_delta" and "6.0 dB quieter" in f["what"] for f in s["findings"]), s["findings"]


def test_audio_bass_cut():
    r = aud("cand_nobass.wav")
    s = sig(r)
    m = r["metrics"]
    assert r["pass"] is False and m["band_distance_db"] > 3, m
    assert m["band_delta_db"]["63"] < -10, m["band_delta_db"]
    bass = [f for f in s["findings"] if "bass" in f["where"]]
    assert bass and bass[0]["measure"]["value"] < -8 and re.search(r"(31\.5|63)–\d+ Hz|63 Hz", bass[0]["where"]), bass
    assert not [f for f in s["findings"] if f["measure"]["metric"] == "band_delta_db" and f["measure"]["value"] > 0], s["findings"]  # nothing louder
    assert abs(m["band_delta_db"]["1000"]) < 1, m["band_delta_db"]
    assert abs(m["offset_s"]) < 0.01 and m["tempo_bpm"]["delta_pct"] == 0, m  # an EQ change does not move the alignment


def test_audio_tempo():
    r = aud("cand_fast.wav")
    m = r["metrics"]
    t = m["tempo_bpm"]
    assert t["reference"] and t["candidate"] and abs(t["delta_pct"] - (0.5 / 0.47 - 1) * 100) < 1.5, t
    assert r["pass"] is False and m["checks"]["tempo"] is False, m["checks"]
    assert any(f["measure"]["metric"] == "tempo_pct" for f in sig(r)["findings"])


def test_audio_offset():
    r = aud("cand_late.wav")
    m = r["metrics"]
    assert abs(m["offset_s"] - 0.75) <= 0.02, m["offset_s"]
    assert m["checks"]["lufs"] and m["checks"]["bands"] and m["checks"]["tempo"] and m["checks"]["windows"], m["checks"]


def test_audio_dropout():
    r = aud("cand_dropout.wav")
    s = sig(r)
    spans = [(span_of(f["where"]), f) for f in s["findings"] if span_of(f["where"])]
    assert spans, s["findings"]
    (a, b), f = spans[0]
    assert abs(a - 5) <= 1.0 and abs(b - 7) <= 1.0 and "silent" in f["what"], spans
    assert r["pass"] is False


def test_audio_tolerances():
    r = aud("cand_quiet6.wav", tolerances={"lufs_db": 7})
    assert r["metrics"]["checks"]["lufs"] is True and r["pass"] is True, r["summary"]
    try:
        aud("cand_quiet6.wav", tolerances={"loudness": 1})
    except C.ToolError as e:
        assert e.code == "INVALID_ARGUMENT"
    else:
        raise AssertionError("unknown tolerance accepted")
    try:
        C.compare_audio(str(FIX / "ref.png"), str(FIX / "ref.wav"), OUT)
    except C.ToolError as e:
        assert e.code in ("UNREADABLE_MEDIA", "NO_AUDIO"), e.code
    else:
        raise AssertionError("image accepted as audio")


# --- text ----------------------------------------------------------------------------------------------------------
def test_text_full():
    r = C.compare_text(REF_BRIEF, CAND_FULL, OUT)
    s = sig(r)
    m = r["metrics"]
    assert m["units"] >= 7 and m["method"] == "heuristic", m
    assert r["pass"] is True and m["coverage"] >= 0.9 and m["contradicted"] == 0, (r["summary"], s["findings"])
    assert "heuristic" in r["summary"] and s["key"].startswith("media_compare:text:inline-")


def test_text_gaps():
    r = C.compare_text(REF_BRIEF, CAND_GAPS, OUT, key="ref:brief1")
    s = sig(r)
    assert r["pass"] is False and s["key"] == "ref:brief1", r["summary"]
    by_line = {int(re.match(r"reference line (\d+)", f["where"]).group(1)): f for f in s["findings"] if f["where"].startswith("reference line")}
    lines = REF_BRIEF.splitlines()
    ln = lambda frag: next(i for i, x in enumerate(lines, 1) if frag in x)
    assert "1920x1080" in by_line[ln("1920x1080")]["what"], by_line            # key term absent
    assert by_line[ln("venue address")]["what"].startswith("missing"), by_line[ln("venue address")]
    red = by_line[ln("Do not use red")]
    assert red["what"].startswith("contradicted") and "candidate line 3" in red["where"], red
    assert by_line[ln("页脚")]["what"].startswith(("partial", "missing")), by_line.get(ln("页脚"))
    assert ln("dark-mode") not in by_line and ln("Night Market") not in by_line, by_line


def test_text_quoted():
    # requirements met by repeating them are not met
    r = C.compare_text(REF_BRIEF, "Done:\n" + REF_BRIEF, OUT)
    f = [x for x in sig(r)["findings"] if x["measure"]["metric"] == "reference_quote_share"]
    assert r["pass"] is False and r["metrics"]["independent"] is False and f and f[0]["severity"] == "error", (r["summary"], f)
    assert C.compare_text(REF_BRIEF, CAND_FULL, OUT)["metrics"]["independent"] is True
    r = C.compare_text(REF_BRIEF, REF_BRIEF, OUT, allow_reference_material=True)   # an expected text reproduced
    assert r["pass"] is True, r["summary"]


def test_text_files_and_diff():
    (FIX / "expected.txt").write_text(EXPECTED)
    (FIX / "got.txt").write_text(EXPECTED_CAND)
    r = C.compare_text(str(FIX / "expected.txt"), str(FIX / "got.txt"), OUT)
    s = sig(r)
    m = r["metrics"]
    assert m["mode"] == "expected text" and m["diff_stats"] == {"added_lines": 1, "removed_lines": 1, "hunks": 1}, m
    assert any(f["where"].startswith("reference lines 3–3") and "changed" in f["what"] for f in s["findings"]), s["findings"]
    assert s["key"] == "media_compare:text:expected.txt" and s["reference"]["media"] == [str(FIX / "expected.txt")]
    r = C.compare_text("# Heading only\n\n## Another", "anything", OUT)
    assert r["pass"] is None and r["metrics"]["units"] == 0, r["summary"]
    r = C.compare_text("- reply yes/no\n- no more than 3 pages", "We reply yes/no, in no more than 3 pages.", OUT)
    assert r["pass"] is True and r["metrics"]["contradicted"] == 0, r["summary"]  # "yes/no" is text, not a path nor a prohibition
    for bad, code in (("brief.md", "PATH_INVALID"), ("./notes/brief.txt", "PATH_INVALID"), ("https://x.org/brief.md", "PATH_INVALID"), (str(FIX / "missing.md"), "FILE_NOT_FOUND"),
                      (str(FIX / "ref.png"), "INVALID_ARGUMENT")):
        try:
            C.compare_text(bad, "x", OUT)
        except C.ToolError as e:
            assert e.code == code, (bad, e.code)
        else:
            raise AssertionError(f"{bad} accepted")


# --- runner --------------------------------------------------------------------------------------------------------
def smoke_root():
    for r in json.loads(os.environ.get("OPENCODE_CAP_ROOTS", "[]")):
        if r.rstrip("/").endswith("/smoke/media-compare"):
            return Path(r)
    return None


def main():
    t0 = time.time()
    image_fixtures()
    video_fixtures()
    audio_fixtures()
    print(f"fixtures in {FIX} ({time.time() - t0:.1f} s)", flush=True)
    only = sys.argv[1:]
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f) and (not only or any(o in n for o in only))]
    failed = 0
    for n, f in tests:
        t = time.time()
        try:
            f()
            print(f"ok   {n} ({time.time() - t:.1f} s)", flush=True)
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {n}\n{traceback.format_exc()}", flush=True)
    smoke = smoke_root()
    if smoke is not None and not failed:  # the smoke cases (capability.json) compare these
        dst = smoke / "fixtures"
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("ref.png", "cand_dark_topright.png", "ref.mp4", "cand_same.mp4", "ref.wav", "cand_quiet6.wav"):
            shutil.copyfile(FIX / name, dst / name)
        print(f"smoke fixtures in {dst}")
    print(f"{len(tests) - failed} passed, {failed} failed in {time.time() - t0:.1f} s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
