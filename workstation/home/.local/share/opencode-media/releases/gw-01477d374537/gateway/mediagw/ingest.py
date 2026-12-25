"""Getting media in: local paths, uploads (chunked, resumable), authorized URLs, session attachments.

Every source is sniffed with ffprobe (content, not the file name, decides what it is), hashed (sha256 of the bytes is
the asset id: the same content arriving twice is one asset) and probed once. Originals are never modified:
  - a local path is used where it is (read only; its size and mtime are recorded, a change is noticed and re-hashed),
    unless ``store=True`` asks for a private copy;
  - uploads and downloads are written once into objects/<sha256> with mode 0444.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request

AUDIO_ONLY = {"mp3", "flac", "wav", "ogg", "opus", "aac", "m4a", "wv", "ape", "aiff", "alac"}


class IngestError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def sha256_file(path, bufsize=8 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _rotation(stream):
    """Degrees a player turns the coded picture (ffmpeg decodes it turned the same way): display matrix, else the old
    rotate tag."""
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(round(float(sd["rotation"]))) % 360
            except (TypeError, ValueError):
                pass
    try:
        return int((stream.get("tags") or {}).get("rotate") or 0) % 360
    except ValueError:
        return 0


SHOWN = re.compile(r"Parsed_showinfo_\d+.*?\bpts_time:\s*(-?[\d.]+)")


def frame_at(path, t, out, vf=(), timeout=120):
    """Write the frame ffmpeg returns for asset time t (the first frame at or after it: a decimated or variable-rate
    video has none at most times) to out, through the filters vf; return the asset time of the frame actually written,
    read from that frame (showinfo, first in the chain after the seek, counts from the seek point), never the time asked.
    IngestError when there is no frame there."""
    t = round(max(0.0, float(t)), 3)
    p = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info", "-y", "-ss", f"{t:.3f}",
                        "-i", path, "-frames:v", "1", "-vf", ",".join(["showinfo", *vf]), out],
                       capture_output=True, timeout=timeout)
    err = p.stderr.decode(errors="replace")
    if p.returncode != 0:
        raise IngestError("FRAME_FAILED", err[-300:])
    shown = SHOWN.search(err)
    if not shown or not os.path.exists(out):
        raise IngestError("NO_FRAME_THERE", f"the video has no picture at or after {t:.3f} s")
    return round(t + float(shown.group(1)), 3)


def shown_size(path, video_stream=0):
    """((width, height), rotation) of a video stream's pictures as ffmpeg decodes them (turned upright), measured now
    (an asset probed before rotation was recorded is measured the same); (None, 0) without a size."""
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"v:{int(video_stream)}", "-show_streams",
                            "-print_format", "json", path], capture_output=True, text=True, timeout=60)
        s = (json.loads(p.stdout or "{}").get("streams") or [{}])[0]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, 0
    w, h = s.get("width"), s.get("height")
    if not w or not h:
        return None, 0
    turn = _rotation(s)
    return ((int(h), int(w)) if turn % 180 == 90 else (int(w), int(h))), turn


def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise IngestError("NOT_MEDIA", (p.stderr or "ffprobe failed").strip()[-300:])
    info = json.loads(p.stdout)
    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    video = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    if not video and not audio:
        raise IngestError("NOT_MEDIA", "no audio or video stream")
    dur = float(fmt.get("duration") or 0) or max((float(s.get("duration") or 0) for s in streams), default=0.0)

    def rate(s):
        try:
            n, d = (s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1").split("/")
            return round(float(n) / float(d), 3) if float(d) else None
        except (ValueError, ZeroDivisionError):
            return None
    out = {
        "format": fmt.get("format_name"), "duration": round(dur, 3), "bit_rate": int(fmt.get("bit_rate") or 0) or None,
        "tags": {k: v for k, v in (fmt.get("tags") or {}).items() if k.lower() in ("title", "artist", "album", "date", "genre", "comment", "language")},
        "video": [{"index": s["index"], "codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height"),
                   "rotation": _rotation(s),
                   "fps": rate(s), "frames": int(s["nb_frames"]) if str(s.get("nb_frames", "")).isdigit() else None,
                   "language": (s.get("tags") or {}).get("language"), "default": (s.get("disposition") or {}).get("default", 0)} for s in video],
        "audio": [{"index": s["index"], "codec": s.get("codec_name"), "channels": s.get("channels"), "layout": s.get("channel_layout"),
                   "sample_rate": int(s.get("sample_rate") or 0), "language": (s.get("tags") or {}).get("language"),
                   "title": (s.get("tags") or {}).get("title"), "default": (s.get("disposition") or {}).get("default", 0)} for s in audio],
        "subtitles": [{"index": s["index"], "codec": s.get("codec_name"), "language": (s.get("tags") or {}).get("language")} for s in subs],
    }
    out["kind"] = "video" if video else "audio"
    return out


def _record(path, stored, name, origin_size=None):
    st = os.stat(path)
    info = probe(path)
    sha = sha256_file(path)
    return {"asset_id": sha, "sha256": sha, "size": st.st_size, "path": path, "stored": stored, "name": name,
            "mime": info["format"], "kind": info["kind"], "duration": info["duration"], "probe": info, "mtime": st.st_mtime}


def store_object(root, tmp_path):
    """Move a finished temporary file into objects/ under its hash, read only. Returns the final path and sha."""
    sha = sha256_file(tmp_path)
    dest = os.path.join(root, "objects", sha[:2], sha)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest):
        os.unlink(tmp_path)
    else:
        os.chmod(tmp_path, 0o444)
        os.replace(tmp_path, dest)
    return dest, sha


def from_path(store, path, session_id=None, keep_copy=False, origin="path"):
    path = os.path.realpath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise IngestError("NO_FILE", f"{path} is not a readable file")
    prev = store.one("""SELECT a.* FROM sources s JOIN assets a ON a.asset_id=s.asset_id WHERE s.ref=? ORDER BY s.added DESC""", (path,))
    st = os.stat(path)
    if prev and prev["size"] == st.st_size and prev["mtime"] == st.st_mtime:
        store.put_asset({**prev, "probe": json.loads(prev["probe"]) if prev.get("probe") else None}, origin, path, session_id)
        return store.asset(prev["asset_id"]), False
    rec = _record(path, 0, os.path.basename(path))
    if keep_copy:
        tmp = os.path.join(store.root, "uploads", f"copy-{os.getpid()}-{time.time_ns()}")
        shutil.copyfile(path, tmp)
        rec["path"], _ = store_object(store.root, tmp)
        rec["stored"] = 1
    existed = store.asset(rec["asset_id"]) is not None
    return store.put_asset(rec, origin, path, session_id), not existed


# ------------------------------------------------------------------ uploads (chunked, resumable)
def upload_begin(store, name, size, session_id=None):
    if not (0 < int(size) <= 64 << 30):
        raise IngestError("BAD_SIZE", "size must be between 1 byte and 64 GiB")
    uid = "up-" + hashlib.sha256(os.urandom(16)).hexdigest()[:20]
    path = os.path.join(store.root, "uploads", uid)
    open(path, "wb").close()
    store.x("INSERT INTO uploads VALUES(?,?,?,?,?,?,?)", (uid, os.path.basename(name or "upload"), int(size), 0, path, time.time(), session_id))
    return {"upload_id": uid, "received": 0, "size": int(size)}


def upload_status(store, uid):
    u = store.one("SELECT * FROM uploads WHERE upload_id=?", (uid,))
    if not u:
        raise IngestError("NO_UPLOAD", uid)
    u["received"] = os.path.getsize(u["path"]) if os.path.exists(u["path"]) else 0
    return u


def upload_chunk(store, uid, offset, stream, length):
    """Append a chunk at ``offset``; the offset must equal what is already there (resume after a break)."""
    u = upload_status(store, uid)
    if offset != u["received"]:
        raise IngestError("OFFSET_MISMATCH", f"expected offset {u['received']}")
    if offset + length > u["size"]:
        raise IngestError("TOO_MUCH", "chunk goes past the declared size")
    with open(u["path"], "ab") as f:
        left = length
        while left:
            b = stream.read(min(left, 1 << 20))
            if not b:
                break
            f.write(b)
            left -= len(b)
    got = os.path.getsize(u["path"])
    store.x("UPDATE uploads SET received=? WHERE upload_id=?", (got, uid))
    return {"upload_id": uid, "received": got, "size": u["size"]}


def upload_finish(store, uid):
    u = upload_status(store, uid)
    if u["received"] != u["size"]:
        raise IngestError("INCOMPLETE", f"{u['received']} of {u['size']} bytes")
    try:
        probe(u["path"])
    except IngestError:
        os.unlink(u["path"])
        store.x("DELETE FROM uploads WHERE upload_id=?", (uid,))
        raise
    dest, sha = store_object(store.root, u["path"])
    rec = _record(dest, 1, u["name"])
    store.x("DELETE FROM uploads WHERE upload_id=?", (uid,))
    return store.put_asset(rec, "upload", u["name"] + "#" + sha[:12], u.get("session_id"))


# ------------------------------------------------------------------ URLs
def _public_host(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise IngestError("URL_RESOLVE", host)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def from_url(store, url, session_id=None, max_bytes=8 << 30, allow_hosts=()):
    """Download a URL the user gave. Only http(s); private and loopback addresses are refused unless listed in
    ``allow_hosts`` (no reaching into the local network through a link someone else wrote)."""
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise IngestError("URL_SCHEME", "only http and https URLs")
    if u.hostname not in allow_hosts and not _public_host(u.hostname):
        raise IngestError("URL_PRIVATE", f"{u.hostname} resolves to a private address")
    prev = store.one("SELECT asset_id FROM sources WHERE ref=?", (url,))
    if prev:
        return store.asset(prev["asset_id"]), False
    tmp = os.path.join(store.root, "uploads", f"url-{time.time_ns()}")
    req = urllib.request.Request(url, headers={"User-Agent": "opencode-media/0.1 (local media analysis)"})
    n = 0
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            n += len(b)
            if n > max_bytes:
                f.close(); os.unlink(tmp)
                raise IngestError("URL_TOO_LARGE", f"more than {max_bytes} bytes")
            f.write(b)
    try:
        probe(tmp)
    except IngestError:
        os.unlink(tmp)
        raise
    dest, sha = store_object(store.root, tmp)
    name = os.path.basename(u.path) or u.hostname
    rec = _record(dest, 1, name)
    existed = store.asset(sha) is not None
    return store.put_asset(rec, "url", url, session_id), not existed
