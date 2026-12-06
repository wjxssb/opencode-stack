"""Atomic capture, privacy history and deletion fences, without model calls."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engmem import config, epoch
from engmem.admission import evaluate, revision
from engmem.coordinator import Coordinator
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.store import Store, digest


class Reader:
    def __init__(self,snapshot):self.value=snapshot;self.change=None;self.heads={0:None}
    def snapshot(self,sid,consumer=None):
        result=copy.deepcopy(self.value)
        if self.change:
            self.change(self.value);self.change=None
        if consumer is not None:
            # As the owner reader: material after the consumer's revision, chained to the head it saw there.
            mark=result['watermark'];after=consumer.after(sid)
            self.heads[mark['journal_revision']]=mark['journal_head_sha256']
            if after<mark['journal_revision']:
                consumer.entry(sid,{'revision':after+1,'previous_sha256':self.heads.get(after)})
                for mutation in result.get('mutations') or []:
                    if mutation['owner_proof']['journal_revision']>after:consumer.mutation(sid,mutation)
        return result
    def probe(self,ids):return digest([ids,self.value])


class CoordinatorBoundary(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.scope=resolve('test-account',self.root)
        self.cfg=config.load(self.root/'none.json')
        self.cfg.update(account_id='test-account',state_dir=str(self.root))
        self.cfg['hindsight'].update(service_instance_id='attempt4-component-fresh',privacy_epoch=2)
        self.receipt=epoch.create(t0_unix_ms=1000,mode='QUALIFICATION',owner={'exe_sha256':'a'*64},
            memory_release={'source':'component'},privacy_policy='engmem-privacy/2',schema_version=3,
            capture_cursor_start={'event_seq':0},scope_policy={'scope':self.scope.as_dict()},
            hindsight_namespace='attempt4-component-fresh',sop_generation='test-sop',code_provider_generation='test-code')
        self.cfg['trusted_memory_epoch']=self.receipt
        self.store=Store(self.root/'store.db');self.addCleanup(self.store.close)
        self.store.bind_privacy_namespace('attempt4-component-fresh',2)
        self.snap={'consistent':True,'epoch':self.receipt,'trust_state':'TRUSTED_POST_T0',
            'scope_observation':{'status':'ATTESTED','scope':self.scope.as_dict()},'ancestors':[],'gaps':[],
            'session':{'id':'ses_test','project_id':'p','title':'test','time_created':1000,'time_updated':1100},
            'privacy_complete':True,'privacy_inputs':[],'mutations':[],
            'watermark':{'journal_revision':1,'journal_head_sha256':'b'*64,'projection_sha256':'c'*64,'frames_sha256':'d'*64}}
        self.reader=Reader(self.snap)
        self.coordinator=Coordinator(self.cfg,self.store,self.reader,Redactor(b'r'*32))

    def add(self,mid,kind,data,rev=1,op='upsert',derived=None):
        row={'id':mid,'session_id':'ses_test','type':kind,'seq':rev,'time_created':1000+rev,
             'time_updated':1000+rev,'data':{'time':{'created':1000+rev},**data}}
        sha=digest(row)
        proof={'epoch_id':self.receipt['epoch_id'],'source_hash':sha,'observed_at_ms':1000+rev,
            'journal_revision':rev,'owner_event_seq':rev,'event_id':'event_'+str(rev),
            'journal_head_sha256':digest(['entry',rev]),'entry_sha256':digest(['entry',rev]),
            'scope':self.scope.as_dict(),'origin_status':'TRUSTED_POST_T0'}
        mutation={'op':op,'message_id':mid,'row':row,'source_hash':sha,'owner_proof':proof,
                  'trust_status':'TRUSTED_POST_T0','derived_from':derived or []}
        self.snap['mutations'].append(mutation)
        self.snap['privacy_inputs'].append({'row_json':json.dumps(row)})
        self.snap['watermark']['journal_revision']=rev
        self.snap['watermark']['journal_head_sha256']=digest(['head',rev])
        return mutation

    def sync(self):return self.coordinator.sync('ses_test',str(self.root))

    def test_records_episode_outbox_and_admission_commit_together(self):
        self.add('msg_user','user',{'text':'Remember port 19357'},1)
        self.add('msg_idle','idle',{'outcome':'success'},2)
        result=self.sync();self.assertEqual(result['state'],'CURRENT')
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],2)
        self.assertEqual(self.store.q('SELECT count(*) FROM deliveries')[0][0],1)
        self.assertTrue(evaluate(self.snap,self.store.admission('ses_test'),self.scope,trusted_epoch=self.receipt)['allowed'])
        ep=self.store.episode(self.store.q('SELECT episode_id FROM episodes')[0][0])
        self.assertEqual(ep['trust_epoch_id'],self.receipt['epoch_id'])

    def test_crash_before_admission_rolls_back_records_outbox_and_cursor(self):
        self.add('msg_user','user',{'text':'Remember bounded retry'},1)
        self.add('msg_idle','idle',{'outcome':'success'},2)
        with patch.object(self.store,'set_admission',side_effect=RuntimeError('crash')):
            with self.assertRaises(RuntimeError):self.sync()
        for table in ('evidence','episodes','deliveries','admission','streams'):
            self.assertEqual(self.store.q('SELECT count(*) FROM '+table)[0][0],0,table)
        self.assertEqual(self.sync()['state'],'CURRENT')

    def test_replay_with_new_observation_time_has_same_immutable_identity(self):
        self.add('msg_user','user',{'text':'Remember retry'},1)
        self.sync()
        with self.store.tx() as db:db.execute('DELETE FROM streams')
        self.assertEqual(self.sync()['inserted'],0)
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],1)

    def test_deleted_private_before_image_quarantines_without_persisting_body(self):
        self.add('msg_user','user',{'text':'Visible engineering request'},1)
        self.snap['privacy_inputs'].append({'prior_row_json':json.dumps({'data':{'text':'/private personal material'}})})
        self.assertEqual(self.sync()['state'],'QUARANTINED')
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],0)
        for table,field in [('gaps','report_json'),('admission','counts_json')]:
            self.assertNotIn('personal material',str(self.store.q('SELECT '+field+' FROM '+table)))

    def test_deleted_credential_before_image_redacts_bare_echo(self):
        self.add('msg_user','user',{'text':'The old value was deltaVeryPrivateValue'},1)
        self.snap['privacy_inputs'].append({'prior_row_json':json.dumps({'data':{'api_key':'deltaVeryPrivateValue'}})})
        self.assertEqual(self.sync()['state'],'CURRENT')
        record=self.store.session_records('ses_test')[0]
        self.assertNotIn('deltaVeryPrivateValue',json.dumps(record))
        self.assertIn('REDACTED',record['content'])

    def test_owner_metadata_private_revision_withdraws_previously_public_episode(self):
        self.add('msg_user','user',{'text':'Public before owner privacy revision'},1)
        self.add('msg_idle','idle',{'outcome':'success'},2);self.sync()
        self.snap['privacy_inputs'].append({'before_session':{'metadata':{'privacy':'private'}}})
        self.assertEqual(self.sync()['state'],'QUARANTINED')
        self.assertEqual(self.store.q('SELECT status FROM episodes')[0][0],'deleted')
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries WHERE action='retain' AND state='pending'")[0][0],0)

    def test_identical_owner_export_skips_replay_until_any_input_changes(self):
        self.add('msg_user','user',{'text':'Remember port 19357'},1)
        self.add('msg_idle','idle',{'outcome':'success'},2)
        first=self.sync();self.assertEqual((first['state'],first['path']),('CURRENT','replayed'))
        self.assertIsInstance(first['lag_ms'],int)
        before=self.store.q('SELECT owner_revision,updated_at FROM admission')
        with patch.object(self.coordinator.redactor,'scoped',side_effect=AssertionError('replayed')):
            self.assertEqual(self.sync(),{'allowed':True,'state':'CURRENT','owner_revision':before[0][0],'inserted':0,'path':'unchanged'})
        self.assertEqual(self.store.q('SELECT owner_revision,updated_at FROM admission'),before)
        replayed=lambda:patch.object(self.coordinator.redactor,'scoped',wraps=self.coordinator.redactor.scoped)
        # Privacy input outside the watermark, a tombstone that could reach this
        # session, and a non-CURRENT admission row each force the full path.
        self.snap['privacy_inputs'].append({'before_session':{'metadata':{'note':'unchanged watermark'}}})
        with replayed() as spy:self.assertEqual(self.sync()['state'],'CURRENT');spy.assert_called()
        with replayed() as spy:self.sync();spy.assert_not_called()
        with self.store.tx() as db:self.store.add_lineage(db,'ev_other_child','ev_other_parent','derived')
        with replayed() as spy:self.sync();spy.assert_not_called()
        # Another session's deletion leaves this one alone, until something traces to it or cannot be traced at all.
        with self.store.tx() as db:self.store.add_tombstone(db,'session:ses_other',None,'owner_session_deleted')
        with replayed() as spy:self.sync();spy.assert_not_called()
        with self.store.tx() as db:self.store.add_lineage(db,'ev_late_descendant','session:ses_other','derived')
        with replayed() as spy:self.sync();spy.assert_called_once()
        with replayed() as spy:self.sync();spy.assert_not_called()
        with self.store.tx() as db:
            self.store.add_lineage(db,'owner:epoch:ses_test:msg:hash','session:ses_third','derived')
            self.store.add_tombstone(db,'session:ses_third',None,'owner_session_deleted')
        with replayed() as spy:self.sync();spy.assert_called_once()
        with replayed() as spy:self.sync();spy.assert_not_called()
        with self.store.tx() as db:self.store.add_tombstone(db,'session:ses_test',None,'owner_session_deleted')
        with replayed() as spy:self.sync();spy.assert_called()
        with self.store.tx() as db:self.store.set_admission(db,'ses_test',self.scope.as_dict(),before[0][0],2,'LAGGING','test',
                                                            trust_epoch_id=self.receipt['epoch_id'])
        with replayed() as spy:self.assertEqual(self.sync()['state'],'CURRENT');spy.assert_called()
        with replayed() as spy:self.sync();spy.assert_not_called()
        self.cfg['capture']['full_resync_seconds']=0
        with replayed() as spy:self.sync();spy.assert_called_once()
        self.cfg['capture']['full_resync_seconds']=30
        with patch.object(self.reader,'probe',side_effect=OSError('owner busy')),replayed() as spy:
            self.assertEqual(self.sync()['state'],'CURRENT');spy.assert_called_once()

    def test_identical_export_after_scope_change_is_not_admitted(self):
        self.add('msg_user','user',{'text':'Remember port 19357'},1)
        self.assertEqual(self.sync()['state'],'CURRENT')
        with patch('engmem.scope.resolve',return_value=resolve('other-account',self.root)):
            self.assertNotEqual(self.sync()['state'],'CURRENT')

    def test_mutation_during_capture_cannot_publish_current_or_partial_data(self):
        self.add('msg_user','user',{'text':'Remember exact owner revision'},1)
        self.reader.change=lambda value:value['watermark'].update(frames_sha256='e'*64)
        self.assertEqual(self.sync()['state'],'LAGGING')
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],0)
        self.assertEqual(self.sync()['state'],'CURRENT')

    def test_attachment_admits_its_text_and_a_reference(self):
        # An attachment body is never record content and no longer denies the session;
        # the record says it existed and where the original is.
        self.add('msg_user','user',{'text':'Attachment','files':[{'path':'missing'}]},1)
        self.assertEqual(self.sync()['state'],'CURRENT')
        contents=[json.loads(r[0]).get('content') for r in self.store.q('SELECT record_json FROM evidence')]
        self.assertIn('Attachment\n[attached file (missing); bytes not stored in memory]',contents)

    def test_gap_unknown_message_legacy_and_scope_change_deny(self):
        self.add('msg_odd','mystery-kind',{'text':'unknown shape'},1)
        self.assertEqual(self.sync()['state'],'GAP')
        self.snap['trust_state']='LEGACY_QUARANTINED'
        self.assertEqual(self.sync()['state'],'QUARANTINED')
        self.snap['trust_state']='TRUSTED_POST_T0'
        self.snap['scope_observation']['scope']={**self.scope.as_dict(),'branch_id':'foreign'}
        self.assertEqual(self.sync()['state'],'GAP')
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],0)

    def test_unchanged_gap_is_not_replayed_until_input_changes_or_age(self):
        self.add('msg_odd','mystery-kind',{'text':'unknown shape'},1)
        self.assertEqual(self.sync()['state'],'GAP')
        replayed=lambda:patch.object(self.reader,'snapshot',wraps=self.reader.snapshot)
        with replayed() as spy:
            again=self.sync();spy.assert_not_called()
        self.assertEqual((again['state'],again['allowed'],again['path']),('GAP',False,'denial_unchanged'))
        # Any owner change replays: here it resolves the gap and admits.
        self.snap['mutations'].clear();self.snap['privacy_inputs'].clear()
        self.add('msg_user','user',{'text':'Known shape now'},1)
        # A different journal is a different hash chain: its head cannot repeat the old one.
        self.snap['watermark']['journal_head_sha256']=digest(['rewritten',1])
        with replayed() as spy:self.assertEqual(self.sync()['state'],'CURRENT');spy.assert_called()
        self.snap['trust_state']='LEGACY_QUARANTINED'
        self.assertEqual(self.sync()['state'],'QUARANTINED')
        self.cfg['capture']['full_resync_seconds']=0
        with replayed() as spy:self.assertEqual(self.sync()['state'],'QUARANTINED');spy.assert_called_once()
        self.cfg['capture']['full_resync_seconds']=30
        # A changed persisted denial (another writer) is never reused.
        with self.store.tx() as db:self.store.set_admission(db,'ses_test',self.scope.as_dict(),'',2,'GAP','other',
                                                            trust_epoch_id=self.receipt['epoch_id'])
        with replayed() as spy:self.assertEqual(self.sync()['state'],'QUARANTINED');spy.assert_called_once()

    def test_legacy_owner_origin_quarantines_without_replay_or_rewrite(self):
        self.reader.legacy_origin=lambda sid:True
        with patch.object(self.reader,'snapshot',side_effect=AssertionError('replayed legacy history')):
            first=self.sync()
            self.assertEqual((first['state'],first['allowed'],first['path']),('QUARANTINED',False,'legacy_quarantined'))
            row=self.store.admission('ses_test')
            self.assertEqual((row['state'],row['reason'],row['trust_epoch_id']),
                             ('QUARANTINED','legacy_or_unverified_owner_origin',self.receipt['epoch_id']))
            with patch.object(self.store,'set_admission',side_effect=AssertionError('rewrote unchanged denial')):
                self.assertEqual(self.sync()['path'],'legacy_quarantined')
        self.assertEqual(self.store.q('SELECT count(*) FROM evidence')[0][0],0)
        # A trusted head takes the full path; a failing cheap check never admits by itself.
        self.add('msg_user','user',{'text':'Trusted after T0'},1)
        self.reader.legacy_origin=lambda sid:False
        self.assertEqual(self.sync()['state'],'CURRENT')
        self.reader.legacy_origin=lambda sid:(_ for _ in ()).throw(OSError('owner busy'))
        self.snap['trust_state']='LEGACY_QUARANTINED'
        self.assertEqual(self.sync()['state'],'QUARANTINED')

    def test_session_tombstone_retracts_episode_and_future_descendants(self):
        first=self.add('msg_user','user',{'text':'Remember safe rollback'},1)
        self.add('msg_idle','idle',{'outcome':'success'},2);self.sync()
        original=self.store.session_records('ses_test')[0]
        self.snap.update(session=None,last_session=self.snap['session'],deleted=True)
        self.assertEqual(self.sync()['state'],'QUARANTINED')
        self.assertIn(original['evidence_id'],self.store.tombstoned([original['evidence_id']]))
        self.assertEqual(self.store.q('SELECT status FROM episodes')[0][0],'deleted')
        with self.store.tx() as db:
            self.store.add_lineage(db,'late_descendant',original['evidence_id'],'derived_from')
            self.store.add_lineage(db,'later_descendant','late_descendant','derived_from')
        self.assertEqual(self.store.tombstoned(['late_descendant','later_descendant']),{'late_descendant','later_descendant'})
        self.assertEqual(self.store.q("SELECT count(*) FROM deliveries WHERE action='delete' AND state='pending'")[0][0],2)

    def test_structured_native_summary_lineage_and_deletion_are_transitive(self):
        first=self.add('msg_user','user',{'text':'Canonical source'},1)
        ref={'session_id':'ses_test','message_id':'msg_user','source_hash':first['source_hash']}
        self.add('msg_summary','compaction',{'summary':'Repeated canonical source'},2,derived=[ref])
        self.sync();records=self.store.session_records('ses_test')
        source=next(r for r in records if r['message_id']=='msg_user')
        summary=next(r for r in records if r['message_id']=='msg_summary')
        self.assertFalse(summary['independent'])
        with self.store.tx() as db:self.store.add_tombstone(db,source['evidence_id'],None,'source_deleted')
        self.assertIn(summary['evidence_id'],self.store.tombstoned([summary['evidence_id']]))

    def test_same_message_revision_retains_temporal_identity_and_single_current_value(self):
        self.add('msg_user','user',{'text':'Port 19357'},1)
        self.add('msg_user','user',{'text':'Port 19358 supersedes 19357'},2)
        self.sync();records=self.store.session_records('ses_test')
        self.assertEqual(len(records),2)
        old=next(r for r in records if r['content']=='Port 19357')
        self.assertTrue(self.store.live_at(old['evidence_id'],1.0015))
        self.assertFalse(self.store.live_at(old['evidence_id'],1.003))
        self.assertFalse(self.store.tombstoned([old['evidence_id']]))

    def test_runtime_recall_derived_chain_and_real_tool_causal_deletion(self):
        self.add('msg_source','user',{'text':'Canonical rollback constraint'},1)
        self.sync();source=self.store.session_records('ses_test')[0]
        inputs=[source['evidence_id']]
        for rev,mid,kind,data in [
            (2,'msg_repeat','assistant',{'content':[{'type':'text','text':'Repeated rollback constraint'}]}),
            (3,'msg_native','compaction',{'summary':'Repeated rollback constraint'}),
            (4,'msg_acp','context-compressed',{'summary':'Repeated rollback constraint'}),
        ]:
            m=self.add(mid,kind,data,rev);m['memory_source_ids']=inputs
            m['runtime_frame_refs']=[{'source_ids':inputs,'scope':'main'}]
        # Execution is a new independent receipt, with memory as causal input.
        m=self.add('msg_tool','shell',{'command':'printf verified','output':'verified','exit':0,
            'status':'completed','time':{'created':1005,'completed':1006}},5)
        m['memory_source_ids']=inputs
        self.sync();records=self.store.session_records('ses_test')
        derived=[r for r in records if r['message_id'] in ('msg_repeat','msg_native','msg_acp')]
        self.assertEqual(len(derived),3)
        self.assertTrue(all(not r['independent'] and r['memory_origin'] for r in derived))
        with self.store.tx() as db:self.store.add_tombstone(db,source['evidence_id'],None,'canonical source deleted')
        ids=[r['evidence_id'] for r in records]
        self.assertEqual(self.store.tombstoned(ids),set(ids))

    def test_manual_recall_result_links_later_repeat_and_survives_replay(self):
        self.add('msg_source','user',{'text':'Canonical port observation'},1);self.sync()
        source=self.store.session_records('ses_test')[0]
        frame={'type':'ENGINEERING_MEMORY','version':1,'status':'available','scope':self.scope.as_dict(),
            'binding':{'session_id':'ses_test','trust_epoch_id':self.receipt['epoch_id'],
                       'admission_state':'CURRENT','privacy_policy':'engmem-privacy/2'},
            'sources':[{'id':source['evidence_id'],'source_hash':source['source_hash'],'scope':self.scope.as_dict()}]}
        self.add('msg_manual','assistant',{'content':[{'type':'tool','id':'call_manual','name':'engineering_memory_recall',
            'state':{'status':'completed','input':{'query':'recorded port'},'metadata':{'memory_origin':True},
                     'content':[{'type':'text','text':json.dumps(frame)}]}}]},2)
        self.add('msg_repeat','assistant',{'content':[{'type':'text','text':'Repeat attributed historical port'}]},3)
        self.sync();records=self.store.session_records('ses_test')
        recalled=next(r for r in records if r['event_type']=='memory_recall')
        repeated=next(r for r in records if r['message_id']=='msg_repeat')
        self.assertIn(source['evidence_id'],recalled['derived_from'])
        self.assertIn(source['evidence_id'],repeated['derived_from'])
        self.assertFalse(repeated['independent'])
        with self.store.tx() as db:db.execute('DELETE FROM streams')
        self.assertEqual(self.sync()['inserted'],0)
        with self.store.tx() as db:self.store.add_tombstone(db,source['evidence_id'],None,'deleted')
        self.assertTrue({recalled['evidence_id'],repeated['evidence_id']} <= self.store.tombstoned([r['evidence_id'] for r in records]))

    def test_manual_recall_prose_and_foreign_epoch_cannot_create_references(self):
        raw={'event_type':'memory_recall','tool_name':'engineering_memory_recall','content':'ev_'+'a'*64}
        self.assertEqual(self.coordinator._manual_recall_inputs(raw,'ses_test',self.scope),[])
        raw['content']=json.dumps({'type':'ENGINEERING_MEMORY','version':1,'status':'available',
            'scope':self.scope.as_dict(),'binding':{'session_id':'ses_test','trust_epoch_id':'foreign','admission_state':'CURRENT',
                'privacy_policy':'engmem-privacy/2'},'sources':[{'id':'ev_'+'a'*64,'source_hash':'b'*64,'scope':self.scope.as_dict()}]})
        self.assertEqual(self.coordinator._manual_recall_inputs(raw,'ses_test',self.scope),[])

    def test_stdout_or_foreign_owner_event_cannot_attest_validator(self):
        command='python3 pinned_validator.py';binding='e'*64
        # Recreate a normal qualified epoch whose owner binds the operator config.
        body={k:v for k,v in self.receipt.items() if k not in ('epoch_id','receipt_sha256','created_at')}
        body['owner']={**body['owner'],'operator_binding_sha256':binding}
        self.receipt=epoch.create(**{k:body[k] for k in ('t0_unix_ms','mode','owner','memory_release','privacy_policy','schema_version','capture_cursor_start','scope_policy','hindsight_namespace','sop_generation','code_provider_generation')})
        self.cfg['trusted_memory_epoch']=self.receipt
        self.store=Store(self.root/'validator-store.db');self.addCleanup(self.store.close)
        self.coordinator=Coordinator(self.cfg,self.store,self.reader,Redactor(b'r'*32))
        self.snap['epoch']=self.receipt
        identity={'observer':'native_owner','verified':True,'operator_binding_sha256':binding,
            'command_sha256':hashlib.sha256(command.encode()).hexdigest(),
            'validator_sha256':'f'*64,'validator_sha256_before':'f'*64,'validator_sha256_after':'f'*64}
        for rev,mid,event,origin,change in [
            (1,'msg_ok','session.shell.ended','native_revision',{}),
            (2,'msg_replay','session.shell.ended','fork_copy',{}),
            (3,'msg_wrong_event','session.shell.started','native_revision',{}),
            (4,'msg_changed','session.shell.ended','native_revision',{'validator_sha256_after':'a'*64}),
        ]:
            m=self.add(mid,'shell',{'command':command,'output':json.dumps(identity),'exit':0,'status':'completed',
                'time':{'created':1000+rev,'completed':1001+rev},'metadata':{'owner_execution_identity':{**identity,**change}}},rev)
            m['owner_proof']['owner_event_type']=event;m['origin']={'kind':origin}
        self.sync();records=[r for r in self.store.session_records('ses_test') if r['evidence_class']=='TOOL_RESULT']
        self.assertEqual(len(records),4)
        self.assertEqual([r['message_id'] for r in records if r.get('execution_identity')],['msg_ok'])
