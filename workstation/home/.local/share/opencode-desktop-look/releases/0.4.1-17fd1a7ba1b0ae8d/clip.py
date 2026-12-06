"""Puts a text on the clipboard for one paste, and back on it afterwards everything that was there before, in all its forms.
   clip.py <display>     stdin: {"text": "…", "client": a window of the program that pastes}, then {"pressed": true} when Ctrl+V is about to be pressed, and the
                         end of it when the paste is over
                         stdout, a line each: {"refused": why} (nothing was touched), {"owned": true}, {"served": true} when that program fetched the text,
                         {"lost": true} when somebody else copied something meanwhile (then nothing is put back)
Only the program that pastes gets the text, nobody else. What was there stays in this process's memory until somebody copies something else; it is told to
nobody. A program that fetches late, or a second time, still gets the text that was meant for it, not what was there before."""
import json
import os
import select
import sys
import time

from Xlib import X, Xatom, display, error
from Xlib.protocol import event

MOST, READ, EACH = 32_000_000, 6, 2         # bytes kept; seconds for reading all of it, for one form
LATE, AGAIN = 60, 3                         # seconds in which a paste that did not come yet still gets its text, and in which one that came may fetch again
SPECIAL = {'TARGETS', 'MULTIPLE', 'TIMESTAMP', 'SAVE_TARGETS', 'DELETE', 'INSERT_SELECTION', 'INSERT_PROPERTY', 'LENGTH', 'OWNER_OS', 'HOST_NAME', 'USER', 'PROCESS', 'TASK', 'CLIENT_WINDOW'}
TEXTS = ('UTF8_STRING', 'text/plain;charset=utf-8', 'text/plain', 'STRING', 'TEXT')
PIECE = 200_000


