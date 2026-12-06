#!/usr/bin/env python3
"""A lab for another program's tests: a throwaway agent screen with its feed, a Chrome with accessibility, pages, and two
windows of "agents"; the command gets the feed's socket in OPENCODE_AGENT_FEED_SOCKET and the rest in CARDS_LAB (JSON).

  ./sealed.sh <folder for the results> python3 -B testkit_lab.py <command> [arguments...]

OpenCode's client (packages/tui/src/workbench/cards) is tested against the feed this way:
  ./sealed.sh <folder> python3 -B testkit_lab.py sh -c 'cd <core>/packages/tui && <bun> test test/workbench/cards/real.test.ts'
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from testkit import Lab  # noqa: E402


def main():
    lab = Lab(accessible=True)
    try:
        lab.window("agents one", "cc2222", "900x700")
        lab.window("agents two", "2222cc", "900x700")
        lab.window("agents closing", "22cccc", "640x480")      # closed by the client's test: an agent's card ends with it
        told = {"socket": str(lab.socket), "base": lab.base, "tmp": str(lab.tmp),
                "window": [sys.executable, "-B", str(HERE / "testkit_window.py"), "mine", "228822", str(lab.tmp / "mine.log")]}
        env = {**os.environ, "OPENCODE_AGENT_FEED_SOCKET": str(lab.socket), "CARDS_LAB": json.dumps(told)}
        code = subprocess.run(sys.argv[1:], env=env).returncode
        if code:
            print(lab.errors(), lab.scene(), file=sys.stderr)
        return code
    finally:
        lab.close()


if __name__ == "__main__":
    sys.exit(main())
