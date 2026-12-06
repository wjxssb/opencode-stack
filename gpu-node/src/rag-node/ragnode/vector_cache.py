"""Disposable exact-space vector snapshots; original indices remain caller-owned.

No document text or database is stored here. A lost cache is rebuilt from the
authoritative index. Its revision binds model, row ownership/scope and every
float32 byte. Scope and revision must match for every search.
"""
import collections
import hashlib
import json

from . import protocol as P

MAX_BYTES = 64 << 20


def revision(model, rows, data):
    h = hashlib.sha256(model.encode() + b'\0' + json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode() + b'\0')
    h.update(data)
    return h.hexdigest()


class VectorCache:
    def __init__(self):
        self.entries = collections.OrderedDict()

    def put(self, msg, data, model, dimension):
        import numpy as np
        if type(dimension) is not int or dimension < 1:
            raise P.ProtocolError('UNSUPPORTED_OPERATION', 'embedder dimension is not configured')
        key, rows = msg.get('index'), msg.get('rows')
        if msg.get('model') != model or type(msg.get('dim')) is not int or msg['dim'] != dimension:
            raise P.ProtocolError('MODEL_MISMATCH', model=model, dim=dimension)
        if not isinstance(key, str) or not P.ID_RE.fullmatch(key) or not isinstance(rows, list) or not 0 < len(rows) <= 32000:
            raise P.ProtocolError('BAD_MESSAGE', 'invalid vector index id or row count')
        if any(not isinstance(row, list) or len(row) != 3 or any(not isinstance(v, str) or not 0 < len(v) <= 512 for v in row) for row in rows):
            raise P.ProtocolError('BAD_MESSAGE', 'rows are [episode,line,scope] strings')
        if len({tuple(row) for row in rows}) != len(rows):
            raise P.ProtocolError('BAD_MESSAGE', 'duplicate vector rows')
        if not data or len(data) > MAX_BYTES or msg.get('bytes') != len(data) or len(data) != len(rows) * dimension * 4:
            raise P.ProtocolError('FRAME_TOO_LARGE', 'bounded little-endian float32 snapshot required')
        digest = revision(model, rows, data)
        if msg.get('revision') != digest or msg.get('sha256') != hashlib.sha256(data).hexdigest():
            raise P.ProtocolError('CHECKSUM_MISMATCH')
        matrix = np.frombuffer(data, dtype='<f4').reshape(len(rows), dimension)
        if not np.isfinite(matrix).all():
            raise P.ProtocolError('BAD_MESSAGE', 'nonfinite index vectors')
        # The daemon event loop commits a complete immutable snapshot at once.
        # Eviction removes only this disposable cache, never a caller's index.
        self.entries.pop(key, None)
        while self.entries and (len(self.entries) >= 4 or sum(e['matrix'].nbytes for e in self.entries.values()) + len(data) > MAX_BYTES):
            self.entries.popitem(last=False)
        self.entries[key] = {'matrix': matrix, 'rows': rows, 'revision': digest, 'model': model}
        return {'type': 'index_ready', 'index': key, 'revision': digest, 'model': model, 'dim': dimension, 'rows': len(rows), 'bytes': len(data)}

    def search(self, msg, model, dimension):
        import numpy as np
        if msg.get('expect') != model:
            raise P.ProtocolError('MODEL_MISMATCH', model=model, dim=dimension)
        key = msg.get('index')
        if not isinstance(key, str):
            raise P.ProtocolError('BAD_MESSAGE')
        entry = self.entries.get(key)
        if entry is None or msg.get('revision') != entry['revision']:
            raise P.ProtocolError('INDEX_NOT_READY')
        scope, limit = msg.get('scope'), msg.get('limit', 50)
        if not isinstance(scope, str) or len(scope) > 512 or type(limit) is not int or not 1 <= limit <= 200:
            raise P.ProtocolError('BAD_MESSAGE', 'need exact scope and limit 1..200')
        try:
            query = P.unpack_vectors(msg['query_vector'])
            if query.shape != (1, dimension) or not np.isfinite(query).all():
                raise ValueError('invalid query')
        except (KeyError, ValueError, TypeError):
            raise P.ProtocolError('BAD_MESSAGE', 'invalid query vector') from None
        scores = np.einsum('ij,j->i', entry['matrix'], query[0], optimize=False)
        allowed = np.fromiter((row[2] == scope for row in entry['rows']), dtype=bool, count=len(entry['rows']))
        scores = np.where(allowed, scores, -2.)
        top = np.argsort(-scores)[:limit]
        self.entries.move_to_end(key)
        return {'type': 'search_result', 'stage': 'dense', 'execution': 'V100_NODE', 'index': key, 'revision': entry['revision'],
                'model': model, 'dim': dimension, 'scope': scope,
                'hits': [[*entry['rows'][i][:2], float(scores[i])] for i in top if scores[i] > -2.],
                'authority': 'caller-owned source/index; returned candidates still require canonical source/time verification'}

    def status(self):
        return {'kind': 'disposable_vector_cache', 'indices': len(self.entries),
                'bytes': sum(e['matrix'].nbytes for e in self.entries.values()), 'max_bytes': MAX_BYTES}
