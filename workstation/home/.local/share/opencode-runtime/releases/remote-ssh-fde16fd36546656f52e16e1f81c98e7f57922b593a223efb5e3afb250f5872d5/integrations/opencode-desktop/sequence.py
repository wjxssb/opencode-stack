"""Bounded symbolic executor. No model, subprocess, shell, retries or replay."""
from __future__ import annotations
import copy, math, time, uuid

MAX_ACTIONS = 6
MAX_DURATION = 15
TARGET_FIELDS = ('ref', 'role', 'name')
SETTERS = ('set_text', 'insert_text', 'set_value')
TOGGLES = ('check box', 'check menu item', 'radio button', 'radio menu item', 'toggle button')
MODALS = ('dialog', 'alert', 'file chooser', 'option pane')

class SequenceError(Exception):
    def __init__(self, code, message):
        super().__init__(message); self.code = code; self.details = {}

def _fail(code, message): raise SequenceError(code, message)

def input_lease_valid(state):
    return bool(state.get('available')) and not state.get('held_input') and state.get('held_input_known') is not False

def input_epoch_changed(state,lease):
    return any(key in lease and state.get(key)!=lease[key] for key in ('input_epoch','input_device_fingerprint'))

def check_condition(observation, condition):
    """Closed, data-only predicates over a fresh observation; never eval UI text."""
    kind = condition['kind']
    if observation.get('truncated', True):
        return False, 'Observation incomplete; postcondition uniqueness is unknown.'
    candidates = [n for n in observation['tree'] if
                  all(n.get(k) == v for k, v in condition.get('target', {}).items())]
    if kind == 'absent':
        return not candidates, 'Target absence checked in complete tree.'
    if len(candidates) != 1:
        return False, 'Condition target is absent or ambiguous.'
    node = candidates[0]
    if kind == 'present': return True, 'Unique target present.'
    if kind == 'text_equals':
        return (node.get('text') is not None and not node.get('text_truncated', True)
                and node['text'] == condition['text']), 'Exact complete text readback.'
    if kind == 'value_equals':
        value = node.get('value')
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and math.isclose(value, condition['value'], rel_tol=1e-9, abs_tol=1e-9)), 'Numeric readback.'
    if kind == 'state':
        return (condition['state'] in node.get('states', [])) == condition.get('present', True), 'Accessible state readback.'
    _fail('INVALID_CONDITION', 'Unknown condition.')

