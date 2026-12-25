"""Signal evidence a perception model's hearing can be checked against (CPU, numpy only).

Everything here is a measurement with its uncertainty, never a label of what the music "is":
- rhythm: onset envelope, tempo candidates (the octave ambiguity is reported, not resolved by taste), local tempo over
  time, beat times (dynamic programming, Ellis 2007), and meter evidence: how strongly accents, bass onsets and
  harmonic changes repeat every 2, 3 or 4 beats.
- pitch: predominant f0 (YIN-style difference function) where the sound is periodic enough; range and centre as notes.
- timbre: energy share per register band, spectral flatness, harmonic vs percussive energy (median filtering),
  onset density. Registers are evidence about which instruments *could* be sounding, not instrument names.
- sections: boundaries where chroma, register balance and loudness change together (novelty on self-similarity),
  each section with its loudness, brightness and key estimate.

Confidence words are derived from margins between alternatives, so "unclear" is a legitimate answer.
"""
from __future__ import annotations

import numpy as np

KEYS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
BANDS = [("sub", 20, 60), ("bass", 60, 250), ("low_mid", 250, 500), ("mid", 500, 2000), ("high_mid", 2000, 4000),
         ("presence", 4000, 6000), ("brilliance", 6000, 20000)]
NOTE = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _word(margin, lo, hi):
    return "high" if margin >= hi else ("medium" if margin >= lo else "low")


def note_name(hz):
    if not hz or hz <= 0:
        return None
    m = int(round(12 * np.log2(hz / 440.0) + 69))
    return f"{NOTE[m % 12]}{m // 12 - 1}"


def _bandmatrix(freqs, n=48, lo=30.0, hi=16000.0):
    """Triangular log-frequency filters (n bands) as a (bins, n) matrix."""
    hi = min(hi, freqs[-1])
    edges = np.geomspace(lo, hi, n + 2)
    m = np.zeros((len(freqs), n), dtype=np.float32)
    for b in range(n):
        l, c, r = edges[b], edges[b + 1], edges[b + 2]
        up = (freqs - l) / (c - l)
        down = (r - freqs) / (r - c)
        m[:, b] = np.clip(np.minimum(up, down), 0, None)
    return m / (m.sum(axis=0, keepdims=True) + 1e-12)


def _smooth(x, w):
    if w <= 1:
        return x
    k = np.hanning(w + 2)[1:-1]
    return np.convolve(x, k / k.sum(), mode="same")


def onset_envelope(bandlog, fr):
    """Positive flux of log band energy, with the slow trend removed (so a crescendo is not an onset)."""
    flux = np.maximum(0.0, np.diff(bandlog, axis=0)).sum(axis=1)
    flux = np.concatenate([[0.0], flux])
    trend = _smooth(flux, int(fr * 1.0) | 1)
    env = np.maximum(0.0, flux - trend)
    return env / (env.std() + 1e-9)


def _acf(x):
    x = x - x.mean()
    n = 1 << int(np.ceil(np.log2(2 * len(x))))
    f = np.fft.rfft(x, n)
    a = np.fft.irfft(f * np.conj(f), n)[: len(x)]
    return a / (a[0] + 1e-12)


def tempo_candidates(env, fr, lo_bpm=40, hi_bpm=220, k=3):
    """Peaks of the onset autocorrelation in the tempo range, strongest first, each with its relative strength and its
    relation (x2, /2, x3/2 ...) to the strongest."""
    ac = _acf(env)
    lo, hi = int(fr * 60 / hi_bpm), min(len(ac) - 2, int(fr * 60 / lo_bpm))
    if hi <= lo + 2:
        return []
    seg = ac[lo:hi + 1]
    peaks = [i for i in range(1, len(seg) - 1) if seg[i] > seg[i - 1] and seg[i] >= seg[i + 1] and seg[i] > 0]
    peaks.sort(key=lambda i: -seg[i])
    out = []
    for i in peaks:
        lag = lo + i
        # parabolic interpolation of the lag
        a, b, c = ac[lag - 1], ac[lag], ac[lag + 1]
        d = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0.0
        bpm = 60.0 * fr / (lag + d)
        if any(abs(bpm - o["bpm"]) / o["bpm"] < 0.04 for o in out):
            continue
        out.append({"bpm": round(float(bpm), 1), "strength": round(float(b), 3)})
        if len(out) == k:
            break
    if out:
        top = out[0]["bpm"]
        for o in out[1:]:
            r = o["bpm"] / top
            for name, v in (("x2", 2), ("/2", 0.5), ("x3/2", 1.5), ("x2/3", 2 / 3), ("x3", 3), ("/3", 1 / 3), ("x4/3", 4 / 3), ("x3/4", 0.75)):
                if abs(r - v) / v < 0.04:
                    o["relation_to_first"] = name
                    break
    return out


