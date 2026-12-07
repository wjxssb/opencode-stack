"""Strict, non-executing UI-TARS grammar adapter; no bundled model or planner.

Protocol studied at bytedance/UI-TARS@582f3a7ea5d285ee8ed9e2e84048d1ab01453c49
(Apache-2.0). This is an independently written restrictive parser, not upstream
code generation. No eval, pyautogui, clipboard, network, or inferred units.
"""
import ast
import math
try:
    from .grounding import _BINDING, _fields, _number, _error, strict_json, obj
except ImportError:
    from grounding import _BINDING, _fields, _number, _error, strict_json, obj

UI_TARS_SOURCE = {
    'repository': 'https://github.com/bytedance/UI-TARS',
    'commit': '582f3a7ea5d285ee8ed9e2e84048d1ab01453c49', 'license': 'Apache-2.0',
    'parser_sha256': 'eb17c4109bbd775c195f20e548f2fa5c18cd491f947017b59554ec740c0cd275',
    'coordinates_sha256': '62b9e4b9b7e58ba4b6970c3e2d4c66121cf3a4176fc8233516c80209bb94a6dd',
}
UI_TARS_PROPOSAL_SCHEMA = obj(dict(_BINDING, action_text={'type': 'string', 'maxLength': 16384}), (*_BINDING, 'action_text'))

def _literal_number(node):
    if not isinstance(node, ast.Constant) or type(node.value) not in (int, float):
        _error('INVALID_GRAMMAR', 'Coordinates must be numeric literals, not expressions.')
    return _number(node.value, 'coordinate literal', 0)

def parse_point_literal(value):
    """Read exact tuple/list or point-tag grammar; never extract guessed digits."""
    if not isinstance(value, str) or len(value) > 256:
        _error('INVALID_GRAMMAR', 'Expected a bounded quoted point or box literal.')
    if value.startswith('<point>') and value.endswith('</point>'):
        body = value[len('<point>'):-len('</point>')]
        parts = body.split()
        if len(parts) != 2:
            _error('INVALID_GRAMMAR', 'A point tag requires exactly two numbers.')
        value = '(' + ','.join(parts) + ')'
    try:
        node = ast.parse(value, mode='eval').body
    except (SyntaxError, ValueError, RecursionError):
        _error('INVALID_GRAMMAR', 'Malformed point or box literal.')
    if not isinstance(node, (ast.Tuple, ast.List)) or len(node.elts) not in (2, 4):
        _error('INVALID_GRAMMAR', 'A point/box needs exactly two/four numeric literals.')
    values = [_literal_number(n) for n in node.elts]
    if len(values) == 4 and (values[0] > values[2] or values[1] > values[3]):
        _error('INVALID_GRAMMAR', 'Box corners must be ordered.')
    return values

def parse_action_expression(expression):
    if not isinstance(expression, str) or not expression.strip() or len(expression) > 16384:
        _error('INVALID_GRAMMAR', 'Expected one bounded action expression.')
    expression = expression.strip()
    if expression.startswith('Action: '):
        expression = expression[len('Action: '):]
    try:
        tree = ast.parse(expression, mode='eval')
    except (SyntaxError, ValueError, RecursionError):
        _error('INVALID_GRAMMAR', 'Return exactly one action call, without thoughts, fences or statements.')
    call = tree.body
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.args:
        _error('INVALID_GRAMMAR', 'Only a named action with literal keyword arguments is allowed.')
    values = {}
    for kw in call.keywords:
        if kw.arg is None or kw.arg in values or not isinstance(kw.value, ast.Constant) or type(kw.value.value) is not str:
            _error('INVALID_GRAMMAR', 'Only distinct literal string keywords are allowed.')
        values[kw.arg] = kw.value.value
    return call.func.id, values

