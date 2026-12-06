#!/usr/bin/python3
"""Display an admitted Native PTY in the sandbox's local graphical terminal."""
import argparse
import asyncio
import base64
import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import termios
import tty
import urllib.parse
import websockets


async def run(binding_file, spec_file):
    module = Path(__file__).with_name('visual-sandbox-adapter.py')
    loader = importlib.util.spec_from_file_location('sandbox_binding', module)
    adapter = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(adapter)
    binding = adapter.Binding(binding_file, manage_custody=False)
    job = adapter.private_json(spec_file)
    if job.get('schema') != 'opencode.ssh.visual-sandbox-pty/v1' or job.get('state') != 'PREPARED' or job.get('bindingSha256') != binding.sha256:
        raise ValueError('SANDBOX_PTY_PREPARED_INTENT_REQUIRED')
    binding.session(job['sessionID'])
    query = '?' + urllib.parse.urlencode({'location[directory]': binding.directory})
    job['state'] = 'CREATE_INTENT'
    adapter.write_private(spec_file, job)
    created = binding.api('POST', '/api/pty' + query, {'command': job['command'][0], 'args': job['command'][1:],
                          'cwd': binding.directory, 'title': 'Owned visual sandbox command'})['data']
    job.update(ptyID=created['id'], process=created['pid'], state='OPEN')
    adapter.write_private(spec_file, job)
    registration = adapter.private_json(binding.value['registrationFile'])
    url = 'ws' + registration['url'][4:] + '/api/pty/' + urllib.parse.quote(created['id'], safe='') + '/connect' + query
    auth = 'Basic ' + base64.b64encode(('opencode:' + registration['password']).encode()).decode()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    def resize():
        if sys.stdin.isatty():
            try:
                size = os.get_terminal_size(sys.stdin.fileno())
                binding.verify()
                binding.api('PUT', '/api/pty/' + urllib.parse.quote(created['id'], safe='') + query,
                            {'size': {'rows': max(1, size.lines), 'cols': max(1, size.columns)}})
            except Exception:
                stop.set()
    loop.add_signal_handler(signal.SIGWINCH, resize)
    saved = termios.tcgetattr(sys.stdin.fileno()) if sys.stdin.isatty() else None
    try:
        if saved:
            tty.setraw(sys.stdin.fileno())
            resize()
        async with websockets.connect(url, extra_headers={'Authorization': auth}, max_size=4 << 20, ping_interval=15) as socket:
            queue = asyncio.Queue()
            def input_ready():
                try:
                    data = os.read(sys.stdin.fileno(), 65536)
                except OSError:
                    stop.set()
                    return
                if data:
                    queue.put_nowait(data)
                else:
                    stop.set()
            loop.add_reader(sys.stdin.fileno(), input_ready)
            async def outgoing():
                while True:
                    await socket.send(await queue.get())
            async def incoming():
                async for data in socket:
                    if isinstance(data, bytes):
                        if not data.startswith(b'\0'):
                            os.write(sys.stdout.fileno(), data)
                    else:
                        os.write(sys.stdout.fileno(), data.encode())
                stop.set()
            tasks = [asyncio.create_task(outgoing()), asyncio.create_task(incoming())]
            await stop.wait()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            loop.remove_reader(sys.stdin.fileno())
    finally:
        if saved:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, saved)
            except termios.error:
                # A closed graphical terminal has no remaining attributes to restore.
                pass
        binding.verify()
        binding.api('DELETE', '/api/pty/' + urllib.parse.quote(created['id'], safe='') + query, absent=True)
        job['state'] = 'CLOSED' if binding.api('GET', '/api/pty/' + urllib.parse.quote(created['id'], safe='') + query, absent=True) is None else 'UNRESOLVED'
        adapter.write_private(spec_file, job)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--binding', required=True)
    parser.add_argument('--spec', required=True)
    args = parser.parse_args()
    asyncio.run(run(args.binding, args.spec))
