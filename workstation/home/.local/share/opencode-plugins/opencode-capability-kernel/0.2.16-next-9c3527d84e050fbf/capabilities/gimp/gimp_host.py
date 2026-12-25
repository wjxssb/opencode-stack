"""Host side of the GIMP worker: launch GIMP (headless unit, or inside a GUI session), talk to the worker socket,
detect a dead worker. One worker process serves every document of one capability session."""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
from capkit import units  # noqa: E402
from capkit.gui import GuiSession  # noqa: E402

GIMP_APPRUN = os.environ.get("OPENCODE_GIMP_APPRUN", os.path.expanduser("~/.local/opt/gimp/3.2.8/root/AppRun"))
# Every name must be one that GIMP reads here: at the first other one it says so in its log and leaves out everything after it (up to 0.1.18
# `single-window-mode` stood in the middle, and its question about updates lay over the picture that was being painted, 2026-12-23).
SETTINGS = {"config-version": '"3.2.8"', "last-release-timestamp": "1893456000", "show-welcome-dialog": "no",
            "check-updates": "no", "initial-zoom-to-fit": "yes"}


def settings(before: str) -> str:
    """GIMP's gimprc with these in it, and whatever else the person set there."""
    others = [line for line in before.splitlines() if not re.match(r"\((%s|single-window-mode|show-tips) .*\)\s*$" % "|".join(SETTINGS), line)]
    return "\n".join([*(f"({name} {value})" for name, value in SETTINGS.items()), *others]) + "\n"


class WorkerDown(Exception):
    pass


