"""Live attention: what changes in each live source, grouped into episodes, and which of them the agent asked to hear
about (its attention, set for its current task). One detector for every source (the agent desktop, a camera, a shared
screen), so no publisher runs its own.

Per source, a watcher reads only the newest frame (a slow look never delays intake; a skipped frame is counted) at
1/8 scale (JPEG draft decode, about a millisecond), compares tile means with the frame before, and groups changes into
episodes:
- transient: something appeared and went again (the screen after equals the screen before): a popup, a flash;
- motion: changes kept coming for at least MOTION_S: an animation, a drag, someone moving on camera;
- change: a short change that stayed (a dialog opened, a page loaded).
Every episode carries the capture times it spans and the frame numbers before, at its peak and after, so the raw
frames can be read back from the ring while they are kept.

The agent's attention (goal, kinds, source, region, temporal) decides which events are marked `attended` (the ones
its tools return; the rest stay counted in the perception state) and which motion episodes go to the video model:
at most one analysis in flight per session, a gap between them and a cap per attention, so V100 is never on the
path of each frame or each input.
"""
from __future__ import annotations

import io
import threading
import time

from . import geometry, motion

TILE = 4                 # px of the 1/8 image: 32 px of the source
PIX = 10                 # tile mean difference that counts (a tile a fifth covered by a strong change still counts)
MIN_TILES = 2            # fewer is a caret or a clock digit
GAP_S = 0.5              # no change for this long ends an episode
MOTION_S = 1.0           # an episode of changes this long is motion
MOTION_SHARE = 0.5       # ... in which at least this share of the frames changed
MAX_EPISODE_S = 4.0      # motion that goes on is cut into episodes this long (marked ongoing), so it can be analysed
REF_S = 2.0              # a quiet reference frame is renewed this often
CHANGE_EVERY_S = 0.4     # raw change events at most this often (the panel's and the agent's low-level feed)
KINDS = ("transient", "motion", "change", "object", "audio", "analysis", "control")
PRIME_S = 1.0            # the tracker's background starts from the median of this first stretch of frames
OBJECT_KEEP_S = 30.0     # measured object events kept for the episodes that cover them


