"""Live Mode: what is happening now, for the person's side panel and for the agent, from one capture per source.

A live session belongs to one OpenCode session. It has sources (the CU private desktop or a window in it, the person's
camera, screen, tab or microphone, a local video), each with a short ring of time-stamped frames. Every frame carries
when it was captured and when it arrived, so nothing older than it says is taken for the screen as it is now.

Two principals:
- the person, through the panel: a short-lived ticket issued only to a page of an allowed origin (the OpenCode UI).
  Only the person starts, pauses, stops, changes the mode, and grants or revokes control.
- programs (the sandbox, the agent's tools), with the gateway's bearer token: they publish frames and events, read
  state and frames, and may *ask* for control, which the panel shows to the person.

No hidden capture: a session the panel stops hearing from (no heartbeat for LEASE_S) is paused. A paused or stopped
session refuses frames, so a publisher learns at its next frame and stops its output.

One boundary for every wait: while Live is on it is one `run`, and leaving "on" (pause, stop) ends that run. Whatever comes in
or is begun is stamped with the run at the door (Live.begun), and only what is still of the same run is kept (put_frame,
hearing), told (emit) or handed over (publishing). Pause and stop answer once nothing of the run they ended is going out any
more: a write still under way is waited for briefly, then cut.
"""
from __future__ import annotations

import collections
import contextlib
import hmac
import math
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

from . import attend, keep
from . import geometry as geometry_mod

MODES = ("observe", "guide", "control")
KINDS = ("desktop", "window", "screen", "tab", "camera", "microphone", "system_audio", "video", "remote", "preview")
RING_S = float(os.environ.get("OPENCODE_LIVE_RING_S", "20"))
RING_BYTES = int(os.environ.get("OPENCODE_LIVE_RING_MB", "96")) << 20
LEASE_S = float(os.environ.get("OPENCODE_LIVE_LEASE_S", "20"))
TICKET_S = 600.0
EVENTS = 200
GRANT_MAX_S = 3600.0
CLIP_BYTES = int(os.environ.get("OPENCODE_LIVE_CLIPS_MB", "2048")) << 20
CLIP_KEEP_S = 24 * 3600.0      # a clip is the evidence of an answer given about it: a day to look back
CLIP_FRESH_S = 120.0           # just written: whoever asked for it has not submitted it yet
CLIP_ENCODE_S = 120
GOING_S = 0.5                  # how long a pause or stop waits for what is being handed over before it is cut
VOICE_STUCK_S = 120.0          # a voice that goes on this long without its side asking again is taken for stuck
OWNER_S = 10.0                 # the side that speaks for the agent has this long to ask for what another asks for, then the other speaks
PERMIT_S = 10.0                # the longest the agent's side may take to bring one thing of Live into the conversation
WAITING_MAX = 8                # analyses of Live waiting for the video model or with it; more are refused, and said so
SAID_KEEP = 1000               # the person's words, kept for a listener that was away, whatever else happened since
RETIRE_S = 600.0               # a stopped Live is remembered this long (who still asks is told why), then forgotten
CLIP_WORK_S = 2 * CLIP_ENCODE_S
VISUAL = ("desktop", "window", "screen", "tab", "camera", "video", "remote", "preview")


class LiveError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def same_layout(first, second):
    """A clip has one pixel transform and one kind of clock."""
    a, b = (f[7] if len(f) > 7 else None for f in (first, second))
    def timed(stamp):
        return ((stamp or {}).get("clock") or {}).get("captured_at") is not None
    return (tuple(first[3:5]) == tuple(second[3:5]) and
            geometry_mod.same_transform(a, b) and timed(a) == timed(b))


def camera_span(cam, run, pinned, start, end, pcm_size, deadline):
    """Join by capture time, never delivery time. Only an incomplete span waits,
    on the video worker, within one budget measured from the ASR final."""
    delta = abs(end - start - pcm_size / 32000)
    if not math.isfinite(delta) or end <= start:
        return [], "BAD_CLOCK", {}
    with cam.cond:
        while True:
            # Retain the speech snapshot even if later turns have moved the ring.
            # A duplicate upload of one capture cannot contribute another sample.
            keyed = {f[1]: f for group in (pinned, cam.frames) for f in group
                     if f[6] == run and start <= f[1] < end}
            stamps = sorted(keyed)
            frames = [keyed[t] for t in stamps]
            gaps = [b - a for a, b in zip(stamps, stamps[1:])]
            head = stamps[0] - start if stamps else end - start
            tail = end - stamps[-1] if stamps else end - start
            gap = max(gaps, default=0.)
            sync = dict(frameCount=len(frames), audioDeltaMs=round(1000 * delta),
                        startGapMs=round(1000 * head), endGapMs=round(1000 * tail),
                        maxGapMs=round(1000 * gap),
                        maxTransportMs=round(1000 * max([0.] + [f[2] - f[1] for f in frames])))
            if delta > .2:
                return frames, "AUDIO_DRIFT", sync
            reason = ("NO_FRAMES" if len(frames) < 2 else "VIDEO_START" if head > .35 else
                      "VIDEO_END" if tail > .35 else "VIDEO_GAP" if gap > .5 else None)
            # Speech belongs to the entire interval. A shortened, single-layout suffix
            # would stretch its first picture over the missing start of the sentence.
            if not reason and any(not same_layout(f, frames[-1]) for f in frames[:-1]):
                return frames, "VIDEO_LAYOUT", sync
            remaining = deadline - time.monotonic()
            if not reason or remaining <= 0:
                return frames, reason, sync
            cam.cond.wait(remaining)


