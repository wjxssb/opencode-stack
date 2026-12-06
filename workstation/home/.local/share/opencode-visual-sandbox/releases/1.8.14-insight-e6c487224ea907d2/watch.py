"""Watch a private screen over time: a recording with the sound its programs play, frames on a time-labelled sheet,
sound levels and what was said.

The picture is the sandbox's own X server (ffmpeg x11grab, H.264 on the CPU). The sound is taken inside the
hardware-free private audio graph only, one capture per stream of a program on that screen (pw-record on the
stream itself, so another agent's sound in the same graph is not in it); nothing here opens the user's audio.
Speech is written down by whisper.cpp on the CPU with the models the web tool already keeps; nothing is downloaded.
"""
import array, collections, hashlib, json, math, os, re, shutil, signal, subprocess, tempfile, threading, time

FFMPEG = os.environ.get("OPENCODE_VISUAL_SANDBOX_FFMPEG", "/usr/bin/ffmpeg")
FFPROBE = os.environ.get("OPENCODE_VISUAL_SANDBOX_FFPROBE", "/usr/bin/ffprobe")
PW_DUMP, PW_RECORD = "/usr/bin/pw-dump", "/usr/bin/pw-record"
WHISPER_CLI = os.environ.get("OPENCODE_VISUAL_SANDBOX_WHISPER_CLI",
                             os.path.expanduser("~/.local/share/opencode-browser-agent/current/bin/whisper-cli"))
WHISPER_DIR = os.environ.get("OPENCODE_VISUAL_SANDBOX_WHISPER_DIR",
                             os.path.expanduser("~/.local/share/opencode-browser-agent/whisper"))
# The web tool's models and pins (its release measured them on Mandarin speech): never another file under the name.
TRANSCRIBERS = {
    "standard": {"file": "ggml-small-q5_1.bin", "name": "whisper small (q5_1)", "mib": 800,
                 "sha256": "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb"},
    "accurate": {"file": "ggml-large-v3-turbo-q5_0.bin", "name": "whisper large-v3-turbo (q5_0)", "mib": 1200,
                 "sha256": "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2"},
}
THREADS = int(os.environ.get("OPENCODE_VISUAL_SANDBOX_TRANSCRIBE_THREADS", "6"))
ZH_PROMPT = "以下是普通话的句子。"   # whisper writes Mandarin in simplified characters after it
FPS = 12
KEEP = 24                            # recordings kept; older ones are removed
QUIET = 64                           # a 16-bit sample above this is sound (about -54 dBFS)
_VERIFIED = {}


class WatchError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def clock(seconds):
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def scoped(argv, memory_mib):
    """Low priority, and in its own memory-capped systemd scope when the user manager is reachable."""
    wrapped = ["nice", "-n", "15", *argv]
    bus = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/nonexistent", "bus")
    # OPENCODE_VISUAL_SANDBOX_NO_SCOPE=1: inside a PID namespace (tests) a scope would be asked for another process.
    if memory_mib and shutil.which("systemd-run") and os.path.exists(bus) and os.environ.get("OPENCODE_VISUAL_SANDBOX_NO_SCOPE") != "1":
        wrapped = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", f"MemoryMax={int(memory_mib)}M",
                   "-p", "MemorySwapMax=0", "--", *wrapped]
    return wrapped


def local_env(**extra):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
    env.setdefault("PATH", "/usr/bin:/bin")
    env["CUDA_VISIBLE_DEVICES"] = ""          # the GPUs belong to the language model
    env.update(extra)
    return env


def run_local(argv, label, timeout, memory_mib=None, cancel=None, env=None):
    """A local media step (ffmpeg, whisper.cpp); returns its stderr. Stopped at `timeout` or on the client's cancel."""
    with tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(scoped(argv, memory_mib), stdout=subprocess.DEVNULL, stderr=err, stdin=subprocess.DEVNULL,
                                env=env or local_env(), start_new_session=True)
        deadline = time.monotonic() + timeout
        while True:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if (cancel is not None and cancel.is_set()) or time.monotonic() > deadline:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait()
                if cancel is not None and cancel.is_set():
                    raise WatchError("CANCELLED_BY_CLIENT", f"interrupted while {label}")
                raise WatchError("WATCH_STEP_TIMEOUT", f"{label} did not finish in {int(timeout)} s and was stopped")
        err.seek(0)
        text = err.read()
    if proc.returncode != 0:
        tail = text.strip().splitlines()[-1:] or ["no output"]
        raise WatchError("WATCH_STEP_FAILED", f"{label} failed (exit {proc.returncode}): {tail[0][:200]}")
    return text


