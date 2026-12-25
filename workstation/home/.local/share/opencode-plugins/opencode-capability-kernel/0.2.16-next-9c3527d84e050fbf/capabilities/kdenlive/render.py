#!/usr/bin/env python3
"""Render jobs for Kdenlive projects: one transient unit per job runs this driver, so a render keeps going in the
background without OpenCode, and cancel/timeout/crash never leave a melt or ffmpeg behind.

A job renders a frozen snapshot of the project (later edits cannot change a running render) in fixed segments with
the Kdenlive-bundled melt. Each finished segment is checked (frame count, audio length) and recorded with its hash;
after a crash `resume` keeps them and renders only what is missing. Segments are joined without re-encoding video,
audio is encoded once to AAC, and the joined file is checked again before it replaces the output atomically.

job.json states: QUEUED → RUNNING → JOINING → DONE | FAILED | CANCELLED (written atomically; heartbeat while running).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))
import kdenlive_env as K  # noqa: E402
from capkit import units  # noqa: E402
from capkit.store import atomic_write_json, read_json, sha256_file  # noqa: E402

SEGMENT_S = 10
STALL_S = 120
SEG_RETRIES = 2


def frames_of(path: Path) -> int:
    r = subprocess.run([K.bin("ffprobe"), "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
                        "stream=nb_read_packets", "-of", "csv=p=0", str(path)], capture_output=True, text=True,
                       env=K.env(), timeout=120)
    try:
        return int(r.stdout.strip().split(",")[0])
    except ValueError:
        return -1


def audio_seconds(path: Path) -> float:
    """Audio stream length. Matroska keeps it in the stream's DURATION tag, MP4 in stream duration; else the end of
    the last audio packet."""
    r = subprocess.run([K.bin("ffprobe"), "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=duration:stream_tags=DURATION",
                        "-of", "json", str(path)], capture_output=True, text=True, env=K.env(), timeout=120)
    try:
        st = json.loads(r.stdout)["streams"][0]
    except (ValueError, KeyError, IndexError):
        return -1.0
    if st.get("duration") not in (None, "N/A"):
        return float(st["duration"])
    tag = (st.get("tags") or {}).get("DURATION")
    if tag:
        h, m, sec = tag.split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    r = subprocess.run([K.bin("ffprobe"), "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pts_time,duration_time",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, env=K.env(), timeout=300)
    rows = [x.split(",") for x in r.stdout.split() if "," in x]
    return float(rows[-1][0]) + float(rows[-1][1]) if rows else -1.0


def update(jp: Path, **kv):
    j = read_json(jp)
    j.update(kv)
    j["heartbeat"] = time.time()
    atomic_write_json(jp, j)
    return j


def render_segment(job: dict, jp: Path, seg: dict) -> None:
    jdir = jp.parent
    out = jdir / f"seg{seg['i']:03d}.mkv"
    part = jdir / f"seg{seg['i']:03d}.part.mkv"
    if part.exists():
        part.unlink()
    fps = job["fps"]
    threads = str(job.get("threads", 6))
    argv = [K.bin("melt"), str(jdir / "project.kdenlive"), f"in={seg['a']}", f"out={seg['b'] - 1}",
            "-consumer", f"avformat:{part}", "vcodec=libx264", f"crf={job.get('crf', 18)}", f"preset={job.get('preset', 'medium')}",
            "pix_fmt=yuv420p", f"g={int(round(fps))}", "acodec=pcm_s16le", "ar=48000", "channels=2", f"threads={threads}",
            "real_time=-1", "terminate_on_pause=1"]
    log = open(jdir / f"seg{seg['i']:03d}.log", "ab")
    p = subprocess.Popen(argv, env=K.env({**os.environ, "CUDA_VISIBLE_DEVICES": ""}), stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, cwd=job["project_dir"])
    last_progress, last_frame = time.time(), -1
    buf = b""
    while True:
        chunk = p.stderr.read1(4096) if hasattr(p.stderr, "read1") else p.stderr.read(4096)
        if not chunk:
            break
        log.write(chunk)
        buf = (buf + chunk)[-4096:]
        m = re.findall(rb"Current Frame:\s+(\d+)", buf)
        if m and int(m[-1]) != last_frame:
            last_frame = int(m[-1])
            last_progress = time.time()
            done = sum(s["b"] - s["a"] for s in read_json(jp)["segments"] if s["status"] == "DONE") + max(0, last_frame - seg["a"])
            update(jp, progress={"frames_done": done, "frames_total": job["frames"], "segment": seg["i"],
                                 "pct": round(100 * done / job["frames"], 1)})
        if time.time() - last_progress > STALL_S:
            p.kill()
            raise RuntimeError(f"segment {seg['i']} made no progress for {STALL_S}s (stall)")
        if read_json(jp).get("cancel"):
            p.kill()
            raise KeyboardInterrupt
    rc = p.wait()
    log.close()
    if rc != 0:
        raise RuntimeError(f"melt exited {rc} on segment {seg['i']}")
    n, want = frames_of(part), seg["b"] - seg["a"]
    if n != want:
        raise RuntimeError(f"segment {seg['i']} has {n} frames, expected {want}")
    asec = audio_seconds(part)
    if abs(asec - want / fps) > 2 / fps:
        raise RuntimeError(f"segment {seg['i']} audio {asec:.3f}s, expected {want / fps:.3f}s")
    os.replace(part, out)
    seg.update({"status": "DONE", "file": str(out), "sha256": sha256_file(out), "frames": n, "audio_s": round(asec, 3)})


def join(job: dict, jp: Path) -> dict:
    jdir = jp.parent
    lst = jdir / "concat.txt"
    lst.write_text("".join(f"file '{s['file']}'\n" for s in job["segments"]))
    target = Path(job["output"])
    part = target.with_name(target.stem + ".part" + target.suffix)
    r = subprocess.run([K.bin("ffmpeg"), "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c:v", "copy",
                        "-c:a", "aac", "-b:a", job.get("audio_bitrate", "192k"), "-ar", "48000", "-movflags", "+faststart",
                        str(part)], capture_output=True, text=True, env=K.env(), timeout=3600)
    if r.returncode != 0:
        raise RuntimeError("join failed: " + r.stderr[-400:])
    n = frames_of(part)
    if n != job["frames"]:
        raise RuntimeError(f"joined file has {n} frames, expected {job['frames']}")
    os.replace(part, target)
    return {"sha256": sha256_file(target), "frames": n, "bytes": target.stat().st_size}


def drive(jp: Path) -> int:
    job = update(jp, state="RUNNING", driver_pid=os.getpid(), started=read_json(jp).get("started") or time.time())
    try:
        for seg in job["segments"]:
            j = read_json(jp)
            if j.get("cancel"):
                raise KeyboardInterrupt
            cur = next(s for s in j["segments"] if s["i"] == seg["i"])
            if cur["status"] == "DONE" and Path(cur.get("file", "")).exists() and sha256_file(cur["file"]) == cur.get("sha256"):
                continue
            for attempt in range(SEG_RETRIES + 1):
                try:
                    render_segment(j, jp, cur)
                    break
                except KeyboardInterrupt:
                    raise
                except Exception as e:  # noqa: BLE001
                    cur.setdefault("errors", []).append(f"attempt {attempt + 1}: {e}")
                    if attempt == SEG_RETRIES:
                        segs = [cur if s["i"] == cur["i"] else s for s in read_json(jp)["segments"]]
                        update(jp, segments=segs)
                        raise
                    time.sleep(2 * (2 ** attempt))
            segs = [cur if s["i"] == cur["i"] else s for s in read_json(jp)["segments"]]
            update(jp, segments=segs)
        job = update(jp, state="JOINING")
        res = join(job, jp)
        update(jp, state="DONE", result=res, finished=time.time())
        return 0
    except KeyboardInterrupt:
        update(jp, state="CANCELLED", finished=time.time())
        return 130
    except Exception as e:  # noqa: BLE001
        update(jp, state="FAILED", error=str(e)[:1000], finished=time.time())
        return 1


# --- client side (used by the MCP server) ---------------------------------------------------------------------------
def free_bytes(path: Path) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def create(state: Path, project_path: Path, ass_text: str | None, output: str, *, frames: int, fps: float, ctx_ids: dict,
           crf=18, preset="medium", threads=6, min_free_gb=20.0) -> dict:
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    est = int(frames / fps * 25e6 / 8) * 3  # ~25 Mbit/s intermediate, ×3 for segments + join + output
    need = max(int(min_free_gb * 2 ** 30), est)
    if free_bytes(Path(output).parent) < need:
        raise RuntimeError(f"DISK_LOW: {free_bytes(Path(output).parent) / 2 ** 30:.1f} GiB free, need {need / 2 ** 30:.1f} GiB")
    jid = "r" + uuid.uuid4().hex[:10]
    jdir = state / "renders" / jid
    jdir.mkdir(parents=True)
    shutil.copyfile(project_path, jdir / "project.kdenlive")  # frozen snapshot: later edits do not reach this job
    if ass_text is not None:
        (jdir / "project.kdenlive.ass").write_text(ass_text, encoding="utf-8")
        # the snapshot's subtitle filter must read the snapshot's own sidecar
        x = (jdir / "project.kdenlive").read_text(encoding="utf-8")
        x = re.sub(r'(<property name="av.filename">)[^<]*(</property>)', r"\g<1>" + str(jdir / "project.kdenlive.ass") + r"\g<2>", x)
        (jdir / "project.kdenlive").write_text(x, encoding="utf-8")
    seg_len = int(round(SEGMENT_S * fps))
    segs = [{"i": i, "a": a, "b": min(frames, a + seg_len), "status": "PENDING"} for i, a in enumerate(range(0, frames, seg_len))]
    job = {"id": jid, "state": "QUEUED", "project": str(project_path), "project_sha256": sha256_file(project_path),
           "project_dir": str(project_path.parent), "output": output, "frames": frames, "fps": fps, "crf": crf,
           "preset": preset, "threads": threads, "segments": segs, "created": time.time(), "unit": units.unit_name("render", jid),
           **ctx_ids}
    atomic_write_json(jdir / "job.json", job)
    return job


def launch(state: Path, jid: str, *, runtime_max=6 * 3600) -> dict:
    jp = state / "renders" / jid / "job.json"
    job = read_json(jp)
    st = units.state(job["unit"])
    if st["active"] in ("active", "activating"):
        return {"already_running": True, **st}
    update(jp, cancel=False, state="QUEUED")
    # the driver runs in its own unit (outside any sandbox of the caller), so it is told where capkit is
    capkit_parent = str(Path(units.__file__).resolve().parent.parent)
    return units.start(job["unit"], [sys.executable, "-B", str(Path(__file__).resolve()), "drive", str(jp)],
                       env={"PYTHONPATH": capkit_parent, "PYTHONDONTWRITEBYTECODE": "1"},
                       log=jp.parent / "driver.log", memory_max="10G", cpu_quota="800%", runtime_max=runtime_max, nice=10)


def status(state: Path, jid: str) -> dict:
    jp = state / "renders" / jid / "job.json"
    job = read_json(jp)
    if not job:
        raise FileNotFoundError(jid)
    st = units.state(job["unit"])
    alive = st["active"] in ("active", "activating")
    if job["state"] in ("RUNNING", "JOINING", "QUEUED") and not alive and st.get("load") != "loaded":
        # the driver is gone without writing a final state: it crashed or was killed
        job = update(jp, state="INTERRUPTED", note="driver unit ended without a final state; resume keeps finished segments")
    job["unit_state"] = st
    job["owned_pids"] = units.pids(job["unit"])
    job["stale_s"] = round(time.time() - job.get("heartbeat", job["created"]), 1)
    return job


def cancel(state: Path, jid: str) -> dict:
    jp = state / "renders" / jid / "job.json"
    update(jp, cancel=True)
    job = read_json(jp)
    st = units.stop(job["unit"], wait=20)
    left = units.pids(job["unit"])
    if read_json(jp)["state"] not in ("DONE", "FAILED", "CANCELLED"):
        update(jp, state="CANCELLED", finished=time.time())
    for p in Path(jp.parent).glob("*.part.*"):
        p.unlink()
    return {"state": read_json(jp)["state"], "unit": st, "processes_left": left}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "drive":
        sys.exit(drive(Path(sys.argv[2])))
    print("usage: render.py drive <job.json>", file=sys.stderr)
    sys.exit(2)
