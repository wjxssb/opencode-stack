"""Actual foreground native tool output and producer-attested recovery CAS.

Only the already owned qualification host is touched. The model transport is
scripted, and the real shell tool executes a fixed local stdout-only command.
No memory backend/model call or production configuration change occurs.
"""
import argparse,json,os,sys,threading
from pathlib import Path
from types import SimpleNamespace
from handoff_client import Client,ROOT
from lifecyclelib import LabServer,FixtureHandler
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.coordinator import configured_owner_reader
from engmem.store import Store
import subprocess

COMMAND='python3 -c "for n in range(2400): print(\'RECOVERY_ROW\',n,\'original native output material\')"'

def run(config,output):
    os.umask(0o077);cl=Client();cfg=C.load(config);out=Path(output).absolute()
    if out.exists() or not out.is_relative_to(ROOT/'production/attempt4/owner/evidence'):
        raise ValueError('fresh_candidate_output_required')
    out.mkdir(mode=0o700);owner_config=cl.run/'config/opencode.json';original=owner_config.read_bytes()
    report={'status':'IN_PROGRESS','model_calls':0,'provider':'SCRIPTED_NOT_QUALITY','epoch_id':cl.epoch['epoch_id']}
    wires=[];lab=SimpleNamespace(wires=wires);phase={'n':0}
    def reply(body):
        phase['n']+=1
        if phase['n']==1:
            if 'shell' not in [t.get('function',{}).get('name') for t in body.get('tools',[])]:
                raise RuntimeError('native_shell_not_advertised')
            return {'call':{'id':'call_native_full_output','name':'shell',
                           'arguments':{'command':COMMAND,'timeout':10000,'background':False}}}
        return {'text':'The native tool returned. This scripted acknowledgment is not independent validation.'}
    lab.model_reply=reply;server=LabServer(('127.0.0.1',0),FixtureHandler);server.role='model';server.lab=lab
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        host=json.loads(original);definition=json.loads(json.dumps(host['providers']['fixture']))
        definition['settings']['baseURL']='http://127.0.0.1:'+str(server.server_address[1])+'/v1'
        host['providers']['full_output_fixture']=definition
        host['permissions'].append({'action':'shell','resource':'*','effect':'allow'})
        owner_config.write_text(json.dumps(host));cl.request('POST','/api/location/reload',None)
        sid=cl.request('POST','/api/session',{'title':'Actual foreground full-output recovery qualification',
            'location':{'directory':cl.directory},'model':{'providerID':'full_output_fixture','id':'mock'}})['data']['id']
        report['session_id']=sid;cl.prompt(sid,'Execute the fixed stdout-only recovery qualification command once.',timeout=40)
        captured=subprocess.run([sys.executable,'-B',str(ROOT/'production/attempt4/capture_gold_session.py'),
            '--config',str(config),'--session-id',sid],capture_output=True,text=True,timeout=120)
        report['capture']=json.loads(captured.stdout)
        snapshot=configured_owner_reader(cfg).snapshot(sid)
        (out/'native-snapshot.json').write_text(json.dumps(snapshot,ensure_ascii=False,indent=2))
        report['gaps']=snapshot['gaps'];report['recovered_assets']=[{k:v for k,v in a.items() if k not in ('text','content_bytes')}
            for a in snapshot.get('privacy_inputs',[]) if isinstance(a,dict) and a.get('kind')=='native_full_output']
        store=Store(Path(cfg['state_dir'])/'store.db',readonly=True)
        try:
            rows=[r for r in store.session_records(sid) if r['evidence_class']=='TOOL_RESULT']
            report['tool_results']=[{'id':r['evidence_id'],'source_hash':r['source_hash'],
                'content_bytes':len(json.dumps(r['content'],ensure_ascii=False).encode()),'completion_state':r.get('completion_state')} for r in rows]
        finally:store.close()
        receipts=[]
        def visit(value):
            if isinstance(value,dict):
                if value.get('outputReceipt'):receipts.append({'outputPath':value.get('outputPath'),'outputReceipt':value['outputReceipt']})
                for x in value.values():visit(x)
            elif isinstance(value,list):
                for x in value:visit(x)
        for m in snapshot['mutations']:visit(m['row'])
        report['producer_receipts']=receipts
        if snapshot['gaps'] or not any(r['outputReceipt'].get('bytes',0)>50000 for r in receipts) or not report['recovered_assets']:
            raise RuntimeError('actual_producer_attested_captured_bytes_missing')
        if report['capture'].get('status')=='CURRENT':
            if captured.returncode or not rows:raise RuntimeError('current_output_not_canonical')
            report['status']='PASS_ACTUAL_NATIVE_PRODUCER_FULL_OUTPUT_CAPTURE'
        elif report['capture'].get('status')=='GAP' and report['capture'].get('reason')=='tool_output_truncated_by_host':
            # The receipt attests the captured preview. Native Shell already
            # bounded stdout, so the omitted original is not a complete source.
            # Preserve the canonical GAP; recovered bytes grant no admission.
            report.update(status='PASS_ACTUAL_ATTESTED_CAPTURED_BYTES_AND_EXPLICIT_GAP',
                          full_original_stdout_replay='NOT_PROVEN_PRODUCER_PARTIAL',automatic_recall_allowed=False)
        else:raise RuntimeError('partial_output_not_correctly_quarantined')
        cl.fence()
    except BaseException as e:
        report.update(status='FAIL_ACTUAL_NATIVE_FULL_OUTPUT_CAPTURE',error_type=type(e).__name__,error=str(e)[:160]);raise
    finally:
        owner_config.write_bytes(original)
        try:cl.request('POST','/api/location/reload',None)
        except Exception:report['restore_reload']='FAILED'
        server.shutdown();server.server_close()
        (out/'provider-wires.json').write_text(json.dumps(wires,ensure_ascii=False,indent=2))
        (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'model_calls':0}))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--config',required=True);p.add_argument('--output',required=True)
    p.add_argument('--root-go',required=True,action='store_true');a=p.parse_args();run(a.config,a.output)
