"""What the tests of single windows (cards) stand on: a throwaway 1920x1080 agent screen (Xvfb with its window manager,
the tiler with its side panel, the feed), windows that say what reaches them (testkit_window.py), pages on a local web
server, a Chrome with a profile of its own, a message bus with accessibility. Only in ./sealed.sh: an X server started in
another process space with the host's /tmp once removed the user's display sockets."""
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
CHROME = "/opt/google/chrome/chrome"
CHROME_LINE = [CHROME, "--no-sandbox", "--no-first-run", "--no-default-browser-check", "--disable-gpu",
               "--password-store=basic", "--test-type"]
OPENBOX_RC = os.path.expanduser("~/.config/opencode-browser-private-display/openbox-rc.xml")
SEALED = os.environ.get("OPENCODE_SEALED") == "1"
sealed_only = unittest.skipUnless(SEALED, "starts X servers: run it with ./sealed.sh")
PAGE = """<!doctype html><meta charset=utf8><title>page %s</title>
<body style='margin:0;font:16px sans-serif'><script>
let log=[]; function say(t){log.push(t); document.title=log.slice(-1)[0]}</script>
<h1 id=top>Heading %s</h1><p>Some words to select here <a href=/next>the next page</a></p>
<p><input id=name placeholder=name><input id=pw type=password value=secret><button id=b onclick="say('pressed b')">Press me</button>
<button id=c onclick="say('pressed c')">Not me</button></p>
<p><select id=s onchange="say('chose '+this.value)"><option>one<option>two<option>three</select></p>
<p id=long style='max-width:40em'>%s</p>%s"""