class Clip:
    def __init__(self, name):
        self.d = display.Display(name)
        self.d.set_error_handler(lambda *_: None)
        self.root = self.d.screen().root
        self.w = self.root.create_window(-10, -10, 1, 1, 0, X.CopyFromParent, X.InputOnly, event_mask=X.PropertyChangeMask)
        self.a = self.d.intern_atom
        self.selection, self.incr = self.a('CLIPBOARD'), self.a('INCR')
        self.waiting, self.sending, self.stamp = [], {}, 0

    def coming(self):
        """The next event, or None."""
        return self.waiting.pop(0) if self.waiting else self.d.next_event() if self.d.pending_events() else None

    def wait(self, wanted, seconds):
        """An event that is waited for; the others stay."""
        end, others = time.monotonic() + seconds, []
        try:
            while True:
                e = self.coming()
                while e is not None:
                    if wanted(e):
                        return e
                    others.append(e)
                    e = self.coming()
                left = end - time.monotonic()
                if left <= 0:
                    return None
                select.select([self.d.fileno()], [], [], min(left, 0.1))
        finally:
            self.waiting = others + self.waiting

    def now(self):
        self.w.change_property(self.a('OPENCODE_NOW'), Xatom.STRING, 8, b'', mode=X.PropModeAppend)
        e = self.wait(lambda e: e.type == X.PropertyNotify and e.window.id == self.w.id and e.atom == self.a('OPENCODE_NOW'), 2)
        return e.time if e else X.CurrentTime

    # ---------------------------------------------------- what is there
    def fetch(self, target, seconds):
        """(type, format, bytes) of one form, or None."""
        prop = self.a('OPENCODE_CLIP')
        self.w.delete_property(prop)
        self.w.convert_selection(self.selection, target, prop, X.CurrentTime)
        e = self.wait(lambda e: e.type == X.SelectionNotify and e.requestor.id == self.w.id and e.target == target, seconds)
        if e is None or e.property == X.NONE:
            return None
        got = self.w.get_full_property(prop, X.AnyPropertyType)
        if got is None:
            return None
        if got.property_type != self.incr:
            data = got.value.tobytes() if hasattr(got.value, 'tobytes') else got.value
            if got.format != 8:         # python-xlib gives numbers, as the server keeps them in 32 bits
                data = b''.join(int(v).to_bytes(got.format // 8, sys.byteorder) for v in got.value)
            self.w.delete_property(prop)
            return got.property_type, got.format, bytes(data)
        # What was told of this place until now is of before the first piece.
        self.waiting = [e for e in self.waiting if not (e.type == X.PropertyNotify and e.atom == prop)]
        out, end = b'', time.monotonic() + seconds
        self.w.delete_property(prop)
        while True:
            e = self.wait(lambda e: e.type == X.PropertyNotify and e.atom == prop and e.state == X.PropertyNewValue, max(0.0, end - time.monotonic()))
            part = self.w.get_full_property(prop, X.AnyPropertyType) if e else None
            if part is None:
                return None
            data = bytes(part.value) if part.format == 8 else b''
            self.w.delete_property(prop)
            if not data:
                return part.property_type, 8, out
            out += data
            if len(out) > MOST:
                return None

    def read(self):
        """{target: (type, format, bytes)} of everything there is; None when it could not be put back as it was."""
        owner = self.d.get_selection_owner(self.selection)
        if not (owner if isinstance(owner, int) else owner.id):
            return {}
        end = time.monotonic() + READ
        told = self.fetch(self.a('TARGETS'), EACH)
        if told is None:
            return None
        targets = [int.from_bytes(told[2][i:i + 4], sys.byteorder) for i in range(0, len(told[2]), 4)]
        names = {}
        for t in targets:
            try:
                names[t] = self.d.get_atom_name(t)
            except error.XError:
                continue
        names = {t: n for t, n in names.items() if n not in SPECIAL}
        rank = lambda n: (0 if n in TEXTS or n.startswith('text/') else 1 if n == 'image/png' else 3 if n.startswith('image/') else 2)
        out, size = {}, 0
        for t, n in sorted(names.items(), key=lambda kv: rank(kv[1])):
            if n.startswith('image/') and n != 'image/png' and any(names[o].startswith('image/') for o in out):
                continue            # the same picture once more
            got = self.fetch(t, min(EACH, max(0.05, end - time.monotonic()))) if time.monotonic() < end else None
            size += len(got[2]) if got else 0
            if size > MOST or (got is None and (n in TEXTS or n.startswith('text/') or n.startswith('x-special/') or n == 'image/png')):
                return None
            if got:
                out[t] = got
        return out if out or not names else None

    # ---------------------------------------------------- what is given
    def owner(self):
        found = self.d.get_selection_owner(self.selection)
        return found if isinstance(found, int) else found.id

    def own(self):
        """As of the moment before what was there was read: when somebody copied something since, the server lets it be theirs. False then."""
        self.w.set_selection_owner(self.selection, self.stamp)
        self.d.sync()
        return self.owner() == self.w.id

    def nothing(self):
        """Nobody holds the clipboard. (GNOME keeps what was last on it: it must see an empty one first.)"""
        if self.own():
            end = time.monotonic() + 0.6
            while time.monotonic() < end:
                e = self.wait(lambda e: e.type == X.SelectionRequest, 0.1)
                if e:
                    self.give(e, {})
        self.w.destroy()            # with its owner, the ownership ends
        self.d.sync()

    def texts(self, text):
        raw = text.encode()
        return {self.a(n): (self.a('UTF8_STRING') if n in ('UTF8_STRING', 'TEXT') else self.a(n) if '/' in n else Xatom.STRING, 8, raw if n != 'STRING' else text.encode('latin-1', 'replace')) for n in TEXTS}

    def give(self, e, what):
        """Answers one request; True when it was for what is there (not only for a list of its forms)."""
        prop, content = e.property if e.property != X.NONE else e.target, False
        try:
            if e.target == self.a('TARGETS'):
                e.requestor.change_property(prop, Xatom.ATOM, 32, [self.a('TARGETS'), *what])
            elif e.target in what:
                kind, size, data = what[e.target]
                if len(data) > PIECE and size == 8:
                    e.requestor.change_attributes(event_mask=X.PropertyChangeMask, onerror=error.CatchError())
                    e.requestor.change_property(prop, self.incr, 32, [len(data)])
                    self.sending[(e.requestor.id, prop)] = (e.requestor, kind, data)
                else:
                    e.requestor.change_property(prop, kind, size, data if size == 8 else [int.from_bytes(data[i:i + size // 8], sys.byteorder) for i in range(0, len(data), size // 8)])
                content = True
            else:
                prop = X.NONE
        except (error.XError, ValueError):
            prop = X.NONE
        e.requestor.send_event(event.SelectionNotify(time=e.time, requestor=e.requestor, selection=e.selection, target=e.target, property=prop), onerror=error.CatchError())
        self.d.flush()
        return content

    def more(self, e):
        """The next piece of something long."""
        key = (e.window.id, e.atom)
        if key in self.sending and e.state == X.PropertyDelete:
            window, kind, data = self.sending[key]
            window.change_property(e.atom, kind, 8, data[:PIECE], onerror=error.CatchError())
            self.sending[key] = (window, kind, data[PIECE:])
            if not data:
                del self.sending[key]
            self.d.flush()


def say(**what):
    try:
        print(json.dumps(what), flush=True)
    except (OSError, ValueError):
        pass


def main(name):
    asked = json.loads(read_line())
    c = Clip(name)
    for _ in range(3):
        c.stamp = c.now()
        before = c.read()
        if before is None:
            return say(refused='the clipboard holds something that could not be put back')
        if c.own():
            break
    else:
        return say(refused='the clipboard cannot be taken (somebody keeps copying)')
    typed = c.texts(asked['text'])
    say(owned=True)
    base, client = ~c.d.display.info.resource_id_mask, int(asked.get('client') or 0)
    pressed, served, over, until, line = False, 0.0, False, 0.0, b''
    while True:
        ready = select.select([c.d.fileno(), *([] if over else [0])], [], [], 0.5)[0] if not c.waiting else []
        if 0 in ready:
            got = os.read(0, 4096)
            line += got
            pressed = pressed or b'"pressed"' in line
            if not got:
                # What was there is there again. Who was meant to get the text still gets it: a late paste, or the same one fetching again.
                over, until = True, time.monotonic() + (AGAIN if served else LATE if pressed else 0)
                if not c.own():             # said once more, for whoever keeps what is on it
                    return None
                for fd in (0, 1):           # nobody is waited for any more
                    os.dup2(os.open(os.devnull, os.O_RDWR), fd)
        if over and not before and time.monotonic() > until:
            return c.nothing()
        e = c.coming()
        while e is not None:
            if e.type == X.SelectionClear and e.atom == c.selection:
                return say(lost=True)
            if e.type == X.PropertyNotify:
                c.more(e)
            if e.type == X.SelectionRequest and e.selection == c.selection:
                # The desktop's own field (its overview) fetches through a connection of its own: then whoever fetches after Ctrl+V is meant.
                its = not client or (e.requestor.id & base) == (client & base)
                meant = its and pressed and (not over or time.monotonic() < until)
                content = c.give(e, typed if meant else before)
                if content and meant and not served:
                    served = time.monotonic()
                    if over:
                        until = served + AGAIN
                    else:
                        say(served=True)
            e = c.coming()


def read_line():
    """The first line, byte by byte: what follows it is looked for with select()."""
    out = b''
    while not out.endswith(b'\n'):
        got = os.read(0, 1)
        if not got:
            break
        out += got
    return out


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except (error.ConnectionClosedError, error.DisplayError, OSError, ValueError, KeyboardInterrupt):
        pass
