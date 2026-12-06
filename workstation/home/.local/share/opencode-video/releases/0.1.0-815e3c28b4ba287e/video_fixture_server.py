#!/usr/bin/env python3
"""A video backend that is not a model: opencode-video/1 on the CPU, for contract tests and for running the whole
geometry-guided pipeline where no real video backend is available (2026-11-09: none is; no API key, no video weights,
and the 5070 Ti are the LLM's).

  video_fixture_server.py --port 18990 --root DIR [--seconds S] [--drop-next-submit-answer]

A job's "video" is ffmpeg compositing its inputs: the keyframe shaded by the depth control (or a slow push-in on the
keyframe alone, or a test pattern for text only), at the requested size, rate and length. Every answer, receipt and
output says fixture, and the MP4 carries it in its comment: nothing here may pass for real inference.
"""
import argparse, hashlib, http.server, json, os, shutil, subprocess, threading, time, urllib.parse, uuid
from pathlib import Path

PROTOCOL = 'opencode-video/1'
LABEL = 'FIXTURE: opencode-video fixture backend (ffmpeg composite on the CPU), not a video model output'
MODEL = {'id': 'fixture-composite', 'capabilities': ['text_to_video', 'image_to_video', 'depth_control', 'pose_control', 'mask_control',
                                                     'camera_control', 'multi_keyframe'],
         'limits': {'resolution': [832, 480], 'fps': 16, 'max_frames': 121},
         'inputs': {'depth': {'encoding': 'inverse', 'range': 'clip', 'bits': 16}},
         'note': 'no normal_control: a capability a model lacks, for the planner to report'}


class Fixture:
    def __init__(self, root, seconds, drop_next):
        self.root = Path(root)
        (self.root / 'inputs').mkdir(parents=True, exist_ok=True)
        (self.root / 'outputs').mkdir(parents=True, exist_ok=True)
        self.jobs, self.lock = {}, threading.Lock()
        self.seconds, self.drop_next = seconds, drop_next
        self.posts = 0

    def run(self, job):
        """Render one job on its own thread: queued → running → succeeded / failed / cancelled."""
        time.sleep(0.2)
        with self.lock:
            if job['status'] == 'cancelled':
                return
            job['status'], job['progress'] = 'running', 0.0
        params, inputs = job['request'].get('params') or {}, job['request'].get('inputs') or {}
        width, height = (params.get('resolution') or MODEL['limits']['resolution'])[:2]
        fps = float(params.get('fps') or MODEL['limits']['fps'])
        frames = int(params.get('frames') or 48)
        out = self.root / 'outputs' / f'{job["job_id"]}.mp4'
        key = inputs.get('keyframe_0')
        depth = inputs.get('depth_video')
        base = ['ffmpeg', '-nostdin', '-v', 'error', '-y']
        size = f'{width}x{height}'
        if key and depth:
            argv = base + ['-i', str(self.root / 'inputs' / depth), '-loop', '1', '-i', str(self.root / 'inputs' / key), '-filter_complex',
                           f'[1:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},format=gbrp[k];'
                           f'[0:v]scale={width}:{height},format=gbrp[d];[k][d]blend=all_mode=multiply:all_opacity=0.7,format=yuv420p',
                           '-frames:v', str(frames), '-r', f'{fps:g}']
        elif key:
            argv = base + ['-loop', '1', '-i', str(self.root / 'inputs' / key), '-vf',
                           f'scale={width * 2}:{height * 2},zoompan=z=\'min(1+0.002*on,1.2)\':d={frames}:s={size}:fps={fps:g},format=yuv420p',
                           '-frames:v', str(frames)]
        else:
            argv = base + ['-f', 'lavfi', '-i', f'testsrc2=size={size}:rate={fps:g}', '-frames:v', str(frames), '-pix_fmt', 'yuv420p']
        argv += ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '20', '-metadata', f'comment={LABEL}', '-threads', '2', str(out)]
        started = time.time()
        process = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, 'CUDA_VISIBLE_DEVICES': ''})
        with self.lock:
            job['process'] = process
        while process.poll() is None or time.time() - started < self.seconds:
            with self.lock:
                if job['status'] == 'cancelled':
                    process.kill()
                    process.wait()
                    process.stderr.close()
                    return
                job['progress'] = round(min(0.99, (time.time() - started) / max(self.seconds, 1)), 2)
            time.sleep(0.1)
        err = process.stderr.read()
        process.stderr.close()
        with self.lock:
            if job['status'] == 'cancelled':
                return
            if process.returncode != 0 or not out.exists():
                job.update(status='failed', error=err[-400:] or f'ffmpeg exit {process.returncode}')
                return
            raw = out.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            job.update(status='succeeded', progress=1.0, outputs=[{'output_id': job['job_id'], 'sha256': digest, 'bytes': len(raw), 'mime': 'video/mp4'}],
                       receipt={'fixture': True, 'label': LABEL, 'renderer': 'ffmpeg ' + ('depth-shaded keyframe' if key and depth else 'keyframe push-in' if key else 'test pattern'),
                                'model': job['request'].get('model'), 'inputs': {k: v for k, v in inputs.items()}, 'params': params,
                                'seconds': round(time.time() - started, 2)})

    def view(self, job):
        return {k: job.get(k) for k in ('job_id', 'client_job_id', 'status', 'progress', 'outputs', 'error', 'receipt')} | {'fixture': True}