class WorkerError(Exception):
    def __init__(self, code, message, trace=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.trace = code, message, trace


# the code that runs inside GIMP: a GIMP process outlives capability version swaps, so a worker started by an older
# version keeps running the older code until it is restarted (2026-11-08: the alpha fix "did not work" for the model
# because its GIMP still ran the previous worker)
WORKER_SHA256 = __import__("hashlib").sha256((HERE / "worker_gimp.py").read_bytes()).hexdigest()


class GimpWorker:
    def __init__(self, state_dir: Path, ident: str, roots: list[str], *, read_roots: list[str] = (), gui: bool = False, geometry=None):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ident = ident
        self.roots = [str(Path(r).resolve()) for r in roots]
        self.read_roots = [str(Path(r).resolve()) for r in read_roots]  # inputs only: the other tools' output folders
        self.gui = gui
        self.geometry = geometry or (1920, 1080, 1.0)
        # AF_UNIX paths are limited to 107 bytes: keep the socket in the runtime dir under a short hashed name
        rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "opencode-capx"
        rt.mkdir(mode=0o700, parents=True, exist_ok=True)
        import hashlib
        self.sock = str(rt / f"gimp-{hashlib.sha256(str(self.dir.resolve()).encode()).hexdigest()[:16]}.sock")
        self.unit = units.unit_name("gimp", ident)
        self.session = GuiSession(self.dir / "gui", "gimp", ident) if gui else None
        self.gimpdir = self.dir / "gimp-config"
        self._seq = 0

    def _env(self) -> dict:
        self.gimpdir.mkdir(parents=True, exist_ok=True)
        rc = self.gimpdir / "gimprc"
        rc.write_text(settings(rc.read_text() if rc.exists() else ""))
        return {"GIMP3_DIRECTORY": str(self.gimpdir), "OPENCODE_GIMP_SOCKET": self.sock, "OPENCODE_GIMP_WORKER_SHA256": WORKER_SHA256,
                "OPENCODE_GIMP_ROOTS": json.dumps(self.roots), "OPENCODE_GIMP_READ_ROOTS": json.dumps(self.read_roots), "OPENCODE_GIMP_GUI": "1" if self.gui else "0",
                "PYTHONDONTWRITEBYTECODE": "1", "LANG": os.environ.get("LANG", "zh_CN.UTF-8"),
                # the session whose tool call started it: its window is a card of that session's side panel (agent-screens started_by)
                **({"OPENCODE_SESSION_ID": self.caller_session} if getattr(self, "caller_session", None) else {})}

    def _argv(self, interactive: bool) -> list[str]:
        exec_cmd = f"exec(open({str(HERE / 'worker_gimp.py')!r}).read())"
        argv = [GIMP_APPRUN, "-n", "--no-splash", "--batch-interpreter=python-fu-eval", "-b", exec_cmd]
        return argv if interactive else [GIMP_APPRUN, "-i", *argv[1:]]

    def alive(self) -> bool:
        if self.gui:
            return self.session.alive() and Path(self.sock).exists()
        return units.state(self.unit)["active"] == "active" and Path(self.sock).exists()

    def start(self, timeout: float = 90.0) -> dict:
        for log in (self.dir / "gimp.log", self.dir / "gui" / "app.log"):
            if log.exists():
                log.replace(log.with_suffix(".prev.log"))
        for p in (self.sock, self.sock + ".ready"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        if self.gui:
            w, h, s = self.geometry
            self.session.start(self._argv(True), title="GIMP" if self.ident == "default" else f"GIMP · {self.ident}", width=w, height=h, scale=s,
                               env=self._env())
        else:
            units.start(self.unit, self._argv(False), env=self._env(), log=self.dir / "gimp.log",
                        memory_max="6G", cpu_quota="400%", runtime_max=12 * 3600)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if Path(self.sock + ".ready").exists():
                try:
                    return self.call("ping", {}, timeout=10)
                except (WorkerDown, OSError):
                    pass
            if self.gui and not self.session.alive() or not self.gui and units.state(self.unit)["active"] not in ("active", "activating"):
                break
            log = self.dir / ("gui/app.log" if self.gui else "gimp.log")
            if log.exists() and b"Stopping at failing batch command" in log.read_bytes()[-20000:]:
                break  # the worker script failed inside GIMP: no point waiting for the socket
            time.sleep(0.2)
        log = (self.dir / ("gui/app.log" if self.gui else "gimp.log"))
        tail = log.read_text(errors="replace")[-1500:] if log.exists() else ""
        self.stop()
        raise WorkerDown(f"GIMP worker did not become ready: {tail}")

    def stop(self) -> None:
        if self.gui:
            self.session.stop()
        else:
            units.stop(self.unit)

    def fit(self, size: str) -> None:
        """The new picture as large as it is seen whole. GIMP itself fits it to the size its window has at that moment, and a window that has just
        come up is not as large as the screen yet. The window's title says when it shows the picture ("… 1095x1600 – GIMP")."""
        width, deadline = self.session.info.get("width", 0), time.monotonic() + 3
        while time.monotonic() < deadline and not any(0.9 * width < w["width"] <= width and size in w["title"] for w in self.session.windows()):
            time.sleep(0.1)
        time.sleep(0.5)
        self.session.press("Control_L", "Shift_L", "j")  # its "fit image in window"

    def kill(self) -> None:
        """Fault injection: kill GIMP's main process without a clean shutdown."""
        units.kill_main(self.session.unit if self.gui else self.unit, "SIGKILL")

    def call(self, op: str, args: dict, timeout: float = 300.0) -> dict:
        self._seq += 1
        req = {"id": self._seq, "op": op, "args": args}
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.sock)
            s.sendall(json.dumps(req, ensure_ascii=False).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    raise WorkerDown("GIMP worker closed the connection (process died?)")
                buf += chunk
        except (FileNotFoundError, ConnectionRefusedError, BrokenPipeError, ConnectionResetError) as e:
            raise WorkerDown(f"GIMP worker unreachable: {e}") from e
        except socket.timeout as e:
            raise WorkerDown(f"GIMP worker did not answer {op} within {timeout}s") from e
        finally:
            s.close()
        res = json.loads(buf)
        if not res.get("ok"):
            err = res.get("error") or {}
            raise WorkerError(err.get("code", "GIMP_ERROR"), err.get("message", ""), err.get("trace"))
        if self.gui and op in ("doc_create", "doc_open") and args.get("show", True):
            self.fit(f"{res['result']['width']}x{res['result']['height']}")
        return res["result"]
