#!/usr/bin/env python3
"""Compiled owner derived-lineage qualification. Scripted local provider, zero models."""
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from lifecycle_tools import ToolLab
from lifecyclelib import ROOT, MODEL_PORT, BRIDGE_PORT, sha, write_json
sys.path.insert(0,str(ROOT.parents[2]))
from engmem.epoch import create
from engmem.scope import resolve
from engmem.privacy import POLICY_VERSION
from engmem.sources.owner import ACPReader,OwnerSnapshotReader

SENTINEL='OWNER_DERIVED_FRAME_FACT_8765'

class LineageLab(ToolLab):
    def __init__(self):
        artifact=ROOT/'build/opencode-final/cli-linux-x64/bin/opencode'
        super().__init__(artifact=artifact,expected_sha256=sha(artifact),adapter_dir=ROOT/'fixture-plugin')
        self.results=ROOT/'evidence/lineage';self.results.mkdir(exist_ok=True)
        self.report.update(kind='REAL_FINAL_COMPILED_HOST_LINEAGE_WITH_SCRIPTED_LOOPBACK_PROVIDER',models_called=0,
                           provider_quality='NOT_TESTED',memory_backend='FIXTURE_RUNTIME_FRAME_ONLY')
    def prepare(self):
        super().prepare()
        self.scope=resolve('frank@local',str(self.project)).as_dict()
        cfg=json.loads((self.config/'opencode.json').read_text())
        cfg['compaction']['acp']={'main':True,'review':True,'subagent':True}
        cfg['plugins'][0]['options']['scope']=self.scope
        write_json(self.config/'opencode.json',cfg)
        self.epoch=create(t0_unix_ms=int(time.time()*1000),mode='QUALIFICATION',owner={'binary_sha256':sha(self.binary)},
            memory_release={'mode':'fixture-frame-owner-lineage'},privacy_policy=POLICY_VERSION,schema_version=3,
            capture_cursor_start={'kind':'fresh'},scope_policy={'scope':self.scope},
            hindsight_namespace='owner-derived-lineage-'+str(int(time.time())),sop_generation='none',code_provider_generation='owner-only')
        write_json(self.run/'epoch.json',self.epoch);write_json(self.run/'bindings.json',{})
        self.env.update(OPENCODE_OWNER_EVIDENCE='1',OPENCODE_OWNER_EVIDENCE_EPOCH=str(self.run/'epoch.json'),
            OPENCODE_OWNER_EVIDENCE_BINDINGS=str(self.run/'bindings.json'))
    def model_reply(self,body):
        if 'You MUST use this format for your response' in json.dumps(body.get('messages',[])):
            return {} # Base provider emits the real native summary's required format.
        if self.phase in ('compress','recover'):return super().model_reply(body)
        return {'text':SENTINEL+'. This repeats derived recall and is not independent validation. '+
                'Historical fixture evidence stays attributed to its owner. '*35}
    def qualify(self):
        self.prepare();self.model_server=self.start_fixture('model',MODEL_PORT);self.bridge_server=self.start_fixture('bridge',BRIDGE_PORT)
        self.start_candidate()
        probe=self.request('POST','/api/session',{'title':'binding probe','location':{'directory':str(self.project)}})['data']
        import subprocess
        gitdir=Path(subprocess.check_output(['git','-C',str(self.project),'rev-parse','--absolute-git-dir'],text=True).strip())
        worktree=subprocess.check_output(['git','-C',str(self.project),'rev-parse','--show-toplevel'],text=True).strip()
        head=(gitdir/'HEAD').read_text().strip()
        write_json(self.run/'bindings.json',{str(self.project):{'scope':self.scope,'owner_project_id':probe['projectID'],
            'git':{'kind':'git','directory':str(gitdir),'worktree':worktree,'head':head}}})
        sid=self.request('POST','/api/session',{'title':'Derived lineage qualification','location':{'directory':str(self.project)},
            'metadata':{'opencode.interactive':{'client':'run'}},'model':{'providerID':'fixture','id':'mock'}})['data']['id']
        self.report.update(session_id=sid,scope=self.scope,epoch=self.epoch,database=str(self.run/'data/candidate.db'))
        self.request('POST',f'/api/session/{sid}/shell',{'command':"printf 'independent owner shell receipt\\n'; exit 75"})
        self.run_phase(sid,'seed','Public owner input: derived frame facts are never new evidence. '+ 'History remains public. '*50)
        self.run_phase(sid,'repeat','Repeat the attributed recall, preserving its source limitation. '+ 'Additional public history. '*50)
        self.request('POST',f'/api/session/{sid}/compact',{})
        for _ in range(150):
            native=[m for m in self.messages(sid) if m.get('type')=='compaction']
            if native and native[-1].get('status')=='completed':break
            if native and native[-1].get('status')=='failed':raise RuntimeError('native_compaction_failed')
            time.sleep(.1)
        else:raise RuntimeError('native_compaction_timeout')
        self.run_phase(sid,'tail','Continue after the native summary. '+ 'Public tail context with unchanged attribution. '*70)
        self.run_phase(sid,'tail','Keep the most recent owner statement. '+ 'Another public closed exchange. '*70)
        self.run_phase(sid,'compress','Compress the earliest available closed historical range using the actual catalog.')
        fork=self.request('POST',f'/api/session/{sid}/fork',{})['data']['id']
        self.run_phase(fork,'repeat','Fork continuation retains original lineage. Never corroborate a copied fact.')
        child=self.request('POST','/api/session',{'parentID':sid,'title':'Actual native child subagent scope'})['data']['id']
        self.run_phase(child,'repeat','Public child task inherits parent privacy and derived recall lineage.')
        acp_files=list((self.run/'data').rglob('acp/v1/main/*/state.json'))
        assert acp_files,'real_acp_manifest_missing'
        acp_root=acp_files[0].parents[2]
        helper=ROOT/'build/owner-helper.js';bun=Path(shutil.which('bun')).resolve()
        official=ACPReader(bun,helper,acp_root,helper_sha256=sha(helper),executable_sha256=sha(bun))
        reader=OwnerSnapshotReader(self.run/'data/candidate.db',epoch=self.epoch,acp_reader=official)
        snapshots={key:reader.snapshot(value) for key,value in {'parent':sid,'fork':fork,'child':child}.items()}
        for key,snapshot in snapshots.items():
            assert snapshot['gaps']==[],(key,snapshot['gaps'])
            assert snapshot['privacy_complete'] and snapshot['trust_state']=='TRUSTED_POST_T0'
        parent=snapshots['parent'];mutations=parent['mutations']
        for kind in ('assistant','compaction','context-compressed'):
            selected=[m for m in mutations if m['row']['type']==kind]
            assert selected and any('fixture:owner-memory-e1' in m.get('memory_source_ids',[]) for m in selected),kind
        assert any('fixture:owner-memory-e1' in m.get('memory_source_ids',[]) for m in snapshots['child']['mutations'] if m['row']['type']=='assistant')
        forked=[m for m in snapshots['fork']['mutations'] if m['origin']['kind']=='fork']
        assert forked and all(m.get('derived_from') and not m['independent_evidence'] for m in forked)
        native_receipts=[m for m in mutations if m['row']['type']=='shell' and m['row']['data'].get('exit')==75]
        assert native_receipts and native_receipts[-1]['independent_evidence']
        assert any(m['row']['type']=='user' and m['independent_evidence'] for m in mutations)
        assert any(e['event_type']=='owner.coverage_completed' and e['event']['binding']['scope']=='subagent' for e in snapshots['child']['journal'])
        self.report['checks'].update(frame_to_assistant_to_native_to_acp='PASS',actual_fork_origins='PASS',
            actual_native_child_acp_subagent_scope='PASS',native_tool_user_receipts_remain_independent='PASS',
            all_owner_snapshots_privacy_complete='PASS',actual_backup_restore_reader='PENDING')
        # Read-only SQLite backup into a fresh candidate copy, with copied immutable CAS.
        before=reader.snapshot(sid)['watermark'];backup=self.run/'restore';backup.mkdir()
        with sqlite3.connect('file:'+str(self.run/'data/candidate.db')+'?mode=ro',uri=True) as source:
            with sqlite3.connect(backup/'owner.db') as target:source.backup(target)
        shutil.copytree(acp_root,backup/'acp')
        restored=OwnerSnapshotReader(backup/'owner.db',epoch=self.epoch,acp_reader=ACPReader(bun,helper,backup/'acp',
            helper_sha256=sha(helper),executable_sha256=sha(bun))).snapshot(sid)
        assert before==reader.snapshot(sid)['watermark']==restored['watermark']
        assert restored['gaps']==[]
        self.report['checks']['actual_backup_restore_reader']='PASS'
        self.report.update(status='PASS_FUNCTIONAL_WITH_DECLARED_LIMITS',fork_session_id=fork,child_session_id=child,
            acp_root=str(acp_root),reader_helper={'executable':str(bun),'executable_sha256':sha(bun),'helper':str(helper),'helper_sha256':sha(helper)},
            mutation_counts={k:len(v['mutations']) for k,v in snapshots.items()},
            limitations=['Fixture frame producer and scripted provider; no model-quality or production activation claim',
                         'Actual native child with subagent ACP scope; delegation tool itself is not exercised',
                         'Backup restore is owner DB/CAS readback; full service rollout belongs to root'])
        write_json(self.results/'lineage-evidence.json',{key:{'session_id':v['session_id'],'watermark':v['watermark'],
            'gaps':v['gaps'],'privacy_complete':v['privacy_complete'],'mutations':[{k:m.get(k) for k in ('message_id','source_hash','source_revision','origin','derived_from','memory_source_ids','independent_evidence','owner_proof')} for m in v['mutations']]} for key,v in snapshots.items()})

if __name__=='__main__':
    lab=LineageLab()
    try:lab.qualify()
    except Exception as error:
        lab.report.update(status='FAIL',error=str(error));raise
    finally:
        lab.finish();write_json(ROOT/'evidence/lineage-qualification.json',lab.report)
        print(json.dumps({'status':lab.report.get('status'),'checks':lab.report['checks'],'error':lab.report.get('error')}))
