"""A known-content video for the visual chain's canary: what was drawn, where and when is returned and written to
OUT.truth.json. Used by the gateway's tests and by the live canary (look/moments against known content).

- codes: 6-character codes (no look-alike letters) at known boxes, font sizes 10..96 px, on a light card;
- marker: a red disc on a known path (coordinate and timing checks);
- flash: a green full-width bar for exactly 3 frames with a 1 kHz beep of the same length (fast events, AV sync);
- beeps: 440 Hz tones of 0.3 s at known times;
- clock: a frame counter "F#####" top left.
"""
import json, math, os, random, subprocess, wave
from PIL import Image, ImageDraw, ImageFont

ALPHA = "ACDEFHJKLMNPRTUVWXY34679"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"


def make(out, size=(3840, 2160), fps=30, seconds=20.0, seed=7, heights=(10, 14, 18, 24, 32, 48, 64, 96)):
    W, H = size
    rnd = random.Random(seed)
    heights = list(heights)
    codes, placed = [], []
    for i, h in enumerate(heights * 2):
        code = "".join(rnd.choice(ALPHA) for _ in range(6))
        font = ImageFont.truetype(FONT, h)
        bw, bh = font.getbbox(code)[2] + 2 * max(4, h // 4), int(h * 1.5) + 2 * max(4, h // 4)
        for _ in range(500):
            x, y = rnd.randrange(40, W - bw - 40), rnd.randrange(int(H * 0.12), H - bh - 40)
            if all(x + bw < px or px + pw < x or y + bh < py or py + ph < y for px, py, pw, ph in placed):
                break
        placed.append((x, y, bw, bh))
        codes.append({"code": code, "text_px": h, "box": [x, y, bw, bh], "box_fraction": [round(x / W, 5), round(y / H, 5), round(bw / W, 5), round(bh / H, 5)]})
    flash_t = round(rnd.uniform(seconds * 0.4, seconds * 0.7), 3)
    flash_f0 = int(round(flash_t * fps))
    beeps = sorted(round(rnd.uniform(1.0, seconds - 1.0), 2) for _ in range(4))


    def marker(t):
        return (int(W * (0.15 + 0.7 * (t / seconds))), int(H * (0.55 + 0.3 * math.sin(2 * math.pi * t / 7.0))))


    base = Image.new("RGB", (W, H), (36, 40, 48))
    d = ImageDraw.Draw(base)
    for c in codes:
        x, y, bw, bh = c["box"]
        d.rectangle((x, y, x + bw, y + bh), fill=(235, 235, 228))
        pad = max(4, c["text_px"] // 4)
        d.text((x + pad, y + pad), c["code"], font=ImageFont.truetype(FONT, c["text_px"]), fill=(15, 15, 15))
    clock_font = ImageFont.truetype(FONT, int(H * 0.06))
    n = int(round(seconds * fps))
    # sound first (the video encode reads it)
    rate = 48000
    samples = bytearray()
    for k in range(int(seconds * rate)):
        t = k / rate
        v = 0.0
        if any(b <= t < b + 0.3 for b in beeps):
            v += 0.4 * math.sin(2 * math.pi * 440 * t)
        if flash_f0 / fps <= t < (flash_f0 + 3) / fps:
            v += 0.5 * math.sin(2 * math.pi * 1000 * t)
        samples += int(max(-1, min(1, v)) * 32767).to_bytes(2, "little", signed=True)
    with wave.open(out + ".wav", "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(samples))
    ff = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(fps),
                           "-i", "-", "-i", out + ".wav", "-c:v", "libx264", "-preset", "medium", "-crf", "16", "-pix_fmt", "yuv420p",
                           "-c:a", "aac", "-b:a", "192k", "-shortest", out], stdin=subprocess.PIPE)
    track = []
    for f in range(n):
        t = f / fps
        im = base.copy()
        dd = ImageDraw.Draw(im)
        dd.rectangle((0, 0, int(W * 0.3), int(H * 0.09)), fill=(0, 0, 0))
        dd.text((int(W * 0.01), int(H * 0.01)), f"F{f:05d}", font=clock_font, fill=(255, 255, 255))
        mx, my = marker(t)
        r = int(H * 0.025)
        dd.ellipse((mx - r, my - r, mx + r, my + r), fill=(230, 30, 30))
        if f % fps == 0:
            track.append({"t": round(t, 3), "frame": f, "x": mx, "y": my})
        if flash_f0 <= f < flash_f0 + 3:
            dd.rectangle((0, int(H * 0.46), W, int(H * 0.54)), fill=(40, 220, 60))
        ff.stdin.write(im.tobytes())
    ff.stdin.close()
    if ff.wait() != 0:
        raise RuntimeError("ffmpeg failed")
    truth = {"size": [W, H], "fps": fps, "seconds": seconds, "frames": n, "seed": seed, "codes": codes,
             "flash": {"t": round(flash_f0 / fps, 4), "frames": [flash_f0, flash_f0 + 2], "seconds": 3 / fps, "box": [0, int(H * 0.46), W, int(H * 0.08)], "beep_hz": 1000},
             "beeps_440": beeps, "marker_every_second": track, "clock": "F<frame number> top left"}
    with open(out + ".truth.json", "w") as fh:
        json.dump(truth, fh, indent=1)
    os.unlink(out + ".wav")
    return truth


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("out"); ap.add_argument("--size", default="3840x2160"); ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--seconds", type=float, default=20.0); ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    t = make(a.out, tuple(map(int, a.size.split("x"))), a.fps, a.seconds, a.seed)
    print(json.dumps({"out": a.out, "codes": [(c["code"], c["text_px"]) for c in t["codes"]], "flash_t": t["flash"]["t"]}))
