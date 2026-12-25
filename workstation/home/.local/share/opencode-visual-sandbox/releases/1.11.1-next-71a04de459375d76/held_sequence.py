"""Run observed gesture segments on the same bounded private lease as a held menu button."""
from contextlib import nullcontext
import json
import secrets
import select
import sys
import time

from Xlib.ext import xinput, xtest

import cu_step
import gesture_sequence as native
import held_pointer
from pointer_gesture import Changed


class RecordingPointer(native.CompositePointer):
    def __init__(self, number, emit):
        super().__init__(number)
        self.emit = emit

    def confirmed(self, kind, code, pressed):
        super().confirmed(kind, code, pressed)
        if kind == 'key' or code in (1, 2, 3):
            self.emit(held_pointer.packet('transition', kind=kind, code=code, pressed=pressed))


class SequenceWorker(held_pointer.Held):
    """No application-specific controls. Parent authorizes and maps each event before the worker receives it."""
    def __init__(self, config, emit):
        self.config = config
        self.deadline = time.monotonic() + config['lifetime'] / 1000
        self.hand = RecordingPointer(config['display'], emit)
        self.count = 0
        self.parent_channel = select.poll()
        self.parent_channel.register(sys.stdin.fileno(), select.POLLHUP | select.POLLERR | select.POLLNVAL)
        self.stopping = lambda: False

    def authorized(self):
        if self.stopping() or self.parent_channel.poll(0):
            raise Changed('channel_closed')
        super().authorized()

    def status(self):
        return held_pointer.packet('held', owner=list(self.hand.owner), position=self.hand.position,
            held_keys=any(k == 'key' for k, _ in self.hand.held),
            held_buttons=self.hand.drag_button_owned(), receipt=dict(self.hand.receipt),
            expires_in_ms=max(0,round((self.deadline-time.monotonic())*1000)))

    def start(self):
        self.authorized()
        with self.hand.locked():
            self.hand.initialize()
            if self.hand.owner != tuple(self.config['window']):
                raise Changed('observed_focus_changed')
        return self.status()

    def command(self, message):
        self.check()
        phase = message['phase']
        if phase == 'prepare':
            with self.hand.locked():
                self.check()
                self.hand.prepare(message['events'])
        elif phase == 'event':
            if self.count >= 96:
                raise Changed('gesture_event_limit_reached')
            self.hand.execute([message['event']], self.authorized, lambda _e,_i: None, lambda _e,_i: None)
            self.count += 1
            self.hand.receipt['events_completed'] = self.count
        elif phase == 'end':
            if self.hand.held:
                raise Changed('explicit_releases_required')
            return held_pointer.packet('ended', reason='released', release_confirmed=True,
                                       effect='UNKNOWN', receipt=dict(self.hand.receipt))
        elif phase != 'status':
            raise Changed('unknown_gesture_phase')
        self.check()
        return self.status()

    def finish(self, reason):
        partial = self.hand.receipt['input_dispatched']
        confirmed = False
        try:
            self.hand.cleanup()
            confirmed = True
        except Exception:
            pass
        finally:
            self.hand.display.close()
        return held_pointer.packet('ended', reason=reason, release_confirmed=confirmed, effect='UNKNOWN',
                                   input_dispatched=partial, receipt=dict(self.hand.receipt))


