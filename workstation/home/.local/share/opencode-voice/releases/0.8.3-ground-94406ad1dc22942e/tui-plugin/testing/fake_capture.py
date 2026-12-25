#!/usr/bin/env python3
"""A recorder for tests: plays a WAV file (16 kHz, one channel, 16 bits) to standard output the way pw-record gives a
microphone, and never touches a sound device.

  fake_capture.py FILE.wav [--speed 1.0] [--delay-ms 0] [--chunk-ms 20] [--loop] [--header none|wav|au]
                           [--fail "message"] [--exit-after-ms N] [--silent] [--pid-file FILE]
                           [--target NAME --target-file FILE] [--zeros-for NAME]
                           [--three REFERENCE.wav --graph FILE [--before-ms N] [--split-bytes N] [--chunk-bytes N]]

--speed 0 writes everything at once and ends; otherwise silence follows the file until the recorder is killed; --fail prints the message to standard error and exits 1 without a sample;
--silent sleeps without writing (a microphone that gives nothing); --exit-after-ms ends by itself (a device unplugged);
--pid-file leaves this process's id there, for a test to check that it was killed; --target-file leaves the name given
with --target (which node the plugin asked to record), one line per start; --zeros-for NAME gives nothing but zero
samples when that is the target (a canceller that is not running).

--three: the subtracting canceller's recorder (0.5.1): three channels interleaved, FILE.wav as the microphone and
REFERENCE.wav on the other two; with --graph it is a node named by --target in that pw-dump-like file, with three
input ports (ids 400 to 402), for as long as it runs (testing/fake_link.py links them), and like pw-record's node it
gives its samples from its first link on; --before-ms N: N ms of a loud constant before that (sound that came through
none of the plugin's links). --split-bytes N: the first N bytes of the three-channel stream itself come before the
first link and the rest after it (a pipe cuts where it likes: N = 8 is one sample and a third of the next).
--chunk-bytes N: the stream is written N bytes at a time instead of whole 20 ms pieces.
"""
import argparse, json, os, signal, struct, sys, time, wave


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("wav")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--delay-ms", type=int, default=0)
    ap.add_argument("--chunk-ms", type=int, default=20)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--header", default="none")
    ap.add_argument("--fail")
    ap.add_argument("--exit-after-ms", type=int)
    ap.add_argument("--silent", action="store_true")
    ap.add_argument("--pid-file")
    ap.add_argument("--target")
    ap.add_argument("--target-file")
    ap.add_argument("--zeros-for")
    ap.add_argument("--three")
    ap.add_argument("--graph")
    ap.add_argument("--before-ms", type=int, default=0)
    ap.add_argument("--split-bytes", type=int, default=0)
    ap.add_argument("--chunk-bytes", type=int, default=0)
    a = ap.parse_args()
    if a.target_file:
        with open(a.target_file, "a") as f:
            f.write(str(a.target) + "\n")
    if a.pid_file:
        with open(a.pid_file, "w") as f:
            f.write(str(os.getpid()))
    if a.fail:
        sys.stderr.write(a.fail + "\n")
        return 1
    with wave.open(a.wav, "rb") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2), "16 kHz, one channel, 16 bits"
        pcm = w.readframes(w.getnframes())
    if a.zeros_for is not None and a.zeros_for == a.target:
        pcm = bytes(len(pcm))
    if a.three and a.target and not a.target.startswith("opencode-voice-rec-"):
        a.three = None                       # asked for a plain source: the microphone alone, one channel
    if a.three:
        with wave.open(a.three, "rb") as w:
            assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
            ref = w.readframes(w.getnframes())
        ref = ref[:len(pcm)] + bytes(max(0, len(pcm) - len(ref)))
        pcm = b"".join(pcm[i:i + 2] + ref[i:i + 2] + ref[i:i + 2] for i in range(0, len(pcm), 2))
        if a.graph:
            def edit(change):
                objects = json.load(open(a.graph))
                objects = change(objects)
                with open(a.graph + ".new", "w") as f:
                    json.dump(objects, f)
                os.replace(a.graph + ".new", a.graph)
            port = lambda ident, name: {"id": ident, "type": "PipeWire:Interface:Port", "info": {"direction": "input", "props": {"node.id": 40, "port.name": name}}}
            edit(lambda objects: objects + [{"id": 40, "type": "PipeWire:Interface:Node", "info": {"state": "running", "props": {"node.name": a.target, "media.class": "Stream/Input/Audio"}}},
                                           port(400, "input_AUX0"), port(401, "input_AUX1"), port(402, "input_AUX2")])

            def leave(*_):
                edit(lambda objects: [o for o in objects if o["id"] not in (40, 400, 401, 402) and o.get("info", {}).get("input-node-id") != 40])
                sys.exit(0)
            signal.signal(signal.SIGTERM, leave)
    out = sys.stdout.buffer
    time.sleep(a.delay_ms / 1000)
    if a.silent:
        time.sleep(3600)
        return 0
    if a.header == "wav":
        out.write(b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
                  + b"LIST" + struct.pack("<I", 4) + b"INFO" + b"data" + struct.pack("<I", 0xFFFFFFFF))
    elif a.header == "au":
        out.write(b".snd" + struct.pack(">IIIII", 28, 0xFFFFFFFF, 3, 16000, 1) + b"\0\0\0\0")
        pcm = b"".join(pcm[i + 1:i + 2] + pcm[i:i + 1] for i in range(0, len(pcm), 2))
    step = a.chunk_ms * 32 * (3 if a.three else 1)
    if a.three and a.graph:
        if a.before_ms:
            out.write(struct.pack("<h", 12345) * (a.before_ms * 16 * 3))
            out.flush()
        if a.split_bytes:
            out.write(pcm[:a.split_bytes])
            out.flush()
            time.sleep(0.05)                          # (so that it is a read of its own)
        while True:                                   # nothing until the first link, as a node that is not linked
            try:
                if any(o.get("info", {}).get("input-node-id") == 40 for o in json.load(open(a.graph))):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.005)
    started = time.monotonic()
    sent = 0
    first = a.split_bytes if a.three and a.graph else 0
    try:
        while True:
            for at in range(first, len(pcm), step):
                piece = pcm[at:at + step]
                if a.chunk_bytes:
                    for cut in range(0, len(piece), a.chunk_bytes):
                        out.write(piece[cut:cut + a.chunk_bytes])
                        out.flush()
                else:
                    out.write(piece)
                    out.flush()
                sent += a.chunk_ms
                if a.exit_after_ms is not None and sent >= a.exit_after_ms:
                    return 0
                if a.speed > 0:
                    ahead = started + sent / 1000 / a.speed - time.monotonic()
                    if ahead > 0:
                        time.sleep(ahead)
            first = 0
            if not a.loop:
                break
        while a.speed > 0:           # a microphone does not end: it goes quiet until it is closed
            out.write(bytes(step))
            out.flush()
            sent += a.chunk_ms
            if a.exit_after_ms is not None and sent >= a.exit_after_ms:
                return 0
            ahead = started + sent / 1000 / a.speed - time.monotonic()
            if ahead > 0:
                time.sleep(ahead)
    except BrokenPipeError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
