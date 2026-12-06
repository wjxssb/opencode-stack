#!/usr/bin/env python3
"""The worker registry as tools: one entry for every capability of the multimodal runtime, whatever stands behind it
(2026-11-09, the user: "未来接入新图像或视频模型时，应主要修改 Adapter 和配置，而不是修改 OpenCode Core"; "Agent 能否准确
识别工具能力").

  runtime_mcp.py [--workers workers.json]                    an MCP server on stdio
  runtime_mcp.py [--workers workers.json] --call TOOL JSON   one call, its answer printed (exit 3 on a refusal)

  capabilities   what can be asked for now, each row with its state (AVAILABLE, UNVERIFIED, UNCONFIGURED, UNSUPPORTED,
                 RESOURCE_BLOCKED, UNHEALTHY) and the reason; measured when asked, never from memory
  route          the first of several capabilities that can run now, and why the ones before it cannot
  estimate       what a task would need on the device its row names, and whether it fits the budget
  submit         start a job under an idempotency key; a refusal starts nothing and says why
  status cancel  a job, at its producer
  result         the receipt of a settled job: outputs with hashes, the model, the device, the producer's own record
  recover        the job a key started, found again by someone who lost the handle

Nothing is kept here: a job's record is its producer's, a receipt is the registry's file, and work that has steps is a
mission (mission.py), whose `capability` step calls the same registry. An adapter being listed does not mean a model
can run: only a row in a usable state takes a job, and a mock or fixture row takes one only when the call says so.
"""
import argparse, json, sys, threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from runtime.contract import USABLE, VERSION, WorkerError  # noqa: E402
from runtime.registry import Registry, describe            # noqa: E402

write_lock = threading.Lock()
registry = None
BRIEF = ('capability', 'adapter', 'backend', 'state', 'detail', 'reason', 'media', 'tasks', 'inputs', 'outputs', 'device', 'cost', 'cancel', 'resume',
         'mock', 'fixture', 'requires', 'limits', 'note')
WHERE = {'adapter': {'type': 'string', 'description': 'Only this adapter (an id from capabilities).'},
         'backend': {'type': 'string', 'description': 'Only this backend of it.'},
         'allow_mock': {'type': 'boolean', 'description': 'Let a mock adapter take it: a pipeline test, labelled MOCK, never a model\'s work.'},
         'allow_fixture': {'type': 'boolean', 'description': 'Let a fixture backend take it: a pipeline test, labelled FIXTURE.'}}
JOB = {'job': {'type': 'string', 'description': 'The job id submit answered (adapter:native).'}}


def where(args):
    return {k: args[k] for k in WHERE if args.get(k) is not None}


def t_capabilities(args, session):
    listed = registry.capabilities(only=args.get('capability'), fresh=bool(args.get('fresh')))
    rows = [r for r in listed['capabilities'] if (not args.get('capability') or r['capability'] == args['capability'])
            and (not args.get('state') or r['state'] == args['state']) and (not args.get('usable') or r['state'] in USABLE)]
    if not args.get('full'):
        rows = [{**{k: r[k] for k in BRIEF if r.get(k) not in (None, [], {}, False)}, 'model': (r.get('model') or {}).get('name')} for r in rows]
    return {'runtime': listed['runtime'], 'adapters': listed['adapters'], 'capabilities': rows,
            'states': 'AVAILABLE: a real run of this model through this adapter is on record. UNVERIFIED: installed and reachable, no such run yet. '
                      'Both take jobs; the others do not, and `reason` says why.'}


def t_route(args, session):
    return registry.route(args['ways'], allow_mock=bool(args.get('allow_mock')), allow_fixture=bool(args.get('allow_fixture')))


def t_estimate(args, session):
    return registry.estimate(args['capability'], args.get('task') or {}, **where(args))


def t_submit(args, session):
    key = args.get('idempotency_key')
    if not key:
        raise WorkerError('INVALID_INPUT', 'submit needs idempotency_key: the name of this piece of work, the same when it is asked for again')
    attempt = None
    if args.get('retry'):
        row = registry.choose(args['capability'], **where(args))
        attempt = registry.attempt_key(key, adapter=row['adapter'])
        key = attempt['key']
    started = registry.submit(args['capability'], args.get('task') or {}, key, **where(args))
    return {**started, **({'attempt': attempt['attempt']} if attempt else {}), **registry.status(started['job'])}


def t_status(args, session):
    return registry.status(args['job'])


def t_cancel(args, session):
    return registry.cancel(args['job'], args.get('reason') or (f'cancelled by session {session}' if session else 'cancelled through the runtime tool'))


def t_result(args, session):
    return registry.result(args['job'])


def t_recover(args, session):
    return {'key': args['idempotency_key'], 'jobs': registry.recover(args['idempotency_key'], args.get('adapter'))}


