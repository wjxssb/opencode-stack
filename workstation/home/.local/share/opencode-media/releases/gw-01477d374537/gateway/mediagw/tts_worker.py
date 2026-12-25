"""The agent's voice model, in a process of its own (voice.Synth owns it).

A synthesis or a model load that never comes back cannot be taken back from a thread: the lock it holds and the model it uses
stay with it (Codex rounds 32 and 33). Here the gateway kills the process instead and starts another, and nothing is left behind.

    python3 tts_worker.py <models root> <threads> [<site dir>]

stdin, one JSON line per sentence: {"text": "..."}. stdout, per sentence: one JSON line {"ok": true, "sr": R, "n": N} followed by
N little-endian float32 samples, or {"ok": false, "error": "..."}. The model is loaded at the first sentence, inside its deadline.
Ends at the end of stdin (the gateway went away).
"""
import json
import os
import sys


def model(root, threads, site):
    if site and site not in sys.path:
        sys.path.insert(0, site)
    import sherpa_onnx as so

    m = os.path.join(root, "dl-tts", "vits-melo-tts-zh_en")
    fsts = ",".join(p for p in (f"{m}/date.fst", f"{m}/number.fst", f"{m}/phone.fst") if os.path.exists(p))
    cfg = so.OfflineTtsConfig(
        model=so.OfflineTtsModelConfig(
            vits=so.OfflineTtsVitsModelConfig(model=f"{m}/model.onnx", lexicon=f"{m}/lexicon.txt", tokens=f"{m}/tokens.txt", dict_dir=f"{m}/dict"),
            num_threads=threads),
        rule_fsts=fsts, max_num_sentences=1)
    return so.OfflineTts(cfg)


def die_with_the_gateway():
    """Killed by the kernel when the gateway ends, however it ends, also while the model hangs (Codex round 34)."""
    parent = os.environ.get("OPENCODE_TTS_PARENT")
    if not parent:
        return
    try:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(1, 9)      # PR_SET_PDEATHSIG, SIGKILL: tied to the thread that made it
    except (OSError, AttributeError):
        pass
    if str(os.getppid()) != parent:                         # it went before the line above
        os._exit(0)

    # And whatever the signal covers or not (a system without it, the thread that made it gone first): a watch that ends this
    # process once the gateway is no longer its parent. A thread of its own runs while the model's native code holds the other.
    def watch():
        import time
        while True:
            time.sleep(0.5)
            if str(os.getppid()) != parent:
                os._exit(0)
    import threading
    threading.Thread(target=watch, name="parent-watch", daemon=True).start()


def main():
    die_with_the_gateway()
    root, threads = sys.argv[1], int(sys.argv[2])
    site = sys.argv[3] if len(sys.argv) > 3 else ""
    out = sys.stdout.buffer
    tts = None
    import numpy as np

    for line in sys.stdin.buffer:
        try:
            text = json.loads(line)["text"]
            if tts is None:
                tts = model(root, threads, site)
            a = tts.generate(text, sid=0, speed=1.0)
            samples = np.asarray(a.samples, dtype="<f4")
            out.write(json.dumps({"ok": True, "sr": int(a.sample_rate), "n": int(samples.size)}).encode() + b"\n")
            out.write(samples.tobytes())
        except Exception as err:  # noqa: BLE001 - said to the gateway, which says it of the sentence
            out.write(json.dumps({"ok": False, "error": f"{type(err).__name__}: {err}"[:300]}).encode() + b"\n")
        out.flush()


if __name__ == "__main__":
    main()
