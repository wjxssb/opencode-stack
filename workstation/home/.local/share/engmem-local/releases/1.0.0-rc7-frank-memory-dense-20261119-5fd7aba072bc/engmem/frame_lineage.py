"""Which memory sources a session's runtime frames put in front of the model (journal frame_revision).

Core's memorySources (session/owner-evidence.ts) reads a typed frame with an array of sources. The adapter's compact frame
(plugin compactFrame, live since 2026-10-31T00:50Z) carries neither, so Core records nothing for it and the lineage has to
be read here. Only structure counts: free text in a frame can quote any id and proves nothing.
"""
import re

# The host's id for this adapter's entry in a frame: source + NUL + kind (session/runtime-context.ts).
MEMORY_FRAME_ENTRY = 'engineering-memory\0retrieved'
_FULL = re.compile(r'ev_[a-f0-9]{64}')
_SHORT = re.compile(r'[a-f0-9]{12}')
_SECTIONS = ('relevant_history', 'current_facts', 'verified_procedures', 'current_code_context', 'documentation')


def _source_ids(values):
    return {v for v in values if isinstance(v, str) and (_FULL.fullmatch(v) or _SHORT.fullmatch(v))}


def frame_sources(value):
    """The source ids a compact recall frame states: keys of sources and of facts, line ids, source_ids."""
    if not isinstance(value, dict) or value.get('type'):
        return set()
    found = set()
    if isinstance(value.get('sources'), dict):
        found |= _source_ids(value['sources'])
    for section in _SECTIONS:
        items = value.get(section)
        if not isinstance(items, dict):
            continue
        for key, item in items.items():
            if section == 'current_facts':
                found |= _source_ids(key.split('+'))
            if not isinstance(item, dict):
                continue
            if isinstance(item.get('source_ids'), list):
                found |= _source_ids(item['source_ids'])
            if isinstance(item.get('lines'), list):
                found |= _source_ids(line.get('id') for line in item['lines'] if isinstance(line, dict))
    return found


def frame_revision_sources(revision):
    """The source ids a journal entry's frame_revision adds: its appended frames, or the whole value when it replaced them."""
    if not isinstance(revision, dict):
        return set()
    runtime = revision.get('appended_runtime')
    if runtime is None and isinstance(revision.get('value'), dict):
        runtime = revision['value'].get('runtime')
    found = set()
    for frame in runtime if isinstance(runtime, list) else ():
        if not isinstance(frame, list) or len(frame) < 3 or not isinstance(frame[2], list):
            continue
        for pair in frame[2]:
            if isinstance(pair, list) and len(pair) == 2 and pair[0] == MEMORY_FRAME_ENTRY:
                found |= frame_sources(pair[1])
    return found


def resolve(store, ids, known=None):
    """Full evidence ids for frame ids. A short id naming several records names them all: for deletion, more is safe."""
    known = {} if known is None else known
    out = set()
    for source in ids:
        if source not in known:
            known[source] = {source} if source.startswith('ev_') else set(store.evidence_with_prefix(source))
        out |= known[source]
    return out
