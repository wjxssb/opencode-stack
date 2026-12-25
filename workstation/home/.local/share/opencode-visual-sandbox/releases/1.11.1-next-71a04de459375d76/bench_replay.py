"""Measure the session recording (run on a private X server, e.g. in the bench jail; prints one JSON):

  text     what the recording loses of text against the raw screen: OCR word accuracy and PSNR per font size,
           contrast and script, for the recorder's settings and the settings before replay (crf 26, 4:2:0)
  flashes  how many short flashes (40-300 ms) the recording and dynamics.events find, and how far off in time
  cost     the recorder's CPU (s of CPU per s) and bytes per minute on a still and on a changing screen

DISPLAY must name a private X server of SIZE (default 1600x1000)."""
import json, os, random, subprocess, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import dynamics, replay, watch
from PIL import Image, ImageDraw, ImageFont

W, H = (int(v) for v in os.environ.get("SIZE", "1600x1000").split("x"))
DISP = os.environ["DISPLAY"].lstrip(":").split(".")[0]
LATIN = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
CJK = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
WORDS = ("order invoice submit cancel export layer render shader timeline keyframe volume balance account window "
         "settings network gateway profile session preview message upload channel filter column").split()
HANZI = "设置窗口导出图层渲染时间轴关键帧音量提交取消网络会话预览消息上传频道筛选"

from Xlib import X, display as xdisplay
D = xdisplay.Display(f":{DISP}")
ROOT = D.screen().root
GC = ROOT.create_gc()