def duration(path):
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, timeout=20, env=local_env())
        return float(out.stdout.decode().strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


# ---- the sound of the programs on one private screen --------------------------------------------------------------

def audio_env(root):
    # HOME is not the graph's directory: a client library would leave its own files (a cookie) in it.
    return {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "XDG_RUNTIME_DIR": root, "PIPEWIRE_RUNTIME_DIR": root,
            "PIPEWIRE_REMOTE": "pipewire-0", "PULSE_SERVER": f"unix:{root}/pulse/native",
            "PULSE_CLIENTCONFIG": f"{root}/pulse-client.conf"}


def same_display(value, display):
    return isinstance(value, str) and value.split(".")[0] == f":{display}"


def process_display(pid):
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            for item in f.read().split(b"\0"):
                if item.startswith(b"DISPLAY="):
                    return item[8:].decode(errors="replace")
    except (OSError, ValueError, TypeError):
        pass
    return None


def streams(rows, display):
    """The playback streams of a private audio graph (pw-dump rows): which program plays, whether it plays right
    now, and whether the program is on this private screen (the display its client told the sound server, or the
    DISPLAY of its process)."""
    clients = {r.get("id"): (r.get("info") or {}).get("props") or {} for r in rows
               if str(r.get("type", "")).endswith(":Client")}
    out = []
    for r in rows:
        info = r.get("info") or {}
        props = info.get("props") or {}
        if not str(r.get("type", "")).endswith(":Node") or props.get("media.class") != "Stream/Output/Audio":
            continue
        client = clients.get(props.get("client.id")) or {}
        pids = [props.get("application.process.id"), client.get("application.process.id")]
        if client.get("client.api") != "pipewire-pulse":
            pids.append(client.get("pipewire.sec.pid"))       # a native client: the pid the socket itself reports
        own = (same_display(props.get("window.x11.display"), display) or same_display(client.get("window.x11.display"), display)
               or any(same_display(process_display(pid), display) for pid in pids if pid))
        out.append({"serial": props.get("object.serial"), "program": props.get("application.process.binary")
                    or client.get("application.process.binary") or props.get("application.name") or client.get("application.name"),
                    "media": props.get("media.name"), "playing": info.get("state") == "running", "own": bool(own)})
    return [s for s in out if s["serial"] is not None]


def graph(root):
    """The private graph's objects; pw-dump may append update arrays while the graph changes: the first one is it."""
    raw = subprocess.run([PW_DUMP], env=audio_env(root), capture_output=True, timeout=5).stdout.decode(errors="replace")
    rows, _ = json.JSONDecoder().raw_decode(raw.lstrip())
    return rows if isinstance(rows, list) else []


RATE = 48000 * 4                      # bytes a second of a capture: 48 kHz, stereo, 16 bit
STALL = 0.5                           # a capture's file that stood still for longer than this had a gap


def pcm_start(path):
    """Where a WAV file's samples begin (a file that is still being written has no final sizes in its header)."""
    with open(path, "rb") as f:
        head = f.read(4096)
    at = head.find(b"data")
    return at + 8 if at >= 0 else 44


def written(capture, before, now):
    """Where on the recording's clock the samples in a capture's file belong. A stream that is paused or idle gives
    its capture nothing: the file stands still, and goes on without a gap when the stream runs again (2026-11-10: a
    video started on a stream the browser had kept open came back silent, its sound cut from where the file would
    have been had it run all the time). capture["runs"] is [[file position, moment]]: the samples from that
    position on began at that moment. `before` is the file position at the last look, `now` this look's moment."""
    grew = capture["read"] - before
    if grew <= 0:
        return
    runs = capture.setdefault("runs", [])
    began = now - grew / RATE             # the new samples began no later than this
    if runs and began - capture["end"] <= STALL:
        pos, at = runs[-1]                # the same run; a look that came sooner after its samples knows its start better
        runs[-1][1] = max(capture["floor"], min(at, now - (capture["read"] - pos) / RATE))
    else:
        capture["floor"] = capture["end"] if runs else capture.get("offset", 0.0)
        runs.append([before, max(began, capture["floor"])])
        del runs[:-64]
    capture["end"] = runs[-1][1] + (capture["read"] - runs[-1][0]) / RATE


def pieces(capture, since, until):
    """The parts of a capture's file that sounded between two moments: [(first byte, end byte, moment of the first)]."""
    begin, size = pcm_start(capture["path"]), os.path.getsize(capture["path"])
    runs = capture.get("runs") or [[begin, capture["offset"]]]
    out = []
    for i, (pos, at) in enumerate(runs):
        pos = begin + max(0, pos - begin) // 4 * 4
        end = runs[i + 1][0] if i + 1 < len(runs) else size
        a, b = max(since, at), min(until, at + (end - pos) / RATE)
        if b > a:
            out.append((pos + int((a - at) * RATE) // 4 * 4, min(end, pos + int((b - at) * RATE) // 4 * 4), a))
    return out


def cut_sound(captures, zero, seconds, work):
    """Every stream's samples between zero and zero + seconds as files of their own in `work`, each run of a stream
    in its place: [(path, seconds after zero)]."""
    import wave
    parts = []
    for serial, capture in list(captures.items()):
        try:
            found = pieces(capture, zero, zero + seconds)
        except OSError:
            continue
        for n, (first, end, at) in enumerate(found):
            try:
                with open(capture["path"], "rb") as f:
                    f.seek(first)
                    raw = f.read(max(0, end - first))
            except OSError:
                continue
            raw = raw[:len(raw) - len(raw) % 4]
            if len(raw) <= 4096:
                continue
            path = os.path.join(work, f"stream-{serial}.wav" if not n else f"stream-{serial}.{n}.wav")
            if os.path.abspath(path) == os.path.abspath(capture["path"]):
                path = os.path.join(work, f"stream-{serial}.0.wav")
            with wave.open(path, "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes(raw)
            parts.append((path, max(0.0, at - zero)))
    return parts


def mix_sound(parts, out, seconds, cancel=None):
    argv = [FFMPEG, "-nostdin", "-v", "error", "-y"]
    for path, _ in parts:
        argv += ["-i", path]
    chain = "".join(f"[{i}:a]adelay={int(max(0.0, offset) * 1000)}:all=1[a{i}];" for i, (_, offset) in enumerate(parts))
    chain += "".join(f"[a{i}]" for i in range(len(parts))) + f"amix=inputs={len(parts)}:normalize=0,apad=whole_dur={seconds:.3f}[out]"
    run_local(argv + ["-filter_complex", chain, "-map", "[out]", "-t", f"{seconds:.3f}", "-ac", "2", "-ar", "48000", out],
              "mixing the sound", 60 + seconds, memory_mib=400, cancel=cancel)
    return out


class Sound:
    """One capture per playback stream of this screen's programs, started when the stream is first seen. An open
    stream says nothing (a browser keeps its stream running in silence, before a sound and long after it):
    `heard` is the last moment a capture carried samples above QUIET, `times` the last three minutes of such
    moments."""

    def __init__(self, root, display, work):
        self.root, self.display, self.work = root, display, work
        self.captures, self.others, self.own, self.heard, self.problem = {}, {}, {}, None, None
        self.times = collections.deque(maxlen=720)
        self._halt, self._thread = threading.Event(), None
        if not root or not os.path.exists(os.path.join(root, "pipewire-0")):
            self.problem = "no private audio graph is configured for sandboxes on this computer"
        elif not (os.access(PW_DUMP, os.X_OK) and os.access(PW_RECORD, os.X_OK)):
            self.problem = "pw-dump and pw-record are not installed"

    def start(self, began):
        """Look at the graph four times a second on a thread of its own, on the recording's clock (`began`, a
        time.monotonic() value), until stop(): a slow look at the screen never delays the start of a capture."""
        def loop():
            while not self._halt.is_set() and not self.problem:
                self.poll(time.monotonic() - began)
                self._halt.wait(0.25)
        self._thread = threading.Thread(target=loop, name="watch-sound", daemon=True)
        self._thread.start()

    def poll(self, elapsed):
        if self.problem:
            return
        looked = time.monotonic()
        try:
            found = streams(graph(self.root), self.display)
        except (OSError, ValueError, subprocess.TimeoutExpired) as err:
            self.problem = f"the private audio graph could not be read ({type(err).__name__})"
            return
        for s in found:
            if not s["own"]:
                if s["playing"]:
                    self.others[s["program"] or "?"] = True
                continue
            self.own.setdefault(s["serial"], {"program": s["program"], "media": s["media"], "played": False})
            if s["serial"] not in self.captures and len(self.captures) < 6:
                path = os.path.join(self.work, f"stream-{s['serial']}.wav")
                proc = subprocess.Popen([PW_RECORD, "--target", str(s["serial"]), "--rate", "48000", "--channels", "2",
                                         "--format", "s16", path],
                                        env=audio_env(self.root), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
                self.captures[s["serial"]] = {"proc": proc, "path": path, "offset": elapsed, "read": 128}
        for serial, capture in list(self.captures.items()):
            before = capture["read"]
            if self.loud(capture):
                self.heard = elapsed
                self.times.append(elapsed)
                self.own[serial]["played"] = True
            written(capture, before, elapsed + time.monotonic() - looked)     # reading the graph took its time

    @staticmethod
    def loud(capture):
        """Whether the samples a capture wrote since the last look rise above QUIET (16-bit stereo frames after the
        file's header)."""
        try:
            with open(capture["path"], "rb") as f:
                f.seek(capture["read"])
                raw = f.read(4 << 20)
        except OSError:
            return False
        raw = raw[:len(raw) - len(raw) % 4]
        if not raw:
            return False
        capture["read"] += len(raw)
        samples = array.array("h")
        samples.frombytes(raw)
        return max(samples) > QUIET or min(samples) < -QUIET

    def stop(self):
        self._halt.set()
        if self._thread is not None:
            self._thread.join(timeout=8)
        captures = list(self.captures.values())
        for capture in captures:
            if capture["proc"].poll() is None:
                capture["proc"].send_signal(signal.SIGINT)
        for capture in captures:
            try:
                capture["proc"].wait(timeout=3)
            except subprocess.TimeoutExpired:
                capture["proc"].kill()
                capture["proc"].wait()

    def mix(self, out, seconds, cancel=None):
        """The captured streams on the recording's clock in one file; None when this screen's programs had none."""
        whole = {k: c for k, c in self.captures.items() if os.path.exists(c["path"]) and os.path.getsize(c["path"]) > 4096}
        parts = [(c["path"], c["runs"][0][1] if c.get("runs") else c["offset"]) for c in whole.values() if len(c.get("runs", ())) <= 1]
        parts += cut_sound({k: c for k, c in whole.items() if len(c.get("runs", ())) > 1}, 0.0, seconds, self.work)
        return mix_sound(parts, out, seconds, cancel) if parts else None

    def summary(self):
        if self.problem:
            return {"recorded": False, "reason": self.problem}
        out = {"recorded": bool(self.captures), "heard": self.heard is not None, "from": "the streams of this screen's programs in the private audio graph "
               "(no speaker, no microphone, not the user's sound)",
               "streams": [dict(row, joined_at=round(max(0.0, self.captures[serial]["offset"]), 1))
                           for serial, row in self.own.items() if serial in self.captures]}
        if not self.captures:
            out["reason"] = "no program on this screen opened a sound stream while it was watched"
        if self.others:
            out["other_programs_in_the_same_graph"] = sorted(self.others)
            out["others_note"] = "another screen's programs; their sound is not in this recording"
        return out


# ---- the picture ------------------------------------------------------------------------------------------------

def record(display, size, work, seconds, region=None, sound=None, tick=None, cancel=None, fps=FPS, started=None,
           roll=None, lead=0.0):
    """Record the private X display (and, through `sound`, its programs' streams) for up to `seconds`. started() is
    called once, when the recording runs: what it does to the screen is in the recording from its first frame, and
    what it raises ends the recording and is raised here. tick(elapsed) is called twice a second and may return a
    reason to stop early. Returns {"video", "seconds", "stopped"}.

    roll: this screen's running look-back recorder. The recording is then cut from it and begins `lead` seconds
    before this call: what played while the caller was deciding is in it ("lead" in the result is how much)."""
    x, y, w, h = region or (0, 0, *size)
    w, h = w - w % 2, h - h % 2
    video = os.path.join(work, "screen.mp4")
    if roll is not None:
        return _from_roll(roll, lead, video, seconds, (x, y, w, h) if region else None, (w, h), tick, cancel, started, sound)
    argv = [FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "x11grab", "-draw_mouse", "1", "-framerate", str(fps),
            "-video_size", f"{w}x{h}", "-i", f":{display}.0+{x},{y}", "-t", str(seconds), "-c:v", "libx264",
            "-preset", "veryfast", "-crf", "24", "-g", str(fps * 2), "-pix_fmt", "yuv420p", "-threads", "2",
            "-movflags", "+faststart", video]
    with tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(scoped(argv, 900), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                env=local_env(DISPLAY=f":{display}"), start_new_session=True)
        stopped = "limit"
        try:
            # ffmpeg opens the screen, then creates the file: from then on every frame is in the recording
            launched = time.monotonic()
            while proc.poll() is None and not os.path.exists(video) and time.monotonic() - launched < 5:
                time.sleep(0.02)
            began = time.monotonic()
            if proc.poll() is None:
                if sound is not None:
                    sound.start(began)
                if started is not None:
                    started()
            while proc.poll() is None:
                elapsed = time.monotonic() - began
                reason = tick(elapsed) if tick else None
                if cancel is not None and cancel.is_set():
                    reason = "cancelled"
                if reason:
                    stopped = reason
                    break
                try:
                    proc.wait(timeout=max(0.05, 0.5 - (time.monotonic() - began - elapsed)))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGINT)        # ffmpeg writes the file's index and exits
                    proc.wait(timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    proc.wait()
            if sound is not None:
                sound.stop()
        err.seek(0)
        text = err.read()
    length = duration(video) if os.path.exists(video) else None
    if not length:
        tail = text.strip().splitlines()[-1:] or ["no output"]
        raise WatchError("WATCH_NOT_RECORDED", f"the screen was not recorded: {tail[0][:200]}")
    return {"video": video, "seconds": round(length, 2), "stopped": stopped, "size": [w, h], "fps": fps}


def _from_roll(roll, lead, video, seconds, crop, size, tick, cancel, started, sound=None):
    began, stopped = time.monotonic(), "limit"
    zero = roll.at(began) - lead
    roll.pin(zero)
    try:
        if started is not None:
            started()
        while True:
            elapsed = time.monotonic() - began
            reason = tick(elapsed) if tick else None
            if cancel is not None and cancel.is_set():
                reason = "cancelled"
            if reason:
                stopped = reason
                break
            if elapsed >= seconds:
                break
            if not roll.alive():
                raise WatchError("WATCH_NOT_RECORDED", "the screen's recorder stopped while it was watched")
            time.sleep(max(0.05, 0.5 - (time.monotonic() - began - elapsed)))
        until = roll.at(time.monotonic())
        start, length = roll.cut(zero, until, video, crop=crop, cancel=cancel)
        if hasattr(sound, "keep"):
            # while the roll is still held: once it is let go it may stop and remove its files at once (the user
            # took the sandbox; 2026-11-10, a recording cut at a take-over came back without its sound)
            sound.zero = start
            sound.keep(length)
    finally:
        roll.unpin()
    return {"video": video, "seconds": round(length, 2), "stopped": stopped, "size": list(size), "fps": roll.fps,
            "lead": round(max(0.0, roll.at(began) - start), 2), "zero": start}


class Roll:
    """The last two minutes of a private screen, recorded all the time while an agent works with something that plays
    there, so that a watch can begin before its own call: between the screenshot an agent decides on and the call
    it then makes, a playing video goes on for the seconds the model thinks (2026-11-10: "每次工具往返会丢几秒", a
    video that restarted at 0:00 was 0:10 in when the watch began).

    One ffmpeg writes the screen as one-second MPEG-TS segments (a keyframe each second), which can be read while
    they are written and joined without encoding again; one Sound captures the screen's streams for as long.
    Times are seconds since the recorder began ("roll time"). keep() is asked every second: False stops it (the
    user holds the sandbox: what they do is not recorded here)."""
    SEGMENT, KEEP = 1, 120
    SMALL = (128, 80)           # the picture changes() compares, grey
    MOVES = 0.003               # this part of the picture differing from the second before: the picture moved
    PLAYS, HEAD = 4, 5          # seconds in a row that move or sound: something plays; this near the start: from the start

    def __init__(self, display, size, base, sound_root=None, fps=FPS, keep=None):
        self.display, self.size, self.fps, self.keep = display, (size[0] - size[0] % 2, size[1] - size[1] % 2), fps, keep
        self.dir = tempfile.mkdtemp(prefix="roll-", dir=base)
        self.sound = Sound(sound_root, display, self.dir) if sound_root is not None else None
        self.proc, self.began, self.pinned, self.stopped = None, None, None, False
        self._lock, self._err = threading.Lock(), None

    def segment(self, k):
        return os.path.join(self.dir, f"seg-{k:06d}.ts")

    def start(self):
        """True once the screen is being recorded."""
        w, h = self.size
        argv = [FFMPEG, "-nostdin", "-v", "error", "-y", "-f", "x11grab", "-draw_mouse", "1", "-framerate", str(self.fps),
                "-video_size", f"{w}x{h}", "-i", f":{self.display}.0+0,0", "-c:v", "libx264", "-preset", "ultrafast",
                "-crf", "26", "-g", str(self.fps * self.SEGMENT), "-pix_fmt", "yuv420p", "-threads", "2",
                "-f", "segment", "-segment_time", str(self.SEGMENT), "-segment_format", "mpegts", "-reset_timestamps", "0",
                os.path.join(self.dir, "seg-%06d.ts")]
        self._err = tempfile.TemporaryFile("w+")
        self.proc = subprocess.Popen(scoped(argv, 900), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._err,
                                     env=local_env(DISPLAY=f":{self.display}"), start_new_session=True)
        launched = time.monotonic()
        while self.proc.poll() is None and not os.path.exists(self.segment(0)) and time.monotonic() - launched < 5:
            time.sleep(0.02)
        if self.proc.poll() is not None or not os.path.exists(self.segment(0)):
            self.stop()
            return False
        self.began = time.monotonic()
        if self.sound is not None:
            self.sound.start(self.began)
        threading.Thread(target=self._mind, name="watch-roll", daemon=True).start()
        return True

    def alive(self):
        return not self.stopped and self.proc is not None and self.proc.poll() is None and self.began is not None

    def at(self, moment):
        """Roll time of a time.monotonic() value."""
        return moment - self.began

    def pin(self, since):
        with self._lock:
            self.pinned = since

    def unpin(self):
        with self._lock:
            self.pinned = None

    def _mind(self):
        while self.alive():
            time.sleep(1)
            try:
                if self.pinned is None and self.keep is not None and not self.keep():
                    self.stop()             # never under a watch that is being cut from it
                    return
            except Exception:  # noqa: BLE001 - a recorder nobody can ask about is stopped
                self.stop()
                return
            with self._lock:
                now = self.at(time.monotonic())
                oldest = int(max(0.0, min(now - self.KEEP, now if self.pinned is None else self.pinned)) // self.SEGMENT)
            try:
                for name in os.listdir(self.dir):
                    if name.startswith("seg-") and int(name[4:10]) < oldest:
                        os.unlink(os.path.join(self.dir, name))
            except (OSError, ValueError):
                pass

    def reach(self):
        """How many seconds back from now the picture is still kept."""
        return 0.0 if not self.alive() else min(float(self.KEEP), self.at(time.monotonic()))

    def bytes(self):
        try:
            return sum(os.path.getsize(os.path.join(self.dir, n)) for n in os.listdir(self.dir))
        except OSError:
            return 0

    def changes(self, first, last):
        """{second: the part of the picture that changed during it} for the whole seconds first..last that are
        still kept. Only each segment's first frame is decoded (its keyframe), small and grey, so two minutes take
        a fraction of a second. None when the ring cannot be read that way."""
        ks = [k for k in range(max(0, first), last + 2) if os.path.exists(self.segment(k))]
        if ks and not os.path.exists(self.segment(ks[-1] + 1)):
            ks.pop()                        # the newest segment is still being written
        if len(ks) < 2:
            return None
        w, h = self.SMALL
        try:
            raw = subprocess.run(["nice", "-n", "15", FFMPEG, "-nostdin", "-v", "error", "-skip_frame", "nokey",
                                  "-i", "concat:" + "|".join(self.segment(k) for k in ks),
                                  "-vf", f"scale={w}:{h}:flags=area,format=gray", "-fps_mode", "passthrough",
                                  "-f", "rawvideo", "-"], stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                                 env=local_env()).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        if len(raw) != len(ks) * w * h:     # not one keyframe a second: nothing is concluded from it
            return None
        out = {}
        for i in range(len(ks) - 1):
            a, b = raw[i * w * h:(i + 1) * w * h], raw[(i + 1) * w * h:(i + 2) * w * h]
            if ks[i + 1] == ks[i] + 1:
                out[ks[i]] = 0.0 if a == b else sum(1 for p, q in zip(a, b) if p - q > 12 or q - p > 12) / (w * h)
        return out

    def _ran(self, since, until):
        """(the second in which what plays between two roll times begins, for how many seconds in a row it had
        played when PLAYS were reached or `until` came): seconds in which the picture moved or something sounded.
        None when the ring cannot say."""
        first, last = int(max(0.0, since)), int(max(0.0, until))
        moved = self.changes(first, last)
        if moved is None:
            return None
        heard = {int(t) for t in tuple(self.sound.times)} if self.sound is not None else set()
        run, begin, known = 0, first, max(moved, default=first - 1)
        for k in range(first, last + 1):
            if moved.get(k, 0.0) >= self.MOVES or k in heard:
                begin = begin if run else k
                run += 1
                if run >= self.PLAYS:
                    break
            elif k <= known:                # the newest second or two are not whole yet: they end no run
                run = 0
        return begin, run

    def woke(self, since, until):
        """Where between two roll times what plays begins: one second before the first PLAYS seconds in a row in
        which the picture moved or something sounded (`since` itself when that is within HEAD seconds of it: a
        window that opened and played at once is kept from its opening). An input's own effect (a scroll, a
        dialog) moves the picture for a second or two and is not that. `until` when nothing played; `since` when
        the ring cannot say (nothing is lost)."""
        ran = self._ran(since, until)
        if ran is None:
            return since
        begin, run = ran                    # also a shorter run that reaches `until`: it may have just begun
        if not run:
            return until
        return since if begin - int(max(0.0, since)) <= self.HEAD else max(since, float(begin - 1))

    def played(self, since, until):
        """Whether something played between two roll times for PLAYS seconds in a row. None when the ring cannot
        say."""
        ran = self._ran(since, until)
        return None if ran is None else ran[1] >= self.PLAYS

    def plays(self, seconds=10):
        """Whether the picture moved in most of the last seconds: a video nobody has looked at yet."""
        now = int(self.at(time.monotonic()))
        moved = self.changes(now - seconds - 1, now)
        return bool(moved) and len(moved) >= seconds // 2 and sum(v >= self.MOVES for v in moved.values()) >= 0.6 * len(moved)

    def cut(self, since, until, out, crop=None, cancel=None):
        """[since, until] of roll time as one video file: whole segments, so it begins up to a second before `since`.
        Returns (the roll time it begins at, its length)."""
        first, last = int(max(0.0, since) // self.SEGMENT), int(max(0.0, until) // self.SEGMENT)
        waited = time.monotonic()
        # the segment that holds `until` is whole once the next one exists
        while self.alive() and not os.path.exists(self.segment(last + 1)) and time.monotonic() - waited < self.SEGMENT + 1.5:
            if cancel is not None and cancel.is_set():
                raise WatchError("CANCELLED_BY_CLIENT", "the watch was cancelled")
            time.sleep(0.05)
        parts = [self.segment(k) for k in range(first, last + 1) if os.path.exists(self.segment(k))]
        if not parts:
            raise WatchError("WATCH_NOT_RECORDED", "the screen's recorder kept nothing of that time")
        first = int(os.path.basename(parts[0])[4:10])
        shape = ["-vf", "crop={2}:{3}:{0}:{1}".format(*crop), "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                 "-pix_fmt", "yuv420p", "-threads", "2"] if crop else ["-c", "copy"]
        run_local([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", "concat:" + "|".join(parts), *shape,
                   "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", out], "cutting the recording",
                  60 + (until - since), memory_mib=900, cancel=cancel)
        length = duration(out) if os.path.exists(out) else None
        if not length:
            raise WatchError("WATCH_NOT_RECORDED", "the recording could not be cut from the screen's recorder")
        return first * float(self.SEGMENT), length

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGINT)
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        if self.sound is not None:
            self.sound.stop()
        if self._err is not None:
            self._err.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class RollSound:
    """One watch's part of a Roll's sound: the same answers as Sound, on the recording's own clock (its 0 is `zero`
    in roll time). Nothing is started or stopped: the roll's captures run on."""
    def __init__(self, roll, zero, work):
        self.base, self.zero, self.work = roll.sound, zero, work
        self.problem = self.base.problem

    @property
    def heard(self):
        last = self.base.heard
        return None if last is None or last < self.zero else last - self.zero

    def start(self, began):
        pass

    def stop(self):
        pass

    def keep(self, seconds):
        """Copy this watch's part of every stream out of the roll, each with a header of its own. Called while the
        roll is held for the watch; mix() then works on the copies, whatever has become of the roll."""
        self.kept = seconds
        self.parts = cut_sound(self.base.captures, self.zero, seconds, self.work)

    def mix(self, out, seconds, cancel=None):
        """The kept streams between zero and zero + seconds, mixed into one file; None when there was no sound."""
        if getattr(self, "parts", None) is None:
            self.keep(seconds)
        return mix_sound(self.parts, out, seconds, cancel) if self.parts else None

    def summary(self):
        if self.problem or self.base.problem:
            return {"recorded": False, "reason": self.problem or self.base.problem}
        base = self.base
        out = {"recorded": bool(base.captures), "heard": self.heard is not None,
               "from": "the streams of this screen's programs in the private audio graph "
                       "(no speaker, no microphone, not the user's sound)",
               "streams": [dict(row, joined_at=round(max(0.0, base.captures[serial]["offset"] - self.zero), 1))
                           for serial, row in base.own.items() if serial in base.captures]}
        if not base.captures:
            out["reason"] = "no program on this screen opened a sound stream while it was watched"
        if base.others:
            out["other_programs_in_the_same_graph"] = sorted(base.others)
            out["others_note"] = "another screen's programs; their sound is not in this recording"
        return out


def frame_times(start, end, count):
    """`count` moments spread over [start, end): the middle of each equal part."""
    step = (end - start) / count
    return [round(start + step * (i + 0.5), 2) for i in range(count)]


def frames(video, times, work, crop=None, cancel=None):
    """The picture at each time, as PIL images (a moment past the end gives the last picture)."""
    from PIL import Image
    out = []
    for i, t in enumerate(times):
        path = os.path.join(work, f"frame-{i:02d}.png")
        cut = ["-vf", "crop={2}:{3}:{0}:{1}".format(*crop)] if crop else []
        run_local([FFMPEG, "-nostdin", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", video, "-frames:v", "1", *cut, path],
                  "taking frames", 30, memory_mib=500, cancel=cancel)
        if os.path.exists(path):
            with Image.open(path) as im:
                out.append((t, im.convert("RGB")))
            os.unlink(path)
    return out


BAR_SHOTS = 6                                   # pictures of one recording a progress bar is looked for in
BAR_RUN, BAR_MOVED, BAR_THICK = 24, 8, 14       # pixels: the shortest bar, the least its end moves, the thickest line
BAR_READ = 4.0                                  # pixels a recording may draw the bar's end late (measured: up to 9)
BAR_OFF = 0.06
BAR_SAME = 48       # how far a recording's colours lie from the screen's own (x264 draws a thin line paler)                                  # how far a picture's bar end may lie from the steady speed, of the way moved


def _near(a, b, by):
    return abs(a[0] - b[0]) <= by and abs(a[1] - b[1]) <= by and abs(a[2] - b[2]) <= by


def _reach(row, start, step, gap=3, by=20):
    """How far one colour goes along a row of RGB bytes from `start`: each pixel is compared with the last one
    taken (a gradient is followed, a boundary is not), and up to `gap` other pixels in between do not end it."""
    count, x, end = len(row) // 3, start, start
    colour = row[3 * start:3 * start + 3]
    while 0 <= x + step < count and abs(x + step - end) <= gap + 1:
        x += step
        if _near(row[3 * x:3 * x + 3], colour, by):
            end, colour = x, row[3 * x:3 * x + 3]
    return end


def _line(points):
    """The straight line through (seconds, x) by least squares: (speed, x at 0 s, the farthest a point lies off,
    how far the points scatter around it)."""
    count = len(points)
    mt, mx = sum(t for t, _ in points) / count, sum(x for _, x in points) / count
    spread = sum((t - mt) ** 2 for t, _ in points)
    if not spread:
        return None
    speed = sum((t - mt) * (x - mx) for t, x in points) / spread
    start = mx - speed * mt
    off = [start + speed * t - x for t, x in points]
    return speed, start, max(abs(d) for d in off), math.sqrt(sum(d * d for d in off) / max(1, count - 2))


def _thick(image, x, y):
    """The rows (top, bottom) one colour covers through (x, y), looked for no farther than a bar is thick."""
    above = max(0, y - BAR_THICK - 1)
    column = image.crop((x, above, x + 1, min(image.height, y + BAR_THICK + 2))).tobytes()
    return above + _reach(column, y - above, -1, gap=0), above + _reach(column, y - above, 1, gap=0)


def _bar_at(shots, y, x0, thick, known=None):
    """Whether the line that starts at (x0, y) is a bar that fills at a steady speed: its measure or None.
    known is (speed, how unsure) of this bar from a longer look at it."""
    rows = [(t, im.crop((0, y, im.width, y + 1)).tobytes()) for t, im in shots]
    left = rows[-1][1][3 * x0:3 * x0 + 3]
    points = [(t, _reach(row, x0, 1)) for t, row in rows if _near(row[3 * x0:3 * x0 + 3], left, 28)]
    if len(points) < max(4, len(rows) - 1):
        return None
    fit = _line(points)
    if fit is None:
        return None
    if len(points) >= 5 and fit[2] > max(3.0, BAR_OFF * fit[0] * (points[-1][0] - points[0][0])):
        # one picture may show something else there (the player's controls fading in or out)
        fit = min((f for f in (_line(points[:i] + points[i + 1:]) for i in range(len(points))) if f), key=lambda f: f[2])
    speed, start, off, scatter = fit
    span = points[-1][0] - points[0][0]
    moved = speed * span
    if speed <= 0 or moved < BAR_MOVED or off > max(3.0, BAR_OFF * moved):
        return None
    # How sure the place in the video is: the bar's end is read to a few pixels (a recording draws so thin a line
    # late), so the speed is known the less exactly the shorter the bar was watched, and the place is its length
    # over that speed.
    scatter = max(scatter, BAR_READ)
    mean = sum(t for t, _ in points) / len(points)
    unsure = 2 * scatter / math.sqrt(sum((t - mean) ** 2 for t, _ in points)) / speed
    kept = known is not None and known[1] < unsure and abs(speed - known[0]) <= unsure * speed
    if kept:
        # the same bar was watched longer before: its speed is known better than these pictures say
        start, (speed, unsure) = start + (speed - known[0]) * mean, known
    filled = start + speed * (points[0][0] + span / 2) - x0
    return {"y": (thick[0] + thick[1]) // 2, "x0": x0, "start": start, "speed": speed, "thick": thick[1] - thick[0] + 1,
            "unsure": unsure, "kept": kept, "within": filled / speed * unsure + 2 * scatter / speed, "colour": tuple(left)}


def bar_left(image, x, y, colour):
    """Where a bar begins that a recording of a part of the screen shows from that part's left edge on: the x of
    its left end in a picture of the whole screen, where (x, y) is the bar at that edge. None when the picture
    does not show the bar's colour there (the bar has not filled that far now, or is not shown any more)."""
    if not 0 <= x < image.width:
        return None
    for row in (y, y - 1, y + 1):       # a bar two pixels thick: its middle may be either row
        if 0 <= row < image.height:
            data = image.crop((0, row, image.width, row + 1)).convert("RGB").tobytes()
            if _near(data[3 * x:3 * x + 3], colour, BAR_SAME):
                return _reach(data, x, -1)
    return None


def bar_shows(image, x0, y, colour, end, slack):
    """Whether a picture shows the bar that begins at (x0, y) in `colour`, filled to about x = end."""
    if not 0 <= x0 < image.width:
        return False
    for row in (y, y - 1, y + 1):       # a bar two pixels thick: its middle may be either row
        if 0 <= row < image.height:
            data = image.crop((0, row, image.width, row + 1)).convert("RGB").tobytes()
            if _near(data[3 * x0:3 * x0 + 3], colour, BAR_SAME) and abs(_reach(data, x0, 1) - end) <= slack:
                return True
    return False


def bar_follow(video, bar, start, toward, work, cancel=None, steps=10):
    """How far from `start` toward `toward` (seconds of a recording, either direction) a bar that was read is
    still shown where it must be by then: the last such second. bar is {"x0", "y", "colour", "zero": the video's
    second at the recording's 0 s, "speed", "unsure", "cut": pixels of it left of the picture}. One picture
    without it does not end it (the player's controls come over it); two in a row do, and the second in between
    is then narrowed down with two more pictures."""
    span = toward - start
    if abs(span) < 2:
        return toward

    def shown(pictures):
        out = []
        for t, image in pictures:
            filled = (bar["zero"] + t) * bar["speed"] - bar.get("cut", 0)
            out.append((t, filled >= 1 and bar_shows(image, bar["x0"], bar["y"], bar["colour"], bar["x0"] + filled,
                                                     max(8.0, (0.03 + bar["unsure"]) * filled))))
        return out
    count = max(2, min(steps, int(abs(span) // 3)))
    looks = shown(frames(video, [round(start + span * (i + 1) / count, 2) for i in range(count)], work, cancel=cancel))
    last, gone = start, None
    for i, (t, ok) in enumerate(looks):
        if ok:
            last = t
        elif i + 1 >= len(looks) or not looks[i + 1][1]:
            gone = t
            break
    if gone is None:
        return toward if looks and last == looks[-1][0] else last
    for _ in range(2):
        middle = round((last + gone) / 2, 2)
        hit = shown(frames(video, [middle], work, cancel=cancel))
        if hit and hit[0][1]:
            last = middle
        else:
            gone = middle
    return round(last, 1)


def progress_bar(shots, rows=None, known=None):
    """A player's progress bar in successive pictures [(seconds, RGB image)] of one recording: a thin line of one
    colour whose left end stays where it is and whose right end moves right at a steady speed. rows (top, bottom)
    limits where it is looked for. Returns {"y", "x0", "start": the right end's x at 0 s, "speed": pixels per
    second, "thick", "unsure": how unsure the speed is (a share of it), "within": how many seconds the place in the
    video read from it may be off, "colour"} in the pictures' pixels, or None. The colour is not asked about: any bar that
    fills counts. known {"x0", "y", "speed", "unsure"} is the bar an earlier, longer look found: where the same bar
    is found again at a speed that fits, the better known speed is kept ("kept": True)."""
    found = _bar_in(shots, rows, known)
    if found is None and len(shots) >= 5:
        found = _bar_in(shots[:-1], rows, known)        # the last picture may be past the video's end
    return found


def _bar_in(shots, rows, known=None):
    from PIL import ImageChops
    if len(shots) < 4:
        return None
    first, last = shots[0][1], shots[-1][1]
    w, h = last.size
    if any(image.size != (w, h) for _, image in shots) or w < BAR_RUN:
        return None
    top, bottom = (max(0, rows[0]), min(h, rows[1])) if rows else (0, h)
    if bottom <= top:
        return None
    a, b = first.crop((0, top, w, bottom)), last.crop((0, top, w, bottom))

    def most(image):
        red, green, blue = image.split()
        return ImageChops.lighter(ImageChops.lighter(red, green), blue)
    # what the bar gained between the first and the last picture: changed, and one flat colour in the last
    changed = most(ImageChops.difference(a, b)).point(lambda v: 255 if v > 36 else 0)
    edges = most(ImageChops.difference(b, ImageChops.offset(b, 1, 0))).point(lambda v: 255 if v > 24 else 0)
    data = ImageChops.multiply(changed, ImageChops.invert(edges)).tobytes()
    run, found = re.compile(b"\xff{%d,}" % BAR_MOVED), []
    for y in range(bottom - top):
        found += [(top + y, hit.start(), hit.end()) for hit in run.finditer(data[y * w:(y + 1) * w])]
    found.sort(key=lambda row: row[1] - row[2])
    seen, tries = [], 0         # (top, bottom, left, right) of what was looked at: the picture of a video has many
    for y, start, end in found[:4000]:      # flat stretches that changed, nearly all of them thicker than a bar
        x = (start + end) // 2
        if any(t <= y <= u and l <= x <= r for t, u, l, r in seen):
            continue
        thick = _thick(last, x, y)
        if thick[1] - thick[0] + 1 > BAR_THICK:
            seen.append((thick[0], thick[1], start, end))
            continue
        row = last.crop((0, y, w, y + 1)).tobytes()
        x0, x1 = _reach(row, x, -1), _reach(row, x, 1)
        seen.append((thick[0], thick[1], x0, x1))
        if x1 - x0 < BAR_RUN:
            continue
        same = known is not None and abs(x0 - known["x0"]) <= 2 and thick[0] - 2 <= known["y"] <= thick[1] + 2
        hit = _bar_at(shots, y, x0, thick, (known["speed"], known["unsure"]) if same else None)
        if hit is not None:
            return hit
        tries += 1
        if tries >= 60:
            break
    return None


def sheet(shots, columns=4, cell_width=480):
    """Frames in reading order on one image, each with its time in the corner."""
    from PIL import Image, ImageDraw
    if not shots:
        return None
    columns = min(columns, len(shots))
    w, h = shots[0][1].size
    cw = min(cell_width, w)
    ch = max(1, round(h * cw / w))
    rows, gap = math.ceil(len(shots) / columns), 4
    page = Image.new("RGB", (columns * cw + (columns - 1) * gap, rows * ch + (rows - 1) * gap), (18, 18, 18))
    draw = ImageDraw.Draw(page)
    for i, (t, image) in enumerate(shots):
        x, y = (i % columns) * (cw + gap), (i // columns) * (ch + gap)
        page.paste(image.resize((cw, ch)), (x, y))
        label = clock(t)
        box = draw.textbbox((x + 5, y + 3), label)
        draw.rectangle((box[0] - 4, box[1] - 2, box[2] + 4, box[3] + 2), fill=(0, 0, 0))
        draw.text((x + 5, y + 3), label, fill=(255, 255, 255))
    return page


CAPTION_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def captioned(page, text):
    """The sheet with a line under its frames: what a reader of the picture alone must know about the recording."""
    from PIL import Image, ImageDraw, ImageFont
    size = max(12, min(22, page.size[0] // 70))
    try:
        font = ImageFont.truetype(CAPTION_FONT, size)
    except OSError:
        font = ImageFont.load_default()
    probe, lines, line = ImageDraw.Draw(page), [], ""
    for word in text.split():
        trial = (line + " " + word).strip()
        if line and probe.textlength(trial, font=font) > page.size[0] - 16:
            lines.append(line)
            line = word
        else:
            line = trial
    lines.append(line)
    step = size + 6
    out = Image.new("RGB", (page.size[0], page.size[1] + step * len(lines) + 10), (255, 204, 0))
    out.paste(page, (0, 0))
    draw = ImageDraw.Draw(out)
    for i, row in enumerate(lines):
        draw.text((8, page.size[1] + 5 + i * step), row, fill=(0, 0, 0), font=font)
    return out


# ---- what the sound is --------------------------------------------------------------------------------------------

def sound_levels(wav, cancel=None):
    """Level and silences over time (ffmpeg volumedetect + silencedetect at -45 dBFS for 1.5 s)."""
    text = run_local([FFMPEG, "-nostdin", "-hide_banner", "-i", str(wav), "-af",
                      "silencedetect=noise=-45dB:d=1.5,volumedetect", "-f", "null", "-"], "measuring the sound", 120,
                     memory_mib=400, cancel=cancel)
    starts = [float(v) for v in re.findall(r"silence_start: (-?[\d.]+)", text)]
    ends = [float(v) for v in re.findall(r"silence_end: (-?[\d.]+)", text)]
    mean = re.findall(r"mean_volume: (-?[\d.]+) dB", text)
    peak = re.findall(r"max_volume: (-?[\d.]+) dB", text)
    return {"mean_db": float(mean[-1]) if mean else None, "max_db": float(peak[-1]) if peak else None,
            "silences": [[round(max(0.0, a), 2), None if b is None else round(b, 2)]
                         for a, b in zip(starts, ends + [None] * (len(starts) - len(ends)))]}


def verified_model(spec):
    path = os.path.join(WHISPER_DIR, spec["file"])
    try:
        st = os.stat(path)
    except OSError:
        return None, f"{spec['file']} is not installed in {WHISPER_DIR}"
    key = (path, st.st_size, st.st_mtime_ns)
    if key not in _VERIFIED:
        with open(path, "rb") as f:
            _VERIFIED[key] = hashlib.file_digest(f, "sha256").hexdigest() == spec["sha256"]
    return (path, None) if _VERIFIED[key] else (None, f"{spec['file']} does not match its pinned sha256")


def mem_available_mib():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def listen(source, work, cut=None, words=True, language="auto", quality="standard", cancel=None, tag=""):
    """The sound as levels, silences and (words=True) timed text. Writes work/sound-16k.wav (mono, 16 kHz: what a
    model that takes audio is given). Times are seconds of the recording. Never another model on its own.
    tag names the files of a closer look at one passage (sound-16k<tag>.wav, transcript<tag>.json), so that the
    words of the whole recording stay what they were."""
    wav = os.path.join(work, f"sound-16k{tag}.wav")
    trim = ["-ss", f"{cut[0]:.3f}", "-to", f"{cut[1]:.3f}"] if cut else []
    run_local([FFMPEG, "-nostdin", "-v", "error", "-y", *trim, "-i", str(source), "-ac", "1", "-ar", "16000",
               "-c:a", "pcm_s16le", wav], "decoding the sound", 120, memory_mib=400, cancel=cancel)
    offset = cut[0] if cut else 0.0
    levels = sound_levels(wav, cancel)
    levels["silences"] = [[round(offset + a, 2), None if b is None else round(offset + b, 2)] for a, b in levels["silences"]]
    out = {"levels": levels, "wav": wav}
    if not words:
        return out
    if levels["max_db"] is None or levels["max_db"] < -60:
        return dict(out, transcript={"skipped": "the sound is silent"})
    spec = TRANSCRIBERS[quality]
    model, problem = verified_model(spec)
    if problem or not os.access(WHISPER_CLI, os.X_OK):
        return dict(out, transcript={"error": "TRANSCRIBER_MISSING", "message": "not transcribed: " + (
            problem or f"{WHISPER_CLI} is not available")})
    free = mem_available_mib()
    if free is not None and free < spec["mib"] + 256:
        return dict(out, transcript={"error": "MEMORY", "message": f"not transcribed: {free} MiB of memory is free and "
                    f"{spec['name']} needs about {spec['mib'] + 256} MiB; watch the recording again later for the words"})
    lang = (language or "auto").lower()
    base = os.path.join(work, "transcript" + tag)
    argv = [WHISPER_CLI, "-m", model, "-f", wav, "-l", lang, "-t", str(THREADS), "-mc", "0", "-oj", "-of", base, "-np"]
    if lang == "zh":
        argv += ["--prompt", ZH_PROMPT]
    length = duration(wav) or 60
    run_local(argv, f"transcribing the sound ({spec['name']}, CPU)", 120 + 3 * length, memory_mib=spec["mib"], cancel=cancel)
    with open(base + ".json", errors="replace") as f:
        data = json.load(f)
    silences = [(a, b if b is not None else float("inf")) for a, b in levels["silences"]]
    end = round(offset + duration(wav), 2) if duration(wav) else None
    segments, dropped = [], 0
    for seg in data.get("transcription") or []:
        text = str(seg.get("text") or "").strip()
        ms = seg.get("offsets") or {}
        a, b = round(offset + ms.get("from", 0) / 1000, 2), round(offset + ms.get("to", 0) / 1000, 2)
        if not text:
            continue
        if end is not None:
            b = min(b, end)  # whisper pads its last window to 30 s: no word is said after the sound's end
        if b <= a or sum(max(0.0, min(b, y) - max(a, x)) for x, y in silences) >= 0.8 * (b - a):
            dropped += 1     # text over a measured silence: whisper's known hallucination, not speech
            continue
        segments.append([a, b, text])
    return dict(out, transcript={"by": f"{spec['name']}, whisper.cpp on this computer's CPU", "file": base + ".json",
                                 "language": (data.get("result") or {}).get("language") or lang,
                                 "segments": segments, "dropped_in_silence": dropped})


def mux(video, sound, out, cancel=None):
    """Picture and sound in one file, for whatever can play or read a video."""
    run_local([FFMPEG, "-nostdin", "-v", "error", "-y", "-i", video, "-i", sound, "-c:v", "copy", "-c:a", "aac",
               "-b:a", "128k", "-shortest", "-movflags", "+faststart", out], "joining picture and sound", 120,
              memory_mib=400, cancel=cancel)
    return out


def prune(base, keep=KEEP):
    try:
        names = sorted((n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n))),
                       key=lambda n: os.stat(os.path.join(base, n)).st_mtime)
    except OSError:
        return
    for name in names[:-keep] if keep else names:
        shutil.rmtree(os.path.join(base, name), ignore_errors=True)
