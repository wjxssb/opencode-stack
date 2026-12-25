#!/usr/bin/env python3
"""THE VIEW A SANDBOX KEEPS (2026-12-15, review 43b finding 1 = review 42b finding 2). Below every folder a sandbox sees as it is, a separate
project (a folder with its own repository: boundary.PROJECT_MARKS) is an empty read-only folder, unless the version names a place in it by its
own name, which the person was asked about.

Until 0.2.13 that list was made once, when the command was written, and the sandbox kept a live bind of the project: a repository cloned or
moved into project/vendor/other after that was there to read. 0.2.14 watched the folders (inotify) and stopped the sandbox when one came: the
sandbox could open it before the watcher acted. A bind of a folder shows every child it gains, at once, whatever is watched.

So no folder that may gain a child behind the kernel's back is bound into a sandbox as it is: in the unit, in front of everything that ends in
the sandbox (the edge, bwrap), fence.py serves those folders through a view (viewfs.View), and bwrap binds the served folders. What the sandbox
finds below them is decided at every lookup, before it sees anything: a repository that comes, a moment before or while it looks, is an empty
read-only folder at once, and nothing is written into it, moved out of it or removed. Nothing is watched and nothing is stopped: a running
server goes on serving, its host's connection untouched. The system and the kernel's own folders, which cannot gain a project, are bound as
they are. Every place the command binds that is not the system's is held from the moment fence.py reads the command, found from / with no link
followed on the way, and given to bwrap by its descriptor alone (review 44b, finding 1): a folder approved by its name that has become a link
since is refused, never followed.

Usage (capctl.launch_argv): fence.py --view <json> [--mcp] -- <program …>, where <program> contains bwrap (/usr/bin/bwrap) and its options.
<json>: {"kernel": the kernel's root (its folders are bound as they are), "views": where views are mounted, "named": places it names by their
own names, "fixed": other folders bound as they are (the kernel's own code)}. --mcp is accepted and changes nothing: no line is held back.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from capkit import viewfs  # noqa: E402
from capkit.boundary import BWRAP  # noqa: E402

UNSERVED = "BOUNDARY_UNSERVED"


def run(spec: dict, program: list[str]) -> int:
    at = program.index(BWRAP) + 1
    try:
        view, argv = viewfs.viewed(program, at, base=spec["views"], kernel_root=spec["kernel"], named=spec.get("named") or [], fixed=spec.get("fixed") or [])
    except (viewfs.Refused, OSError) as e:
        sys.stderr.write(f"fence: {UNSERVED}: not started, what it would see cannot be served: {e}\n")
        return 2
    try:
        # stdin and stdout are the unit's: the host speaks with the sandbox directly. What bwrap binds is held (viewfs.pin) and handed down by
        # its descriptor, through the edge where there is one (review 44b, findings 1 and 8)
        child = subprocess.Popen(argv, pass_fds=view.pass_fds())
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, lambda n, _f: child.send_signal(n))
        while True:
            try:
                return child.wait()
            except InterruptedError:
                continue
    finally:
        view.close()


def main(argv: list[str]) -> int:
    if "--" not in argv:
        sys.stderr.write("fence.py: not started: no program\n")
        return 2
    options, program = argv[:argv.index("--")], argv[argv.index("--") + 1:]
    rest = [x for x in options if x != "--mcp"]
    if len(rest) != 2 or rest[0] != "--view":
        sys.stderr.write(f"fence.py: not started: it does not know {' '.join(options)!r}\n")
        return 2
    try:
        spec = json.loads(rest[1])
        ok = isinstance(spec, dict) and isinstance(spec.get("views"), str) and isinstance(spec.get("kernel"), str) and BWRAP in program
    except ValueError:
        ok = False
    if not ok:
        sys.stderr.write("fence.py: not started: its view does not say where folders are served, or there is no sandbox\n")
        return 2
    if not os.path.isabs(program[0]):  # outside the sandbox: never found on a search path (review 41b, finding 2)
        sys.stderr.write(f"fence.py: not started: it starts a program only by its absolute path, not {program[:1]!r}\n")
        return 2
    return run(spec, program)


if __name__ == "__main__":
    code = main(sys.argv[1:])
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code & 0xFF if code >= 0 else 128 + (-code))