class SequenceExecutor:
    def __init__(self, desktop, clock=time.monotonic):
        self.desktop, self.clock = desktop, clock

    def run(self, args, cancelled):
        d = self.desktop; start = self.clock(); completed = []; steps = args['actions']
        if not 1 <= len(steps) <= MAX_ACTIONS: _fail('PLAN_LIMIT', 'Sequence must contain 1–6 actions.')
        duration = args.get('max_duration_seconds', MAX_DURATION)
        if not 0 < duration <= MAX_DURATION: _fail('PLAN_LIMIT', 'Duration must be at most 15 seconds.')
        sid = args['snapshot_id']; original = d.snapshots.get(sid)
        if not original or self.clock() - original['time'] > 120: _fail('STALE_REFERENCE', 'Observe before submitting a sequence.')
        window_id = original['meta']['window_id']; pins = []
        if d.x is None or not hasattr(d.x, 'interaction_state'):
            _fail('TAKEOVER_GUARD_UNAVAILABLE', 'This platform cannot guard local sequence ownership.')
        lease = d.x.interaction_state()
        if not input_lease_valid(lease):
            _fail('USER_INPUT_ACTIVE', 'No authoritative idle focus lease; sequence did not start.')
        inventory = d.windows(cancelled=cancelled)
        if inventory.get('truncated') or inventory.get('errors'):
            _fail('INCOMPLETE_OBSERVATION', 'Cannot establish window inventory before sequence.')
        initial_windows = {w['window_id'] for w in inventory['windows']}
        aborted = None
        def guard():
            nonlocal aborted
            if cancelled(): aborted = ('CANCELLED', 'Cancelled; remaining actions stopped.')
            elif self.clock() - start >= duration: aborted = ('PLAN_TIMEOUT', 'Local execution deadline reached.')
            else:
                current = d.x.interaction_state()
                if not input_lease_valid(current) or input_epoch_changed(current,lease):
                    aborted = ('USER_INPUT_ACTIVE', 'User input or unavailable ownership guard.')
                elif current.get('active') != lease.get('active'):
                    aborted = ('FOCUS_TAKEOVER', 'Focus changed; never reacquire or replay.')
                elif lease.get('pointer') is not None and current.get('pointer') != lease['pointer']:
                    aborted = ('POINTER_TAKEOVER', 'Pointer changed; remaining actions stopped.')
            return aborted is not None
        def require_guard():
            if guard(): _fail(*aborted)
        # Preflight every action before the first mutation. Pins are internal
        # object identities from the original generation, not role/name guesses.
        for i, step in enumerate(steps):
            require_guard(); action = step['action']
            target = {k: step[k] for k in TARGET_FIELDS if k in step}
            pin = d.backend.pin_target(sid, **target, cancelled=guard) if target else None
            pins.append(pin)
            terminal = action not in (*SETTERS, 'focus', 'focus_target')
            if action == 'activate' and pin:
                info = d.backend.target_info(sid, **target, cancelled=guard)['element']
                condition = step.get('postcondition', {})
                terminal = not (info['role'] in TOGGLES and condition.get('kind') == 'state'
                                and condition.get('state') in ('checked', 'selected')
                                and step.get('semantic_action', 'click') in ('click', 'toggle'))
            if terminal and i != len(steps) - 1:
                _fail('PLAN_BARRIER', 'This action may rebuild UI or have external effects; it must end the sequence.')
            if action not in (*SETTERS, 'focus', 'focus_target') and 'postcondition' not in step:
                _fail('POSTCONDITION_REQUIRED', 'Non-setter actions need an explicit observable postcondition.')
            if action in SETTERS and not pin:
                _fail('TARGET_REQUIRED', 'Setter needs an original observation target.')
        plan_id = uuid.uuid4().hex
        observation = original.get('observation')
        def modal_nodes(obs):
            return {(n.get('role'),n.get('name'),n.get('accessible_id'),n.get('depth'))
                    for n in obs.get('tree',[]) if n.get('role') in MODALS or 'modal' in n.get('states',[])}
        initial_modals=modal_nodes(observation or {})
        if len(steps)>1 and initial_modals:
            _fail('MODAL_BARRIER','An existing modal dialog requires individual planner decisions.')
        for index, step in enumerate(steps):
            dispatched = False
            try:
                require_guard()
                inventory = d.windows(cancelled=guard)
                if inventory.get('truncated') or inventory.get('errors'):
                    _fail('INCOMPLETE_OBSERVATION', 'Cannot verify current window inventory.')
                if {w['window_id'] for w in inventory['windows']} != initial_windows:
                    _fail('WINDOW_SET_CHANGED', 'A window/dialog opened, closed or restarted; return to planner.')
                # Read current state before every step; preserve identities via
                # pins, never reuse an old ordinal or trust old text as a guard.
                observation, _ = d.observe(window_id, cancelled=guard)
                sid = observation['snapshot_id']
                if observation.get('truncated'):
                    _fail('INCOMPLETE_OBSERVATION','Cannot rule out an unobserved dialog before remaining steps.')
                if modal_nodes(observation)!=initial_modals:
                    _fail('MODAL_CHANGED','A nested dialog/alert appeared or changed; return to planner.')
                params = {k: v for k, v in step.items() if k not in ('precondition', 'postcondition')}
                if pins[index]:
                    for k in TARGET_FIELDS: params.pop(k, None)
                    params.update(d.backend.rebind_target(sid, pins[index], cancelled=guard))
                if step.get('precondition'):
                    if observation is None: _fail('PRECONDITION_UNKNOWN', 'Original observation data is unavailable.')
                    ok, reason = check_condition(observation, step['precondition'])
                    if not ok: _fail('PRECONDITION_FAILED', reason)
                if step.get('postcondition') and step['action'] not in (*SETTERS, 'focus', 'focus_target'):
                    already, _ = check_condition(observation, step['postcondition'])
                    if already:
                        _fail('POSTCONDITION_ALREADY_TRUE', 'Non-setter verification must establish a state transition; condition already holds.')
                # All preconditions are checked again immediately before input
                # through Desktop.action/backend methods; guard runs per input.
                params['snapshot_id'] = sid
                before = self.clock(); dispatched = True
                # Focus is the sole intentional lease change. Callback still
                # guards user pointer and cancellation but cannot reject our own
                # verified focus transition as a takeover.
                if params['action'] in ('focus', 'focus_target'):
                    expected_active=d.snapshots[sid]['meta'].get('native_id')
                    if expected_active is None:
                        _fail('TAKEOVER_GUARD_UNAVAILABLE','Cannot bind the intended focus transition to native identity.')
                    focus_seen=[str(lease.get('active'))==str(expected_active)]
                    def focus_cancel():
                        nonlocal aborted
                        if cancelled():aborted=('CANCELLED','Cancelled during focus.')
                        elif self.clock()-start>=duration:aborted=('PLAN_TIMEOUT','Deadline during focus.')
                        else:
                            now=d.x.interaction_state()
                            if not input_lease_valid(now) or input_epoch_changed(now,lease):
                                aborted=('USER_INPUT_ACTIVE','User input during focus transition.')
                            elif lease.get('pointer') is not None and now.get('pointer')!=lease['pointer']:
                                aborted=('POINTER_TAKEOVER','Pointer changed during focus transition.')
                            elif str(now.get('active'))==str(expected_active):focus_seen[0]=True
                            elif focus_seen[0] or now.get('active')!=lease.get('active'):
                                aborted=('FOCUS_TAKEOVER','Unexpected focus transition; do not reacquire.')
                        return aborted is not None
                    result, _ = d.action(params, focus_cancel)
                    if focus_cancel():_fail(*aborted)
                    if result.get('action_result', {}).get('status') == 'verified':
                        now = d.x.interaction_state()
                        if str(now.get('active'))!=str(expected_active):
                            _fail('FOCUS_TAKEOVER','Intended window does not own focus after dispatch.')
                        if not input_lease_valid(now) or input_epoch_changed(now,lease):
                            _fail('USER_INPUT_ACTIVE','User input changed while confirming focus.')
                        if lease.get('pointer') is not None and now.get('pointer')!=lease['pointer']:
                            _fail('POINTER_TAKEOVER','Pointer changed while confirming focus.')
                        # Only the explicit focus destination may change. Never
                        # adopt an input/pointer lease read after the transition.
                        lease = dict(lease,active=now['active'])
                else:
                    result, _ = d.action(params, guard)
                observation = result.get('observation')
                outcome = result.get('action_result', {})
                if aborted: _fail(*aborted)
                if not observation or outcome.get('status') in ('unknown', 'partial', 'failed', 'cancelled'):
                    _fail('ACTION_UNVERIFIED', 'Action outcome is partial or unknown; inspect state before continuing.')
                if step.get('postcondition'):
                    ok, reason = check_condition(observation, step['postcondition'])
                else:
                    ok, reason = outcome.get('status') == 'verified', 'Native setter/focus readback.'
                if not ok: _fail('POSTCONDITION_FAILED', reason)
                require_guard()
                completed.append({'index': index, 'action': step['action'], 'status': 'verified',
                                  'verification': reason, 'elapsed_ms': round((self.clock()-before)*1000, 2),
                                  'generation': observation.get('generation'),
                                  'snapshot_id': observation['snapshot_id']})
                sid = observation['snapshot_id']
            except Exception as error:
                # Refuse reusing either the original or partially consumed plan.
                d.snapshots.pop(args['snapshot_id'], None)
                return {'plan_id': plan_id, 'status': 'partial' if completed or dispatched else 'stopped',
                        'completed_actions': completed, 'failed_action': {'index': index, 'action': step['action'],
                        'dispatched': dispatched, 'code': getattr(error, 'code', type(error).__name__), 'reason': str(error)},
                        'remaining_actions': list(range(index+1, len(steps))), 'observation': observation,
                        'observation_current': not dispatched,
                        'replay': False, 'model_calls': 0, 'elapsed_ms': round((self.clock()-start)*1000, 2)}, []
        return {'plan_id': plan_id, 'status': 'verified', 'completed_actions': completed,
                'failed_action': None, 'remaining_actions': [], 'observation': observation,
                'replay': False, 'model_calls': 0, 'elapsed_ms': round((self.clock()-start)*1000, 2)}, []
