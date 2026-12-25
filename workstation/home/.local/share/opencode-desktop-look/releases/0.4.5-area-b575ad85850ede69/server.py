#!/usr/bin/env python3
"""desktop: two MCP tools on stdio. `look` (the host names it desktop_look): what is on the user's own screen, view only. `act` (desktop_act): one step with
their mouse and keyboard, after they said yes to that application, and then a look at what came of it. See README.md.
   server.py            the server
   server.py --check    what stands against looking now, in numbers only"""
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from act import Actor, StopReader           # noqa: E402
from look import Looker                     # noqa: E402
from pictures import for_model             # noqa: E402
from private import chinese                 # noqa: E402
from screen import Refused                  # noqa: E402

VERSION = '0.4.5'
PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
SECONDS = 85                # a call that takes longer hangs (the host gives up at 90): it is answered, and the server ends; the next call starts a new one
THINKING = 600              # how long a question to the user stays open (that time does not count)
LOOK = (
    "See the user's OWN desktop as it is on their screen right now, the real one, not your browser or sandbox. View only: it never clicks, types or changes anything (desktop_act does). "
    'Use it whenever something you did, or were asked about, shows there: top bar, tray, dock, notifications, theme, wallpaper, window placement, an application window, '
    'the terminal you are shown in, a sidebar or TUI layout you built. '
    'Close the loop yourself: look before the change, change it, then look again with compare=<that look> (until="still" while it redraws), and say what you saw. '
    'Never ask the user to check what you can look at; settings, D-Bus values and exit codes do not prove what is drawn. '
    'A bar, a window or a region comes at its own pixels or larger; a big screen or window as one overview, with screen pixels on its rulers and the numbered parts that can be operated (p1, p2 …). '
    'Its sharp parts only when you need them: area=[left, top, right, bottom], 0-1000 across and down the last picture as you see it, or region="p12" one place at full size, zoom="C2" a cell, detail=true all of them (many pictures). '
    'Look at the smallest thing that answers the question (top_bar, a window, a region); what you cannot read, look at closer (area, zoom), do not guess. The mouse pointer is not in the pictures. '
    'The user may be asked first; if they decline, say that it was not checked by eye. Something only they can open (a menu, a panel): ask them to open it and call with until="change".')
SCHEMA = {'type': 'object', 'additionalProperties': False, 'properties': {
    'target': {'type': 'string', 'enum': ['screen', 'top_bar', 'dock', 'window', 'region', 'windows'], 'description': 'What to look at. Default: the whole screen. "windows" lists the open windows without a picture.'},
    'window': {'type': 'string', 'description': 'For a window: part of its application name or title, or its 0x… id. Left out: the focused one. Its picture is whole even where other windows cover it (the answer says how much lies behind others).'},
    'region': {'anyOf': [{'type': 'array', 'items': {'type': 'number'}, 'minItems': 4, 'maxItems': 4}, {'type': 'string'}], 'description': '[x, y, width, height] in screen pixels, or a part a look numbered ("p12", with the words around it): that place at full size, a small one enlarged.'},
    'monitor': {'type': 'string', 'description': 'With several monitors: 1, 2, … from the left, its name, primary (the default) or all.'},
    'compare': {'type': 'string', 'description': 'An earlier look (L3) of the same target: what changed since, with before and after. Alone, it looks at the same target again.'},
    'zoom': {'type': 'string', 'description': 'A cell of an earlier look by the letters and numbers around its pictures ("C2"; "3:C2" in part 3; "B1:D2" a block): that part of that very picture at full size.'},
    'area': {'type': 'array', 'items': {'type': 'number', 'minimum': 0, 'maximum': 1000}, 'minItems': 4, 'maxItems': 4, 'description': 'Look closer: [left, top, right, bottom], each 0-1000 across or down the picture of an earlier look as you see it: that part of that very picture at full size.'},
    'look': {'type': 'string', 'description': 'With area, zoom, or region="p12": which look; the last one when left out.'},
    'detail': {'anyOf': [{'type': 'boolean'}, {'type': 'string', 'enum': ['overview', 'full']}], 'description': 'true (or "full"): a picture too large for one comes with all its sharp parts at full size too (six more for a 4K screen; slow, large). Left out: the overview alone.'},
    'until': {'type': 'string', 'enum': ['now', 'still', 'change'], 'description': '"still": when nothing moves any more. "change": when something has changed (since compare, or since the call), then stands still.'},
    'wait_s': {'type': 'number', 'minimum': 0, 'maximum': 60, 'description': 'How long to wait at most (before looking, or for until).'},
    'text': {'type': 'boolean', 'description': 'false: without the accessibility text of a window, the top bar or the dock, and without the numbered parts of the screen.'},
    'vision_check': {'type': 'string', 'description': 'A look ("L3", or "last"): a TEST COPY of the picture it sent with random digits in a corner, to read back with vision_verify. Measures what you can really read at that scale; acting by sight on a reduced picture needs it (or a zoom).'},
    'vision_verify': {'type': 'string', 'description': 'The canary id vision_check gave (vc_…), with readings.'},
    'readings': {'type': 'string', 'description': 'With vision_verify: what you read, "A=1234 B=5678 … G=?" (? for a group you cannot read; never a guess). One answer per check.'},
    'why': {'type': 'string', 'description': 'What you want to see, in a few words.'}}}
