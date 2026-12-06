"""Validate one visual proposal; never infer, execute, focus, or read the desktop.

The caller owns image delivery and must supply its CURRENT server-held context.
A valid proposal is not an authorization or a verified application outcome.
"""
from __future__ import annotations
import hashlib
import json
import math
from typing import Any, Protocol

ACTIONS = ('click', 'drag', 'scroll', 'key', 'type_keys')
FALLBACK_REASONS = ('no_semantics', 'opaque', 'incomplete', 'ambiguous')
COORDINATE_UNITS = ('image_pixels', 'normalized_0_1', 'normalized_0_1000', 'none')
S = {'type': 'string'}
N = {'type': 'number'}
def obj(properties, required):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}

_POINTER = {'x': N, 'y': N}
_BUTTON = {'type': 'string', 'enum': ['left', 'right', 'middle']}
ACTION_ARGUMENT_SCHEMAS = {
    'click': obj(dict(_POINTER, mouse_button=_BUTTON, click_count={'type': 'integer', 'minimum': 1, 'maximum': 3}), ('x', 'y')),
    'drag': obj(dict(_POINTER, to_x=N, to_y=N, mouse_button=_BUTTON), ('x', 'y', 'to_x', 'to_y')),
    'scroll': obj(dict(_POINTER, direction={'type': 'string', 'enum': ['up', 'down', 'left', 'right']}, amount={'type': 'integer', 'minimum': 1, 'maximum': 10}), ('x', 'y', 'direction')),
    'key': obj({'key': {'type': 'string', 'minLength': 1, 'maxLength': 80}}, ('key',)),
    'type_keys': obj({'text': {'type': 'string', 'maxLength': 4096}}, ('text',)),
}
_BINDING = {'context_id': S, 'image_id': S, 'generation': {'type': 'integer', 'minimum': 0}, 'window_id': S,
            'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1}}
GROUNDING_PROPOSAL_SCHEMA = obj(dict(_BINDING,
    action={'type': 'string', 'enum': list(ACTIONS)},
    coordinate_units={'type': 'string', 'enum': list(COORDINATE_UNITS),
        'description':'click/drag/scroll require image_pixels, normalized_0_1 or normalized_0_1000; key/type_keys require none.'},
    args={'type': 'object'}, target_description={'type': 'string', 'maxLength': 400}),
    (*_BINDING, 'action', 'coordinate_units', 'args'))
# OpenCode's function-signature renderer reads top-level properties but omits
# conditional allOf branches. Publish the bounded union here for discovery;
# the per-action schemas below still reject unrelated/extra action parameters.
GROUNDING_PROPOSAL_SCHEMA['properties']['args'] = obj(
    {key:value for schema in ACTION_ARGUMENT_SCHEMAS.values() for key,value in schema['properties'].items()}, ())
GROUNDING_PROPOSAL_SCHEMA['allOf'] = [
    {'if': {'properties': {'action': {'const': action}}, 'required': ['action']},
     'then': {'properties': {'args': schema, 'coordinate_units': {'enum': list(COORDINATE_UNITS[:-1]) if action in ('click', 'drag', 'scroll') else ['none']}}}}
    for action, schema in ACTION_ARGUMENT_SCHEMAS.items()]
_BOUNDS = obj({'x': {'type': 'integer'}, 'y': {'type': 'integer'}, 'width': {'type': 'integer', 'minimum': 1}, 'height': {'type': 'integer', 'minimum': 1}}, ('x', 'y', 'width', 'height'))
_IMAGE_FIELDS = {'width': {'type': 'integer', 'minimum': 1}, 'height': {'type': 'integer', 'minimum': 1},
    'source_width': {'type': 'integer', 'minimum': 1}, 'source_height': {'type': 'integer', 'minimum': 1},
    'scale_x': {'type': 'number', 'exclusiveMinimum': 0}, 'scale_y': {'type': 'number', 'exclusiveMinimum': 0},
    'pixel_bounds': _BOUNDS, 'sha256': S, 'captured_at': N, 'origin': {'enum': ['client-window', 'window', 'portal-stream']}}
_CONTEXT_FIELDS = {'schema_version': {'const': 1}, 'context_id': S, 'image_id': S,
    'generation': {'type': 'integer', 'minimum': 0}, 'window_id': S,
    'window': obj({'window_id': S, 'pid': {'type': 'integer', 'minimum': 1}, 'native_id': S,
        'identity_fingerprint': S, 'backend': S, 'title': S},
        ('window_id', 'pid', 'native_id', 'identity_fingerprint', 'backend', 'title')),
    'image': obj(_IMAGE_FIELDS, _IMAGE_FIELDS), 'display_fingerprint': S, 'goal': S,
    'fallback_reason': {'type': 'string', 'enum': list(FALLBACK_REASONS)},
    'allowed_actions': {'type': 'array', 'items': {'enum': list(ACTIONS)}, 'uniqueItems': True, 'minItems': 1},
    'semantic_candidates': {'type': 'array', 'items': {'type': 'object'}}}
GROUNDING_CONTEXT_SCHEMA = obj(_CONTEXT_FIELDS, _CONTEXT_FIELDS)

class GroundingError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
    def as_dict(self):
        return {'code': self.code, 'message': str(self), 'action_dispatched': False}

def _error(code, message):
    raise GroundingError(code, message)

def _canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _error('INVALID_JSON', 'Expected finite, valid Unicode JSON values.')

def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _error('DUPLICATE_FIELD', 'Duplicate JSON object field: ' + key)
        result[key] = value
    return result

def strict_json(value):
    """A single bounded object. No prose/fences, duplicate keys, NaN, or Infinity."""
    if isinstance(value, str):
        if len(value) > 32768:
            _error('PROPOSAL_TOO_LARGE', 'Proposal exceeds 32768 characters.')
        try:
            value = json.loads(value, object_pairs_hook=_object_pairs,
                               parse_constant=lambda _: _error('INVALID_JSON', 'Nonfinite number.'))
        except (ValueError, RecursionError) as exc:
            if isinstance(exc, GroundingError):
                raise
            _error('INVALID_JSON', 'Return one strict JSON object, without prose or code fences.')
    if type(value) is not dict:
        _error('INVALID_JSON', 'Expected one JSON object.')
    encoded = _canonical(value)
    if len(encoded) > 131072:
        _error('PROPOSAL_TOO_LARGE', 'JSON object exceeds the byte budget.')
    return json.loads(encoded)

def _fields(value, required, optional=()):
    if type(value) is not dict or set(required) - value.keys() or value.keys() - set(required) - set(optional):
        _error('INVALID_FIELDS', 'Missing or unknown fields; use the published schema.')

def _number(value, name, lo=None, hi=None, integer=False):
    try:
        finite = math.isfinite(value) if type(value) in (int, float) else False
    except OverflowError:
        finite = False
    if type(value) not in ((int,) if integer else (int, float)) or not finite:
        _error('INVALID_NUMBER', name + ' must be a finite ' + ('integer.' if integer else 'number.'))
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        _error('OUT_OF_BOUNDS', name + ' is outside the allowed bounds.')
    return value

def _string(value, name, maximum=4096, empty=False):
    if not isinstance(value, str) or (not value and not empty) or len(value) > maximum:
        _error('INVALID_STRING', name + ' is missing or exceeds its length limit.')
    if '\0' in value or any(0xd800 <= ord(c) <= 0xdfff for c in value):
        _error('INVALID_STRING', name + ' contains NUL or an invalid Unicode scalar.')
    return value

def _context_digest(context):
    return hashlib.sha256(_canonical({k: v for k, v in context.items() if k != 'context_id'})).hexdigest()

def build_grounding_context(*, image_id, generation, window, screenshot, goal, allowed_actions,
                            semantic_candidates=(), fallback_reason='opaque', display_fingerprint=None):
    """Only server-owned records may call this; caller proposals never build context.

    Semantic sufficiency/routing, current generation, capture age and fresh live
    geometry/content must also be enforced by the server before dispatch.
    """
    xid = window.get('observed_xid', window.get('xid', screenshot.get('xid')))
    native_id = window.get('native_id', str(xid) if xid is not None else window.get('window_id'))
    if type(native_id) is int and native_id > 0:
        native_id = str(native_id)  # Native X11 adapter exposes the numeric XID.
    identity = {'window_id': window.get('window_id'), 'pid': window.get('pid'),
                'native_id': native_id, 'backend': window.get('backend', screenshot.get('backend', 'x11' if xid is not None else 'unknown')),
                'title': window.get('title', '')}
    identity['identity_fingerprint'] = window.get('identity_fingerprint') or hashlib.sha256(_canonical(identity)).hexdigest()
    image = {'width': screenshot.get('image_width'), 'height': screenshot.get('image_height'),
        **{k: screenshot.get(k) for k in ('source_width', 'source_height', 'scale_x', 'scale_y', 'pixel_bounds', 'sha256', 'captured_at', 'origin')}}
    context = {'schema_version': 1, 'image_id': image_id, 'generation': generation,
        'window_id': identity['window_id'], 'window': identity, 'image': image,
        'display_fingerprint': display_fingerprint if display_fingerprint is not None else screenshot.get('display_fingerprint'),
        'goal': goal, 'allowed_actions': list(allowed_actions), 'semantic_candidates': list(semantic_candidates),
        'fallback_reason': fallback_reason}
    context['context_id'] = _context_digest(context)
    return validate_context(context)

def validate_context(context):
    context = strict_json(context)
    _fields(context, _CONTEXT_FIELDS)
    if context['schema_version'] != 1 or type(context['schema_version']) is not int:
        _error('CONTEXT_MISMATCH', 'Unsupported context version.')
    for key in ('image_id', 'window_id', 'display_fingerprint'):
        _string(context[key], key, 1024)
    _string(context['goal'], 'goal', 8192)
    _number(context['generation'], 'generation', 0, integer=True)
    if context['fallback_reason'] not in FALLBACK_REASONS:
        _error('INVALID_FALLBACK', 'Visual grounding requires a recorded semantic fallback reason.')
    actions = context['allowed_actions']
    if type(actions) is not list or not actions or any(type(a) is not str or a not in ACTIONS for a in actions) or len(actions) != len(set(actions)):
        _error('INVALID_ACTION', 'Trusted allowed_actions must be a unique nonempty subset.')
    candidates = context['semantic_candidates']
    if type(candidates) is not list or len(candidates) > 1500 or any(type(c) is not dict for c in candidates):
        _error('INVALID_CONTEXT', 'semantic_candidates must contain bounded JSON records.')
    window = context['window']
    _fields(window, ('window_id', 'pid', 'native_id', 'identity_fingerprint', 'backend', 'title'))
    if window['window_id'] != context['window_id']:
        _error('CONTEXT_MISMATCH', 'Window identity does not match context.')
    _string(window['title'], 'title', 4096, empty=True)
    _number(window['pid'], 'pid', 1, integer=True)
    for key in ('native_id', 'identity_fingerprint', 'backend'):
        _string(window[key], key, 4096)
    if window['backend'] == 'unknown':
        _error('INVALID_CONTEXT', 'A non-X11 context needs its trusted backend name.')
    image = context['image']
    _fields(image, _IMAGE_FIELDS)
    for key in ('width', 'height', 'source_width', 'source_height'):
        _number(image[key], key, 1, 65536, integer=True)
    bounds = image['pixel_bounds']
    _fields(bounds, ('x', 'y', 'width', 'height'))
    for key in bounds:
        _number(bounds[key], key, -1048576 if key in ('x', 'y') else 1, 1048576, integer=True)
    if bounds['width'] != image['source_width'] or bounds['height'] != image['source_height'] or image['origin'] not in ('client-window', 'window', 'portal-stream'):
        _error('INVALID_GEOMETRY', 'Image source dimensions must match exact capture pixel bounds.')
    for axis, dimension in (('x', 'width'), ('y', 'height')):
        actual = _number(image['scale_' + axis], 'scale_' + axis, 0.000001, 65536)
        if not math.isclose(actual, image['source_' + dimension] / image[dimension], rel_tol=1e-12, abs_tol=1e-12):
            _error('INVALID_GEOMETRY', 'Image scale does not match actual dimensions.')
    _number(image['captured_at'], 'captured_at', 0)
    if type(image['sha256']) is not str or len(image['sha256']) != 64 or any(c not in '0123456789abcdef' for c in image['sha256']):
        _error('INVALID_CONTEXT', 'Screenshot needs its exact SHA-256 digest.')
    if context['context_id'] != _context_digest(context):
        _error('CONTEXT_MISMATCH', 'Context metadata changed; obtain a new observation.')
    return context

class GroundingProvider(Protocol):
    """Decode one already-produced response; providers must not execute actions."""
    name: str
    def parse(self, proposal: Any, context: dict) -> dict: ...

class CurrentVLMJSONProvider:
    """The existing main OpenCode VLM supplies JSON. This class makes ZERO calls."""
    name = 'current-main-vlm-json'
    def parse(self, proposal, context):
        return strict_json(proposal)

def _image_point(x, y, units, image):
    coords = []
    for value, dimension in ((x, 'width'), (y, 'height')):
        size = image[dimension]
        if units == 'image_pixels':
            value = _number(value, dimension + ' coordinate', 0)
            if value >= size:
                _error('OUT_OF_BOUNDS', 'Image pixels must be strictly inside returned image dimensions.')
            coords.append(value)
        else:
            upper = 1 if units == 'normalized_0_1' else 1000
            value = _number(value, 'normalized coordinate', 0, upper)
            # Closed normalized endpoint maps to the final pixel, never outside.
            coords.append(min(size - 1, math.floor(value / upper * size)))
    return coords

class VisualGrounder:
    def __init__(self, provider=None, *, min_confidence=0.75):
        self.provider = provider if provider is not None else CurrentVLMJSONProvider()
        self.min_confidence = _number(min_confidence, 'trusted min_confidence', 0, 1)

    def ground(self, proposal, context):
        context = validate_context(context)
        proposal = self.provider.parse(proposal, context)
        proposal = strict_json(proposal)
        _fields(proposal, (*_BINDING, 'action', 'coordinate_units', 'args'), ('target_description',))
        for key in ('context_id', 'image_id', 'generation', 'window_id'):
            if type(proposal[key]) is not type(context[key]) or proposal[key] != context[key]:
                _error('STALE_GROUNDING', 'Proposal binding does not match the current server-held ' + key + '.')
        confidence = _number(proposal['confidence'], 'confidence', 0, 1)
        if confidence < self.min_confidence:
            _error('LOW_CONFIDENCE', 'Grounding confidence is below the trusted threshold; re-observe or clarify.')
        action = proposal['action']
        if type(action) is not str or action not in context['allowed_actions']:
            _error('ACTION_NOT_ALLOWED', 'This action is not allowed by the current server-held context.')
        schema = ACTION_ARGUMENT_SCHEMAS[action]
        args = proposal['args']
        _fields(args, schema['required'], set(schema['properties']) - set(schema['required']))
        units = proposal['coordinate_units']
        points = {}
        if action in ('click', 'drag', 'scroll'):
            if units not in COORDINATE_UNITS[:-1]:
                _error('INVALID_UNITS', 'Pointer coordinates need an explicit image coordinate convention.')
            for prefix in (('', 'to_') if action == 'drag' else ('',)):
                x, y = _image_point(args[prefix + 'x'], args[prefix + 'y'], units, context['image'])
                args[prefix + 'x'], args[prefix + 'y'] = x, y
                image = context['image'];bounds = image['pixel_bounds']
                wx = min(image['source_width'] - 1, math.floor(x * image['scale_x']))
                wy = min(image['source_height'] - 1, math.floor(y * image['scale_y']))
                points['end' if prefix else 'start'] = {'image_pixels': [x, y], 'source_pixels': [wx, wy],
                    'source_origin': image['origin']}
                # Portal stream bounds are not a global desktop coordinate system.
                # The portal backend applies its own trusted stream transform.
                mapped = points['end' if prefix else 'start']
                if image['origin'] == 'client-window':
                    mapped.update(client_pixels=[wx, wy], screen_pixels=[bounds['x'] + wx, bounds['y'] + wy])
                elif image['origin'] == 'portal-stream':
                    mapped['stream_pixels'] = [bounds['x'] + wx, bounds['y'] + wy]
            if action in ('click', 'drag'):
                args.setdefault('mouse_button', 'left')
                if args['mouse_button'] not in ('left', 'right', 'middle'):
                    _error('INVALID_BUTTON', 'Unknown mouse button.')
            if action == 'click':
                args['click_count'] = _number(args.get('click_count', 1), 'click_count', 1, 3, integer=True)
            if action == 'scroll':
                if args['direction'] not in ('up', 'down', 'left', 'right'):
                    _error('INVALID_DIRECTION', 'Unknown scroll direction.')
                args['amount'] = _number(args.get('amount', 1), 'amount', 1, 10, integer=True)
        else:
            if units != 'none':
                _error('INVALID_UNITS', 'Keyboard actions have coordinate_units=none.')
            if action == 'type_keys':
                _string(args['text'], 'text', 4096, empty=True)
            else:
                key = _string(args['key'], 'key', 80)
                parts = key.split('+')
                if not 1 <= len(parts) <= 4 or any(not p or not all(c.isascii() and (c.isalnum() or c == '_') for c in p) for p in parts):
                    _error('INVALID_KEY', 'Use one bounded key chord with explicit key names.')
        description = proposal.get('target_description', '')
        _string(description, 'target_description', 400, empty=True)
        return {'status': 'proposal_validated', 'provider': self.provider.name, 'context_id': context['context_id'],
            'image_id': context['image_id'], 'generation': context['generation'], 'window_id': context['window_id'],
            'confidence': confidence, 'action': action, 'args': args, 'coordinate_units': 'image_pixels' if points else 'none',
            'coordinate_mapping': points, 'target_description': description, 'verified': False,
            'verification_required': True, 'action_dispatched': False}