def serve(port, fixture):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def answer(self, body, status=200, kind='application/json'):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == '/v1/capabilities':
                return self.answer({'protocol': PROTOCOL, 'service': 'opencode video fixture (CPU, not a model)', 'billing': 'fixture', 'fixture': True,
                                    'models': [MODEL]})
            if url.path == '/v1/jobs':
                wanted = urllib.parse.parse_qs(url.query).get('client_job_id', [None])[0]
                with fixture.lock:
                    return self.answer({'jobs': [fixture.view(j) for j in fixture.jobs.values() if j['client_job_id'] == wanted]})
            if url.path.startswith('/v1/jobs/'):
                with fixture.lock:
                    job = fixture.jobs.get(url.path.split('/')[3])
                    return self.answer(fixture.view(job)) if job else self.answer({'error': 'no such job'}, 404)
            if url.path.startswith('/v1/outputs/'):
                path = fixture.root / 'outputs' / f'{url.path.split("/")[3]}.mp4'
                return self.answer(path.read_bytes(), kind='video/mp4') if path.exists() else self.answer({'error': 'no such output'}, 404)
            self.answer({'error': 'not found'}, 404)

        def do_POST(self):
            url = urllib.parse.urlparse(self.path)
            raw = self.rfile.read(int(self.headers.get('content-length', 0)))
            if url.path == '/v1/inputs':
                digest = hashlib.sha256(raw).hexdigest()
                if self.headers.get('x-content-sha256') not in (None, digest):
                    return self.answer({'error': 'sha256 mismatch', 'sha256': digest}, 400)
                (fixture.root / 'inputs' / digest).write_bytes(raw)
                return self.answer({'input_id': digest, 'sha256': digest, 'bytes': len(raw)})
            if url.path == '/v1/jobs':
                request = json.loads(raw)
                missing = [k for k, v in (request.get('inputs') or {}).items() if not (fixture.root / 'inputs' / v).exists()]
                if missing:
                    return self.answer({'error': f'unknown inputs {missing}'}, 400)
                if request.get('model') != MODEL['id']:
                    return self.answer({'error': f'unknown model {request.get("model")}'}, 400)
                job = {'job_id': f'fx-{uuid.uuid4().hex[:10]}', 'client_job_id': request.get('client_job_id'), 'status': 'queued', 'progress': 0.0, 'request': request}
                with fixture.lock:
                    fixture.jobs[job['job_id']] = job
                    fixture.posts += 1
                    drop, fixture.drop_next = fixture.drop_next, False
                threading.Thread(target=fixture.run, args=(job,), daemon=True).start()
                if drop:                                     # the job is taken, its answer never arrives
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                return self.answer({'job_id': job['job_id'], 'status': 'queued', 'fixture': True})
            if url.path.startswith('/v1/jobs/') and url.path.endswith('/cancel'):
                with fixture.lock:
                    job = fixture.jobs.get(url.path.split('/')[3])
                    if not job:
                        return self.answer({'error': 'no such job'}, 404)
                    if job['status'] in ('queued', 'running'):
                        job['status'] = 'cancelled'
                    return self.answer({'status': job['status']})
            if url.path == '/v1/_test/drop_next_submit_answer':
                fixture.drop_next = True
                return self.answer({'ok': True})
            self.answer({'error': 'not found'}, 404)

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    server = Server(('127.0.0.1', port), Handler)
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=18990)
    parser.add_argument('--root', default=str(Path.home() / '.local/share/opencode-video/fixture'))
    parser.add_argument('--seconds', type=float, default=2.0, help='The least time a job takes, so status and cancel can be seen.')
    parser.add_argument('--drop-next-submit-answer', action='store_true')
    args = parser.parse_args()
    if not shutil.which('ffmpeg'):
        raise SystemExit('ffmpeg is needed')
    server = serve(args.port, Fixture(args.root, args.seconds, args.drop_next_submit_answer))
    print(f'video fixture on 127.0.0.1:{server.server_address[1]} ({LABEL})', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
