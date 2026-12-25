"""What a perception model said, checked against what the signal measures (dsp.py, features.py).

Only claims the signal can speak to are checked: tempo (BPM numbers and tempo words), meter (3/4, 4/4, waltz, march,
"in three"), key, and instruments whose register leaves a measurable trace (a bass instrument or kick drum needs energy
below 250 Hz; cymbals and hi-hats need energy above 6 kHz). Each check says agrees / conflicts / unclear with the
measured values, so the calling model can decide; nothing here replaces the perception model's text. Picture claims
are not checked here (the signal says nothing about them): media_check re-looks and shows the frames instead.
"""
from __future__ import annotations

import re

KEY_RE = re.compile(r"\b([A-G])\s*(#|♯|b|♭|sharp|flat)?\s*(major|minor|maj|min)\b", re.I)
BPM_RE = re.compile(r"(\d{2,3}(?:\.\d)?)\s*(?:-|–|to)?\s*(\d{2,3})?\s*bpm", re.I)
METER_RE = re.compile(r"\b([2-9]|12)\s*/\s*(2|4|8)\b")
TRIPLE_WORDS = re.compile(r"\b(?:waltz|in three|triple (?:meter|time))\b|三拍子|华尔兹|圆舞曲", re.I)
DUPLE_WORDS = re.compile(r"\b(?:march|in two|in four|duple (?:meter|time)|common time|cut time|four[- ]on[- ]the[- ]floor)\b|进行曲|四拍子|二拍子", re.I)
# instruments whose presence implies energy in a register band (acoustics, not a list of right answers)
LOW_INSTRUMENTS = re.compile(r"\b(bass guitar|double bass|upright bass|contrabass|electric bass|bass line|bassline|tuba|sousaphone|"
                             r"kick drum|bass drum|808|sub[- ]?bass)\b|贝斯|低音提琴|大号|底鼓", re.I)
HIGH_INSTRUMENTS = re.compile(r"\b(?:hi[- ]?hats?|cymbals?|ride cymbal|crash cymbal|tambourine|shaker)\b|镲", re.I)
FLAT = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#", "Cb": "B", "Fb": "E"}
KEYS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _norm_key(root, acc, mode):
    acc = (acc or "").lower()
    r = root.upper() + ("#" if acc in ("#", "♯", "sharp") else ("b" if acc in ("b", "♭", "flat") else ""))
    r = FLAT.get(r, r)
    if r == "E#":
        r = "F"
    if r == "B#":
        r = "C"
    return f"{r} {'minor' if mode.lower().startswith('min') else 'major'}"


def _relative(k):
    root, mode = k.split()
    i = KEYS.index(root)
    return f"{KEYS[(i + 9) % 12]} minor" if mode == "major" else f"{KEYS[(i + 3) % 12]} major"


def _bpm_close(claim, measured):
    """A claimed tempo agrees with a measured one at the same, double or half tempo (within 8 %)."""
    for m in measured:
        for f in (1, 2, 0.5):
            if abs(claim - m * f) / (m * f) <= 0.08:
                return m, f
    return None