def lost_sequence(lease):
    """Retire only confirmed downs whose full independently observed transition sequence still matches."""
    witness = lease.witness
    released = []
    try:
        with witness.locked():
            seen = {}
            for code, evtype, flags in witness.raw.drain():
                if evtype not in native.RAW:            # the mouse's way
                    continue
                kind, pressed = native.RAW[evtype]
                if not (kind == 'key' and pressed and flags & xinput.KeyRepeat):
                    seen.setdefault((kind, code), []).append(pressed)
            keymap = witness.display.query_keymap()
            pointer = witness.root.query_pointer()
            for (kind, code), sequence in reversed(list(lease.sequence_ownership.items())):
                down = bool(keymap[code // 8] & (1 << (code % 8))) if kind == 'key' else bool(pointer.mask & witness.mask[code-1])
                if down and sequence[-1] and seen.get((kind, code)) == sequence:
                    xtest.fake_input(witness.display, native.NATIVE[kind,False], code)
                    witness.display.sync()
                    if any(item[0] == code and native.RAW[item[1]] == (kind,False) for item in witness.raw.drain()):
                        released.append((kind,code))
    except Exception:
        pass
    try:
        cu_step.Task(lease.owner).checkpoint('held_gesture_ended', reference=lease.token[-12:], reason='worker_unavailable', confirmed_releases=len(released), effect='UNKNOWN')
    except OSError:
        pass
    return held_pointer.packet('ended', reason='worker_unavailable', effect='UNKNOWN', input_dispatched='UNKNOWN',
                               confirmed_cleanup_releases=len(released), release_confirmed=False)


class RemoteHand:
    """The existing permission and document checks remain on the caller's thread."""
    def __init__(self, lease, ready):
        self.lease = lease
        self.owner = tuple(ready['owner'])
        self.receipt = dict(ready['receipt'])
        self.status = ready
        self.keys = []
        self.buttons = {}
        self.position = None

    def ask(self, phase, **fields):
        result = self.lease.request({'phase':phase, **fields}, timeout=5)
        if isinstance(result.get('receipt'), dict):
            self.receipt.update(result['receipt'])
        if result.get('state') != 'held' and not (phase == 'end' and result.get('reason') == 'released'):
            raise Changed(result.get('reason', 'The held gesture ended.'))
        self.status = result
        return result

    def locked(self):
        # The worker owns the private X connection. Its status/prepare/event handlers take the X server grab.
        return nullcontext()

    def initialize(self):
        self.check()

    def check(self):
        self.ask('status')

    def prepare(self, plan):
        self.ask('prepare', events=plan)

    def execute(self, plan, authorize, validate, completed):
        for i,e in enumerate(plan):
            authorize()
            validate(e,i)
            self.ask('event', event=e)
            if e['op']=='key_down': self.keys.append(e['key'])
            if e['op']=='key_up': self.keys.remove(e['key'])
            if e['op']=='move': self.position = (e['x'],e['y'])
            if e['op']=='button_down': self.buttons[e['button']] = self.position
            if e['op']=='button_up': self.buttons.pop(e['button'])
            completed(e,i)

    def hold_picture(self, s, box, options, note):
        self.check()
        captured = s.see(box, detail=True)
        scene = captured.info.get("detail_scene")
        if captured.info.get('gesture_owner') != (self.lease.epoch, *self.owner):
            raise Changed('The focus changed before the held image could be bound.')
        image, view = s.image_view(captured, options, box)
        self.check()
        if not self.status['held_keys'] and not self.status['held_buttons']:
            raise Changed('All keys and buttons have already been released.')
        self.lease.view = view['view_id']
        self.lease.observation = secrets.token_hex(16)
        receipt = {'id':self.lease.token,'sandbox':box.id,'observation':self.lease.observation,
                   'held_keys':self.status['held_keys'],'held_buttons':self.status['held_buttons']}
        context = captured.info.get('window_context', ())
        note.update(sandbox_id=box.id, image=view, state='held', gesture_id=receipt['id'],
                    focus={'active_client':self.owner[0],'keyboard_focus':self.owner[1],
                           'visible_managed_clients':[w[0] for w in context if len(w)==9 and w[8]==2],
                           'root_overlay_rectangles':scene['overlays'] if scene else None},
                    gesture_observation=receipt['observation'], view_id=view['view_id'],
                    held_keys=list(self.keys), held_buttons=list(self.buttons),
                    expires_in_ms=self.status['expires_in_ms'],
                    next='Use these three identifiers in one gesture to continue, observe again, release or cancel. The pictured input remains held until its fixed deadline.')
        box.after_image,box.after_view=captured,view
        self.lease.attestation=receipt
        s.cu_step.Task(self.lease.owner).checkpoint('held_gesture_observed', sandbox=box.id, reference=self.lease.token[-12:], held_keys=receipt['held_keys'], held_buttons=receipt['held_buttons'])
        return [{'type':'text','text':json.dumps(note)},image]


def unpack(s, box, step, epoch):
    """Authenticate a continuation before accepting any key names, buttons or coordinates."""
    events = step.get('events')
    if not isinstance(events,list) or not 1 <= len(events) <= 48:
        raise s.ToolError('INVALID_ARGUMENT', 'Supply 1 to 48 gesture events.')
    observe = events[-1] == {'op':'observe'}
    cancel = events == [{'op':'cancel'}]
    plan = events[:-1] if observe else [] if cancel else events
    if any(isinstance(x,dict) and x.get('op') in ('observe','cancel') for x in plan):
        raise s.ToolError('INVALID_ARGUMENT','observe must end the segment. cancel is a separate single event.')
    resume = 'gesture_id' in step or 'gesture_observation' in step
    hold = getattr(box,'held_pointer',None)
    if resume:
        if (not hold or getattr(hold,'mode','pointer') != 'sequence' or hold.owner != s.caller()
                or hold.token != step.get('gesture_id') or not hold.observation
                or hold.observation != step.get('gesture_observation') or hold.view != step['view_id']):
            raise s.ToolError('UNKNOWN_GESTURE','Use the identifiers from the latest held image for this sandbox and session.')
        if 'hold_timeout_ms' in step:
            raise s.ToolError('INVALID_ARGUMENT','The original gesture deadline remains in effect.')
        if hold.final is not None or hold.epoch != epoch:
            hold.close('control_changed')
            final = hold.final or {}
            err = s.ToolError('GESTURE_ENDED', 'The held input ended: ' + str(final.get('reason','control_changed')) + '. Inspect the current application.')
            err.receipt = {'phase':'PRE_INPUT','input_dispatched':False,'prior_cleanup_confirmed':final.get('release_confirmed',False),'replay_safe':False}
            raise err
        if cancel and set(step) - {'do','gesture_id','gesture_observation','view_id','events','intent'}:
            raise s.ToolError('INVALID_ARGUMENT','Cancel has no requested input or document effect.')
        if not s.PRIVATE_ONLY or box.owner != s.caller():
            raise s.ToolError('NOT_YOUR_SANDBOX','Only the original private owner can continue a gesture.')
        remote = hold.remote
    else:
        if cancel or ('hold_timeout_ms' in step and not observe):
            raise s.ToolError('INVALID_ARGUMENT','Cancel needs a current held gesture. Set its deadline at the first observe.')
        if hold and hold.final is None:
            raise s.ToolError('HOLD_ACTIVE','Use the active gesture identifiers before starting new input.')
        remote = None
    initial = [('key',k) for k in remote.keys] + [('button',b) for b in remote.buttons] if remote else []
    try:
        compiled = native.compile_events(plan,s.xkey,initial=initial,positioned=bool(remote and remote.position),allow_held=observe) if plan else []
    except ValueError as exc:
        raise s.ToolError('INVALID_ARGUMENT',str(exc)) from exc
    if not observe and not resume:
        return compiled, None, False, False
    if not resume:
        if not s.PRIVATE_ONLY or box.owner != s.caller():
            raise s.ToolError('NOT_YOUR_SANDBOX','Only the owning session may hold its private input across observations.')
        ttl = step.get('hold_timeout_ms',15000)
        if type(ttl) is not int or not 500 <= ttl <= 30000:
            raise s.ToolError('INVALID_ARGUMENT','hold_timeout_ms must be 500 to 30000.')
        starts={v for v in getattr(box,'held_start_views',()) if v in getattr(box,'views',{})}
        if step['view_id'] in starts:
            raise s.ToolError('HOLD_ALREADY_SENT','A held gesture was already started from this image. Inspect the current state.')
        window=s.drag_pointer(box)['window']
        hold=held_pointer.Lease(box,s.caller(),epoch,step['view_id'],None,ttl,window,mode='sequence')
        box.held_pointer=hold
        ready=hold.request()
        if ready.get('state') != 'held':
            raise s.ToolError('GESTURE_INTERRUPTED',ready.get('reason','The private input owner could not be established.'))
        box.held_start_views = starts | {step['view_id']}
        remote=hold.remote=RemoteHand(hold,ready)
    return compiled, remote, observe, cancel


def cancel(s, box, remote, options):
    remote.lease.observation=None
    out=remote.lease.request({'phase':'cancel','reason':'cancelled'})
    receipt={**out.get('receipt',{}),'cleanup_release_confirmed':out.get('release_confirmed',False),'replay_safe':False}
    s.cu_step.Task(remote.lease.owner).checkpoint('held_gesture_cancelled',sandbox=box.id,reference=remote.lease.token[-12:])
    return [{'type':'text','text':json.dumps({'sandbox_id':box.id,'state':out['state'],'reason':out.get('reason'),
            'gesture_receipt':receipt,'action_receipt':receipt,'effect':'UNKNOWN','goal_state_verified':False})}]
