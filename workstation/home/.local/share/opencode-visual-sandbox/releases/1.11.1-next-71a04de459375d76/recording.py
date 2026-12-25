"""What is kept of a watch beside its pictures and its sound: watch.json, the record of what the recording is.

The agent that watched got an answer; whoever comes after it (a reviewer, a later turn, another agent) gets a
folder. The record says in that folder what the answer said: when the recording ran by the clock, why it ended,
which part of the video it holds and which it does not, what each file is, and every closer look taken since.
Nothing here records or reads a screen."""
import json, os, re, threading, time

SCHEMA = "opencode-visual-sandbox/recording/2"
NAME = "watch.json"
LOCK = threading.Lock()

# name -> (kind, what it is), for the files a watch writes itself; sheets and transcripts are listed with their looks
FILES = {
    "watch.mp4": ("video", "picture and sound in one file: for a player, or a model or tool that takes video"),
    "screen.mp4": ("video", "the picture alone as it was recorded; frames are cut from this file"),
    "sound.wav": ("audio", "the sound alone, as the screen's programs played it into the private audio graph"),
    "sound-16k.wav": ("audio", "the sound of the first answer's passage, mono 16 kHz: what a model that takes audio is given"),
    "sheet.jpg": ("image", "the first answer's frames on one sheet, each with its second of the recording"),
    "transcript.json": ("text", "the first answer's words with their seconds (whisper.cpp; names and terms can be misheard)"),
}
READ_ME = ("Seconds in this record count from started_at, the recording's first frame. answer is what the agent "
           "that watched was told, word for word (its next says what the recording does not hold); looks are the "
           "closer looks taken since, each with its own sheet. A place in the video is told only where "
           "answer.picture.player_bar read the player's progress bar: without it, or outside its "
           "recording_seconds, where in the video a second of this recording lies is not known from here.")


def stamp(epoch):
    """A moment as UTC text, to the second."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def part_name(work, stem, a, b, ext):
    """A file name for one passage of a recording that no other look has taken: sheet-0085-0125.jpg, then -2, -3."""
    # Reserve a passage across concurrent readers, including those that
    # only find audio. No picture file is guaranteed to be created.
    import itertools
    for n in itertools.count(1):
        tag = f"-{int(a):04d}-{int(round(b)):04d}" + (f"-{n}" if n > 1 else "")
        name = stem + tag + ext
        if any(os.path.lexists(os.path.join(work, item)) for item in
               (name, f"sound-16k{tag}.wav", f"transcript{tag}.json")):
            continue
        try:
            with open(os.path.join(work, f".look{tag}.reserved"), "xb"):
                pass
        except FileExistsError:
            continue
        return os.path.join(work, name)


def listing(work, looks=()):
    """The files of a recording's folder, each with what it is. A file no look and no rule names is left out:
    scratch a recorder leaves behind is not evidence."""
    told = dict(FILES)
    for look in looks:
        if look.get("sheet"):
            told[os.path.basename(look["sheet"])] = ("image", f"look {look['n']}: frames of {look['part'][0]:g} to "
                                                               f"{look['part'][1]:g} s on one sheet")
        if look.get("transcript"):
            name = os.path.basename(look["transcript"])
            told[name] = ("text", f"look {look['n']}: the words of {look['part'][0]:g} to {look['part'][1]:g} s with "
                                  "their seconds")
            if name.startswith("transcript-"):      # a closer look's passage as sound; the first answer's is sound-16k.wav
                told["sound-16k" + name[len("transcript"):-len(".json")] + ".wav"] = (
                    "audio", f"look {look['n']}: the sound of {look['part'][0]:g} to {look['part'][1]:g} s, mono 16 kHz")
    out = []
    for name in sorted(told):
        path = os.path.join(work, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        out.append({"name": name, "kind": told[name][0], "what": told[name][1], "bytes": size})
    return out


def _store(work, record):
    path = os.path.join(work, NAME)
    with open(path + ".part", "w") as f:
        json.dump(record, f, ensure_ascii=False)
    os.replace(path + ".part", path)
    return path


def write(work, note, ended_epoch, label=None, session=None, look=None):
    """The record of a new recording, from the answer its watch gives. ended_epoch is when its last second was
    recorded, by the clock. Returns the record's path."""
    rec = note["recording"]
    looks = [dict(look, n=1, at=stamp(time.time()))] if look else []
    answer = {k: v for k, v in note.items() if k != "sandbox_id"}
    with LOCK:
        return _store(work, {
            "schema": SCHEMA, "read_me": READ_ME, "id": rec["id"], "sandbox": note.get("sandbox_id"), "label": label,
            "session": session, "started_at": stamp(ended_epoch - rec["seconds"]), "ended_at": stamp(ended_epoch),
            "started_epoch": round(ended_epoch - rec["seconds"], 2), "ended_epoch": round(ended_epoch, 2),
            "written_at": stamp(time.time()), "at": time.time(),
            "seconds": rec["seconds"], "size": rec["size"], "file": rec["file"], "stopped": rec["stopped"],
            # where its pixels are on the screen's root, its clock at the first frame (opencode.screen-geometry/1)
            **({"geometry": rec["geometry"]} if rec.get("geometry") else {}),
            "answer": answer, "looks": looks, "files": listing(work, looks)})


