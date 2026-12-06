"""Verify owner-written canonical JSON bytes without reserializing in Python.

ACP sorts object keys with JavaScript localeCompare; Trace uses JavaScript sort.
Python sort_keys is not either owner's serialization contract. Both owners write
their canonical serialization atomically, so hash the exact bounded field bytes.
"""
import hashlib
import json
import re


def object_fields(text):
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError('duplicate_json_key')
            out[key] = value
        return out
    decoder = json.JSONDecoder(object_pairs_hook=unique)
    value = decoder.decode(text)
    if not isinstance(value, dict):
        raise ValueError('owner_json_must_be_object')
    i, parts = 0, []
    def ws(pos):
        while pos < len(text) and text[pos].isspace():
            pos += 1
        return pos
    i = ws(i)
    if text[i] != '{':
        raise ValueError('owner_json_must_be_object')
    i = ws(i + 1)
    while text[i] != '}':
        start = i
        key, i = decoder.raw_decode(text, i)
        raw_key = text[start:i]
        i = ws(i)
        if not isinstance(key, str) or text[i] != ':':
            raise ValueError('invalid_owner_json_field')
        start = ws(i + 1)
        _, end = decoder.raw_decode(text, start)
        parts.append((key, raw_key, text[start:end]))
        i = ws(end)
        if text[i] == ',':
            i = ws(i + 1)
        elif text[i] != '}':
            raise ValueError('invalid_owner_json_separator')
    return value, parts


# Above this an entry is scanned as bytes. One tool output of 43.5 MB made an 87 MB journal entry whose text, with a single
# character outside the BMP, was a 347 MB Python string, then held again as its parts and their join: over a gigabyte for one
# entry (2026-11-05).
LARGE_OBJECT = 1024 * 1024
_TOKEN = re.compile(rb'["{}\[\]]')
_SPACE = b' \t\r\n'


def _skip_space(data, position):
    while position < len(data) and data[position] in _SPACE:
        position += 1
    return position


def _string_end(data, position):
    """The offset after the JSON string opening at ``position``; no copy, and no backtracking stack a regular expression would keep."""
    cursor = position + 1
    while True:
        quote = data.find(b'"', cursor)
        if quote < 0:
            raise ValueError('invalid_owner_json_string')
        back = quote - 1
        while data[back] == 0x5c:
            back -= 1
        if (quote - 1 - back) % 2 == 0:
            return quote + 1
        cursor = quote + 1


def _value_end(data, position):
    """The offset after the JSON value at ``position``. Only finds its end: json.loads judges its validity afterwards."""
    first = data[position:position + 1]
    if first == b'"':
        return _string_end(data, position)
    if first in (b'{', b'['):
        depth, cursor = 0, position
        while True:
            token = _TOKEN.search(data, cursor)
            if token is None:
                raise ValueError('invalid_owner_json_value')
            at = token.start()
            kind = data[at]
            if kind == 0x22:
                cursor = _string_end(data, at)
                continue
            cursor = at + 1
            depth += 1 if kind in (0x7b, 0x5b) else -1
            if depth == 0:
                return cursor
    end = position
    while end < len(data) and data[end] not in b' \t\r\n,}]':
        end += 1
    if end == position:
        raise ValueError('invalid_owner_json_value')
    return end


def verified_object(raw, omit='sha256'):
    """(the JSON object, sha256 of its compact form with the field ``omit`` left out, over the owner's exact field bytes).
    The digest of the join object_fields' parts make, and the same refusals, without holding the text, its parts or their join."""
    if len(raw) < LARGE_OBJECT:
        text = raw.decode() if isinstance(raw, (bytes, bytearray)) else raw
        value, fields = object_fields(text)
        body = '{' + ','.join(key + ':' + field for name, key, field in fields if name != omit) + '}'
        return value, hashlib.sha256(body.encode()).hexdigest()
    data = raw.encode() if isinstance(raw, str) else raw
    view = memoryview(data)
    def unique(pairs):
        out = {}
        for key, field in pairs:
            if key in out:
                raise ValueError('duplicate_json_key')
            out[key] = field
        return out
    decoder = json.JSONDecoder(object_pairs_hook=unique)
    digest = hashlib.sha256(b'{')
    value, wrote = {}, False
    position = _skip_space(data, 0)
    if data[position:position + 1] != b'{':
        raise ValueError('owner_json_must_be_object')
    position = _skip_space(data, position + 1)
    while data[position:position + 1] != b'}':
        key_end = _string_end(data, position)
        key = json.loads(bytes(view[position:key_end]))
        if key in value:
            raise ValueError('duplicate_json_key')
        colon = _skip_space(data, key_end)
        if data[colon:colon + 1] != b':':
            raise ValueError('invalid_owner_json_field')
        start = _skip_space(data, colon + 1)
        end = _value_end(data, start)
        value[key] = decoder.decode(bytes(view[start:end]).decode())
        if key != omit:
            if wrote:
                digest.update(b',')
            digest.update(view[position:key_end])
            digest.update(b':')
            digest.update(view[start:end])
            wrote = True
        position = _skip_space(data, end)
        if data[position:position + 1] == b',':
            position = _skip_space(data, position + 1)
        elif data[position:position + 1] != b'}':
            raise ValueError('invalid_owner_json_separator')
    if _skip_space(data, position + 1) != len(data):
        raise ValueError('invalid_owner_json_tail')
    digest.update(b'}')
    return value, digest.hexdigest()