def show(image):
    """Put a picture on the root window (the whole screen)."""
    data = image.convert("RGB").tobytes("raw", "BGRX")
    step = max(1, 200000 // (W * 4))     # one X request carries at most 256 KiB
    for y in range(0, H, step):
        h = min(step, H - y)
        ROOT.put_image(GC, 0, y, W, h, X.ZPixmap, 24, 0, data[y * W * 4:(y + h) * W * 4])
    D.sync()


def rect(color, box):
    GC.change(foreground=(color[0] << 16) | (color[1] << 8) | color[2])
    ROOT.fill_rectangle(GC, box[0], box[1], box[2] - box[0], box[3] - box[1])
    D.sync()


def text_sheet(seed=3):
    rnd = random.Random(seed)
    im = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(im)
    rows, y = [], 10
    cases = [(s, (0, 0, 0), (255, 255, 255), "latin") for s in (9, 10, 11, 12, 14, 16, 20)] + \
            [(s, (136, 136, 136), (255, 255, 255), "latin-grey") for s in (10, 12, 14)] + \
            [(s, (37, 99, 235), (239, 246, 255), "latin-blue-on-blue") for s in (10, 12, 14)] + \
            [(s, (0, 0, 0), (255, 255, 255), "hanzi") for s in (11, 12, 14, 16)]
    for size, fg, bg, kind in cases:
        font = ImageFont.truetype(CJK if kind == "hanzi" else LATIN, size)
        if kind == "hanzi":
            words = ["".join(rnd.sample(HANZI, 2)) for _ in range(10)]
            line = " ".join(words)
        else:
            words = [rnd.choice(WORDS) for _ in range(10)]
            line = " ".join(words)
        h = int(size * 1.9) + 8
        d.rectangle([0, y, W, y + h], fill=bg)
        d.text((12, y + 4), line, fill=fg, font=font)
        rows.append({"size": size, "kind": kind, "box": [0, y, W, y + h], "words": words})
        y += h + 6
    return im, rows


def ocr_words(image, lang):
    with tempfile.NamedTemporaryFile(suffix=".png") as f:
        image.resize((image.width * 3, image.height * 3), Image.LANCZOS).save(f.name)   # tesseract wants ~30 px text
        out = subprocess.run(["tesseract", f.name, "-", "-l", lang, "--psm", "7"], capture_output=True, text=True).stdout
    return out.split()


def accuracy(expected, got, hanzi):
    if hanzi:
        exp, g = "".join(expected), "".join(got)
        return sum(1 for ch in exp if ch in g) / len(exp)
    pool = list(w.lower().strip(".,;:") for w in got)
    hit = 0
    for w in expected:
        if w in pool:
            hit += 1
            pool.remove(w)
    return hit / len(expected)


def psnr(a, b):
    import math
    from PIL import ImageChops, ImageStat
    d = ImageStat.Stat(ImageChops.difference(a.convert("RGB"), b.convert("RGB")).point(lambda v: v * v)).mean
    mse = sum(d) / 3
    return 99.0 if mse == 0 else round(10 * math.log10(255 ** 2 / mse), 2)


def record(seconds, crf, pix, out_dir, during=None, fps=None, decimate=None):
    """The recorder's own command line (watch.Roll) with a given quality, for `seconds`; returns segments, cpu."""
    fps = fps or int(os.environ.get("FPS", "12"))
    decimate = os.environ.get("DECIMATE") == "1" if decimate is None else decimate
    shape = (["-vf", f"mpdecimate=hi=128:lo=64:frac=0.01:max={max(1, fps // 4 - 1)}", "-fps_mode", "vfr", "-force_key_frames", "expr:gte(t,n_forced)"]
             if decimate else [])
    argv = [watch.FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "x11grab", "-draw_mouse", "0", "-framerate", str(fps),
            "-video_size", f"{W}x{H}", "-i", f":{DISP}.0+0,0", *shape, "-c:v", "libx264", "-preset", "ultrafast", "-tune",
            "zerolatency", "-crf", str(crf), "-g", str(fps if not decimate else fps * 4), "-pix_fmt", pix, "-threads", "2", "-f", "segment",
            "-segment_time", "1", "-segment_format", "mpegts", "-reset_timestamps", "0", "-muxdelay", "0",
            "-muxpreload", "0", os.path.join(out_dir, "seg-%06d.ts")]
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    began = time.time()
    while not os.path.exists(os.path.join(out_dir, "seg-000000.ts")) and time.time() - began < 5:
        time.sleep(0.01)
    t0 = time.time()
    if during:
        during(seconds)
    else:
        time.sleep(seconds)
    with open(f"/proc/{p.pid}/stat") as f:
        st = f.read().split(")")[-1].split()
    cpu = (int(st[11]) + int(st[12])) / os.sysconf("SC_CLK_TCK")
    p.send_signal(2)
    p.wait(timeout=10)
    segs = sorted(os.path.join(out_dir, n) for n in os.listdir(out_dir) if n.startswith("seg-"))
    return segs, cpu / max(1e-6, time.time() - began), t0


def measure_text():
    sheet, rows = text_sheet()
    show(sheet)
    time.sleep(0.3)
    out = {}
    for name, crf, pix in (("raw", None, None), ("before (crf 26, 4:2:0)", 26, "yuv420p"),
                           ("replay (crf 20, 4:4:4)", 20, "yuv444p")):
        if crf is None:
            raw = ROOT.get_image(0, 0, W, H, X.ZPixmap, 0xFFFFFFFF)
            frame = Image.frombytes("RGB", (W, H), raw.data, "raw", "BGRX")
        else:
            d = tempfile.mkdtemp()
            segs, _, _ = record(2.5, crf, pix, d)
            png = replay.frame_at(segs[:-1], 1.5)
            frame = Image.open(__import__("io").BytesIO(png)).convert("RGB")
        res = []
        for r in rows:
            crop = frame.crop(tuple(r["box"]))
            hanzi = r["kind"] == "hanzi"
            res.append({"kind": r["kind"], "size": r["size"],
                        "ocr": round(accuracy(r["words"], ocr_words(crop, "chi_sim" if hanzi else "eng"), hanzi), 2),
                        "psnr": psnr(crop, sheet.crop(tuple(r["box"])))})
        out[name] = res
    return out


def measure_flashes(durations=tuple(int(v) for v in os.environ.get("FLASHES", "40,60,83,100,150,200,300").split(",")), each=8, seed=5):
    rnd = random.Random(seed)
    bg = Image.new("RGB", (W, H), (241, 245, 249))
    show(bg)
    marks = []

    def act(seconds):
        time.sleep(1.0)
        plan = [d for d in durations for _ in range(each)]
        rnd.shuffle(plan)
        for ms in plan:
            x, y = rnd.randrange(50, W - 450), rnd.randrange(50, H - 250)
            box = (x, y, x + 400, y + 200)
            rect((220, 38, 38), box)
            t = time.time()
            time.sleep(ms / 1000)
            rect((241, 245, 249), box)
            marks.append({"at": t, "ms": ms, "box": box, "real_ms": round((time.time() - t) * 1000)})
            time.sleep(0.6 + rnd.random() * 0.4)
        time.sleep(1.5)
    d = tempfile.mkdtemp()
    roll = type("R", (), {})()
    segs, cpu, t0 = record(0, 20, "yuv444p", d, during=act)
    pts = replay.probe_pts(segs)
    smalls = replay.small_frames(segs, (W, H))
    # the clock as watch.Roll anchors it (a steady segment's file time) is replaced here by the first mark's
    # neighbourhood: this measures detection, the clock is measured by the replay calibration
    n = min(len(pts), len(smalls))
    found = {ms: 0 for ms in durations}
    errs = []
    # place frames: epoch of frame i = t0 + pts_i - pts_0 (rough); then align by the median offset of detections
    ep = [t0 + p - pts[0] for p in pts[:n]]
    s = dynamics.events(smalls[:n], ep, (W, H), ep[0])
    evs = [(ep[0] + e["from_s"], ep[0] + e["to_s"], e["region"]) for e in s["events"]]
    # events() keeps 6 at most: read every flash in its own window
    det = []
    for m in marks:
        before = max([i for i in range(n) if ep[i] <= m["at"] - 0.2] or [0])   # the screen before (a repeat is dropped)
        idx = [i for i in range(before, n) if ep[i] <= m["at"] + 1.0]
        if len(idx) < 3:
            continue
        sub = dynamics.events([smalls[i] for i in idx], [ep[i] for i in idx], (W, H), m["at"])
        hit = [e for e in sub["events"] if abs(e["region"][0] - m["box"][0]) < 80 and abs(e["region"][1] - m["box"][1]) < 80]
        if hit:
            found[m["ms"]] += 1
            errs.append(hit[0]["from_s"])
        det.append(bool(hit))
    return {"per_duration": {f"{ms} ms": f"{found[ms]}/{each}" for ms in durations},
            "found": sum(found.values()), "of": len(marks), "from_s_median": sorted(errs)[len(errs) // 2] if errs else None,
            "frame_period_ms": round(1000 / int(os.environ.get("FPS", "12"))), "note": "a flash shorter than a frame period is found only when a grab falls inside it"}


def measure_cost():
    out = {}
    show(Image.new("RGB", (W, H), (241, 245, 249)))
    d = tempfile.mkdtemp()
    segs, cpu, _ = record(20, 20, "yuv444p", d)
    out["still"] = {"cpu_per_s": round(cpu, 3), "mb_per_min": round(sum(os.path.getsize(s) for s in segs) / 1e6 * 60 / 20, 2)}
    sheet, _ = text_sheet()

    def scroll(seconds):
        t = time.time()
        k = 0
        while time.time() - t < 20:
            show(sheet.transform(sheet.size, Image.AFFINE, (1, 0, 0, 0, 1, (k * 7) % 400)))
            k += 1
            time.sleep(0.05)
    d = tempfile.mkdtemp()
    segs, cpu, _ = record(0, 20, "yuv444p", d, during=scroll)
    out["scrolling text"] = {"cpu_per_s": round(cpu, 3), "mb_per_min": round(sum(os.path.getsize(s) for s in segs) / 1e6 * 60 / 20, 2)}
    return out


if __name__ == "__main__":
    which = sys.argv[1:] or ["text", "flashes", "cost"]
    res = {"size": [W, H]}
    for w in which:
        res[w] = {"text": measure_text, "flashes": measure_flashes, "cost": measure_cost}[w]()
    print(json.dumps(res, ensure_ascii=False))
