"""The sandbox's side of Live Mode (the Media Gateway's /api/live): while the person has Live on for the session that owns
a sandbox, the agent desktop is published from the session recorder's own screen grab (one capture: the recorder's
ffmpeg splits its grab into the recording and a small JPEG preview), and the person's control grant is known here, where
input is sent. What changes on it is found by the gateway's one detector (the same for every source); when the agent's
attention sends a span to the video model, the gateway asks this link for it and gets it cut from the recording at
source size (raw_wanted -> /api/live/analyze), not from the preview.

Nothing is published unless the person started Live in the panel: the link only asks the gateway. A paused or stopped
session refuses the next frame, and the preview ends with it.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import socket
import threading
import time
import zlib

POLL_S = float(os.environ.get("OPENCODE_LIVE_POLL_S", "1.0"))
PREVIEW_FPS = int(os.environ.get("OPENCODE_LIVE_PREVIEW_FPS", "15"))
PREVIEW_EDGE = int(os.environ.get("OPENCODE_LIVE_PREVIEW_EDGE", "1280"))


def jpeg_size(data):
    """(width, height) from a JPEG's own frame header, or None: every frame is labelled by what it is, not by what the
    sender last thought the preview's size was."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def token_path(token_file=None):
    return os.path.expanduser(token_file or os.environ.get("OPENCODE_MEDIA_TOKEN_FILE", "~/.local/state/opencode-media/gateway.token"))


def transport(sock=None, url=None, token_file=None):
    """(method, path, body bytes or JSON-able, content type) -> (status, JSON) over the gateway's socket (or TCP)."""
    sock = sock or os.environ.get("OPENCODE_MEDIA_SOCKET") or f"/run/user/{os.getuid()}/opencode-media/gateway.sock"
    url = url or os.environ.get("OPENCODE_MEDIA_URL")
    token_file = token_path(token_file)

    class Unix(http.client.HTTPConnection):
        def __init__(self, timeout):
            super().__init__("localhost", timeout=timeout)

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(sock)

    def call(method, path, body=None, ctype="application/json", timeout=5):
        with open(token_file) as f:
            tok = f.read().strip()
        if url:
            from urllib.parse import urlparse
            u = urlparse(url)
            c = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
        else:
            c = Unix(timeout)
        data = body if isinstance(body, (bytes, bytearray)) else (json.dumps(body).encode() if body is not None else None)
        try:
            c.request(method, path, body=data, headers={"Authorization": "Bearer " + tok, "Content-Type": ctype})
            r = c.getresponse()
            raw = r.read()
        finally:
            c.close()
        try:
            return r.status, json.loads(raw or b"{}")
        except ValueError:
            return r.status, {"raw": len(raw)}
    return call


def local_status(call, session, timeout=1):
    """Only an explicitly absent session or a never-installed gateway can be local.
    Their evidence is kept distinct: losing an existing gateway does not prove absence."""
    from urllib.parse import urlencode
    try:
        status, _ = call("GET", "/api/live/state?" + urlencode({"session_id": session}), timeout=timeout)
    except FileNotFoundError:
        return "offline"
    except (OSError, http.client.HTTPException):
        return None
    return "absent" if status == 404 else None


GRANTS = {}     # session -> (until when the person's last grant ran, whether they ended it before that and have given none since)