def check(text, measured):
    """Claims in `text` against `measured` (features.analyse output). Returns a list of checks."""
    if not text or not measured:
        return []
    out = check_sound_events(text, measured) + check_av_sync(text, measured)
    rh = measured.get("rhythm") or {}
    cands = [c["bpm"] for c in rh.get("tempo_candidates") or []] + ([rh["beat_bpm"]] if rh.get("beat_bpm") else [])
    for m in BPM_RE.finditer(text):
        lo = float(m.group(1))
        hi = float(m.group(2)) if m.group(2) else lo
        claim = (lo + hi) / 2
        if not cands:
            continue
        hit = _bpm_close(claim, cands) or (_bpm_close(lo, cands) if hi != lo else None) or (_bpm_close(hi, cands) if hi != lo else None)
        if hit:
            m_bpm, f = hit
            out.append({"aspect": "tempo", "claim": m.group(0), "verdict": "agrees" if f == 1 else "agrees (half/double tempo)",
                        "measured": {"candidates": rh.get("tempo_candidates"), "beat_bpm": rh.get("beat_bpm")}})
        else:
            out.append({"aspect": "tempo", "claim": m.group(0),
                        "verdict": "conflicts" if rh.get("tempo_confidence") in ("medium", "high") else "unclear",
                        "measured": {"candidates": rh.get("tempo_candidates"), "beat_bpm": rh.get("beat_bpm"),
                                     "confidence": rh.get("tempo_confidence"), "drift_pct": rh.get("tempo_drift_pct")}})
    meter = rh.get("meter") or {}
    g = meter.get("grouping") or ""
    claimed = None
    mm = METER_RE.search(text)
    if mm:
        num = int(mm.group(1))
        claimed = ("triple" if num in (3, 9) else "compound" if num in (6, 12) and mm.group(2) == "8"
                   else "duple" if num in (2, 4) else None)
        claim_text = mm.group(0)
    elif TRIPLE_WORDS.search(text):
        claimed, claim_text = "triple", TRIPLE_WORDS.search(text).group(0)
    elif DUPLE_WORDS.search(text):
        claimed, claim_text = "duple", DUPLE_WORDS.search(text).group(0)
    if claimed and g:
        if g == "unclear":
            verdict = "unclear"
        elif claimed == "compound":
            verdict = "agrees" if g.startswith("triple") else "unclear"  # 6/8 is felt in two or in threes
        else:
            measured_triple = g.startswith("triple")
            same = (claimed == "triple") == measured_triple
            verdict = "agrees" if same else ("conflicts" if meter.get("confidence") in ("medium", "high") else "unclear")
        out.append({"aspect": "meter", "claim": claim_text, "verdict": verdict,
                    "measured": {"grouping": g, "confidence": meter.get("confidence"), "scores": meter.get("scores")}})
    kc = measured.get("key_candidates") or []
    for m in KEY_RE.finditer(text):
        claim = _norm_key(m.group(1), m.group(2), m.group(3))
        if not kc:
            break
        top = [k["key"] for k in kc[:2]]
        if claim == top[0]:
            verdict = "agrees"
        elif claim in top or claim == _relative(top[0]):
            verdict = "unclear (a close alternative of the measured key)"
        else:
            verdict = "conflicts" if measured.get("key_confidence") in ("medium", "high") else "unclear"
        out.append({"aspect": "key", "claim": m.group(0), "verdict": verdict,
                    "measured": {"candidates": kc, "confidence": measured.get("key_confidence")}})
        break  # the first stated key is the claim; later mentions are usually modulations or comparisons
    reg = ((measured.get("timbre") or {}).get("register_energy_share")) or {}
    if reg:
        low = reg.get("sub", 0) + reg.get("bass", 0)
        high = reg.get("brilliance", 0) + reg.get("presence", 0)
        for m in LOW_INSTRUMENTS.finditer(text):
            out.append({"aspect": "register", "claim": m.group(0),
                        "verdict": "conflicts" if low < 0.01 else ("unclear" if low < 0.04 else "plausible"),
                        "measured": {"energy_below_250hz_share": round(low, 4)},
                        "why": "a bass instrument or kick drum puts clear energy below 250 Hz"})
            break
        for m in HIGH_INSTRUMENTS.finditer(text):
            out.append({"aspect": "register", "claim": m.group(0),
                        "verdict": "conflicts" if high < 0.0005 else ("unclear" if high < 0.003 else "plausible"),
                        "measured": {"energy_above_4khz_share": round(high, 5)},
                        "why": "cymbals and hi-hats put energy above 4-6 kHz (an old or band-limited recording may have none at all)"})
            break
    return out


SILENCE = re.compile(r"(?i)\b(?:no (?:audible |other )?sound|nothing (?:is )?(?:audible|heard)|silen(?:t|ce)|quiet)\b|无声|没有声音|静音|安静")
SOUNDISH = re.compile(r"(?i)\b(?:beep|click|pop|bang|knock|tone|chime|ding|thud|clap|sound)s?\b|声")
NUM = r"\**\s*(\d+(?:\.\d+)?)(?![\d:.])\s*(?:s|sec|seconds|秒)?\s*\**"
RANGE = re.compile(r"(?i)(?:between|from)\s+" + NUM + r"\s*(?:and|to|-|–)\s*" + NUM + r"|"
                   r"\[?(\d{1,2}):(\d{2}(?:\.\d+)?)\s*[-–~]\s*(\d{1,2}):(\d{2}(?:\.\d+)?)\]?")
AT = re.compile(r"(?i)(?:\bat\s+|@\s*|~\s*|在\s*)" + NUM + r"|\**\[?(\d{1,2}):(\d{2}(?:\.\d+)?)\]?\**")


def _sentences(text):
    return [x.strip() for x in re.split(r"(?<=[.;!?。；！？])\s+|\n+", text or "") if x.strip()]


def _range(m):
    if m.group(1) is not None:
        return float(m.group(1)), float(m.group(2))
    return int(m.group(3)) * 60 + float(m.group(4)), int(m.group(5)) * 60 + float(m.group(6))


def _at(m):
    return float(m.group(1)) if m.group(1) is not None else int(m.group(2)) * 60 + float(m.group(3))


