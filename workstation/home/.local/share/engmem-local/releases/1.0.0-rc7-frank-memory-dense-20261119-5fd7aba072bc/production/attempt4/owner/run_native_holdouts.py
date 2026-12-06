"""Two actual native qualification holdouts. Execute only after root/winner GO."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from handoff_client import BASE,ROOT,Client,sha
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.coordinator import configured_owner_reader
from engmem.store import Store,digest

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root-go',required=True,action='store_true')
    parser.add_argument('--winner',required=True,type=Path,help='JSON {sop:<exact frozen proposal>,sop_hash:<optional digest>}')
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args();client=Client();cfg=C.load(args.config)
    if not args.output.resolve().is_relative_to(BASE):raise ValueError('candidate_output_required')
    if args.output.exists():raise ValueError('fresh_output_required')
    if Path(cfg['opencode']['db']).resolve()!=Path(client.ready['database']).resolve():raise ValueError('candidate_db_binding_required')
    value=json.loads(args.winner.read_text());sop=value['sop'];sop_hash=digest(sop)
    if value.get('sop_hash',sop_hash)!=sop_hash or sop['scope']!=client.scope or sop['trust_epoch_id']!=client.epoch['epoch_id']:
        raise ValueError('winner_scope_epoch_hash_mismatch')
    recipe=json.loads((ROOT/'production/attempt4/procedural/validator-recipe.json').read_text())
    if sha(recipe['validator_path'])!=recipe['validator_sha256']:raise ValueError('validator_bytes_changed')
    reader=configured_owner_reader(cfg);results=[]
    for entry in recipe['commands']:
        case=entry['case'];context=Path(client.directory)/f'sop-holdout-{case}.json'
        if context.exists() or (Path(client.directory)/f'sop-holdout-task-{case}').exists():raise ValueError('holdout_slot_not_fresh')
        client.fence()
        sid=client.request('POST','/api/session',{'title':'Independent native SOP holdout '+case,
            'location':{'directory':client.directory},'model':{'providerID':'fixture','id':'mock'}})['data']['id']
        fd=os.open(context,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as stream:json.dump({'qualification_only':True,'sop':sop,'sop_hash':sop_hash,
            'scope':client.scope,'trust_epoch_id':client.epoch['epoch_id'],'canonical_session_id':sid},stream)
        client.request('POST',f'/api/session/{sid}/shell',{'command':entry['command']})
        client.prompt(sid,'Close this independent qualification task. Native validator receipt is authoritative; assistant acknowledgment is not verification.')
        snapshot=reader.snapshot(sid)
        if snapshot['gaps']:raise RuntimeError('native_holdout_owner_gap')
        mutations=[m for m in snapshot['mutations'] if m['row']['type']=='shell' and
            m['owner_proof']['owner_event_type']=='session.shell.ended' and m['row']['data']['command']==entry['command']]
        if not mutations:raise RuntimeError('native_terminal_receipt_missing')
        terminal=mutations[-1];raw=terminal['row']['data'];identity=raw.get('metadata',{}).get('owner_execution_identity',{})
        if (raw.get('exit')!=0 or identity.get('verified') is not True or identity.get('observer')!='native_owner' or
            any(identity.get(k)!=recipe['validator_sha256'] for k in ('validator_sha256_before','validator_sha256','validator_sha256_after')) or
            identity.get('command_sha256')!=entry['command_sha256'] or
            identity.get('operator_binding_sha256')!=client.epoch['owner']['operator_binding_sha256']):
            raise RuntimeError('native_validator_receipt_not_verified')
        completed=subprocess.run([sys.executable,str(ROOT/'production/attempt4/capture_gold_session.py'),
            '--config',str(args.config),'--session-id',sid],capture_output=True,text=True,check=True,timeout=120)
        capture=json.loads(completed.stdout)
        if capture['status']!='CURRENT':raise RuntimeError('holdout_not_current')
        store=Store(Path(cfg['state_dir'])/'store.db',readonly=True)
        try:
            records=store.session_records(sid)
            proofs=[r for r in records if r.get('message_id')==terminal['message_id'] and r.get('evidence_class')=='TOOL_RESULT']
            if not proofs or proofs[-1].get('execution_identity')!=identity:raise RuntimeError('canonical_native_identity_not_preserved')
            episodes=[row[0] for row in store.q("SELECT episode_id FROM episodes WHERE session_id=? AND status='current'",(sid,))]
            if len(episodes)!=1:raise RuntimeError('one_real_closed_episode_required')
        finally:store.close()
        client.fence()
        results.append({'case':case,'session_id':sid,'holdout_episode_ids':episodes,'tool_result_evidence_id':proofs[-1]['evidence_id'],
            'execution_identity':identity,'owner_proof':terminal['owner_proof'],'canonical_capture':capture})
    report={'status':'PASS_NATIVE_HOLDOUTS_CAPTURED','scope':client.scope,'trust_epoch_id':client.epoch['epoch_id'],
        'sop_hash':sop_hash,'results':results,'model_calls':0,'assistant_provider':'SCRIPTED_LOOPBACK_NOT_QUALITY',
        'holdout_episode_ids':[eid for r in results for eid in r['holdout_episode_ids']]}
    args.output.write_text(json.dumps(report,indent=2));print(json.dumps(report))

if __name__=='__main__':main()
