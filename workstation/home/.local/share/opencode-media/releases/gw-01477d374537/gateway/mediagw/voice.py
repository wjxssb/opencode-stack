"""Live voice: what the person says, heard as they say it, and what the agent says, spoken back.

One Ear per sound source of a Live session (the person's microphone, the computer's own playback):
- the PCM (16 kHz mono s16le) arrives in short chunks; it is never stored beyond a 30 s ring;
- a voice-activity detector (Silero, CPU) finds where speech starts and ends;
- while someone speaks, a streaming recognizer on the CPU (X-ASR zh-en, 480 ms chunks) gives draft text (partials);
- when the speech ends, the text of record (the final) comes from the V100's Qwen3-ASR when that model is READY,
  within a deadline; when the V100 holds the video model, is loading, hot or gone, or misses the deadline, the CPU
  recognizer's own text is the final, and the event says which recognizer made it and why (the user's choice of
  2026-12-10: in Live, ordinary conversation never waits for the V100).

One Mouth per session: sentences to speak are synthesised on the CPU (VITS MeloTTS zh_en) one at a time and streamed
to the panel, which plays them. When the person starts to speak while the agent's voice is playing, the Mouth stops
(barge-in) and says how far it had got.

This is application-level duplex: hearing, speaking and the agent's turns run at the same time as separate processes
joined by events. No model here hears and speaks natively at once, and nothing says otherwise.
"""
from __future__ import annotations

import base64
import collections
import difflib
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

SR = 16000
PCM_MAX = 64 << 10                 # one POSTed chunk
RING_S = 30.0
# One sentence is synthesised in a few seconds; one that is not back in this time is given up then and there (Codex rounds 30
# and 31): the person is told it was not spoken, the mouth is silent from that moment, and what the synthesis brings back later
# is never played. Whoever waits for the model that long is told the same.
SYNTH_STUCK_S = 45.0
WARM_TTS_S = 120.0         # the first load of the voice model, at start (a sentence asked meanwhile has its own deadline)
SAY_QUEUE_MAX = 32          # sentences waiting to be synthesised for one session: more are not taken, and said so
FAILED_ANSWERS_KEPT = 256   # answers one of whose sentences failed: their later sentences fail too
MARKS_S = 120.0                    # chunk capture times kept to place segments on the wall clock (longer than any segment)
PRE_ROLL_S = 0.6                   # audio kept before the detector's 'speech' (its own decision lags the onset)
LEAD_S = 0.3                       # audio before the detector's segment given to the finals (its segment clips the first syllable)
PARTIAL_EVERY_S = 0.48
GPU_DEADLINE_S = float(os.environ.get("OPENCODE_LIVE_GPU_ASR_DEADLINE_S", "3.0"))
ECHO_WINDOW_S = 3.0                # a final this soon after the agent's voice stopped is checked against what it said
SPEAKING_SOURCES = ("microphone",)            # where the person speaks (barge-in)
HEARING_SOURCES = ("microphone", "system_audio")   # where the agent's own voice can come back (echo guard)


def _now():
    return time.time()


# ---------------------------------------------------------------------------------------------- models (lazy, shared)
class Models:
    """The CPU models, loaded on first use and shared by every session (sherpa-onnx; no GPU)."""

    def __init__(self, cfg):
        v = cfg.get("voice") or {}
        root = os.path.expanduser(v.get("models") or os.environ.get("OPENCODE_LIVE_VOICE_MODELS", ""))
        self.root = root
        self.site = os.path.expanduser(v.get("site") or os.environ.get("OPENCODE_LIVE_VOICE_SITE", ""))
        self.threads = int(v.get("threads") or 4)
        self.lock = threading.RLock()           # so() is called with it held (tts(), recognizer())
        self._so = None
        self._rec = None
        self._off = None
        self.off_lock = threading.Lock()        # one offline decode at a time (shared recognizer)
        self.error = None

    def available(self):
        return bool(self.root) and os.path.isdir(self.root)

    def so(self):
        with self.lock:
            if self._so is None:
                if self.site and self.site not in sys.path:
                    sys.path.insert(0, self.site)
                import sherpa_onnx  # noqa: WPS433 - optional dependency, loaded only when Live voice is used
                self._so = sherpa_onnx
            return self._so

    def vad(self):
        so = self.so()
        c = so.VadModelConfig()
        c.silero_vad.model = os.path.join(self.root, "silero-vad", "silero_vad.onnx")
        c.silero_vad.threshold = 0.5
        c.silero_vad.min_silence_duration = 0.45
        c.silero_vad.min_speech_duration = 0.2
        c.silero_vad.max_speech_duration = 28.0
        c.silero_vad.window_size = 512
        c.sample_rate = SR
        c.num_threads = 1
        return so.VoiceActivityDetector(c, buffer_size_in_seconds=60)

    def recognizer(self):
        with self.lock:
            if self._rec is None:
                so = self.so()
                a = os.path.join(self.root, "x-asr-zh-en", "chunk-480ms-model")
                self._rec = so.OnlineRecognizer.from_transducer(
                    tokens=f"{a}/tokens.txt", encoder=f"{a}/encoder-480ms.onnx", decoder=f"{a}/decoder-480ms.onnx",
                    joiner=f"{a}/joiner-480ms.onnx", num_threads=self.threads, sample_rate=SR, feature_dim=80,
                    decoding_method="greedy_search")
            return self._rec

    def offline(self):
        """SenseVoice-small (int8, CPU): the CPU's text of record for a whole utterance, when its model is installed.
        The streaming model (drafts, barge-in) drops the end of sentences in its final and is weak outside Mandarin."""
        with self.lock:
            if self._off is None:
                d = os.path.join(self.root, "sense-voice-int8")
                if not os.path.exists(os.path.join(d, "model.int8.onnx")):
                    self._off = False
                else:
                    self._off = self.so().OfflineRecognizer.from_sense_voice(
                        model=f"{d}/model.int8.onnx", tokens=f"{d}/tokens.txt", num_threads=self.threads,
                        language="auto", use_itn=True)
            return self._off or None

    def tts_command(self):
        """The voice model's own process (tts_worker.py; voice.Synth owns it)."""
        return [sys.executable, "-B", os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts_worker.py"),
                self.root, str(self.threads), self.site or ""]

    CPU_MODEL = "X-ASR-zh-en (480 ms, CPU)"
    OFFLINE_MODEL = "SenseVoice-small int8 (CPU)"
    TTS_MODEL = "MeloTTS zh_en (VITS, CPU)"