TOOLS = [
    (t_capabilities, 'capabilities', 'What the runtime can do now: one row per capability and backend with its state and the reason. Read this before '
     'promising an image, a video, a geometry export or a render; a row that is not AVAILABLE or UNVERIFIED takes no job.',
     {'capability': {'type': 'string', 'description': 'Only this capability, e.g. image.inpaint.'},
      'state': {'type': 'string', 'description': 'Only rows in this state.'}, 'usable': {'type': 'boolean', 'description': 'Only rows that take jobs.'},
      'fresh': {'type': 'boolean', 'description': 'Measure again now instead of using a reading up to 5 s old.'},
      'full': {'type': 'boolean', 'description': 'Whole rows: model identity and files, resources, blockers.'}}, []),
    (t_route, 'route', 'Of several ways to do one thing, in order of preference, the first that can run now; says why each one before it cannot. '
     'Starts nothing.',
     {'ways': {'type': 'array', 'items': {'type': 'object'}, 'description': '[{capability, adapter?, backend?}, ...], the preferred one first.'},
      'allow_mock': WHERE['allow_mock'], 'allow_fixture': WHERE['allow_fixture']}, ['ways']),
    (t_estimate, 'estimate', 'What a task would need (GPU memory, time when the adapter knows) and whether it fits its device\'s budget. Starts nothing.',
     {'capability': {'type': 'string'}, 'task': {'type': 'object', 'description': 'The task as submit would take it.'}, **WHERE}, ['capability']),
    (t_submit, 'submit', 'Start a job. Refused with nothing started when no backend can do it (BACKEND_UNAVAILABLE, UNSUPPORTED_TASK), the device or cost '
     'is not allowed, the task is invalid or does not fit. The same idempotency_key and task again answer with the job already started; a job that '
     'failed is answered again too unless retry is true.',
     {'capability': {'type': 'string'}, 'task': {'type': 'object', 'description': 'The task; its fields are the row\'s `inputs`.'},
      'idempotency_key': {'type': 'string', 'description': 'Names this piece of work. Asking again with it never starts the work twice.'},
      'retry': {'type': 'boolean', 'description': 'When the job under this key ended FAILED or CANCELLED, start the next of its series (key/retry-n).'},
      **WHERE}, ['capability', 'task']),
    (t_status, 'status', 'Where a job is: QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED, RECOVERABLE. Submitted is not succeeded.', JOB, ['job']),
    (t_cancel, 'cancel', 'Stop a job at its producer.', {**JOB, 'reason': {'type': 'string'}}, ['job']),
    (t_result, 'result', 'The receipt of a settled job: every output checked (it exists, with its hash), the model, device, measures and the '
     'producer\'s own record. A job that reported success without its files is FAILED / OUTPUT_MISSING. A MOCK or FIXTURE label means no model ran.',
     JOB, ['job']),
    (t_recover, 'recover', 'The job an idempotency key started and its state, asked of the producers\' own records: for a caller that lost the job id.',
     {'idempotency_key': {'type': 'string'}, 'adapter': WHERE['adapter']}, ['idempotency_key']),
]
HANDLERS = {name: handler for handler, name, _, _, _ in TOOLS}


def invoke(name, args, session):
    if name not in HANDLERS:
        raise WorkerError('INVALID_INPUT', f'unknown tool {name}')
    missing = [r for _, n, _, _, required in TOOLS if n == name for r in required if args.get(r) is None]
    if missing:
        raise WorkerError('INVALID_INPUT', f'{name} needs {", ".join(missing)}')
    return HANDLERS[name](args, session)


def respond(message_id, result=None, error=None):
    body = {'jsonrpc': '2.0', 'id': message_id, **({'error': error} if error else {'result': result})}
    with write_lock:
        sys.stdout.write(json.dumps(body) + '\n')
        sys.stdout.flush()


def handle_call(message_id, params):
    session = (params.get('_meta') or {}).get('ai.opencode/sessionID')
    name, args = params.get('name'), params.get('arguments') or {}
    if name == 'submit' and args.get('idempotency_key') is None and (params.get('_meta') or {}).get('ai.opencode/idempotencyKey'):
        args = {**args, 'idempotency_key': params['_meta']['ai.opencode/idempotencyKey']}
    try:
        respond(message_id, {'content': [{'type': 'text', 'text': json.dumps(invoke(name, args, session), ensure_ascii=False)}]})
    except Exception as error:
        # a refusal is an answer an agent can act on: its code, its reason, and that nothing was started
        respond(message_id, {'isError': True, 'content': [{'type': 'text', 'text': json.dumps({'error': describe(error)}, ensure_ascii=False)}]})


def serve():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method, message_id = message.get('method'), message.get('id')
        if message_id is None:
            continue
        if method == 'initialize':
            respond(message_id, {'protocolVersion': message.get('params', {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}},
                                 'serverInfo': {'name': 'runtime', 'version': VERSION}})
        elif method == 'tools/list':
            respond(message_id, {'tools': [{'name': n, 'description': d, 'inputSchema': {'type': 'object', 'properties': p, 'required': r}} for _, n, d, p, r in TOOLS]})
        elif method == 'ping':
            respond(message_id, {})
        elif method == 'tools/call':
            threading.Thread(target=handle_call, args=(message_id, message.get('params') or {}), daemon=True).start()
        else:
            respond(message_id, error={'code': -32601, 'message': 'method not found'})


def main():
    global registry
    parser = argparse.ArgumentParser()
    parser.add_argument('--workers', default=str(Path.home() / '.config/opencode/workers.json'), help='The worker registry\'s config (opencode.workers/1).')
    parser.add_argument('--call', nargs=2, metavar=('TOOL', 'JSON'))
    a = parser.parse_args()
    registry = Registry(a.workers)
    if a.call:
        try:
            print(json.dumps(invoke(a.call[0], json.loads(a.call[1]), None), ensure_ascii=False))
        except Exception as error:
            print(json.dumps({'error': describe(error)}, ensure_ascii=False))
            sys.exit(3)
    else:
        serve()


if __name__ == '__main__':
    main()
