"""A program that waits for its agent (waits_for_you): it stands still while no call of the agent runs, and goes on with the next.
A look is no such call: the picture is where the next input meets the program. (Six looks at a ball in flight let it fly on for 5 s,
2026-12-23: a life was lost while the model only looked.)

A step of the model takes from seconds to minutes and a game goes on meanwhile: every run of a game of falling blocks was over while the
model still looked for the edges of the board (2026-12-22), and the game's own pause hides the very board it wants to look at. So the
program's processes are stopped, and only they: its control group where the user's manager gave it one, else what its guard started. The
screen, the window manager and the recording go on, so the last picture stays for the agent and for the person who watches. The clock the
program reads stands with it (held.c): one that counts by it would catch up at once with all the time it stood.

The person never waits for it: when the sandbox is no longer the agent's, the program goes on by itself (LOOK_S)."""
import os
import signal
import struct
import threading
import time
from contextlib import contextmanager

REST_S = 0.1        # no call for this long: the model is thinking, and what the last input did is drawn. The calls of one program follow each other
                    # within 0.05 s (9 of 10; measured beside a model that has the processor). It was 0.3: a runner that no program steered any
                    # more ran on for 200 pixels, and half of the model's programs began with a game that was over (2026-12-23)
LOOK_S = 0.1        # how often a program that stands is looked after: whose the sandbox is, and whether it is still open
SAY_S = 1.0         # the person is told of it from then on: a program that works out its next move for half a second is no wait
STOPS_S = 0.1       # what is told to stop does within a millisecond or two; not waited for longer
GROUPS = "/sys/fs/cgroup"
CLOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "held.so")


def raw():
    """The clock that nobody keeps in step with the world's: it runs a little faster or slower than time.monotonic()."""
    return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)


def page(root):
    """The file through which a program's clock hears how long it stood; there if it was opened to wait."""
    return os.path.join(root, "held")


def clock(root):
    """The environment of a program whose clock stands with it."""
    with open(page(root), "wb") as f:
        f.write(bytes(16))
    return {"LD_PRELOAD": CLOCK, "SANDBOX_HELD": page(root)}


def group_file(box):
    """The switch of the program's own control group; None where it has none. Only a group with this sandbox's name on it. (An installed
    program is started by the user's manager, which says its group: box.program only waits for it. A terminal is in one group with what
    runs in it, and has to answer while that stands.)"""
    if not box.gui:
        return None
    try:
        with open(f"/proc/{box.program.pid}/cgroup") as f:
            path = getattr(box, "group", None) or f.read().strip().rpartition("::")[2]
    except OSError:
        return None
    file = f"{GROUPS}{path}/cgroup.freeze"
    return file if os.path.basename(path).startswith(f"visual-sandbox-{box.id}-") and os.access(file, os.W_OK) else None


def frozen(file):
    try:
        with open(os.path.join(os.path.dirname(file), "cgroup.events")) as f:
            return "frozen 1" in f.read()
    except OSError:                         # gone, and what was in it
        return True


def stopped(pid):
    """Every thread of it: they stop one after another."""
    try:
        threads = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return True
    for thread in threads:
        try:
            with open(f"/proc/{pid}/task/{thread}/stat") as f:
                if f.read().rpartition(")")[2].split()[0] not in "TtZX":
                    return False
        except OSError:
            pass
    return True


def started_by(guard, terminal=False):
    """What a guard (scope_exec) started, each with when it began: the members of the session it made for itself, and their children. Not the
    terminal itself where that is what it started."""
    parent, born, mine, windows = {}, {}, set(), set()
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat") as f:
                    called, _, rest = f.read().rpartition(")")
                fields = rest.split()
            except OSError:
                continue
            if terminal and called.endswith("(kitty"):
                windows.add(int(name))
            parent[int(name)], born[int(name)] = int(fields[1]), fields[19]
            if int(fields[3]) == guard:
                mine.add(int(name))
    grown = True
    while grown:
        more = {pid for pid, of in parent.items() if of in mine} - mine
        mine |= more
        grown = bool(more)
    return {pid: born[pid] for pid in mine - windows if pid != guard}


