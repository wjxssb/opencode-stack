"""Lets go of what another process holds pressed when that one ends, however it ends (killed, frozen, crashed).
   guard.py <display>    lines on stdin: "+k 38" a key goes down, "-k 38" it came up, "+b 1" and "-b 1" the same of a button. When they end, what is still
                         down comes up."""
import os
import select
import signal
import sys


def main(name):
    for one in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(one, signal.SIG_IGN)          # it ends when the other one does, not before
    from Xlib import X, display
    from Xlib.ext import xtest
    d, down, rest = display.Display(name), [], b''
    os.set_blocking(0, False)
    print('ready', flush=True)
    over = False
    while not over:
        ready, _, _ = select.select([0, d.fileno()], [], [])
        if d.fileno() in ready:
            while d.pending_events():       # an error when the screen is gone: then this is of no use any more, and a new one is started
                d.next_event()
        if 0 in ready:
            got = os.read(0, 65536)
            over, rest = not got, rest + got
            *lines, rest = rest.split(b'\n')
            for line in lines:
                said, _, number = line.decode().strip().partition(' ')
                if said[:1] == '+' and number.isdigit():
                    down.append((said[1:], int(number)))
                elif said[:1] == '-' and (said[1:], int(number or 0)) in down:
                    down.remove((said[1:], int(number)))
    for kind, number in reversed(down):
        xtest.fake_input(d, X.KeyRelease if kind == 'k' else X.ButtonRelease, number)
    if down:
        d.sync()


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception:       # the screen is gone, too
        pass
