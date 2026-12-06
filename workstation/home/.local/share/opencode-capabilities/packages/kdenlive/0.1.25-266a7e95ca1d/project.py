"""Kdenlive 26.08 project editing on the real file structure (MLT XML, document version 1.1).

Every element and property written here was checked against projects saved by Kdenlive 26.08.3 itself
(reference/*.kdenlive): bin chains and per-track copies with set.test_audio/test_image, qimage producers,
two playlists per track, audio tracks before video in the sequence tractor (A_n..A1, then V1..V_n), internal
mix/qtblend transitions per track, an .ass subtitle sidecar plus subtitlesList, the project tractor last.

Times inside the file are clock strings HH:MM:SS.mmm; `out` is inclusive. The API speaks frames.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

from capkit.say import listed, short

KDENLIVE_SHARE = Path(os.environ.get("OPENCODE_KDENLIVE_ROOT", os.path.expanduser("~/.local/opt/kdenlive/26.08.3/root"))) / "usr/share/kdenlive"
KDENLIVE_VERSION = "26.08.3"
MLT_VERSION = "7.43.0"
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".svg"}


class ProjectError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def need(ok, code, message):
    if not ok:
        raise ProjectError(code, message)


def prop(el, name, default=None):
    for p in el.findall("property"):
        if p.get("name") == name:
            return p.text if p.text is not None else ""
    return default


def setprop(el, name, value):
    for p in el.findall("property"):
        if p.get("name") == name:
            p.text = str(value)
            return p
    p = ET.Element("property", {"name": name})
    p.text = str(value)
    # properties come before child elements, like Kdenlive writes them
    idx = 0
    for i, ch in enumerate(list(el)):
        if ch.tag == "property":
            idx = i + 1
    el.insert(idx, p)
    return p


def delprop(el, name):
    for p in el.findall("property"):
        if p.get("name") == name:
            el.remove(p)


def kdenlive_file_hash(path: str) -> str:
    """Kdenlive's clip hash: md5 of the whole file if ≤ 2 MB, else of the first and last megabyte."""
    size = os.path.getsize(path)
    h = hashlib.md5()
    with open(path, "rb") as f:
        if size <= 2_000_000:
            h.update(f.read())
        else:
            h.update(f.read(1_000_000))
            f.seek(-1_000_000, 2)
            h.update(f.read(1_000_000))
    return h.hexdigest()


def ffprobe(path: str) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
                         capture_output=True, text=True, timeout=60)
    need(out.returncode == 0, "PROBE_FAILED", out.stderr.strip()[:300] or path)
    return json.loads(out.stdout)