class UITARSGrammarProvider:
    """Adapter for an externally supplied action, with explicit trusted units.

    normalized_0_1000 is the older relative convention. model_pixels needs the
    EXACT model input dimensions after preprocessing (e.g. Qwen2.5 smart_resize).
    image_pixels is valid only when the model actually saw the unresized MCP PNG.
    No dimensions or convention are inferred from action values or model names.
    """
    name = 'ui-tars-strict-grammar'
    def __init__(self, *, coordinate_units, model_image_size=None):
        if coordinate_units not in ('normalized_0_1000', 'image_pixels', 'model_pixels'):
            _error('INVALID_UNITS', 'Configure one explicit UI-TARS coordinate convention.')
        if coordinate_units == 'model_pixels':
            if type(model_image_size) not in (tuple, list) or len(model_image_size) != 2:
                _error('INVALID_GEOMETRY', 'Exact resized model width/height are required.')
            self.model_image_size = tuple(_number(v, 'model image dimension', 1, 65536, integer=True) for v in model_image_size)
        elif model_image_size is not None:
            _error('INVALID_GEOMETRY', 'Model dimensions apply only to explicit model_pixels.')
        else:
            self.model_image_size = None
        self.coordinate_units = coordinate_units

    def _point(self, raw, context):
        values = parse_point_literal(raw)
        if self.coordinate_units == 'normalized_0_1000':
            width = height = 1000
        elif self.coordinate_units == 'model_pixels':
            width, height = self.model_image_size
        else:
            width, height = context['image']['width'], context['image']['height']
        for index, value in enumerate(values):
            bound = width if index % 2 == 0 else height
            if value > bound or (self.coordinate_units != 'normalized_0_1000' and value == bound):
                _error('OUT_OF_BOUNDS', 'UI-TARS coordinates exceed the configured coordinate space.')
        x, y = values[:2]
        if len(values) == 4:
            x, y = (x + values[2]) / 2, (y + values[3]) / 2
        if self.coordinate_units == 'model_pixels':
            x = x / width * context['image']['width']
            y = y / height * context['image']['height']
        return x, y

    def parse(self, proposal, context):
        proposal = strict_json(proposal)
        _fields(proposal, (*_BINDING, 'action_text'))
        name, values = parse_action_expression(proposal['action_text'])
        result = {k: proposal[k] for k in _BINDING}
        args = {}
        coordinate_units = 'none'
        clicks = {'click': ('left', 1), 'left_single': ('left', 1), 'left_double': ('left', 2), 'right_single': ('right', 1)}
        if name in clicks or name == 'scroll':
            points = [key for key in ('point', 'start_point', 'start_box') if key in values]
            if len(points) != 1:
                _error('INVALID_GRAMMAR', 'Exactly one explicit target point/box is required.')
            _fields(values, (points[0], 'direction') if name == 'scroll' else (points[0],))
            args['x'], args['y'] = self._point(values[points[0]], context)
            if name == 'scroll':
                result['action'] = 'scroll';args.update(direction=values['direction'], amount=1)
            else:
                result['action'] = 'click';args.update(mouse_button=clicks[name][0], click_count=clicks[name][1])
        elif name == 'drag':
            if set(values) == {'start_point', 'end_point'}:
                start, end = 'start_point', 'end_point'
            elif set(values) == {'start_box', 'end_box'}:
                start, end = 'start_box', 'end_box'
            else:
                _error('INVALID_GRAMMAR', 'Drag requires one matching start/end coordinate pair.')
            args['x'], args['y'] = self._point(values[start], context)
            args['to_x'], args['to_y'] = self._point(values[end], context)
            args['mouse_button'] = 'left';result['action'] = 'drag'
        elif name == 'hotkey':
            _fields(values, ('key',))
            parts = values['key'].split()
            if not 1 <= len(parts) <= 3:
                _error('INVALID_GRAMMAR', 'UI-TARS hotkey has one to three keys.')
            aliases = {'arrowleft': 'Left', 'arrowright': 'Right', 'arrowup': 'Up', 'arrowdown': 'Down',
                       'left': 'Left', 'right': 'Right', 'up': 'Up', 'down': 'Down',
                       'pageup': 'Prior', 'pagedown': 'Next', 'delete': 'Delete', 'home': 'Home', 'end': 'End'}
            args['key'] = '+'.join(aliases.get(p.lower(), p.lower()) for p in parts);result['action'] = 'key'
        elif name == 'type':
            _fields(values, ('content',))
            args['text'] = values['content'];result['action'] = 'type_keys'
        else:
            _error('UNSUPPORTED_ACTION', 'No planner/wait/finished/open_app/hold-key/hover actions are executed by this adapter.')
        if result['action'] in ('click', 'drag', 'scroll'):
            coordinate_units = 'normalized_0_1000' if self.coordinate_units == 'normalized_0_1000' else 'image_pixels'
        result.update(args=args, coordinate_units=coordinate_units)
        return result