def beat_track(env, fr, bpm, tightness=100.0):
    """Ellis 2007 dynamic programming: beats where onsets are strong and spacing stays near the period."""
    period = 60.0 * fr / bpm
    n = len(env)
    score = env.astype(np.float64).copy()
    back = -np.ones(n, dtype=np.int64)
    lo, hi = int(round(period / 2)), int(round(period * 2))
    lags = np.arange(lo, hi + 1)
    pen = -tightness * (np.log(lags / period)) ** 2
    for t in range(hi, n):
        cand = score[t - lags] + pen
        j = int(np.argmax(cand))
        score[t] = env[t] + cand[j]
        back[t] = t - lags[j]
    # start from the best score in the last period
    tail = score[max(0, n - int(period)):]
    t = n - len(tail) + int(np.argmax(tail))
    beats = []
    while t >= 0:
        beats.append(t)
        t = back[t]
        if t < 0:
            break
    beats = np.array(beats[::-1])
    return beats


def meter_evidence(env, low_env, chroma_frames, beats, fr):
    """How strongly three accent signals repeat with a period of 2, 3 or 4 beats:
    onset strength at the beat, low-register onset (bass/kick), and harmonic change (chroma novelty into the beat).
    For each grouping the best phase is compared with the other positions (a downbeat stands out); the autocorrelation
    of the beat-level sequences at lags 2/3/4 is the second witness. 2 and 4 are both duple; telling 3 from 2/4 is the
    question this answers, and 6/8 vs 3/4 is beyond it."""
    if len(beats) < 16:
        return {"note": "too few beats to judge a meter"}
    b = beats[(beats > 1) & (beats < len(env) - 2)]
    win = max(1, int(fr * 0.05))
    acc = np.array([env[max(0, t - win):t + win + 1].max() for t in b])
    low = np.array([low_env[max(0, t - win):t + win + 1].max() for t in b])
    # chroma averaged per beat interval; change into each beat
    cb = []
    for i in range(len(b)):
        s = b[i - 1] if i else max(0, b[0] - (b[1] - b[0]))
        cb.append(chroma_frames[s:b[i] + 1].mean(axis=0))
    cb = np.array(cb)
    cb = cb / (np.linalg.norm(cb, axis=1, keepdims=True) + 1e-9)
    harm = np.concatenate([[0.0], 1.0 - (cb[1:] * cb[:-1]).sum(axis=1)])

    def z(v):
        return (v - v.mean()) / (v.std() + 1e-9)

    signals = {"accent": z(acc), "bass": z(low), "harmony": z(harm)}
    scores = {}
    detail = {}
    for g in (2, 3, 4):
        per = {}
        for name, v in signals.items():
            best = -9.0
            for ph in range(g):
                on = v[ph::g]
                off = np.delete(v, np.arange(ph, len(v), g))
                if len(on) < 4 or len(off) < 4:
                    continue
                d = (on.mean() - off.mean()) / np.sqrt(on.var() / len(on) + off.var() / len(off) + 1e-9)
                best = max(best, d)
            ac = _acf(v)
            per[name] = {"downbeat_contrast": round(float(best), 2), "acf": round(float(ac[g]) if g < len(ac) else 0.0, 3)}
        detail[str(g)] = per
        # combined: contrast (a t-like statistic) plus autocorrelation, summed over the three witnesses
        scores[g] = float(sum(max(0.0, p["downbeat_contrast"]) / 3.0 + max(0.0, p["acf"]) * 3.0 for p in per.values()))
    triple, duple = scores[3], max(scores[2], scores[4])
    total = triple + duple + 1e-9
    margin = abs(triple - duple) / total
    if margin < 0.12:
        verdict = "unclear"
    else:
        verdict = "triple (3/4, or 6/8 / 9/8 felt in threes)" if triple > duple else "duple/quadruple (2/4, 4/4, 2/2)"
    return {"grouping": verdict, "confidence": "low" if verdict == "unclear" else _word(margin, 0.2, 0.4),
            "scores": {"per_2_beats": round(scores[2], 2), "per_3_beats": round(scores[3], 2), "per_4_beats": round(scores[4], 2)},
            "witnesses": detail, "beats_used": int(len(b)),
            "method": "beat-synchronous accent, bass onset and chord-change sequences; downbeat contrast per phase + ACF at 2/3/4 beats"}