def check_sound_events(text, measured):
    """Claims about when things are heard (times in the asset), against the measured sound events: 'no sound / silent
    between A and B' conflicts with an event inside; 'a beep at T' agrees with an event starting within T-0.6 .. T+1.0 s
    (a model's whole-second time is usually the second it falls in)."""
    se = measured.get("sound_events") or {}
    ev = se.get("events")
    if ev is None:
        return []
    out = []
    for sent in _sentences(text):
        if SILENCE.search(sent):
            for m in RANGE.finditer(sent):
                a, b = _range(m)
                if b < a:
                    continue
                inside = [e for e in ev if e["t0"] < b and e["t1"] > a]
                out.append({"aspect": "silence", "claim": sent[:160], "verdict": "conflicts" if inside else "agrees",
                            "measured": {"events_in_range": inside, "range_s": [a, b]}})
            continue
        if SOUNDISH.search(sent):
            for m in AT.finditer(sent):
                t = _at(m)
                starts = lambda e: [e["t0"]] + [x["t0"] for x in e.get("tones") or []]  # noqa: E731
                near = [e for e in ev if any(t - 0.6 <= x <= t + 1.0 for x in starts(e)) or e["t0"] <= t <= e["t1"]]
                out.append({"aspect": "sound_time", "claim": sent[:160], "verdict": "agrees" if near else "conflicts",
                            "measured": {"events_near": near or ev[:6], "said_s": t}})
    return out


def events_line(se):
    """The measured events as one timeline line."""
    ev = se.get("events") or []
    if not ev:
        return f"measured sound events: none over {se.get('threshold_dbfs')} dBFS" + (f" ({se['note']})" if se.get("note") else "")
    def one(e):
        tones = e.get("tones")
        what = " + ".join(f"{t['hz']} Hz {t['t0']:.2f}-{t['t1']:.2f} s" for t in tones) if tones else f"{e.get('hz')} Hz"
        return f"{e['t0']:.2f}-{e['t1']:.2f} s ({what}, peak {e['peak_dbfs']} dBFS)"
    return "measured sound events: " + "; ".join(one(e) for e in ev[:12]) + (" …" if len(ev) > 12 else "")


SYNC_SAID = re.compile(r"(?<!not )(?<!n't )\b(in sync|synchroni[sz]ed|aligned|at the (same|exact same) (moment|instant|time)|"
                       r"no (noticeable )?(delay|lag|lead))\b", re.I)
DESYNC_SAID = re.compile(r"out of sync|not (in )?sync|(sound|audio|beep)s? (is |are |comes? )?(late|early|delayed|ahead|behind)|"
                         r"lags?|leads? the", re.I)


def check_av_sync(text, measured):
    """What the model said about sound against picture, against the measured offset (avsync.measure)."""
    av = measured.get("av_sync") or {}
    if av.get("offset_ms") is None:
        return []
    off = av["offset_ms"]
    noticed = off > 125.0 or off < -45.0
    said_sync, said_off = bool(SYNC_SAID.search(text)), bool(DESYNC_SAID.search(text))
    if not (said_sync or said_off):
        return []
    claim = "in sync" if said_sync and not said_off else "out of sync"
    ok = (claim == "out of sync") == noticed
    return [{"aspect": "av_sync", "claim": claim, "verdict": "agrees" if ok else "conflicts",
             "measured": {"offset_ms": off, "spread_ms": av.get("spread_ms"), "n": av.get("n"), "verdict": av.get("verdict")}}]


def summary(checks):
    """One line for the timeline: only conflicts and unclear ones matter to a reader."""
    bad = [c for c in checks if c["verdict"].startswith("conflicts")]
    if not bad:
        return None
    parts = []
    for c in bad:
        m = c["measured"]
        if c["aspect"] == "meter":
            parts.append(f"said {c['claim']!r}, the signal favours {m['grouping']} ({m['confidence']} confidence)")
        elif c["aspect"] == "tempo":
            parts.append(f"said {c['claim']!r}, measured tempo candidates {[x['bpm'] for x in m['candidates'] or []]}")
        elif c["aspect"] == "key":
            parts.append(f"said {c['claim']!r}, measured key {m['candidates'][0]['key']} ({m['confidence']} confidence)")
        elif c["aspect"] == "av_sync":
            parts.append(f"said {c['claim']!r}, measured {m['verdict']}")
        elif c["aspect"] == "silence":
            parts.append(f"said {c['claim']!r}, but the signal has " + "; ".join(
                f"{e['t0']:.2f}-{e['t1']:.2f} s" for e in m["events_in_range"]))
        elif c["aspect"] == "sound_time":
            parts.append(f"said {c['claim']!r}, but no sound starts near {m['said_s']} s (measured: " + "; ".join(
                f"{e['t0']:.2f} s" for e in m["events_near"]) + ")")
        else:
            parts.append(f"said {c['claim']!r}, but {next(iter(m))} is {next(iter(m.values()))}")
    return "signal check: " + "; ".join(parts) + " (measurements can be wrong too: listen again with media_check)"
