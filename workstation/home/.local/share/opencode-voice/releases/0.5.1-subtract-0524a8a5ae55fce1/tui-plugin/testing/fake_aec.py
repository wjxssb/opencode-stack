#!/usr/bin/env python3
"""An echo canceller for tests: stands where `pipewire -c CONF` stands (aec.ts), touches no sound device and no
PipeWire. It reads the configuration it is given, and "appears in the graph" by writing a pw-dump-like JSON file that
the test gives the plugin as its graph (aec.dump = ["cat", FILE]).

  fake_aec.py [--graph FILE] [--seen FILE] [--pid-file FILE] [--delay-ms 0] [--no-source] [--no-reference]
              [--capture-on NAME [--capture-class CLASS]] [--exit-after-ms N] [--fail "message"] [--ignore-term]
              [--running] CONF

--seen leaves what it read from CONF (the microphone's name, the noise switch) and its process id; --no-source,
--no-reference and --capture-on make a graph the plugin must not record from; --exit-after-ms ends by itself (the
canceller crashed); --running shows its nodes in the running state (sound flows); --fail prints the message and exits 1 at once; --ignore-term does not end on SIGTERM (it must
then be killed). The graph file is emptied when it ends.
"""
import argparse, json, os, re, signal, sys, time


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("conf")
    ap.add_argument("--graph")
    ap.add_argument("--seen")
    ap.add_argument("--pid-file")
    ap.add_argument("--delay-ms", type=int, default=0)
    ap.add_argument("--no-source", action="store_true")
    ap.add_argument("--no-reference", action="store_true")
    ap.add_argument("--capture-on")
    ap.add_argument("--capture-class", default="Audio/Source")
    ap.add_argument("--exit-after-ms", type=int)
    ap.add_argument("--fail")
    ap.add_argument("--ignore-term", action="store_true")
    ap.add_argument("--running", action="store_true")
    a = ap.parse_args()
    if a.pid_file:
        with open(a.pid_file, "w") as f:
            f.write(str(os.getpid()))
    if a.fail:
        sys.stderr.write(a.fail + "\n")
        return 1
    text = open(a.conf, encoding="utf-8").read()
    microphone = re.search(r'target\.object\s*=\s*"([^"]*)"', text)
    noise = re.search(r"webrtc\.noise_suppression\s*=\s*(\w+)", text)
    if a.seen:
        with open(a.seen, "w") as f:
            json.dump({"pid": os.getpid(), "microphone": microphone.group(1) if microphone else None,
                       "noise": noise.group(1) if noise else None, "conf": a.conf, "mode": oct(os.stat(a.conf).st_mode & 0o777),
                       "monitor_mode": "monitor.mode = true" in text, "stdin_is_null": os.fstat(0).st_rdev == os.stat("/dev/null").st_rdev}, f)

    def node(ident, name, cls):
        return {"id": ident, "type": "PipeWire:Interface:Node", "info": {"state": "running" if a.running else "suspended", "props": {"node.name": name, "media.class": cls}}}

    def link(ident, out, into):
        return {"id": ident, "type": "PipeWire:Interface:Link", "info": {"output-node-id": out, "input-node-id": into, "state": "paused"}}

    def write(objects):
        if a.graph:
            with open(a.graph + ".new", "w") as f:
                json.dump(objects, f)
            os.replace(a.graph + ".new", a.graph)

    def leave(*_):
        write([])
        sys.exit(0)

    signal.signal(signal.SIGTERM, signal.SIG_IGN if a.ignore_term else leave)
    signal.signal(signal.SIGINT, leave)
    time.sleep(a.delay_ms / 1000)
    objects = [node(30, microphone.group(1) if microphone else "mic", "Audio/Source"), node(31, "speakers", "Audio/Sink"),
               node(40, "opencode-voice-aec-capture", "Stream/Input/Audio"), node(42, "opencode-voice-aec-ref", "Stream/Input/Audio")]
    if not a.no_source:
        objects.append(node(41, "opencode-voice-aec", "Audio/Source"))
    if a.capture_on:
        objects += [node(33, a.capture_on, a.capture_class), link(50, 33, 40)]
    else:
        objects.append(link(50, 30, 40))
    if not a.no_reference:
        objects.append(link(51, 31, 42))
    write(objects)
    if a.exit_after_ms is not None:
        time.sleep(a.exit_after_ms / 1000)
        sys.stderr.write("fake canceller: gone\n")
        write([])
        return 3
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())