def predominant_pitch(mono, rate, fmin=55.0, fmax=1000.0, max_frames=3000):
    """YIN-style f0 on a 2-4x decimated signal; a frame counts as pitched when its normalised difference dip < 0.2."""
    dec = max(1, int(rate // 11025))
    x = mono[::dec].astype(np.float64)
    sr = rate / dec
    n, hop = 1024, 256
    if len(x) < n * 4:
        return {"note": "too short"}
    starts = np.arange(0, len(x) - n, hop)
    if len(starts) > max_frames:
        starts = starts[np.linspace(0, len(starts) - 1, max_frames).astype(int)]
    lag_lo, lag_hi = int(sr / fmax), min(n // 2, int(sr / fmin))
    f0, voiced = [], 0
    rms_all = np.sqrt((x ** 2).mean()) + 1e-12
    for s in starts:
        fr = x[s:s + n]
        if np.sqrt((fr ** 2).mean()) < 0.05 * rms_all:
            f0.append(0.0)
            continue
        fr = fr - fr.mean()
        sq = np.cumsum(fr ** 2)
        acf = np.fft.irfft(np.abs(np.fft.rfft(fr, 2 * n)) ** 2)[: n // 2 + 1]
        lags = np.arange(1, lag_hi + 1)
        d = sq[n - 1] + (sq[n - 1] - sq[lags - 1]) - 2 * acf[lags]  # approx difference function
        d = np.concatenate([[0.0], d])
        cm = d[1:] * np.arange(1, len(d)) / (np.cumsum(d[1:]) + 1e-12)
        cm = np.concatenate([[1.0], cm])
        seg = cm[lag_lo:lag_hi]
        below = np.where(seg < 0.2)[0]
        if len(below):
            i = below[0]
            while i + 1 < len(seg) and seg[i + 1] < seg[i]:
                i += 1
            f0.append(sr / (lag_lo + i))
            voiced += 1
        else:
            f0.append(0.0)
    f0 = np.array(f0)
    v = f0[f0 > 0]
    if len(v) < 10:
        return {"pitched_fraction": round(voiced / max(1, len(f0)), 3), "note": "little stable pitch (noise, percussion or dense harmony)"}
    p10, p50, p90 = np.percentile(v, [10, 50, 90])
    return {"pitched_fraction": round(voiced / len(f0), 3), "median_hz": round(float(p50), 1), "median_note": note_name(p50),
            "range_notes": [note_name(p10), note_name(p90)], "range_semitones": round(float(12 * np.log2(p90 / p10)), 1),
            "method": "YIN-style cumulative-mean-normalised difference, threshold 0.2; predominant pitch only (in dense "
                      "music it follows the loudest periodic voice, not the melody)"}


def harmonic_percussive(bandpow, size=9):
    """Fitzgerald median filtering on the log-band spectrogram: time-median keeps sustained tones, band-median keeps
    clicks. Returns the harmonic share of energy."""
    from numpy.lib.stride_tricks import sliding_window_view
    p = bandpow
    if len(p) < size * 2:
        return None
    pad_t = np.pad(p, ((size // 2, size // 2), (0, 0)), mode="edge")
    h = np.median(sliding_window_view(pad_t, size, axis=0), axis=-1)
    pad_f = np.pad(p, ((0, 0), (size // 2, size // 2)), mode="edge")
    q = np.median(sliding_window_view(pad_f, size, axis=1), axis=-1)
    mask = h ** 2 / (h ** 2 + q ** 2 + 1e-12)
    return float((mask * p).sum() / (p.sum() + 1e-12))


def key_of(chroma):
    best = []
    for k in range(12):
        for name, prof in (("major", MAJOR), ("minor", MINOR)):
            best.append((float(np.corrcoef(chroma, np.roll(prof, k))[0, 1]), f"{KEYS[k]} {name}"))
    best.sort(reverse=True)
    return best


def sections(feat, times, loud_db, centroid, chroma_sec, min_len=8.0):
    """Novelty on the self-similarity of per-second features with a checkerboard kernel; peaks are boundaries."""
    n = len(feat)
    if n < 3 * min_len:
        return []
    f = (feat - feat.mean(axis=0)) / (feat.std(axis=0) + 1e-9)
    f = f / (np.linalg.norm(f, axis=1, keepdims=True) + 1e-9)
    S = f @ f.T
    L = int(min_len)
    k = np.outer(np.r_[-np.ones(L), np.ones(L)], np.r_[-np.ones(L), np.ones(L)]) * -1
    g = np.outer(np.hanning(2 * L), np.hanning(2 * L))
    k = k * g
    nov = np.zeros(n)
    for i in range(L, n - L):
        nov[i] = (S[i - L:i + L, i - L:i + L] * k).sum()
    nov = np.maximum(0, nov)
    thr = nov.mean() + nov.std()
    cuts = [0]
    for i in range(1, n - 1):
        if nov[i] > thr and nov[i] >= nov[i - 1] and nov[i] >= nov[i + 1] and i - cuts[-1] >= min_len and n - i >= min_len:
            cuts.append(i)
    cuts.append(n)
    out = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        ks = key_of(chroma_sec[a:b].mean(axis=0))
        out.append({"start": round(float(times[a]), 1), "end": round(float(times[b - 1] + 1.0), 1),
                    "loudness_db": round(float(np.mean(loud_db[a:b])), 1), "brightness_hz": round(float(np.mean(centroid[a:b])), 0),
                    "key": ks[0][1], "key_margin": round(ks[0][0] - ks[1][0], 3)})
    return out


def analyse(x, rate):
    """x: (samples, channels) float32 at the source rate. Returns rhythm, pitch, timbre and sections evidence."""
    mono = x.mean(axis=1)
    n_fft, hop = 4096, 1024
    nfr = 1 + max(0, (len(mono) - n_fft) // hop)
    idx = np.arange(n_fft)[None, :] + hop * np.arange(nfr)[:, None]
    win = np.hanning(n_fft).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / rate)
    fr = rate / hop
    # STFT in chunks (long spans would not fit as one matrix)
    bm = _bandmatrix(freqs)
    valid = (freqs > 55) & (freqs < 4200)
    pc = np.round(12 * np.log2(freqs[valid] / 440.0) + 69).astype(int) % 12
    chroma_map = np.zeros((valid.sum(), 12), dtype=np.float32)
    chroma_map[np.arange(valid.sum()), pc] = 1.0
    reg = np.zeros((len(freqs), len(BANDS)), dtype=np.float32)
    for j, (_, lo, hi) in enumerate(BANDS):
        reg[(freqs >= lo) & (freqs < hi), j] = 1.0
    bandpow, chroma, regpow, centroid, flat = [], [], [], [], []
    for s in range(0, nfr, 2048):
        fr_idx = idx[s:s + 2048]
        spec = np.abs(np.fft.rfft(mono[fr_idx] * win[None, :], axis=1)).astype(np.float32)
        pw = spec ** 2
        bandpow.append(pw @ bm)
        chroma.append(np.log1p(spec[:, valid] / (spec.mean() + 1e-9)) @ chroma_map)
        regpow.append(pw @ reg)
        centroid.append((pw * freqs[None, :]).sum(axis=1) / (pw.sum(axis=1) + 1e-12))
        g = np.exp(np.log(pw[:, 1:] + 1e-12).mean(axis=1))
        flat.append(g / (pw[:, 1:].mean(axis=1) + 1e-12))
    bandpow, chroma, regpow = np.vstack(bandpow), np.vstack(chroma), np.vstack(regpow)
    centroid, flat = np.concatenate(centroid), np.concatenate(flat)
    bandlog = np.log(bandpow + 1e-10)
    env = onset_envelope(bandlog, fr)
    low_env = onset_envelope(bandlog[:, :10], fr)  # bands below ~150 Hz

    out = {"caveat": "measurements with stated uncertainty; they can be wrong on rubato, sparse or very dense music"}
    # --- rhythm
    cands = tempo_candidates(env, fr)
    rhythm = {"tempo_candidates": cands}
    if cands:
        bpm = cands[0]["bpm"]
        # beats at the strongest candidate, folded into 60..180 for tracking (the octave stays reported above)
        track_bpm = bpm
        while track_bpm < 60:
            track_bpm *= 2
        while track_bpm > 180:
            track_bpm /= 2
        beats = beat_track(env, fr, track_bpm)
        bt = beats / fr
        ibi = np.diff(bt)
        rhythm["beat_bpm"] = round(float(60.0 / np.median(ibi)), 1) if len(ibi) else None
        rhythm["beat_regularity"] = round(float(1 - min(1.0, np.std(ibi) / (np.mean(ibi) + 1e-9))), 3) if len(ibi) > 4 else None
        rhythm["beats_first_20"] = [round(float(t), 2) for t in bt[:20]]
        rhythm["beat_count"] = int(len(bt))
        # local tempo: candidates in 12 s windows every 6 s
        w, step = int(12 * fr), int(6 * fr)
        local = []
        for s in range(0, max(1, len(env) - w + 1), step):
            c = tempo_candidates(env[s:s + w], fr, k=1)
            if c:
                local.append((round(s / fr, 1), c[0]["bpm"]))
        if local:
            v = np.array([b for _, b in local])
            # fold to the global octave before measuring drift
            v = np.where(v > bpm * 1.5, v / 2, np.where(v < bpm / 1.5, v * 2, v))
            rhythm["local_tempo"] = [[t, round(float(b), 1)] for (t, _), b in zip(local, v)][:40]
            rhythm["tempo_drift_pct"] = round(float((np.percentile(v, 90) - np.percentile(v, 10)) / (np.median(v) + 1e-9) * 100), 1)
        rhythm["meter"] = meter_evidence(env, low_env, chroma, beats, fr)
        top = cands[0]["strength"]
        rival = cands[1]["strength"] if len(cands) > 1 else 0.0
        rhythm["tempo_confidence"] = _word((top - rival) / (top + 1e-9), 0.15, 0.35)
        if len(cands) > 1 and cands[1].get("relation_to_first") in ("x2", "/2") and rhythm["tempo_confidence"] != "high":
            rhythm["octave_note"] = f"{cands[0]['bpm']} and {cands[1]['bpm']} BPM are both plausible (half/double tempo)"
    peaks = (env[1:-1] > env[:-2]) & (env[1:-1] >= env[2:]) & (env[1:-1] > 1.0)
    rhythm["onsets_per_second"] = round(float(peaks.sum() / (len(env) / fr)), 2)
    out["rhythm"] = rhythm
    # --- pitch
    out["pitch"] = predominant_pitch(mono, rate)
    # --- timbre / register
    tot = regpow.sum() + 1e-12
    shares = {name: round(float(regpow[:, j].sum() / tot), 4) for j, (name, _, _) in enumerate(BANDS)}
    hp = harmonic_percussive(bandpow[:: max(1, len(bandpow) // 6000)])
    out["timbre"] = {"register_energy_share": shares, "spectral_flatness_median": round(float(np.median(flat)), 4),
                     "harmonic_share": round(hp, 3) if hp is not None else None,
                     "note": "register shares say where the energy is (e.g. almost none below 250 Hz means no strong bass "
                             "instrument or kick); flatness near 0 is tonal, near 1 noise-like; harmonic share is sustained "
                             "tone vs clicks/hits"}
    # --- sections (per-second features)
    per = int(round(fr))
    nsec = len(bandpow) // per
    if nsec >= 24:
        def pool(a):
            return a[: nsec * per].reshape(nsec, per, -1).mean(axis=1)
        csec = pool(chroma)
        csec = csec / (csec.sum(axis=1, keepdims=True) + 1e-12)
        rsec = pool(regpow)
        loud = 10 * np.log10(rsec.sum(axis=1) + 1e-12)
        rnorm = rsec / (rsec.sum(axis=1, keepdims=True) + 1e-12)
        cen = pool(centroid[:, None])[:, 0]
        feat = np.hstack([csec, rnorm, loud[:, None] / 10.0])
        out["sections"] = sections(feat, np.arange(nsec, dtype=float), loud - loud.max(), cen, csec)
    ks = key_of(chroma.sum(axis=0) / (chroma.sum() + 1e-12))
    out["key_candidates"] = [{"key": k, "correlation": round(c, 3)} for c, k in ks[:3]]
    out["key_confidence"] = _word(ks[0][0] - ks[1][0], 0.05, 0.12)
    return out
