"""Measured sound features on the workstation's CPU, at the file's own sample rate and channels.

These are measurements, not model opinions: loudness (EBU R128 by ffmpeg), tempo (onset autocorrelation), key (chroma
against Krumhansl-Kessler profiles), brightness (spectral centroid), stereo width (side/mid energy), dynamics. They go
to the model as context and to the timeline as ``measure`` entries, so "the chorus gets louder" can be checked.
"""
from __future__ import annotations

import json
import re
import subprocess

import numpy as np

from . import dsp

VERSION = "feat-2"  # bump when a measurement changes: kept measurements are keyed by it

KEYS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def decode(path, start=0.0, end=None, stream=0, max_rate=48000):
    """Float32 samples [n, channels] and the rate, at the source rate (capped at 48 kHz), all channels."""
    info = subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"a:{stream}", "-show_entries",
                           "stream=sample_rate,channels", "-of", "json", path], capture_output=True, text=True, timeout=60)
    s = (json.loads(info.stdout).get("streams") or [{}])[0]
    rate = min(int(s.get("sample_rate") or 48000), max_rate)
    ch = max(1, min(int(s.get("channels") or 2), 2))  # stereo image is what is measured; surround folds to two
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-i", path]
    if end is not None:
        args += ["-t", f"{end - start:.3f}"]
    args += ["-map", f"0:a:{stream}", "-ac", str(ch), "-ar", str(rate), "-f", "f32le", "-"]
    raw = subprocess.run(args, capture_output=True, timeout=1800).stdout
    x = np.frombuffer(raw, dtype=np.float32)
    return x.reshape(-1, ch), rate


