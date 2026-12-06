#!/usr/bin/env python3
"""Real owner-runtime fixture -> pinned official helper -> Python admission fences.

All corruptions target new candidate copies. No model or production access.
"""
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

BASE=Path(__file__).resolve().parent
sys.path.insert(0,str(BASE.parents[2]))
from engmem.sources.owner import ACPReader,OwnerSnapshotReader


def packed(value):return json.dumps(value,separators=(',',':'),ensure_ascii=False)
def digest(value):return hashlib.sha256(value.encode()).hexdigest()

def main():
    f=json.loads((BASE/'evidence/acp-owner-fixture.json').read_text())
    helper=BASE/'build/owner-helper.js'
    receipt={'mode':f['mode'],'checks':{},'models_called':0,'production_mutations':False}
    def reader(db,root):
        official=ACPReader(str(Path(shutil.which('bun')).resolve()),helper,root,helper_sha256=hashlib.sha256(helper.read_bytes()).hexdigest(),executable_sha256=hashlib.sha256(Path(str(Path(shutil.which('bun')).resolve())).read_bytes()).hexdigest())
        return OwnerSnapshotReader(db,epoch=f['epoch'],acp_reader=official)
    good=reader(f['database'],f['acp_root']).snapshot(f['session_id'])
    assert good['gaps']==[] and good['privacy_complete']
    receipt['checks']['native_runtime_commit_official_originals_and_reader']='PASS'
    receipt.update(journal=len(good['journal']),mutations=len(good['mutations']),acp_completed=sum(e['event_type']=='owner.coverage_completed' for e in good['journal']))
    work=BASE/'acp-reader-negative'
    work.mkdir(exist_ok=True)
    # Validly hashed uncompleted intent simulates interruption before CAS access.
    dbpath=work/'interrupted.db'
    shutil.copyfile(f['database'],dbpath)
    db=sqlite3.connect(dbpath)
    pre=f"owner-evidence/v2/{f['epoch']['epoch_id']}/{f['session_id']}/"
    head=json.loads(db.execute('SELECT value FROM kv WHERE key=?',(pre+'head',)).fetchone()[0])
    last=good['journal'][-1]
    binding=next(e['event']['binding'] for e in good['journal'] if e['event_type']=='owner.coverage_completed')
    body={**last,'revision':last['revision']+1,'previous_sha256':last['sha256'],'event_seq_before':head['event_seq'],
        'event_seq_after':head['event_seq'],'event_seq':head['event_seq'],'event_type':'owner.coverage_intent',
        'event_id':'acp_interrupted','event':{'surface':'acp','operation_id':'acp_interrupted','operation':'commit','binding':binding},
        'message_mutations':[],'baseline':None,'source_gaps':[]}
    body.pop('sha256');body['sha256']=digest(packed(body))
    head.update(revision=body['revision'],sha256=body['sha256'])
    db.execute('INSERT INTO kv(key,value,time_created,time_updated) VALUES(?,?,?,?)',(pre+f"entry/{body['revision']:016}",packed(body),body['observed_at_ms'],body['observed_at_ms']))
    db.execute('UPDATE kv SET value=? WHERE key=?',(packed(head),pre+'head'));db.commit();db.close()
    interrupted=reader(dbpath,f['acp_root']).snapshot(f['session_id'])
    assert 'owner_acp_coverage_intent_unresolved' in {g['code'] for g in interrupted['gaps']}
    receipt['checks']['crash_intent_not_silently_current']='PASS'
    # Replace an original file in a new CAS copy. The canonical journal remains
    # valid, but current CAS corruption must not pass the current-owner fence.
    copied=work/'cas'
    if copied.exists():shutil.rmtree(copied)
    shutil.copytree(f['acp_root'],copied)
    source=next(copied.rglob('sources/*.json'))
    source.write_text('[{"role":"user","content":[{"type":"text","text":"candidate corruption"}]}]')
    corrupt=reader(f['database'],copied).snapshot(f['session_id'])
    assert 'acp_cas_history_not_bound' in {g['code'] for g in corrupt['gaps']}
    receipt['checks']['actual_current_cas_original_corruption_denied']='PASS'
    # Intact original files with an unjournaled official manifest revision.
    shutil.rmtree(copied);shutil.copytree(f['acp_root'],copied)
    manifest=next(copied.rglob('state.json'))
    value=json.loads(manifest.read_text());value['state']['revision']+=1
    # Official stable JSON is sorted recursively. Its digest is SHA256 stable.
    value['hash']=hashlib.sha256(json.dumps(value['state'],sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    manifest.write_text(json.dumps(value,separators=(',',':')))
    verifier=ACPReader(str(Path(shutil.which('bun')).resolve()),helper,copied,helper_sha256=hashlib.sha256(helper.read_bytes()).hexdigest(),executable_sha256=hashlib.sha256(Path(str(Path(shutil.which('bun')).resolve())).read_bytes()).hexdigest())
    official=verifier.read(binding['scope'],value['state']['identity'])
    assert official['revision']==value['state']['revision']
    stale=reader(f['database'],copied).snapshot(f['session_id'])
    assert 'acp_cas_history_not_bound' in {g['code'] for g in stale['gaps']}
    receipt['checks']['unjournaled_current_manifest_denied']='PASS'
    receipt['status']='PASS'
    (BASE/'evidence/acp-reader-integration.json').write_text(json.dumps(receipt,indent=2))
    print(json.dumps(receipt))

if __name__=='__main__':main()