# ---------------------------------------------------------------------------------------------- the V100 recognizer
class V100Asr:
    """The ASR daemon on deb (PROTOCOL.md 1.2) through its SSH-forwarded socket: status, and one-shot transcription of
    a finished utterance. A synchronous client: one connection, re-opened when it drops."""

    def __init__(self, cfg):
        v = cfg.get("voice") or {}
        run = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        self.socket = os.path.expanduser(v.get("asr_socket") or f"{run}/opencode-asr/asr.sock")
        self.token_file = os.path.expanduser(v.get("asr_token_file") or "~/.local/state/opencode-voice/asr.token")
        self.enabled = v.get("asr_gpu") is True
        self.lock = threading.Lock()
        self.sock = None
        self.state = {"ready": False, "reason": "UNKNOWN", "checked": 0.0, "model": None}
        self.nreq = 0

    def _token(self):
        st = os.stat(self.token_file)
        if st.st_mode & 0o077:
            raise PermissionError("the ASR token file is readable by others")
        with open(self.token_file) as f:
            return f.read().strip()

    @staticmethod
    def _frame(kind, body):
        return bytes([kind]) + struct.pack(">I", len(body)) + body

    def _send(self, msg):
        self.sock.sendall(self._frame(0x4A, json.dumps(msg).encode()))

    def _recv(self, deadline):
        def need(n):
            buf = b""
            while len(buf) < n:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("ASR daemon did not answer in time")
                self.sock.settimeout(left)
                chunk = self.sock.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError("ASR daemon closed the connection")
                buf += chunk
            return buf
        head = need(5)
        body = need(struct.unpack(">I", head[1:])[0])
        if head[0] != 0x4A:
            return {"type": "_audio"}
        return json.loads(body)

    def _connect(self, deadline):
        if self.sock is not None:
            return
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(max(0.1, deadline - time.monotonic()))
        s.connect(self.socket)
        self.sock = s
        self._send({"type": "hello", "protocol": [1], "token": self._token(), "role": "client",
                    "client": {"name": "opencode-live", "version": "0.1.0"}})
        while True:
            m = self._recv(deadline)
            if m["type"] == "error":
                self._drop()
                raise ConnectionError(m.get("code") or "ASR_ERROR")
            if m["type"] == "welcome":
                self._absorb(m.get("tiers"))
                return

    def _absorb(self, tiers):
        gpu = next((t for t in tiers or [] if t.get("tier") == "gpu"), None)
        self.state = {"ready": bool(gpu and gpu.get("state") in ("READY", "BUSY")),
                      "reason": (gpu or {}).get("reason") or ((gpu or {}).get("state") if gpu else "NO_GPU_TIER"),
                      "model": (gpu or {}).get("model"), "checked": time.monotonic()}

    def _drop(self):
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None

    def status(self, max_age=2.0):
        """READY or why not, at most max_age seconds old (asked again when older)."""
        if not self.enabled:
            return {"ready": False, "reason": "DISABLED"}
        if time.monotonic() - self.state["checked"] < max_age:
            return self.state
        if not self.lock.acquire(timeout=0.05):
            return self.state                       # a transcription is running: its answer will refresh this
        try:
            deadline = time.monotonic() + 1.5
            self._connect(deadline)
            self._send({"type": "status"})
            while True:
                m = self._recv(deadline)
                if m["type"] == "status":
                    self._absorb(m.get("tiers"))
                    break
                if m["type"] == "error":
                    raise ConnectionError(m.get("code"))
        except (OSError, ConnectionError, TimeoutError, ValueError) as err:
            self._drop()
            self.state = {"ready": False, "reason": "UNREACHABLE", "detail": type(err).__name__,
                          "checked": time.monotonic(), "model": None}
        finally:
            self.lock.release()
        return self.state

    def transcribe(self, pcm, deadline_s=GPU_DEADLINE_S, language="auto"):
        """The text of one utterance from the GPU model, or an exception (never a CPU answer from the daemon)."""
        deadline = time.monotonic() + deadline_s
        if not self.lock.acquire(timeout=deadline_s):
            raise TimeoutError("ASR client busy")
        try:
            self._connect(deadline)
            self.nreq += 1
            ms = len(pcm) // 32
            self._send({"type": "transcribe", "request": f"lv-{self.nreq}", "language": language, "tier": "gpu",
                        "allow_fallback": False, "segmentation": "none" if ms < 28000 else "vad",
                        "audio": {"format": "pcm_s16le", "sample_rate": SR, "channels": 1, "bytes": len(pcm)}})
            for off in range(0, len(pcm), 32768):
                self.sock.sendall(self._frame(0x41, pcm[off:off + 32768]))
            while True:
                m = self._recv(deadline)
                if m["type"] == "result":
                    seg = (m.get("segments") or [{}])
                    return {"text": (m.get("text") or "").strip(), "model": seg[0].get("model"),
                            "decode_ms": m.get("decode_ms"), "status": m.get("status")}
                if m["type"] == "error":
                    if m.get("code") in ("GPU_EVICTED", "ASR_ENGINE_UNAVAILABLE"):
                        self.state = {**self.state, "ready": False, "reason": m.get("reason") or m.get("code"),
                                      "checked": time.monotonic()}
                    raise RuntimeError(m.get("reason") or m.get("code") or "ASR_ERROR")
        except BaseException:
            self._drop()                             # a half-read answer would desynchronise the next request
            raise
        finally:
            self.lock.release()


# ---------------------------------------------------------------------------------------------- hearing
def _level(pcm16):
    import numpy as np
    if pcm16.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean((pcm16.astype(np.float32) / 32768.0) ** 2)))
    # roughly 0 at -60 dBFS, 1 at -10 dBFS
    import math
    return max(0.0, min(1.0, (20 * math.log10(max(rms, 1e-6)) + 60) / 50))


DRAFT_ECHO_CHARS = 0.75   # a draft whose characters are this much the agent's sentence's own is its voice heard back


def echo_match(heard, said, draft=False):
    """Is `heard` the agent's sentence `said` coming back through the room or the computer's output?
    ratio: the whole texts alike. cover: how much of what was heard is found, in order, in what was said (a draft is
    only the start of a sentence, and mishears some of it). For a draft also chars: the share of its characters that
    occur in the sentence at all, in any order. Through speakers a streaming draft garbles the echo (said 红方块在左、
    绿框在右, heard 在座，对方在右: cover 0.5, chars 0.83), while a person cutting in uses mostly other words
    (停一下，不用说了 0.33; 等一下，红色方块在哪, about the same thing, 0.56) - measured on the 12-11 runs."""
    norm = lambda s: re.sub(r"[\W_]+", "", s.lower())
    t, s = norm(heard), norm(said)
    if len(t) < 2 or not s:
        return None
    sm = difflib.SequenceMatcher(None, t, s, autojunk=False)
    r = sm.ratio()
    cover = sum(blk.size for blk in sm.get_matching_blocks()) / len(t)
    chars = sum(1 for c in t if c in set(s)) / len(t)
    if r >= 0.6 or (len(t) >= 4 and (t in s or cover >= 0.6)) or (draft and len(t) >= 4 and chars >= DRAFT_ECHO_CHARS):
        return {"ratio": round(r, 2), "cover": round(cover, 2), "chars": round(chars, 2), "said": said[:120]}
    return None


HEAR_BEHIND_S = 30.0      # sound waiting to be recognised; past it what comes in is not kept, and its utterance says so


