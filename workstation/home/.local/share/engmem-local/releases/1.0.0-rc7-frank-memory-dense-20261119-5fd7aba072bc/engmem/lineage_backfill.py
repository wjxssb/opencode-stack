"""One-time repair of the lineage messages lost while nothing read their memory inputs (2026-10-25 to the fix).

A record written with memory in front of it stays linked to those sources, so that deleting one reaches it. Automatic
frames stopped linking on 2026-10-31T00:50Z (frame_lineage), manual recalls on 2026-10-25 (Core's feedback line). The frames
are still in each session's owner journal. Records are immutable, so this adds what deletion actually follows, the lineage
edges; an edge to a source deleted meanwhile withdraws the record and its episode, exactly as a live deletion would. The
record's own memory_origin flag and lineage field stay as written.

usage: engmem --config <bank config.json> lineage-backfill --out <report.json> [--apply] [--since <iso>] [--pause <seconds>] [--seconds <n>]
  dry run (default): the store is opened read-only and only owner journals are read; nothing is written but the report.
  --apply: one transaction per session; a second run must report would_add 0.
  --seconds: stop after this long with status PARTIAL. The report is rewritten after every session and a later run with the same
  --out and mode continues after the sessions it holds, so a timeout loses at most one session's work.
Each session's journal is read once through the owner, one at a time: run it while the machine is otherwise idle.
"""
import json
import os
import time

from . import config as C
from .coordinator import Coordinator, configured_owner_reader
from .frame_lineage import frame_revision_sources, resolve
from .scope import Scope
from .sources.owner import SnapshotConsumer
from .store import Store

# Rows of an assistant message, and summaries of a session: what Core records memory inputs on. The rest take manual only.
_ASSISTANT_EVENTS = ('assistant_message', 'tool_requested', 'tool_result', 'provider_retry', 'supervisor_receipt',
                     'memory_recall', 'native_summary', 'acp_summary')
SINCE = '2026-10-25T00:00:00+00:00'


class _Frames(SnapshotConsumer):
    def __init__(self, sid):
        super().__init__({sid: 0})
        self.sid, self.steps = sid, []

    def entry(self, sid, entry):
        if sid == self.sid:
            ids = frame_revision_sources(entry.get('frame_revision'))
            if ids:
                self.steps.append((entry.get('revision') or 0, ids))


def _expected(coordinator, store, sid, scope, steps, records, known):
    """(record, the sources it had in front of it) in journal order, as _sync links a new record."""
    records = sorted(records, key=lambda r: ((r.get('owner_proof') or {}).get('journal_revision') or 0, r.get('event_time') or ''))
    steps = sorted(steps, key=lambda step: step[0])
    framed, manual, at = set(), set(), 0
    for r in records:
        revision = (r.get('owner_proof') or {}).get('journal_revision') or 0
        while at < len(steps) and steps[at][0] <= revision:
            framed |= resolve(store, steps[at][1], known)
            at += 1
        if r['event_type'] == 'memory_recall':
            manual.update(coordinator._manual_recall_inputs(
                {'event_type': 'memory_recall', 'tool_name': r.get('tool_name'), 'content': r.get('content')}, sid, scope))
        assistant = r['event_type'] in _ASSISTANT_EVENTS and r.get('tool_name') != 'user_shell'
        yield r, (framed | manual if assistant else set(manual))