def camera_excerpt(frames, reason, start, end, pcm):
    """Recover one measured, contiguous A/V interval, never extend across a hole.
    Frames are already sorted, deduplicated, and scoped to this run and speech.
    A cut into PCM requires a tighter sample clock than a whole-utterance join.
    """
    if reason not in ("VIDEO_START", "VIDEO_END", "VIDEO_GAP") or len(frames) < 3:
        return None
    if abs(end - start - len(pcm) / 32000) > .040 or len(pcm) % 2:
        return None
    spans = [[]]
    for frame in frames:
        if spans[-1] and (frame[1] - spans[-1][-1][1] > .5 or not same_layout(frame, spans[-1][-1])):
            spans.append([])
        spans[-1].append(frame)
    candidates = [part for part in spans if len(part) >= 3 and part[-1][1] - part[0][1] >= .5]
    if not candidates:
        return None
    part = max(candidates, key=lambda x: (x[-1][1] - x[0][1], len(x)))
    begin = round((part[0][1] - start) * 16000)
    # Include one encoder tick for the last real frame, within both tracks.
    last = round((part[-1][1] - start) * 16000)
    stop = min(len(pcm) // 2, round((end - start) * 16000), last + 640)
    if begin < 0 or stop <= last or stop - begin < 8000:
        return None
    return part, start + begin / 16000, pcm[2 * begin:2 * stop], {
        "startMs": round(begin / 16), "endMs": round(stop / 16), "frames": len(part)}


class Source:
    def __init__(self, sid, kind, label, origin, raw=None):
        self.id, self.kind, self.label, self.origin = sid, kind, label, origin
        self.session = None                   # the Session it is a source of (add_source)
        # where this source's own full-quality evidence is, when it is not this ring (the sandbox keeps its desktop
        # recorded at source size; the ring holds the preview): analyses of it ask that owner for the span
        self.raw = raw
        self.watcher = None
        self.frames = collections.deque()     # (seq, captured_at, received_at, w, h, jpeg, run, geometry)
        self.bytes = 0
        self.seq = 0
        self.started = time.time()
        self.muted = False
        self.cond = threading.Condition()
        self.audio = collections.deque(maxlen=64)   # (captured_at, level 0..1, note)

    def put(self, jpeg, captured_at, w, h, now, run=None, geometry=None):
        with self.cond:
            # One VAD segment can last 28 seconds plus the recognizer's deadline.
            ring_s = max(40, RING_S) if self.session and self.session.camera_pair else RING_S
            self.seq += 1
            self.frames.append((self.seq, captured_at, now, w, h, jpeg, run, geometry))
            self.bytes += len(jpeg)
            while self.frames and (now - self.frames[0][2] > ring_s or self.bytes > RING_BYTES) and len(self.frames) > 1:
                self.bytes -= len(self.frames.popleft()[5])
            self.cond.notify_all()
            return self.seq

    def latest(self):
        with self.cond:
            return self.frames[-1] if self.frames else None

    def since(self, t):
        with self.cond:
            return [f for f in self.frames if f[1] >= t]

    def view(self, now):
        with self.cond:
            run = self.session.run if self.session else None
            current = [f for f in self.frames if f[6] == run]
        last = current[-1] if current else None
        recent = [f for f in current if now - f[2] <= 2.0]
        kept = last[2] - current[0][2] if last else 0
        fps = (len(recent) - 1) / (recent[-1][2] - recent[0][2]) if len(recent) > 2 and recent[-1][2] > recent[0][2] else 0.0
        lat = [f[2] - f[1] for f in recent if f[1]]
        return {"id": self.id, "kind": self.kind, "label": self.label, "origin": self.origin, "muted": self.muted,
                "frames": self.seq, "kept_s": round(kept, 2),
                "fps": round(fps, 1), "transport_ms": round(1000 * sum(lat) / len(lat)) if lat else None,
                "last": {"seq": last[0], "captured_at": last[1], "age_ms": round(1000 * (now - last[1])),
                         "size": [last[3], last[4]]} if last else None,
                "audio": [{"t": a[0], "level": a[1], "note": a[2]} for a in list(self.audio)[-1:]],
                "watch": ({"looked": self.watcher.looked, "skipped": self.watcher.skipped,
                           "look_ms_p50": sorted(self.watcher.look_ms)[len(self.watcher.look_ms) // 2] if self.watcher.look_ms else None}
                          if self.watcher else None),
                "raw": self.raw}


class Session:
    def __init__(self, sid, mode):
        self.id, self.mode = sid, mode
        self.camera_pair = None
        self.state = "on"                       # on | paused | stopped
        self.created = time.time()
        self.seen = self.created                # the panel's last heartbeat
        self.grant = None                       # {"until", "granted_at", "scope"} while control is granted
        self.asked = None                       # a pending request for control from the agent
        self.sources = {}
        self.events = collections.deque(maxlen=EVENTS)
        self.listeners = []
        self.seq = 0
        self.reason = None
        self.attention = None                   # attend.Attention the agent set for its current task
        self.counts = {}                        # events not attended, by kind (the perception state keeps them)
        self.cleared_at = None                  # when stop deleted the kept frames (a read after it is told so)
        self.on_since = self.created            # when it was last turned on: what was said before is of an earlier stretch
        self.key = secrets.token_hex(6)         # this Session, also told apart from one started after a stop
        self.runs = 0
        # A new feed may include pre-roll. No pre-roll may cross a pause or a restart.
        self.frame_floor = None
        # What is being handed over now: mark -> (token, how to cut it, until when it lasts at most). A write can be cut; a permit
        # (the agent's side brings a message into the conversation) ends when it is given back, or by itself.
        self.going = {}
        self.partners = {}                      # push -> name: the agent's side (bridges), each with a name of its own
        self.owner = None                       # the one of them that speaks for the agent: no two bring the same thing in
        self.owner_at = 0.0                     # when it last asked (monotonic)
        self.waits_since = None                 # since when another was turned away without a word from it
        self.heard_at = 0.0                     # when its voice was last found still speaking by another that asked
        self.told = collections.OrderedDict()   # what is to be told once (its key), however often it is sent
        self.said = collections.deque()         # what the person said (final), kept apart from the other events, SAID_KEEP of it
        self.said_gone = 0                      # the number of the last of it that is no longer kept

    @property
    def run(self):
        """The stretch of being on that this is (or, off, the one it waits in): another after every pause and stop."""
        return f"{self.key}.{self.runs}"

    def granted(self, now):
        return bool(self.grant and self.mode == "control" and self.state == "on" and now < self.grant["until"])


class Live:
    def __init__(self, cfg, log, submit_clip=None):
        live = cfg.get("live") or {}
        self.origins = set(live.get("origins") or ["http://127.0.0.1:29374", "http://localhost:29374"])
        self.log = log
        self.sessions = {}
        self.tickets = {}
        self.lock = threading.RLock()
        self.went = threading.Condition(self.lock)      # something stopped being handed over
        self.permits = {}                       # permit -> (the Session it is one of, until when)
        self.submit_clip = submit_clip
        self.camera_turn = None
        self.clip_dir = os.path.join(cfg.get("data_dir", tempfile.gettempdir()), "live")
        self.clip_lock = threading.Lock()
        self.clip_reserved = 0                  # bytes promised to clips being written (room)
        self.clips_in_use = None                # callable() -> paths unfinished jobs read, set by the server
        self.on_state = []                      # callables(sid, state): voice stops hearing/speaking when Live does
        self.previews = {}                      # timer -> bounded span of real frames awaiting a raw recording
        self.on_source_removed = []             # callables(sid, src_id)
        self.voice = None                       # voice.Voice, set by the server when voice models are configured
        threading.Thread(target=self._lease, name="live-lease", daemon=True).start()

    # ------------------------------------------------------------ tickets (the person)
    def origin_ok(self, origin):
        return bool(origin) and origin.rstrip("/") in self.origins

    def ticket(self, origin):
        if not self.origin_ok(origin):
            raise LiveError("BAD_ORIGIN", "tickets are issued to the OpenCode page only", 403)
        t = secrets.token_urlsafe(24)
        now = time.time()
        with self.lock:
            self.tickets = {k: v for k, v in self.tickets.items() if v > now}
            self.tickets[t] = now + TICKET_S
        return {"ticket": t, "expires_in": TICKET_S}

    def person(self, ticket):
        if not ticket:
            return False
        with self.lock:
            for k, until in self.tickets.items():
                if hmac.compare_digest(k.encode(), ticket.encode()) and until > time.time():
                    return True
        return False

    # ------------------------------------------------------------ what work was begun in
    def token(self, s, src=None):
        """What a piece of work (hearing a source, speaking, an encoded clip) was begun in: this Live, this stretch of it
        being on, this source. Whatever finishes later says so with the token; `holds` is asked in the same step as the
        result is taken (emit, put_frame), under the lock every pause, stop and removal takes. So what began before a stop
        is never heard, shown or told after it, also when Live was started again meanwhile (Codex round 24)."""
        return (s, s.run, src)

    def begun(self, sid, src_id=None, run=None, sourced=True):
        """The token of what comes in now, taken at the door, before its body is read or anything is waited for. `run`: the
        run the sender says it belongs to; a sender of a run that ended is told so."""
        with self.lock:
            if sourced:
                s, src = self.source(sid, src_id)
            else:
                s, src = self._get(sid), None
            of = self.token(s, src)
            if run and run != s.run:
                raise self.over((s, run, src))
            return of

    def named(self, sid, src_id, run, sourced=True):
        """`begun` for what comes from another program: it names the run it belongs to. One that names none is not taken to
        belong to whichever run is on when it arrives: it may have been on its way since before a pause."""
        with self.lock:
            s = self._get(sid)
            if not run:
                if s.state == "stopped":
                    raise self._cleared(s)
                raise LiveError("RUN_REQUIRED", "say which run of Live this belongs to: run=<the state's `run`>", 400)
            return self.begun(sid, src_id, run, sourced)

    def same(self, token):
        """Whether nothing ended since: no pause, no stop, the source still there. (While paused, what was kept may be read.)"""
        s, run, src = token
        with self.lock:
            return (self.sessions.get(s.id) is s and s.state != "stopped" and s.run == run
                    and (src is None or s.sources.get(src.id) is src))

    def holds(self, token):
        with self.lock:
            return token[0].state == "on" and self.same(token)

    def over(self, token):
        """Why what `token` began goes nowhere any more, as an error to answer with."""
        s, run, src = token
        with self.lock:
            if s.run != run and s.cleared_at is not None:
                return self._cleared(s)
            if self.sessions.get(s.id) is s and s.run == run and src is not None and s.sources.get(src.id) is not src:
                return LiveError("NO_SOURCE", f"source {src.id} was removed", 404)
            if s.run == run and s.state != "on":
                return LiveError("NOT_ON", f"live is {s.state}", 409)
            return LiveError("OVER", "Live was paused since this was begun; nothing from before the pause is used", 409)

    @contextlib.contextmanager
    def publishing(self, of, cut):
        """Hand something of Live to whoever asked for it, as one step with every pause, stop and removal: it goes out only
        while `of` is still current, and a pause or stop that comes meanwhile answers after it has gone out, or was cut
        (`cut`: called from the other thread, ends the write)."""
        mark = object()
        with self.lock:
            if not self.same(of):
                raise self.over(of)
            of[0].going[mark] = (of, cut, None)
        try:
            yield
        finally:
            with self.lock:
                of[0].going.pop(mark, None)
                self.went.notify_all()

    def admit(self, sid, run, partner, ms=3000):
        """The agent's side asks before it brings something of Live into the conversation (what the person said, something
        seen), and gives the permit back (`admitted`) when that is in or given up. A pause or stop answers when no permit of
        the run is out any more, and gives out none after it: what the person ended starts nothing later, whatever the
        agent's side does or fails to do. It has the permit for `ms` of its own clock, counted from before it asked, so it is
        over there before it is here."""
        with self.lock:
            of = self.named(sid, None, run, sourced=False)
            if not self.holds(of):
                raise self.over(of)
            self._expire()
            self.mine(of[0], partner)
            permit = secrets.token_hex(8)
            ms = max(100.0, min(PERMIT_S * 1000, float(ms or 3000)))
            until = time.monotonic() + ms / 1000
            of[0].going[permit] = (of, None, until)
            self.permits[permit] = (of[0], until)
            return {"permit": permit, "ms": ms}

    def admitted(self, permit):
        with self.lock:
            s, _ = self.permits.pop(permit, (None, None))
            known = s is not None and s.going.pop(permit, None) is not None
            self.went.notify_all()
        return {"known": known}

    def _expire(self):
        """Permits whose time is over are out, given back or not (the answer to one, or its way back, may be lost)."""
        now = time.monotonic()
        with self.lock:
            for permit, (s, until) in list(self.permits.items()):
                if until <= now:
                    del self.permits[permit]
                    s.going.pop(permit, None)

    def mine(self, s, partner):
        """One of the agent's sides speaks for it: two programs that both hold the conversation would each interrupt and tell
        everything. When it goes, the next that asks is it. One that is there and says nothing (frozen, its line dead) is it no
        longer once another was turned away for OWNER_S without a word from it (its voice still heard is one); what it had a
        permit for is over by then.
        (The person's words have one id whoever brings them, so none is said twice by the change.)"""
        with self.lock:
            if not partner:
                raise LiveError("PARTNER_REQUIRED", "say which program asks: partner=<a name of its own>", 400)
            now = time.monotonic()
            m = self.voice.mouths.get(s.id) if self.voice is not None else None
            # its voice still heard: it is not silent, also when its line went (the rest of its answer would be talked over)
            heard = s.owner is not None and s.owner != partner and m is not None and m.speaking()
            if heard:
                s.heard_at = now
                if now - s.owner_at < VOICE_STUCK_S:
                    raise LiveError("OTHER", "another OpenCode process is still speaking for the agent in this Live", 409)
            if s.owner != partner and s.owner in s.partners.values():
                s.owner_at = max(s.owner_at, s.heard_at)
                if s.waits_since is None or s.waits_since < s.owner_at:
                    s.waits_since = now
                if now - s.waits_since < OWNER_S:
                    raise LiveError("OTHER", "another OpenCode process speaks for the agent in this Live", 409)
                self.log("live_partner_changed", session=s.id, silent_s=round(now - s.owner_at, 1))
            s.owner, s.owner_at, s.waits_since = partner, now, None

    def once(self, sid, key):
        """Whether what has this key is told now: the first time, not again (its sender may not know that it got through)."""
        with self.lock:
            told = self._get(sid).told
            if key in told:
                return False
            told[key] = True
            while len(told) > 2000:
                told.popitem(last=False)
            return True

    def _settle(self, s, since=None):
        """After a run or a source ended (`since`, monotonic): until nothing of it is being handed over any more. Everyone who
        ends it waits for that, also one who finds it ended already."""
        cut_at, cut = (since or time.monotonic()) + GOING_S, False
        while True:
            with self.lock:
                while True:
                    now = time.monotonic()
                    self._expire()
                    left = [g for g in s.going.values() if not self.same(g[0])]
                    writes = [g[1] for g in left if g[1]]
                    if not left or (cut and now >= cut_at and len(writes) == len(left)):
                        return                          # nothing, or only writes whose connection is closed already
                    if writes and not cut and now >= cut_at:
                        break
                    ends = [g[2] for g in left if g[2] is not None] + ([cut_at] if writes and now < cut_at else [])
                    self.went.wait(max(0.0, min(ends) - now))
            for end in writes:
                try:
                    end()
                except OSError:
                    pass
            cut_at, cut = time.monotonic() + GOING_S, True

    # ------------------------------------------------------------ sessions
    def _get(self, sid, create_mode=None):
        s = self.sessions.get(sid)
        if s is None:
            if not create_mode:
                raise LiveError("NOT_LIVE", f"session {sid} has no live session; the person starts it from the panel", 404)
            s = self.sessions[sid] = Session(sid, create_mode)
        return s

    def start(self, sid, mode="observe", camera=False):
        if mode not in MODES:
            raise LiveError("BAD_MODE", f"mode is one of {MODES}")
        with self.lock:
            s = self.sessions.get(sid)
            if camera and (mode != "guide" or self.camera_turn is None or self.voice is None):
                raise LiveError("NO_AV", "camera conversation needs Live voice and video", 503)
            if s is not None and s.state != "stopped" and (camera or s.camera_pair):
                raise LiveError("IN_USE", "end the previous Live first", 409)
            if s is None or s.state == "stopped":
                restarted = s is not None
                s = self.sessions[sid] = Session(sid, mode)
                if restarted:
                    s.frame_floor = s.on_since
                if camera:
                    # One opt-in, one run, two specific sources. Never infer a pairing from labels or arrival order.
                    for kind in ("camera", "microphone"):
                        self.add_source(sid, kind, kind, "panel", kind + "-" + secrets.token_hex(6))
                    s.camera_pair = tuple(s.sources.values())
            elif s.state != "on":
                # A body begun while paused must not become a valid upload on resume.
                s.runs += 1
                s.frame_floor = s.on_since = time.time()
            s.state, s.seen, s.reason = "on", time.time(), None
            s.mode = mode
            if mode != "control":
                s.grant = None
            self.emit(sid, "live", state="on", mode=mode, by="person")
        return self.view(sid)

    def set_mode(self, sid, mode):
        if mode not in MODES:
            raise LiveError("BAD_MODE", f"mode is one of {MODES}")
        with self.lock:
            s = self._get(sid)
            if s.camera_pair and mode == "control":
                raise LiveError("BAD_MODE", "a camera conversation cannot grant desktop control", 409)
            s.mode = mode
            if mode != "control" and s.grant:
                s.grant = None
                revoked = True
            else:
                revoked = False
            # the person chose a mode without control while the agent was asking for it: that is the answer ("not
            # now"); the request is closed, so its card goes and a later click cannot grant it
            declined = s.asked if mode != "control" else None
            if declined:
                s.asked = None
        self.emit(sid, "mode", mode=mode, by="person")
        if revoked:
            self.emit(sid, "control", granted=False, by="person", why="mode changed")
        if declined:
            self.emit(sid, "control", granted=False, declined=True, by="person", why=declined["why"],
                      scope=declined["scope"])
        return self.view(sid)

    def pause(self, sid, why="person"):
        with self.lock:
            current = self._get(sid)
            camera_run = current.run if current.camera_pair else None
        if camera_run:
            # A closed camera never comes back through a resume or a heartbeat.
            return self.stop(sid, why=why, run=camera_run)
        since = time.monotonic()
        with self.lock:
            s = self._get(sid)
            was = s.state
            if was == "on":
                s.state, s.reason = "paused", why
                s.grant = None
                s.runs += 1
                if s.attention is not None:
                    s.attention.in_flight = None        # no answer to it comes any more: the next episode may be looked at
                self.emit(sid, "live", state="paused", by=why)
        if was == "on":
            self._state_hooks(sid, "paused")
        self._settle(s, since)
        return self.view(sid)

    def stop(self, sid, why="person", run=None):
        since = time.monotonic()
        with self.lock:
            s = self._get(sid)
            if run and run != s.run:
                raise self.over((s, run, None))
            # idempotent: a second stop (a retry, the other client) changes nothing and says nothing new; it is answered, as
            # the first, when nothing of it is on its way any more
            was = s.state
            if was != "stopped":
                s.state, s.reason, s.grant, s.asked = "stopped", why, None, None
                s.runs += 1
                s.cleared_at = time.time()
                for src in s.sources.values():
                    with src.cond:
                        src.frames.clear()
                        src.bytes = 0
                        src.cond.notify_all()
                self.emit(sid, "live", state="stopped", by=why)
        if was != "stopped":
            self._state_hooks(sid, "stopped")
            for src in list(s.sources.values()):
                if src.watcher:
                    src.watcher.stop()
        self._settle(s, since)
        with self.lock:
            return self.view(sid) if self.sessions.get(sid) is s else {"session_id": sid, "state": "stopped", "run": s.run}

    def _cleared(self, s):
        """The error for a read of frames that stop deleted (not 'none yet', not 'aged out of the ring')."""
        ago = time.time() - s.cleared_at
        return LiveError("CLEARED", f"live was stopped by the {s.reason or 'person'} {ago:.0f} s ago and its kept frames "
                                    f"were deleted; nothing from before the stop is kept", 410)

    def _not_stopped(self, s):
        """Asked after a frame was taken from the ring and before it is handed over: nothing of a stopped Live is."""
        with self.lock:
            if s.state == "stopped":
                raise self._cleared(s)

    def _state_hooks(self, sid, state):
        """They end what goes on in Live, and return at once: what takes time (a process to end, the video model's machine to
        be told) they do on their own, the person's pause does not wait for it."""
        for hook in list(self.on_state):
            try:
                hook(sid, state)
            except Exception as err:  # noqa: BLE001 - a hook never keeps Live from pausing or stopping
                self.log("live_hook_failed", session=sid, state=state, error=str(err)[:200])

    def heartbeat(self, sid, run=None):
        with self.lock:
            s = self._get(sid)
            if run and (run != s.run or s.state != "on"):
                raise self.over((s, run, None))
            s.seen = time.time()
        return {"state": s.state, "mode": s.mode, "run": s.run}

    def grant(self, sid, seconds, scope=None):
        seconds = max(5.0, min(GRANT_MAX_S, float(seconds or 600)))
        with self.lock:
            s = self._get(sid)
            if s.camera_pair:
                raise LiveError("BAD_MODE", "a camera conversation cannot grant desktop control", 409)
            if s.state != "on":
                raise LiveError("NOT_ON", "live is paused or stopped", 409)
            s.mode = "control"
            now = time.time()
            s.grant = {"granted_at": now, "until": now + seconds, "scope": scope or {}}
            s.asked = None
        self.emit(sid, "control", granted=True, until=s.grant["until"], scope=s.grant["scope"], by="person")
        return self.view(sid)

    def revoke(self, sid, why="person"):
        with self.lock:
            s = self._get(sid)
            had = s.grant is not None
            s.grant = None
            if s.mode == "control":
                s.mode = "guide"
        if had:
            self.emit(sid, "control", granted=False, by=why)
        return self.view(sid)

    def ask_control(self, sid, why, scope=None):
        with self.lock:
            s = self._get(sid)
            if s.camera_pair:
                raise LiveError("BAD_MODE", "a camera conversation cannot grant desktop control", 409)
            s.asked = {"t": time.time(), "why": str(why)[:400], "scope": scope or {}}
        self.emit(sid, "ask_control", why=s.asked["why"], scope=s.asked["scope"], by="agent")
        return {"asked": True, "granted": False, "note": "the person decides in the Live panel"}

    def _lease(self):
        while True:
            time.sleep(1.0)
            now = time.time()
            with self.lock:
                self._expire()
                stale = [s.id for s in self.sessions.values() if s.state == "on" and now - s.seen > LEASE_S]
                expired = [s.id for s in self.sessions.values() if s.grant and now >= s.grant["until"]]
                for s in [s for s in self.sessions.values() if s.state == "stopped" and now - (s.cleared_at or 0) > RETIRE_S]:
                    del self.sessions[s.id]
                    self.log("live_retired", session=s.id)
            for sid in stale:
                self.pause(sid, why="panel_gone")
            for sid in expired:
                self.revoke(sid, why="grant_expired")

    # ------------------------------------------------------------ sources and frames
    def add_source(self, sid, kind, label, origin, source_id=None, raw=None, of=None):
        if kind not in KINDS:
            raise LiveError("BAD_KIND", f"kind is one of {KINDS}")
        with self.lock:
            s = self._get(sid)
            if of is not None and not self.same(of):
                raise self.over(of)
            if s.camera_pair:
                raise LiveError("IN_USE", "camera conversation has its own two sources", 409)
            src_id = source_id or f"{kind}-{secrets.token_hex(3)}"
            if src_id not in s.sources:
                src = s.sources[src_id] = Source(src_id, kind, str(label or kind)[:120], origin,
                                                 raw if raw in ("sandbox",) else None)
                src.session = s
                if kind in VISUAL:
                    src.watcher = attend.Watcher(self, sid, src)
        self.emit(sid, "source", source=src_id, source_kind=kind, label=label, added=True)
        return {"source_id": src_id}

    def remove_source(self, sid, src_id, settle=True):
        with self.lock:
            s = self._get(sid)
            src = s.sources.pop(src_id, None)
            if src:
                # This source cannot deliver a terminal event after removal. Release its
                # slot before another source can be attached under the same public id.
                if s.attention and (s.attention.in_flight or {}).get("source") == src.id:
                    s.attention.in_flight = None
                with src.cond:
                    src.frames.clear()
                    src.bytes = 0
                    src.cond.notify_all()
        if src:
            if settle:
                self._settle(s)
            if src.watcher:
                src.watcher.stop()
            self.emit(sid, "source", source=src_id, removed=True)
            for hook in list(self.on_source_removed):
                try:
                    hook(sid, src_id)
                except Exception:  # noqa: BLE001
                    pass
        return {"removed": bool(src)}

    def put_frame(self, sid, src_id, jpeg, captured_at=None, w=0, h=0, of=None, geometry=None):
        """geometry: the frame's opencode.screen-geometry/1 stamp (a screen source says where the frame lies on its root).
        The frame's size is its own (its JPEG header), whatever the sender said: a stamp of another size is rescaled to it."""
        now = time.time()
        cap = float(captured_at) if captured_at is not None else now
        if not math.isfinite(cap) or cap <= 0:
            raise LiveError("BAD_CLOCK", "a frame needs a finite, positive capture time")
        if cap > now + 1.0:
            cap = now      # a clock ahead of ours is not trusted
        w, h = int(w or 0), int(h or 0)
        own = geometry_mod.jpeg_size(jpeg)
        if own:
            w, h = own
        st = geometry_mod.parse(geometry) if geometry else None
        if st is not None:
            if own and tuple(st["image_size"]) != tuple(own):
                st = geometry_mod.scaled(st, own)
            if (st.get("clock") or {}).get("basis") != "unknown":
                st = geometry_mod.retimed(st, round(cap, 3), (st.get("clock") or {}).get("basis"))
            else:
                # a stamp whose sender says its moment is not known (a preview before the recorder's clock is measured)
                # keeps it unknown: the frame is kept in arrival order, and no capture time is made up for its geometry
                st = geometry_mod.retimed(st, None, "unknown")
        # Live on, the source there and the frame kept are one step: a stop or a removal falls before it or after it
        with self.lock:
            s = self._get(sid)
            if s.state != "on":
                raise LiveError("NOT_ON", f"live is {s.state}; stop publishing", 409)
            src = s.sources.get(src_id)
            if src is None:
                raise LiveError("NO_SOURCE", f"no source {src_id}", 404)
            if of is not None and (of[2] is not src or not self.holds(of)):
                raise self.over(of)
            if s.frame_floor is not None and cap < s.frame_floor:
                raise LiveError("OVER", "this frame was captured before Live resumed", 409)
            if not jpeg.startswith(b"\xff\xd8"):
                raise LiveError("NOT_JPEG", "frames are JPEG")
            seq = src.put(jpeg, cap, w, h, now, s.run, st)
            # Append only to existing, matching requests. No encoding or I/O on the input path.
            if self.previews:
                frame = src.latest()
                for span in self.previews.values():
                    if not span.get("encoding") and span["of"][2] is src:
                        self._keep_preview(span, frame)
        return {"seq": seq, "age_ms": round(1000 * (now - cap))}

    def put_audio(self, sid, src_id, level, note=None, captured_at=None, of=None):
        with self.lock:
            s = self._get(sid)
            if of is not None and not self.same(of):
                raise self.over(of)
            if s.state != "on":
                raise LiveError("NOT_ON", f"live is {s.state}", 409)
            src = s.sources.get(src_id)
            if src is None:
                raise LiveError("NO_SOURCE", f"no source {src_id}", 404)
        src.audio.append((float(captured_at or time.time()), max(0.0, min(1.0, float(level))), note))
        return {"ok": True}

    def mute(self, sid, src_id, muted):
        with self.lock:
            src = self._get(sid).sources.get(src_id)
            if src is None:
                raise LiveError("NO_SOURCE", f"no source {src_id}", 404)
            src.muted = bool(muted)
        self.emit(sid, "source", source=src_id, muted=bool(muted))
        return {"muted": bool(muted)}

    def source(self, sid, src_id):
        with self.lock:
            s = self._get(sid)
            src = s.sources.get(src_id) if src_id else next(iter(s.sources.values()), None)
            if src is None:
                raise LiveError("NO_SOURCE", "no source", 404)
            return s, src

    def frame(self, sid, src_id=None, max_age=None):
        """The newest frame and how old it is. With max_age (seconds) an older frame is refused, not passed as now."""
        with self.lock:
            s, src = self.source(sid, src_id)
            self._not_stopped(s)
            f = src.latest()
            if f is None or f[6] != s.run:
                raise LiveError("NO_FRAME", "no frame in this run yet", 404)
        age = time.time() - f[1]
        if max_age is not None and age > float(max_age):
            raise LiveError("STALE", f"the newest frame is {age:.1f} s old (limit {max_age} s); it is not the screen now", 409)
        return f, age, src, s

    def stream_check(self, sid, src_id):
        """What a stream request is answered with before any part is sent: an unknown session or source (404) or a
        stopped session (410, its frames deleted) is an error status, not an empty 200 stream."""
        s, src = self.source(sid, src_id)
        if s.state == "stopped":
            raise self._cleared(s) if s.cleared_at is not None else LiveError("NOT_ON", "live is stopped", 409)
        return s, src

    def stream(self, sid, src_id, write, alive, cut=lambda: None):
        """MJPEG: each new frame as one part, until the writer fails, the client goes (alive() false), the source
        goes or live stops. alive() is asked at least every 5 s, frames or not."""
        s, src = self.source(sid, src_id)
        last = 0
        while alive():
            with src.cond:
                if not (src.frames and src.frames[-1][0] > last):
                    src.cond.wait(timeout=5.0)
                f = src.frames[-1] if src.frames else None
            with self.lock:
                if s.state == "stopped" or s.sources.get(src.id) is not src:
                    return
                of = self.token(s, src)
            if f is None or f[0] <= last:
                continue                                # nothing new
            last = f[0]                                 # also one of the run before a pause: the next is waited for
            if f[6] is not None and f[6] != of[1]:
                continue
            try:
                with self.publishing(of, cut):
                    write(f)
            except LiveError:
                continue                                # paused or stopped this moment: the next turn says which

    # ------------------------------------------------------------ events
    def emit(self, sid, event, of=None, **data):
        """`of`: the token of the work this event is the result of; the event is dropped when that is over."""
        with self.lock:
            s = self.sessions.get(sid)
            if s is None or (of is not None and not self.holds(of)):
                return None
            s.seq += 1
            now = time.time()
            ev = {"seq": s.seq, "t": round(now, 3), **data, "kind": event, "run": s.run}
            if s.attention is not None and s.attention.wants(ev, now):
                ev["attended"] = True
            elif event in ("change", "episode", "audio", "object"):
                key = ev.get("type", event)
                s.counts[key] = s.counts.get(key, 0) + 1
            s.events.append(ev)
            if event == "transcript" and ev.get("final") and ev.get("source_kind") == "microphone" and not ev.get("echo"):
                s.said.append(ev)
                if len(s.said) > SAID_KEEP:
                    s.said_gone = s.said.popleft()["seq"]
            for push in list(s.listeners):              # in the order of their numbers: a pause after what came before it
                push(ev)
        return ev

    def listen(self, sid, push, since=None, partner=None):
        """The Session it now listens to (`unlisten` it there) and what it missed. `since`: "<run>:<seq>", the last event the
        listener had. It gets everything kept after it, and the person's words further back than the other events are kept, or
        is told first that some of them are gone; without it (or of a Live that is over) the last 30."""
        with self.lock:
            s = self._get(sid)
            s.listeners.append(push)
            if partner:
                s.partners[push] = partner
            run, _, seq = str(since or "").rpartition(":")
            if run.split(".")[0] != s.key or not seq.isdigit():
                return s, list(s.events)[-30:]
            after = {e["seq"]: e for e in [*s.said, *s.events] if e["seq"] > int(seq)}
            missed = [{"kind": "voice", "state": "missed", "source_kind": "microphone", "t": round(time.time(), 3), "run": s.run,
                       "seq": s.said_gone, "by": "gateway"}] if s.said_gone > int(seq) else []
            return s, missed + [after[n] for n in sorted(after)]

    def unlisten(self, s, push):
        """`s`: the Session it listened to (`listen` says which), which a Live started again may have replaced by now."""
        with self.lock:
            if push in s.listeners:
                s.listeners.remove(push)
            s.partners.pop(push, None)              # a permit it still has stays: it may be at it, however it went

    # ------------------------------------------------------------ attention (the agent) and episodes (the watchers)
    temporal = None          # set by the server: callable(sid, src, episode, attention) -> job info, for V100

    def attend(self, sid, spec, of=None):
        """The agent says what matters for its current task; replaces the previous attention (None clears it)."""
        now = time.time()
        with self.lock:
            s = self._get(sid)
            if of is not None and not self.same(of):
                raise self.over(of)
            s.attention = attend.Attention(spec, now) if spec else None
            view = s.attention.view(now) if s.attention else None
        self.emit(sid, "attention", attention=view, by="agent")
        return {"attention": view}

    def episode(self, sid, src, ev, of=None):
        """A watcher closed an episode: publish it, and hand a motion the agent asked about to the video model. `of`: the run
        its frames are of."""
        now = time.time()
        with self.lock:
            current = self.sessions.get(sid)
            if not current or current.sources.get(src.id) is not src:
                return
            out = self.emit(sid, "episode", of=of, **ev)
            if out is None:
                return
            s = self.sessions.get(sid)
            of = of or self.token(s, src)
            a = s.attention if s else None
            go = bool(out.get("attended") and a is not None and a.may_analyse(ev, now) and self.temporal)
            if go:
                a.in_flight = {"episode": out["seq"], "since": now, "source": src.id}
                a.jobs += 1
                a.last_job = now
        if go:
            threading.Thread(target=self._analyse, args=(sid, src, out, a, of), daemon=True).start()

    def _analyse(self, sid, src, ev, a, of):
        try:
            self.temporal(sid, src, ev, a, of)
        except Exception as err:  # noqa: BLE001 - an analysis that cannot start is reported, not raised
            with self.lock:
                if (a.in_flight or {}).get("episode") == ev["seq"] and self.same(of):
                    a.in_flight = None
            self.emit(sid, "analysis", of=of, state="FAILED", episode=ev["seq"], about=[ev["from"], ev["to"]],
                      error=f"{type(err).__name__}: {err}"[:300], by="v100", current=False)

    def analysed(self, sid, episode_seq, of=None, **data):
        """The video model's answer about an episode, marked with when it happened and when it was answered. `of`: the
        token of the episode: paused or stopped since, the answer is told to nobody (and a Live started again counts its
        events afresh, so the number would name another episode)."""
        with self.lock:
            s = self.sessions.get(sid)
            if (of is None or self.same(of)) and s and s.attention and (s.attention.in_flight or {}).get("episode") == episode_seq:
                s.attention.in_flight = None
            out = self.emit(sid, "analysis", of=of, episode=episode_seq, by="v100", current=False, **data)
            if out is None:
                return None
            # one understanding per episode: an earlier answer (queued, a preview fallback, an older look) is superseded
            # by this one, and the episode and the object events it explains point at it; nothing is answered twice
            if s is not None:
                about = set(data.get("revises") or []) | {episode_seq}
                for e in s.events:
                    if e is out:
                        continue
                    if e["kind"] == "analysis" and e.get("episode") == episode_seq and not e.get("superseded_by"):
                        e["superseded_by"] = out["seq"]
                        out.setdefault("supersedes", []).append(e["seq"])
                    elif e["seq"] in about and data.get("state") in ("COMPLETED", "PARTIAL"):
                        e["understood_by"] = out["seq"]
        return out

    def attended(self, sid, since=0, limit=50):
        """What the agent asked about since `since` (seq), and how much else happened, by kind."""
        now = time.time()
        with self.lock:
            s = self._get(sid)
            evs = [e for e in s.events if e["seq"] > since and not e.get("superseded_by")
                   and (e.get("attended") or e["kind"] in ("control", "live", "ask_control", "raw_wanted"))]
            return {"events": evs[-limit:], "last_seq": s.seq, "not_attended": dict(s.counts),
                    "attention": s.attention.view(now) if s.attention else None, "now": round(now, 3)}

    def frame_near(self, sid, src_id, at):
        """The kept frame of a moment: the newest captured at or before `at` (epoch s); if the ring holds none that old, its
        oldest (captured after: the caller says so). A question's picture is the scene when it was asked (Codex round 6 on #101)."""
        with self.lock:
            s, src = self.source(sid, src_id)
            self._not_stopped(s)
            if not math.isfinite(at):
                raise LiveError("BAD_CLOCK", "a frame lookup needs a finite capture time")
            # An explicit older moment can still consult history. For a question
            # in this run even the oldest-frame fallback must be from this run.
            # The panel receives on_since rounded to milliseconds.
            current = s.state == "on" and (at >= s.on_since or at == round(s.on_since, 3))
            with src.cond:
                kept = [f for f in src.frames if not current or f[6] == s.run]
        if not kept:
            raise LiveError("NO_FRAME", "no frame yet", 404)
        before = [f for f in kept if f[1] <= at]
        return (max(before, key=lambda f: f[1]) if before else min(kept, key=lambda f: f[1])), src

    def frame_at(self, sid, src_id, seq):
        """A kept frame by its number (an episode's before / peak / after), while the ring still holds it."""
        s, src = self.source(sid, src_id)
        with src.cond:
            found = next((f for f in src.frames if f[0] == seq), None)
            latest = src.seq
        if found is None and (seq > latest or seq < 1):
            raise LiveError("NO_SUCH_FRAME", f"frame {seq} was never captured from {src.id} (latest is {latest})", 404)
        self._not_stopped(s)
        if found is not None:
            return found, src
        raise LiveError("GONE", f"frame {seq} is no longer kept (the ring keeps {RING_S:.0f} s)", 410)

    def _keep_preview(self, span, frame):
        """Under self.lock. Reference original bytes only. Never substitute a partial tail on overflow."""
        if (span["overflow"] or frame[6] != span["of"][1]
                or not span["start"] <= frame[1] <= span["end"]):
            return
        cost = len(frame[5]) + 256
        if cost + sum(x["bytes"] for x in self.previews.values()) > RING_BYTES:
            span.update(overflow=True, frames=[], bytes=0)
            return
        span["frames"].append(frame)
        span["bytes"] += cost

    def keep_preview(self, timer, of, start, end):
        """Caller owns self.lock across the raw request and this reservation."""
        if of[2] is None or not self.holds(of):
            raise self.over(of)
        if len(self.previews) >= WAITING_MAX:
            raise LiveError("TOO_MANY", "too many pending raw requests", 429)
        span = self.previews[timer] = dict(of=of, start=start, end=end, frames=[], overflow=False, bytes=0)
        try:
            for frame in of[2].since(start):
                self._keep_preview(span, frame)
        except BaseException:
            self.previews.pop(timer, None)
            raise

    def clip_span(self, sid, src_id, t0, t1, of=None, preview=None):
        """The ring's frames between two capture times as an MP4 (an episode with some context)."""
        with self.lock:
            of = of or self.begun(sid, src_id)
            src = of[2]
            if src is None or of[0].id != sid or (src_id and src.id != src_id) or not self.same(of):
                raise self.over(of)
            if preview is not None:
                if preview["of"] is not of or preview["overflow"]:
                    raise LiveError("PREVIEW_UNAVAILABLE", "matching preview exceeded the retention budget", 409)
                frames = preview["frames"]
            else:
                frames = [f for f in src.since(t0) if f[1] <= t1 and f[6] == of[1]]
        return self._encode(sid, src, frames, of)

    # ------------------------------------------------------------ views
    def view(self, sid):
        now = time.time()
        with self.lock:
            s = self._get(sid)
            return {"session_id": s.id, "state": s.state, "mode": s.mode, "reason": s.reason, "run": s.run,
                    "camera_conversation": bool(s.camera_pair), "on_since": round(s.on_since, 3),
                    "control": {"granted": s.granted(now), "until": s.grant["until"] if s.grant else None,
                                "scope": s.grant["scope"] if s.grant else None, "asked": s.asked},
                    "panel_seen_s": round(now - s.seen, 1),
                    "sources": [src.view(now) for src in s.sources.values()],
                    "attention": s.attention.view(now) if s.attention else None,
                    "voice": self.voice.view(sid) if self.voice is not None else None,
                    "events": list(s.events)[-12:]}

    def sessions_view(self):
        with self.lock:
            return [{"session_id": s.id, "state": s.state, "mode": s.mode, "sources": len(s.sources), "run": s.run}
                    for s in self.sessions.values()]

    # ------------------------------------------------------------ clips (the last seconds, for V100 or a look back)
    def clip(self, sid, src_id=None, seconds=6.0, fps=None, of=None):
        """The ring's last `seconds` as an MP4 at the frames' own times (variable rate), for the media pipeline."""
        seconds = max(1.0, min(RING_S, float(seconds)))
        # Use exactly the same source and run fence as a requested episode.
        return self.clip_span(sid, src_id, time.time() - seconds, math.inf, of=of)

    def keep_clips(self):
        """Clips are working files: kept CLIP_KEEP_S for the analysis that reads them, the oldest gone first when together
        they are over CLIP_BYTES. `clips_in_use` (set by the server) names the files a job not yet finished still reads:
        those stay. Also takes away what a killed process left behind. Called before each new clip is written."""
        with self.clip_lock:
            return keep.retain(self.clip_dir, CLIP_KEEP_S, CLIP_BYTES, self.clips_in_use() if self.clips_in_use else (),
                               fresh_s=CLIP_FRESH_S, work_s=CLIP_WORK_S)

    @contextlib.contextmanager
    def room(self, n):
        """Room for a clip of at most `n` bytes, taken before it is written: what waits for the video model is never deleted,
        so when that fills the space the next clip is refused, and said so, instead of the disk growing (Codex round 25)."""
        with self.clip_lock:
            kept = keep.retain(self.clip_dir, CLIP_KEEP_S, max(0, CLIP_BYTES - self.clip_reserved - n),
                               self.clips_in_use() if self.clips_in_use else (), fresh_s=CLIP_FRESH_S, work_s=CLIP_WORK_S)["bytes"]
            if kept + self.clip_reserved + n > CLIP_BYTES:
                raise LiveError("NO_ROOM", f"the {CLIP_BYTES >> 20} MB for Live clips are taken by clips still waiting for the "
                                           "video model; this one was not made", 507)
            self.clip_reserved += n
        try:
            yield
        finally:
            with self.clip_lock:
                self.clip_reserved -= n

    def _encode(self, sid, src, frames, of=None, sound=None):
        # A silent clip can use the newest continuous layout. Never shorten a
        # synchronized utterance after its start and end have been verified.
        if frames:
            k = len(frames) - 1
            while k > 0 and same_layout(frames[k - 1], frames[-1]):
                k -= 1
            if k and sound:
                raise LiveError("VIDEO_LAYOUT", "camera layout changed during speech", 409)
            frames = frames[k:]
        if len(frames) < 2:
            raise LiveError("TOO_FEW", "fewer than two frames in that span", 409)
        os.makedirs(self.clip_dir, exist_ok=True)
        # the pictures themselves in the working folder, and the clip: no larger than they are together, within reason
        with self.room(2 * sum(len(f[5]) for f in frames) + (1 << 20) + (len(sound[1]) if sound else 0)):
            return self._encode_in(sid, src, frames, of, sound)

    def _encode_in(self, sid, src, frames, of, sound=None):
        out = os.path.join(self.clip_dir, f"{sid[-24:]}-{src.id}-{int(frames[0][1] * 1000)}-{secrets.token_hex(3)}.mp4".replace("/", "_"))
        work = tempfile.mkdtemp(dir=self.clip_dir)
        done = False
        try:
            if sound:
                t0, pcm = sound
                span = len(pcm) / 32000
            lst = os.path.join(work, "frames.txt")
            with open(lst, "w") as f:
                for i, fr in enumerate(frames):
                    p = os.path.join(work, f"{i:05d}.jpg")
                    with open(p, "wb") as g:
                        g.write(fr[5])
                    if sound:
                        end = frames[i + 1][1] - t0 if i + 1 < len(frames) else span - .04
                        dur = end - (fr[1] - t0 if i else 0)
                    else:
                        dur = (frames[i + 1][1] - fr[1]) if i + 1 < len(frames) else 1.0 / max(1.0, src.view(time.time())["fps"] or 10)
                    f.write(f"file '{p}'\nduration {max(0.001, dur):.6f}\n")
                if sound:
                    # Place the terminal repeat one concat tick (40 ms) before -t, which is exclusive.
                    f.write(f"file '{p}'\n")
            audio = (["-f", "s16le", "-ar", "16000", "-ac", "1", "-i", "pipe:0",
                      "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "64k", "-t", str(span)] if sound else [])
            try:
                r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                                    *audio, "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                                    "-pix_fmt", "yuv420p", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", out],
                                   input=sound[1] if sound else None, capture_output=True, timeout=CLIP_ENCODE_S)
            except subprocess.TimeoutExpired:
                raise LiveError("CLIP_FAILED", f"the encoder did not finish in {CLIP_ENCODE_S} s", 500)
            if r.returncode != 0:
                raise LiveError("CLIP_FAILED", r.stderr.decode(errors="replace")[-300:], 500)
            if of is not None and not self.same(of):
                raise self.over(of)                 # paused or stopped while it was encoded: what was made goes with its frames
            done = True
        finally:
            shutil.rmtree(work, ignore_errors=True)
            if not done and os.path.exists(out):
                os.unlink(out)
        out = {"path": out, "from": frames[0][1], "to": frames[-1][1], "frames": len(frames), "source": src.id,
               "note": "frames as the panel received them (JPEG); the CU desktop's own recording is sharper"}
        st = frames[-1][7] if len(frames[-1]) > 7 else None
        if st is not None:
            # the encoder pads to even sizes at the right and bottom: the picture keeps its pixels where they were
            w, h = st["image_size"]
            first = (frames[0][7].get("clock") or {}).get("captured_at")
            out["geometry"] = geometry_mod.retimed(geometry_mod.padded(st, [w + w % 2, h + h % 2]),
                                                   None if first is None else round(first, 3),
                                                   (st.get("clock") or {}).get("basis"))
        return out
