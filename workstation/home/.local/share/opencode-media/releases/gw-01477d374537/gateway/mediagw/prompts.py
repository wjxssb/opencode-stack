"""What the 9B model is asked, and how its answer becomes timeline entries.

A tagged-line format instead of JSON: a 9B model keeps it reliably, a broken line costs one entry, not the answer.
Times in the answer are clip-relative (the clip starts at 0); ``parse`` shifts them to the asset's time.
Every entry keeps its kind, so facts (what is seen or heard), speech, measurements and the model's inferences stay
apart downstream: an inference is never stored as a fact.
"""
from __future__ import annotations

import re

WATCH = """Watch and listen to this clip carefully (picture and soundtrack together). Report what is really there, in this exact format, one item per line. Times are positions in this clip as [mm:ss-mm:ss] or [mm:ss].
SUMMARY: two or three sentences on what happens in the clip
SCENE [time]: what is visible: place, people (appearance, not names unless shown or said), objects, actions, on-screen text
SPEECH [time] speaker: the words spoken, in their original language, as exactly as you can hear them
SOUND [time]: a non-speech sound (engine, crash, footsteps, crowd, ambience)
MUSIC [time]: instruments, voice, genre, mood, tempo and any change
LINK [time]: how a sound relates to what is seen (its source, cause and effect, sync)
INFER: an interpretation that goes beyond what is directly seen or heard (motives, plot, relationships)
UNSURE: anything you could not make out
Write as many SCENE, SPEECH, SOUND, MUSIC and LINK lines as the clip needs, in time order. Do not invent dialogue."""

LISTEN = """Listen to this recording carefully. Report what is really there, in this exact format, one item per line. Times are positions in this recording as [mm:ss-mm:ss] or [mm:ss].
SUMMARY: two or three sentences: what kind of recording this is and what happens in it
SPEECH [time] speaker: the words spoken or sung, in their original language, as exactly as you can hear them
MUSIC [time]: instruments, voices, genre, style, era, mood, tempo, key or harmony, structure (intro, verse, chorus, solo, ending) and changes
SOUND [time]: any other sound event or ambience
INFER: an interpretation that goes beyond what is directly heard (meaning, purpose, context)
UNSURE: anything you could not make out
{measured}Write as many SPEECH, MUSIC and SOUND lines as the recording needs, in time order. Do not invent lyrics."""

ASK = """{question}
Answer from what you see and hear in this clip. Give clip times as [mm:ss] for every claim you make. Say clearly when something cannot be determined from the clip."""

TAGS = {"SUMMARY": "summary", "SCENE": "scene", "SPEECH": "speech", "SOUND": "sound", "MUSIC": "music",
        "LINK": "av_link", "INFER": "inference", "UNSURE": "uncertain"}
LINE = re.compile(r"^\s*[-*•]?\s*\**(SUMMARY|SCENE|SPEECH|SOUND|MUSIC|LINK|INFER|UNSURE)\**\s*(\[[^\]]*\])?\s*([^:：]*?)\s*[:：]\s*(.*)$")
TIME = re.compile(r"(\d{1,2}):(\d{2})(?:\.(\d+))?|(\d+(?:\.\d+)?)\s*s")


def watch_prompt():
    return WATCH


def listen_prompt(measured=None):
    m = ""
    if measured:
        m = ("For reference, signal measurements of this recording (computed, may be wrong): " + measured +
             ". Say if what you hear disagrees.\n")
    return LISTEN.format(measured=m)


def ask_prompt(question, offset=0.0, clip_len=None):
    """The question as the clip's model must read it: the clip starts at 0, so times the caller gave in the asset's
    time (12-09: "between 10.0s and 10.4s" about the clip 9.0-11.5 s, answered about the clip's own 10 s) are moved
    into the clip's time when they fall inside it; the answer's times are moved back by absolutize."""
    q = question.strip()
    if offset and clip_len:
        q = shift_times(q, -offset, lo=offset - 0.5, hi=offset + clip_len + 0.5)
        q += f"\n(This clip is {clip_len:.1f} s long. Times are given in the clip's own time: the clip starts at 00:00.)"
    return ASK.format(question=q)


# a clock time not part of a longer number (bare or in brackets, **bold**), or seconds after a word that makes them a
# moment rather than a length ("at 10.2s", "between 10.0 s and 10.4 s", "第 10 秒", "10秒时"): a length ("lasts 0.1 s")
# is left alone
CLOCK = re.compile(r"(?<![\d:.])(\d{1,2}):(\d{2})(\.\d+)?(?![\d:])")
MOMENT = re.compile(r"(?i)((?:\b(?:at|around|about|near|from|to|until|till|between|and|by|before|after|since)\s+|[@~≈]\s*|第\s*|在\s*|于\s*)(?:\*{1,2}|_)?)"
                    r"(\d+(?:\.\d+)?)(\s*(?:s\b|sec(?:onds?)?\b|秒))")