class Client:
    """The protocol as a client speaks it: a request line, an answer line, the answer's bytes."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(str(path))
        self.file = self.sock.makefile("rwb")

    def ask(self, **request):
        self.send(**request)
        return self.take()

    def send(self, **request):
        self.file.write(json.dumps(request).encode() + b"\n")
        self.file.flush()

    def take(self):
        line = self.file.readline()
        if not line:
            raise ConnectionError("the feed closed")
        answer = json.loads(line)
        return answer, self.file.read(answer["bytes"]) if answer.get("bytes") else b""

    def close(self):
        self.file.close()
        self.sock.close()


def process_of(*words):
    """The process whose command line has these words."""
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                line = (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
            except OSError:
                continue
            if all(any(word in part for part in line) for word in words):
                return int(entry.name)
    return None


def xvfb(size):
    proc = subprocess.Popen(["Xvfb", "-displayfd", "1", "-screen", "0", size, "-nolisten", "tcp", "-noreset"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return proc, ":" + proc.stdout.readline().strip()


class Lab:
    def __init__(self, accessible=False, recorder=False, scale=100, tiler=True, desktop=False, env=None, view_open=False,
                 desktop_bus=False):
        self.procs, self.logs, self.clients = [], {}, []
        host_proc, self.host = xvfb("1920x1080x24")
        desk_proc, self.desk = xvfb("640x480x24")
        self.procs += [host_proc, desk_proc]
        self.tmp = Path(tempfile.mkdtemp(prefix="cards-test-"))
        (self.tmp / "screen.json").write_text(json.dumps({"resolution": "1920x1080", "scale": scale, "monitor_scale": 150,
                                                          "seq": 1, "history": []}))
        self.env = {**os.environ, "DISPLAY": self.host, "GSETTINGS_BACKEND": "memory", "XDG_RUNTIME_DIR": str(self.tmp),
                    "OPENCODE_AGENT_SCREEN_SETTINGS": str(self.tmp / "screen.json"),
                    "OPENCODE_SCREEN_JOURNAL": str(self.tmp / "journal"), "OPENCODE_AGENT_WEB": str(self.tmp / "web.json"), "BROWSER_AGENT_STATE": str(self.tmp / "browser")}
        (self.tmp / "browser").mkdir()
        for name in ("XAUTHORITY", "NO_AT_BRIDGE"):
            self.env.pop(name, None)
        self.env.update(env or {})
        if desktop:
            # The small screen stands for the user's desktop, with a window manager: a program that keeps one copy is
            # shown from there (mirror_host.py).
            self.env["OPENCODE_AGENT_DESKTOP"] = self.desk
            self.start(["openbox", "--config-file", OPENBOX_RC], env={"DISPLAY": self.desk})
        self.desk_bus = None
        if desktop and desktop_bus:
            # The desktop session's message bus: where its programs' tray icons are (card_open.tray_item).
            self.desk_bus = self.env["OPENCODE_AGENT_DESKTOP_BUS"] = self.bus("desktop-bus")
        chrome, chrome_env = [*CHROME_LINE, f"--user-data-dir={self.tmp}/browser/chrome"], {}
        if accessible:
            self.env["DBUS_SESSION_BUS_ADDRESS"] = self.bus()
            chrome.append("--force-renderer-accessibility")
            chrome_env = {"GNOME_ACCESSIBILITY": "1", "DBUS_SESSION_BUS_ADDRESS": self.env["DBUS_SESSION_BUS_ADDRESS"]}
        (self.tmp / "web.json").write_text(json.dumps({"command": chrome, "environment": chrome_env}))
        self.start(["openbox", "--config-file", OPENBOX_RC])
        self.calls = self.tmp / "view.calls"
        view = self.tmp / "view"
        # view_open: the Agent 屏幕 window says it is open (someone looks at the agent screen).
        view.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\n[ "$1" = --status ] && exit {0 if view_open else 1}\nexit 0\n')
        view.chmod(0o755)
        time.sleep(0.6)
        self.socket, self.tiler = self.tmp / "screens" / "feed.sock", None
        if tiler:
            self.tiler = self.start([sys.executable, "-I", "-B", str(HERE / "agent_screens.py"), "--private", self.host,
                                     "--private-auth", "", "--desktop", self.desk, "--run-dir", str(self.tmp / "screens"),
                                     "--log", str(self.tmp / "events.jsonl"), "--view", str(view),
                                     *([] if recorder else ["--no-recorder"])], "tiler.err")
        else:
            self.start([sys.executable, "-I", "-B", str(HERE / "screen_feed.py"), "--display", self.host, "--auth", "",
                        "--socket", str(self.socket)], "feed.err")
        self.until(self.socket.exists, 20, "the feed's socket")
        self.main = self.client()
        self.pages = {}
        self.web()

    # ---- what the test starts --------------------------------------------------------------------------------------
    def start(self, argv, err="other.err", env=None):
        with open(self.tmp / err, "ab") as log:
            proc = subprocess.Popen(argv, env={**self.env, **(env or {})}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=log)
        self.procs.append(proc)
        return proc

    def bus(self, name="bus"):
        from card_host import bus_config
        folder = self.tmp / name
        folder.mkdir()
        self.start(["dbus-daemon", f"--config-file={bus_config(folder)}", "--nofork", "--nopidfile"], f"{name}.err")
        self.until((folder / "bus.sock").exists, 5, "the message bus")
        return f"unix:path={folder}/bus.sock"

    def web(self):
        lab, self.served = self, []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                lab.served.append(self.path)
                body = lab.page(self.path).encode()
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def asked(self, path):
        """How often the browser asked for this page."""
        return self.served.count(path)

    def page(self, path):
        return self.pages.get(path) or PAGE % (path, path, "Words that run over the line. " * 20, "<p>line" * 150)

    def window(self, title, colour, *more, wait=True):
        self.logs[title] = self.tmp / f"{title}.log"
        proc = self.start([sys.executable, "-B", str(HERE / "testkit_window.py"), title, colour, str(self.logs[title]), *more])
        if wait:                                    # there, and laid out on the stage (beside the side panel)
            def laid_out():
                card = self.titled(title)
                return card and card["box"][0] >= 288 and card["xid"] in [c["wid"] for c in self.stage().get("cards", [])
                                                                          if c["title"] == title]
            self.until(laid_out if self.tiler else lambda: self.titled(title), 10, f"the window {title}")
        return proc

    # ---- what the test sees ----------------------------------------------------------------------------------------
    def client(self):
        c = Client(self.socket)
        self.clients.append(c)
        return c

    def ask(self, **request):
        return self.main.ask(**request)[0]

    def cards(self):
        return {c["id"]: c for c in self.ask(op="cards")["cards"]}

    def titled(self, title):
        return next((c for c in self.cards().values() if c["title"] == title), None)

    def card(self, ident):
        return self.cards().get(ident)

    def events(self, title, what=None):
        path = self.logs[title]
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if what is None or r["what"] == what]

    def picture(self, card, client=None, **more):
        from PIL import Image
        answer, data = (client or self.main).ask(op="card", card=card, max=[4096, 4096], **more)
        return answer, Image.open(io.BytesIO(data)).convert("RGB") if data else None

    def still(self, card, **more):
        from PIL import Image
        answer, data = self.main.ask(op="still", card=card, **more)
        return answer, Image.open(io.BytesIO(data)).convert("RGB") if data else None

    def window_image(self, wid):
        """A window's own pixels, read by another X client than the feed."""
        from PIL import Image
        from Xlib import X, display
        d = display.Display(self.host)
        try:
            w = d.create_resource_object("window", wid)
            g = w.get_geometry()
            rows = b"".join(w.get_image(0, y, g.width, min(200, g.height - y), X.ZPixmap, 0xFFFFFFFF).data
                            for y in range(0, g.height, 200))
            return Image.frombytes("RGB", (g.width, g.height), rows, "raw", "BGRX")
        finally:
            d.close()

    def stage(self):
        try:
            return json.loads((self.tmp / "stage.json").read_text())
        except (OSError, ValueError):
            return {}

    def told(self, name):
        rows = [json.loads(line) for line in (self.tmp / "events.jsonl").read_text().splitlines()]
        return [r for r in rows if r["event"] == name]

    def until(self, check, seconds=10, what="", every=0.05):
        deadline = time.time() + seconds
        while True:
            try:
                value = check()
            except (OSError, ValueError, LookupError, TypeError, StopIteration):
                value = None
            if value:
                return value
            if time.time() > deadline:
                raise AssertionError(f"timed out: {what}\n{self.errors()}\n{self.scene()}")
            time.sleep(every)

    def scene(self):
        """How the screen looks when something did not come about: a picture for $EVIDENCE_DIR, and what lies where."""
        try:
            from PIL import Image
            from Xlib import X, display
            d = display.Display(self.host)
            root = d.screen().root
            g = root.get_geometry()
            rows = b"".join(root.get_image(0, y, g.width, min(200, g.height - y), X.ZPixmap, 0xFFFFFFFF).data
                            for y in range(0, g.height, 200))
            out = Path(os.environ.get("EVIDENCE_DIR") or self.tmp) / "timed-out.png"
            Image.frombytes("RGB", (g.width, g.height), rows, "raw", "BGRX").save(out)
            lines = [f"pointer {root.query_pointer().root_x},{root.query_pointer().root_y} mask {root.query_pointer().mask:x}"]
            for w in root.query_tree().children:
                at, box = w.get_attributes(), w.get_geometry()
                if at.map_state == X.IsViewable and box.width > 5:
                    lines.append(f"{w.id:#x} {box.x},{box.y} {box.width}x{box.height} {'or' if at.override_redirect else ''} "
                                 f"{w.get_wm_name()}")
            clients = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
            for wid in clients.value if clients else ():
                w = d.create_resource_object("window", wid)

                def told(name):
                    value = w.get_full_property(d.intern_atom(name), X.AnyPropertyType)
                    return None if not value else value.value[0] if value.format == 32 else bytes(value.value).decode()
                pid = told("_NET_WM_PID")
                try:
                    line = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")
                    line = line[line.index("--session"):][:6] if "--session" in line else line[:1]
                except (OSError, ValueError):
                    line = None
                control = told("_OPENCODE_CONTROL_DIR")
                state = json.loads((Path(control) / "control.json").read_text()) if control else None
                lines.append(f"{wid:#x} {w.get_wm_name()!r} pid {pid} {line} card {told('_OPENCODE_CARD')} {control} {state}")
            d.close()
            os.kill(process_of("screen_feed.py"), 10)
            time.sleep(0.5)
            for name in ("feed.log", "feed.err"):          # where the feed's threads are; not an error of its
                if (self.tmp / name).exists():
                    lines.append((self.tmp / name).read_text()[-6000:])
                    (self.tmp / name).write_text("")
            lines += [f"now {time.time()}"] + (self.tmp / "events.jsonl").read_text().splitlines()[-12:]
            listed = self.client().ask(op="cards")[0]
            lines += [json.dumps(c, ensure_ascii=False) for c in listed.get("cards", [listed])]
            return "\n".join(lines) + f"\n{self.stage()}\n{out}"
        except Exception as error:  # noqa: BLE001
            return f"{type(error).__name__}: {error}"

    def errors(self):
        out = []
        for name in ("tiler.err", "feed.err", "feed.log"):
            path = self.tmp / name
            if path.exists() and path.read_text().strip():
                out.append(f"{name}: {path.read_text()[-1500:]}")
        path = self.tmp / "events.jsonl"
        if path.exists():
            out += [line[:300] for line in path.read_text().splitlines() if '"screen_unavailable"' in line or "_failed" in line]
        return "\n".join(out)

    def close(self):
        for c in self.clients:
            try:
                c.close()
            except OSError:
                pass
        for proc in reversed(self.procs):
            proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(6)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.server.shutdown()
