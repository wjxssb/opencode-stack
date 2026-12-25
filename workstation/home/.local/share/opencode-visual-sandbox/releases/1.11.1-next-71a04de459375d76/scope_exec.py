#!/usr/bin/python3
"""Start a scoped program or supervise a private process group when no user manager is available."""
import json
import os
import sys


def watch_owner(owner, command):
    import select
    import signal
    import subprocess

    # The server creates a fresh session for this guard and its children. Never signal a shared process group.
    if os.getpid() != os.getsid(0) or os.getpid() != os.getpgrp():
        raise RuntimeError("private process session required")
    poller = select.poll()
    poller.register(owner, select.POLLHUP | select.POLLERR)
    if poller.poll(0):
        return 125
    child = subprocess.Popen(command, close_fds=True)
    try:
        child_fd = os.pidfd_open(child.pid)
    except (AttributeError, OSError):
        child_fd = None
    if child_fd is not None:
        poller.register(child_fd, select.POLLIN)
    try:
        while True:
            events = dict(poller.poll(-1 if child_fd is not None else 250))
            if owner in events:
                os.killpg(os.getpid(), signal.SIGKILL)
            status = child.poll()
            if status is not None:
                return status if status >= 0 else 128 - status
    finally:
        if child_fd is not None:
            os.close(child_fd)


def main():
    path, *command = sys.argv[1:]
    if path == "--watch-owner":
        fd, *command = command
        sys.exit(watch_owner(int(fd), command))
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