def load(work):
    """A kept recording's record; an OSError or ValueError when there is none. One written before records held the
    answer has only id, seconds, size, file and stopped."""
    with open(os.path.join(work, NAME)) as f:
        record = json.load(f)
    if not isinstance(record, dict) or "seconds" not in record or "size" not in record:
        raise ValueError("not a recording's record")
    return record


def amend(work, **more):
    """Add to a record what became known after it was written (what the user changed, once they handed back)."""
    with LOCK:
        try:
            record = load(work)
        except (OSError, ValueError):
            return None
        record.setdefault("answer", {}).update(more)
        return _store(work, record)


def looked(work, look):
    """Note one closer look in the record. Returns its number."""
    with LOCK:
        try:
            record = load(work)
        except (OSError, ValueError):
            return None
        looks = record.setdefault("looks", [])
        n = max([row.get("n", 0) for row in looks] + [1 if "answer" in record else 0]) + 1
        looks.append(dict(look, n=n, at=stamp(time.time())))
        record["files"] = listing(work, looks)
        _store(work, record)
        return n


# what a closer look repeats of the first answer: the facts about the recording, not its frames or its words
KEPT_RECORDING = ("stopped", "interrupted", "began_before_call", "windows_changed", "changed_around_the_picture",
                  "unwatched_before", "playing_at_the_end", "seconds_requested", "longest_per_call")


def facts(record):
    """What a recording's first answer said about it, for the answer of a closer look and for whoever did not see
    the first: (fields of recording, fields of picture, what was said to do next)."""
    answer = record.get("answer") or {}
    then = answer.get("recording") or {}
    about = {k: then[k] for k in KEPT_RECORDING if k in then}
    about.setdefault("stopped", record.get("stopped"))
    for key in ("started_at", "ended_at"):
        if key in record:
            about[key] = record[key]
    picture = {k: v for k, v in (answer.get("picture") or {}).items() if k in ("player_bar", "moving")}
    said = {k: answer[k] for k in ("status", "next", "user_control") if k in answer}
    return about, picture, said


def bar_parts(since, until, least=12.0):
    """The shorter stretches of [since, until) a progress bar is looked for in when the whole stretch does not show
    one: its first half, its first quarter, its second half. A player that leaves the view (the page scrolled,
    something came over it) or hides its bar had one while it was there."""
    length = until - since
    parts = [(since, since + length / 2), (since, since + length / 4), (since + length / 2, until)]
    return [(round(a, 2), round(b, 2)) for a, b in parts if b - a >= least]


def safe_id(rid):
    return isinstance(rid, str) and re.fullmatch(r"w_[0-9a-f]{10}", rid) is not None
