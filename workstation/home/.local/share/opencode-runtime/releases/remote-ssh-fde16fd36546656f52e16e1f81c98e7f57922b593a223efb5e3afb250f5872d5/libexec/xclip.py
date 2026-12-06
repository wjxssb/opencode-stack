#!/usr/bin/env python3
import os
import sys
import pty
import select
import termios
import tty
import fcntl
import struct
import signal
import base64
import subprocess
import re
import threading

default_bin = "opencode2-bin"
REAL_BIN = os.environ.get("REAL_BIN", os.path.join(os.path.dirname(os.path.realpath(__file__)), default_bin))
OSC52_REGEX = re.compile(rb'\x1b\]52;[a-zA-Z0-9]*;([a-zA-Z0-9+/=]+)(?:\x07|\x1b\\)')

def sync_to_xclip(decoded_bytes):
    disp = os.environ.get("DISPLAY")
    if not disp:
        return
    for sel in ("clipboard", "primary"):
        try:
            subprocess.run(
                ["xclip", "-selection", sel],
                input=decoded_bytes,
                timeout=1,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
        except Exception:
            pass

def main():
    if not sys.stdin.isatty():
        os.execv(REAL_BIN, [REAL_BIN] + sys.argv[1:])

    # Get current terminal window size
    try:
        ws = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
    except Exception:
        ws = None

    master_fd, slave_fd = pty.openpty()
    if ws:
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, ws)
        except Exception:
            pass

    pid = os.fork()
    if pid == 0:
        # Child
        os.close(master_fd)
        os.setsid()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        except Exception:
            pass
        os.dup2(slave_fd, 0)
        os.dup2(slave_fd, 1)
        os.dup2(slave_fd, 2)
        if slave_fd > 2:
            os.close(slave_fd)
        os.execv(REAL_BIN, [REAL_BIN] + sys.argv[1:])
        os._exit(1)

    # Parent
    os.close(slave_fd)

    def handle_sigwinch(signum, frame):
        try:
            new_ws = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, new_ws)
        except Exception:
            pass

    signal.signal(signal.SIGWINCH, handle_sigwinch)

    old_term_settings = termios.tcgetattr(sys.stdin.fileno())
    tty.setraw(sys.stdin.fileno())

    buf = bytearray()

    try:
        while True:
            rlist, _, _ = select.select([sys.stdin.fileno(), master_fd], [], [])
            
            if sys.stdin.fileno() in rlist:
                try:
                    data = os.read(sys.stdin.fileno(), 4096)
                    if not data:
                        break
                    os.write(master_fd, data)
                except OSError:
                    break

            if master_fd in rlist:
                try:
                    data = os.read(master_fd, 4096)
                    if not data:
                        break
                except OSError:
                    break

                # Pass through to user terminal
                os.write(sys.stdout.fileno(), data)

                # Check for OSC 52
                buf.extend(data)
                # Keep buffer reasonable
                if len(buf) > 65536:
                    buf = buf[-32768:]

                match = OSC52_REGEX.search(buf)
                if match:
                    b64_data = match.group(1)
                    try:
                        decoded = base64.b64decode(b64_data)
                        threading.Thread(target=sync_to_xclip, args=(decoded,), daemon=True).start()
                    except Exception:
                        pass
                    # Clear processed sequence
                    buf = buf[match.end():]
    finally:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSAFLUSH, old_term_settings)
        try:
            _, status = os.waitpid(pid, 0)
            sys.exit(os.waitstatus_to_exitcode(status))
        except Exception:
            sys.exit(0)

if __name__ == "__main__":
    main()
