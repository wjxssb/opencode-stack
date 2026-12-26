#!/usr/bin/env python3
"""Start a version: the one gate every start passes, whoever asks for it (the host, a reconnect, a test, a rollback).

OpenCode starts one MCP server process per workspace location, so the same capability version runs several times at
once; a fixed unit name made every start after the first fail ("Unit … was already loaded", 2026-11-08). The name keeps
its owned prefix (opencode-capx-cap-<id>-<version>) and gets a random suffix here, at exec time.

With `--as-tested <record>`, what the version uses outside itself is compared with what it was tested with (closure.py);
with `--package <folder> <digest>`, the version's package is compared with what was published (store.tree_digest: every
file, link and folder of it). When something moved nothing is started, and the last line of stderr says what.
"""
import os
import sys

rest = sys.argv[1:]
while rest[:1] in (["--as-tested"], ["--package"]):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if rest[0] == "--as-tested":
        from capkit import closure
        gone, _ = closure.check(closure.read(rest[1]))
        if gone:
            sys.exit(f"PROGRAM_CHANGED: not started, this is no longer what was tested: {', '.join(gone[:5])}. capability_build_test makes a version with it as it is now.")
        rest = rest[2:]
    else:
        from capkit.store import tree_digest
        try:
            same = tree_digest(rest[1]) == rest[2]
        except OSError:
            same = False
        if not same:
            sys.exit(f"PACKAGE_CHANGED: not started, {rest[1]} is not the package that was published and approved (a file in it changed, came or went). "
                     "capability_build_test makes a new version.")
        rest = rest[3:]
suffix = os.urandom(3).hex()
argv = [a.replace("@RAND@", suffix) for a in rest]
# by its absolute path, never found on a search path (2026-12-15, review 41b, finding 2): what it starts runs outside every sandbox
if not argv or not os.path.isabs(argv[0]):
    sys.exit(f"NOT_STARTED: the launcher starts a program only by its absolute path, not {argv[:1]}")
os.execv(argv[0], argv)
