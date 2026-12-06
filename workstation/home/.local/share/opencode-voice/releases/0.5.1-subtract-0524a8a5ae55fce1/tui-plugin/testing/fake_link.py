#!/usr/bin/env python3
"""pw-link for tests: links two ports (by id) in the pw-dump-like file the fakes share, and touches nothing else.

  fake_link.py GRAPH [--fail "message"] [--instead PORT] [--extra PORT] OUT IN

--fail: prints the message and exits 1. --instead PORT: links PORT in place of OUT when IN is the recorder's first
channel (a link that is not the microphone). --extra PORT: links PORT to the recorder's first channel as well.
"""
import argparse, json, os, sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("graph")
    ap.add_argument("out", type=int)
    ap.add_argument("into", type=int)
    ap.add_argument("--fail")
    ap.add_argument("--instead", type=int)
    ap.add_argument("--extra", type=int)
    a = ap.parse_args()
    if a.fail:
        sys.stderr.write(a.fail + "\n")
        return 1
    objects = json.load(open(a.graph))
    ports = {o["id"]: o for o in objects if o["type"] == "PipeWire:Interface:Port"}
    pairs = [(a.instead if a.instead is not None and a.into == 400 else a.out, a.into)]
    if a.extra is not None and a.into == 400:
        pairs.append((a.extra, a.into))
    for out, into in pairs:
        if out not in ports or into not in ports:
            sys.stderr.write("failed to link ports: No such file or directory\n")
            return 1
        objects.append({"id": 500 + len(objects), "type": "PipeWire:Interface:Link",
                        "info": {"output-port-id": out, "input-port-id": into, "output-node-id": ports[out]["info"]["props"]["node.id"],
                                 "input-node-id": ports[into]["info"]["props"]["node.id"], "state": "active"}})
    with open(a.graph + ".new", "w") as f:
        json.dump(objects, f)
    os.replace(a.graph + ".new", a.graph)
    return 0


if __name__ == "__main__":
    sys.exit(main())