def sound_events(path, start=0.0, end=None, stream=0, max_events=40):
    """Short sounds as the signal has them (12-09: the 9B put beeps at whole clip seconds and called 10.0-10.4 s silent,
    with a 1 kHz beep at 10.133 s). 10 ms RMS; an event is a run at least 15 dB over the span's quiet floor (its 10th
    percentile) and over -60 dBFS, joined across gaps under 60 ms; each with its times in the asset, peak and the
    strongest frequency."""
    x, rate = decode(path, start, end, stream)
    if not len(x):
        return {"events": [], "note": "no audio decoded"}
    mono = x.mean(axis=1)
    hop = max(1, rate // 100)
    n = len(mono) // hop
    if n < 3:
        return {"events": [], "note": "too short to measure"}
    rms = np.sqrt(np.mean(mono[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms + 1e-12)
    floor = float(np.percentile(db, 10))
    thr = max(floor + 15.0, -60.0)
    on = db > thr
    runs, i = [], 0
    while i < n:
        if on[i]:
            j = i
            while j < n and on[j]:
                j += 1
            if runs and i - runs[-1][1] < 6:
                runs[-1][1] = j
            else:
                runs.append([i, j])
            i = j
        else:
            i += 1
    events = []
    for a, b in runs[:max_events]:
        seg = mono[a * hop:b * hop]
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)))) if len(seg) > 8 else None
        hz = float(np.fft.rfftfreq(len(seg), 1.0 / rate)[int(np.argmax(spec[1:])) + 1]) if spec is not None and len(spec) > 2 else None
        # the tones inside, each with its own start and end (two sounds that overlap are one run of loudness)
        tones, w = {}, max(8, rate // 20)
        for k in range(0, max(1, len(seg) - w + 1), w // 2):
            part = seg[k:k + w]
            sp = np.abs(np.fft.rfft(part * np.hanning(len(part))))
            fr = np.fft.rfftfreq(len(part), 1.0 / rate)
            if len(sp) < 3 or sp[1:].max() <= 0:
                continue
            top = sp[1:].max()
            for idx in np.nonzero((sp[1:-1] >= 0.3 * top) & (sp[1:-1] >= sp[:-2]) & (sp[1:-1] >= sp[2:]))[0][:4]:
                f = int(round(fr[idx + 1] / 20.0) * 20)
                t = start + (a * hop + k) / rate
                key = next((g for g in tones if abs(g - f) <= 40), f)
                lo, hi = tones.get(key, (t, t))
                tones[key] = (min(lo, t), max(hi, t + len(part) / rate))
        events.append({"t0": round(start + a / 100, 3), "t1": round(start + b / 100, 3),
                       "peak_dbfs": round(float(db[a:b].max()), 1), **({"hz": round(hz)} if hz else {}),
                       **({"tones": [{"hz": f, "t0": round(lo, 2), "t1": round(hi, 2)} for f, (lo, hi) in sorted(tones.items(), key=lambda x: x[1][0])][:4]}
                          if len(tones) > 1 else {})})
    return {"events": events, "floor_dbfs": round(floor, 1), "threshold_dbfs": round(thr, 1),
            **({"more": len(runs) - max_events} if len(runs) > max_events else {})}


def loudness(path, start=0.0, end=None, stream=0):
    args = ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start:.3f}", "-i", path]
    if end is not None:
        args += ["-t", f"{end - start:.3f}"]
    args += ["-map", f"0:a:{stream}", "-af", "ebur128=peak=true", "-f", "null", "-"]
    err = subprocess.run(args, capture_output=True, text=True, timeout=1800).stderr
    tail = err[err.rfind("Summary:"):] if "Summary:" in err else ""
    def grab(label):
        m = re.search(label + r":\s+(-?[0-9.]+|-inf)", tail)
        return None if not m or m.group(1) == "-inf" else float(m.group(1))
    return {"integrated_lufs": grab("I"), "range_lu": grab("LRA"), "true_peak_dbfs": grab("Peak")}


def _frames(mono, n_fft, hop):
    n = 1 + max(0, (len(mono) - n_fft) // hop)
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n)[:, None]
    return mono[idx] * np.hanning(n_fft)[None, :].astype(np.float32)


def analyse(path, start=0.0, end=None, stream=0, step_s=10.0):
    x, rate = decode(path, start, end, stream)
    if len(x) < rate:
        return {"duration": len(x) / max(rate, 1), "note": "too short to measure"}
    mono = x.mean(axis=1)
    n_fft, hop = 4096, 1024
    spec = np.abs(np.fft.rfft(_frames(mono, n_fft, hop), axis=1)).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / rate)
    power = spec ** 2
    # onset strength: positive spectral flux on a log scale
    logs = np.log1p(spec)
    flux = np.maximum(0.0, np.diff(logs, axis=0)).sum(axis=1)
    flux = flux - flux.mean()
    fr = rate / hop
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    lo, hi = int(fr * 60 / 200), int(fr * 60 / 50)  # 50..200 BPM
    tempo = None
    if hi < len(ac) and hi > lo:
        lag = lo + int(np.argmax(ac[lo:hi]))
        tempo = round(60.0 * fr / lag, 1)
        strength = float(ac[lag] / (ac[0] + 1e-9))
    # chroma and key
    valid = (freqs > 55) & (freqs < 4200)
    pitch = np.round(12 * np.log2(freqs[valid] / 440.0) + 69).astype(int) % 12
    chroma = np.zeros(12)
    pv = np.log1p(spec[:, valid] / (spec.mean() + 1e-9)).sum(axis=0)  # compressed magnitudes: bass does not drown the rest
    for k in range(12):
        chroma[k] = pv[pitch == k].sum()
    chroma = chroma / (chroma.sum() + 1e-12)
    best = (-2.0, None)
    for k in range(12):
        for name, prof in (("major", MAJOR), ("minor", MINOR)):
            r = np.corrcoef(chroma, np.roll(prof, k))[0, 1]
            if r > best[0]:
                best = (r, f"{KEYS[k]} {name}")
    centroid = float((power * freqs[None, :]).sum() / (power.sum() + 1e-12))
    # stereo width: side energy over mid energy
    width = None
    if x.shape[1] == 2:
        mid, side = (x[:, 0] + x[:, 1]) / 2, (x[:, 0] - x[:, 1]) / 2
        width = round(float(np.sqrt((side ** 2).mean() / ((mid ** 2).mean() + 1e-12))), 3)
    # loudness contour (RMS dBFS per step) for "where it gets loud/quiet"
    step = int(step_s * rate)
    contour = []
    for i in range(0, len(mono), step):
        seg = mono[i:i + step]
        if len(seg) > rate // 2:
            contour.append(round(20 * np.log10(np.sqrt((seg ** 2).mean()) + 1e-9), 1))
    rms_db = np.array(contour) if contour else np.array([0.0])
    hf = float(power[:, freqs > 10000].sum() / (power.sum() + 1e-12))
    return {
        "duration": round(len(x) / rate, 2), "sample_rate": rate, "channels": int(x.shape[1]),
        "tempo_bpm": tempo, "tempo_confidence": round(strength, 3) if tempo else None,
        "key": best[1], "key_confidence": round(float(best[0]), 3),
        "spectral_centroid_hz": round(centroid, 1), "energy_above_10khz": round(hf, 4),
        "stereo_width": width, "rms_contour_db": [round(float(c), 1) for c in contour], "rms_step_s": step_s,
        "dynamic_spread_db": round(float(np.percentile(rms_db, 95) - np.percentile(rms_db, 5)), 1),
        "peak_dbfs": round(float(20 * np.log10(np.abs(x).max() + 1e-12)), 2),
        "method": "numpy STFT 4096/1024 at source rate; tempo = onset autocorrelation 50-200 BPM; key = Krumhansl-Kessler",
        **_evidence(x, rate),
    }


def _evidence(x, rate):
    """Deeper signal evidence (dsp.py): rhythm and meter, pitch, register balance, sections. A failure here leaves the
    basic measurements standing and says so."""
    try:
        return dsp.analyse(x, rate)
    except Exception as e:  # noqa: BLE001 - evidence is optional, the measurements above are not
        return {"evidence_error": repr(e)[:200]}