ACT = (
    "Operate the user's OWN desktop with their mouse and keyboard, one step per call; after it, it looks by itself and shows what changed, before and after. "
    'Only for what has to happen on their own desktop, or when they ask for it there; everything else belongs in your own browser (web) and sandbox, in the background. '
    'An application is started with action="open" and its name. For the rest: first desktop_look; then name the place by a part it numbered (at="p12"), by a name ("保存"), by a cell of its picture (at="C2", "3:C2"; a large cell is shown to you larger first), '
    'or by [x, y] off the screen-pixel rulers of its picture, with look= (a region look is the precise one; off a reduced picture the place comes back larger, nothing done). '
    'Read the answer before the next step: was it what you wanted? If not, stop and say so. The user is asked once per application and can stop it by touching the mouse or keyboard: then do nothing more until they want it. '
    'Every application the user has can be operated (their browser, chat apps, the Claude app, editors, games), after they are asked once for it. Never operated: terminals and OpenCode itself, a terminal inside another window, windows of passwords, private pages, password fields and system dialogs (use your own tools for commands and files). '
    'Games in full screen: keys can be held (key="w", hold_s=2 drives forward for 2 s) and a game controller worked (action="pad", pad=["rt", "lstick:0,-1"], hold_s=2); a step takes seconds, so play what waits for you (menus, turn-based), not reflexes. '
    'Before anything that cannot be taken back (sending, buying, deleting, publishing, logging out), ask the user with your question tool.')
DO = {'type': 'object', 'additionalProperties': False, 'required': ['action'], 'properties': {
    'action': {'type': 'string', 'enum': ['click', 'double_click', 'right_click', 'middle_click', 'hover', 'drag', 'scroll', 'type', 'key', 'pad', 'open', 'focus'], 'description': 'One step. "open" starts an application, "focus" brings a window to the front, "pad" works a game controller.'},
    'pad': {'type': 'array', 'items': {'type': 'string'}, 'description': 'For pad: controls pressed together on a virtual Xbox controller: "a" "b" "x" "y" "lb" "rb" "lt" "rt" "start" "back" "guide" "ls" "rs", d-pad "up" "down" "left" "right", sticks "lstick:x,y" "rstick:x,y" (-1..1, up is y -1); held hold_s seconds (0.1), then let go.'},
    'at': {'description': 'Where: a part a look numbered ("p12"), its name, a cell of a look ("C2", "3:C2", a bar\'s "3:D"), or [x, y] in screen pixels. For type and key: clicked first; left out, what has the keyboard.', 'anyOf': [{'type': 'string'}, {'type': 'array', 'items': {'type': 'number'}, 'minItems': 2, 'maxItems': 2}]},
    'to': {'description': 'For drag: where to, in the same way.', 'anyOf': [{'type': 'string'}, {'type': 'array', 'items': {'type': 'number'}, 'minItems': 2, 'maxItems': 2}]},
    'look': {'type': 'string', 'description': 'Which look the part, the cell or the [x, y] was read from; left out: the last one (for [x, y], the last one that shows that point).'},
    'text': {'type': 'string', 'description': 'For type: what to type. Never a password.'},
    'enter': {'type': 'boolean', 'description': 'For type: then press Return.'},
    'key': {'type': 'string', 'description': 'For key: "Return", "Escape", "ctrl+s", "alt+Left", "super" (the overview).'},
    'amount': {'type': 'number', 'description': 'For scroll: notches, down positive. For key: how often.'},
    'hold': {'type': 'string', 'description': 'For a click: keys held meanwhile ("ctrl", "shift").'},
    'hold_s': {'type': 'number', 'minimum': 0, 'maximum': 10, 'description': 'For key and pad: how many seconds the keys or controls are held down (games: hold W to drive); for key with amount, at most 30 s in all.'},
    'app': {'type': 'string', 'description': 'For open: the application\'s name or desktop id.'},
    'window': {'type': 'string', 'description': 'For type, key and focus: which window (part of its name or title, or 0x… id; "desktop" for the desktop itself).'},
    'sure': {'type': 'boolean', 'description': 'What you mean fills the whole large cell: click its middle.'},
    'settle_s': {'type': 'number', 'minimum': 0.2, 'maximum': 15, 'description': 'How long to wait at most until it stands still (2.5).'},
    'why': {'type': 'string', 'description': 'What this step is for, in a few words; the user reads it.'}}}