class Ear:
    """One sound source of a Live session: speech found, draft text while it lasts, the text of record after."""

    def __init__(self, voice, sid, src, of=None):
        self.voice, self.sid, self.src = voice, sid, src
        # the Live this ear hears for (Live.token): recognition can end long after a stop, and then its words go nowhere
        self.of = of
        self.q = collections.deque()                  # (captured_at, samples), or [seconds] of sound that was not kept
        self.waiting = 0                              # samples in q
        self.cv = threading.Condition()
        self.gap = None                               # (samples heard before it, seconds) of the last sound not kept
        self.ring = collections.deque()               # (t_first_sample, float32 array)
        self.ring_n = 0
        self.stopped = False
        self.heard = 0                                 # samples processed
        self.t0 = None                                 # wall time of sample 0 (from the chunks' capture times)
        self.marks = collections.deque()               # (sample index, wall time) of each chunk's first sample
        self.speaking = False
        self.utt = None                                # the open utterance
        self.counts = {"utterances": 0, "gpu": 0, "cpu": 0, "echo": 0, "lost_s": 0.0}
        self.camera_queue = collections.deque()
        self.camera_busy = False
        self.thread = threading.Thread(target=self._run, name=f"live-ear-{src.id}", daemon=True)
        self.thread.start()

    # called from request threads
    def feed(self, pcm_bytes, captured_at, lost=0.0):
        """`lost`: seconds of sound before this chunk that its sender had to leave out."""
        import numpy as np
        x = np.frombuffer(pcm_bytes[: len(pcm_bytes) // 2 * 2], dtype="<i2")
        self.src.audio.append((captured_at, _level(x), None))
        with self.cv:
            if lost > 0:
                self._hole(lost)
            kept = self.waiting + len(x) <= HEAR_BEHIND_S * SR
            if kept:
                self.q.append((captured_at, x))
                self.waiting += len(x)
            else:
                # Not kept, and the hole stays where it was: the utterance over it is never told as whole (Codex round 25:
                # the oldest chunk went silently, and a sentence without a word in it reached the agent as the person's)
                self._hole(len(x) / SR)
            self.cv.notify()
        return kept

    def _hole(self, seconds):
        if not self.q or len(self.q[-1]) != 1:
            self.q.append([0.0])
        self.q[-1][0] += seconds
        self.counts["lost_s"] = round(self.counts["lost_s"] + seconds, 1)

    def stop(self):
        with self.cv:
            self.stopped = True
            self.cv.notify()

    # the ear's own thread
    def _run(self):
        try:
            vad = self.voice.models.vad()
        except Exception as err:  # noqa: BLE001 - reported once as an event; the source stays (levels still flow)
            self.voice.live.emit(self.sid, of=self.of, event="voice", state="unavailable", source=self.src.id,
                                 error=f"{type(err).__name__}: {err}"[:300], by="gateway")
            return
        import numpy as np
        while True:
            with self.cv:
                while not self.q and not self.stopped:
                    self.cv.wait(timeout=1.0)
                if self.stopped:
                    return
                item = self.q.popleft()
                if len(item) == 2:
                    self.waiting -= len(item[1])
            if len(item) == 1:
                self._missed(item[0])
                continue
            captured_at, x = item
            f = x.astype(np.float32) / 32768.0
            n = len(f)
            # the wall clock of this chunk's first sample: the capture time the client gave, else now minus its length
            start_t = captured_at if captured_at else _now() - n / SR
            if self.t0 is None:
                self.t0 = start_t - self.heard / SR
            self.marks.append((self.heard, start_t))
            while len(self.marks) > 1 and self.heard - self.marks[1][0] > MARKS_S * SR:
                self.marks.popleft()
            self.ring.append((start_t, f))
            self.ring_n += n
            while self.ring and self.ring_n - len(self.ring[0][1]) > RING_S * SR:
                self.ring_n -= len(self.ring.popleft()[1])
            vad.accept_waveform(f)
            self.heard += n
            now_speech = vad.is_speech_detected()
            opened = False
            if now_speech and self.utt is None:
                self._open(start_t + n / SR)
                opened = True
            if self.utt is not None:
                # The opening chunk is already in the pre-roll _open gave the recognizer: it is decoded, not fed again
                # (Codex round 10 on #101: every utterance began with its onset chunk twice).
                self._feed_utt(None if opened else f)
            while not vad.empty():
                seg = vad.front
                samples = np.array(seg.samples, dtype=np.float32)
                seg_t0 = self._wall(seg.start)
                seg_t1 = self._wall_end(seg.start + len(samples))
                vad.pop()
                lead = self._before(seg_t0, LEAD_S)
                self._close(np.concatenate([lead, samples]) if len(lead) else samples, seg_t0 - len(lead) / SR, seg_t1)

    def _missed(self, seconds):
        """Sound that came while recognition was too far behind is not there: said at once, and by the utterance it is in."""
        self.gap = (self.heard, seconds)
        if self.utt is not None:
            self.utt["lost"] = self.utt.get("lost", 0.0) + seconds
        self.voice.live.emit(self.sid, of=self.of, event="voice", state="missed", source=self.src.id, source_kind=self.src.kind,
                             lost_s=round(seconds, 1), utterance=self.utt["id"] if self.utt else None, by="asr")

    def _after_gap(self):
        """Seconds missing right before what begins now: its first words may be among them."""
        return self.gap[1] if self.gap is not None and self.heard - self.gap[0] <= (PRE_ROLL_S + 1.0) * SR else 0.0

    def _wall(self, i):
        """The wall time of sample i, from the capture time of the chunk it came in: counting samples from the first
        chunk drifts whenever the client sends less than real time (gaps, a slow link), seconds over a long session."""
        best = None
        for k, t in self.marks:
            if k > i:
                break
            best = (k, t)
        if best is None:
            return self.t0 + i / SR
        return best[1] + (i - best[0]) / SR

    def _wall_end(self, i):
        """The wall time just after sample i - 1 (the end of a span ending before sample i), from its own chunk's capture
        time: a span with a gap inside ends where its last sample was heard, not its length after its start (Codex round
        38 on #101: one second at t=100 and one at t=110 ended at 102, not 111)."""
        return self._wall(i - 1) + 1 / SR if i > 0 else self._wall(0)

    def _before(self, t, secs):
        """The audio of the ring in [t - secs, t): the onset the detector's segment leaves out."""
        import numpy as np
        out = []
        for st, f in self.ring:
            a, b = st, st + len(f) / SR
            if b <= t - secs or a >= t:
                continue
            i0 = max(0, int(round((t - secs - a) * SR)))
            i1 = min(len(f), int(round((t - a) * SR)))
            if i1 > i0:
                out.append(f[i0:i1])
        return np.concatenate(out) if out else np.zeros(0, np.float32)

    def _open(self, detected_at):
        """Speech began (the detector decided now; the speech itself began up to PRE_ROLL_S earlier)."""
        rec = None
        try:
            rec = self.voice.models.recognizer()
        except Exception as err:  # noqa: BLE001
            self.voice.live.emit(self.sid, of=self.of, event="voice", state="cpu_asr_unavailable", error=str(err)[:200], by="gateway")
        stream = rec.create_stream() if rec else None
        import numpy as np
        pre = []
        want = int(PRE_ROLL_S * SR)
        for t, f in reversed(self.ring):
            pre.insert(0, f)
            want -= len(f)
            if want <= 0:
                break
        if stream is not None and pre:
            stream.accept_waveform(SR, np.concatenate(pre)[-int(PRE_ROLL_S * SR):])
        self.utt = {"rec": rec, "stream": stream, "detected_at": detected_at, "last_partial": "", "partial_at": 0.0,
                    "rev": 0, "id": f"{self.src.id}-{self.counts['utterances'] + 1}", "lost": self._after_gap()}
        self.counts["utterances"] += 1
        self.voice.heard_start(self.sid, self.src, self.utt["id"], detected_at, of=self.of)

    def _feed_utt(self, f):
        """Give the recognizer this chunk (None: nothing new, only decode) and emit a draft when it says something new."""
        u = self.utt
        if u["stream"] is None:
            return
        if f is not None:
            u["stream"].accept_waveform(SR, f)
        rec = u["rec"]
        while rec.is_ready(u["stream"]):
            rec.decode_stream(u["stream"])
        now = _now()
        if now - u["partial_at"] >= PARTIAL_EVERY_S:
            text = _clean_asr(rec.get_result(u["stream"]))
            u["partial_at"] = now
            if text and text != u["last_partial"]:
                u["last_partial"] = text
                u["rev"] += 1
                self.voice.live.emit(self.sid, of=self.of, event="transcript", source=self.src.id, source_kind=self.src.kind,
                                     utterance=u["id"], final=False, text=text, rev=u["rev"], tier="cpu",
                                     model=Models.CPU_MODEL, by="asr", draft=True)
                self.voice.draft_heard(self.sid, self.src, u["id"], text, of=self.of)

    def _close(self, samples, seg_t0, seg_t1=None):
        """Speech ended: the text of record, from the V100 when it can within the deadline, else the CPU's."""
        import numpy as np
        u = self.utt
        self.utt = None
        if u is None:                                   # a segment the detector closed before it said 'speech'
            u = {"rec": None, "stream": None, "detected_at": seg_t0, "last_partial": "", "rev": 0,
                 "id": f"{self.src.id}-{self.counts['utterances'] + 1}", "lost": self._after_gap()}
            self.counts["utterances"] += 1
        speech_to = seg_t1 if seg_t1 is not None else seg_t0 + len(samples) / SR
        ended_at = _now()
        cpu_text = ""
        cpu_ms = None
        if u["stream"] is not None:
            t = time.monotonic()
            u["stream"].accept_waveform(SR, np.zeros(int(0.5 * SR), dtype=np.float32))
            u["stream"].input_finished()
            while u["rec"].is_ready(u["stream"]):
                u["rec"].decode_stream(u["stream"])
            cpu_text = _clean_asr(u["rec"].get_result(u["stream"]))
            cpu_ms = round(1000 * (time.monotonic() - t))
        # the CPU's text of record: SenseVoice on the whole utterance (complete sentences, better outside Mandarin),
        # except English, where the streaming model is the better of the two (measured on the models' own test sets)
        cpu_model = Models.CPU_MODEL
        stream_text = cpu_text
        off = self.voice.models.offline()
        if off is not None and len(samples):
            t = time.monotonic()
            x = np.concatenate([np.zeros(int(0.25 * SR), np.float32), np.asarray(samples, dtype=np.float32),
                                np.zeros(int(0.3 * SR), np.float32)])
            with self.voice.models.off_lock:
                st = off.create_stream()
                st.accept_waveform(SR, x)
                off.decode_stream(st)
                sv, lang = _clean_asr(st.result.text), str(getattr(st.result, "lang", "") or "")
            cpu_ms = (cpu_ms or 0) + round(1000 * (time.monotonic() - t))
            if sv and "en" not in lang:
                cpu_text, cpu_model = sv, Models.OFFLINE_MODEL
        self.voice.heard_end(self.sid, self.src, u["id"], speech_to, of=self.of)
        # the segment starts LEAD_S before the detector's own start (from the ring): its start clips the first syllable
        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
        gpu = self.voice.v100.status()
        text, tier, model, why, gpu_ms = cpu_text, "cpu", cpu_model, None, None
        if gpu.get("ready"):
            t = time.monotonic()
            try:
                r = self.voice.v100.transcribe(pcm)
                gpu_ms = round(1000 * (time.monotonic() - t))
                text, tier, model = _clean_asr(r["text"]), "gpu", r.get("model") or "Qwen3-ASR (V100)"
            except Exception as err:  # noqa: BLE001 - the CPU text stands; the event says why
                gpu_ms = round(1000 * (time.monotonic() - t))
                why = f"V100 {type(err).__name__}: {str(err)[:80]}"
        elif gpu.get("reason") != "DISABLED":
            why = f"V100 {gpu.get('reason') or 'not ready'}"
        self.counts[tier] += 1
        final_at = _now()
        # the agent's own voice comes back through the room (microphone) and through the computer's output
        # (system_audio captures what the speakers play): either way it is not the person, nor the content played
        echo = self.voice.is_echo(self.sid, text, speech_to) if self.src.kind in HEARING_SOURCES else None
        if echo:
            self.counts["echo"] += 1
        self.voice.final_heard(self.sid, self.src, u["id"], text, echo, of=self.of)
        speech = dict(source=self.src.id, source_kind=self.src.kind, utterance=u["id"],
                             final=True, text=text, tier=tier, model=model, fallback_reason=why,
                             cpu_text=cpu_text if tier == "gpu" and cpu_text != text else None,
                             stream_text=stream_text if stream_text != text else None,
                             speech_from=round(seg_t0, 3), speech_to=round(speech_to, 3),
                             detected_at=round(u["detected_at"], 3), final_at=round(final_at, 3),
                             asr_ms=round(1000 * (final_at - ended_at)), gpu_ms=gpu_ms, cpu_ms=cpu_ms,
                             after_speech_ms=round(1000 * (final_at - speech_to)), echo=echo or None, by="asr",
                             # not the whole of what was said: for the person to see, never to be answered as their words
                             **({"incomplete": {"lost_s": round(u["lost"], 1)}} if u.get("lost") else {}))
        self._deliver(speech, pcm)

    def _deliver(self, speech, pcm):
        lv = self.voice.live
        pair = getattr(self.src.session, "camera_pair", None) if getattr(self.src, "session", None) else None
        if not pair or pair[1] is not self.src or speech.get("echo") or speech.get("incomplete") or not speech["text"]:
            lv.emit(self.sid, of=self.of, event="transcript", **speech)
            return
        # Snapshot the actual speaking interval before the ring advances. Do not block the ear on encoding
        # or GPU work: the next utterance must still be heard, and the speaker can interrupt playback.
        with lv.lock:
            if not lv.holds(self.of):
                return
            # Busy video inference must not erase a recognized sentence. Bound
            # media separately from the small, ordered transcript-only tail.
            if len(self.camera_queue) >= 32:
                lv.emit(self.sid, of=self.of, event="voice", state="missed", by="camera", source=self.src.id,
                        source_kind="microphone", utterance=speech["utterance"], lost_s=len(pcm) / 32000)
                return
            frames = [f for f in pair[0].since(speech["speech_from"])
                      if f[6] == self.of[1] and f[1] < speech["speech_to"]]
            retained = sum(len(f[5]) for _, batch, _, _ in self.camera_queue for f in batch)
            if len(self.camera_queue) >= 4 or retained + sum(len(f[5]) for f in frames) > 96 << 20:
                self.camera_queue.append((speech, [], None, 0))
            else:
                self.camera_queue.append((speech, frames, pcm, time.monotonic() + .30))
                lv.emit(self.sid, of=self.of, event="voice", state="analyzing", by="camera", utterance=speech["utterance"])
            if not self.camera_busy:
                self.camera_busy = True
                threading.Thread(target=self._camera_worker, name="live-camera", daemon=True).start()

    def _camera_worker(self):
        lv = self.voice.live
        while True:
            with lv.lock:
                if not self.camera_queue or not lv.holds(self.of):
                    self.camera_queue.clear()
                    self.camera_busy = False
                    return
                speech, frames, pcm, deadline = self.camera_queue.popleft()
            try:
                if pcm is None:
                    result = {"state": "QUEUE_FULL"}
                else:
                    result = lv.camera_turn(self.of, frames, pcm, dict(speech, join_deadline=deadline))
            except Exception as exc:
                lv.log("camera_failed", error=type(exc).__name__)
                result = {"state": "FAILED"}
            with lv.lock:
                cam = self.of[0].camera_pair[0]
                if result and lv.holds(self.of) and lv.holds((*self.of[:2], cam)):
                    lv.emit(self.sid, of=self.of, event="transcript", av=result, **speech)


def _clean_asr(text):
    text = (text or "").strip()
    # X-ASR writes word pieces with spaces between CJK characters; keep spaces only between Latin words
    text = re.sub(r"(?<=[　-鿿＀-￯])\s+(?=[　-鿿＀-￯])", "", text)
    text = re.sub(r"(?<=[　-鿿＀-￯])\s+(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])\s+(?=[　-鿿＀-￯])", "", text)
    return text


# ---------------------------------------------------------------------------------------------- speaking
_MD = [(re.compile(r"```.*?```", re.S), "。代码略。"), (re.compile(r"`([^`]*)`"), r"\1"),
       (re.compile(r"!\[[^\]]*\]\([^)]*\)"), ""), (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
       (re.compile(r"https?://\S+"), "链接"), (re.compile(r"^\s{0,3}#{1,6}\s*", re.M), ""),
       (re.compile(r"[*_~>|]+"), ""), (re.compile(r"^\s*[-+]\s+", re.M), ""),
       (re.compile(r"\$\$?.*?\$\$?", re.S), "公式"), (re.compile(r"\s+"), " ")]


def speakable(text):
    """Markdown and symbols out: what a person would read aloud from the answer."""
    t = text or ""
    for rx, rep in _MD:
        t = rx.sub(rep, t)
    return t.strip()


def sentences(text, limit=120):
    """Split into sentences short enough to start speaking quickly (the first is spoken while the rest synthesise)."""
    out = []
    for piece in re.split(r"(?<=[。！？!?；;\n])|(?<=[.] )", text):
        piece = piece.strip()
        while len(piece) > limit:
            cut = max(piece.rfind("，", 0, limit), piece.rfind(",", 0, limit), piece.rfind(" ", 0, limit))
            cut = cut if cut > 10 else limit
            out.append(piece[: cut + 1].strip())
            piece = piece[cut + 1:].strip()
        if piece and re.search(r"[\w一-鿿]", piece):
            out.append(piece)
    return out


# ---------------------------------------------------------------------------------------------- the voice model's owner
class Job:
    """One sentence asked of the voice model: done once, with audio, an error, or cancelled."""

    def __init__(self, text, deadline):
        self.text, self.deadline = text, deadline
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.audio = self.error = None
        self.cancelled = False

    def _end(self, audio=None, error=None, cancelled=False):
        with self.lock:
            if self.event.is_set():
                return False
            self.audio, self.error, self.cancelled = audio, error, cancelled
            self.event.set()
            return True

    def cancel(self):
        return self._end(error="cancelled", cancelled=True)

    def wait(self, timeout):
        return self.event.wait(timeout)


class Synth:
    """The one owner of the voice model, for every session of the gateway (Codex rounds 32 and 33: a lock taken over by a
    synthesis that never came back guarded the model and its successor both, and a load that hung held the lock its own
    timeout needed). The model is a process of its own (tts_worker.py), or for tests a function (`local`); one sentence at a
    time. Every sentence asked for ends by its own deadline: one waiting is failed when it passes, one being made has its
    process killed then, and the next starts another. After FAILS_TO_REST failures in a row the voice rests for REST_S: what is
    asked then is failed at once, saying so and when it is tried again; one that comes back sets it right."""

    FAILS_TO_REST = 3
    REST_S = 30.0
    CANCEL_GRACE_S = 1.5     # a cancelled sentence being made: let it end (a model loaded is worth keeping), then kill it
    RELOAD_S = 5.0           # what a fresh process needs to load the model: a waiting sentence is not made to lose it
    SLICE_S = 0.05

    def __init__(self, command=None, env=None, local=None, log=None):
        self.command, self.env, self.local = command, env, local
        self.log = log or (lambda *a, **k: None)
        self.cv = threading.Condition()
        self.q = collections.deque()
        self.fails = 0
        self.rest_until = 0.0
        self.last_error = None
        self.closed = False
        self.backend = None
        self.thread = threading.Thread(target=self._run, name="live-synth", daemon=True)
        self.thread.start()

    def submit(self, text, deadline):
        job = Job(text, deadline)
        with self.cv:
            if self.closed:
                job._end(error="the voice is closed")
                return job
            self.q.append(job)
            self.cv.notify()
        return job

    def resting(self):
        """Why the voice says no now, or None."""
        with self.cv:
            left = self.rest_until - time.monotonic()
            if left <= 0:
                return None
            return (f"the voice model failed {self.fails} times in a row ({self.last_error}); it is tried again in {left:.0f} s")

    def state(self):
        with self.cv:
            left = max(0.0, self.rest_until - time.monotonic())
            return {"ok": self.fails == 0, "failures_in_a_row": self.fails, "resting_s": round(left, 1), "error": self.last_error}

    def close(self, wait_s=5.0):
        """At the gateway's end (Codex round 34: a process hung in the model outlived the gateway). The process is killed from
        here, the owner ends at its next slice, and nothing waits past `wait_s`."""
        with self.cv:
            self.closed = True
            waiting, self.q = list(self.q), collections.deque()
            b = self.backend
            self.cv.notify()
        for job in waiting:
            job._end(error="the voice is closed")
        if b is not None:
            b.kill()
        if threading.current_thread() is not self.thread:
            self.thread.join(wait_s)

    # ---- the owner
    def _failed(self, why):
        with self.cv:
            self.fails += 1
            self.last_error = str(why)[:200]
            rest = self.fails >= self.FAILS_TO_REST
            if rest:
                self.rest_until = time.monotonic() + self.REST_S
        if rest:
            self._kill()          # what failed so often is not tried again after the rest: a fresh process is (Codex round 34)
        self.log("live_tts_failed", error=self.last_error, in_a_row=self.fails)

    def _expire(self):
        """Every waiting sentence whose deadline passed is told so now, not when its turn comes."""
        now = time.monotonic()
        with self.cv:
            late = [j for j in self.q if j.event.is_set() or now >= j.deadline]
            for j in late:
                self.q.remove(j)
        for j in late:
            j._end(error=f"not spoken in time ({SYNTH_STUCK_S:.0f} s from when the sentence came)")

    def _kill(self):
        b, self.backend = self.backend, None
        if b is not None:
            b.kill()

    def _run(self):
        while True:
            with self.cv:
                while not self.q and not self.closed:
                    self.cv.wait(timeout=1.0)
                if self.closed:
                    return
                job = self.q.popleft()
            if job.event.is_set():
                continue                                  # cancelled while it waited
            now = time.monotonic()
            if now >= job.deadline:
                job._end(error=f"not spoken in time ({SYNTH_STUCK_S:.0f} s from when the sentence came)")
                continue
            why = self.resting()
            if why:
                job._end(error=why)
                continue
            try:
                if self.backend is None or not self.backend.alive():
                    self._kill()
                    if not self.local and REAPER.held() >= REAPER.MAX:
                        raise RuntimeError(f"{REAPER.held()} voice processes were stopped and have not ended yet; no other is started until they do")
                    made = LocalBackend(self.local) if self.local else ProcessBackend(self.command, self.env)
                    with self.cv:                     # installed, or killed if the voice closed while it was made
                        gone = self.closed
                        if not gone:
                            self.backend = made
                    if gone:
                        made.kill()
                        job._end(error="the voice is closed")
                        return
                self.backend.send(job.text)
            except Exception as err:  # noqa: BLE001
                self._kill()
                if job._end(error=f"the voice model could not be started: {type(err).__name__}: {err}"):
                    self._failed(f"{type(err).__name__}: {err}")
                continue
            cancelled_at = None
            while True:
                if self.closed:
                    job._end(error="the voice is closed")
                    return
                got = self.backend.result(self.SLICE_S)
                if got is not None:
                    # One decision of the sentence's end, in this order (Codex round 34): cancelled, it neither speaks nor counts
                    # against the voice; past its deadline, it is not spoken, however it came back; else what came back.
                    # The sentence's end is decided once (Job._end), and only an end decided here counts for the voice's
                    # health: a cancel that came first wins, and leaves the voice as it was (Codex rounds 34 and 35)
                    audio, error = got
                    if not self.backend.alive():
                        self._kill()                      # it ended: the next sentence starts another
                    if time.monotonic() >= job.deadline:
                        if job._end(error=f"the synthesis did not come back in {SYNTH_STUCK_S:.0f} s; this sentence was not spoken"):
                            self._failed(error or f"a sentence came back after {SYNTH_STUCK_S:.0f} s")
                    elif error is not None:
                        if job._end(error=error):
                            self._failed(error)
                    elif job._end(audio=audio):
                        with self.cv:
                            self.fails, self.last_error, self.rest_until = 0, None, 0.0
                    break
                self._expire()
                now = time.monotonic()
                if job.cancelled:
                    cancelled_at = cancelled_at or now
                    limit = cancelled_at + self.CANCEL_GRACE_S
                    with self.cv:                         # the next sentence is not left behind it (Codex round 33)
                        soonest = min((j.deadline for j in self.q if not j.event.is_set()), default=None)
                    if soonest is not None:
                        limit = min(limit, soonest - self.RELOAD_S)
                    if now >= limit:
                        self._kill()                      # not a failure of the model: nobody waits for it
                        break
                    continue
                if now >= job.deadline:
                    self._kill()
                    if job._end(error=f"the synthesis did not come back in {SYNTH_STUCK_S:.0f} s; this sentence was not spoken"):
                        self._failed(f"a sentence was not made in {SYNTH_STUCK_S:.0f} s")
                    break


def _no_voice(text):
    raise RuntimeError("this gateway has no voice models configured (voice.models)")


class Audio:
    def __init__(self, samples, sample_rate):
        self.samples, self.sample_rate = samples, sample_rate


class ProcessBackend:
    """tts_worker.py: killed, it leaves nothing held."""

    def __init__(self, command, env=None):
        import queue
        env = dict(os.environ if env is None else env, OPENCODE_TTS_PARENT=str(os.getpid()))  # it dies with the gateway
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                     start_new_session=True)
        self.results = queue.Queue()
        threading.Thread(target=self._read, name="live-synth-read", daemon=True).start()

    def _read(self):
        import numpy as np
        out = self.proc.stdout
        try:
            while True:
                head = out.readline()
                if not head:
                    break
                h = json.loads(head)
                if not h.get("ok"):
                    self.results.put((None, h.get("error") or "the voice model failed"))
                    continue
                n = int(h["n"])
                body = out.read(4 * n)
                if len(body) != 4 * n:
                    break
                self.results.put((Audio(np.frombuffer(body, dtype="<f4"), int(h["sr"])), None))
        except Exception:  # noqa: BLE001 - a broken answer is the end of this process
            pass
        finally:
            try:
                out.close()                      # by its only reader, once nothing is read from it (Codex round 36)
            except OSError:
                pass
        self.results.put((None, "the voice model's process ended"))

    def alive(self):
        return self.proc.poll() is None

    def send(self, text):
        self.proc.stdin.write(json.dumps({"text": text}).encode() + b"\n")
        self.proc.stdin.flush()

    def result(self, timeout):
        import queue
        try:
            return self.results.get(timeout=timeout)
        except queue.Empty:
            return None

    def kill(self):
        """Killed at once; reaped apart, so that nobody waits on it (Codex round 35: the owner waited, and outcomes with it)."""
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        REAPER.retire(self.proc)


class Reaper:
    """Every voice process retired, held until it is really gone: one thread for all of them, killed again until each has ended,
    then reaped and its input closed (its output is closed by its reader, which alone reads it). A process that does not end (held in
    the kernel) stays here; while MAX of them do, no new one is started, and the voice says why (Codex round 36: each retirement had
    a thread of its own that gave up after 30 s, and closed a pipe under its reader)."""
    MAX = 4

    def __init__(self):
        self.lock = threading.Lock()
        self.procs = []
        self.thread = None

    def retire(self, proc):
        with self.lock:
            self.procs.append(proc)
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="live-synth-reaper", daemon=True)
                self.thread.start()

    def held(self):
        with self.lock:
            return len(self.procs)

    def _run(self):
        while True:
            with self.lock:
                procs = list(self.procs)
                if not procs:
                    self.thread = None
                    return
            for proc in procs:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                    continue
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
                with self.lock:
                    self.procs.remove(proc)
            time.sleep(0.2)


REAPER = Reaper()


class LocalBackend:
    """For tests: a function run on a thread. A killed one is left to end on its own, and what it brings goes nowhere."""

    def __init__(self, fn):
        import queue
        self.fn, self.results, self.dead = fn, queue.Queue(), False

    def alive(self):
        return not self.dead

    def send(self, text):
        def work():
            try:
                got = (self.fn(text), None)
            except Exception as err:  # noqa: BLE001
                got = (None, f"{type(err).__name__}: {err}")
            if not self.dead:
                self.results.put(got)
        threading.Thread(target=work, name="live-synth-local", daemon=True).start()

    def result(self, timeout):
        import queue
        try:
            return self.results.get(timeout=timeout)
        except queue.Empty:
            return None

    def kill(self):
        self.dead = True


# ---------------------------------------------------------------------------------------------- one session's voice
class Mouth:
    """The agent's voice for one session: a queue of sentences, synthesised one at a time, streamed to listeners."""

    def __init__(self, voice, sid, of=None):
        self.voice, self.sid, self.of = voice, sid, of  # `of`: the Live it speaks in (Live.token)
        self.q = collections.deque()
        self.cv = threading.Condition()
        self.gen = 0                                   # bumped by a cancel: sentences of an older generation are dropped
        self.listeners = []                            # the session's list (Voice.listen) once Voice.mouth made this
        self.playing_until = 0.0                       # wall time the queued audio ends, as sent
        self.current = None                            # {"id", "text", "started", "dur"}
        self.synthesising = None                       # the sentence taken off the queue and not yet sent or dropped
        self.said = collections.deque(maxlen=40)       # (t_start, t_end, text): for the echo guard
        self.stopped = False
        self.seq = 0
        self.failed = collections.OrderedDict()        # (generation, turn) -> the first sentence (seq) of it not spoken
        self.inflight = None                           # the Job of the sentence being made
        # A sentence's last generation check and its publication are one step a cancel cannot fall between, and a cancel's
        # message goes out in the same step as its generation: no listener gets a cancelled sentence after its cancel
        # (Codex round 15 on #101). Taken before self.cv, never the other way round.
        self.pub = threading.Lock()
        self.thread = threading.Thread(target=self._run, name=f"live-mouth-{sid[-8:]}", daemon=True)
        self.thread.start()

    def say(self, text, turn=None, final=True, failed_before=False):
        """Each sentence is spoken, or said not to be (`tts_failed`) by its deadline, counted from now (Codex round 32).
        Whether it is taken, and an answer's failure when it is not, are one step (Codex round 33: a sentence of a failed
        answer could be taken between the refusal of an earlier one and that failure being written down)."""
        parts = sentences(speakable(text))
        refused = []
        with self.cv:
            key = (self.gen, turn) if turn else None
            if failed_before and key:          # the bridge could not hand over an earlier sentence of it: from here on, none
                self._answer_failed(key, self.seq + 1)
            for p in parts:
                self.seq += 1
                item = {"id": f"s{self.seq}", "seq": self.seq, "text": p, "turn": turn, "gen": self.gen, "queued": _now(),
                        "deadline": time.monotonic() + SYNTH_STUCK_S}
                why = self._refusal(item)
                if why is None and len(self.q) >= SAY_QUEUE_MAX:
                    why = f"the voice is {SAY_QUEUE_MAX} sentences behind"
                if why is None:
                    self.q.append(item)
                    continue
                if key:
                    self._answer_failed(key, item["seq"])
                refused.append((item, why))
            self.cv.notify()
        for item, why in refused:
            self._failed(item, why)
        return {"queued": len(parts) - len(refused), "failed": len(refused), "sentences": parts}

    def _answer_failed(self, key, seq):
        """With self.cv held: the answer `key` (generation, turn) is not spoken from its sentence `seq` on; those before
        it are. Bounded: the oldest failures of this generation go first; a cancel takes every older generation's."""
        was = self.failed.get(key)
        self.failed[key] = seq if was is None else min(was, seq)
        self.failed.move_to_end(key)
        while len(self.failed) > FAILED_ANSWERS_KEPT:
            self.failed.popitem(last=False)

    def _refusal(self, item):
        """With self.cv held: why this sentence is not to be spoken, or None."""
        if item["turn"]:
            since = self.failed.get((item["gen"], item["turn"]))
            if since is not None and item["seq"] >= since:
                return "an earlier sentence of this answer was not spoken"
        return self.voice.synth.resting()

    def _failed(self, item, why):
        """Said of a sentence that is not spoken (the caller wrote down its answer's failure)."""
        self.voice.live.emit(self.sid, "voice", of=self.of, state="tts_failed", error=str(why)[:300], failed=True,
                             id=item["id"], text=item["text"][:200], turn=item["turn"], by="gateway",
                             voice=self.voice.synth.state())

    def speaking(self):
        # A sentence being synthesised is speech already on its way (Codex on #101: the queue is empty from the moment the
        # worker takes the first sentence, so a person who started talking then armed no barge-in and was talked over).
        busy = self.synthesising is not None and self.synthesising["gen"] == self.gen
        return bool(self.q) or busy or _now() < self.playing_until + 0.2

    def cancel(self, why, at=None):
        with self.pub:
            with self.cv:
                had = self.speaking()
                self.gen += 1
                self.q.clear()
                if self.inflight is not None:          # the sentence being made ends now: nothing waits behind it
                    self.inflight.cancel()
                self.failed = collections.OrderedDict((k, v) for k, v in self.failed.items() if k[0] == self.gen)
                cur = self.current
                self.playing_until = 0.0
                # The echo guard keeps only what could have been heard: a sentence scheduled to start after the cancel was
                # never played (the browser drops it), and one playing then stopped there (Codex round 28 on #101: a person
                # repeating an unplayed sentence was taken for the agent's own voice).
                cut = at or _now()
                kept = [(a, min(b, cut), t) for a, b, t in self.said if a < cut]
                self.said.clear()
                self.said.extend(kept)
                self.cv.notify()
            self._push({"type": "cancel", "why": why})
        if had:
            played = round((at or _now()) - cur["started"], 2) if cur else None
            self.voice.live.emit(self.sid, "voice", state="cancelled", why=why, id=cur and cur["id"],
                                 text=cur and cur["text"], played_s=played, by="gateway")
        return {"cancelled": had}

    def listen(self, push):
        with self.cv:
            self.listeners.append(push)

    def unlisten(self, push):
        with self.cv:
            if push in self.listeners:
                self.listeners.remove(push)

    def _push(self, msg):
        with self.cv:
            ls = list(self.listeners)
        for p in ls:
            p(msg)

    def stop(self):
        with self.cv:
            self.stopped = True
            self.q.clear()
            self.cv.notify()

    def _fail_rest(self, item, why):
        """The sentence `item` was not spoken: nor is the rest of its answer, here or still to come; each is said."""
        with self.cv:
            self.synthesising = None
            if item["gen"] != self.gen:
                return                                  # cancelled: a person's interruption is no failure of the voice
            rest = []
            if item["turn"]:
                self._answer_failed((item["gen"], item["turn"]), item["seq"])
                rest = [q for q in self.q if q["gen"] == item["gen"] and q["turn"] == item["turn"] and q["seq"] > item["seq"]]
                for q in rest:
                    self.q.remove(q)
        for lost in [item, *rest]:
            self._failed(lost, why)

    def _run(self):
        import numpy as np
        while True:
            with self.cv:
                while not self.q and not self.stopped:
                    self.cv.wait(timeout=1.0)
                if self.stopped:
                    return
                item = self.q.popleft()
                if item["gen"] != self.gen:
                    continue
                why = self._refusal(item)
                if why is None:
                    self.synthesising = item
                    job = self.inflight = self.voice.synth.submit(item["text"], item["deadline"])
            if why is not None:
                self._fail_rest(item, why)
                continue
            t = time.monotonic()
            # the owner ends every sentence by its deadline; a cancel ends it at once (Job.cancel)
            job.wait(max(0.0, item["deadline"] - time.monotonic()) + 5.0)
            with self.cv:
                if self.inflight is job:
                    self.inflight = None
            if job.cancelled or item["gen"] != self.gen:
                with self.cv:
                    if self.synthesising is item:
                        self.synthesising = None
                continue
            if job.audio is None:
                self._fail_rest(item, job.error or "the synthesis did not come back; this sentence was not spoken")
                continue
            a = job.audio
            synth_ms = round(1000 * (time.monotonic() - t))
            samples = np.clip(np.asarray(a.samples, dtype=np.float32), -1, 1)
            sr = int(a.sample_rate)
            dur = len(samples) / sr
            pcm = (samples * 32767).astype("<i2").tobytes()
            late = None
            with self.pub:
                with self.cv:
                    if self.stopped or item["gen"] != self.gen or (self.of is not None and not self.voice.live.holds(self.of)):
                        self.synthesising = None
                        continue                        # cancelled, or Live left, while synthesising or converting
                    late = self._refusal(item)          # an earlier sentence of its answer failed while this one was made
                    if late is None:
                        now = _now()
                        start = max(now, self.playing_until)
                        self.playing_until = start + dur
                        self.synthesising = None        # from here playing_until says it is speaking
                        self.current = {"id": item["id"], "text": item["text"], "started": start, "dur": dur}
                        self.said.append((start, start + dur, item["text"]))
                if late is None:
                    self._push({"type": "audio", "id": item["id"], "turn": item["turn"], "text": item["text"], "sr": sr,
                                "pcm": base64.b64encode(pcm).decode(), "dur": round(dur, 3), "at": round(start, 3)})
            if late is not None:
                self._fail_rest(item, late)
                continue
            self.voice.live.emit(self.sid, "voice", of=self.of, state="speaking", id=item["id"], turn=item["turn"],
                                 text=item["text"][:200], synth_ms=synth_ms, dur_s=round(dur, 2),
                                 queued_ms=round(1000 * (now - item["queued"])), model=Models.TTS_MODEL, by="gateway")


# ---------------------------------------------------------------------------------------------- per gateway
class Voice:
    """Ears and mouths of every Live session; the system-audio capture the person turns on."""

    def __init__(self, live, cfg):
        self.live = live
        self.cfg = cfg
        self.models = Models(cfg)
        # the voice model is owned by one Synth for every session; a process of its own (tts_worker.py)
        self.synth = Synth(self.models.tts_command(), log=lambda event, **k: live.log(event, **k)) if self.models.available() else Synth(local=_no_voice)
        self.v100 = V100Asr(cfg)
        self.ears = {}          # (sid, src_id) -> Ear
        self.mouths = {}        # sid -> Mouth
        self.listeners = {}     # sid -> [push]: one list for every mouth the session has, one after another
        self.system = {}        # sid -> (Popen, src_id, thread)
        self.system_off = {}    # sid -> how often the person turned it off: a start from before an off does not count
        # What a session has while it is on (an ear, a mouth, a capture) is made under this lock, with its state read there:
        # _on_state takes the same lock after the state has changed, so nothing is made for a session it has already left
        self.lock = threading.Lock()
        self.system_lock = threading.Lock()             # one start of the computer's sound at a time
        self.warmed = threading.Event()
        # barge-in: "text" (default) waits for the first words and stops the voice only when they are not the agent's
        # own voice heard back (real speakers without echo cancellation); "vad" stops at the first sound of speech
        self.barge_confirm = ((cfg.get("voice") or {}).get("barge_confirm") or "text")
        self.pending_barge = {}   # (sid, src_id) -> {"utt", "at"}
        live.on_state.append(self._on_state)
        live.on_source_removed.append(self._on_removed)
        if self.models.available() and (cfg.get("voice") or {}).get("warm", True):
            # loaded once at start (≈3 s each on the CPU), so the first word of the first session is not late
            threading.Thread(target=self._warm, name="live-voice-warm", daemon=True).start()

    def _warm(self):
        t = time.monotonic()
        try:
            self.models.recognizer()
            off = self.models.offline()
            if off is not None:
                import numpy as np
                st = off.create_stream()
                st.accept_waveform(SR, np.zeros(SR // 2, np.float32))
                off.decode_stream(st)
            warm = self.synth.submit("好。", time.monotonic() + WARM_TTS_S)  # loads the model in its process
            warm.wait(WARM_TTS_S + 5.0)
            if warm.error:   # the voice's own state says it, and clears when a sentence is made (Codex round 34)
                self.live.log("live_voice_warm_tts_failed", error=str(warm.error)[:300])
            self.models.vad()
            self.v100.status(max_age=0)
            self.live.log("live_voice_warm", seconds=round(time.monotonic() - t, 2))
        except Exception as err:  # noqa: BLE001
            self.models.error = f"{type(err).__name__}: {err}"[:300]
            self.live.log("live_voice_warm_failed", error=self.models.error)
        finally:
            self.warmed.set()

    def close(self):
        """At the gateway's end: the voice model's process with it."""
        for m in list(self.mouths.values()):
            m.stop()
        self.synth.close()

    def available(self):
        return self.models.available()

    # ---- hearing
    def feed(self, sid, src_id, pcm, captured_at=None, of=None, lost=0.0):
        """`of`: the run this sound came in on (Live.begun), taken before it waited for anything here."""
        of = of or self.live.begun(sid, src_id)
        src = of[2]
        if src.kind not in ("microphone", "system_audio"):
            from .live import LiveError
            raise LiveError("NOT_SOUND", "PCM goes to a microphone or system_audio source", 400)
        if src.muted:
            return {"muted": True}
        if not self.models.available():
            from .live import LiveError
            raise LiveError("NO_VOICE", "the gateway has no voice models configured (voice.models)", 503)
        with self.lock:
            if not self.live.holds(of):
                raise self.live.over(of)
            ear = self.ears.get((sid, src.id))
            if ear is not None and ear.of != of:                     # of a Live that ended a moment ago
                ear.stop()
                ear = None
            if ear is None:
                ear = self.ears[(sid, src.id)] = Ear(self, sid, src, of)
            kept = ear.feed(pcm, float(captured_at) if captured_at else None, lost)
        return {"ok": True} if kept else {"ok": False, "behind": True}

    def heard_start(self, sid, src, utt, at, of=None):
        if of is not None and not self.live.holds(of):
            return
        self.live.emit(sid, "speech", of=of, source=src.id, source_kind=src.kind, state="start", utterance=utt,
                       at=round(at, 3), by="vad")
        if src.kind in SPEAKING_SOURCES:
            m = self.mouths.get(sid)
            if m is not None and m.speaking():
                if self.barge_confirm == "vad":
                    self._barge(sid, src, utt, at, "vad", None, of)
                else:
                    self.pending_barge[(sid, src.id)] = {"utt": utt, "at": at}

    def _barge(self, sid, src, utt, at, by, text, of=None):
        told = self.live.emit(sid, "barge_in", of=of, source=src.id, utterance=utt, at=round(at, 3),
                              detected_ms=round(1000 * (_now() - at)), by=by, heard=(text or "")[:80] or None)
        m = self.mouths.get(sid)
        if m is not None and (of is None or (told and m.of and m.of[1] == of[1])):       # the voice of the same run
            m.cancel("barge_in", at)

    def draft_heard(self, sid, src, utt, text, of=None):
        """Speech began while the agent spoke: its first words decide. Its own voice heard back is not a barge-in."""
        if of is not None and not self.live.holds(of):
            return
        p = self.pending_barge.get((sid, src.id))
        if p is None or p["utt"] != utt:
            return
        m = self.mouths.get(sid)
        if m is None or not m.speaking():
            self.pending_barge.pop((sid, src.id), None)
            return
        if len(re.sub(r"[\W_]+", "", text)) < 4:          # too few words to tell yet
            return
        if self.is_echo(sid, text, _now(), draft=True):
            p["not_echo"] = 0                             # still its own voice: keep listening
            return
        # two drafts in a row that are not its own voice: a streaming draft can mishear the echo's first words
        p["not_echo"] = p.get("not_echo", 0) + 1
        if p["not_echo"] < 2:
            return
        self.pending_barge.pop((sid, src.id), None)
        self._barge(sid, src, utt, p["at"], "words", text, of)

    def final_heard(self, sid, src, utt, text, echo, of=None):
        if of is not None and not self.live.holds(of):
            return
        p = self.pending_barge.pop((sid, src.id), None)
        if p is None or p["utt"] != utt or echo or not text:
            return
        m = self.mouths.get(sid)
        if m is not None and m.speaking():                # the person said something short while the voice went on
            self._barge(sid, src, utt, p["at"], "final", text, of)

    def heard_end(self, sid, src, utt, at, of=None):
        self.live.emit(sid, "speech", of=of, source=src.id, source_kind=src.kind, state="end", utterance=utt,
                       at=round(at, 3), by="vad")

    def is_echo(self, sid, text, speech_to, draft=False):
        """A transcript that repeats what the agent's voice was saying around then is its own voice heard back."""
        m = self.mouths.get(sid)
        if m is None or not text:
            return None
        for a, b, said in list(m.said):
            if a - 1.0 <= speech_to <= b + ECHO_WINDOW_S:
                hit = echo_match(text, said, draft)
                if hit:
                    return hit
        return None

    # ---- speaking
    def mouth(self, sid, of=None):
        of = of or self.live.begun(sid, sourced=False)
        with self.lock:
            if not self.live.holds(of):
                raise self.live.over(of)
            m = self.mouths.get(sid)
            if m is not None and m.of != of:                         # of a Live that ended a moment ago
                m.stop()
                m = None
            if m is None:
                self.listeners.setdefault(sid, [])
                m = self.mouths[sid] = Mouth(self, sid, of)
                m.listeners = self.listeners[sid]
            return m

    def listen(self, sid, push):
        """Hear this session's voice, whichever mouth speaks, until unlisten: pausing does not end it."""
        with self.lock:
            self.listeners.setdefault(sid, []).append(push)

    def unlisten(self, sid, push):
        with self.lock:
            ls = self.listeners.get(sid, [])
            if push in ls:
                ls.remove(push)
            if not ls and sid not in self.mouths:
                self.listeners.pop(sid, None)

    def say(self, sid, text, turn=None, of=None, failed_before=False):
        of = of or self.live.begun(sid, sourced=False)
        if not self.models.available():
            from .live import LiveError
            raise LiveError("NO_VOICE", "the gateway has no voice models configured (voice.models)", 503)
        return self.mouth(sid, of).say(text, turn, failed_before=failed_before)

    def hush(self, sid, why):
        m = self.mouths.get(sid)
        return m.cancel(why) if m else {"cancelled": False}

    def view(self, sid):
        m = self.mouths.get(sid)
        ears = {k[1]: e.counts for k, e in list(self.ears.items()) if k[0] == sid}
        gpu = self.v100.state
        tts = self.synth.state()
        return {"available": self.models.available(), "ready": self.warmed.is_set() and not self.models.error and tts["ok"],
                "error": self.models.error or tts["error"], "speaking": bool(m and m.speaking()),
                "asr": {"final_by": "gpu" if gpu.get("ready") else "cpu", "gpu_ready": bool(gpu.get("ready")),
                        "gpu_reason": None if gpu.get("ready") else gpu.get("reason"), "gpu_model": gpu.get("model"),
                        "cpu_model": Models.OFFLINE_MODEL if self.models._off else Models.CPU_MODEL,
                        "draft_model": Models.CPU_MODEL},
                "tts_model": Models.TTS_MODEL, "tts": self.synth.state(), "ears": ears,
                "system_audio": sid in self.system,
                "duplex": "application-level (separate hearing, speaking and agent turns); not a native full-duplex model"}

    # ---- the computer's own playback (system audio), started by the person
    def system_audio(self, sid, on, of=None):
        if not on:
            with self.lock:                             # also one that is only starting now
                self.system_off[sid] = self.system_off.get(sid, 0) + 1
            return self._stop_system(sid, "person")
        of = of or self.live.begun(sid, sourced=False)
        with self.lock:
            off = self.system_off.get(sid, 0)
        with self.system_lock:
            return self._start_system(sid, of, off)

    def _start_system(self, sid, of, off):
        """Start the recorder for the request that came in on `of`: turned off, paused or stopped since, nothing is recorded,
        whatever was turned on again meanwhile."""
        def wanted():
            return self.live.holds(of) and self.system_off.get(sid, 0) == off

        def refuse():
            from .live import LiveError
            return self.live.over(of) if not self.live.holds(of) else LiveError("OFF", "the computer's sound was turned off meanwhile", 409)
        with self.lock:
            if not wanted():
                raise refuse()
            if sid in self.system:
                return {"source_id": self.system[sid][1], "on": True}
        src_id = self.live.add_source(sid, "system_audio", "电脑声音", "panel", of=of)["source_id"]
        # PipeWire: record what the default output plays (its monitor), as 16 kHz mono s16le on stdout
        cmd = self.cfg.get("voice", {}).get("system_audio_cmd") or [
            "pw-record", "-P", "{ stream.capture.sink = true }", "--rate", "16000", "--channels", "1",
            "--format", "s16", "-"]

        def pump(p):
            chunk = 3200                                # 100 ms
            heard = (of[0], of[1], of[0].sources.get(src_id))
            while heard[2] is not None:
                b = p.stdout.read(chunk)
                if not b:
                    break
                try:
                    self.feed(sid, src_id, b, _now() - len(b) / 32000, of=heard)
                except Exception:  # noqa: BLE001 - Live paused or the source went: stop capturing
                    break
            p.stdout.close()
            # only this capture: sound switched off and on again meanwhile has a new one, which stays (Codex round 25 on #101)
            self._stop_system(sid, "ended", only=p)
            p.wait()                                    # ended by itself or killed: only here somebody waits for it
        # Whether it is still wanted, the recorder's start and the note of it are one step with everything that ends it (off:
        # self.lock; pause, stop: the Live's lock): those find it noted, and end it, or it is not started. So once any of them
        # has answered, nothing records.
        with self.lock, self.live.lock:
            go = wanted()
            if go:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
                th = threading.Thread(target=pump, args=(p,), name=f"live-sysaudio-{sid[-8:]}", daemon=True)
                self.system[sid] = (p, src_id, th)
                th.start()
            else:
                why = refuse()
        if not go:
            try:
                self.live.remove_source(sid, src_id)
            except Exception:  # noqa: BLE001 - that Live is gone, its sources with it
                pass
            raise why
        self.live.emit(sid, "source", source=src_id, source_kind="system_audio", capture="pipewire default output",
                       by="person")
        return {"source_id": src_id, "on": True}

    def _stop_system(self, sid, why, only=None, settle=True):
        """Stop the session's computer-sound capture; with `only` (a recorder process), only while that is still the one.
        `settle`: wait for what of it is on its way; not when Live pauses or stops, which waits for all of it once, from when it
        was asked."""
        with self.lock:
            got = self.system.get(sid)
            if got is not None and (only is None or got[0] is only):
                self.system.pop(sid)
            else:
                got = None
        if not got:
            return {"on": False}
        p, src_id, _ = got
        try:
            p.kill()                                    # nothing to finish: it writes to us, and is not listened to any more
            p.wait(timeout=0.2)                         # gone as a rule at once; a slow end is waited for by its own thread
        except Exception:  # noqa: BLE001
            pass
        ear = self.ears.pop((sid, src_id), None)
        if ear:
            ear.stop()
        try:
            self.live.remove_source(sid, src_id, settle=settle)
        except Exception:  # noqa: BLE001
            pass
        return {"on": False, "why": why}

    # ---- Live state follows
    def _on_state(self, sid, state):
        if state in ("paused", "stopped"):
            # the voice first: it is what the person hears
            with self.lock:
                m = self.mouths.pop(sid, None)
            if m:
                m.cancel(state)
                m.stop()
            with self.lock:
                ears = [k for k in self.ears if k[0] == sid]
                for k in ears:
                    self.ears.pop(k).stop()
            self._stop_system(sid, state, settle=False)

    def _on_removed(self, sid, src_id):
        with self.lock:
            ear = self.ears.pop((sid, src_id), None)
        if ear:
            ear.stop()
