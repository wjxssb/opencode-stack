"""A headless Chrome driven over its debugging pipe: no port, no network, a throwaway profile.

Only what frame capture needs: open a local page, evaluate expressions, take clipped screenshots, and collect the
page's errors so the author of the page can fix them.
"""
from __future__ import annotations

import base64, fcntl, json, os, re, shutil, subprocess, tempfile, time
from pathlib import Path

from .store import FigureError

CANDIDATES = ('/opt/google/chrome/chrome', '/usr/bin/google-chrome-stable', '/usr/bin/chromium', '/usr/bin/chromium-browser')


def chrome_binary() -> str:
    named = os.environ.get('OPENCODE_FIGURES_CHROME')
    for candidate in ([named] if named else []) + list(CANDIDATES):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    shells = sorted(Path.home().glob('.cache/ms-playwright/chromium_headless_shell-*/chrome-linux/headless_shell'))
    if shells:
        return str(shells[-1])
    raise FigureError('No Chrome was found to render the explainer (set OPENCODE_FIGURES_CHROME to a Chrome or Chromium binary).', 'environment')


class Browser:
    def __init__(self, width: int, height: int, scale: float, timeout: float = 30.0):
        self.timeout = timeout
        self.profile = tempfile.mkdtemp(prefix='opencode-figures-chrome-')
        to_chrome_r, self._write = os.pipe()
        self._read, from_chrome_w = os.pipe()
        # Chrome reads commands on fd 3 and writes answers on fd 4. Park both ends above 4 first so neither dup2
        # can overwrite the other.
        high_r, high_w = fcntl.fcntl(to_chrome_r, fcntl.F_DUPFD, 10), fcntl.fcntl(from_chrome_w, fcntl.F_DUPFD, 10)
        os.close(to_chrome_r), os.close(from_chrome_w)

        def wire():
            os.dup2(high_r, 3)
            os.dup2(high_w, 4)

        # --disable-lcd-text: every letter smoothed in grey, in a layer of its own (under a mask, an opacity, a transform) or not, so a
        # letter drawn again apart from the page (explain._text_cut) is smoothed as the page's is
        flags = ['--headless=new', '--remote-debugging-pipe', f'--user-data-dir={self.profile}', '--no-first-run', '--no-default-browser-check',
                 '--disable-extensions', '--disable-background-networking', '--disable-sync', '--disable-component-update', '--disable-gpu',
                 '--hide-scrollbars', '--disable-lcd-text', '--mute-audio', '--force-color-profile=srgb', '--host-resolver-rules=MAP * ~NOTFOUND',
                 '--disable-features=Translate,MediaRouter,OptimizationHints', f'--window-size={width},{height}', 'about:blank']
        environment = {key: value for key, value in os.environ.items() if key not in ('DISPLAY', 'WAYLAND_DISPLAY')}
        self.process = subprocess.Popen([chrome_binary(), *flags], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        preexec_fn=wire, pass_fds=(3, 4), close_fds=True, env=environment, start_new_session=True)
        os.close(high_r), os.close(high_w)
        self._buffer = b''
        self._id = 0
        self.session = None
        self.events: list[dict] = []
        try:
            target = self.send('Target.createTarget', {'url': 'about:blank'})['targetId']
            self.session = self.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
            for domain in ('Page', 'Runtime', 'Log', 'Network'):
                self.send(f'{domain}.enable')
            # A page is self-contained: anything it asks of the network fails, here and on the person's screen alike.
            self.send('Network.emulateNetworkConditions', {'offline': True, 'latency': 0, 'downloadThroughput': 0, 'uploadThroughput': 0})
            self.send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': scale, 'mobile': False})
            self.send('Emulation.setDefaultBackgroundColorOverride', {'color': {'r': 0, 'g': 0, 'b': 0, 'a': 0}})
        except Exception:
            self.close()
            raise

    def _message(self, deadline: float) -> dict:
        while b'\0' not in self._buffer:
            if self.process.poll() is not None:
                raise FigureError('Chrome exited while rendering the explainer.', 'environment')
            remaining = deadline - time.time()
            if remaining <= 0:
                raise FigureError('Chrome did not answer in time while rendering the explainer.', 'environment')
            import select
            ready, _, _ = select.select([self._read], [], [], min(remaining, 0.5))
            if ready:
                chunk = os.read(self._read, 1 << 20)
                if not chunk:
                    raise FigureError('Chrome closed its debugging pipe.', 'environment')
                self._buffer += chunk
        raw, self._buffer = self._buffer.split(b'\0', 1)
        return json.loads(raw)

    def send(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        self._id += 1
        message = {'id': self._id, 'method': method, 'params': params or {}}
        if self.session and not method.startswith('Target.'):
            message['sessionId'] = self.session
        os.write(self._write, json.dumps(message).encode() + b'\0')
        deadline = time.time() + (timeout or self.timeout)
        while True:
            answer = self._message(deadline)
            if answer.get('id') == self._id:
                if 'error' in answer:
                    raise FigureError(f"Chrome refused {method}: {answer['error'].get('message')}")
                return answer.get('result', {})
            if 'method' in answer:
                self.events.append(answer)

    def wait_event(self, name: str, timeout: float | None = None) -> dict:
        deadline = time.time() + (timeout or self.timeout)
        while True:
            for index, event in enumerate(self.events):
                if event.get('method') == name:
                    return self.events.pop(index)
            self.events.append(self._message(deadline))

    def open(self, file: Path) -> None:
        self.send('Page.navigate', {'url': file.resolve().as_uri()})
        self.wait_event('Page.loadEventFired')

    def evaluate(self, expression: str):
        result = self.send('Runtime.evaluate', {'expression': expression, 'awaitPromise': True, 'returnByValue': True})
        if result.get('exceptionDetails'):
            detail = result['exceptionDetails']
            text = (detail.get('exception') or {}).get('description') or detail.get('text') or 'error'
            # The first frame inside the page itself (not the evaluated expression) is where the module went wrong.
            where = re.search(r'index\.html:(\d+):\d+', text)
            raise FigureError(f'The page raised: {text.splitlines()[0][:300]}', line=int(where.group(1)) if where else None)
        return (result.get('result') or {}).get('value')

    def screenshot(self, x: float, y: float, width: float, height: float) -> bytes:
        clip = {'x': x, 'y': y, 'width': width, 'height': height, 'scale': 1}
        data = self.send('Page.captureScreenshot', {'format': 'png', 'clip': clip, 'captureBeyondViewport': True, 'omitBackground': True})
        return base64.b64decode(data['data'])

    def problems(self) -> list[str]:
        """What went wrong on the page so far, one line each: uncaught errors, console errors, failed loads."""
        found = []
        for event in self.events:
            method, params = event.get('method'), event.get('params', {})
            if method == 'Runtime.exceptionThrown':
                detail = params.get('exceptionDetails', {})
                text = (detail.get('exception') or {}).get('description') or detail.get('text') or 'uncaught error'
                found.append(f"error: {text.splitlines()[0][:240]} (line {detail.get('lineNumber', 0) + 1})")
            elif method == 'Runtime.consoleAPICalled' and params.get('type') in ('error', 'warning', 'assert'):
                text = ' '.join(str(arg.get('value', arg.get('description', ''))) for arg in params.get('args', []))
                found.append(f"console {params['type']}: {text[:240]}")
            elif method == 'Network.loadingFailed' and params.get('type') not in (None, 'Document'):
                found.append(f"blocked: the page asked for a {params.get('type', 'resource').lower()} from outside; an explainer must be self-contained")
            elif method == 'Log.entryAdded' and (params.get('entry') or {}).get('level') == 'error':
                found.append(f"error: {params['entry'].get('text', '')[:240]}")
        unique = []
        for line in found:
            if line not in unique:
                unique.append(line)
        return unique[:12]

    def close(self) -> None:
        try:
            if self.process.poll() is None:
                try:
                    os.write(self._write, json.dumps({'id': 10 ** 9, 'method': 'Browser.close'}).encode() + b'\0')
                    self.process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if self.process.poll() is None:
                # Chrome leads its own session: the whole group goes, renderers included.
                try:
                    os.killpg(self.process.pid, 9)
                except ProcessLookupError:
                    pass
                self.process.wait(timeout=5)
        finally:
            for fd in (self._read, self._write):
                try:
                    os.close(fd)
                except OSError:
                    pass
            shutil.rmtree(self.profile, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