def grid(jpeg):
    """Tile means of a JPEG at 1/8 scale (grey), and the frame's own size."""
    from PIL import Image
    img = Image.open(io.BytesIO(jpeg))
    size = img.size
    img.draft("L", (max(1, size[0] // 8), max(1, size[1] // 8)))
    img = img.convert("L")
    cols, rows = max(1, img.size[0] // TILE), max(1, img.size[1] // TILE)
    small = img.resize((cols, rows), Image.BOX)
    return size, (cols, rows), small.tobytes()


def diff(a, b, cols):
    """Changed tiles between two grids: their count and bounding box in tile units (or None)."""
    n, x0, y0, x1, y1 = 0, 10 ** 9, 10 ** 9, -1, -1
    for i, (p, q) in enumerate(zip(a, b)):
        if abs(p - q) > PIX:
            n += 1
            x, y = i % cols, i // cols
            x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x), max(y1, y)
    return n, ((x0, y0, x1 + 1, y1 + 1) if n else None)


def union(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def overlaps(region, box):
    if not region or not box:
        return True
    rx, ry, rw, rh = region
    bx, by, bw, bh = box
    return bx < rx + rw and rx < bx + bw and by < ry + rh and ry < by + bh


class Watcher:
    def __init__(self, live, sid, src):
        self.live, self.sid, self.src = live, sid, src
        self.stopped = False
        self.looked = self.skipped = 0
        self.look_ms = []
        self.track_ms = []
        self.tracker = None              # motion.Tracker: measured objects, paths and jumps (the instant channel)
        self.track_of = None             # the run it follows: after a pause it begins anew
        self.objects = []                # recent object events, for the episodes that cover them
        self.tracked = self.track_skipped = 0
        self.lock = threading.Lock()
        if motion.available():
            # its own thread: the change detector never waits for the tracker (nor the tracker for it)
            threading.Thread(target=self._track_run, name=f"live-track-{src.id}", daemon=True).start()
        threading.Thread(target=self._run, name=f"live-watch-{src.id}", daemon=True).start()

    def stop(self):
        self.stopped = True
        with self.src.cond:
            self.src.cond.notify_all()

    def _run(self):
        last_seq, prev, ep, last_change_ev, run = 0, None, None, 0.0, None
        quiet = None        # the newest frame still equal to the reference: where an episode begins
        while not self.stopped:
            with self.src.cond:
                if self.src.seq <= last_seq:
                    self.src.cond.wait(1.0)
                f = self.src.frames[-1] if self.src.frames else None
            if self.stopped:
                return
            if f is None or f[0] <= last_seq:
                if ep is not None and prev is not None and time.time() - ep["last"] > GAP_S + 1.0:
                    of = self.of(run)
                    ep = self._close(ep, prev, of=of)        # the stream stopped mid-episode: close on what was seen
                continue
            self.skipped += max(0, f[0] - last_seq - 1) if last_seq else 0
            last_seq = f[0]
            if f[6] != run:
                # Live was off in between: nothing seen before it is compared with what is seen now, or told
                run, prev, quiet, ep = f[6], None, None, None
            of = self.of(run)
            t = time.perf_counter()
            try:
                size, shape, g = grid(f[5])
            except Exception:  # noqa: BLE001 - a torn frame is skipped, not fatal
                continue
            self.look_ms.append((time.perf_counter() - t) * 1000)
            del self.look_ms[:-200]
            self.looked += 1
            cur = {"seq": f[0], "t": f[1], "size": size, "shape": shape, "grid": g, "geometry": f[7] if len(f) > 7 else None}
            if prev is None or prev["shape"] != shape:
                prev = quiet = cur
                continue
            n, box = diff(prev["grid"], g, shape[0])
            if ep is not None:
                ep["seen"] += 1
            if n >= MIN_TILES:
                if ep is None:
                    start = quiet if quiet is not None and quiet["shape"] == shape else prev
                    ep = {"from": start["t"], "before": start, "box": None, "peak": (0, f[0]), "last": f[1], "changes": 0, "seen": 0}
                ep["box"] = union(ep["box"], box)
                ep["last"] = f[1]
                ep["changes"] += 1
                if n > ep["peak"][0]:
                    ep["peak"] = (n, f[0])
                if f[1] - ep["from"] >= MAX_EPISODE_S:
                    ep = self._close(ep, cur, ongoing=True, of=of)
                    quiet = cur
                    # the next part begins where this one ended, from this frame
                    ep = {"from": f[1], "before": cur, "box": None, "peak": (0, f[0]), "last": f[1], "changes": 0, "seen": 0}
                if f[1] - last_change_ev >= CHANGE_EVERY_S:
                    last_change_ev = f[1]
                    self.live.emit(self.sid, "change", of=of, by="gateway", source=self.src.id, at=f[1],
                                   region=self.px(box, cur), size=list(size), tiles=n, **self.root(self.px(box, cur), cur))
                prev = cur
            else:
                # below the threshold: keep comparing with the last counted frame, so slow movement adds up until it
                # counts (noise does not add up; drift does)
                if n == 0:
                    quiet = cur
                if ep is not None and f[1] - ep["last"] >= GAP_S:
                    ep = self._close(ep, cur, of=of)
                    prev = quiet = cur
                elif ep is None and n == 0 and f[1] - prev["t"] >= REF_S:
                    prev = cur      # a quiet reference is renewed now and then (light drifts), never every frame

    def of(self, run):
        """The token (Live.token) of what was seen in a frame of `run`."""
        s = self.src.session
        return None if s is None or run is None else (s, run, self.src)

    def root(self, region, frame):
        """{"region_root"}: a region of a frame as the screen's root pixels it covers (opencode.screen-geometry/1), when
        the frame says where it lies on its screen."""
        st = frame.get("geometry")
        if not region or st is None:
            return {}
        try:
            return {"region_root": geometry.box_root(region, st), "fingerprint": st.get("display_fingerprint")}
        except ValueError:
            return {}

    def px(self, box, frame):
        """A tile box as [x, y, w, h] in the frame's own pixels."""
        if box is None:
            return None
        sx = frame["size"][0] / frame["shape"][0]
        sy = frame["size"][1] / frame["shape"][1]
        return [round(box[0] * sx), round(box[1] * sy), round((box[2] - box[0]) * sx), round((box[3] - box[1]) * sy)]

    def _track_run(self):
        last = 0
        while not self.stopped:
            with self.src.cond:
                if self.src.seq <= last:
                    self.src.cond.wait(1.0)
                f = self.src.frames[-1] if self.src.frames else None
            if self.stopped:
                return
            if f is None or f[0] <= last:
                continue
            self.track_skipped += max(0, f[0] - last - 1) if last else 0
            prev, last = last, f[0]
            self.tracked += 1
            try:
                self._track(f, (int(f[3]), int(f[4])) if f[3] and f[4] else None, last_seq_before=prev or None)
            except Exception as err:  # noqa: BLE001 - one bad frame never ends the tracking
                self.track_errors = getattr(self, "track_errors", 0) + 1
                self.track_error = f"{type(err).__name__}: {err}"[:200]

    def _track(self, f, size, last_seq_before=None):
        """Measured objects of this frame; what happened to them goes out at once (not after the episode closes, not
        after any model): the instant channel."""
        if not motion.available():
            return
        t = time.perf_counter()
        try:
            real, rgb = motion.rgb_of_jpeg(f[5])
            size = tuple(size or real)
            if self.tracker is None or self.tracker.size != size or self.track_of != f[6]:
                self.track_of = f[6]
                with self.lock:
                    self.objects = []
                self.tracker = motion.Tracker(size, source=self.src.id)
                self.prime_buf = []
            if not self.tracker.primed:
                # the first second's frames start the background (their median): nothing that moves is taken for it
                self.prime_buf.append((f[1], rgb))
                if len(self.prime_buf) >= 6 and f[1] - self.prime_buf[0][0] >= PRIME_S or len(self.prime_buf) >= 30:
                    self.tracker.prime([x for _, x in self.prime_buf])
                    self.prime_buf = []
                return
            evs = self.tracker.step(rgb, f[1])
        except Exception:  # noqa: BLE001 - a torn frame is skipped
            return
        self.track_ms.append((time.perf_counter() - t) * 1000)
        del self.track_ms[:-200]
        for e in evs:
            region = e.get("box") or _point_box(e.get("to") or e.get("at") or e.get("predicted"))
            e = {**e, "frame": f[0], "frame_before": last_seq_before, "region": region, "size": list(size),
                 **self.root(region, {"geometry": f[7] if len(f) > 7 else None})}
            with self.lock:
                self.objects.append(e)
            out = self.live.emit(self.sid, "object", of=self.of(f[6]), by="gateway", **{k: v for k, v in e.items() if k != "t"},
                                 captured_at=e["t"])
            if out is not None:
                e["seq"] = out["seq"]
        with self.lock:
            while self.objects and f[1] - self.objects[0]["t"] > OBJECT_KEEP_S:
                self.objects.pop(0)

    def _close(self, ep, after, ongoing=False, of=None):
        lasting, _ = diff(ep["before"]["grid"], after["grid"], after["shape"][0]) if after["shape"] == ep["before"]["shape"] else (10 ** 6, None)
        span = ep["last"] - ep["from"]
        # motion is continuous: most frames of the span changed (a click's feedback, then a dialog 0.6 s later, is
        # two changes with a pause between them, not motion)
        moving = ep["changes"] >= 3 and ep["changes"] >= MOTION_SHARE * max(1, ep["seen"])
        kind = "motion" if (ongoing or span >= MOTION_S) and moving else ("transient" if lasting < MIN_TILES else "change")
        ev = {"type": kind, "source": self.src.id, "source_kind": self.src.kind, "from": round(ep["from"], 3),
              "to": round(ep["last"], 3), "region": self.px(ep["box"], after), "size": list(after["size"]),
              **self.root(self.px(ep["box"], after), after),
              "frames": {"before": ep["before"]["seq"], "peak": ep["peak"][1], "after": after["seq"]},
              "changes": ep["changes"], "lasting_tiles": lasting, "by": "gateway",
              **({"ongoing": True} if ongoing else {})}
        if self.tracker is not None:
            with self.lock:
                objs = list(self.objects)
            # what was measured in this span: the objects' paths and what happened to them (basis: measured)
            ev["tracks"] = self.tracker.summary(ep["from"] - 0.2, ep["last"] + 0.2)
            ev["objects"] = [{k: o.get(k) for k in ("type", "track", "t", "frm", "to", "at", "predicted", "distance_px",
                                                     "dt_s", "colour_change", "ratio", "gap_s", "frame", "frame_before", "seq")
                              if o.get(k) is not None}
                             for o in objs if ep["from"] - 0.2 <= o["t"] <= ep["last"] + 0.2][:24]
        self.live.episode(self.sid, self.src, ev, of)
        return None


def _point_box(p, r=24):
    return [int(p[0]) - r, int(p[1]) - r, 2 * r, 2 * r] if p else None


class Attention:
    """What the agent asked to be told about for its current task (set by the agent; the person sees it)."""

    def __init__(self, spec, now):
        kinds = [k for k in (spec.get("kinds") or ["transient", "motion", "change", "object", "analysis", "control"]) if k in KINDS]
        self.goal = str(spec.get("goal") or "")[:400]
        self.kinds = set(kinds) | {"control", "analysis"}
        self.source = spec.get("source") or None
        r = spec.get("region")
        self.region = [int(v) for v in r] if isinstance(r, (list, tuple)) and len(r) == 4 else None
        self.temporal = bool(spec.get("temporal"))
        self.question = str(spec.get("question") or "")[:1200]
        self.min_s = max(0.3, float(spec.get("min_s", MOTION_S)))
        self.max_jobs = max(0, min(20, int(spec.get("max_jobs", 4))))
        self.gap_s = max(2.0, float(spec.get("gap_s", 8.0)))
        self.until = now + max(10.0, min(3600.0, float(spec.get("seconds", 600))))
        self.set_at = now
        self.jobs = 0
        self.last_job = 0.0
        self.in_flight = None

    def view(self, now):
        return {"goal": self.goal, "kinds": sorted(self.kinds), "source": self.source, "region": self.region,
                "temporal": self.temporal, "jobs": self.jobs, "max_jobs": self.max_jobs, "in_flight": self.in_flight,
                "expires_in_s": round(self.until - now, 1)}

    def wants(self, ev, now):
        if now > self.until:
            return False
        kind = ev.get("type") if ev.get("kind") == "episode" else ev.get("kind")
        if kind not in self.kinds:
            return False
        if self.source and ev.get("source") and ev["source"] != self.source:
            return False
        return overlaps(self.region, ev.get("region"))

    def may_analyse(self, ev, now):
        return (self.temporal and ev.get("type") == "motion" and ev["to"] - ev["from"] >= self.min_s
                and self.in_flight is None and self.jobs < self.max_jobs and now - self.last_job >= self.gap_s
                and now <= self.until)
