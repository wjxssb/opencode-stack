#!/usr/bin/env python3
"""Entry point for the code-intelligence MCP stdio server (OpenCode spawns this)."""
import os
import sys

sys.path.insert(0, "/home/frank/code-intelligence/src")
sys.path.insert(0, "/home/frank/code-intelligence/vendor/cgc/src")
os.environ.setdefault(
    "PATH", "/home/frank/code-intelligence/tools/bin:" + os.environ.get("PATH", ""))

from cgci.mcp_server import main

if __name__ == "__main__":
    main()
