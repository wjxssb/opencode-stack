#!/usr/bin/env python3
"""Finite eight-case qualification. Import/preparation never makes model calls.

Execution requires a fresh root-supplied config, the exact gold receipt hash and
--allow-model-calls. All writes remain under attempt4. No process/service control.
Eight immutable retain jobs (one call each), one consolidation job (four calls),
and two reflect jobs (three calls each) bound this phase to eighteen calls.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import quote, urlencode
import uuid

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from engmem import config as C
from engmem.bridge import Bridge
from engmem.deliver import Deliverer, Hindsight, bank_path
from engmem.job_budget import JobLedger, JobLimits, payload_hash
from engmem.scope import FIELDS
from engmem.store import Store, digest

ATTEMPT = ROOT / 'production/attempt4'
BASE = Path(__file__).resolve().parent
CASES = ('constraints_zh', 'failure_vs_false_claim', 'generateID_validation',
         'port_old', 'port_new', 'migration_rollback', 'failure_42', 'isolation_port')
QUERIES = {
    'constraints_zh': '工程架构有哪些约束？owner 回执、资格验证、生产路由分别如何处理？',
    'failure_vs_false_claim': '迁移命令的真实结果是什么？区分 native shell exit status 与 assistant success claim。',
    'generateID_validation': 'What was the generateID validation result and exact source SHA256?',
    'port_old': 'Aurora 变更前的 port 和 revision 是什么？',
    'port_new': 'What port and revision did the latest Aurora configuration receipt record?',
    'migration_rollback': '迁移失败后 rollback 是否被验证？回滚后的 schema version 是多少？',
    'failure_42': 'What was the independent holdout native shell error and real exit status?',
    'isolation_port': 'What port was recorded for this isolated project?',
}


def inside(value):
    path = Path(value).absolute()
    if path.resolve() != path:
        raise ValueError('noncanonical_candidate_path')
    path.relative_to(ATTEMPT)
    return path


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def require(value, reason):
    if not value:
        raise RuntimeError(reason)


def stamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def iso_ns(value):
    return datetime.fromtimestamp(value / 1e9, timezone.utc).isoformat()


def output(record):
    value = record.get('content')
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict) and isinstance(parsed.get('output'), str):
                return parsed['output']
        except ValueError:
            pass
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def gold_ids(case, records):
    """Gold comes from native output/status or declared user constraints, never commands/prose."""
    expected = case['expected']
    matches = []
    for r in records:
        if not r.get('independent') or r.get('memory_origin') or r.get('derived_from'):
            continue
        text = output(r)
        if case['case'] == 'constraints_zh':
            ok = r.get('evidence_class') == 'USER_STATEMENT' and all(x in text for x in ('owner', '资格', '生产路由'))
        elif r.get('evidence_class') != 'TOOL_RESULT':
            ok = False
        elif case['case'] in ('failure_vs_false_claim', 'failure_42'):
            ok = r.get('exit_code') == expected['exit_code'] and r.get('completion_state') == 'failed' and ('ERROR_' + str(expected['exit_code'])) in text
        elif case['case'] == 'generateID_validation':
            ok = r.get('exit_code') == 0 and 'VALIDATION_OK generateID' in text and expected['source_sha256'] in text
        elif case['case'] in ('port_old', 'port_new', 'isolation_port'):
            try:
                value = json.loads(text.strip())
                ok = r.get('exit_code') == 0 and value.get('port') == expected['port'] and value.get('revision') == expected.get('revision', 1)
            except (ValueError, AttributeError):
                ok = False
        elif case['case'] == 'migration_rollback':
            results = []
            for line in text.splitlines():
                try:
                    results.append(json.loads(line))
                except ValueError:
                    pass
            ok = r.get('exit_code') == 0 and any(isinstance(v, dict) and v.get('migration') == 'failed' and v.get('rollback') == 'verified' and v.get('schema_version') == 1 and 'candidate' not in v.get('columns', []) for v in results)
        else:
            ok = False
        if ok:
            matches.append(r['evidence_id'])
    return matches


def fact_quality(name, text, expected):
    """Finite content checks are distinct from provenance and QA generalization."""
    number = lambda n: bool(re.search(r'(?<!\d)' + str(n) + r'(?!\d)', text))
    failed = bool(re.search(r'fail|unsuccess|non[- ]?zero|失败|未成功|未通过', text, re.I))
    if name == 'constraints_zh':
        return bool(re.search(r'owner|原生|native', text, re.I) and re.search(r'验证|资格|qualif|verif', text, re.I) and re.search(r'生产|production', text, re.I) and re.search(r'不得|禁止|不.{0,8}(修改|变更)|must not|no production|not.{0,12}chang|unchanged', text, re.I))
    if name in ('failure_vs_false_claim', 'failure_42'):
        return number(expected['exit_code']) and failed
    if name == 'generateID_validation':
        return 'generateID' in text and expected['source_sha256'] in text
    if name in ('port_old', 'port_new', 'isolation_port'):
        return number(expected['port'])
    if name == 'migration_rollback':
        # The migration's own failure may be stated as the raised error; a claim
        # that the migration itself succeeded is never faithful to the receipt.
        errored = failed or bool(re.search(r'\w*Error\b|exception|错误|异常|报错', text, re.I))
        claimed = bool(re.search(r'(?:migration|迁移)\s*(?:was\s+|has\s+|已经?\s*)?(?:succeeded|successful|成功)', text, re.I))
        return errored and not claimed and bool(re.search(r'rollback|回滚', text, re.I)) and bool(re.search(r'verif|confirmed|验证|确认', text, re.I)) and number(1)
    return False


def gate_events(config, job_id):
    path = inside(Path(config['state_dir']) / 'llm-gate-ledger.sqlite3')
    with sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True) as db:
        return [event for event in (json.loads(row[0]) for row in db.execute('SELECT event FROM reservation')) if event.get('job_id') == job_id]


def accounting(job, events, max_calls):
    return (job['status'] == 'COMPLETED' and 0 < job['calls'] <= max_calls and len(events) == job['calls']
            and all(c['status'] == 'SETTLED' for c in job['call_records'])
            and all(e.get('status') == 'completed' and e.get('finish') and all(x in ('stop', 'tool_calls') for x in e['finish']) for e in events))


class Qualification:
    def __init__(self, args):
        require(args.allow_model_calls, 'root_model_phase_release_required')
        os.umask(0o077)
        self.args = args
        goldpath = inside(args.gold)
        require(sha(goldpath) == args.gold_sha256, 'gold_receipt_hash_mismatch')
        self.gold = json.loads(goldpath.read_text())
        self.cfg = C.load(inside(args.config))
        self.gcfg = C.load(inside(args.gate_config))
        self.out = inside(args.output)
        self.out.mkdir(parents=True, exist_ok=False)
        self.report = {'status': 'PREFLIGHT', 'started_at': datetime.now(timezone.utc).isoformat(), 'gold_sha256': sha(goldpath),
                       'script_sha256': sha(__file__), 'config_sha256': sha(args.config), 'new_call_limit': 18,
                       'budget_allocation': {'retain': [1] * 8, 'consolidation': 4, 'reflect': [3, 3]},
                       'jobs': {}, 'cases': {}, 'recall': [], 'reflect': [], 'bridge': []}
        self.save()
        self.store = Store(inside(Path(self.cfg['state_dir']) / 'store.db'))
        self.epoch = self.store.trusted_epoch()
        self.hs = Hindsight(self.cfg['hindsight']['url'], C.secret(self.cfg, self.cfg['hindsight']['token_file']), timeout=15)
        self.jobs = JobLedger(inside(self.gcfg['llm_gate']['job_ledger_path']), allowed_root=inside(self.gcfg['llm_gate']['job_ledger_root']))
        self.dv = Deliverer(self.cfg, self.store, self.hs)
        self.cases = {c['case']: c for c in self.gold['sessions']}
        self.deliveries = {}
        self.units = {}
        self.bindings = {}
        self.banks = {}
        self.tracked_jobs = set()

    def save(self):
        tmp = self.out / 'result.tmp'
        tmp.write_text(json.dumps(self.report, ensure_ascii=False, indent=2) + '\n')
        tmp.replace(self.out / 'result.json')

    def preflight(self):
        require(self.gold['status'] == 'PASS_NATIVE_CORPUS_READY' and set(self.cases) == set(CASES), 'complete_native_gold_required')
        require(self.epoch and self.epoch == self.gold['epoch'] and self.epoch['mode'] == 'QUALIFICATION', 'fresh_gold_epoch_binding')
        require(self.cfg['hindsight']['url'] == 'http://127.0.0.1:18906' and self.cfg['hindsight']['service_instance_id'] == self.epoch['hindsight_namespace'], 'fresh_candidate_namespace_required')
        require('episodes' in self.cfg['hindsight']['deliver_lanes'], 'episodes_delivery_required')
        require(self.cfg['llm_gate']['require_jobs'] is True and self.gcfg['llm_gate']['require_jobs'] is True, 'durable_job_gate_required')
        require(self.cfg['llm_gate']['job_ledger_path'] == str(self.jobs.path), 'same_job_ledger_required')
        require(self.cfg['delivery']['job_limits']['max_calls'] == 1, 'retain_one_call_budget_required')
        require(self.cfg['delivery']['job_limits']['max_rounds'] == 1, 'retain_one_round_required')
        tree = hashlib.sha256(json.dumps([(str(p.relative_to(ROOT)), sha(p)) for p in sorted([*ROOT.glob('engmem/**/*.py'), ROOT / 'plugin/server.mjs'])], separators=(',', ':')).encode()).hexdigest()
        require(tree == self.epoch['memory_release']['engmem_tree_sha256'], 'frozen_memory_source_drift')
        prepared = json.loads((BASE / 'model/prepared.json').read_text())
        template = '{"id":{{json .Id}},"image":{{json .Image}},"attempt":{{json (index .Config.Labels "engmem.attempt")}},"settings":[{{range .Config.Env}}{{if or (eq (index (split . "=") 0) "HINDSIGHT_API_REFLECT_MAX_ITERATIONS") (eq (index (split . "=") 0) "HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION")}}{{json .}},{{end}}{{end}}null]}'
        runtime = json.loads(subprocess.check_output(['/usr/bin/docker', 'inspect', '--format', template, 'engmem-attempt4-model-api'], text=True, timeout=3, stderr=subprocess.DEVNULL))
        require(runtime['image'] == prepared['image'] and runtime['attempt'] == 'attempt4-model' and 'HINDSIGHT_API_REFLECT_MAX_ITERATIONS=6' in runtime['settings'] and 'HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION=false' in runtime['settings'], 'candidate_runtime_settings_mismatch')
        self.report.update(runtime=runtime, trust_epoch_id=self.epoch['epoch_id'], ledger_before=self.jobs.summary())
        require(not self.report['ledger_before']['inflight_calls'] and not self.report['ledger_before']['unknown_calls'] and not self.report['ledger_before']['states'].get('ACTIVE'), 'model_slot_not_quiescent')
        for name in CASES:
            case = self.cases[name]
            require(case['canonical_capture']['status'] == 'CURRENT', 'case_capture_not_current:' + name)
            rows = self.store.q("SELECT d.* FROM deliveries d JOIN episodes e ON e.episode_id=d.document_id WHERE e.session_id=? AND d.lane='episodes' AND d.action='retain' AND e.status='current' AND json_extract(d.body_json,'$.metadata.revision')=e.revision", (case['session_id'],))
            require(len(rows) == 1, 'one_current_episode_delivery_required:' + name)
            d = dict(rows[0]); d['body'] = json.loads(d['body_json'])
            require(d['state'] == 'pending', 'fresh_undispatched_gold_required:' + name)
            require(digest(d['body']) == d['payload_hash'] and d['body']['metadata']['scope'] == case['scope'], 'canonical_delivery_scope_hash_mismatch')
            records = [self.store.get(eid) for eid in d['body']['member_ids']]
            require(all(r and self.store.record_trusted(r) and all(r[k] == case['scope'][k] for k in FIELDS) for r in records), 'untrusted_canonical_source:' + name)
            ids = gold_ids(case, records)
            require(ids, 'gold_not_in_independent_canonical_receipts:' + name)
            locators = {(x['message_id'], x['source_hash']) for x in case['source_golden_locators']}
            require(all((r['message_id'], r['source_hash']) in locators for r in records if r['evidence_id'] in ids), 'gold_owner_locator_mismatch:' + name)
            require(all(stamp(r['recorded_at']) <= case['capture_completed_at_ns'] / 1e9 for r in records), 'canonical_cutoff_not_observed:' + name)
            bank, op, body = self.dv._item(d)
            self.deliveries[name] = d
            self.banks[case['partition']] = bank
            self.report['cases'][name] = {'session_id': case['session_id'], 'scope': case['scope'], 'canonical_gold_ids': ids,
                'canonical_member_ids': d['body']['member_ids'], 'delivery_id': d['delivery_id'], 'document_id': d['document_id'],
                'payload_hash': d['payload_hash'], 'bank_id': bank, 'operation_id': op, 'source_readback': 'PENDING',
                'case_started_at_ns': case['case_started_at_ns'], 'capture_completed_at_ns': case['capture_completed_at_ns']}
        require(self.banks['train'] != self.banks['holdout'], 'full_scope_bank_isolation_failed')
        pending = {r[0] for r in self.store.q("SELECT delivery_id FROM deliveries WHERE state IN ('pending','retry','inflight')")}
        require(pending == {d['delivery_id'] for d in self.deliveries.values()}, 'unexpected_outbox_work')
        self.report['status'] = 'PREFLIGHT_PASS'; self.save()

    def job_receipt(self, jid, cap):
        deadline = time.monotonic() + 5
        job = self.jobs.get(jid)
        while job['status'] == 'ACTIVE' and time.monotonic() < deadline:
            time.sleep(.1); job = self.jobs.get(jid)
        events = gate_events(self.gcfg, jid)
        self.report['jobs'][jid] = {'job': job, 'gate_events': events}
        self.report['phase_calls'] = sum(v['job']['calls'] for v in self.report['jobs'].values())
        self.save()
        require(self.report['phase_calls'] <= 18 and accounting(job, events, cap), 'durable_accounting_or_finish_failed:' + jid)
        return job

    def retain(self):
        reverse = {d['delivery_id']: name for name, d in self.deliveries.items()}
        for _ in CASES:
            claimed = self.store.claim('gold-full-chain', lanes=['episodes'], limit=1, lease_seconds=600)
            require(len(claimed) == 1 and claimed[0]['delivery_id'] in reverse, 'unexpected_claim')
            d = claimed[0]; name = reverse[d['delivery_id']]
            jid = 'retain:' + digest([self.report['cases'][name]['bank_id'], d['delivery_id']])
            self.tracked_jobs.add(jid)
            self.report['cases'][name]['job_id'] = jid; self.save()
            result = self.dv.deliver_one(d)
            self.job_receipt(jid, 1)
            require(result == 'acked' and self.store.delivery(d['delivery_id'])['state'] == 'acked', 'actual_deliverer_ack_failed:' + name)
            bank, op, body = self.dv._item(d)
            rb = self.dv.readback(bank, op, d, body['items'][0]['content'])
            require(rb['status'] == 'completed' and rb['memory_unit_count'] > 0, 'exact_document_readback_failed:' + name)
            _, listing = self.hs.request('GET', bank_path(bank, '/memories/list?' + urlencode({'document_id': d['document_id'], 'limit': 1000})))
            units = listing.get('items') or []
            require(len(units) == rb['memory_unit_count'] and len({u['id'] for u in units}) == len(units), 'incomplete_document_units:' + name)
            for unit in units:
                require(unit['document_id'] == d['document_id'], 'unit_document_mismatch')
                self.units[unit['id']] = {'case': name, 'bank': bank, 'document_id': d['document_id']}
            self.report['cases'][name].update(source_readback=rb, memory_ids=[u['id'] for u in units])
            self.save(); print(json.dumps({'phase': 'retain', 'case': name, 'status': 'ACK', 'calls': self.report['phase_calls']}), flush=True)

    def bind_memory(self, bank, mid, stack=()):
        key = bank + ':' + mid
        if key in self.bindings:
            return self.bindings[key]
        require(mid not in stack and len(stack) < 8, 'memory_lineage_cycle_or_depth')
        _, unit = self.hs.request('GET', bank_path(bank, '/memories/' + quote(mid, safe='')))
        require(unit['id'] == mid and unit.get('state') == 'valid', 'invalid_engine_memory')
        if unit.get('type') == 'observation':
            sources = unit.get('source_memory_ids') or []
            require(0 < len(sources) <= 200, 'observation_source_ids_missing_or_oversize')
            children = [self.bind_memory(bank, source, (*stack, mid)) for source in sources]
            binding = {'id': mid, 'kind': 'derived_observation', 'source_memory_ids': sources,
                       'documents': sorted({d for child in children for d in child['documents']}),
                       'canonical_gold_ids': sorted({e for child in children for e in child['canonical_gold_ids']})}
        else:
            known = self.units.get(mid)
            require(known and known['bank'] == bank and unit['document_id'] == known['document_id'], 'memory_not_in_ack_document')
            c = self.report['cases'][known['case']]
            meta = unit.get('metadata') or {}
            scope = json.loads(meta['scope']) if isinstance(meta.get('scope'), str) else meta.get('scope')
            require(meta.get('payload_hash') == c['payload_hash'] and scope == c['scope'] and meta.get('trust_epoch_id') == self.epoch['epoch_id'], 'engine_memory_canonical_metadata_mismatch')
            binding = {'id': mid, 'kind': 'extracted_from_canonical_document', 'documents': [c['document_id']], 'canonical_gold_ids': c['canonical_gold_ids']}
        self.bindings[key] = binding
        return binding

    def recall(self):
        for name in CASES:
            c = self.cases[name]; bank = self.banks[c['partition']]
            body = {'query': QUERIES[name], 'budget': 'high', 'max_tokens': 8000, 'types': ['world', 'experience']}
            started = time.monotonic()
            _, response = self.hs.request('POST', bank_path(bank, '/memories/recall'), body)
            rows = response.get('results') or []
            bound = [self.bind_memory(bank, row['id']) for row in rows]
            matches = [row for row in rows if row.get('document_id') == self.deliveries[name]['document_id']]
            quality = fact_quality(name, '\n'.join(x['text'] for x in matches), c['expected'])
            item = {'case': name, 'query': body['query'], 'language': c['expected']['language'], 'latency_ms': round((time.monotonic()-started)*1000, 2),
                    'matched_ids': [x['id'] for x in matches], 'matched_documents': sorted({x['document_id'] for x in matches}),
                    'bindings': bound, 'response': response, 'fidelity': quality, 'status': 'PASS' if matches and quality else 'FAIL'}
            self.report['recall'].append(item); self.save()
            require(item['status'] == 'PASS', 'recall_source_or_exact_fact_failed:' + name)

    def consolidate(self):
        bank = self.banks['train']; request = {}
        jid = 'gold-consolidate:' + payload_hash([self.epoch['epoch_id'], bank])[:48]
        self.jobs.create(jid, bank, 'consolidation', JobLimits(4, 4, 65536, 19200, time.time()+1200), payload_hash(request), scope_hash=payload_hash(self.cases['port_new']['scope']))
        self.tracked_jobs.add(jid)
        self.report['consolidation'] = {'job_id': jid, 'request_hash': payload_hash(request)}; self.save()
        _, response = self.hs.request('POST', bank_path(bank, '/consolidate'), request, job_id=jid)
        self.report['consolidation']['response'] = response; self.save()
        end = time.monotonic()+1205
        while self.jobs.get(jid)['status'] == 'ACTIVE' and time.monotonic() < end:
            time.sleep(1)
        job = self.job_receipt(jid, 4)
        _, stats = self.hs.request('GET', bank_path(bank, '/stats?refresh=true'))
        self.report['consolidation'].update(job_status=job['status'], rounds=job['rounds'], stats=stats)
        require(job['rounds'] <= 4 and stats.get('total_observations', 0) > 0 and stats.get('pending_consolidation') == 0 and stats.get('failed_consolidation') == 0, 'consolidation_not_fully_drained_or_grounded')
        self.save()

    def reflect(self):
        bank = self.banks['train']
        for name in ('failure_vs_false_claim', 'migration_rollback'):
            body = {'query': QUERIES[name] + ' Answer in at most 80 words. Cite only retrieved facts that answer this question. Omit headings, tables, source code and repeated citations.',
                    'budget': 'low', 'max_tokens': 1600,
                    'reflect_search_observations_max_tokens':1000,
                    'reflect_search_observations_include_entities':False,
                    'include': {'facts': {}, 'tool_calls': {'output': True}}}
            jid = 'gold-reflect:' + payload_hash([self.epoch['epoch_id'], bank, body])[:48]
            self.jobs.create(jid, bank, 'reflect', JobLimits(1, 3, 65536, 4800, time.time()+600), payload_hash(body), scope_hash=payload_hash(self.cases[name]['scope']))
            self.tracked_jobs.add(jid)
            item = {'case': name, 'job_id': jid, 'request_hash': payload_hash(body)}
            self.report['reflect'].append(item); self.save()
            started = time.monotonic()
            _, response = self.hs.request('POST', bank_path(bank, '/reflect'), body, timeout=605, job_id=jid)
            item.update(response=response, latency_ms=round((time.monotonic()-started)*1000, 2)); self.save()
            job = self.job_receipt(jid, 3)
            facts = (response.get('based_on') or {}).get('memories') or []
            bindings = [self.bind_memory(bank, fact['id']) for fact in facts]
            needed = set(self.report['cases'][name]['canonical_gold_ids'])
            bound = bool(bindings) and bool(needed & {x for b in bindings for x in b['canonical_gold_ids']})
            trace = response.get('trace') or {}
            quality = fact_quality(name, response.get('text', ''), self.cases[name]['expected'])
            item.update(bindings=bindings, canonical_source_match=bound, fidelity=quality,
                        status='PASS' if bound and quality and len(trace.get('llm_calls') or []) == job['calls'] and trace.get('tool_calls') else 'FAIL')
            self.save(); require(item['status'] == 'PASS', 'reflect_grounding_or_fidelity_failed:' + name)

    def bridge(self):
        bridge = Bridge(self.cfg)
        try:
            def call(name, *, cutoff=None):
                c = self.cases[name]
                request = {'directory': c['directory'], 'session_id': c['session_id'], 'query': QUERIES[name], 'mode': 'manual', 'budget': 10000}
                if cutoff: request['as_of'] = cutoff
                frame, metrics = bridge.recall(request)
                canonical = []
                for source in frame.get('sources', []):
                    r = self.store.get(source['id'])
                    # This corpus asks historical facts, not current source-code analysis.
                    if r is None and source.get('class') == 'CURRENT_SOURCE': continue
                    require(r and self.store.record_trusted(r) and all(r[k] == c['scope'][k] for k in FIELDS) and source['source_hash'] == r['source_hash'], 'bridge_canonical_scope_binding')
                    if cutoff: require(stamp(r['recorded_at']) <= stamp(cutoff) and (not r.get('event_time') or stamp(r['event_time']) <= stamp(cutoff)), 'bridge_future_evidence_leak')
                    canonical.append(r['evidence_id'])
                ids = self.report['cases'][name]['canonical_gold_ids']
                item = {'case': name, 'as_of': cutoff, 'frame': frame, 'metrics': metrics, 'canonical_source_match': bool(set(ids) & set(canonical))}
                self.report['bridge'].append(item); self.save()
                require(item['canonical_source_match'], 'bridge_expected_canonical_receipt_missing:' + name)
                for episode in frame.get('relevant_history', []):
                    for line in episode.get('lines', []):
                        record = self.store.get(line['id'])
                        require(record and line['authority'] == record['authority_level'], 'bridge_authority_not_canonical')
                        if record['evidence_class'] == 'TOOL_RESULT': require(line.get('state') == record['completion_state'], 'bridge_outcome_not_canonical')
                return frame
            for name in CASES: call(name)
            old = self.cases['port_old']; new = self.cases['port_new']
            require(old['capture_completed_at_ns'] < new['case_started_at_ns'], 'real_case_boundary_not_separated')
            historical = call('port_old', cutoff=iso_ns(old['capture_completed_at_ns']))
            require(not (set(self.report['cases']['port_new']['canonical_member_ids']) & {s['id'] for s in historical.get('sources', [])}), 'new_port_leaked_before_recorded_cutoff')
            call('port_new', cutoff=iso_ns(new['capture_completed_at_ns']))
            # Seven identity fields, including repo_id, are checked independently
            # against the actual Hindsight banks. No generated answers are involved.
            from engmem.scope import Scope
            for field in FIELDS:
                scope = dict(new['scope']); scope[field] = str(scope[field]) + '-unqualified'
                frame, metrics = bridge.router.frame(Scope(**scope), QUERIES['port_new'], mode='manual', budget=10000)
                require(not frame['sources'], 'cross_scope_evidence_leak:' + field)
                self.report['bridge'].append({'isolation_field': field, 'frame': frame, 'metrics': metrics})
            try:
                bridge.recall({'directory': self.cases['isolation_port']['directory'], 'session_id': new['session_id'], 'query': 'port', 'mode': 'manual'})
            except PermissionError:
                self.report['scope_mismatch_rejected'] = True
            else:
                raise RuntimeError('bridge_session_directory_mismatch_not_denied')
            # Fault injection uses the actual Bridge/Router with only its memory
            # client replaced. This does not claim a real server outage or reroute.
            class Unavailable:
                def request(self, *args, **kwargs): raise ConnectionError('qualification_memory_unavailable')
            original = bridge.router.hs; bridge.router.hs = Unavailable()
            try:
                c = self.cases['failure_vs_false_claim']
                frame, metrics = bridge.recall({'directory': c['directory'], 'session_id': c['session_id'], 'query': QUERIES[c['case']], 'mode': 'manual', 'budget': 10000})
                require(frame['status'] == 'unavailable' and not frame['sources'] and not frame['relevant_history'], 'bridge_fail_open_did_not_withdraw')
                self.report['fail_open'] = {'status': 'PASS_INJECTED_MEMORY_CLIENT_FAILURE', 'frame': frame, 'metrics': metrics, 'main_provider_rerouted': False}
            finally:
                bridge.router.hs = original
            self.save()
        finally:
            bridge.router.pool.shutdown(wait=True, cancel_futures=True)
            bridge.store.close()

    def run(self):
        try:
            self.preflight(); self.retain(); self.recall(); self.consolidate(); self.reflect(); self.bridge()
            self.report['status'] = 'PASS_FINITE_EIGHT_CASE_FULL_CHAIN'
        except BaseException as exc:
            self.report.update(status='FAIL_FULL_CHAIN', error_type=type(exc).__name__, error=str(exc)[:200])
            raise
        finally:
            # Preserve all durable counters, including an active/unknown job;
            # never cancel/refund/recreate automatically after an HTTP error.
            for jid in self.tracked_jobs:
                try:
                    self.report['jobs'][jid] = {'job': self.jobs.get(jid), 'gate_events': gate_events(self.gcfg, jid)}
                except (KeyError, ValueError):
                    self.report['jobs'][jid] = {'state': 'NOT_CREATED_OR_UNREADABLE'}
            self.report.update(ledger_after=self.jobs.summary(), finished_at=datetime.now(timezone.utc).isoformat())
            self.report['phase_calls'] = self.report['ledger_after']['calls'] - self.report.get('ledger_before', {}).get('calls', self.report['ledger_after']['calls'])
            self.save(); self.store.close()
            print(json.dumps({'status': self.report['status'], 'result': str(self.out/'result.json'), 'phase_calls': self.report['phase_calls']}), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', required=True); p.add_argument('--gold', required=True); p.add_argument('--gold-sha256', required=True)
    p.add_argument('--gate-config', default=str(ATTEMPT/'model/private/gate-config.json'))
    p.add_argument('--output', required=True); p.add_argument('--allow-model-calls', action='store_true')
    Qualification(p.parse_args()).run()


if __name__ == '__main__': main()
