"""Canary contracts: actual pinned CPU counts/files, synthetic owner metadata.

These tests never call a native owner, provider, model, or production API.
Synthetic cryptographic lineage is a contract fixture, not native acceptance.
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from engmem import config as C
from engmem.admission import revision
from engmem.scope import resolve
from engmem.tokens import TokenCounter

PATH=Path(__file__).with_name('production_canary.py')
SPEC=importlib.util.spec_from_file_location('canary_actual_cpu_contract',PATH)
canary=importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(canary)


def encoded(frame):
    return json.dumps(frame,ensure_ascii=False,separators=(',',':'))


class CanaryFrameContracts(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.directory=str(self.root)
        self.cfg=C.load(self.root/'absent-config.json')
        self.counter=TokenCounter(self.cfg['opencode']['tokenizer_config'])
        self.model={'providerID':'zai-coding-plan','id':'glm-5.3-flash'}
        self.family=self.counter.family_for(self.model)[0]
        self.scope=resolve('component-account',self.directory,git=False).as_dict()
        self.epoch={'epoch_id':'component-epoch','privacy_policy':'engmem-privacy/2'}
        self.session='ses_component'
        self.execution={'session_id':self.session,'directory':self.directory,'scope':self.scope,
            'trust_epoch_id':self.epoch['epoch_id'],'privacy_policy':self.epoch['privacy_policy'],
            'owner_revision':'b'*64,'admission_state':'CURRENT'}
        self.frame={'type':'ENGINEERING_MEMORY','version':1,'status':'unavailable',
            'binding':{'session_id':self.session,'directory':self.directory},
            **{k:[] for k in canary.FRAME_SECTIONS},'sources':[],
            'reason':'recall_deadline','warnings':['recall_unavailable:deadline']}

    def count(self,frame):
        return self.counter.count(encoded(frame),self.family)

    def budget(self,frame,cap=5000):
        frame['budget']={'tokenizer':self.family,'cap_tokens':cap,'frame_tokens':0,'used_tokens':0}
        # Some numeric encodings cycle between two genuine token counts. Change
        # harmless fixture policy bytes until this actual tokenizer has a fixed
        # point; never substitute a fake counter or accept an unequal count.
        for padding in range(32):
            frame['budget']['policy']='component contract'+'.'*padding
            for _ in range(12):
                count=self.count(frame)
                if frame['budget']['frame_tokens']==count:return frame
                frame['budget']['frame_tokens']=count
        self.fail('real CPU count did not converge')

    def withdraw(self,frame=None,**kwargs):
        return canary.validate_code_withdrawal(frame or self.frame,self.session,self.directory,
            self.scope,self.epoch,self.counter,external_cap_tokens=1800,model=self.model,
            execution_context=kwargs.get('execution_context',self.execution))

    def current(self):
        source=self.root/'source.ts';source.write_text('export function generateID() {}\n')
        source_hash=hashlib.sha256(source.read_bytes()).hexdigest()
        frame={**copy.deepcopy(self.frame),'status':'available','scope':self.scope,'warnings':[]}
        frame.pop('reason');frame['binding'].update(trust_epoch_id=self.epoch['epoch_id'],admission_state='CURRENT')
        frame['sources']=[{'id':'code_component','class':'CURRENT_SOURCE','scope':self.scope,
            'record':'source.ts','source_hash':source_hash}]
        frame['current_code_context']=[{'root':self.directory,'freshness':'current',
            'dependency_manifest_hash':'a'*64,'source_ids':['code_component'],'definition':{'file':'source.ts'}}]
        return self.budget(frame)

    def positive(self,frame):
        return canary.validate_frame(frame,self.session,self.scope,self.epoch,None,None,self.counter,None,
            directory=self.directory,external_cap_tokens=5000,model=self.model)

    def test_bridge_deadline_missing_producer_epoch_budget_only_proves_safe_withdrawal(self):
        proof=self.withdraw()
        self.assertEqual(proof['frame_tokens'],self.count(self.frame))
        self.assertEqual(proof['cap_tokens'],1800)
        self.assertEqual(proof['producer_budget_proof'],'NOT_PROVIDED')
        self.assertEqual(proof['producer_admission_proof'],'NOT_PROVEN')
        self.assertEqual(proof['code_truth'],'NOT_PROVEN')
        self.assertEqual(proof['source_ids'],[])
        self.assertNotIn('trust_epoch_id',self.frame['binding'])
        self.assertNotIn('admission_state',self.frame['binding'])

    def test_owner_changed_during_capture_is_not_fabricated_CURRENT(self):
        frame=copy.deepcopy(self.frame);frame.update(reason='owner_changed_during_capture',warnings=[],admission_state='LAGGING')
        proof=self.withdraw(frame)
        self.assertEqual(proof['reason'],'owner_changed_during_capture')
        self.assertEqual(proof['code_truth'],'NOT_PROVEN')
        frame['binding']['admission_state']='CURRENT'
        with self.assertRaisesRegex(ValueError,'official_bridge_withdrawal_reason_required'):self.withdraw(frame)

    def test_missing_external_fresh_execution_proof_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'fresh_native_execution'):
            self.withdraw(execution_context=None)
        for field in ('session_id','directory','scope','trust_epoch_id','admission_state','owner_revision'):
            execution=copy.deepcopy(self.execution);execution[field]='foreign'
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,'fresh_native_execution'):
                self.withdraw(execution_context=execution)

    def test_present_scope_epoch_and_requester_cannot_contradict_empty_frame(self):
        for key in ('session_id','directory','trust_epoch_id','privacy_policy'):
            frame=copy.deepcopy(self.frame);frame['binding'][key]='foreign'
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'binding_mismatch'):self.withdraw(frame)
        frame=copy.deepcopy(self.frame);frame['scope']={**self.scope,'branch':'foreign'}
        with self.assertRaisesRegex(ValueError,'binding_mismatch'):self.withdraw(frame)

    def test_all_sections_sources_and_payload_fields_are_empty(self):
        for key in (*canary.FRAME_SECTIONS,'sources'):
            for value in ([{'id':'forbidden'}],None,{}):
                frame=copy.deepcopy(self.frame);frame[key]=value
                with self.subTest(key=key,value=value),self.assertRaisesRegex(ValueError,'no_memory_items_or_sources'):
                    self.withdraw(frame)
        frame=copy.deepcopy(self.frame);frame['text']='hidden payload'
        with self.assertRaisesRegex(ValueError,'official_bridge_withdrawal_shape'):self.withdraw(frame)

    def test_unknown_reason_and_false_reason_warning_pair_are_rejected(self):
        frame=copy.deepcopy(self.frame);frame['reason']='unreviewed_failure'
        with self.assertRaisesRegex(ValueError,'official_bridge_withdrawal_reason'):self.withdraw(frame)
        frame=copy.deepcopy(self.frame);frame['warnings']=['code_unavailable:deadline']
        with self.assertRaisesRegex(ValueError,'official_bridge_withdrawal_reason'):self.withdraw(frame)

    def test_whole_native_frame_count_cannot_exceed_external_request_cap(self):
        frame=copy.deepcopy(self.frame);frame['binding']['owner_revision']='b'*64
        frame['binding']['directory']=self.directory+'x'*6000
        # Keep the request tuple exact while increasing actual serialized bytes.
        directory=frame['binding']['directory'];execution={**self.execution,'directory':directory}
        self.assertGreater(self.count(frame),100)
        with self.assertRaisesRegex(ValueError,'token_budget_not_verified'):
            canary.validate_code_withdrawal(frame,self.session,directory,self.scope,self.epoch,self.counter,
                external_cap_tokens=100,model=self.model,execution_context=execution)

    def test_producer_cannot_forge_external_cap_or_token_count(self):
        frame=self.budget(copy.deepcopy(self.frame),1800)
        self.assertEqual(self.withdraw(frame)['producer_budget_proof'],'REPORTED_AND_CHECKED')
        for field,value in (('cap_tokens',999999),('frame_tokens',1),('frame_tokens',True),('used_tokens',1),('tokenizer','unconfigured')):
            changed=copy.deepcopy(frame);changed['budget'][field]=value
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,'token_budget_not_verified'):
                self.withdraw(changed)

    def test_real_file_and_CPU_count_current_code_are_counted_after_verification(self):
        frame=self.current();proof=self.positive(frame)
        self.assertEqual(proof['native_current_code_items'],1)
        self.assertEqual(proof['verified_current_code_source_ids'],['code_component'])
        self.assertEqual(canary.assess_automatic_code(frame,proof)['code_truth'],'CURRENT_SOURCE')

    def test_empty_unverified_or_stale_code_never_becomes_positive(self):
        for change in ('no_sources','no_item_sources','stale','manifest','source_class','foreign_source_scope'):
            frame=self.current()
            if change=='no_sources':frame['sources']=[]
            if change=='no_item_sources':frame['current_code_context'][0]['source_ids']=[]
            if change=='stale':frame['current_code_context'][0]['freshness']='stale'
            if change=='manifest':frame['current_code_context'][0]['dependency_manifest_hash']='invalid'
            if change=='source_class':frame['sources'][0]['class']='MODEL_CLAIM'
            if change=='foreign_source_scope':frame['sources'][0]['scope']={**self.scope,'branch':'foreign'}
            self.budget(frame)
            with self.subTest(change=change),self.assertRaises(ValueError):self.positive(frame)

    def test_actual_code_byte_change_invalidates_previously_valid_frame(self):
        frame=self.current();self.positive(frame)
        (self.root/'source.ts').write_text('changed actual bytes\n')
        with self.assertRaisesRegex(ValueError,'dependency_bytes_stale'):self.positive(frame)

    def test_foreign_root_relative_escape_and_external_symlink_are_rejected(self):
        with tempfile.TemporaryDirectory() as foreign:
            foreign_path=Path(foreign)/'source.ts';foreign_path.write_text('export function generateID() {}\n')
            for change in ('foreign_root','absolute_record','parent_record','external_symlink'):
                frame=self.current()
                if change=='foreign_root':frame['current_code_context'][0]['root']=foreign
                if change=='absolute_record':frame['sources'][0]['record']=str(self.root/'source.ts')
                if change=='parent_record':frame['sources'][0]['record']='../source.ts'
                if change=='external_symlink':
                    alias=self.root/'outside.ts';alias.symlink_to(foreign_path)
                    frame['sources'][0]['record']='outside.ts';frame['current_code_context'][0]['definition']['file']='outside.ts'
                self.budget(frame)
                with self.subTest(change=change),self.assertRaisesRegex(ValueError,'root_not_qualified|source_path_escape'):
                    self.positive(frame)

    def test_qualified_internal_source_symlink_remains_usable(self):
        frame=self.current();(self.root/'alias.ts').symlink_to(self.root/'source.ts')
        frame['sources'][0]['record']='alias.ts';frame['current_code_context'][0]['definition']['file']='alias.ts'
        self.budget(frame)
        self.assertEqual(self.positive(frame)['native_current_code_items'],1)

    def test_displayed_definition_and_edges_require_real_bound_source(self):
        for field in ('definition','callers'):
            frame=self.current();item=frame['current_code_context'][0]
            if field=='definition':item[field]={'file':'unbound.ts'}
            else:item[field]=[{'file':'unbound.ts'}]
            self.budget(frame)
            with self.subTest(field=field),self.assertRaisesRegex(ValueError,'source_not_bound'):self.positive(frame)

    def test_real_but_unreferenced_file_cannot_be_declared_a_code_dependency(self):
        frame=self.current();extra=self.root/'unrelated.ts';extra.write_text('export const unrelated = true;\n')
        frame['sources'].append({'id':'unrelated','class':'CURRENT_SOURCE','scope':self.scope,
            'record':'unrelated.ts','source_hash':hashlib.sha256(extra.read_bytes()).hexdigest()})
        frame['current_code_context'][0]['source_ids'].append('unrelated');self.budget(frame)
        with self.assertRaisesRegex(ValueError,'unreferenced_source'):self.positive(frame)

    def test_positive_requester_scope_epoch_tokenizer_and_external_cap_are_bound(self):
        for kind in ('session','directory','epoch','scope','cap','tokenizer'):
            frame=self.current()
            if kind=='session':frame['binding']['session_id']='foreign'
            if kind=='directory':frame['binding']['directory']='/foreign'
            if kind=='epoch':frame['binding']['trust_epoch_id']='foreign'
            if kind=='scope':frame['scope']={**self.scope,'branch':'foreign'}
            self.budget(frame,999999 if kind=='cap' else 5000)
            if kind=='tokenizer':frame['budget']['tokenizer']='unconfigured'
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.positive(frame)

    def test_positive_facts_keep_canonical_hash_admission_and_external_budget_gates(self):
        """Synthetic canonical readback, real CPU count; no native acceptance."""
        frame=self.current();frame['current_code_context']=[]
        record={'evidence_id':'ev_component','trust_epoch_id':self.epoch['epoch_id'],
            'canonical_session_id':'ses_original_component','source_hash':'d'*64}
        frame['sources']=[{'id':record['evidence_id'],'class':'TOOL_RESULT','scope':self.scope,
            'source_hash':record['source_hash']}]
        frame['current_facts']=[{'source_ids':[record['evidence_id']]}]
        class SyntheticCanonicalStore:
            def get(self,eid):return record if eid==record['evidence_id'] else None
            def record_trusted(self,value):return value==record
            def tombstoned(self,ids):return False
        def validate(value,allowed=True):
            return canary.validate_frame(value,self.session,self.scope,self.epoch,SyntheticCanonicalStore(),None,
                self.counter,lambda *args:{'allowed':allowed},directory=self.directory,
                external_cap_tokens=1800,model=self.model)
        self.budget(frame,1800);proof=validate(frame)
        self.assertEqual(proof['source_ids'],[record['evidence_id']])
        self.assertEqual(proof['native_current_code_items'],0)
        changed=copy.deepcopy(frame);changed['sources'][0]['source_hash']='e'*64;self.budget(changed,1800)
        with self.assertRaisesRegex(ValueError,'deleted_or_changed_source_cited'):validate(changed)
        with self.assertRaisesRegex(ValueError,'source_owner_no_longer_CURRENT'):validate(frame,False)
        self.budget(frame,999999)
        with self.assertRaisesRegex(ValueError,'trusted_recall_cap_mismatch'):validate(frame)

    def test_positive_automatic_code_keeps_separate_validated_withdrawal_proof(self):
        frame=self.current()
        proofs=canary.validate_automatic_frames([frame,self.frame],self.session,self.directory,self.scope,self.epoch,
            None,None,self.counter,None,external_cap_tokens=5000,model=self.model,execution_context=self.execution)
        self.assertEqual(proofs['current'][0]['native_current_code_items'],1)
        self.assertEqual(proofs['withdrawals'][0]['code_truth'],'NOT_PROVEN')
        self.assertEqual(proofs['withdrawals'][0]['source_ids'],[])

    def test_positive_frame_cannot_hide_foreign_or_nonempty_withdrawal(self):
        frame=self.current()
        for kind in ('foreign','nonempty'):
            bad=copy.deepcopy(self.frame)
            if kind=='foreign':bad['binding']['session_id']='foreign'
            else:bad['sources']=[{'id':'forbidden'}]
            with self.subTest(kind=kind),self.assertRaises(ValueError):
                canary.validate_automatic_frames([frame,bad],self.session,self.directory,self.scope,self.epoch,
                    None,None,self.counter,None,external_cap_tokens=5000,model=self.model,execution_context=self.execution)

    def test_external_auto_and_actual_manual_tiers_preserve_normal_deep_and_SOP(self):
        r=self.cfg['retrieval']
        self.assertEqual(canary.trusted_recall_cap(r,'generateID definition callers','auto'),r['tiers']['t1'])
        self.assertEqual(canary.native_manual_cap(r,{'tool_arguments':{'query':'generateID definition','depth':'normal'}}),r['tiers']['t3'])
        self.assertEqual(canary.native_manual_cap(r,{'tool_arguments':{'query':'generateID definition','depth':'deep'}}),r['deep_page_tokens'])
        self.assertEqual(canary.native_manual_cap(r,{'tool_arguments':{'query':'migration procedure','depth':'normal'}}),10000)
        self.assertEqual(canary.native_manual_cap(r,{'tool_arguments':{'query':'migration procedure','depth':'brief'}}),1200)

    def test_fresh_snapshot_context_rejects_scope_epoch_and_revision_drift(self):
        snapshot={'session_id':self.session,'session':{'directory':self.directory},'consistent':True,'gaps':[],'trust_state':'TRUSTED_POST_T0',
            'epoch':{'epoch_id':self.epoch['epoch_id']},'scope_observation':{'status':'ATTESTED','scope':self.scope},
            'watermark':{'revision':'fixture'}}
        admission={'allowed':True,'state':'CURRENT','scope':self.scope,'owner_revision':revision(snapshot)}
        context=canary.snapshot_execution_context(snapshot,self.session,self.directory,self.scope,self.epoch,admission)
        self.assertEqual(context['trust_epoch_id'],self.epoch['epoch_id'])
        for key in ('scope','epoch','revision'):
            changed=copy.deepcopy(snapshot)
            if key=='scope':changed['scope_observation']['scope']['branch']='foreign'
            if key=='epoch':changed['epoch']['epoch_id']='foreign'
            if key=='revision':changed['watermark']['revision']='changed'
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'fresh_native_execution'):
                canary.snapshot_execution_context(changed,self.session,self.directory,self.scope,self.epoch,admission)

    def test_empty_frame_requires_actual_anchor_entry_hash_assistant_linkage_contract(self):
        anchor='message:'+self.session;entry='frame_component'
        ref={'anchor':anchor,'entry_id':entry,'source_ids':[],
            'frame_sha256':hashlib.sha256(encoded(self.frame).encode()).hexdigest()}
        snapshot={'frames':{'runtime':[(anchor,{},[(entry,self.frame)])]}}
        mutations=[{'row':{'id':self.session,'type':'user'}},
            {'row':{'id':'assistant_component','type':'assistant'},'memory_source_ids':[],'runtime_frame_refs':[ref]}]
        self.assertEqual(canary.runtime_frames(snapshot,mutations),[self.frame])
        for key in ('anchor','entry_id','frame_sha256'):
            changed=copy.deepcopy(mutations);changed[1]['runtime_frame_refs'][0][key]='foreign'
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'not_bound_to_assistant'):
                canary.runtime_frames(snapshot,changed)
        changed=copy.deepcopy(mutations);changed[1]['runtime_frame_refs']=[]
        with self.assertRaisesRegex(ValueError,'not_bound_to_assistant'):canary.runtime_frames(snapshot,changed)

    def native_capture(self):
        """Synthetic owner/canonical contract; native JSON uses real CPU frame."""
        mid='msg_component';call='call_component';frame=self.current()
        arguments={'query':'generateID definition','depth':'deep'}
        part={'type':'tool','name':'engineering_memory_recall','id':call,'state':{'status':'completed',
            'input':arguments,'content':[{'type':'text','text':encoded(frame)}],
            'metadata':{'synthetic':True,'memory_origin':True,'independent_corroboration':False,'truncated':False}}}
        row={'id':mid,'session_id':self.session,'type':'assistant','data':{'model':self.model,'content':[part]}}
        proof={'epoch_id':self.epoch['epoch_id'],'journal_revision':2,'entry_sha256':'a'*64,
            'source_hash':'b'*64,'scope':self.scope,'origin_status':'TRUSTED_POST_T0'}
        mutation={'op':'upsert','message_id':mid,'row':row,'source_hash':proof['source_hash'],
            'trust_status':'TRUSTED_POST_T0','owner_proof':proof}
        snapshot={'session_id':self.session,'consistent':True,'gaps':[],'deleted':False,
            'epoch':self.epoch,'trust_state':'TRUSTED_POST_T0','scope_observation':{'status':'ATTESTED','scope':self.scope},
            'message_rows':[row],'mutations':[mutation],
            'row_provenance':{mid:{k:mutation[k] for k in ('op','source_hash','trust_status','owner_proof')}}}
        record={**self.scope,'evidence_id':'ev_component','canonical_session_id':self.session,
            'message_id':mid,'tool_call_id':call,'source_record_id':mid+':tool:'+call+':result',
            'source_hash':proof['source_hash'],'source_revision':'2:'+('c'*64),'owner_proof':proof,
            'evidence_class':'MEMORY_RECALL','tool_name':'engineering_memory_recall','tool_status':'completed',
            'trust_epoch_id':self.epoch['epoch_id'],'trust_status':'TRUSTED_POST_T0',
            'memory_origin':True,'synthetic':True,'independent':False,'derived_from':['original-source'],
            'privacy':{'policy':self.epoch['privacy_policy'],'excluded':None,'bounded':None},
            'content':'opaque [REDACTED:credential] breaks original JSON',
            'tool_arguments':{'query':'redacted canonical query','depth':'brief'}}
        class SyntheticCaptureStore:
            trusted=True;tombstone=False
            def record_trusted(self,r):return self.trusted
            def tombstoned(self,refs):return self.tombstone
        return snapshot,[record],SyntheticCaptureStore(),frame,arguments

    def bound_manual(self,snapshot,records,store,before=()):
        return canary.bound_native_manual_frames(snapshot,records,store,self.session,self.scope,self.epoch,self.model,before)

    def test_native_original_JSON_binds_opaque_canonical_capture_and_actual_request(self):
        snapshot,records,store,frame,arguments=self.native_capture()
        result=self.bound_manual(snapshot,records,store)
        self.assertEqual(len(result),1)
        record,native,native_input,proof=result[0]
        self.assertIs(record,records[0]);self.assertEqual(native,frame);self.assertEqual(native_input,arguments)
        self.assertEqual(proof['journal_revision'],2)
        self.assertEqual(proof['canonical_content_parse'],'NOT_REQUIRED_OPAQUE_REDACTED_TEXT')
        self.assertFalse(proof['independent_corroboration'])
        self.assertEqual(canary.native_manual_cap(self.cfg['retrieval'],{'tool_arguments':native_input}),self.cfg['retrieval']['deep_page_tokens'])
        self.assertEqual(record['derived_from'],['original-source'])

    def test_superseded_completed_capture_cannot_replace_latest_native_mutation(self):
        snapshot,records,store,_,_=self.native_capture();old=copy.deepcopy(records[0])
        old.update(evidence_id='ev_old',source_hash='d'*64,source_revision='1:'+('e'*64))
        old['owner_proof'].update(journal_revision=1,source_hash='d'*64)
        self.assertEqual(self.bound_manual(snapshot,[old,*records],store)[0][0]['evidence_id'],'ev_component')
        with self.assertRaisesRegex(ValueError,'capture_missing'):self.bound_manual(snapshot,[old],store)
        duplicate=copy.deepcopy(records[0]);duplicate['evidence_id']='ev_duplicate'
        with self.assertRaisesRegex(ValueError,'ambiguous'):self.bound_manual(snapshot,[*records,duplicate],store)

    def test_native_latest_upsert_row_proof_and_projection_must_agree(self):
        for kind in ('deleted','row_changed','stale_provenance','wrong_hash','trust','missing_revision'):
            snapshot,records,store,_,_=self.native_capture()
            if kind=='deleted':snapshot['mutations'].append({'message_id':'msg_component','op':'delete'})
            if kind=='row_changed':snapshot['mutations'][0]['row']=copy.deepcopy(snapshot['message_rows'][0]);snapshot['mutations'][0]['row']['data']['foreign']=True
            if kind=='stale_provenance':snapshot['row_provenance']['msg_component']['owner_proof']=dict(snapshot['mutations'][0]['owner_proof'],journal_revision=1)
            if kind=='wrong_hash':snapshot['mutations'][0]['source_hash']='e'*64
            if kind=='trust':snapshot['mutations'][0]['trust_status']='LEGACY_UNVERIFIED'
            if kind=='missing_revision':snapshot['mutations'][0]['owner_proof']['journal_revision']=None
            with self.subTest(kind=kind),self.assertRaisesRegex(ValueError,'latest_mutation'):self.bound_manual(snapshot,records,store)

    def test_native_current_projection_excludes_deleted_and_prior_task_rows(self):
        snapshot,records,store,_,_=self.native_capture()
        self.assertEqual(self.bound_manual(snapshot,records,store,before={'msg_component'}),[])
        snapshot['message_rows']=[]
        self.assertEqual(self.bound_manual(snapshot,records,store),[])
        snapshot['deleted']=True
        with self.assertRaisesRegex(ValueError,'snapshot_not_current'):self.bound_manual(snapshot,records,store)

    def test_canonical_scope_epoch_privacy_tombstone_and_derived_flags_remain_mandatory(self):
        for kind in ('scope','epoch','privacy','privacy_reason','missing_privacy','bounded','missing_bounded','independent','synthetic','status','revision','untrusted','tombstone'):
            snapshot,records,store,_,_=self.native_capture();record=records[0]
            if kind=='scope':record['branch']='foreign'
            if kind=='epoch':record['trust_epoch_id']='foreign'
            if kind=='privacy':record['privacy']['excluded']=True
            if kind=='privacy_reason':record['privacy']['excluded']='private_source_excluded'
            if kind=='missing_privacy':record['privacy'].pop('excluded')
            if kind=='bounded':record['privacy']['bounded']={'original_bytes':999999}
            if kind=='missing_bounded':record['privacy'].pop('bounded')
            if kind=='independent':record['independent']=True
            if kind=='synthetic':record['synthetic']=False
            if kind=='status':record['tool_status']='running'
            if kind=='revision':record['source_revision']='1:'+('e'*64)
            if kind=='untrusted':store.trusted=False
            if kind=='tombstone':store.tombstone=True
            with self.subTest(kind=kind),self.assertRaisesRegex(ValueError,'capture_not_trusted'):self.bound_manual(snapshot,records,store)

    def test_native_session_call_source_hash_and_owner_proof_are_exact_bound(self):
        for key in ('canonical_session_id','message_id','tool_call_id','source_record_id','source_hash','owner_proof'):
            snapshot,records,store,_,_=self.native_capture();records[0][key]='foreign'
            with self.subTest(key=key),self.assertRaisesRegex(ValueError,'capture_missing'):self.bound_manual(snapshot,records,store)

    def test_native_terminal_annotations_and_selected_assistant_model_cannot_be_forged(self):
        for kind in ('truncated','independent','memory_origin','selected_model','native_session'):
            snapshot,records,store,_,_=self.native_capture();row=snapshot['message_rows'][0];meta=row['data']['content'][0]['state']['metadata']
            if kind=='truncated':meta['truncated']=True
            if kind=='independent':meta['independent_corroboration']=True
            if kind=='memory_origin':meta['memory_origin']=False
            if kind=='selected_model':row['data']['model']={'providerID':'other','id':'another-model'}
            if kind=='native_session':row['session_id']='ses_foreign'
            with self.subTest(kind=kind),self.assertRaises(ValueError):self.bound_manual(snapshot,records,store)

    def test_bound_native_frame_still_obeys_selected_model_tokenizer_gate(self):
        snapshot,records,store,_,_=self.native_capture()
        record,frame,arguments,_=self.bound_manual(snapshot,records,store)[0]
        frame['budget']['tokenizer']='wrong-family'
        with self.assertRaisesRegex(ValueError,'native_selected_model_tokenizer_mismatch'):self.positive(frame)

    def test_unknown_selected_model_family_cannot_claim_CURRENT_with_fallback(self):
        frame=self.current();unknown={'providerID':'component','id':'unmapped-component-model'}
        frame['budget']['tokenizer']=self.counter.family_for(unknown)[0]
        with self.assertRaisesRegex(ValueError,'native_selected_model_tokenizer_mismatch'):
            canary.validate_frame(frame,self.session,self.scope,self.epoch,None,None,self.counter,None,
                directory=self.directory,external_cap_tokens=5000,model=unknown)


if __name__=='__main__':unittest.main()
