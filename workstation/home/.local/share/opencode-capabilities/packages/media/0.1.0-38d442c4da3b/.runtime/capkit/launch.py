#!/usr/bin/env python3
"""Exec the capability's systemd-run command with a unit name unique to this process.

OpenCode starts one MCP server process per workspace location, so the same capability version runs several times at
once; a fixed unit name made every start after the first fail ("Unit … was already loaded", 2026-11-08). The name keeps
its owned prefix (opencode-capx-cap-<id>-<version>) and gets a random suffix here, at exec time.
"""
import os
import sys

suffix = os.urandom(3).hex()
argv = [a.replace("@RAND@", suffix) for a in sys.argv[1:]]
os.execvp(argv[0], argv)