class Project:
    def __init__(self, path: str | Path, root: ET.Element, ass_text: str | None = None):
        self.path = Path(path)
        self.root = root
        self.ass_text = ass_text
        pr = root.find("profile")
        self.fps = Fraction(int(pr.get("frame_rate_num")), int(pr.get("frame_rate_den")))
        self.width, self.height = int(pr.get("width")), int(pr.get("height"))

    # --- time ------------------------------------------------------------------------------------------------------
    def clock(self, frames: int) -> str:
        ms = round(Fraction(int(frames)) / self.fps * 1000)
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"

    def frames(self, value) -> int:
        if value is None:
            return 0
        if isinstance(value, int):
            return value
        v = str(value)
        if re.fullmatch(r"-?\d+", v):
            return int(v)
        m = re.fullmatch(r"(\d+):(\d+):(\d+)[.,](\d+)", v)
        if m:
            h, mi, s, frac = m.groups()
            secs = Fraction(int(h) * 3600 + int(mi) * 60 + int(s)) + Fraction(int(frac), 10 ** len(frac))
            return int(round(secs * self.fps))
        m = re.fullmatch(r"(\d+):(\d+):(\d+)[:;](\d+)", v)
        if m:
            h, mi, s, f = (int(x) for x in m.groups())
            return int(round((h * 3600 + mi * 60 + s) * self.fps)) + f
        raise ProjectError("TIME_INVALID", f"cannot read time {value!r}")

    def sec(self, frames: int) -> float:
        return float(Fraction(frames) / self.fps)

    def to_frames(self, seconds: float | None = None, frames: int | None = None) -> int:
        if frames is not None:
            return int(frames)
        return int(round(Fraction(str(seconds)) * self.fps))

    # --- load / save -----------------------------------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "Project":
        path = Path(path)
        root = ET.parse(path).getroot()
        need(root.tag == "mlt", "NOT_KDENLIVE", "root element is not <mlt>")
        ass = None
        sidecar = Path(str(path) + ".ass")
        if sidecar.exists():
            ass = sidecar.read_text(encoding="utf-8")
        p = cls(path, root, ass)
        need(p.main_bin() is not None and p.sequence() is not None, "NOT_KDENLIVE", "no main_bin or sequence tractor")
        return p

    @classmethod
    def new(cls, path: str | Path, *, width=1920, height=1080, fps_num=30, fps_den=1, video_tracks=3, audio_tracks=2,
            profile_name: str | None = None) -> "Project":
        path = Path(path)
        root = ET.Element("mlt", {"LC_NUMERIC": "C", "producer": "main_bin", "root": str(path.parent), "version": MLT_VERSION})
        fr = Fraction(fps_num, fps_den)
        desc = f"HD {height}p {float(fr):g} fps"
        ET.SubElement(root, "profile", {"colorspace": "709", "description": desc, "display_aspect_den": "9",
                                        "display_aspect_num": "16", "frame_rate_den": str(fps_den),
                                        "frame_rate_num": str(fps_num), "height": str(height), "progressive": "1",
                                        "sample_aspect_den": "1", "sample_aspect_num": "1", "width": str(width)})
        p = cls(path, root)
        black = ET.SubElement(root, "producer", {"id": "producer0", "in": p.clock(0), "out": p.clock(int(300 * fr))})
        for k, v in (("length", "2147483647"), ("eof", "continue"), ("resource", "black"), ("aspect_ratio", "1"),
                     ("mlt_service", "color"), ("kdenlive:playlistid", "black_track"), ("mlt_image_format", "rgba"),
                     ("set.test_audio", "0")):
            setprop(black, k, v)
        seq_uuid = "{" + str(uuid.uuid4()) + "}"
        tracks = []
        for _ in range(audio_tracks):
            tracks.append(p._new_track_elements(audio=True))
        for _ in range(video_tracks):
            tracks.append(p._new_track_elements(audio=False))
        seq = ET.SubElement(root, "tractor", {"id": seq_uuid, "in": p.clock(0), "out": p.clock(0)})
        for k, v in (("kdenlive:uuid", seq_uuid), ("kdenlive:clipname", "序列 1"),
                     ("kdenlive:sequenceproperties.hasAudio", "1"), ("kdenlive:sequenceproperties.hasVideo", "1"),
                     ("kdenlive:sequenceproperties.activeTrack", str(audio_tracks)),
                     ("kdenlive:sequenceproperties.tracksCount", str(audio_tracks + video_tracks)),
                     ("kdenlive:sequenceproperties.documentuuid", seq_uuid), ("kdenlive:control_uuid", seq_uuid),
                     ("kdenlive:duration", p.clock(1)), ("kdenlive:maxduration", "1"), ("kdenlive:producer_type", "17"),
                     ("kdenlive:id", "3"), ("kdenlive:clip_type", "0"), ("kdenlive:file_size", "0"), ("kdenlive:folderid", "2"),
                     ("kdenlive:sequenceproperties.audioTarget", "1"), ("kdenlive:sequenceproperties.disablepreview", "0"),
                     ("kdenlive:sequenceproperties.position", "0"), ("kdenlive:sequenceproperties.scrollPos", "0"),
                     ("kdenlive:sequenceproperties.tracks", str(audio_tracks + video_tracks)),
                     ("kdenlive:sequenceproperties.verticalzoom", "1"), ("kdenlive:sequenceproperties.videoTarget", str(audio_tracks)),
                     ("kdenlive:sequenceproperties.zonein", "0"), ("kdenlive:sequenceproperties.zoneout", "75"),
                     ("kdenlive:sequenceproperties.zoom", "8"), ("kdenlive:sequenceproperties.groups", "[\n]\n"),
                     ("kdenlive:sequenceproperties.guides", "[\n]\n")):
            setprop(seq, k, v)
        ET.SubElement(seq, "track", {"producer": "producer0"})
        for t in tracks:
            ET.SubElement(seq, "track", {"producer": t.get("id")})
        p._fix_internal_transitions()
        for svc, extra in (("volume", {"window": "75", "max_gain": "20dB", "channel_mask": "-1"}),
                           ("panner", {"channel": "-1", "start": "0.5"})):
            f = ET.SubElement(seq, "filter", {"id": p._next_id("filter")})
            for k, v in {**extra, "mlt_service": svc, "internal_added": "237", "disable": "1"}.items():
                setprop(f, k, v)
        mb = ET.SubElement(root, "playlist", {"id": "main_bin"})
        docid = str(int(time.time() * 1000))
        for k, v in (("kdenlive:folder.-1.2", "序列"), ("kdenlive:sequenceFolder", "2"),
                     ("kdenlive:docproperties.audioChannels", "2"), ("kdenlive:docproperties.binsort", "0"),
                     ("kdenlive:docproperties.documentid", docid), ("kdenlive:docproperties.enableTimelineZone", "0"),
                     ("kdenlive:docproperties.enableexternalproxy", "0"), ("kdenlive:docproperties.enableproxy", "0"),
                     ("kdenlive:docproperties.generateimageproxy", "0"), ("kdenlive:docproperties.generateproxy", "0"),
                     ("kdenlive:docproperties.kdenliveversion", KDENLIVE_VERSION), ("kdenlive:docproperties.patchversion", "1"),
                     ("kdenlive:docproperties.profile", profile_name or f"atsc_{height}p_{fps_num if fps_den == 1 else str(round(float(fr) * 100))}"),
                     ("kdenlive:docproperties.seekOffset", "30000"), ("kdenlive:docproperties.uuid", seq_uuid),
                     ("kdenlive:docproperties.version", "1.1"), ("kdenlive:expandedFolders", ""),
                     ("kdenlive:extraBins", "project_bin:-1:0"), ("kdenlive:documentnotes", ""),
                     ("kdenlive:documentnotesversion", "2"), ("kdenlive:docproperties.opensequences", seq_uuid),
                     ("kdenlive:docproperties.activetimeline", seq_uuid), ("xml_retain", "1")):
            setprop(mb, k, v)
        ET.SubElement(mb, "entry", {"in": p.clock(0), "out": p.clock(0), "producer": seq_uuid})
        proj = ET.SubElement(root, "tractor", {"id": p._next_id("tractor"), "in": p.clock(0), "out": p.clock(0)})
        setprop(proj, "kdenlive:projectTractor", "1")
        ET.SubElement(proj, "track", {"in": p.clock(0), "out": p.clock(0), "producer": seq_uuid})
        p._refresh_lengths()
        return p

    def _reorder(self):
        """MLT's XML loader drops any entry whose producer is defined later in the file (2026-11-08: a render with
        exit code 0 and 300 frames had every clip missing). Emit elements in dependency order, as Kdenlive does:
        black, then per track its producers, playlists and tractor, then the sequence, bin-only clips, main_bin,
        and the project tractor last."""
        kids = list(self.root)
        by = {e.get("id"): e for e in kids if e.get("id")}
        out, seen = [], set()

        def emit(e):
            if e is not None and id(e) not in seen:
                seen.add(id(e))
                out.append(e)

        def deps(e):
            if e.tag == "playlist":
                for ch in e:
                    if ch.tag == "entry":
                        yield by.get(ch.get("producer"))
            elif e.tag == "tractor":
                for ch in e:
                    if ch.tag == "track":
                        yield by.get(ch.get("producer"))

        def visit(e):
            if e is None or id(e) in seen:
                return
            if e.get("id") == "main_bin" or prop(e, "kdenlive:projectTractor") == "1":
                return
            for d in deps(e):
                visit(d)
            emit(e)
        for e in kids:
            if e.tag == "profile":
                emit(e)
        seq = self.sequence()
        for e in kids:
            if e.tag == "producer" and prop(e, "kdenlive:playlistid") == "black_track":
                emit(e)
        visit(seq)
        for e in kids:
            if e.tag in ("producer", "chain", "playlist", "tractor"):
                visit(e)
        emit(self.main_bin())
        emit(self.project_tractor())
        for e in kids:
            emit(e)
        for e in kids:
            self.root.remove(e)
        for e in out:
            self.root.append(e)

    def serialize(self) -> bytes:
        self._refresh_lengths()
        self._reorder()
        # filters made by versions before 0.1.12 can share ids; nothing refers to a filter by id, so renumber repeats
        seen = set()
        for f in self.root.iter("filter"):
            if f.get("id") in seen:
                f.set("id", self._next_id("filter"))
            seen.add(f.get("id"))
        self.root.set("root", str(self.path.parent))
        ET.indent(self.root, space=" ")
        return b"<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(self.root, encoding="utf-8")

    def save(self, path: str | Path | None = None) -> Path:
        from capkit.store import atomic_write_bytes
        target = Path(path) if path else self.path
        if target != self.path:
            self._rebase_resources(target.parent)
            self.path = target
        if self.ass_text is not None:
            atomic_write_bytes(str(target) + ".ass", self.ass_text.encode("utf-8"), 0o644)
            self._point_subtitles(target)
        atomic_write_bytes(target, self.serialize(), 0o644)
        return target

    def _rebase_resources(self, new_dir: Path):
        old_dir = self.path.parent
        for el in self.root:
            if el.tag in ("producer", "chain"):
                res = prop(el, "resource")
                if res and prop(el, "mlt_service") in ("avformat", "avformat-novalidate", "qimage", "pixbuf") and not os.path.isabs(res):
                    absolute = (old_dir / res).resolve()
                    setprop(el, "resource", os.path.relpath(absolute, new_dir))

    # --- structure -------------------------------------------------------------------------------------------------
    def main_bin(self):
        return next((e for e in self.root.findall("playlist") if e.get("id") == "main_bin"), None)

    def sequence(self):
        uid = prop(self.main_bin(), "kdenlive:docproperties.activetimeline") if self.main_bin() is not None else None
        for t in self.root.findall("tractor"):
            if prop(t, "kdenlive:uuid") and (uid is None or t.get("id") == uid):
                return t
        return None

    def project_tractor(self):
        return next((t for t in self.root.findall("tractor") if prop(t, "kdenlive:projectTractor") == "1"), None)

    def by_id(self, ident):
        return next((e for e in self.root if e.get("id") == ident), None)

    def _next_id(self, kind):
        # also above ids handed out for elements not attached yet (new track tractors, a split's copied entry): ids
        # must be unique in the file, as in the files Kdenlive writes
        nums = [int(m.group(1)) for e in self.root.iter() if e.get("id") and (m := re.fullmatch(kind + r"(\d+)", e.get("id")))]
        floors = self.__dict__.setdefault("_id_floor", {})
        n = max(max(nums) + 1 if nums else 0, floors.get(kind, 0))
        floors[kind] = n + 1
        return f"{kind}{n}"

    def _insert_before_sequence(self, el):
        seq = self.sequence()
        children = list(self.root)
        idx = children.index(seq) if seq is not None else len(children)
        self.root.insert(idx, el)

    def _new_track_elements(self, audio: bool):
        pls = []
        for _ in range(2):
            pl = ET.Element("playlist", {"id": self._next_id("playlist")})
            if audio:
                setprop(pl, "kdenlive:audio_track", "1")
            self._insert_before_sequence(pl) if self.sequence() is not None else self.root.append(pl)
            pls.append(pl)
        tr = ET.Element("tractor", {"id": self._next_id("tractor"), "in": self.clock(0)})
        if audio:
            setprop(tr, "kdenlive:audio_track", "1")
        for k, v in (("kdenlive:trackheight", "75"), ("kdenlive:timeline_active", "1"), ("kdenlive:collapsed", "0"),
                     ("kdenlive:thumbs_format", ""), ("kdenlive:audio_rec", "")):
            setprop(tr, k, v)
        for pl in pls:
            ET.SubElement(tr, "track", {"hide": "video" if audio else "audio", "producer": pl.get("id")})
        if audio:
            for svc, extra in (("volume", {"window": "75", "max_gain": "20dB", "channel_mask": "-1"}),
                               ("panner", {"channel": "-1", "start": "0.5"}),
                               ("audiolevel", {"iec_scale": "0", "prefix": "meta.media.audio_level.", "dbpeak": "1"})):
                f = ET.SubElement(tr, "filter", {"id": self._next_id("filter")})
                for k, v in {**extra, "mlt_service": svc, "internal_added": "237", "disable": "1"}.items():
                    setprop(f, k, v)
        self._insert_before_sequence(tr) if self.sequence() is not None else self.root.append(tr)
        return tr

    def tracks(self) -> list[dict]:
        """User tracks in sequence-tractor order (index 1..n; 0 is the black track), named like Kdenlive's UI."""
        seq = self.sequence()
        rows = []
        for i, t in enumerate(seq.findall("track")):
            if i == 0:
                continue
            tr = self.by_id(t.get("producer"))
            audio = prop(tr, "kdenlive:audio_track") == "1"
            pls = [self.by_id(x.get("producer")) for x in tr.findall("track")]
            rows.append({"index": i, "audio": audio, "tractor": tr, "playlist": pls[0], "mix_playlist": pls[1] if len(pls) > 1 else None,
                         "hide": tr.get("hide") or prop(tr, "hide"), "custom_name": prop(tr, "kdenlive:track_name")})
        audios = [r for r in rows if r["audio"]]
        videos = [r for r in rows if not r["audio"]]
        for n, r in enumerate(reversed(audios), 1):
            r["name"] = f"A{n}"
        for n, r in enumerate(videos, 1):
            r["name"] = f"V{n}"
        return rows

    def track(self, name: str) -> dict:
        for t in self.tracks():
            if t["name"].lower() == str(name).lower() or (t["custom_name"] and t["custom_name"] == name):
                return t
        raise ProjectError("TRACK_NOT_FOUND", f"no track {name!r}; tracks: {listed(t['name'] for t in self.tracks())}")

    def _fix_internal_transitions(self):
        """Internal per-track transitions as Kdenlive 26.08 writes them, in its order: audio `mix` (a_track 0) for every
        audio track, then the user's compositions, then video `qtblend` (a_track 0) for every video track. MLT applies
        transitions in order: a composition placed after the qtblends acts on tracks that were already flattened and
        shows nothing (2026-11-08)."""
        seq = self.sequence()
        for tr in [t for t in seq.findall("transition") if prop(t, "internal_added") == "237"]:
            seq.remove(tr)
        self._order_sequence()

    def _internal(self, t):
        el = ET.Element("transition", {"id": self._next_id("transition")})
        if t["audio"]:
            kv = {"a_track": "0", "b_track": str(t["index"]), "duck_threshold": "0", "duck_attenuation": "-12",
                  "duck_level": "0", "duck_fade_in": "1500", "duck_fade_out": "250", "prefix": "", "mlt_service": "mix",
                  "kdenlive_id": "mix", "internal_added": "237", "always_active": "1", "accepts_blanks": "1", "sum": "1"}
        else:
            kv = {"a_track": "0", "b_track": str(t["index"]), "compositing": "0", "distort": "0", "rotate_center": "0",
                  "mlt_service": "qtblend", "kdenlive_id": "qtblend", "internal_added": "237", "always_active": "1"}
        for k, v in kv.items():
            setprop(el, k, v)
        return el

    def _order_sequence(self):
        seq = self.sequence()
        props = [c for c in seq if c.tag == "property"]
        tracks = [c for c in seq if c.tag == "track"]
        existing = {(prop(t, "mlt_service"), prop(t, "b_track")): t for t in seq.findall("transition") if prop(t, "internal_added") == "237"}
        user = [t for t in seq.findall("transition") if prop(t, "internal_added") != "237"]
        filters = [c for c in seq if c.tag == "filter"]
        others = [c for c in seq if c.tag not in ("property", "track", "transition", "filter")]
        rows = self.tracks()
        def keep_or_new(kind, t):  # an Element's truth value is its child count, not its existence
            e = existing.get((kind, str(t["index"])))
            return e if e is not None else self._internal(t)
        mixes = [keep_or_new("mix", t) for t in rows if t["audio"]]
        blends = [keep_or_new("qtblend", t) for t in rows if not t["audio"]]
        for c in list(seq):
            seq.remove(c)
        for c in props + tracks + mixes + user + blends + filters + others:
            seq.append(c)

    def add_track(self, kind: str, name: str | None = None) -> dict:
        need(kind in ("video", "audio"), "KIND_INVALID", "video or audio")
        audio = kind == "audio"
        seq = self.sequence()
        tr = self._new_track_elements(audio)
        rows = seq.findall("track")
        # audio tracks go right after black (new bottom-most audio = A_n), video tracks after the last video (V_n+1)
        insert_at = 1 if audio else len(rows)
        pos_in_seq = list(seq).index(rows[insert_at - 1]) + 1
        seq.insert(pos_in_seq, ET.Element("track", {"producer": tr.get("id")}))
        if audio:  # every user composition above the insertion shifts by one
            for t in seq.findall("transition"):
                if prop(t, "internal_added") == "237":
                    continue
                for k in ("a_track", "b_track"):
                    v = int(prop(t, k, "0"))
                    if v >= insert_at:
                        setprop(t, k, v + 1)
        if name:
            setprop(tr, "kdenlive:track_name", name)
        self._fix_internal_transitions()
        n = len(self.tracks())
        setprop(seq, "kdenlive:sequenceproperties.tracksCount", n)
        setprop(seq, "kdenlive:sequenceproperties.tracks", n)
        return next(t for t in self.tracks() if t["tractor"] is tr)

    # --- bin -------------------------------------------------------------------------------------------------------
    def bin_clips(self) -> list[dict]:
        out = []
        for e in self.main_bin().findall("entry"):
            el = self.by_id(e.get("producer"))
            if el is None or prop(el, "kdenlive:uuid"):
                continue
            out.append({"bin_id": prop(el, "kdenlive:id"), "name": prop(el, "kdenlive:clipname") or os.path.basename(prop(el, "resource") or ""),
                        "type": {"qimage": "image", "pixbuf": "image", "color": "color", "kdenlivetitle": "title"}.get(prop(el, "mlt_service"))
                                or {"0": "av", "1": "audio", "2": "video"}.get(prop(el, "kdenlive:clip_type"), prop(el, "kdenlive:clip_type")),
                        "service": prop(el, "mlt_service"), "resource": prop(el, "resource"),
                        "length": self._length(el), "element": el.get("id")})
        return out

    def _length(self, el) -> int:
        ln = prop(el, "length")
        try:
            return self.frames(ln)
        except ProjectError:
            return 0

    def bin_clip(self, ref) -> ET.Element:
        for c in self.bin_clips():
            if str(ref) in (c["bin_id"], c["name"], c["element"]):
                return self.by_id(c["element"])
        raise ProjectError("CLIP_NOT_IN_BIN", f"no bin clip {ref!r}")

    def _next_bin_id(self) -> str:
        ids = [int(x) for e in self.root.iter() for p in e.findall("property") if p.get("name") == "kdenlive:id" and (x := p.text or "").isdigit()]
        return str(max(ids + [3]) + 1)

    def _add_to_bin(self, el, name):
        self._insert_before_sequence(el)
        mb = self.main_bin()
        entry = ET.SubElement(mb, "entry", {"in": self.clock(0), "out": self.clock(max(0, self._length(el) - 1)), "producer": el.get("id")})
        return entry

    def import_media(self, path: str, name: str | None = None, image_duration_s: float = 5.0) -> dict:
        need(os.path.isfile(path), "FILE_NOT_FOUND", f"no file at {short(path)}")
        rel = os.path.relpath(path, self.path.parent)
        ext = Path(path).suffix.lower()
        bin_id = self._next_bin_id()
        base = {"kdenlive:folderid": "-1", "kdenlive:id": bin_id, "kdenlive:control_uuid": "{" + str(uuid.uuid4()) + "}",
                "kdenlive:file_size": str(os.path.getsize(path)), "kdenlive:file_hash": kdenlive_file_hash(path),
                "kdenlive:clipname": name or Path(path).name}
        if ext in IMAGE_EXT:
            n = self.to_frames(image_duration_s)
            el = ET.Element("producer", {"id": self._next_id("producer"), "in": self.clock(0), "out": self.clock(n - 1)})
            for k, v in {"length": self.clock(n), "eof": "pause", "resource": rel, "ttl": "25", "aspect_ratio": "1",
                         "seekable": "1", "format": "1", "mlt_service": "qimage", "kdenlive:duration": self.clock(n),
                         **base, "kdenlive:clip_type": "2"}.items():
                setprop(el, k, v)
        else:
            info = ffprobe(path)
            streams = info.get("streams", [])
            vids = [s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
            auds = [s for s in streams if s.get("codec_type") == "audio"]
            need(vids or auds, "NO_STREAMS", f"{path} has no audio or video stream")
            dur = float(info.get("format", {}).get("duration") or 0)
            n = max(1, int(dur * float(self.fps)))
            el = ET.Element("chain", {"id": self._next_id("chain"), "out": self.clock(n - 1)})
            kv = {"length": str(n), "eof": "pause", "resource": rel, "mlt_service": "avformat-novalidate", "seekable": "1",
                  "audio_index": str(streams.index(auds[0])) if auds else "-1",
                  "video_index": str(streams.index(vids[0])) if vids else "-1", **base,
                  "kdenlive:clip_type": "0" if vids and auds else ("1" if auds else "2"), "mute_on_pause": "0"}
            if vids:
                kv["vstream"] = "0"
            if auds:
                kv["astream"] = "0"
            for k, v in kv.items():
                setprop(el, k, v)
        self._add_to_bin(el, name)
        return self._clip_summary(el)

    def add_color(self, color: str, seconds: float, name: str) -> dict:
        n = self.to_frames(seconds)
        el = ET.Element("producer", {"id": self._next_id("producer"), "in": self.clock(0), "out": self.clock(n - 1)})
        bin_id = self._next_bin_id()
        rgba = color.lstrip("#")
        rgba = rgba + "ff" if len(rgba) == 6 else rgba
        for k, v in {"length": str(n), "eof": "pause", "resource": "0x" + rgba, "aspect_ratio": "1", "mlt_service": "color",
                     "mlt_image_format": "rgba", "kdenlive:clipname": name, "kdenlive:clip_type": "4", "kdenlive:folderid": "-1",
                     "kdenlive:id": bin_id, "kdenlive:duration": self.clock(n), "kdenlive:control_uuid": "{" + str(uuid.uuid4()) + "}"}.items():
            setprop(el, k, v)
        self._add_to_bin(el, name)
        return self._clip_summary(el)

    def add_title(self, name: str, seconds: float, items: list[dict], background: str | None = None) -> dict:
        """Kdenlive title clip (kdenlivetitle). items: [{text, x, y, font, size, color #rrggbb[aa], weight 50|75, outline, outline_color, align}]"""
        n = self.to_frames(seconds)
        t = ET.Element("kdenlivetitle", {"width": str(self.width), "height": str(self.height), "out": str(n - 1)})
        for z, it in enumerate(items):
            item = ET.SubElement(t, "item", {"z-index": str(z), "type": "QGraphicsTextItem"})
            pos = ET.SubElement(item, "position", {"x": str(int(it.get("x", 0))), "y": str(int(it.get("y", 0)))})
            ET.SubElement(pos, "transform").text = "1,0,0,0,1,0,0,0,1"
            c = ET.SubElement(item, "content", {
                "font-color": _rgba(it.get("color", "#ffffff")), "font-outline-color": _rgba(it.get("outline_color", "#000000")),
                "font-pixel-size": str(int(it.get("size", 64))), "font-italic": "0", "font-underline": "0",
                "font-weight": str(int(it.get("weight", 50))), "font": it.get("font", "Noto Sans CJK SC"),
                "font-outline": str(it.get("outline", 0)), "alignment": str({"left": 1, "center": 4, "right": 2}.get(it.get("align", "left"), 1))})
            c.text = it.get("text", "")
        ET.SubElement(t, "startviewport", {"rect": f"0,0,{self.width},{self.height}"})
        ET.SubElement(t, "endviewport", {"rect": f"0,0,{self.width},{self.height}"})
        ET.SubElement(t, "background", {"color": _rgba(background or "#00000000")})
        xmldata = ET.tostring(t, encoding="unicode")
        el = ET.Element("producer", {"id": self._next_id("producer"), "in": self.clock(0), "out": self.clock(n - 1)})
        bin_id = self._next_bin_id()
        for k, v in {"length": str(n), "eof": "pause", "resource": "", "meta.media.progressive": "1", "aspect_ratio": "1",
                     "seekable": "1", "mlt_service": "kdenlivetitle", "kdenlive:duration": self.clock(n), "kdenlive:clipname": name,
                     "xmldata": xmldata, "force_reload": "0", "kdenlive:clip_type": "6", "kdenlive:folderid": "-1",
                     "kdenlive:id": bin_id, "kdenlive:control_uuid": "{" + str(uuid.uuid4()) + "}"}.items():
            setprop(el, k, v)
        self._add_to_bin(el, name)
        return self._clip_summary(el)

    def _clip_summary(self, el):
        return next(c for c in self.bin_clips() if c["element"] == el.get("id"))

    # --- timeline --------------------------------------------------------------------------------------------------
    def items(self, track: dict) -> list[dict]:
        pos, out = 0, []
        for ch in track["playlist"]:
            if ch.tag == "blank":
                pos += self.frames(ch.get("length"))
            elif ch.tag == "entry":
                i, o = self.frames(ch.get("in")), self.frames(ch.get("out"))
                d = o - i + 1
                el = self.by_id(ch.get("producer"))
                out.append({"track": track["name"], "start": pos, "duration": d, "end": pos + d, "in": i, "out": o,
                            "producer": ch.get("producer"), "bin_id": prop(ch, "kdenlive:id") or (prop(el, "kdenlive:id") if el is not None else None),
                            "name": (prop(el, "kdenlive:clipname") or os.path.basename(prop(el, "resource") or "")) if el is not None else None,
                            "effects": [prop(f, "kdenlive_id") or prop(f, "mlt_service") for f in ch.findall("filter")], "entry": ch})
                pos += d
        return out

    def timeline(self) -> list[dict]:
        rows = []
        for t in self.tracks():
            for it in self.items(t):
                rows.append({k: v for k, v in it.items() if k != "entry"} | {"start_s": round(self.sec(it["start"]), 3),
                                                                          "end_s": round(self.sec(it["end"]), 3)})
        return rows

    def end_frame(self) -> int:
        ends = [it["end"] for t in self.tracks() for it in self.items(t)]
        subs = self.subtitle_events()
        ends += [self.to_frames(e["end"]) for e in subs]
        return max(ends + [0])

    def _rebuild(self, track: dict, items: list[dict]):
        pl = track["playlist"]
        for ch in [c for c in pl if c.tag in ("blank", "entry")]:
            pl.remove(ch)
        pos = 0
        for it in sorted(items, key=lambda x: x["start"]):
            need(it["start"] >= pos, "OVERLAP", f"clips overlap on {track['name']} at frame {it['start']}")
            if it["start"] > pos:
                ET.SubElement(pl, "blank", {"length": self.clock(it["start"] - pos)})
            e = it["entry"]
            e.set("in", self.clock(it["in"]))
            e.set("out", self.clock(it["out"]))
            pl.append(e)
            pos = it["start"] + (it["out"] - it["in"] + 1)

    def _track_copy(self, bin_el, audio_track: bool):
        """Timeline instance of a bin clip: images/colors/titles reuse the producer; AV/audio media get a chain copy
        per track type with the unused stream switched off (set.test_audio / set.test_image), like Kdenlive."""
        if bin_el.tag != "chain":
            return bin_el
        ctype = prop(bin_el, "kdenlive:clip_type")
        want = ("0", "1") if audio_track else ("1", "0")  # (test_audio, test_image)
        for el in self.root.findall("chain"):
            if el is bin_el or prop(el, "kdenlive:id") != prop(bin_el, "kdenlive:id"):
                continue
            if (prop(el, "set.test_audio"), prop(el, "set.test_image")) == want:
                return el
        if audio_track:
            need(ctype in ("0", "1"), "NO_AUDIO", "this clip has no audio stream")
        else:
            need(ctype in ("0", "2"), "NO_VIDEO", "this clip has no video stream")
        cp = copy.deepcopy(bin_el)
        cp.set("id", self._next_id("chain"))
        setprop(cp, "set.test_audio", want[0])
        setprop(cp, "set.test_image", want[1])
        self._insert_before_sequence(cp)
        return cp

    def insert(self, clip_ref, track_name: str, at: int, in_f: int = 0, out_f: int | None = None, mode: str = "insert") -> dict:
        t = self.track(track_name)
        bin_el = self.bin_clip(clip_ref)
        length = self._length(bin_el)
        infinite = bin_el.tag == "producer" and prop(bin_el, "mlt_service") in ("color", "qimage", "kdenlivetitle", "pixbuf")
        out_f = (length - 1) if out_f is None else out_f
        need(0 <= in_f <= out_f, "RANGE_INVALID", "0 ≤ in ≤ out")
        need(infinite or out_f < length, "RANGE_INVALID", f"out {out_f} beyond clip length {length}")
        if infinite and out_f >= length:
            setprop(bin_el, "length", str(out_f + 1))
            bin_el.set("out", self.clock(out_f))
        src = self._track_copy(bin_el, t["audio"])
        e = ET.Element("entry", {"producer": src.get("id"), "in": self.clock(in_f), "out": self.clock(out_f)})
        setprop(e, "kdenlive:id", prop(bin_el, "kdenlive:id"))
        items = self.items(t)
        new = {"start": at, "in": in_f, "out": out_f, "entry": e}
        d = out_f - in_f + 1
        clash = [i for i in items if i["start"] < at + d and at < i["end"]]
        if clash:
            need(mode == "overwrite", "OVERLAP", f"{t['name']} already has {listed(c['name'] for c in clash)} in frames {at}..{at + d - 1}; "
                 "use mode 'overwrite', another track or another time")
            items = self._cut_out(items, at, at + d)
        self._rebuild(t, items + [new])
        return self._item_at(t, at)

    def _cut_out(self, items, a, b):
        res = []
        for i in items:
            if i["end"] <= a or i["start"] >= b:
                res.append(i)
                continue
            if i["start"] < a:
                res.append({**i, "out": i["in"] + (a - i["start"]) - 1})
            if i["end"] > b:
                e2 = copy.deepcopy(i["entry"])
                res.append({**i, "start": b, "in": i["in"] + (b - i["start"]), "entry": e2})
        return res

    def _item_at(self, t, frame):
        for it in self.items(t):
            if it["start"] <= frame < it["end"]:
                return {k: v for k, v in it.items() if k != "entry"}
        raise ProjectError("NO_CLIP_AT", f"no clip on {t['name']} at frame {frame}")

    def find(self, track_name, at) -> tuple[dict, dict]:
        t = self.track(track_name)
        for it in self.items(t):
            if it["start"] <= at < it["end"]:
                return t, it
        raise ProjectError("NO_CLIP_AT", f"no clip on {t['name']} at frame {at} ({self.sec(at):.3f}s)")

    def remove(self, track_name, at):
        t, it = self.find(track_name, at)
        self._rebuild(t, [i for i in self.items(t) if i["entry"] is not it["entry"]])
        return {k: v for k, v in it.items() if k != "entry"}

    def move(self, track_name, at, to_track, to_at):
        t, it = self.find(track_name, at)
        dest = self.track(to_track)
        need(dest["audio"] == t["audio"], "TRACK_KIND", "move keeps audio on audio tracks and video on video tracks")
        rest = [i for i in self.items(t) if i["entry"] is not it["entry"]]
        if dest["tractor"] is t["tractor"]:
            self._rebuild(t, rest + [{**it, "start": to_at}])
        else:
            others = self.items(dest)
            need(not [i for i in others if i["start"] < to_at + it["duration"] and to_at < i["end"]], "OVERLAP", f"{to_track} is occupied there")
            self._rebuild(t, rest)
            self._rebuild(dest, others + [{**it, "start": to_at}])
        return self._item_at(dest, to_at)

    def trim(self, track_name, at, *, new_in=None, new_out=None, start=None):
        t, it = self.find(track_name, at)
        items = [i for i in self.items(t) if i["entry"] is not it["entry"]]
        cur = dict(it)
        if new_in is not None:
            delta = new_in - cur["in"]
            cur["in"] = new_in
            cur["start"] = cur["start"] + delta if start is None else start
        if new_out is not None:
            cur["out"] = new_out
        if start is not None:
            cur["start"] = start
        el = self.by_id(it["producer"])
        need(0 <= cur["in"] <= cur["out"], "RANGE_INVALID", "in/out out of order")
        if el.tag == "chain":
            need(cur["out"] < self._length(el), "RANGE_INVALID", f"out beyond the media ({self._length(el)} frames)")
        self._rebuild(t, items + [cur])
        return self._item_at(t, cur["start"])

    def split(self, track_name, at):
        t, it = self.find(track_name, at)
        need(it["start"] < at < it["end"], "SPLIT_EDGE", "split point must be inside the clip")
        items = [i for i in self.items(t) if i["entry"] is not it["entry"]]
        first = {**it, "out": it["in"] + (at - it["start"]) - 1}
        second = {**it, "start": at, "in": it["in"] + (at - it["start"]), "entry": copy.deepcopy(it["entry"])}
        for f in second["entry"].iter("filter"):  # a copied filter must not share its id with the original
            f.set("id", self._next_id("filter"))
        # effects follow the cut as Kdenlive's razor does: each piece's filters cover that piece, the second piece's
        # animations continue from the cut, a fade-in stays on the first piece and a fade-out on the second
        # (2026-11-08: the second piece kept in=0 of the original and played its pan from the end: a static picture)
        self._rebase_filters(first["entry"], first["in"], first["out"], drop=("fadeout", "fade_to_black"))
        self._rebase_filters(second["entry"], second["in"], second["out"], drop=("fadein", "fade_from_black"))
        self._rebuild(t, items + [first, second])
        return [self._item_at(t, it["start"]), self._item_at(t, at)]

    def _rebase_filters(self, entry, new_in: int, new_out: int, drop=()):
        for f in list(entry.findall("filter")):
            if (prop(f, "kdenlive_id") or prop(f, "mlt_service")) in drop:
                entry.remove(f)
                continue
            old_in = self.frames(f.get("in")) if f.get("in") else None
            if old_in is None:
                continue
            shift = new_in - old_in
            f.set("in", self.clock(new_in))
            f.set("out", self.clock(new_out))
            if shift == 0:
                continue
            for pr in f.findall("property"):
                if pr.text and _ANIM.fullmatch(pr.text.strip()):
                    pr.text = _shift_animation(self, pr.text.strip(), shift)

    # --- compositions, effects, audio ------------------------------------------------------------------------------
    def composition(self, kind: str, track_name: str, at: int, duration: int, params: dict | None = None,
                    below: str | None = None) -> dict:
        defs = transition_defs()
        need(kind in defs, "COMPOSITION_UNKNOWN", f"unknown composition {kind!r}; e.g. {listed(sorted(defs), 20)}")
        d = defs[kind]
        b = self.track(track_name)
        need(not b["audio"] or d["audio"], "TRACK_KIND", "video compositions go on video tracks")
        a_index = self.track(below)["index"] if below else max([t["index"] for t in self.tracks() if t["audio"] == b["audio"] and t["index"] < b["index"]] + [0])
        seq = self.sequence()
        el = ET.Element("transition", {"id": self._next_id("transition"), "in": self.clock(at), "out": self.clock(at + duration - 1)})
        kv = {"a_track": str(a_index), "b_track": str(b["index"])}
        for p in d["params"]:
            v = (params or {}).get(p["name"], p.get("default"))
            if v is None:
                continue
            kv[p["name"]] = self._param_value(p, v, duration)
        if d["tag"] == "affine":
            kv.setdefault("distort", "0")
            kv.setdefault("fill", "1")  # as Kdenlive writes slide/affine compositions
        kv.update({"mlt_service": d["tag"], "kdenlive_id": kind})
        for k, v in kv.items():
            setprop(el, k, v)
        seq.append(el)
        self._order_sequence()
        return {"id": el.get("id"), "kind": kind, "a_track": a_index, "b_track": b["index"], "in": at, "out": at + duration - 1,
                "params": {k: v for k, v in kv.items() if k not in ("a_track", "b_track")}}

    def compositions(self) -> list[dict]:
        names = {t["index"]: t["name"] for t in self.tracks()}
        out = []
        for t in self.sequence().findall("transition"):
            if prop(t, "internal_added") == "237":
                continue
            out.append({"id": t.get("id"), "kind": prop(t, "kdenlive_id"), "service": prop(t, "mlt_service"),
                        "a_track": names.get(int(prop(t, "a_track", "0")), "black"), "b_track": names.get(int(prop(t, "b_track", "0"))),
                        "in": self.frames(t.get("in")), "out": self.frames(t.get("out"))})
        return out

    def _param_value(self, p, v, duration):
        t = p.get("type")
        if isinstance(v, list):  # keyframes [[frame, value], ...] → MLT animation string
            parts = []
            for i, kf in enumerate(v):
                # a malformed keyframe is the caller's mistake and must say so (2026-11-08: [value, interp] without the
                # frame crashed with a TypeError three times and the breaker quarantined the capability)
                f, val, interp = _keyframe(i, kf)
                need(interp in ("smooth", "discrete", "", None), "PARAM_KEYFRAMES", f"keyframe {i}: interpolation must be 'smooth', 'discrete' or '', got {interp!r}")
                parts.append(f"{self.clock(int(f)) if f >= 0 else f}{'~' if interp == 'smooth' else '|' if interp == 'discrete' else ''}={self._scalar(p, val)}")
            return ";".join(parts)
        if isinstance(v, str) and "%" in v:
            v = v.replace("%width", str(self.width)).replace("%height", str(self.height)).replace("%fade", str(min(duration, int(self.fps))))
        return self._scalar(p, v)

    def _scalar(self, p, val):
        if isinstance(val, (list, tuple)):
            val = " ".join(str(x) for x in val)
        if p.get("type") in RECT_TYPES and isinstance(val, str):
            # x y w h must share one unit: "-50 -20 200% 200%" is accepted by MLT and renders black (2026-11-08)
            parts = val.split()
            need(len(parts) >= 4, "PARAM_RECT", f"{p['name']}: a rect needs x y w h (and optional opacity), got {val!r}")
            units = {x.endswith("%") for x in parts[:4]}
            need(len(units) == 1, "PARAM_RECT", f"{p['name']}: x y w h must all be in % or all in pixels, got {val!r} "
                 "(mixed units render a black picture)")
            for x in parts[:4]:
                try:
                    float(x.rstrip("%"))
                except ValueError:
                    raise ProjectError("PARAM_RECT", f"{p['name']}: {x!r} is not a number in {val!r}")
            return val
        if p.get("min") is not None and isinstance(val, (int, float)):
            lo, hi = float(p["min"]), float(p["max"]) if p.get("max") is not None else None
            need(val >= lo and (hi is None or val <= hi), "PARAM_RANGE", f"{p['name']} must be in [{p['min']}, {p.get('max')}]")
        return str(val)

    def effect(self, effect_id: str, params: dict | None, *, track_name: str, at: int | None = None) -> dict:
        need(not unsupported(effect_id), "EFFECT_UNSUPPORTED", f"{effect_id}: {unsupported(effect_id)}")
        defs = effect_defs()
        need(effect_id in defs, "EFFECT_UNKNOWN", f"unknown effect {effect_id!r}")
        d = defs[effect_id]
        if at is None:
            t = self.track(track_name)
            target, duration, where = t["tractor"], self.end_frame() or 1, f"track {t['name']}"
        else:
            t, it = self.find(track_name, at)
            target, duration, where = it["entry"], it["duration"], f"clip {it['name']} on {t['name']} at {it['start']}"
        if d["type"] in ("audio", "video"):
            need((d["type"] == "audio") == t["audio"], "TRACK_KIND",
                 f"{effect_id} is a{'n audio' if d['type'] == 'audio' else ' video'} effect; {t['name']} is a{'n audio' if t['audio'] else ' video'} track")
        fades = {"fadein": "start", "fade_from_black": "start", "fadeout": "end", "fade_to_black": "end"}
        p_in = dict(params or {})
        fade_len = None
        if effect_id in fades:
            fade_len = int(p_in.pop("duration", min(duration, int(self.fps))))
            need(1 <= fade_len <= duration, "PARAM_RANGE", f"fade duration must be 1..{duration} frames")
        unknown = set(p_in) - {n for p in d["params"] for n in p["name"].split("\n")}
        need(not unknown, "EFFECT_PARAM", f"{effect_id} has no parameter {listed(sorted(unknown))}; it has: {listed((p['name'] for p in d['params']), 30)}"
             + ("; fades also take duration (frames)" if effect_id in fades else ""))
        el = ET.Element("filter", {"id": self._next_id("filter")})
        base_in, base_out = (it["in"], it["out"]) if at is not None else (0, duration - 1)
        if at is not None:
            el.set("in", self.clock(base_in))
            el.set("out", self.clock(base_out))
        kv = {}
        for p in d["params"]:
            if effect_id in fades and p["name"] in ("in", "out"):
                a, b = (base_in, base_in + fade_len - 1) if fades[effect_id] == "start" else (base_out - fade_len + 1, base_out)
                kv[p["name"]] = self.clock(a if p["name"] == "in" else b)
                continue
            if p.get("type") == "multiswitch":
                # a checkbox setting several properties at once: min = unchecked, max = checked (Kdenlive semantics)
                names = p["name"].split("\n")
                key = names[0]
                checked = p_in.pop(key, effect_id in ("fade_from_black", "fade_to_black"))
                values = (p["max"] if checked else p["min"]).split("\n")
                for n_, v_ in zip(names, values):
                    kv[n_] = v_
                continue
            v = p_in.get(p["name"], p.get("default"))
            if v is None:
                continue
            kv[p["name"]] = self._param_value(p, v, duration)
        kv.update({"mlt_service": d["tag"], "kdenlive_id": effect_id})
        for k, v in kv.items():
            setprop(el, k, v)
        target.append(el)
        return {"id": el.get("id"), "effect": effect_id, "on": where, "params": kv}

    def set_track_state(self, track_name: str, *, mute: bool | None = None, hide: bool | None = None, name: str | None = None):
        t = self.track(track_name)
        tr = t["tractor"]
        cur = int(prop(tr, "hide") or 0)
        if mute is not None:
            cur = (cur | 2) if mute else (cur & ~2)
        if hide is not None:
            cur = (cur | 1) if hide else (cur & ~1)
        if cur:
            setprop(tr, "hide", cur)
        else:
            delprop(tr, "hide")
        if name:
            setprop(tr, "kdenlive:track_name", name)
        return {"track": t["name"], "hide": cur}

    # --- subtitles (ASS sidecar, as Kdenlive 26.08 writes) ----------------------------------------------------------
    def subtitle_events(self) -> list[dict]:
        if not self.ass_text:
            return []
        ev = []
        for line in self.ass_text.splitlines():
            if line.startswith("Dialogue:"):
                parts = line.split(",", 9)
                ev.append({"start": _ass_sec(parts[1]), "end": _ass_sec(parts[2]), "style": parts[3], "text": parts[9]})
        return ev

    def set_subtitles(self, events: list[dict], style: dict | None = None):
        st = {"font": "Noto Sans CJK SC", "size": 54, "color": "#FFFFFF", "outline_color": "#000000", "back_color": "#80000000",
              "outline": 2.0, "shadow": 0.0, "box": False, "bold": False, "margin_v": 60, **(style or {})}
        unknown = set(st) - {"font", "size", "color", "outline_color", "back_color", "outline", "shadow", "box", "bold", "margin_v"}
        need(not unknown, "PARAM_STYLE", f"unknown subtitle style keys: {listed(sorted(unknown))}")
        head = ("[Script Info]\n; Script generated by Kdenlive 26.08.3\nLayoutResX: {w}\nLayoutResY: {h}\nPlayResX: {w}\nPlayResY: {h}\n"
                "ScaledBorderAndShadow: yes\nScriptType: v4.00+\nWrapStyle: 0\nYCbCr Matrix: None\n\n[Kdenlive Extradata]\nMaxLayer: 0\n"
                "DefaultStyles: Default\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
                "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
                "MarginL, MarginR, MarginV, Encoding\n"
                "Style: Default,{font},{size:.2f},{color},&H000000FF,{oc},{bc},{bold},0,0,0,100.00,100.00,0.00,0.00,{bs},{outline:.2f},"
                "{shadow:.2f},2,40,40,{mv},1\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n").format(
            w=self.width, h=self.height, font=st["font"], size=float(st["size"]), color=ass_colour(st["color"]), oc=ass_colour(st["outline_color"]),
            bc=ass_colour(st["back_color"]), bold=-1 if st["bold"] else 0, bs=3 if st["box"] else 1, outline=float(st["outline"]),
            shadow=float(st["shadow"]), mv=int(st["margin_v"]))
        lines = [f"Dialogue: 0,{_ass_time(e['start'])},{_ass_time(e['end'])},Default,,0,0,0,,{e['text'].replace(chr(10), chr(92) + 'N')}"
                 for e in sorted(events, key=lambda e: e["start"])]
        self.ass_text = head + "\n".join(lines) + "\n"
        self._point_subtitles(self.path)

    def _point_subtitles(self, path: Path):
        seq = self.sequence()
        setprop(seq, "kdenlive:sequenceproperties.subtitlesList",
                json.dumps([{"file": str(path) + ".ass", "id": 0, "name": "字幕"}], ensure_ascii=False, indent=4))
        if not prop(seq, "kdenlive:sequenceproperties.globalSubtitleStyles"):
            setprop(seq, "kdenlive:sequenceproperties.globalSubtitleStyles", "[\n]\n")
        f = next((x for x in seq.findall("filter") if prop(x, "mlt_service") == "avfilter.subtitles"), None)
        if f is None:
            f = ET.SubElement(seq, "filter", {"id": self._next_id("filter")})
            setprop(f, "mlt_service", "avfilter.subtitles")
            setprop(f, "av.alpha", "1")
            setprop(f, "internal_added", "237")
        setprop(f, "av.filename", Path(str(path) + ".ass").name)

    # --- lengths ---------------------------------------------------------------------------------------------------
    def _refresh_lengths(self):
        seq = self.sequence()
        end = max(1, self.end_frame())
        seq.set("out", self.clock(end - 1))
        setprop(seq, "kdenlive:duration", self.clock(end))
        setprop(seq, "kdenlive:maxduration", end)
        black = next(e for e in self.root.findall("producer") if prop(e, "kdenlive:playlistid") == "black_track")
        black.set("out", self.clock(end + int(300 * self.fps)))
        pt = self.project_tractor()
        if pt is not None:
            pt.set("out", self.clock(end - 1))
            for tr in pt.findall("track"):
                tr.set("out", self.clock(end - 1))

    def summary(self) -> dict:
        return {"path": str(self.path), "profile": {"width": self.width, "height": self.height, "fps": f"{self.fps.numerator}/{self.fps.denominator}"},
                "duration_frames": self.end_frame(), "duration_s": round(self.sec(self.end_frame()), 3),
                "tracks": [{"name": t["name"], "kind": "audio" if t["audio"] else "video", "index": t["index"], "hide": t["hide"],
                            "custom_name": t["custom_name"], "clips": len(self.items(t))} for t in self.tracks()],
                "bin": [{k: v for k, v in c.items() if k != "element"} for c in self.bin_clips()],
                "compositions": self.compositions(), "subtitles": self.subtitle_events()}

    def unsupported_effects(self) -> list[dict]:
        """Filters in the project (from any source: these tools, Kdenlive's GUI, a hand-edited file) that cannot render."""
        out = []
        for f in self.root.iter("filter"):
            svc = prop(f, "kdenlive_id") or prop(f, "mlt_service") or ""
            why = unsupported(svc)
            if why:
                out.append({"filter": f.get("id"), "effect": svc, "why": why})
        return out

    def qa_timeline(self) -> dict:
        """What the edit says the render must contain, for mediaqa.audit: spans with picture and sound (hidden or muted
        tracks excluded), edit points, subtitles."""
        def merge(rs):
            out = []
            for a, b in sorted(rs):
                if out and a <= out[-1][1]:
                    out[-1][1] = max(out[-1][1], b)
                else:
                    out.append([a, b])
            return out
        pic, snd, edits = [], [], set()
        for t in self.tracks():
            h = int(t["hide"] or 0)
            for it in self.items(t):
                a, b = self.sec(it["start"]), self.sec(it["end"])
                edits.update((round(a, 3), round(b, 3)))
                if t["audio"] and not h & 2:
                    snd.append((a, b))
                if not t["audio"] and not h & 1:
                    pic.append((a, b))
        return {"picture": merge(pic), "sound": merge(snd), "edit_points": sorted(edits),
                "subtitles": self.subtitle_events(), "duration": self.sec(self.end_frame())}

    def stale_media(self, refresh: bool = False) -> list[dict]:
        """Clips whose file changed on disk after it was added: Kdenlive compares the stored size/hash and asks a person
        to reload them when the project opens (2026-11-08: 8 overlay images regenerated in place). refresh=True writes
        the current size/hash."""
        out = []
        for el in self.root:
            if el.tag not in ("producer", "chain") or prop(el, "mlt_service") not in ("avformat", "avformat-novalidate", "qimage", "pixbuf"):
                continue
            r = prop(el, "resource")
            if not r:
                continue
            path = str((self.path.parent / r).resolve()) if not os.path.isabs(r) else r
            if not os.path.isfile(path) or (prop(el, "kdenlive:file_size") is None and prop(el, "kdenlive:file_hash") is None):
                continue
            size, h = str(os.path.getsize(path)), kdenlive_file_hash(path)
            if prop(el, "kdenlive:file_size") != size or prop(el, "kdenlive:file_hash") != h:
                out.append({"id": el.get("id"), "file": path, "recorded_size": prop(el, "kdenlive:file_size"), "size": size})
                if refresh:
                    setprop(el, "kdenlive:file_size", size)
                    setprop(el, "kdenlive:file_hash", h)
        return out

    def picture_media(self) -> tuple[str, list[str]]:
        """Video files whose picture a render of this project shows: ("timeline", files on visible video tracks) or, when
        the timeline is empty, ("bin", every video file in the bin). Images, colours and titles take the profile's size,
        so they are not listed."""
        def video_file(el):
            if el is None or not (prop(el, "mlt_service") or "").startswith("avformat") or prop(el, "kdenlive:clip_type") not in ("0", "2"):
                return None
            r = prop(el, "resource")
            return r and (str((self.path.parent / r).resolve()) if not os.path.isabs(r) else r)
        if self.end_frame() > 0:
            used = [video_file(self.by_id(it["producer"])) for t in self.tracks() if not t["audio"] and not int(t["hide"] or 0) & 1
                    for it in self.items(t)]
            return "timeline", sorted({x for x in used if x})
        return "bin", sorted({x for c in self.bin_clips() if (x := video_file(self.by_id(c["element"])))})

    def bin_has_sound(self) -> bool:
        return any(c["type"] in ("av", "audio") for c in self.bin_clips())

    def media_paths(self) -> list[str]:
        out = []
        for el in self.root:
            if el.tag in ("producer", "chain") and prop(el, "mlt_service") in ("avformat", "avformat-novalidate", "qimage", "pixbuf"):
                r = prop(el, "resource")
                if r:
                    out.append(str((self.path.parent / r).resolve()) if not os.path.isabs(r) else r)
        return sorted(set(out))


def _rgba(c: str) -> str:
    c = c.lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    a = int(c[6:8], 16) if len(c) >= 8 else 255
    return f"{r},{g},{b},{a}"


def ass_colour(v) -> str:
    """'#RRGGBB' / '#AARRGGBB' (AA = transparency as in ASS: 00 opaque) / '&HAABBGGRR' → ASS colour. 2026-11-08: '#ffffff'
    was written into the style as given, which libass does not read as white."""
    v = str(v).strip()
    if v.upper().startswith("&H"):
        h = v[2:].rstrip("&")
        need(re.fullmatch(r"[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8}", h) is not None, "PARAM_STYLE", f"bad ASS colour {v!r}")
        return "&H" + h.upper().rjust(8, "0")
    m = re.fullmatch(r"#([0-9A-Fa-f]{2})?([0-9A-Fa-f]{2})([0-9A-Fa-f]{2})([0-9A-Fa-f]{2})", v)
    need(m is not None, "PARAM_STYLE", f"colour {v!r}: use #RRGGBB, #AARRGGBB or &HAABBGGRR")
    a, r, g, b = (m.group(1) or "00"), m.group(2), m.group(3), m.group(4)
    return f"&H{a}{b}{g}{r}".upper()


def _ass_time(s: float) -> str:
    cs = int(round(float(s) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    sec, cs = divmod(rem, 100)
    return f"{h:02d}:{m:02d}:{sec:02d}.{cs:02d}"  # two-digit hours, as Kdenlive writes


def _ass_sec(t: str) -> float:
    h, m, s = t.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


_EFFECTS = None
_TRANSITIONS = None


def _parse_defs(folder: Path, tag: str) -> dict:
    out = {}
    for f in sorted(folder.glob("*.xml")):
        try:
            root = ET.parse(f).getroot()
        except ET.ParseError:
            continue
        nodes = [root] if root.tag.endswith(tag) else [n for n in root.iter() if n.tag.endswith("}" + tag) or n.tag == tag]
        for n in nodes:
            ident = n.get("id")
            if not ident:
                continue
            params = []
            for p in n:
                if not p.tag.endswith("parameter"):
                    continue
                params.append({k: p.get(k) for k in ("name", "type", "default", "min", "max", "paramlist")} )
            name_el = next((c for c in n if c.tag.endswith("name")), None)
            out[ident] = {"id": ident, "tag": n.get("tag"), "type": n.get("type", "video"), "audio": n.get("type") == "audio",
                          "label": (name_el.text or "").strip() if name_el is not None else ident, "params": params, "file": f.name}
    return out


# Effects that cannot render here. Probed 2026-11-08 by rendering every Kdenlive video effect with the bundled melt 7.43
# on the CPU: all 286 others render; the 13 Movit (OpenGL/GLSL) effects fail ("no conversion from rgba to glsl";
# the AppImage carries no Movit shaders and this host's renders run without a GPU). Each names its CPU equivalent.
GPU_ONLY = {"movit.": "Movit effects need OpenGL and do not render in the headless CPU render"}
CPU_EQUIVALENT = {"movit.rect": "qtblend (Transform: keyframed rect for pan/zoom/position)", "movit.opacity": "qtblend (opacity) or brightness",
                  "movit.blur": "avfilter.gblur or box_blur", "movit.sharpen": "frei0r.sharpness", "movit.unsharp_mask": "avfilter.unsharp",
                  "movit.glow": "frei0r.glow", "movit.diffusion": "frei0r.softglow", "movit.flip": "avfilter.vflip / avfilter.hflip",
                  "movit.mirror": "mirror", "movit.lift_gamma_gain": "lift_gamma_gain", "movit.saturation": "avfilter.eq (saturation)",
                  "movit.vignette": "vignette", "movit.white_balance": "frei0r.colgate"}


def unsupported(effect_id: str) -> str | None:
    for pre, why in GPU_ONLY.items():
        if effect_id.startswith(pre):
            alt = CPU_EQUIVALENT.get(effect_id)
            return why + (f"; use {alt}" if alt else "")
    return None


_ANIM = re.compile(r"(?:-?[\d:.]+[~|]?=[^;]*)(?:;-?[\d:.]+[~|]?=[^;]*)+")


def _interp(a: str, b: str, w: float) -> str:
    """Linear blend of two keyframe values ("x y w h", "x% y% w% h% opacity", numbers); b when they do not parse alike."""
    ta, tb = a.split(), b.split()
    if len(ta) != len(tb):
        return b
    out = []
    for x, y in zip(ta, tb):
        sx, sy = x.endswith("%"), y.endswith("%")
        try:
            fx, fy = float(x.rstrip("%")), float(y.rstrip("%"))
        except ValueError:
            return b
        if sx != sy:
            return b
        v = fx + (fy - fx) * w
        out.append(f"{v:.4g}" + ("%" if sx else ""))
    return " ".join(out)


def _shift_animation(p, text: str, shift: int) -> str:
    """Keyframes moved `shift` frames earlier (the piece starts later in the source); the value at the new start is
    interpolated; keyframes before it are dropped; negative (from-the-end) times are kept as they are."""
    kfs = []
    for part in text.split(";"):
        k, v = part.split("=", 1)
        mark = k[-1] if k[-1] in "~|" else ""
        t = k[:-1] if mark else k
        kfs.append((t, mark, v))
    abs_k = [(p.frames(t) if ":" in t else int(float(t)), m, v) for t, m, v in kfs if not t.startswith("-")]
    rel_k = [(t, m, v) for t, m, v in kfs if t.startswith("-")]
    moved = [(f - shift, m, v) for f, m, v in abs_k]
    before = [k for k in moved if k[0] < 0]
    after = [k for k in moved if k[0] >= 0]
    if before and (not after or after[0][0] > 0):
        f0, m0, v0 = before[-1]
        if after:
            f1, _, v1 = after[0]
            v = v0 if m0 == "|" else _interp(v0, v1, (0 - f0) / (f1 - f0))
        else:
            v = v0
        after = [(0, m0, v)] + after
    return ";".join([f"{p.clock(f)}{m}={v}" for f, m, v in after] + [f"{t}{m}={v}" for t, m, v in rel_k])


RECT_TYPES = ("animatedrect", "rect", "animatedfakerect", "fakerect", "geometry")
KF_FORM = "[frame_in_clip (integer; negative counts from the clip end), value, 'smooth'|'discrete'|''] or {frame, value, interp}"
INTERPS = ("smooth", "discrete", "")


def _int_like(x) -> bool:
    return (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.strip().lstrip("-").isdigit())


def _keyframe(i: int, kf) -> tuple:
    """(frame, value, interp) from any unambiguous form: the documented order, an object, or the same three items in
    another order when exactly one of them is the integer frame (2026-11-08: the model wrote [value, interp, frame]
    eleven times and then edited the project file by hand)."""
    if isinstance(kf, dict):
        need("frame" in kf and "value" in kf, "PARAM_KEYFRAMES", f"keyframe {i}: expected {KF_FORM}, got {kf!r}")
        f, val, interp = kf["frame"], kf["value"], kf.get("interp", "")
    else:
        need(isinstance(kf, (list, tuple)) and 2 <= len(kf) <= 3, "PARAM_KEYFRAMES", f"keyframe {i}: expected {KF_FORM}, got {kf!r}")
        kf = list(kf)
        if _int_like(kf[0]):
            f, val, interp = kf[0], kf[1], kf[2] if len(kf) > 2 else ""
        else:
            ints = [j for j, x in enumerate(kf) if _int_like(x)]
            need(len(ints) == 1, "PARAM_KEYFRAMES", f"keyframe {i}: no frame number (or more than one candidate); expected {KF_FORM}, got {kf!r}")
            f = kf.pop(ints[0])
            ip = [x for x in kf if x in INTERPS or x is None]
            if len(kf) == 2:
                need(len(ip) == 1, "PARAM_KEYFRAMES", f"keyframe {i}: cannot tell the value from the interpolation; expected {KF_FORM}, got {kf!r}")
                interp = ip[0]
                val = next(x for x in kf if x is not interp)
            else:
                val, interp = kf[0], ""
    f = int(f) if _int_like(f) else f
    need(_int_like(f), "PARAM_KEYFRAMES", f"keyframe {i}: the frame must be an integer; expected {KF_FORM}, got {kf!r}")
    need(interp in INTERPS or interp is None, "PARAM_KEYFRAMES", f"keyframe {i}: interpolation must be 'smooth', 'discrete' or '', got {interp!r}")
    return f, val, interp or ""


def effect_defs(include_unsupported: bool = False) -> dict:
    global _EFFECTS
    if _EFFECTS is None:
        _EFFECTS = _parse_defs(KDENLIVE_SHARE / "effects", "effect")
    return _EFFECTS if include_unsupported else {k: v for k, v in _EFFECTS.items() if not unsupported(k)}


def transition_defs() -> dict:
    global _TRANSITIONS
    if _TRANSITIONS is None:
        _TRANSITIONS = _parse_defs(KDENLIVE_SHARE / "transitions", "transition")
    return _TRANSITIONS
