"""Read-only, bounded detection of a stalled pair of admitted TP workers.

Only matching model operations with at least one unfinished worker qualify.
Idle workers, startup, completed RPC pairs, missing telemetry and clock
anomalies never authorize a stop. Ownership remains the caller's responsibility.
"""
import json
from pathlib import Path


def last_record(path):
    with Path(path).open('rb') as stream:
        stream.seek(0, 2)
        size = stream.tell()
        stream.seek(max(0, size - 65536))
        data = stream.read(65536)
    # A concurrent append can leave an incomplete last line. Wait for the next
    # observation instead of interpreting an earlier operation as still live.
    if not data.endswith(b'\n'):
        return None
    try:
        return json.loads(data.splitlines()[-1])
    except (ValueError, IndexError):
        return None


def pending(record):
    event = record.get('event')
    if event == 'decoder_sync_boundary':
        decoder = record.get('decoder')
        return isinstance(decoder, dict) and decoder.get('status') == 'pending'
    if event == 'gpu_model_runner_stage':
        stage = record.get('stage')
        return isinstance(stage, str) and stage.endswith(('_begin', '_wait'))
    if event == 'async_stall_breadcrumb':
        return record.get('stage') in ('model_forward_host_begin', 'compute_logits_host_begin')
    return False


def returned(record):
    # A model substage ending does not establish that its RPC returned. Keep
    # this allowlist to the actual worker RPC/response events. Function return
    # can still precede async output; the peer's pending record establishes the
    # unfinished operation, and either worker making progress resets its age.
    return record.get('event') in ('worker_rpc_function_return',
                                   'worker_response_enqueue_end')


def stalled_workers(directory, now_ns, threshold_s=90):
    records = []
    try:
        for rank in range(2):
            record = last_record(Path(directory)/f'worker-rank-{rank}.jsonl')
            if not isinstance(record, dict) or record.get('process_role') != f'worker-rank-{rank}':
                return None
            generation, rpc = record.get('generation'), record.get('rpc_id')
            timestamp = record.get('monotonic_ns')
            request = record.get('request_id')
            if (type(generation) is not int or generation <= 0 or
                    type(rpc) is not int or rpc <= 0 or
                    type(timestamp) is not int or timestamp <= 0 or
                    not isinstance(request, str) or not request or
                    not (pending(record) or returned(record))):
                return None
            age = (now_ns - timestamp) / 1e9
            if age < threshold_s:
                return None
            records.append({'rank': rank, 'age_seconds': age, 'last_record': record})
    except OSError:
        return None
    identities = {tuple(row['last_record'][key] for key in
                        ('generation', 'rpc_id', 'request_id')) for row in records}
    if len(identities) != 1:
        return None
    unfinished = [row['rank'] for row in records if pending(row['last_record'])]
    if not unfinished:
        return None
    return {'reason': 'OWNED_NVIDIA_RPC_STALLED_90S', 'threshold_seconds': threshold_s,
            'stall_kind': 'both_pending' if len(unfinished) == 2 else 'peer_returned',
            'unfinished_ranks': unfinished,
            'workers': records}
