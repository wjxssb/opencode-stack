#!/usr/bin/env python3
"""Run L1's vector lane: run_memory_models_v100_switch.py's recipe with a real memory bound. STAGED candidate (not live).

The live unit's MemoryMax=128M bounds only the `docker run` client process: the container runs under dockerd, outside the unit's
cgroup, and the switch runner passed no --memory, so the lane (index + the CPU copy of the embedder, 1.8-3.0 GiB measured
2026-11-13/14) had no bound at all. This runner passes --memory and --memory-swap (same value: no swap) from
memory_models_v100_bounded.json ("container_memory"), and any extra l1_vectors options from its "lane_args". Settings otherwise as
memory_models_v100_switch.json. An out-of-memory kill ends the container and the unit restarts it (Restart=on-failure, 30 s). What a recall sees
in that gap (a stale socket file: the vector lane reports unavailable) is read from source only; an OOM kill was not exercised.
"""

import json, os, subprocess
from pathlib import Path

settings = json.loads((Path(__file__).resolve().parent / 'settings.json').read_text())  # the release's own settings
unit = (Path.home() / '.config/systemd/user/engmem-local-frank-capture.service').read_text()
import shlex
command = shlex.split(next(line.split('=', 1)[1] for line in unit.splitlines() if line.startswith('ExecStart=')))
config = json.loads(Path(command[command.index('--config') + 1]).read_text())
state = config['state_dir']
image = subprocess.check_output(['docker', 'inspect', 'engmem-local-api', '--format', '{{.Image}}'], text=True).strip()
name = 'engmem-local-models-v100'
rag_dir = os.path.expanduser(settings['rag_socket_dir'])
token = os.path.expanduser(settings['rag_token_file'])
subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
Path(state, 'l1-models-v100.sock').unlink(missing_ok=True)
args = ['docker', 'run', '--rm', '--name', name, '--network', 'none', '--oom-score-adj', '900', '--memory', settings['container_memory'], '--memory-swap', settings['container_memory'], '--pids-limit', '64', '--read-only',
        '--tmpfs', '/tmp:rw,noexec,nosuid,size=16m', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--user', f'{os.getuid()}:{os.getgid()}',
        '-e', 'PYTHONPATH=/code', '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'CUDA_VISIBLE_DEVICES=', '-e', 'NVIDIA_VISIBLE_DEVICES=void',
        '-v', f'{settings["release"]}:/code:ro', '-v', f'{state}:/state', '-v', f'{rag_dir}:/rag:ro', '-v', f'{token}:/rag-token:ro',
        '-v', f'{settings["models_dir"]}:/models:ro', '-e', 'OMP_NUM_THREADS=6',
        '--entrypoint', '/candidate/venv/bin/python', image,
        '-B', '-m', 'engmem.l1_vectors', '--state', '/state', '--socket', '/state/l1-models-v100.sock',
        '--directory', '/state/' + settings['index_directory'], '--remote-socket', '/rag/rag.sock', '--remote-token-file', '/rag-token',
        '--remote-embedder', settings['embedder'], '--remote-reranker', settings['reranker'],
        '--local-embedder', '/models/' + settings['local_embedder'], '--local-tokenizer', '/models/' + settings['local_tokenizer'], '--threads', '6', *settings.get('lane_args', [])]
os.execvp('docker', args)
