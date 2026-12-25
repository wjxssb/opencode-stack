"""Model-exact input preparation on the workstation's CPU.

``wemm-native --prepare-only`` is the model's own C++ front end (FFmpeg RGB decode, the processor's frame sampling and
resize, 16 kHz PCM16 → 128-bin log-mel in 30 s windows, the audio/video token layout). Running it here instead of on the
V100 host keeps the result bit-identical to what the runner would compute, and the V100 host needs no FFmpeg, no media
library and no originals. The audio layout reads only the audio GGUF's metadata, so a header-only copy is enough here.

A prepared directory becomes two things: the bundle (every file but request.json, as a deterministic tar.zst whose
sha256 names it: the same media prepared the same way is sent once) and the request (request.json, carried in the job).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile

PREP_VERSION = "wemm-prep-3"  # bump when anything below changes what the model sees (still frames: in the cache key)
# prep-3 (12-18): stills said to the model from what was produced (their shown time and stamp size), the window's
# visible part only; analyses made under prep-2 named the asked times and are not reused
# prep-2 (12-17): stills sized onto the image encoder's grid by the gateway (geometry.encoder_fit), crops exact

SYSTEM_PROMPT = "You are a helpful assistant."


class PrepareError(Exception):
    pass


def prepare(runner, out_dir, prompt, audio_header, video=None, audio=None, with_audio=True, fps=2.0, max_frames=64,
            total_pixels=4_194_304, max_new_tokens=1024, system=SYSTEM_PROMPT, timeout=600, images=()):
    """Run the model's own preparation. ``video`` with ``with_audio`` uses the soundtrack; ``audio`` alone is sound only."""
    if os.path.exists(out_dir) or os.path.exists(out_dir + ".evidence"):
        shutil.rmtree(out_dir + ".evidence", ignore_errors=True)
        if os.path.exists(out_dir):
            os.unlink(out_dir)
    args = [runner, "--prepare-only", "--output", out_dir, "--prompt", prompt, "--system", system,
            "--fps", str(fps), "--max-frames", str(max_frames), "--total-pixels", str(int(total_pixels)),
            "--max-new-tokens", str(max_new_tokens), "--audio-proj", audio_header]
    for im in images:
        # still frames at their own exact times (keyframes, crops): the runner places them before the video, the
        # prompt says which time each one is; the video stays uniformly sampled, so its time markers stay true
        args += ["--image", im]
    if video and with_audio:
        args += ["--video-audio", video]
    elif video:
        args += ["--video", video]
    elif audio:
        args += ["--audio", audio]
    elif images:
        pass
    else:
        raise PrepareError("nothing to prepare")
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, "LD_LIBRARY_PATH": os.path.join(os.path.dirname(os.path.dirname(runner)), "lib")})
    if p.returncode != 0:
        raise PrepareError((p.stderr or p.stdout).strip()[-800:])
    d = out_dir + ".evidence"
    with open(os.path.join(d, "request.json")) as f:
        request = json.load(f)
    if images:
        # still frames travel inside the bundle (the worker reads nothing outside it): copy them in and point the
        # request at the copies
        text = json.dumps(request)
        for n, im in enumerate(images):
            dest = os.path.join(d, f"still-{n:02d}{os.path.splitext(im)[1]}")
            shutil.copyfile(im, dest)
            text = text.replace(json.dumps(im)[1:-1], json.dumps(dest)[1:-1])
        request = json.loads(text)
        with open(os.path.join(d, "request.json"), "w") as f:
            json.dump(request, f)
    return d, request


def bundle(prep_dir, dest_dir, level=3):
    """Deterministic tar.zst of the prepared files (request.json excluded). Returns (sha256, path, bytes)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for root, dirs, files in os.walk(prep_dir):
            dirs.sort()
            for name in sorted(files):
                if name in ("request.json",) or name.endswith(".log"):
                    continue
                full = os.path.join(root, name)
                rel = os.path.relpath(full, prep_dir)
                info = tarfile.TarInfo(rel)
                info.size = os.path.getsize(full)
                info.mtime, info.uid, info.gid, info.mode = 0, 0, 0, 0o644
                info.uname = info.gname = ""
                with open(full, "rb") as f:
                    tar.addfile(info, f)
    z = subprocess.run(["zstd", "-q", f"-{level}", "-T4", "-c"], input=buf.getvalue(), capture_output=True)
    if z.returncode != 0:
        raise PrepareError("zstd failed: " + z.stderr.decode()[-200:])
    sha = hashlib.sha256(z.stdout).hexdigest()
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, sha + ".tar.zst")
    if not os.path.exists(path):
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(z.stdout)
        os.replace(tmp, path)
    return sha, path, len(z.stdout)


def chat_prompt(request, old_question, new_question):
    """The same prepared media with another question: only the user text after the media placeholders changes."""
    p = request["prompt"]
    tail = old_question + "<|im_end|>\n<|im_start|>assistant"
    j = p.rindex(tail)
    return p[:j] + new_question + p[j + len(old_question):]
