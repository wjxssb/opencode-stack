"""Zero-model continuation of one FAIL_FULL_CHAIN trial whose only failure was
the finite migration_rollback fidelity scorer.

The prior retain/recall/consolidation/reflect responses are not replayed. The
two recorded reflect responses are re-scored with the corrected pure scorer
(see test_gold_full_chain), every based_on memory is re-bound to the ACKed
canonical documents through the live engine, and the never-executed bridge
phase runs on the same epoch. The durable job ledger must show zero new calls.
"""
import argparse
import json
from pathlib import Path
from datetime import datetime, timezone
from gold_full_chain import Qualification, require, sha, fact_quality, CASES


def run(previous, config, gold, output):
    old = json.loads(Path(previous).read_text()); gold = Path(gold).resolve()
    require(old['status'] == 'FAIL_FULL_CHAIN' and old['error'] == 'reflect_grounding_or_fidelity_failed:migration_rollback', 'exact_scorer_failure_required')
    require(len(old['recall']) == 8 and all(r['status'] == 'PASS' for r in old['recall']), 'prior_recall_not_qualified')
    require(old['consolidation']['job_status'] == 'COMPLETED' and old['consolidation']['stats']['pending_consolidation'] == 0, 'consolidation_not_qualified')
    require([r['case'] for r in old['reflect']] == ['failure_vs_false_claim', 'migration_rollback'] and old['reflect'][0]['status'] == 'PASS', 'prior_reflect_shape')
    require(old['reflect'][1]['canonical_source_match'] is True and old['reflect'][1]['fidelity'] is False, 'only_fidelity_may_have_failed')
    require(sha(gold) == old['gold_sha256'], 'gold_changed_since_prior_trial')
    a = argparse.Namespace(config=config, gold=str(gold), gold_sha256=sha(gold), output=output, allow_model_calls=True,
                           gate_config=str(Path(__file__).resolve().parents[1] / 'model/private/gate-config.json'))
    q = Qualification(a)
    try:
        require(q.epoch['epoch_id'] == old['trust_epoch_id'], 'epoch_changed')
        from gold_full_chain import ROOT
        import hashlib
        tree = hashlib.sha256(json.dumps([(str(p.relative_to(ROOT)), sha(p)) for p in sorted([*ROOT.glob('engmem/**/*.py'), ROOT / 'plugin/server.mjs'])], separators=(',', ':')).encode()).hexdigest()
        require(tree == q.epoch['memory_release']['engmem_tree_sha256'], 'frozen_source_changed')
        before = q.jobs.summary()
        require(not before['inflight_calls'] and not before['unknown_calls'] and not before['states'].get('ACTIVE'), 'jobs_not_quiescent')
        q.report.update(status='READONLY_SOURCE_FENCE', new_call_limit=0, prior_trial=str(Path(previous).resolve()), prior_trial_sha256=sha(previous),
                        trust_epoch_id=q.epoch['epoch_id'], ledger_before=before, budget_allocation={}, cases=old['cases'],
                        recall=old['recall'], consolidation=old['consolidation'], jobs=old['jobs'])
        for name in CASES:
            case = old['cases'][name]; d = q.store.delivery(case['delivery_id']); d['body'] = json.loads(d['body_json'])
            require(d['state'] == 'acked' and d['payload_hash'] == case['payload_hash'], 'prior_ack_not_current')
            bank, op, body = q.dv._item(d)
            require(q.dv.readback(bank, op, d, body['items'][0]['content']) == case['source_readback'], 'exact_ack_readback_changed')
            q.banks[q.cases[name]['partition']] = bank
            for mid in case['memory_ids']: q.units[mid] = {'case': name, 'bank': bank, 'document_id': case['document_id']}
        bank = q.banks['train']
        for prior in old['reflect']:
            name = prior['case']; job = q.jobs.get(prior['job_id']); response = prior['response']
            require(job['status'] == 'COMPLETED' and old['jobs'][prior['job_id']]['job']['calls'] == job['calls'], 'reflect_job_changed:' + name)
            facts = (response.get('based_on') or {}).get('memories') or []
            bindings = [q.bind_memory(bank, fact['id']) for fact in facts]
            needed = set(old['cases'][name]['canonical_gold_ids'])
            bound = bool(bindings) and bool(needed & {x for b in bindings for x in b['canonical_gold_ids']})
            trace = response.get('trace') or {}
            quality = fact_quality(name, response.get('text', ''), q.cases[name]['expected'])
            item = dict(prior, bindings=bindings, canonical_source_match=bound, fidelity=quality, prior_status=prior['status'], regraded=True,
                        status='PASS' if bound and quality and len(trace.get('llm_calls') or []) == job['calls'] and trace.get('tool_calls') else 'FAIL')
            q.report['reflect'].append(item); q.save()
            require(item['status'] == 'PASS', 'reflect_grounding_or_fidelity_failed:' + name)
        q.bridge()
        require(q.jobs.summary()['calls'] == before['calls'], 'zero_model_call_bound_exceeded')
        q.report['status'] = 'PASS_FINITE_EIGHT_CASE_FULL_CHAIN_REGRADED'
    except BaseException as exc:
        q.report.update(status='FAIL_FULL_CHAIN_REGRADE', error_type=type(exc).__name__, error=str(exc)[:250]); raise
    finally:
        q.report.update(ledger_after=q.jobs.summary(), finished_at=datetime.now(timezone.utc).isoformat())
        q.report['new_phase_calls'] = q.report['ledger_after']['calls'] - q.report.get('ledger_before', {}).get('calls', q.report['ledger_after']['calls'])
        q.save(); q.store.close()
        print(json.dumps({'status': q.report['status'], 'new_calls': q.report['new_phase_calls'], 'receipt': str(q.out / 'result.json')}), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser(); p.add_argument('--previous', required=True); p.add_argument('--config', required=True)
    p.add_argument('--gold', required=True); p.add_argument('--output', required=True)
    a = p.parse_args(); run(a.previous, a.config, a.gold, a.output)
