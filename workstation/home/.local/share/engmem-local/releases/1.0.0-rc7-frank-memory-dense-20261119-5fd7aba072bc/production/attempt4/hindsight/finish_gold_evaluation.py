"""Explicit configuration-matrix trial on already ACKed fresh gold evidence.

This does not renew the failed length-rewrite job. Its original max_calls3
budget remains exhausted. Two distinct requests (max_tokens1600 rather than700)
receive fixed new max_calls3 grants; their combined bound is six calls.
No retain/consolidation job is replayed, reopened, or refunded.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from datetime import datetime,timezone
from gold_full_chain import Qualification,require,sha,CASES

def run(previous,config,gold,output):
    old=json.loads(Path(previous).read_text());gold=Path(gold).resolve()
    require(old['status']=='FAIL_FULL_CHAIN' and old['phase_calls']==13,'exact_failed_trial_required')
    require(len(old['recall'])==8 and all(r['status']=='PASS' for r in old['recall']),'prior_recall_not_qualified')
    require(old['consolidation']['job_status']=='COMPLETED' and old['consolidation']['stats']['pending_consolidation']==0,'consolidation_not_qualified')
    require(sha(gold)==old['gold_sha256'],'gold_changed_since_prior_trial')
    a=argparse.Namespace(config=config,gold=str(gold),gold_sha256=sha(gold),gate_config=str(Path(__file__).resolve().parents[1]/'model/private/gate-config.json'),output=output,allow_model_calls=True)
    q=Qualification(a)
    try:
        require(q.epoch['epoch_id']==old['trust_epoch_id'],'epoch_changed')
        from gold_full_chain import ROOT
        tree=hashlib.sha256(json.dumps([(str(p.relative_to(ROOT)),sha(p)) for p in sorted([*ROOT.glob('engmem/**/*.py'),ROOT/'plugin/server.mjs'])],separators=(',',':')).encode()).hexdigest()
        require(tree==q.epoch['memory_release']['engmem_tree_sha256'],'frozen_source_changed')
        before=q.jobs.summary();require(not before['inflight_calls'] and not before['unknown_calls'] and not before['states'].get('ACTIVE'),'jobs_not_quiescent')
        q.report.update(status='READONLY_SOURCE_FENCE',new_call_limit=6,prior_trial=str(Path(previous).resolve()),prior_trial_sha256=sha(previous),
                        prior_failed_job_preserved=True,trust_epoch_id=q.epoch['epoch_id'],ledger_before=before,
                        budget_allocation={'new_reflect':[3,3]},cases=old['cases'],recall=old['recall'],consolidation=old['consolidation'])
        for name in CASES:
            case=old['cases'][name];d=q.store.delivery(case['delivery_id']);d['body']=json.loads(d['body_json'])
            require(d['state']=='acked' and d['payload_hash']==case['payload_hash'],'prior_ack_not_current')
            bank,op,body=q.dv._item(d)
            rb=q.dv.readback(bank,op,d,body['items'][0]['content'])
            require(rb==case['source_readback'],'exact_ack_readback_changed')
            q.banks[q.cases[name]['partition']]=bank
            for mid in case['memory_ids']:q.units[mid]={'case':name,'bank':bank,'document_id':case['document_id']}
        failed=old['reflect'][0]['job_id'];j=q.jobs.get(failed)
        require(j['status']=='BUDGET_EXHAUSTED' and j['reason']=='max_calls' and j['calls']==3,'original_failed_job_changed')
        q.report['failed_job_before']=j
        q.save();q.reflect();q.bridge()
        require(q.jobs.get(failed)==j,'old_job_mutated_by_new_trial')
        require(q.jobs.summary()['calls']-before['calls']<=6,'new_trial_call_bound_exceeded')
        q.report.update(status='PASS_FRESH_GOLD_WITH_VERIFIED_REFLECT_PROFILE',reflect_profile={'iterations':6,'budget':'low','max_tokens':1600,'observation_tool_tokens':1000,'observation_entities':False,'answer_word_target':80,'max_calls_per_job':3},failed_job_after=q.jobs.get(failed))
    except BaseException as exc:
        q.report.update(status='FAIL_CONFIGURATION_MATRIX',error_type=type(exc).__name__,error=str(exc)[:250]);raise
    finally:
        q.report.update(ledger_after=q.jobs.summary(),finished_at=datetime.now(timezone.utc).isoformat())
        q.report['new_phase_calls']=q.report['ledger_after']['calls']-q.report.get('ledger_before',{}).get('calls',q.report['ledger_after']['calls'])
        q.save();q.store.close()
        print(json.dumps({'status':q.report['status'],'new_calls':q.report['new_phase_calls'],'receipt':str(q.out/'result.json')}),flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--previous',required=True);p.add_argument('--config',required=True);p.add_argument('--gold',required=True);p.add_argument('--output',required=True);p.add_argument('--root-go',required=True,action='store_true')
    a=p.parse_args();run(a.previous,a.config,a.gold,a.output)