def shift_times(text, delta, lo=None, hi=None):
    """Every clock time and every moment in seconds moved by delta seconds; only those inside [lo, hi] when given."""
    def ok(t):
        return (lo is None or t >= lo) and (hi is None or t <= hi)

    def clock_sub(m):
        t = int(m.group(1)) * 60 + int(m.group(2)) + (float(m.group(3)) if m.group(3) else 0.0)
        if not ok(t):
            return m.group(0)
        u = max(0.0, t + delta)
        frac = m.group(3)
        if frac:
            mm, ss = divmod(u, 60)
            return f"{int(mm):02d}:{ss:0{3 + len(frac) - 1}.{len(frac) - 1}f}"
        return clock(u)

    def moment_sub(m):
        t = float(m.group(2))
        if not ok(t):
            return m.group(0)
        digits = len(m.group(2).split(".")[1]) if "." in m.group(2) else 0
        return m.group(1) + f"{max(0.0, t + delta):.{max(digits, 1 if delta % 1 else 0)}f}" + m.group(3)

    return MOMENT.sub(moment_sub, CLOCK.sub(clock_sub, text or ""))


def _secs(tok):
    m = TIME.search(tok)
    if not m:
        return None
    if m.group(4):
        return float(m.group(4))
    return int(m.group(1)) * 60 + int(m.group(2)) + (float("0." + m.group(3)) if m.group(3) else 0.0)


def span(text):
    """'[01:05-01:12]' -> (65.0, 72.0); '[00:30]' -> (30.0, None)."""
    if not text:
        return None, None
    parts = re.split(r"\s*[-–~到至]\s*", text.strip("[] "))
    a = _secs(parts[0]) if parts else None
    b = _secs(parts[1]) if len(parts) > 1 else None
    return a, b


def parse(text, offset=0.0, clip_len=None):
    """Tagged lines -> entries {kind, t0, t1, who, text}; times shifted by ``offset``. Untagged prose is kept as one
    ``note`` entry, so nothing the model said is lost."""
    out, loose = [], []
    for raw in (text or "").splitlines():
        m = LINE.match(raw)
        if not m:
            if raw.strip():
                loose.append(raw.strip())
            continue
        tag, when, who, body = m.group(1), m.group(2), m.group(3), m.group(4).strip()
        if not body:
            continue
        if not when:  # "[00:10] SCENE: ..." or "SCENE: [00:10] ..." variants
            w = re.match(r"^\[([^\]]+)\]\s*(.*)$", body)
            if w:
                when, body = "[" + w.group(1) + "]", w.group(2)
        t0, t1 = span(when)
        if clip_len is not None:
            if t0 is not None and t0 > clip_len + 2:
                t0 = None  # a time outside the clip is not trusted
            if t1 is not None and (t1 > clip_len + 2 or (t0 is not None and t1 < t0)):
                t1 = None
        e = {"kind": TAGS[tag], "text": body, "who": (who or "").strip(" *") or None,
             "t0": round(offset + t0, 2) if t0 is not None else None,
             "t1": round(offset + t1, 2) if t1 is not None else None}
        out.append(e)
    if loose:
        out.append({"kind": "note", "text": " ".join(loose)[:4000], "who": None, "t0": None, "t1": None})
    return out


STAMP = re.compile(r"\[(\d{1,2}:\d{2}(?:\.\d+)?)(?:\s*[-–~]\s*(\d{1,2}:\d{2}(?:\.\d+)?))?\]")


def clock(t):
    t = max(0.0, t)
    h, rem = divmod(int(round(t)), 3600)
    m, s_ = divmod(rem, 60)
    return f"{h}:{m:02d}:{s_:02d}" if h else f"{m:02d}:{s_:02d}"


def absolutize(text, offset):
    """Clip times in a free answer rewritten as times in the whole asset: [00:12], [00:12-00:15], and since 12-09 also
    bare or bold clock times (**00:01**) and moments in seconds ("at 1.2 s"), which a 9B answer uses as often."""
    if not offset:
        return text or ""
    return shift_times(text, offset)


class _Pair:
    def __init__(self, a, b):
        self._g = (None, a, b)

    def group(self, i):
        return self._g[i]


def answer_entries(text, offset, clip_len):
    """A free answer: every line that names a time becomes an ``answer`` entry at that time; the rest is one note."""
    out, rest = [], []
    for line in (text or "").splitlines():
        m = STAMP.search(line)
        if not m:
            c = CLOCK.search(line)
            m = re.search(re.escape(c.group(0)) + r"(?:\s*[-–~到至]\s*(\d{1,2}:\d{2}(?:\.\d+)?))?", line) if c else None
            if m:
                m = _Pair(c.group(0), m.group(1))
        body = line.strip()
        if m and body:
            a = _secs(m.group(1))
            b = _secs(m.group(2)) if m.group(2) else None
            if a is not None and a <= clip_len + 2:
                out.append({"kind": "answer", "text": absolutize(body, offset), "who": None, "t0": round(offset + a, 2),
                            "t1": round(offset + b, 2) if b is not None and b >= a else None})
                continue
        if body:
            rest.append(body)
    if rest:
        out.append({"kind": "answer", "text": absolutize(" ".join(rest), offset)[:4000], "who": None, "t0": None, "t1": None})
    return out
