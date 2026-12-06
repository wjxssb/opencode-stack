#!/usr/bin/python3
"""One-use environment transfer for an existing Visual systemd scope."""
import json
import os
import sys


def main():
    path, *command = sys.argv[1:]
    try:
        with open(path) as stream:
            env = json.load(stream)
    finally:
        os.unlink(path)
    if not command or not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ValueError("Invalid private scope environment")
    os.execvpe(command[0], command, env)


if __name__ == '__main__':
    main()