class Link:
    """One sandbox's link to Live. `want(deliver)` binds the recorder's preview to exactly one Live run."""

    def __init__(self, call, session, source_id, label, want, size, cut=None, above=()):
        self.above = above          # the sessions this one works for (a subagent's callers): what was taken back from them is from it, too
        self.call, self.session, self.source_id, self.label, self.want = call, session, source_id, label, want
        self.size = size            # only for a frame that carries no geometry of its own (never the recorder's)
        self.cut = cut              # (wall t0, wall t1) -> (mp4 path, wall time it begins, length s[, its geometry]): the raw span
        self.run = None            # the stretch of Live being on that is joined now ("<live>.<n>": another after every pause)
        self.resume_stages = {}   # monotonic times, latest run only
        self._local_since = None
        self._participated = False
        self._local_checked = None
        self._window = None  # last verified (run, activation wall time), kept across pauses
        self.ev_seq = 0
        self.unseen = []            # attended live events the agent has not been shown yet (the instant channel)
        self.unseen_lock = threading.Lock()
        self.spans = []             # what was handed over (for tests and the step's record)
        self.state = None          # the gateway's view, refreshed every POLL_S
        self.publishing = False
        self._preview = None
        self.added = False
        # Pausing and losing a response both invalidate publishing. Neither removes the source.
        self._registered = self._registering = False
        self.stopped = False
        self.prev = None
        self.last_change = 0.0
        self.sent = 0
        self.refused = 0
        self.errors = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._poll, name="live-link", daemon=True).start()

    def q(self, path, **extra):
        from urllib.parse import urlencode
        return f"/api/live/{path}?" + urlencode({"session_id": self.session, **extra})

    def _active_window(self, state):
        if not isinstance(state, dict):
            return None
        run, since = state.get("run"), state.get("on_since")
        if (state.get("state") != "on" or not isinstance(run, str) or not run or
                type(since) not in (int, float) or not 0 < since <= time.time() + 0.001):
            return None
        if self._window is not None:
            last, previous = self._window
            if (run == last and since != previous) or (run != last and since <= previous):
                return None
        return run, since

    def window(self):
        """A raw clip needs the very same verified run before and after the cut."""
        if self.stopped or not self.added or not self.publishing:
            return None
        window = self._active_window(self.state)
        return window if window and window == self._window and window[0] == self.run else None

    def recording_window(self, *, fresh=False, timeout=1):
        """Local replay before Live, a time-limited window, or None when unverifiable."""
        state = self.state or {}
        if not self._participated and self._window is None and not state:
            window = ()
        elif self._local_since is not None and state.get("state") == "stopped":
            # A fresh look-back after stop cannot reach into the preceding Live run or pause.
            window = (None, self._local_since)
        else:
            window = self.window()
        if not fresh or window is None:
            return window
        try:
            status, current = self.call("GET", self.q("state"), timeout=timeout)
        except FileNotFoundError:
            # Without a local gateway installed the ordinary, never-joined recorder still works.
            return () if window == () and self.recording_window() == () else None
        except (OSError, http.client.HTTPException):
            return None
        if window != self.recording_window():
            return None
        if window == ():
            return () if status == 404 else None
        if status != 200 or not isinstance(current, dict):
            return None
        if window[0] is None:
            return window if (current.get("state") == "stopped" and current.get("run")
                              and current.get("run") == state.get("run")) else None
        return window if self._active_window(current) == window else None

    def local_recovery(self):
        """Do not sign a crash-recovery record from an uninitialised poll.
        Only startup needs a bounded query; an uncertain result makes that step unrecoverable."""
        if self.recording_window() != ():
            return None
        return self._local_checked or local_status(self.call, self.session, timeout=0.1)

    def _poll(self):
        while not self.stopped:
            try:
                status, body = self.call("GET", self.q("state"))
                current = body if status == 200 and isinstance(body, dict) else None
                self._local_checked = "absent" if status == 404 else None
            except FileNotFoundError:
                self._local_checked, current = "offline", None
            except (OSError, http.client.HTTPException):
                self._local_checked, current = None, None
            if current and current.get("state") in ("on", "paused"):
                self._participated, self._local_since = True, None
            elif current and current.get("state") == "stopped" and (self._local_since is None
                                                                     or current.get("run") != self.run):
                self._participated, self._local_since = True, time.time()
            self.state = current
            self.control()             # a grant taken back is noticed whether or not anything asks for it
            window = self._active_window(current)
            on = window is not None
            if on and window != self._window:
                self.resume_stages = {"state": time.monotonic()}
                self._window = window
            if self.stopped:
                return
            if current:
                run = current.get("run")
                if run != self.run:
                    # Polling can miss the entire pause. The previous registration
                    # belongs to a different run and cannot authorize this one.
                    self.added = False
                self._joined(run)
            if on and not self.added:
                with self.lock:
                    if self.stopped:
                        return
                    self._registering = True
                    self._registered = True  # a lost response can still have registered the source
                try:
                    status, _ = self.call("POST", self.q("source", **self.of(run)), {"kind": "desktop", "label": self.label,
                                                                     "source_id": self.source_id,
                                                                     **({"raw": "sandbox"} if self.cut else {})})
                    self.added = status in (200, 201)
                    if self.added:
                        self.resume_stages.setdefault("source", time.monotonic())
                except (OSError, http.client.HTTPException):
                    pass
                finally:
                    with self.lock:
                        self._registering = False
                    if self.stopped:
                        self.stop()  # unregister after this POST, including a late acknowledgement
            if not on:
                self.added = False
            if self.stopped:
                return
            ready = on and self.added
            if ready or self.publishing:
                if ready and self._preview is None:
                    self._preview = self._sender(run, window[1])
                if not ready:
                    self._preview = None
                self.publishing = ready
                try:
                    # Idempotent. The recorder actually starts in a background
                    # thread and can fail after the first request returned.
                    self.want(self._preview)
                    if ready:
                        self.resume_stages.setdefault("requested", time.monotonic())
                except Exception:  # noqa: BLE001 - retry startup on the next poll
                    self._preview = None
                    self.publishing = False
                    self.errors += 1
            # Retrieving analysis events may block. Start the preview first.
            if self.publishing and not self.stopped:
                self._wanted()
            time.sleep(POLL_S)

    def _sender(self, run, since):
        # This callback is bound to a single Live run. A pending
        # JPEG may leave its queue after a pause and a successful fast rejoin.
        stages = self.resume_stages
        def send(jpeg, captured_at, geometry=None):
            if self._preview is not send or self.run != run:
                return
            if (type(captured_at) not in (int, float) or not since + 0.001 <= captured_at <= time.time()
                    or self.window() != (run, since)):
                return
            stages.setdefault("jpeg", time.monotonic())
            self.frame(jpeg, captured_at, geometry, origin=send)
        return send

    def _joined(self, run):
        """Another run of Live: what was seen before the pause is told to nobody any more, and a Live that was started again
        counts its events from the beginning."""
        if run == self.run:
            return
        if str(run).split(".")[0] != str(self.run).split(".")[0]:
            self.ev_seq = 0
        self._preview = None
        with self.unseen_lock:
            self.run, self.unseen = run, []

    def of(self, run):
        """Names the run in a request: the gateway refuses what reaches it after that run ended."""
        return {"run": run} if run else {}

    def frame(self, jpeg, captured_at, geometry=None, *, origin=None):
        """From the recorder's preview output: publish it, and report a change worth a look (fast layer, CPU). geometry:
        the frame's opencode.screen-geometry/1 stamp (where it is on the screen's root), sent with it."""
        run = self.run
        if origin is not None and origin is not self._preview:
            return
        if self.stopped or not self.publishing or not self.added:
            return
        w, h = (geometry or {}).get("image_size") or jpeg_size(jpeg) or self.size
        extra = {"geometry": json.dumps(geometry, separators=(",", ":"))} if geometry else {}
        try:
            status, body = self.call("POST", self.q("frame", source_id=self.source_id, captured_at=f"{captured_at:.3f}",
                                                    w=w, h=h, **extra, **self.of(run)), jpeg, ctype="image/jpeg")
        except OSError:
            self.errors += 1
            return
        if status in (404, 409, 410):
            # Paused, stopped, or the source was dropped: count it and let the state poll (its own thread) turn the
            # preview off or re-add the source. Never restart the recorder from here: this is the preview's own
            # sender thread, and the restart waits for it to end.
            self.refused += 1
            if status == 404 and self.run == run:
                self.added = False
            return
        if not 200 <= status < 300:
            self.errors += 1
            return
        if origin is self._preview and run == self.run:
            self.resume_stages.setdefault("ack", time.monotonic())
        self.sent += 1

    def _wanted(self):
        """Spans the gateway asked this desktop for (an attended motion going to the video model)."""
        try:
            status, body = self.call("GET", self.q("attended", since=self.ev_seq, limit=50))
        except (OSError, http.client.HTTPException):
            return
        if status != 200:
            return
        for e in body.get("events") or []:
            self.ev_seq = max(self.ev_seq, e["seq"])
            if e.get("kind") in ("object", "episode", "analysis") and e.get("state") != "QUEUED":
                with self.unseen_lock:
                    if e.get("run") == self.run:
                        self.unseen.append(e)
                        del self.unseen[:-60]
            if (self.cut is not None and e.get("kind") == "raw_wanted" and e.get("source") == self.source_id
                    and e.get("run") == self.run):
                threading.Thread(target=self._send_span, args=(e,), name="live-span", daemon=True).start()

    def take_unseen(self):
        """What the agent's attention asked for and it has not seen yet; taking it marks it seen."""
        with self.unseen_lock:
            out, self.unseen = self.unseen, []
        return out

    def _send_span(self, e):
        from urllib.parse import urlencode
        t0, t1 = e["about"]
        path = None
        try:
            if e.get("run") != self.run:
                return
            got = self.cut(t0, t1)
            path, begins, length = got[:3]
            geometry = got[3] if len(got) > 3 else None
            with open(path, "rb") as f:
                body = f.read()
            if self.stopped or e.get("run") != self.run or self.window() is None:
                return
            q = "/api/live/analyze?" + urlencode({"session_id": self.session, "episode": e["episode"],
                                                  "from": f"{begins:.3f}", "to": f"{begins + length:.3f}",
                                                  "question": e.get("question") or "", "quality": "raw",
                                                  "wanted_at": e.get("wanted_at") or "", **self.of(e.get("run")),
                                                  **({"geometry": json.dumps(geometry, separators=(",", ":"))} if geometry else {})})
            status, out = self.call("POST", q, body, ctype="video/mp4", timeout=120)
            self.spans.append({"episode": e["episode"], "status": status, "bytes": len(body), "from": begins,
                               "length": length, "job": (out or {}).get("job_id")})
        except Exception as err:  # noqa: BLE001 - the gateway falls back to its ring after a wait
            self.spans.append({"episode": e.get("episode"), "error": f"{type(err).__name__}: {err}"[:200]})
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def tell(self, kind, **data):
        """An event for the person's feed (what the agent does on this desktop while they watch)."""
        try:
            self.call("POST", self.q("event", **self.of(self.run)), {"kind": kind, "by": "agent", "source": self.source_id, **data}, timeout=1)
        except OSError:
            pass

    def fresh_control(self):
        """control(), asked of the gateway now (the fast layer checks this every few tens of ms)."""
        try:
            status, body = self.call("GET", self.q("state"), timeout=1)
            self.state = body if status == 200 else None
        except OSError:
            self.state = None
        return self.control()

    def control(self):
        """The person's grant, as the gateway last said it: {"until", "scope"} while granted, else None."""
        s = self.state or {}
        c = s.get("control") or {}
        if s.get("state") == "on" and s.get("mode") == "control" and c.get("granted") and (c.get("until") or 0) > time.time():
            GRANTS[self.session] = c["until"], False
            return {"until": c["until"], "scope": c.get("scope") or {}}
        # over before its time, and by them: taken back, paused or stopped (a panel that went away takes nothing back, nor does coming back to it)
        until, back = GRANTS.get(self.session, (0.0, False))
        if time.time() < until and s.get("state"):
            GRANTS[self.session] = 0.0, back or s["state"] == "on" or s.get("reason") == "person"
        return None

    @property
    def taken_back(self):
        """The session's, not this sandbox's: another one opened since is no way round it."""
        return any(GRANTS.get(session, (0.0, False))[1] for session in (self.session, *self.above))

    def stop(self):
        with self.lock:
            self.stopped, self.publishing, self._preview = True, False, None
            remove = (self._registered or self.added) and not self._registering
            self.added = False
            if remove:
                self._registered = False
        if remove:
            try:
                self.call("POST", self.q("source/remove"), {"source_id": self.source_id}, timeout=2)
            except (OSError, http.client.HTTPException):
                self.errors += 1