def run(cfg, apply=False, *, store=None, reader=None, since=SINCE, pause=1.0, resume=None, save=None, seconds=None):
    """``resume``: an earlier report of this mode to continue. ``save``: called with the report after every session."""
    began = time.monotonic()
    own = store is None
    store = store or Store(C.state_path(cfg, 'store.db'), readonly=not apply)
    try:
        epoch = store.trusted_epoch()
        if not epoch:
            raise ValueError('trusted_epoch_required')
        reader = reader or configured_owner_reader(cfg)
        # Only the journal's frames are read: no parsed rows held (a long session's are over a gigabyte).
        if getattr(reader, 'remote', False):
            reader.lean_rows = True
        coordinator = Coordinator.__new__(Coordinator)  # the recall-input parser only: no capture loop
        coordinator.cfg, coordinator.store, coordinator.epoch = cfg, store, epoch
        report = {'mode': 'APPLY' if apply else 'DRY_RUN_READ_ONLY', 'since': since, 'started_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                  'sessions': 0, 'sessions_read': 0, 'sessions_unreadable': {}, 'records_examined': 0, 'records_affected': 0,
                  'would_add': 0, 'added': 0, 'would_cascade': 0, 'cascaded': 0, 'unknown_sources': 0, 'cascading_sources': [],
                  'sessions_done': [], 'status': 'PARTIAL'}
        if resume and resume.get('mode') == report['mode'] and resume.get('since') == since:
            report = {**report, **resume, 'status': 'PARTIAL'}
        done = set(report['sessions_done'])
        rows = store.q("SELECT DISTINCT e.session_id, a.scope_json FROM evidence e JOIN admission a ON a.session_id=e.session_id "
                       "WHERE e.event_time>=? AND a.state<>'QUARANTINED' AND a.trust_epoch_id=? ORDER BY e.session_id", (since, epoch['epoch_id']))
        report['sessions'] = len(rows)
        known = {}
        for n, (sid, scope_json) in enumerate(rows):
            if sid in done:
                continue
            if seconds is not None and time.monotonic() - began >= seconds:
                return report
            if n and pause:
                time.sleep(pause)
            consumer = _Frames(sid)
            try:
                reader.snapshot(sid, consumer)
            except Exception as exc:
                report['sessions_unreadable'][sid] = type(exc).__name__ + ':' + str(exc)[:120]
                if save:
                    save(report)
                continue
            report['sessions_read'] += 1
            scope = Scope(**json.loads(scope_json))
            records = [r for r in store.session_records(sid) if (r.get('event_time') or '') >= since and r['evidence_class'] != 'TOMBSTONE']
            add, cascading = [], set()
            for r, sources in _expected(coordinator, store, sid, scope, consumer.steps, records, known):
                report['records_examined'] += 1
                missing = [s for s in sorted(sources) if s != r['evidence_id'] and not store.q(
                    "SELECT 1 FROM lineage WHERE child_ref=? AND parent_ref=? AND kind='runtime_input'", (r['evidence_id'], s))]
                present = [s for s in missing if store.q('SELECT 1 FROM evidence WHERE evidence_id=?', (s,))]
                report['unknown_sources'] += len(missing) - len(present)
                if not present:
                    continue
                report['records_affected'] += 1
                add.extend((r['evidence_id'], s) for s in present)
                dead = store.tombstoned(present)
                if dead and r['evidence_id'] not in store.tombstoned([r['evidence_id']]):
                    report['would_cascade'] += 1
                    cascading |= dead
            report['would_add'] += len(add)
            report['cascading_sources'] = sorted(set(report['cascading_sources']) | cascading)
            if apply and add:
                before = store.tombstoned(sorted({child for child, _ in add}))
                with store.tx() as db:
                    for child, parent in add:
                        store.add_lineage(db, child, parent, 'runtime_input')
                report['added'] += len(add)
                report['cascaded'] += len(store.tombstoned(sorted({child for child, _ in add})) - before)
            report['sessions_done'].append(sid)
            if save:
                save(report)
        report['finished_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        report['status'] = 'COMPLETE'
        return report
    finally:
        if own:
            store.close()


def write_report(cfg, out, *, apply=False, since=SINCE, pause=1.0, seconds=None):
    def save(value):
        temporary = str(out) + '.tmp'
        with open(temporary, 'w') as stream:
            json.dump(value, stream, indent=1)
        os.replace(temporary, out)
    try:
        with open(out) as stream:
            resume = json.load(stream)
    except (OSError, ValueError):
        resume = None
    report = run(cfg, apply=apply, since=since, pause=pause, resume=resume, save=save, seconds=seconds)
    save(report)
    print(json.dumps({k: v for k, v in report.items() if k not in ('cascading_sources', 'sessions_done')}, indent=1))