TOOLS = [{'name': 'look', 'title': "Look at the user's desktop", 'description': LOOK, 'inputSchema': SCHEMA,
          'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}},
         {'name': 'act', 'title': "Operate the user's desktop", 'description': ACT, 'inputSchema': DO,
          'annotations': {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False, 'openWorldHint': True}}]

out_lock, running, acting, questions, client = threading.Lock(), {}, set(), {}, {'elicitation': False}


def send(message):
    with out_lock:
        # Escaped: a window's title may hold half of a surrogate pair, which no encoding writes.
        sys.stdout.write(json.dumps({'jsonrpc': '2.0', **message}) + '\n')
        sys.stdout.flush()


def failed(text):
    return {'content': [{'type': 'text', 'text': text}], 'isError': True}


class Clock:
    """The time of one call. What the user takes to think about a question does not count."""

    def __init__(self):
        self.end = time.monotonic() + SECONDS

    def __enter__(self):
        self.began = time.monotonic()
        self.end += 1e9
        return self

    def __exit__(self, *_):
        self.end += time.monotonic() - self.began - 1e9


def question(session, message, choices, args, cancelled, progress):
    """Asks the user, in the session that calls. The value chosen, 'no' when they decline, None when they cannot be asked."""
    if not client['elicitation']:
        return None
    n = f'ask-{len(questions) + 1}-{time.monotonic_ns()}'
    answered = threading.Event()
    questions[n] = {'event': answered, 'answer': None}
    send({'id': n, 'method': 'elicitation/create', 'params': {'message': message, 'requestedSchema': {'type': 'object', 'required': ['answer'], 'properties': {
        'answer': {'type': 'string', 'title': '选一个' if chinese() else 'Choose', 'oneOf': [{'const': value, 'title': title} for value, title in choices], 'default': 'no'}}},
        **({'_meta': {'ai.opencode/sessionID': session}} if session else {})}})
    end, told = time.monotonic() + THINKING, time.monotonic()
    with args_clock(args):
        while not answered.wait(0.2):
            if cancelled() or time.monotonic() > end:
                send({'method': 'notifications/cancelled', 'params': {'requestId': n, 'reason': 'no longer needed'}})
                questions.pop(n, None)
                raise Refused('CANCELLED' if cancelled() else 'NO_ANSWER', 'Stopped before anything was done.' if cancelled() else 'The user did not answer. Nothing was done.')
            if time.monotonic() - told > 5:
                told = time.monotonic()
                progress('waiting for the user\'s answer')
    answer = questions.pop(n)['answer']
    if isinstance(answer, dict) and answer.get('action') == 'none':
        return None             # the client could not show it: that is no "no"
    if not isinstance(answer, dict) or answer.get('action') != 'accept':
        return 'no'
    value = answer.get('content', {}).get('answer') if isinstance(answer.get('content'), dict) else None
    return value if value in [v for v, _ in choices] else 'no'


_clocks = threading.local()


def args_clock(_):
    return getattr(_clocks, 'now', None) or Clock()


looker = Looker(question)
actor = Actor(looker, question)
reader = StopReader()


def answer(name, args, stop, token, session):
    count = [0]

    def progress(text):
        if token is not None:
            count[0] += 1
            send({'method': 'notifications/progress', 'params': {'progressToken': token, 'progress': count[0], 'message': text}})

    why = args.get('why') if isinstance(args, dict) else None
    try:
        got = looker.call(args, stop.is_set, progress, session) if name == 'look' else actor.call(args, session, stop.is_set, progress)
    except Refused as refused:
        # The leading code is how Core tells a refusal from a crash (core/src/tool/failure.ts).
        return failed(f'{refused.code}: {refused.message}')
    except Exception as failure:
        print(traceback.format_exc(), file=sys.stderr, flush=True)
        return failed(f'{name.upper()}_FAILED: {type(failure).__name__}: {str(failure)[:300]}. ' + ('Nothing was changed.' if name == 'look' else 'Look at what is there now before anything else.'))
    once = {'_meta': {'ai.opencode/role': 'ephemeral'}} if got.get('ephemeral') else {}      # a test copy: shown once, never kept (Core 5.119)
    return {'content': [{'type': 'text', 'text': got['text']}, *({'type': 'image', 'mimeType': mime, 'data': data, **once} for mime, data in got['pictures'])],
            **({'_meta': {'why': {'intent': why[:400]}}} if isinstance(why, str) and why.strip() else {})}


def hung(request):
    """Something on the desktop does not answer (a frozen X server, a stopped client that holds it): this process cannot be used any more."""
    for one in [request, *(r for r in list(running) if r != request)]:
        send({'id': one, 'result': failed(f'ACT_TIMEOUT: it took longer than {SECONDS} s; the mouse and the keyboard were let go. What was done until then is not known: look first what is there now.' if one in acting else
                                          f'LOOK_TIMEOUT: the desktop did not answer within {SECONDS} s; nothing was captured. Try again, or say that it was not checked by eye.')})
    reader.withdraw()
    os._exit(3)


def call(request, params, stop):
    clock = _clocks.now = Clock()
    over = threading.Event()

    def late():
        while not over.wait(0.25):
            if time.monotonic() > clock.end:
                hung(request)
    threading.Thread(target=late, daemon=True).start()
    try:
        name = params.get('name')
        if name not in ('look', 'act'):
            return send({'id': request, 'error': {'code': -32602, 'message': f"Unknown tool: {params.get('name')}"}})
        if name == 'act':
            acting.add(request)
        meta = params.get('_meta')
        meta = meta if isinstance(meta, dict) else {}
        session = meta.get('ai.opencode/sessionID')
        args = params.get('arguments') or {}
        if isinstance(args, dict):          # what the host says, never what the caller writes into its arguments
            args = {k: v for k, v in args.items() if not k.startswith('_')}
        vision = meta.get('ai.opencode/vision')
        if isinstance(args, dict) and isinstance(vision, dict):
            # the calling model's image limits (Core 5.118+): how much the host reduces a picture is part of what the model saw
            args = {**args, '_vision': {k: vision[k] for k in ('maxSide', 'maxPixels') if isinstance(vision.get(k), (int, float))}}
        for_model(vision if isinstance(vision, dict) else None)
        result = answer(name, args, stop, meta.get('progressToken'), session if isinstance(session, str) else '')
        if not stop.is_set():
            send({'id': request, 'result': result})
    finally:
        over.set()
        acting.discard(request)
        running.pop(request, None)


def handle(message):
    method, request, params = message.get('method'), message.get('id'), message.get('params')
    if method is None and isinstance(request, str) and request in questions:
        questions[request]['answer'] = message.get('result') if 'error' not in message else {'action': 'none'}
        questions[request]['event'].set()
        return
    if method is None:
        return              # an answer to nothing that is asked any more
    if isinstance(request, (dict, list)) or not isinstance(params, (dict, type(None))):
        if request is not None:
            send({'id': None if isinstance(request, (dict, list)) else request, 'error': {'code': -32600, 'message': 'Invalid request'}})
        return
    params = params or {}
    if method == 'initialize':
        asked, offers = params.get('protocolVersion'), params.get('capabilities')
        client['elicitation'] = isinstance(offers, dict) and 'elicitation' in offers
        send({'id': request, 'result': {'protocolVersion': asked if asked in PROTOCOLS else PROTOCOLS[1], 'capabilities': {'tools': {'listChanged': False}}, 'serverInfo': {'name': 'desktop', 'version': VERSION}}})
    elif method == 'tools/list':
        send({'id': request, 'result': {'tools': TOOLS}})
    elif method == 'tools/call':
        if request is None:
            return          # a call nobody waits for
        running[request] = stop = threading.Event()
        threading.Thread(target=call, args=(request, params, stop), daemon=True).start()
    elif method == 'notifications/cancelled':
        stop = running.get(params.get('requestId')) if not isinstance(params.get('requestId'), (dict, list)) else None
        if stop:
            stop.set()
    elif method == 'ping':
        send({'id': request, 'result': {}})
    elif request is not None:
        send({'id': request, 'error': {'code': -32601, 'message': f'Method not found: {method}'}})


def main():
    # What a library prints must not get into the protocol.
    real = os.fdopen(os.dup(1), 'w', encoding='ascii', newline='\n')
    os.dup2(2, 1)
    sys.stdout = real
    # 停止 on the 「整个桌面」 card is read by this process (act.card_stop) from now on: said where the card looks.
    try:
        reader.register()
    except OSError as failure:
        print(f'stop-reader not written: {failure}', file=sys.stderr, flush=True)
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):          # also bytes that are no UTF-8
            send({'id': None, 'error': {'code': -32700, 'message': 'Parse error'}})
            continue
        for one in message if isinstance(message, list) else [message]:
            if isinstance(one, dict):
                handle(one)
            else:
                send({'id': None, 'error': {'code': -32600, 'message': 'Invalid request'}})


if __name__ == '__main__':
    if sys.argv[1:] == ['--check']:
        try:
            print(json.dumps(looker.check()))
        except Refused as refused:
            print(json.dumps({'refused': refused.code, 'why': refused.message}))
        sys.exit()
    try:
        main()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        # The host is gone: whatever waits or holds a key lets go, then this process ends; it reads no 停止 any more.
        for stop in list(running.values()):
            stop.set()
        end = time.monotonic() + 1.5
        while running and time.monotonic() < end:
            time.sleep(0.05)
        reader.withdraw()
        os._exit(0)