class Preview:
    """Reads the recorder's MJPEG preview output (its stdout) frame by frame and hands each to a link, stamped with the
    moment it was grabbed and where it is on the screen: label(n, jpeg, arrived) -> (captured_at, geometry) or None (the
    moment is not known: the frame is not sent), from the recorder (Roll.preview_label); without one, arrival minus the
    encoder's pipeline, one frame, and no geometry."""

    def __init__(self, stream, fps, deliver, label=None, allowed=None, *, packetized=False):
        self.packetized = packetized
        self.stream, self.fps, self.deliver, self.label = stream, fps, deliver, label
        self.allowed = allowed
        # The session recorder requires a measured clock even when its subscriber predates startup.
        self.bound = time.time() if allowed is not None and deliver is not None else None
        self.count = 0              # diagnostic only, never a capture timestamp
        self.latest = None          # the newest frame not sent yet; an older one is dropped, never queued
        self.ready = threading.Condition()
        self.done = False
        self.dropped = 0
        threading.Thread(target=self._read, name="live-preview", daemon=True).start()
        threading.Thread(target=self._send, name="live-send", daemon=True).start()

    def bind(self, deliver):
        """Retire a run without restarting the recording. Drain stdout even when nobody is watching."""
        with self.ready:
            if self.deliver is deliver:
                return
            self.latest = None
            self.deliver, self.bound = deliver, time.time()

    def _send(self):
        # The recorder's pipe is drained by _read whatever happens here: a slow send never stalls the recording.
        while True:
            with self.ready:
                while self.latest is None and not self.done:
                    self.ready.wait(1.0)
                if self.done and self.latest is None:
                    return
                (deliver, frame), self.latest = self.latest, None
            try:
                # A run can end after dequeue too. Link._sender checks its identity again at dispatch.
                if self.deliver is deliver and (self.allowed is None or self.allowed()):
                    deliver(*frame)
            except Exception:  # noqa: BLE001 - a lost preview frame is not a lost recording
                pass

    def _read(self):
        try:
            self._drain()
        finally:
            with self.ready:
                self.done = True
                self.ready.notify()
            self.stream.close()

    def _jpeg_frames(self):
        buf = b""
        while True:
            try:
                chunk = self.stream.read1(1 << 16) if hasattr(self.stream, "read1") else self.stream.read(1 << 16)
            except (OSError, ValueError):
                chunk = b""
            if not chunk:
                return
            buf += chunk
            while True:
                a = buf.find(b"\xff\xd8")
                z = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                if a < 0 or z < 0:
                    buf = buf[a:] if a > 0 else buf
                    break
                frame, buf = buf[a:z + 2], buf[z + 2:]
                yield frame, None

    def _timed_frames(self):
        """FFmpeg tee writes one framecrc row and its exact JPEG to the same pipe, in that order.
        A broken record never shifts subsequent timestamps onto other pictures. There is no scan for
        the next JPEG signature in this mode, since it might be inside the damaged packet."""
        timebase = codec = False
        previous = -1
        while True:
            line = self.stream.readline(1024)
            if not line:
                return
            if not line.endswith(b"\n"):
                raise ValueError("truncated preview clock")
            if line.startswith(b"#"):
                if previous >= 0:
                    raise ValueError("preview clock changed")
                if line.startswith(b"#tb "):
                    if timebase or line.strip() != b"#tb 0: 1/1000000":
                        raise ValueError("invalid preview timebase")
                    timebase = True
                if line.startswith(b"#codec_id "):
                    if codec or line.strip() != b"#codec_id 0: mjpeg":
                        raise ValueError("invalid preview codec")
                    codec = True
                continue
            row = line.split(b",")
            if not (timebase and codec) or len(row) < 6 or row[0].strip() != b"0":
                raise ValueError("missing preview clock")
            dts, pts, _, size = map(int, row[1:5])
            checksum = int(row[5], 16)
            if dts != pts or pts <= previous or not 4 <= size <= 16 << 20:
                raise ValueError("invalid preview packet")
            frame = self.stream.read(size)
            if (len(frame) != size or not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9")
                    or zlib.adler32(frame, 0) != checksum):
                raise ValueError("unpaired preview frame")
            previous = pts
            yield frame, pts

    def _drain(self):
        try:
            self._publish(self._timed_frames() if self.packetized else self._jpeg_frames())
        except (OSError, ValueError):
            # Keep the recording alive even if its optional clock channel is unreadable. Never
            # fall back to an arrival-based timestamp or publish an unverified suffix.
            try:
                while self.stream.read(65536):
                    pass
            except (OSError, ValueError):
                pass

    def _publish(self, frames):
        for frame, pts in frames:
            arrived, n = time.time(), self.count
            self.count += 1
            with self.ready:
                deliver, bound = self.deliver, self.bound
            if deliver is None:
                continue
            at, geometry = arrived - 1.0 / self.fps, None
            if self.label is not None:
                try:
                    got = (self.label(n, frame, arrived, pts_us=pts) if self.packetized
                           else self.label(n, frame, arrived))
                except Exception:  # noqa: BLE001 - no trustworthy clock or transform for this frame
                    got = None
                if got is None:
                    continue            # its moment is not known: not sent under a wrong one
                at, geometry = got
            if self.packetized or bound is not None:
                # Bytes already in FFmpeg or the pipe may still be arriving after a rejoin. An
                # arrival-time estimate cannot prove those pixels were captured in the new run.
                clock = (geometry or {}).get("clock") or {}
                if (clock.get("basis") != "recorder" or clock.get("captured_at") != at
                        or type(at) not in (int, float) or not 0 < at <= arrived
                        or (bound is not None and at < bound)):
                    continue
            with self.ready:
                if deliver is not self.deliver or bound != self.bound:
                    continue
                if self.latest is not None:
                    self.dropped += 1
                self.latest = (deliver, (frame, at, geometry))
                self.ready.notify()