class Still:
    def __init__(self, box, mine):
        """mine(): whether the sandbox is the agent's now, and open."""
        self.box, self.mine = box, mine
        self.turn = threading.Condition()
        self.on, self.over = False, False
        self.calls, self.rest_at = 0, None
        self.turn_no = 0                    # one more with each call that lets it go on: what was read of it in a look holds until then
        self.since, self.total, self.file, self.stopped, self.said = None, 0.0, None, {}, False
        self.raw_since, self.raw_total = None, 0.0
        self.tell = lambda standing: None
        threading.Thread(target=self.watch, daemon=True).start()

    def set(self, on):
        with self.turn:
            self.on = on
            if not on:
                self.go()
            self.turn.notify_all()

    def __enter__(self):                    # a call: the program goes on
        with self.turn:
            self.turn_no += 1
            self.calls += 1
            self.go()
        return self

    def __exit__(self, *_):
        with self.turn:
            self.calls -= 1
            self.rest_at = time.monotonic() + REST_S
            self.turn.notify_all()

    @contextmanager
    def aside(self):
        """The call that let it go on waits for the person's answer to a question: so does the program."""
        self.__exit__()
        try:
            yield
        finally:
            self.__enter__()

    @contextmanager
    def asked(self):
        """Something in a look that only the program itself can answer: it goes on for that long, and then stands again without a rest."""
        with self.turn:
            due = self.rest_at
            self.calls += 1
            self.go()
        try:
            yield
        finally:
            with self.turn:
                self.calls -= 1
                self.rest_at = max(due or 0.0, time.monotonic())
                self.turn.notify_all()

    def rested(self):
        """Wait until it stands (a rest after the last call is still due to it), and say whether it does: what a look then takes in is what
        the next input meets."""
        with self.turn:
            self.turn.wait_for(lambda: self.since is not None or self.calls or not self.on or self.over, REST_S + LOOK_S)
            return self.since is not None

    def stood(self):
        """How long the program has stood still in all."""
        with self.turn:
            return self.total + (time.monotonic() - self.since if self.since is not None else 0.0)

    def end(self):
        with self.turn:
            self.over = True
            self.go()
            self.turn.notify_all()

    # ---- the rest holds self.turn
    def watch(self):
        with self.turn:
            while not self.over:
                now = time.monotonic()
                if self.since is not None:
                    if not self.mine():
                        self.turn_no += 1            # the person's now: what was read of it before does not hold
                        self.go()
                    elif not self.said and now - self.since >= SAY_S:
                        self.said = True
                        self.tell(True)
                    self.turn.wait(LOOK_S)
                elif not self.on or self.calls or self.rest_at is None:
                    self.turn.wait()
                elif now < self.rest_at:
                    self.turn.wait(self.rest_at - now)
                elif not self.mine() or self.keys_down():
                    self.turn.wait(LOOK_S)
                else:
                    try:
                        self.stand()
                        self.turn.notify_all()
                    except OSError:         # the program is ending; the next call says so
                        self.rest_at = None

    def keys_down(self):
        """A key that is down would repeat itself on the screen the whole time and reach the program at once afterwards."""
        run, gesture = getattr(self.box, "quick", None), getattr(self.box, "held_pointer", None)
        return run is not None and not run.over and bool(run.held()) or gesture is not None and gesture.final is None

    def stand(self):
        self.file = group_file(self.box)
        if self.file:
            with open(self.file, "w") as f:
                f.write("1")
        else:
            for _ in range(5):              # one that is starting another while it is stopped: that one too
                new = {pid: born for pid, born in started_by(self.box.program.pid, not self.box.gui).items() if pid not in self.stopped}
                if not new:
                    break
                for pid, born in new.items():
                    self.stop(pid, born)
            if not self.stopped:
                raise ProcessLookupError("nothing of the program is there to stop")
        by = time.monotonic() + STOPS_S     # its clock stands from when it does: what still ran would see it go back
        while not (frozen(self.file) if self.file else all(map(stopped, self.stopped))) and time.monotonic() < by:
            time.sleep(0.001)
        self.since, self.raw_since = time.monotonic(), raw()

    def stop(self, pid, born):
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            return
        try:
            with open(f"/proc/{pid}/stat") as f:
                same = f.read().rpartition(")")[2].split()[19] == born      # the number is still that process's
            if same:
                signal.pidfd_send_signal(fd, signal.SIGSTOP)
                self.stopped[pid] = fd
                return
        except OSError:
            pass
        os.close(fd)

    def go(self):
        if self.since is None:
            return
        self.total += time.monotonic() - self.since
        self.raw_total += raw() - self.raw_since
        try:
            with open(page(self.box.root), "r+b") as f:
                f.write(struct.pack("qq", int(self.total * 1e9), int(self.raw_total * 1e9)))
        except OSError:
            pass                            # it was not opened to wait: its clock went on
        if self.file:
            try:
                with open(self.file, "w") as f:
                    f.write("0")
            except OSError:
                pass                        # the program is gone, and its group with it
        for fd in self.stopped.values():
            try:
                signal.pidfd_send_signal(fd, signal.SIGCONT)
            except OSError:
                pass
            os.close(fd)
        self.since, self.file, self.stopped = None, None, {}
        if self.said:
            self.said = False
            self.tell(False)
