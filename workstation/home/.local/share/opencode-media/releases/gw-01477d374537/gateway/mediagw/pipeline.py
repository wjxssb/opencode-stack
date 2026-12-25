"""Analysis jobs: plan → cut → prepare (CPU, here) → bundle → V100 worker → parse → timeline, one segment at a time.

A job is durable: its segments and every finished analysis are in SQLite, so a job interrupted anywhere (gateway
restart, worker gone, cancel) resumes from the first segment without a valid result, and an identical request
(same content, span, budget, prompt, model) is answered from the cache without touching the card.
Preparation runs ahead of the card (``lookahead`` segments), so the V100 does not wait for the CPU.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import re
import math
import os
import queue
import shutil
import subprocess
import threading
import time
import traceback
import uuid

from . import avsync, features, geometry, ingest, plan, pointer, prepare, prompts, sampling
from . import store as store_mod
from . import trace as trace_mod
from . import claims
from .worker_client import WorkerClient, WorkerError

TERMINAL = ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED")


def new_id(prefix):
    return prefix + "-" + uuid.uuid4().hex[:16]


def _seen(req, seg, geo=None):
    """What the 9B was actually given for a segment: frame times in asset seconds and the frame size it encoded (the
    original's size is the asset's; this is the model's input), from the front end's own request; and, composed by
    geometry, where every picture it was given lies on the source (a screen's root): the video frames and each still."""
    m = (req or {}).get("native_video_metadata") or {}
    out = {"geometry": geo} if geo else {}
    if not m.get("source_frame_indices") or not m.get("fps"):
        return out
    return {**out, "seen_times": [round(seg["start"] + k / m["fps"], 3) for k in m["source_frame_indices"]],
            "model_input": {"clip_size": [m.get("width"), m.get("height")], "frame_size": [m.get("resized_width"), m.get("resized_height")],
                            "grid_thw": m.get("grid_thw"), "visual_tokens": (lambda g: g[0] * g[1] * g[2] // 4 if g else None)(m.get("grid_thw"))}}


# a question about what is heard (sound events, silence, beeps): the signal measures it
SOUNDY = re.compile(r"(?i)\b(?:sound|audio|audible|hear|heard|beep|click|pop|bang|knock|tone|noise|silen(?:t|ce)|music)\w*|声|听|音|静", re.I)
# a question about sound against picture: lip sync, a sound late or early, audio/video offset, drift
SYNCY = re.compile(r"sync|lip|offset|out of step|late|early|drift|delay|音画|同步|口型|延迟|提前|错位", re.I)



MAX_KEYFRAMES = 10     # still frames (exact times, crops at source size) given with a span's video
DENSE_MAX_FPS = 12.0   # dense sampling of a short span: at most this many frames a second (and the budget's frame cap)

def crop_fractions(crop, asset):
    """A close look's region as fractions of the frame, from fractions 0-1 or source pixels (the convention media_look
    uses). Pixels used to be clamped to fractions without a word: [3000,1780,840,360] became the whole frame."""
    try:
        x, y, w, h = (float(v) for v in crop)
    except (TypeError, ValueError):
        raise ValueError("crop is [x, y, w, h]: source pixels, or fractions 0-1 of the frame")
    if not all(0 <= v <= 1 for v in (x, y, w, h)):
        video = ((asset.get("probe") or {}).get("video") or [{}])[0]
        W, H = video.get("width"), video.get("height")
        if abs(int(video.get("rotation") or 0)) % 180 == 90:
            W, H = H, W                     # pixels of the picture as it is shown (upright), as everything else here
        if not W or not H:
            raise ValueError("crop in pixels needs a video with a known size; give fractions 0-1 of the frame")
        x, y, w, h = x / W, y / H, w / W, h / H
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x >= 1 or y >= 1 or x + w > 1.001 or y + h > 1.001:
        raise ValueError(f"crop {list(crop)} is not inside the frame (source pixels, or fractions 0-1 of the frame)")
    return [round(x, 6), round(y, 6), round(min(w, 1 - x), 6), round(min(h, 1 - y), 6)]


class Pipeline:
    def __init__(self, cfg, store, log):
        self.cfg, self.store, self.log = cfg, store, log
        self.worker = WorkerClient(cfg["worker_socket"], cfg["worker_token_file"])
        self.q = queue.PriorityQueue()
        self.cancel = {}  # job_id -> Event
        self.current = {}  # job_id -> worker job id in flight
        self.listeners = []  # callables(event dict) for SSE
        self.lock = threading.Lock()
        self.prep_pool = cf.ThreadPoolExecutor(max_workers=cfg.get("prepare_workers", 2), thread_name_prefix="prep")
        self.holds = {}  # session_id -> last refresh
        self.model_fp = None
        threading.Thread(target=self._loop, name="jobs", daemon=True).start()
        threading.Thread(target=self._hold_loop, name="holds", daemon=True).start()
        self._resume_interrupted()

    # ------------------------------------------------------------------ events
    def emit(self, job_id, kind, **fields):
        ev = {"t": round(time.time(), 3), "job_id": job_id, "kind": kind, **fields}
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:
                pass
        return ev

    # ------------------------------------------------------------------ public
    def submit(self, asset_id, kind, question=None, start=None, end=None, budget=None, session_id=None, trace_id=None,
               priority="interactive", options=None, parent_job=None, trace=None, claim=None):
        """`claim(job_id)`: whoever asked takes the job as its own before anything can run it, so its end finds its owner
        however soon it comes; a claim that refuses (raises) leaves the job cancelled and never run."""
        a = self.store.asset(asset_id)
        if not a:
            raise ValueError("unknown asset " + asset_id)
        if kind not in ("overview", "ask", "listen", "detail"):
            raise ValueError("kind is overview, ask, listen or detail")
        if a["kind"] == "audio" and kind in ("overview", "detail"):
            kind = "listen" if kind == "overview" else kind
        options = dict(options or {})
        options["budget"] = budget or {"overview": "watch", "ask": "watch", "listen": "listen", "detail": "detail"}[kind]
        if isinstance(trace, dict) and trace:
            options["trace"] = {k: v for k, v in trace.items() if isinstance(v, (str, int, float))}
        if options["budget"] not in plan.BUDGETS:
            raise ValueError("budget is one of " + ", ".join(plan.BUDGETS))
        if options.get("dense_fps") is not None:
            # a short span whose events are briefer than the budget's sampling (a 0.2 s dialog between 4 fps samples):
            # the recording's own frames, more of them; never more frames or pixels than the budget allows
            d = float(options["dense_fps"])
            if not (0 < d <= DENSE_MAX_FPS) or kind not in ("ask", "detail") or start is None or end is None:
                raise ValueError(f"dense_fps is for an ask or detail of a given span, at most {DENSE_MAX_FPS} fps")
            options["dense_fps"] = d
        if options.get("crop") is not None:
            options["crop"] = crop_fractions(options["crop"], a)
        if options.get("keyframes") is not None:
            kf = options["keyframes"]
            if not isinstance(kf, list) or len(kf) > MAX_KEYFRAMES or kind not in ("ask", "detail"):
                raise ValueError(f"keyframes: at most {MAX_KEYFRAMES}, for an ask or detail")
            clean = []
            for k in kf:
                crop = k.get("crop")
                if crop is not None and not (isinstance(crop, list) and len(crop) == 4 and all(int(v) >= 0 for v in crop)):
                    raise ValueError("a keyframe's crop is [x, y, w, h] in source pixels")
                clean.append({"t": round(float(k["t"]), 3), "crop": [int(v) for v in crop] if crop else None,
                              "label": str(k.get("label") or "")[:200],
                              **({"role": k["role"], "moment": int(k["moment"])} if k.get("role") in sampling.ROLE
                                 and k.get("moment") is not None else {})})
            options["keyframes"] = clean
        if options.get("adaptive") is not None:
            # sampling.plan_span's plan (clip pixels, no picture contract): the prompt is said from it and from the
            # stills produced for the job (pipeline._prepare), never before them
            ad = options["adaptive"]
            if (not isinstance(ad, dict) or not isinstance(options.get("keyframes"), list) or kind != "ask"
                    or not (isinstance(ad.get("size"), list) and len(ad["size"]) == 2 and all(int(v) > 0 for v in ad["size"]))
                    or not isinstance(ad.get("moments", []), list) or not isinstance(ad.get("tracks", []), list)):
                raise ValueError("adaptive: sampling.plan_span's plan, with its keyframes, for an ask")
        job = {"job_id": new_id("job"), "asset_id": asset_id, "kind": kind, "question": question,
               "span_start": start, "span_end": end, "session_id": session_id,
               "trace_id": trace_id or (options.get("trace") or {}).get("trace_id") or new_id("tr"),
               "priority": priority, "options": options, "parent_job": parent_job, "state": "QUEUED"}
        self.store.put_job(job)
        self.cancel[job["job_id"]] = threading.Event()
        if claim is not None:
            try:
                claim(job["job_id"])
            except BaseException:
                self.store.update_job(job["job_id"], state="CANCELLED")
                self.cancel.pop(job["job_id"], None)
                raise
        self.q.put((0 if priority == "interactive" else 1, time.time(), job["job_id"]))
        self.emit(job["job_id"], "state", state="QUEUED")
        if session_id:
            self.touch_session(session_id)
        return self.store.job(job["job_id"])

    def cancel_job(self, job_id, *, defer_worker=False):
        """Signal cancellation locally. WorkerClient.run also observes this
        event and cancels the remote job on its next bounded poll. A timed-out
        camera turn must not wait on a second synchronous worker RPC."""
        j = self.store.job(job_id)
        if not j:
            return None
        ev = self.cancel.setdefault(job_id, threading.Event())
        ev.set()
        wj = self.current.get(job_id)
        if wj and not defer_worker:
            try:
                self.worker.cancel(wj)
            except WorkerError:
                pass
        if j["state"] == "QUEUED":
            self.store.update_job(job_id, state="CANCELLED")
            self.emit(job_id, "state", state="CANCELLED")
        return self.store.job(job_id)

    def resume_job(self, job_id):
        j = self.store.job(job_id)
        if not j or j["state"] not in ("FAILED", "CANCELLED", "PARTIAL", "INTERRUPTED"):
            return j
        self.cancel[job_id] = threading.Event()
        self.store.update_job(job_id, state="QUEUED", error=None)
        self.q.put((0, time.time(), job_id))
        self.emit(job_id, "state", state="QUEUED", resumed=True)
        return self.store.job(job_id)

    def _resume_interrupted(self):
        for j in self.store.jobs(states=("QUEUED", "PLANNING", "RUNNING"), limit=500):
            if (j.get("options") or {}).get("live"):          # asked by a Live that ended with the gateway: nobody waits for it
                self.store.update_job(j["job_id"], state="CANCELLED")
                continue
            self.store.update_job(j["job_id"], state="QUEUED")
            self.cancel[j["job_id"]] = threading.Event()
            self.q.put((0 if j.get("priority") == "interactive" else 1, j["created"], j["job_id"]))
            self.log("resume", job=j["job_id"], why="gateway restarted while the job was in flight")

    # ------------------------------------------------------------------ watching sessions keep the model loaded
    def touch_session(self, session_id):
        with self.lock:
            self.holds[session_id] = time.time()

    def end_session(self, session_id):
        with self.lock:
            had = self.holds.pop(session_id, None)
        if had:
            try:
                self.worker.release_hold("s-" + _slug(session_id))
            except WorkerError:
                pass
        return bool(had)

    def _hold_loop(self):
        ttl = self.cfg.get("session_hold_s", 180)
        while True:
            time.sleep(30)
            now = time.time()
            with self.lock:
                live = {s: t for s, t in self.holds.items() if now - t < ttl}
                gone = [s for s in self.holds if s not in live]
                self.holds = live
            for s in gone:
                try:
                    self.worker.release_hold("s-" + _slug(s))
                except WorkerError:
                    pass
            for s, t in live.items():
                try:
                    self.worker.hold("s-" + _slug(s), s, ttl_s=max(60, ttl - (now - t)))
                except WorkerError:
                    pass

    # ------------------------------------------------------------------ model identity
    def encoder(self, m=None):
        """The worker's image encoder contract (geometry.encoder) in the model identity m (default: the last one the
        worker said), None when the worker does not say it or cannot be asked."""
        try:
            return geometry.encoder(m if m is not None else self.model())
        except Exception:  # noqa: BLE001 - unknown is the answer, and nothing mapped is built on it
            return None

    def model(self, refresh=False):
        """The worker's profile and image encoder contract as it last said them; refresh asks it again. A job takes
        its own snapshot (model_now) and everything it makes is built on that one: the pictures' sizes, their geometry,
        the cache key, and the contract the worker is asked to hold to when it runs them."""
        if self.model_fp is None or refresh:
            caps = self.worker.capabilities()
            prof = next(p for p in caps["profiles"] if p["id"] == (self.cfg.get("profile") or caps.get("default_profile")))
            self.model_fp = {"profile": prof["id"], "repo": prof.get("repo"), "revision": prof.get("revision"),
                             "quant": prof.get("quant"), "files_sha256": prof.get("files_sha256"), "engine": caps.get("engine"),
                             "worker": caps.get("worker"),
                             # how its image encoder resizes pictures (None from a worker that does not say)
                             "image": prof.get("image")}
        return self.model_fp

    def model_now(self):
        """Snapshot the current worker. A replacement may predate IMAGE_CONTRACT_CHANGED.
        If a refresh fails, retain the profile for inference, never its old grid or mapped cache key."""
        try:
            return self.model(refresh=True)
        except Exception:  # noqa: BLE001
            if self.model_fp is None:
                raise
            return {**self.model_fp, "image": None}

    # ------------------------------------------------------------------ the loop
    def _loop(self):
        while True:
            _, _, job_id = self.q.get()
            j = self.store.job(job_id)
            if not j or j["state"] in TERMINAL:
                continue
            try:
                self._run(j)
            except Exception as e:
                self.log("job_error", job=job_id, error=repr(e), tb=traceback.format_exc()[-1500:])
                self.store.update_job(job_id, state="FAILED", error={"code": "GATEWAY_ERROR", "message": repr(e)[:500]})
                self.emit(job_id, "state", state="FAILED", error=repr(e)[:300])

    def _segments(self, j, a):
        """The plan for this job's span; scene cuts and quiet points are measured once per asset and kept."""
        opts = j["options"]
        budget = opts["budget"]
        has_video = a["kind"] == "video" and not opts.get("audio_only")
        has_audio = bool(a["probe"]["audio"]) and not opts.get("mute")
        start = j["span_start"] or 0.0
        end = j["span_end"] if j["span_end"] is not None else a["duration"]
        if j["kind"] in ("ask", "detail") and end - start <= plan.BUDGETS[budget]["seg_s"] * 1.5:
            segs = plan.segments(a["duration"], budget, start=start, end=end, has_video=has_video, has_audio=has_audio)
            segs = [dict(segs[0], end=round(end, 3))] if segs else []
            if segs and has_video:  # one segment for the whole asked span
                b = plan.BUDGETS[budget]
                dur = end - start
                hi = b["fps_hi"]
                if opts.get("dense_fps"):
                    src = (((a.get("probe") or {}).get("video") or [{}])[0] or {}).get("fps") or DENSE_MAX_FPS
                    hi = max(hi, min(float(opts["dense_fps"]), float(src), DENSE_MAX_FPS))
                segs[0]["max_frames"] = int(min(b["max_frames"], max(8, dur * hi)))
                segs[0]["fps"] = round(min(hi, max(b["fps_lo"], segs[0]["max_frames"] / max(dur, 1e-6))), 3)
                segs[0]["pixels"] = int(b["pixels"] * segs[0]["max_frames"] / b["max_frames"])
            return segs
        meta = self.store.one("SELECT v FROM meta WHERE k=?", ("cuts:" + a["asset_id"],))
        if meta:
            m = json.loads(meta["v"])
        else:
            self.emit(j["job_id"], "progress", stage="measuring scene cuts and quiet points")
            m = {"cuts": plan.scene_cuts(a["path"], a["duration"], stream=opts.get("video_stream", 0)) if has_video else [],
                 "quiet": plan.quiet_points(a["path"], stream=opts.get("audio_stream", 0)) if has_audio else []}
            self.store.x("INSERT OR REPLACE INTO meta(k, v) VALUES(?,?)", ("cuts:" + a["asset_id"], json.dumps(m)))
        return plan.segments(a["duration"], budget, m["cuts"], m["quiet"], start, end, has_video, has_audio)

    # a worker job lost with the worker (crash, restart) or the link: retried once the worker answers again
    WORKER_GONE = ("WORKER_UNREACHABLE", "WORKER_LINK_DOWN", "UNKNOWN_JOB")

    def _wait_worker(self, cancel, limit_s=None):
        """True once the worker answers its health check; False on cancel or after limit_s (default 120 s: a systemd
        restart of the worker takes about 11 s)."""
        end = time.time() + (limit_s or self.cfg.get("worker_wait_s", 120))
        while time.time() < end and not cancel.is_set():
            try:
                self.worker.health()
                return True
            except WorkerError:
                cancel.wait(3)
        return False

    def _measure(self, a, seg, stream):
        """Signal measurements of a span, kept per asset like the scene cuts: they feed the prompt (and so the cache
        key), and decoding the sound again made every cached listen cost seconds of CPU."""
        k = f"feat:{features.VERSION}:{a['asset_id']}:{seg['start']}:{seg['end']}:{stream}"
        row = self.store.one("SELECT v FROM meta WHERE k=?", (k,))
        if row:
            v = json.loads(row["v"])
            return v["f"], v["l"]
        f = features.analyse(a["path"], seg["start"], seg["end"], stream)
        l = features.loudness(a["path"], seg["start"], seg["end"], stream)
        self.store.x("INSERT OR REPLACE INTO meta(k, v) VALUES(?,?)", (k, store_mod._dumps({"f": f, "l": l})))
        return f, l

    def _pointer_note(self, a, seg):
        """A screen recording's pointer track (pointer.jsonl beside it, from the visual sandbox) for this clip."""
        cache = self.__dict__.setdefault("_pointer_rows", {})
        if a["asset_id"] not in cache:
            try:
                cache[a["asset_id"]] = pointer.sidecar(self.store, a)
            except Exception as e:  # noqa: BLE001 - the clip is analysed without it
                self.log("pointer_failed", error=repr(e))
                cache[a["asset_id"]] = None
        rows = cache[a["asset_id"]]
        return pointer.note(rows, seg["start"], seg["end"]) if rows else None

    def _prompt(self, j, a, seg):
        p, mode = self._prompt_plain(j, a, seg)
        if mode != "listen" and a.get("kind") != "audio":
            extra = self._pointer_note(a, seg)
            if extra:
                p = p + "\n\n" + extra
        return p, mode

    def _prompt_plain(self, j, a, seg):
        if j["kind"] in ("ask",) or (j["kind"] == "detail" and j.get("question")):
            if seg.get("audio") and a.get("kind") != "audio" and SYNCY.search(j["question"] or ""):
                # sound against picture, measured from the file before the model answers (it sees a few frames a
                # second and cannot tell 100 ms)
                try:
                    seg.setdefault("measured", {})["av_sync"] = avsync.measure(a["path"], seg["start"], seg["end"],
                                                                               j["options"].get("audio_stream", 0))
                except Exception as e:
                    self.log("measure_failed", what="av_sync", error=repr(e))
            if seg.get("audio") and SOUNDY.search(j["question"] or ""):
                # a question about sounds: the signal's own events go on the timeline and check the answer's times
                try:
                    seg.setdefault("measured", {})["sound_events"] = features.sound_events(
                        a["path"], seg["start"], seg["end"], j["options"].get("audio_stream", 0))
                except Exception as e:
                    self.log("measure_failed", error=repr(e))
            if j["options"].get("adaptive"):
                # the adaptive plan's prompt is said from the stills once they are made (_prepare: sampling.render)
                return prompts.ask_prompt(sampling.STILLS), "ask"
            return prompts.ask_prompt(j["question"], seg["start"], seg["end"] - seg["start"]), "ask"
        if j["kind"] == "listen" or a["kind"] == "audio" or j["options"].get("audio_only"):
            meas = None
            if j["options"].get("measure", True):
                try:
                    f, l = self._measure(a, seg, j["options"].get("audio_stream", 0))
                    seg["measured"] = {**f, **l}
                    try:
                        seg["measured"]["sound_events"] = features.sound_events(a["path"], seg["start"], seg["end"],
                                                                                j["options"].get("audio_stream", 0))
                    except Exception as e:
                        self.log("measure_failed", what="sound_events", error=repr(e))
                    bits = []
                    if f.get("tempo_bpm"):
                        bits.append(f"tempo about {f['tempo_bpm']} BPM (confidence {f['tempo_confidence']})")
                    if f.get("key"):
                        bits.append(f"key estimate {f['key']} (confidence {f['key_confidence']})")
                    if l.get("integrated_lufs") is not None:
                        bits.append(f"loudness {l['integrated_lufs']} LUFS, range {l['range_lu']} LU")
                    if f.get("stereo_width") is not None:
                        bits.append(f"stereo width {f['stereo_width']} (0 = mono)")
                    meas = "; ".join(bits)
                except Exception as e:
                    self.log("measure_failed", error=repr(e))
            return prompts.listen_prompt(meas), "listen"
        return prompts.watch_prompt(), "watch"

    def _cache_key(self, a, seg, prompt, j, m=None):
        m = m if m is not None else self.model()
        k = json.dumps({"asset": a["asset_id"], "s": seg["start"], "e": seg["end"], "fps": seg["fps"], "f": seg["max_frames"],
                        "px": seg["pixels"], "audio": seg["audio"], "vs": j["options"].get("video_stream", 0),
                        "as": j["options"].get("audio_stream", 0), "crop": j["options"].get("crop"), "prompt": prompt,
                        "keyframes": j["options"].get("keyframes"),
                        # the adaptive plan and the question its prompt is said with (sampling.render, in _prepare)
                        **({"adaptive": j["options"]["adaptive"], "question": j["question"]}
                           if j["options"].get("adaptive") else {}),
                        # where the pictures lie on their screen (a point is answered in them, a region rendered in them)
                        # (and when: the points' moments come from its clock)
                        **({"geo": j["options"]["geometry"]} if isinstance(j["options"].get("geometry"), dict) else {}),
                        "model": [m["profile"], m["files_sha256"], m["engine"]], "prep": prepare.PREP_VERSION,
                        # the encoder's resize limits decide the stills' size and the geometry of every picture
                        "image": self.encoder(m),
                        "plan": plan.PLAN_VERSION, "tokens": self._max_tokens(j, seg),
                        # an analysis with measurements carries them and its checks: one made before sound events were
                        # measured (12-09) is not reused for one that would have them
                        **({"measured": sorted(seg["measured"])} if seg.get("measured") else {})}, sort_keys=True)
        return hashlib.sha256(k.encode()).hexdigest()

    # Output tokens per second of the span, by budget (2026-12-08, measured: a 180 s glance segment of a dialogue
    # film needed ~1600 tokens to reach its end, 60-69 s watch segments 1100-1400+): a fixed 1400 stopped describing
    # 15-20 s before the end of every glance segment. Clamped so that one segment's decode stays under ~45 s.
    TOKENS_PER_S = {"glance": 12, "watch": 26, "detail": 40, "listen": 10}

    def _max_tokens(self, j, seg=None):
        if j["options"].get("max_new_tokens"):
            return int(j["options"]["max_new_tokens"])
        if j["kind"] == "ask":
            return 1200
        dur = (seg["end"] - seg["start"]) if seg else 60.0
        rate = self.TOKENS_PER_S.get(j["options"].get("budget") or "watch", 26)
        return int(min(2800, max(1400, math.ceil(rate * dur))))

    def _prepare(self, j, a, seg, idx, prompt, m=None):
        """Cut the clip, run the model's own front end, bundle. Runs in the prep pool, ahead of the card. m: the job's
        model identity (model_now); the pictures are sized for its encoder contract and the bundle is bound to it."""
        model = m if m is not None else self.model()
        work = os.path.join(self.store.root, "work", j["job_id"], f"{idx:04d}")
        os.makedirs(work, exist_ok=True)
        has_video = seg["max_frames"] > 0
        vs = j["options"].get("video_stream", 0)
        src_fps = ((a.get("probe") or {}).get("video") or [{}] * (vs + 1))[vs].get("fps") if has_video else None
        # the frame as ffmpeg decodes it (turned upright: a phone video's rotation applied), the size every crop, scale
        # and still below is computed in
        size, turned = ingest.shown_size(a["path"], vs) if has_video or j["options"].get("keyframes") else (None, 0)
        detail = j["options"]["budget"] == "detail"
        clip = plan.cut_clip(a["path"], os.path.join(work, "clip.mp4"), seg["start"], seg["end"],
                             vs, j["options"].get("audio_stream", 0), has_video, seg["audio"],
                             detail=detail, crop=j["options"].get("crop"),
                             rate=plan.clip_fps(seg["fps"], src_fps) if has_video else None, size=size)
        enc = self.encoder(model)                  # the worker's own resize limits; None: not known
        source = self._geometry(j, size)
        wall0 = ((source or {}).get("clock") or {}).get("captured_at")
        images, stills, made = [], [], []
        for n, k in enumerate(j["options"].get("keyframes") or []):
            # the frame shown at time t of the asset, exactly (output seeking decodes up to it), cut at source size and
            # brought onto the image encoder's grid here (geometry.encoder_fit), so the model's own resize keeps it as
            # it is and its geometry is the picture the model encodes
            out = os.path.join(work, f"key-{n:02d}.png")
            box = None
            if k.get("crop") and size:
                x, y = min(max(0, k["crop"][0]), size[0] - 1), min(max(0, k["crop"][1]), size[1] - 1)
                box = [x, y, max(1, min(k["crop"][2], size[0] - x)), max(1, min(k["crop"][3], size[1] - y))]
            fit = geometry.encoder_fit((box[2], box[3]) if box else size, enc) if size and enc else None
            vf = (["crop={2}:{3}:{0}:{1}:exact=1".format(*box)] if box else
                  ["crop={2}:{3}:{0}:{1}".format(*k["crop"])] if k.get("crop") else [])
            vf += [f"scale={fit[0]}:{fit[1]}:flags=lanczos"] if fit else []
            # the time is the written frame's own (the first at or after the one asked: a decimated screen recording
            # has no frame at most times), read from that frame as it was decoded
            shown = ingest.frame_at(a["path"], k["t"], out, vf)
            images.append(out)
            when = {"t": shown, **({"asked": k["t"]} if abs(shown - k["t"]) > 5e-4 else {})}
            made.append(dict(when, geometry=None))
            if source is not None and fit:
                st = geometry.scaled(geometry.cropped(source, box) if box else source, fit)
                stills.append({"image": n + 1, **when, "label": k.get("label"), "size": list(fit),
                               "geometry": geometry.retimed(st, None if wall0 is None else round(wall0 + shown, 3))})
                made[-1]["geometry"] = stills[-1]["geometry"]
            elif source is not None:
                # the worker did not say how its encoder resizes pictures: what the model sees of this still is unknown
                stills.append({"image": n + 1, **when, "label": k.get("label"), "geometry": None,
                               "unknown": "the worker does not say its image encoder's limits: the size the model saw is not known"})
        kf = j["options"].get("keyframes") or []
        if kf or j["options"].get("adaptive") is not None:
            # what the model is told of each still (its size, the time it shows, before/at a moment) and the
            # measurements in its pixels: said here, from the stills just made on this job's contract (one place:
            # sampling.say_stills), so a renegotiated contract or a frame other than the one asked re-says them
            if j["options"].get("adaptive") is not None:
                text, labels = sampling.render(j["options"]["adaptive"], j["question"], kf, made, seg["start"])
                prompt = prompt.replace(sampling.STILLS, text)
            else:
                lines, labels = sampling.say_stills(kf, made, seg["start"])
                prompt = "\n".join(lines) + "\n\n" + prompt
            for s in stills:
                s["label"] = labels[s["image"] - 1]
        t0 = time.monotonic()
        d, req = prepare.prepare(self.cfg["prepare_runner"], os.path.join(work, "prep"), prompt, self.cfg["audio_header"],
                                 images=images,
                                 video=clip if has_video else None, audio=None if has_video else clip, with_audio=seg["audio"],
                                 fps=seg["fps"] or 2.0, max_frames=max(seg["max_frames"], 1), total_pixels=max(seg["pixels"], 1),
                                 max_new_tokens=self._max_tokens(j, seg))
        prep_s = time.monotonic() - t0
        geo = None
        if source is not None:
            geo = {"source": source, "stills": stills, "encoder": enc, **({"turned": turned} if turned else {})}
            m = req.get("native_video_metadata") or {}
            if has_video and size and m.get("width") and m.get("resized_width"):
                # the clip as the front end decoded it (its own size), then the front end's resize: what the model sees
                box, _ = geometry.clip_plan(size, 1280, detail, j["options"].get("crop"))
                cst = geometry.clip_stamp(source, box, (m["width"], m["height"]))
                at0 = None if wall0 is None else round(wall0 + seg["start"], 3)
                frame = geometry.model_frame(cst, (m["resized_width"], m["resized_height"]), enc)
                # the frames the model was given, in clip seconds, in the pairs the encoder merges (each marked in the
                # prompt by its mean time): a time the model names is one of these or it names nothing it saw
                times = [k / float(m["fps"]) for k in m.get("source_frame_indices") or []] if m.get("fps") else []
                geo["video"] = {"geometry": None if frame is None else geometry.retimed(frame, at0), "wall0": at0, "clip": cst,
                                "frame_size": [m["resized_width"], m["resized_height"]],
                                "pairs": [times[i:i + 2] for i in range(0, len(times), 2)],
                                **({} if frame is not None else {"unknown": "the worker's image encoder may resize these frames "
                                    "again (its limits are not known, or the frames exceed them): where the model looked is not known"})}
        if "⟦" in prompt:
            # what the question says in screen pixels, said in the pixels of the frames the model was just given
            req = dict(req, prompt=prepare.chat_prompt(req, prompt, geometry.render(prompt, ((geo or {}).get("video") or {}).get("geometry"))))
        sha, path, n = prepare.bundle(d, os.path.join(self.store.root, "bundles"))
        return {"prep_dir": d, "request": req, "sha": sha, "bundle": path, "bytes": n, "prep_s": round(prep_s, 2), "work": work,
                "geometry": geo, "model": model}

    def _geometry(self, j, size):
        """The asset's opencode.screen-geometry/1 stamp: the one its job was given (a screen recording's, a Live ring
        clip's), at the file's own size; for any other video its own pixels (no display: its points stay source pixels)."""
        st = geometry.parse(j["options"].get("geometry")) if j["options"].get("geometry") else None
        if st is None:
            return geometry.source(size) if size else None
        if size and tuple(st["image_size"]) != tuple(size):
            st = geometry.scaled(st, size)
        return st

    def _run(self, j):
        job_id = j["job_id"]
        cancel = self.cancel.setdefault(job_id, threading.Event())
        a = self.store.asset(j["asset_id"])
        if not a or not os.path.exists(a["path"]):
            raise RuntimeError("the asset's file is gone: " + (a or {}).get("path", "?"))
        self.store.update_job(job_id, state="PLANNING")
        self.emit(job_id, "state", state="PLANNING")
        segs = self._segments(j, a)
        plan_id = j["job_id"]
        self.store.put_segments(a["asset_id"], plan_id, segs)
        prompts_ = [self._prompt(j, a, s) for s in segs]
        # the worker's identity and image encoder contract now, for this job: its pictures are sized for it, its cache
        # key names it, and the worker is held to it when each segment runs
        now = {"m": self.model_now()}
        keys = [self._cache_key(a, s, p, j, now["m"]) for s, (p, _) in zip(segs, prompts_)]
        done = [self.store.cached(k) for k in keys]
        progress = {"total": len(segs), "done": sum(1 for d in done if d), "segments": [
            {"start": s["start"], "end": s["end"], "state": "CACHED" if d else "PENDING", "analysis_id": d and d["analysis_id"]}
            for s, d in zip(segs, done)]}
        self.store.update_job(job_id, state="RUNNING", progress=progress)
        self.emit(job_id, "state", state="RUNNING", progress=progress)
        if j.get("session_id"):
            self.touch_session(j["session_id"])
        pending = [i for i, d in enumerate(done) if not d]
        look = self.cfg.get("lookahead", 2)
        futures = {}

        def ahead(k):
            for i in pending[k:k + look + 1]:
                if i not in futures:
                    futures[i] = self.prep_pool.submit(self._prepare, j, a, segs[i], i, prompts_[i][0], now["m"])
        results = []
        for k, i in enumerate(pending):
            if cancel.is_set():
                break
            ahead(k)
            seg = segs[i]
            progress["segments"][i]["state"] = "PREPARING"
            self.emit(job_id, "segment", idx=i, state="PREPARING", start=seg["start"], end=seg["end"])
            try:
                p = futures.pop(i).result()
                if p["model"].get("image") != now["m"].get("image"):
                    # prepared ahead for the contract the worker had before it said another: prepare it for this one
                    shutil.rmtree(p["work"], ignore_errors=True)
                    p = self._prepare(j, a, seg, i, prompts_[i][0], now["m"])
            except Exception as e:
                progress["segments"][i].update(state="FAILED", error=repr(e)[:300])
                self.store.update_job(job_id, progress=progress)
                self.emit(job_id, "segment", idx=i, state="FAILED", error=repr(e)[:300])
                continue
            wjid = f"{job_id}-s{i:04d}-{uuid.uuid4().hex[:6]}"

            def spec_of(p):
                # "image": the encoder contract this bundle's pictures were sized for, as the worker said it; a worker
                # that now has another one refuses the job (IMAGE_CONTRACT_CHANGED) instead of resizing them its way
                return {"job_id": wjid, "request": p["request"], "prep_root": p["prep_dir"], "profile": p["model"]["profile"],
                        # A worker checks every explicit grid, including null. Without a
                        # known grid we prepared no mapped points, so make no grid claim.
                        **({"image": enc} if (enc := self.encoder(p["model"])) else {}),
                        "priority": j.get("priority", "interactive"), "trace_id": j["trace_id"], "session_id": j.get("session_id"),
                        "asset_id": a["asset_id"], "segment": i, "max_new_tokens": self._max_tokens(j, seg),
                        **({"trace": trace_mod.child(j["options"].get("trace"), job_id, i)} if (j.get("options") or {}).get("trace") else {})}
            spec = spec_of(p)
            self.current[job_id] = wjid
            progress["segments"][i]["state"] = "QUEUED"

            def on_state(w, i=i):
                progress["segments"][i]["state"] = w["state"]
                progress["segments"][i]["busy_reason"] = w.get("busy_reason")
                self.store.update_job(job_id, progress=progress)
                self.emit(job_id, "segment", idx=i, state=w["state"], busy_reason=w.get("busy_reason"), timings=w.get("timings"))
            attempt, waited, renewed = 0, False, False
            while True:
                attempt += 1
                try:
                    w = self.worker.run(dict(spec, job_id=f"{wjid}-r{attempt}") if attempt > 1 else spec, p["sha"], p["bundle"],
                                        poll_s=5, on_state=on_state, cancelled=cancel.is_set)
                except WorkerError as e:
                    w = {"state": "FAILED", "error": {"code": e.code, "message": e.message}}
                code = (w.get("error") or {}).get("code")
                if code == "IMAGE_CONTRACT_CHANGED" and not renewed and not cancel.is_set():
                    # the worker now resizes pictures another way (restarted with other settings): what was prepared
                    # would be encoded at other sizes than its geometry says. Ask it again and prepare the segment anew
                    # for the contract it has; this and the later segments' keys name the new one.
                    renewed = True
                    self.log("image_contract_changed", job=job_id, segment=i, was=p["model"].get("image"))
                    shutil.rmtree(p["work"], ignore_errors=True)
                    now["m"] = self.model_now()
                    for n in pending[k + 1:]:
                        keys[n] = self._cache_key(a, segs[n], prompts_[n][0], j, now["m"])
                    keys[i] = self._cache_key(a, seg, prompts_[i][0], j, now["m"])
                    try:
                        p = self._prepare(j, a, seg, i, prompts_[i][0], now["m"])
                    except Exception as e:  # noqa: BLE001
                        w = {"state": "FAILED", "error": {"code": "PREPARE_FAILED", "message": repr(e)[:300]}}
                        p = None
                        break
                    spec = spec_of(p)
                    continue
                if not waited and code in self.WORKER_GONE and not cancel.is_set():
                    # the worker went away mid-segment (crash, restart, link): wait for it to be back, then run it again
                    waited = True
                    self.emit(job_id, "segment", idx=i, state="WAITING_FOR_WORKER", error=w.get("error"))
                    if self._wait_worker(cancel):
                        self.log("retry", job=job_id, segment=i, why=code)
                        continue
                break
            self.current.pop(job_id, None)
            if p is not None:
                shutil.rmtree(p["work"], ignore_errors=True)
            if w["state"] != "COMPLETED":
                progress["segments"][i].update(state=w["state"], error=w.get("error"))
                self.store.update_job(job_id, progress=progress)
                self.emit(job_id, "segment", idx=i, state=w["state"], error=w.get("error"))
                if w["state"] == "CANCELLED" or cancel.is_set():
                    break
                if (w.get("error") or {}).get("code") in ("WORKER_LINK_DOWN", "WORKER_UNREACHABLE"):
                    break  # the rest would fail the same way; the job resumes later from here
                continue
            text = (w.get("result") or {}).get("text") or ""
            mode = prompts_[i][1]
            if mode == "ask":
                entries = prompts.answer_entries(text, seg["start"], seg["end"] - seg["start"])
                raw_text, text = text, prompts.absolutize(text, seg["start"])
            else:
                entries = prompts.parse(text, offset=seg["start"], clip_len=seg["end"] - seg["start"])
                raw_text = None
            cap = self._max_tokens(j, seg)
            truncated_at = None
            if ((w.get("timings") or {}).get("output_tokens") or 0) >= cap:
                # stopped at the output limit: say where the description ends, so nobody reads silence into the rest
                times = [e.get("t1") or e.get("t0") for e in entries if e.get("t0") is not None]
                truncated_at = max(times) if times else seg["start"]
                if seg["end"] - truncated_at > 2:
                    entries.append({"kind": "note", "t0": truncated_at, "t1": seg["end"], "who": None,
                                    "text": f"the description of this segment stops here (output limit, {cap} tokens); "
                                            "what happens later in the span is not described: look with media_seek"})
            checks = []
            if seg.get("measured"):
                m = seg["measured"]
                rh = m.get("rhythm") or {}
                meter = (rh.get("meter") or {}).get("grouping")
                extra_bits = ""
                if rh.get("tempo_candidates"):
                    extra_bits += f", tempo candidates {[c['bpm'] for c in rh['tempo_candidates']]} ({rh.get('tempo_confidence')})"
                if meter:
                    extra_bits += f", meter {meter} ({rh['meter'].get('confidence')})"
                if "tempo_bpm" in m or "integrated_lufs" in m:
                    entries.append({"kind": "measure", "t0": seg["start"], "t1": seg["end"], "who": None,
                                    "text": f"tempo {m.get('tempo_bpm')} BPM, key {m.get('key')}, {m.get('integrated_lufs')} LUFS, "
                                            f"range {m.get('range_lu')} LU, width {m.get('stereo_width')}{extra_bits}", "extra": m})
                if m.get("av_sync") is not None:
                    entries.append({"kind": "measure", "t0": seg["start"], "t1": seg["end"], "who": None,
                                    "text": "sound vs picture (measured): " + m["av_sync"]["verdict"],
                                    "extra": {"av_sync": m["av_sync"]}})
                if m.get("sound_events") is not None:
                    entries.append({"kind": "measure", "t0": seg["start"], "t1": seg["end"], "who": None,
                                    "text": claims.events_line(m["sound_events"]), "extra": {"sound_events": m["sound_events"]}})
                # the perception model's words against the signal (claims.py): it was not told the meter, so the two are
                # independent witnesses; a conflict is put on the timeline for whoever reads it
                checks = claims.check(text, m)
                line = claims.summary(checks)
                if line:
                    entries.append({"kind": "check", "t0": seg["start"], "t1": seg["end"], "who": None, "text": line,
                                    "extra": {"checks": checks}})
            aid = new_id("an")
            seen = _seen(p["request"], seg, p.get("geometry"))
            analysis = {"analysis_id": aid, "asset_id": a["asset_id"], "job_id": job_id, "seg_idx": i, "start": seg["start"],
                        "end": seg["end"], "mode": mode, "question": j.get("question"), "cache_key": keys[i],
                        "model": p["model"], "prep": prepare.PREP_VERSION, "worker_job": wjid, "bundle_sha256": p["sha"],
                        "text": text, "parsed": {"entries": len(entries), "raw_text": raw_text, "time_base": "asset seconds", "budget": j["options"]["budget"], "fps": seg["fps"],
                                                 "frames": seg["max_frames"], "pixels": seg["pixels"], "measured": seg.get("measured"), "checks": checks,
                                                 "signal": [e["text"] for e in entries if e["kind"] in ("measure", "check")],
                                                 "max_new_tokens": cap, "truncated_at": truncated_at, **seen,
                                                 # every place the answer names, mapped through what the model was given
                                                 # (unsigned: Live signs them for its session's sandbox)
                                                 "points": geometry.points(raw_text or text, seen)},
                        "timings": {**(w.get("timings") or {}), "prepare_s": p["prep_s"], "bundle_bytes": p["bytes"]},
                        "session_id": j.get("session_id"), "trace_id": j["trace_id"]}
            self.store.put_analysis(analysis, [dict(e, confidence=None) for e in entries])
            progress["segments"][i].update(state="COMPLETED", analysis_id=aid)
            progress["done"] += 1
            self.store.update_job(job_id, progress=progress)
            self.emit(job_id, "segment", idx=i, state="COMPLETED", analysis_id=aid, start=seg["start"], end=seg["end"],
                      timings=analysis["timings"])
            results.append(aid)
            if j.get("session_id"):
                self.touch_session(j["session_id"])
        for f in futures.values():
            f.cancel()
        failed = [s for s in progress["segments"] if s["state"] not in ("COMPLETED", "CACHED")]
        state = "CANCELLED" if cancel.is_set() else ("COMPLETED" if not failed else ("PARTIAL" if progress["done"] else "FAILED"))
        err = None if not failed else {"code": "SEGMENTS_FAILED", "count": len(failed),
                                       "first": next((s.get("error") for s in failed if s.get("error")), None)}
        self.store.update_job(job_id, state=state, progress=progress, error=err)
        self.emit(job_id, "state", state=state, progress={"total": progress["total"], "done": progress["done"]}, error=err)
        shutil.rmtree(os.path.join(self.store.root, "work", job_id), ignore_errors=True)


def _slug(s):
    return "".join(c if c.isalnum() or c in "_.:-" else "_" for c in str(s))[:80]
