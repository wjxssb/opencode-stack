"""Exact ACP original recovery from hash-chained, bounded owner material pages.

Pages are transport/receipt material, not new memories. Privacy scanners still receive the
complete original JSON, and binary media stay in the official lossless ACP/media archives.
"""
import base64
import hashlib
import json
import re
import zlib

FORMAT = 'journal-material-pages-v1'
PAGE_BYTES = 512 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
HEX = re.compile(r'^[a-f0-9]{64}$')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def page_id(identity, raw_sha, index, digest):
    return sha(json.dumps([identity, raw_sha, index, digest], separators=(',', ':')).encode())


def accept_page(page):
    if not isinstance(page, dict) or not all(isinstance(page.get(k), str) and HEX.fullmatch(page[k])
            for k in ('id', 'identity', 'raw_sha256', 'sha256')):
        raise ValueError('acp_material_page_identity')
    if type(page.get('index')) is not int or page['index'] < 0 or type(page.get('bytes')) is not int or not 1 <= page['bytes'] <= PAGE_BYTES:
        raise ValueError('acp_material_page_size')
    data = page.get('data_base64')
    if not isinstance(data, str) or len(data) > ((PAGE_BYTES + 2) // 3) * 4:
        raise ValueError('acp_material_page_encoding')
    raw = base64.b64decode(data, validate=True)
    if len(raw) != page['bytes'] or sha(raw) != page['sha256'] or base64.b64encode(raw).decode() != data:
        raise ValueError('acp_material_page_corrupt')
    if page['id'] != page_id(page['identity'], page['raw_sha256'], page['index'], page['sha256']):
        raise ValueError('acp_material_page_binding')
    return {k: v for k, v in page.items() if k != 'data_base64'} | {'packed_data': zlib.compress(raw, 1)}


def unpack(identity, reference, pages):
    if not isinstance(reference, dict) or not isinstance(identity, str) or not HEX.fullmatch(identity):
        raise ValueError('acp_material_reference')
    size, refs = reference.get('raw_bytes'), reference.get('pages')
    if type(size) is not int or not 1 <= size <= MAX_SOURCE_BYTES or not isinstance(refs, list) or len(refs) != (size + PAGE_BYTES - 1) // PAGE_BYTES:
        raise ValueError('acp_material_source_size')
    parts = []
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict):
            raise ValueError('acp_material_reference')
        page = pages.get(ref.get('id'))
        if not page or page['identity'] != identity or page['raw_sha256'] != reference.get('raw_sha256') or page['index'] != index or ref.get('index') != index:
            raise ValueError('acp_material_page_missing_or_foreign')
        if any(page.get(k) != ref.get(k) for k in ('id', 'bytes', 'sha256')):
            raise ValueError('acp_material_page_metadata')
        raw = zlib.decompress(page['packed_data'])
        if len(raw) != ref['bytes'] or sha(raw) != ref['sha256']:
            raise ValueError('acp_material_cached_page_corrupt')
        parts.append(raw)
    raw = b''.join(parts)
    if len(raw) != size or sha(raw) != reference.get('raw_sha256'):
        raise ValueError('acp_material_root')
    return raw.decode('utf8', errors='strict')


def resolve_capture(capture, pages):
    if 'originals_format' not in capture:
        return capture
    if capture['originals_format'] != FORMAT or not isinstance(capture.get('originals'), list):
        raise ValueError('acp_material_format')
    return {**capture, 'originals': [{**original, 'raw_json': unpack(capture['identity'], original, pages)}
                                    for original in capture['originals']]}
