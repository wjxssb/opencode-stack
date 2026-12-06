"""Urgent owner changes precede bounded, fair archived-session replay."""
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from engmem import config, epoch
from engmem.admission import evaluate
from engmem.capture import Capture
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.sources.owner import OwnerExportError
from engmem.store import Store, digest


class Reader:
    def __init__(self):self.values={};self.snapshots=[];self.failed=set();self.heads={}
    def probe(self,ids):
        if set(ids)&self.failed:raise OSError('owner probe unavailable')
        return digest([self.values[sid] for sid in ids])
    def snapshot(self,sid,consumer=None):
        self.snapshots.append(sid)
        result=copy.deepcopy(self.values[sid])
        if consumer is not None:
            # As the owner reader: material after the consumer's revision, chained to the head it saw there.
            heads=self.heads.setdefault(sid,{0:None});mark=result['watermark'];after=consumer.after(sid)
            heads[mark['journal_revision']]=mark['journal_head_sha256']
            if after<mark['journal_revision']:
                consumer.entry(sid,{'revision':after+1,'previous_sha256':heads.get(after)})
                for entry in result.get('obligation_entries') or []:
                    if entry['revision']>after:consumer.entry(sid,entry)
                for mutation in result.get('mutations') or []:
                    if mutation['owner_proof']['journal_revision']>after:consumer.mutation(sid,mutation)
        return result


class API:
    def __init__(self,reader,directory):self.reader,self.directory=reader,directory
    def session(self, sid):
        if sid not in self.reader.values: raise ValueError('session missing')
        return {'id': sid, 'location': {'directory': self.directory}}
    def sessions(self,**_):
        return [{'id':sid,'location':{'directory':self.directory},
                 'time':{'updated':snap['session']['time_updated'],'created':snap['session']['time_created']}}
                for sid,snap in self.reader.values.items()]


class CaptureScheduling(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.scope=resolve('scheduling-test',str(self.root))
        self.cfg=config.load(self.root/'none.json')
        self.cfg.update(account_id='scheduling-test',state_dir=str(self.root))
        self.cfg['capture']['directories']=[str(self.root)]
        self.cfg['hindsight'].update(service_instance_id='scheduling-fresh',privacy_epoch=2)
        self.cfg['sop']['enabled']=False
        self.receipt=epoch.create(t0_unix_ms=1000,mode='QUALIFICATION',owner={'exe_sha256':'a'*64},
            memory_release={'source':'component'},privacy_policy='engmem-privacy/2',schema_version=3,
            capture_cursor_start={'event_seq':0},scope_policy={'scope':self.scope.as_dict()},
            hindsight_namespace='scheduling-fresh',sop_generation='none',code_provider_generation='none')
        self.cfg['trusted_memory_epoch']=self.receipt
        self.reader=Reader();self.store=Store(self.root/'store.db');self.addCleanup(self.store.close)
        for n in range(5):self.add_session('ses_old_'+str(n),updated=1100+n)
        with patch('engmem.coordinator.configured_owner_reader',return_value=self.reader):
            self.cap=Capture(self.cfg,self.store,API(self.reader,str(self.root)),Redactor(b'r'*32))
        self.cap.cycle();self.reader.snapshots.clear()

    def add_session(self,sid,updated):
        snap={'consistent':True,'epoch':self.receipt,'trust_state':'TRUSTED_POST_T0',
            'scope_observation':{'status':'ATTESTED','scope':self.scope.as_dict()},'ancestors':[],'gaps':[],
            'session':{'id':sid,'project_id':'p','title':'test','time_created':1000,'time_updated':updated},
            'privacy_complete':True,'privacy_inputs':[],'mutations':[],
            'watermark':{'journal_revision':0,'journal_head_sha256':'b'*64,'projection_sha256':'c'*64,'frames_sha256':'d'*64}}
        self.reader.values[sid]=snap
        self.add_mutation(sid,'user',{'text':'public owner evidence '+sid})
        self.add_mutation(sid,'idle',{'outcome':'success'})

    def add_mutation(self,sid,kind,data):
        snap=self.reader.values[sid];rev=len(snap['mutations'])+1
        row={'id':'msg_'+sid+'_'+str(rev),'session_id':sid,'type':kind,'seq':rev,
             'time_created':1000+rev,'time_updated':1000+rev,'data':{'time':{'created':1000+rev},**data}}
        sha=digest(row)
        proof={'epoch_id':self.receipt['epoch_id'],'source_hash':sha,'observed_at_ms':1000+rev,
            'journal_revision':rev,'owner_event_seq':rev,'event_id':'event_'+sid+'_'+str(rev),
            'journal_head_sha256':digest(['entry',sid,rev]),'entry_sha256':digest(['entry',sid,rev]),
            'scope':self.scope.as_dict(),'origin_status':'TRUSTED_POST_T0'}
        snap['mutations'].append({'op':'upsert','message_id':row['id'],'row':row,'source_hash':sha,
                                 'owner_proof':proof,'trust_status':'TRUSTED_POST_T0','derived_from':[]})
        snap['privacy_inputs'].append({'row_json':json.dumps(row)})
        snap['watermark'].update(journal_revision=rev,journal_head_sha256=digest(['head',sid,rev]))

    def test_settled_pre_T0_legacy_sessions_leave_the_cycle(self):
        legacy={'ses_pre_t0':500,'ses_unverified_post_t0':1500}
        for sid,created in legacy.items():
            self.add_session(sid,updated=created+1)
            self.reader.values[sid]['session']['time_created']=created
            self.reader.values[sid]['trust_state']='LEGACY_QUARANTINED'
        self.reader.legacy_origin=lambda sid:sid in legacy
        checked=[]
        original=self.reader.legacy_origin
        self.reader.legacy_origin=lambda sid:(checked.append(sid),original(sid))[1]
        first=self.cap.cycle()
        self.assertEqual(self.store.admission('ses_pre_t0')['state'],'QUARANTINED')
        self.assertNotIn('ses_pre_t0',self.reader.snapshots)
        checked.clear();second=self.cap.cycle()
        # Pre-T0 legacy is settled; a post-T0 session without a trusted head is re-checked.
        self.assertNotIn('ses_pre_t0',checked);self.assertIn('ses_unverified_post_t0',checked)
        self.assertEqual(self.cap.stats['legacy_settled'],1)
        self.assertEqual(self.store.admission('ses_unverified_post_t0')['state'],'QUARANTINED')
        self.assertEqual({self.store.admission('ses_old_'+str(n))['state'] for n in range(5)},{'CURRENT'})

    def test_remote_pre_T0_scope_gap_is_settled_like_legacy(self):
        """A remote owner's pre-T0 sessions are settled from the listing, never read over the link."""
        self.add_session('ses_remote_pre_t0',updated=600)
        self.reader.values['ses_remote_pre_t0']['session']['time_created']=500
        self.add_session('ses_remote_post_t0',updated=1600)
        self.reader.values['ses_remote_post_t0']['session']['time_created']=1500
        unavailable={'ses_remote_pre_t0','ses_remote_post_t0'}
        self.reader.remote=True
        def scope_for(account,directory,sid):
            if sid in unavailable:raise OwnerExportError('remote_owner_scope_unavailable')
            return self.scope
        read=[]
        self.reader.scope_for=lambda account,directory,sid:(read.append(sid),scope_for(account,directory,sid))[1]
        first=self.cap.cycle()
        self.assertEqual(self.store.admission('ses_remote_pre_t0'),None)
        self.assertNotIn('ses_remote_pre_t0',read)
        self.assertEqual(first['sessions'].get('GAP'),1)
        second=self.cap.cycle()
        # The post-T0 session may still gain a trusted journal, but until it shows activity it waits out the
        # scope-gap backoff instead of being re-probed over the link every cycle (memory audit 2026-10-18).
        self.assertEqual(second['scheduled'].get('scope_gap_deferred'),1)
        self.assertIsNone(second['sessions'].get('GAP'))
        self.reader.values['ses_remote_post_t0']['session']['time_updated']=1700
        third=self.cap.cycle()
        self.assertEqual(third['sessions'].get('GAP'),1)
        self.assertEqual(self.cap.stats['legacy_settled'],1)
        self.assertEqual({self.store.admission('ses_old_'+str(n))['state'] for n in range(5)},{'CURRENT'})

    def test_scope_gap_backoff_defers_retries_and_recovers(self):
        """A post-T0 session whose scope is unavailable: deferred with a bounded exponential backoff, re-probed on
        activity or when the backoff ends, and cleared once scope is established. Other sessions are unaffected."""
        self.add_session('ses_gap',updated=1600)
        self.reader.values['ses_gap']['session']['time_created']=1500
        self.reader.remote=True
        unavailable={'ses_gap'}
        def scope_for(account,directory,sid):
            if sid in unavailable:raise OwnerExportError('remote_owner_scope_unavailable')
            return self.scope
        self.reader.scope_for=scope_for
        self.cfg['capture']['scope_gap_backoff']={'initial_s':60,'max_s':240}
        first=self.cap.cycle()
        self.assertEqual(first['sessions'].get('GAP'),1)
        gap=self.cap._scope_gaps['ses_gap']
        self.assertEqual((gap['state'],gap['failures']),('DEFERRED_SCOPE_GAP',1))
        self.assertAlmostEqual(gap['next_at']-time.time(),60,delta=5)
        second=self.cap.cycle()
        self.assertEqual(second['scheduled'].get('scope_gap_deferred'),1)
        self.assertEqual(self.cap.stats['scope_gaps']['DEFERRED_SCOPE_GAP'],1)
        # The backoff ends: re-probed, still unavailable, the wait doubles (bounded by max_s).
        gap['next_at']=time.time()-1
        self.cap.cycle()
        self.assertEqual(self.cap._scope_gaps['ses_gap']['failures'],2)
        self.assertAlmostEqual(self.cap._scope_gaps['ses_gap']['next_at']-time.time(),120,delta=5)
        for _ in range(3):
            self.cap._scope_gaps['ses_gap']['next_at']=time.time()-1
            self.cap.cycle()
        self.assertLessEqual(self.cap._scope_gaps['ses_gap']['next_at']-time.time(),241)
        # Scope becomes available and the session shows activity: re-probed at once, recovered, no longer tracked.
        unavailable.clear()
        self.reader.values['ses_gap']['session']['time_updated']=1700
        self.cap.cycle()
        self.assertNotIn('ses_gap',self.cap._scope_gaps)
        self.assertEqual(self.cap.stats['capture_paths']['scope_gap_recovered'],1)
        self.assertEqual({self.store.admission('ses_old_'+str(n))['state'] for n in range(5)},{'CURRENT'})

    def test_dynamic_owner_listing_reads_only_newly_updated_pages_between_full_listings(self):
        """A large owner is fully listed every full_resync_seconds; otherwise only its newest pages."""
        class Paged:
            def __init__(self):
                self.rows=[{'id':'ses_%04d'%n,'location':{'directory':'/d'},'time':{'updated':10_000+n*1000,'created':1}}
                           for n in range(300)]
                self.full=0;self.pages=0
            def ordered(self):return sorted(self.rows,key=lambda r:r['time']['updated'],reverse=True)
            def sessions(self,**_):
                self.full+=1;return list(self.rows)
            def get(self,path,params):
                self.pages+=1;rows=self.ordered();start=int(params.get('cursor') or 0)
                page=rows[start:start+params['limit']];end=start+len(page)
                return {'data':page,'cursor':{'next':str(end) if end<len(rows) else None}}
        api=Paged();self.cap.api=api;self.cap.cap['native_owner_dynamic_scopes']=True;self.cap.cap['full_resync_seconds']=30
        self.assertEqual(len(self.cap.sessions()),300);self.assertEqual((api.full,api.pages),(1,0))
        self.assertEqual(len(self.cap.sessions()),300);self.assertEqual((api.full,api.pages),(1,1))
        api.rows.append({'id':'ses_new','location':{'directory':'/d'},'time':{'updated':10_000+400*1000,'created':2}})
        api.rows[0]['time']['updated']=10_000+401*1000
        listed={i['id']:i for i in self.cap.sessions()}
        self.assertIn('ses_new',listed);self.assertEqual(listed['ses_0000']['time']['updated'],10_000+401*1000)
        self.assertEqual((api.full,api.pages),(1,2))
        self.cap._listing_at-=31
        self.assertEqual(len(self.cap.sessions()),301);self.assertEqual(api.full,2)

    def overdue(self):
        for n,sid in enumerate(sorted(self.cap.coordinator._admitted)):
            self.cap.coordinator._admitted[sid]['at']=time.monotonic()-100+n

    def test_periodic_batch_replays_one_oldest_per_cycle_without_refreshing_deferred(self):
        self.overdue();before={sid:self.store.admission(sid) for sid in self.reader.values}
        result=self.cap.cycle()
        self.assertEqual(set(self.reader.snapshots),{'ses_old_0'})
        self.assertEqual(result['scheduled'],{'urgent':0,'periodic_due':5,'periodic_selected':1,'periodic_deferred':4})
        for sid in self.reader.values:
            if sid!='ses_old_0':self.assertEqual(self.store.admission(sid),before[sid])
        for _ in range(4):self.cap.cycle()
        self.assertEqual(set(self.reader.snapshots),set(self.reader.values))
        self.assertEqual(len(self.reader.snapshots),10)  # two fenced snapshots for each full replay
        self.assertEqual(self.cap.stats['capture_paths']['periodic_deferred'],10)

    def test_last_enumerated_changed_and_new_session_precede_archived_replay(self):
        self.overdue();changed='ses_old_4'
        self.add_mutation(changed,'user',{'text':'new engineering instruction'})
        self.reader.values[changed]['session']['time_updated']=2000
        self.add_session('ses_new',updated=3000)
        self.cap.cycle()
        self.assertEqual(self.reader.snapshots[:4],['ses_new','ses_new',changed,changed])
        self.assertEqual(set(self.reader.snapshots[4:]),{'ses_old_0'})
        self.assertTrue(any(r['content']=='new engineering instruction' for r in self.store.session_records(changed)))

    def test_change_after_planning_cannot_enter_periodic_deferral(self):
        self.overdue();sid='ses_old_4';original=self.cap.coordinator.capture_schedule
        def schedule(current,directory):
            answer=original(current,directory)
            if current==sid:self.add_mutation(sid,'user',{'text':'/private newly private'})
            return answer
        with patch.object(self.cap.coordinator,'capture_schedule',side_effect=schedule):self.cap.cycle()
        self.assertEqual(self.store.admission(sid)['state'],'QUARANTINED')
        self.assertEqual(self.store.q('SELECT status FROM episodes WHERE session_id=?',(sid,))[0][0],'deleted')

    def test_probe_failure_and_noncurrent_admission_are_never_periodic(self):
        self.overdue();self.reader.failed.add('ses_old_4')
        row=self.store.admission('ses_old_3')
        with self.store.tx() as db:
            self.store.set_admission(db,'ses_old_3',row['scope'],row['owner_revision'],2,'LAGGING','test',
                                     trust_epoch_id=self.receipt['epoch_id'])
        result=self.cap.cycle()
        self.assertEqual(result['scheduled']['urgent'],2)
        self.assertEqual(set(self.reader.snapshots[:4]),{'ses_old_4','ses_old_3'})

    def test_tombstone_invalidation_cannot_wait_for_periodic_rotation(self):
        self.overdue()
        with self.store.tx() as db:self.store.add_tombstone(db,'session:ses_old_2',None,'owner_session_deleted')
        result=self.cap.cycle()
        self.assertEqual(result['scheduled']['urgent'],1)
        self.assertIn('ses_old_2',self.reader.snapshots)

    def test_another_sessions_deletion_replays_nobody(self):
        self.overdue()
        with self.store.tx() as db:self.store.add_tombstone(db,'session:ses_other',None,'owner_session_deleted')
        self.assertEqual(self.cap.cycle()['scheduled']['urgent'],0)

    def test_deferral_does_not_make_a_changed_owner_revision_trusted(self):
        self.overdue();self.cap.cycle();sid='ses_old_4'
        before=self.store.admission(sid)
        self.add_mutation(sid,'user',{'text':'uncaptured change'})
        self.assertFalse(evaluate(self.reader.snapshot(sid),before,self.scope,trusted_epoch=self.receipt)['allowed'])


    def remote(self,budget):
        """The owner as deb reaches it: scope is a per-session owner snapshot (recorded here), never local."""
        self.reader.remote=True;self.scoped=[];self.unavailable=set()
        def scope_for(account,directory,sid):
            self.scoped.append(sid)
            if sid in self.unavailable:raise OwnerExportError('remote_owner_scope_unavailable')
            return self.scope
        self.reader.scope_for=scope_for
        self.cfg['capture']['unchanged_scope_budget_s']=budget

    def test_remote_planning_takes_no_scope_snapshot_and_rotates_unchanged_scope_checks(self):
        """2026-10-18: observing every remote session's scope in planning and again in sync made a capture cycle take
        120 s (0.2 s configured), so active sessions were never captured at their current revision. Unchanged
        sessions now take turns, oldest observation first, within a bounded slice of each cycle."""
        self.remote(budget=0)
        planning=[];original=self.cap.coordinator.capture_schedule
        def schedule(sid,directory):
            before=len(self.scoped);answer=original(sid,directory);planning.extend(self.scoped[before:])
            return answer
        turns=[]
        with patch.object(self.cap.coordinator,'capture_schedule',side_effect=schedule):
            for _ in range(5):
                self.scoped.clear();self.cap.cycle();turns.append(list(self.scoped))
                self.assertEqual((self.cap.stats['scope_rotation']['checked'],self.cap.stats['scope_rotation']['deferred']),(1,4))
        self.assertEqual(planning,[])
        self.assertEqual(sorted(sid for turn in turns for sid in turn),sorted(self.reader.values))
        self.assertEqual(set(self.cap.stats['last_stages_ms']),{'listing','planning','urgent','background','periodic'})
        self.assertEqual({self.store.admission('ses_old_'+str(n))['state'] for n in range(5)},{'CURRENT'})

    def test_a_settled_denial_waits_for_a_change_or_the_resync_bound_instead_of_each_cycle(self):
        """2026-11-08: eight quarantined sessions were urgent in every 2 s cycle (195,553 denial_unchanged syncs in 27,732
        cycles) and for a remote owner each re-read its scope as a full owner snapshot. An unchanged settled denial now
        waits, like an unchanged CURRENT commit, for its probe to change or for full_resync_seconds."""
        self.remote(budget=0)
        self.add_session('ses_odd',updated=1200);self.add_mutation('ses_odd','mystery-kind',{'text':'unknown shape'})
        self.cap.cycle()
        self.assertEqual(self.store.admission('ses_odd')['state'],'GAP')
        self.reader.snapshots.clear();self.scoped.clear()
        for _ in range(3):
            result=self.cap.cycle()
            self.assertEqual(result['scheduled']['urgent'],0)
        self.assertNotIn('ses_odd',self.reader.snapshots)
        self.assertLessEqual(self.scoped.count('ses_odd'),1)             # at most its own rotation turn
        self.add_mutation('ses_odd','user',{'text':'the owner changed'})  # a change is urgent again
        self.assertEqual(self.cap.cycle()['scheduled']['urgent'],1)
        self.add_mutation('ses_odd','mystery-kind',{'text':'still unknown'})
        self.cap.cycle();self.assertEqual(self.store.admission('ses_odd')['state'],'GAP')
        self.cfg['capture']['full_resync_seconds']=0                      # and so is the bound
        self.assertEqual(self.cap.cycle()['scheduled']['urgent'],1)

    def test_local_settled_denial_is_not_urgent_either(self):
        self.add_session('ses_odd',updated=1200);self.add_mutation('ses_odd','mystery-kind',{'text':'unknown shape'})
        self.cap.cycle()
        self.assertEqual(self.store.admission('ses_odd')['state'],'GAP')
        self.reader.snapshots.clear()
        self.assertEqual(self.cap.cycle()['scheduled']['urgent'],0)
        self.assertNotIn('ses_odd',self.reader.snapshots)

    def test_remote_scope_loss_of_an_unchanged_session_withdraws_on_its_turn(self):
        self.remote(budget=0);self.unavailable.add('ses_old_2')
        for _ in range(5):self.cap.cycle()
        row=self.store.admission('ses_old_2')
        self.assertEqual((row['state'],row['reason']),('GAP','owner_scope_unavailable'))
        self.assertEqual({self.store.admission('ses_old_'+str(n))['state'] for n in (0,1,3,4)},{'CURRENT'})

    def test_recent_urgent_transient_read_recovers_before_archive_replay_finishes(self):
        from engmem.coordinator import OwnerUnreachable
        self.remote(budget=0);target='ses_old_4';order=[]
        for sid in self.reader.values:self.add_mutation(sid,'user',{'text':'urgent fixture'})
        self.reader.values[target]['session']['time_updated']=int(time.time()*1000)
        original=self.cap.coordinator.sync
        def sync(sid,directory,**kw):
            order.append(sid)
            if sid==target and order.count(target)==1:raise OwnerUnreachable('remote_owner_unavailable')
            return original(sid,directory,**kw)
        with patch.object(self.cap.coordinator,'sync',side_effect=sync):self.cap.cycle()
        self.assertEqual(order[:2],[target,target])
        self.assertEqual(self.store.admission(target)['state'],'CURRENT')
        self.assertIn('urgent fixture',[r['content']for r in self.store.session_records(target)])

    def test_hot_transient_backoff_prevents_even_prefetch_before_retry_time(self):
        self.remote(budget=0);sid='ses_old_2';hot=[sid]
        self.cap._owner_transient[sid]={'next_at':time.time()+60}
        with patch.object(self.cap.coordinator,'prefetch_probes')as probe:
            with patch.object(self.cap.coordinator,'sync')as sync:
                self.assertEqual(self.cap._sync_hot(hot,{sid:str(self.root)},sync),0)
                probe.assert_not_called();sync.assert_not_called()
        self.assertEqual(hot,[sid])

    def test_hot_unknown_error_and_real_denials_exit_despite_stale_transient_entry(self):
        self.remote(budget=0);sid='ses_old_2'
        self.cap._owner_transient[sid]={'next_at':None,'reason':'old transient'}
        with patch.object(self.cap.coordinator,'capture_schedule',return_value={'priority':'urgent'}):
            for value in (None,{'state':'GAP'},{'state':'QUARANTINED'}):
                hot=[sid]
                self.cap._sync_hot(hot,{sid:str(self.root)},lambda *args:value)
                self.assertEqual(hot,[])

    def test_hot_explicit_transient_keeps_its_scheduling_place(self):
        self.remote(budget=0);sid='ses_old_2';hot=[sid]
        with patch.object(self.cap.coordinator,'capture_schedule',return_value={'priority':'urgent'}):
            self.assertEqual(self.cap._sync_hot(hot,{sid:str(self.root)},lambda *args:{'state':'OWNER_TRANSIENT'}),1)
        self.assertEqual(hot,[sid])

    def test_remote_active_session_is_recaptured_between_background_items(self):
        """A session that changes again while unchanged sessions take their scope turns is captured in the same cycle."""
        self.remote(budget=100);active='ses_old_4'
        self.add_mutation(active,'user',{'text':'first step'})
        self.reader.values[active]['session']['time_updated']=2000
        original=self.cap.coordinator.sync;state={'appended':False}
        def sync(sid,directory,**kw):
            answer=original(sid,directory,**kw)
            if sid!=active and not state['appended']:
                state['appended']=True;self.add_mutation(active,'user',{'text':'second step'})
            return answer
        with patch.object(self.cap.coordinator,'sync',side_effect=sync):self.cap.cycle()
        contents=[r['content'] for r in self.store.session_records(active)]
        self.assertIn('first step',contents);self.assertIn('second step',contents)
        self.assertGreaterEqual(self.cap.stats['scope_rotation']['hot_resynced'],1)
        self.assertEqual(self.store.admission(active)['state'],'CURRENT')

    def wake_target_cycle(self,mutate):
        """One cycle in which, after the first background item, mutate(first_sid) changes another session."""
        original=self.cap.coordinator.sync;state={'done':False,'target':None}
        def sync(sid,directory,**kw):
            answer=original(sid,directory,**kw)
            if not state['done'] and self.cap.__dict__.get('_in_background'):
                state['done']=True;state['target']=mutate(sid)
            return answer
        background=self.cap._sync_hot
        def hot(hot_list,sessions,sync_one):
            self.cap._in_background=True
            return background(hot_list,sessions,sync_one)
        with patch.object(self.cap.coordinator,'sync',side_effect=sync),patch.object(self.cap,'_sync_hot',side_effect=hot):
            self.cap.cycle()
        self.cap._in_background=False
        return state['target']

    def test_remote_recently_active_session_is_reprobed_between_background_items(self):
        """2026-10-19: owner-to-capture p50 1.24 s; a session unchanged at planning but active (listing updated within
        hot_window_s) that changes during background work is captured in the same cycle, not the next."""
        self.remote(budget=0);active='ses_old_2'
        self.reader.values[active]['session']['time_updated']=int(time.time()*1000)
        self.cap.cycle()  # captures the listing change; the session is now unchanged but active
        def mutate(first):
            self.add_mutation(active,'user',{'text':'step during background work'});return active
        self.wake_target_cycle(mutate)
        contents=[r['content'] for r in self.store.session_records(active)]
        self.assertIn('step during background work',contents)
        self.assertEqual(self.store.admission(active)['state'],'CURRENT')
        self.assertGreaterEqual(self.cap.stats['hot']['active'],1)

    def test_a_session_started_during_a_long_pass_does_not_wait_for_it(self):
        self.remote(budget=0)
        for n in range(5):self.add_mutation('ses_old_'+str(n),'user',{'text':'changed'})
        self.reader.snapshots.clear()
        started=[];real=self.reader.snapshot
        def snapshot(sid,*args,**kwargs):
            if not started:
                started.append(sid);self.add_session('ses_new',updated=2000);self.cap.__dict__.pop('_relisted_at',None)
            return real(sid,*args,**kwargs)
        self.reader.snapshot=snapshot
        self.cap.cycle()
        self.assertTrue(self.store.admission('ses_new'))
        self.assertLess(self.reader.snapshots.index('ses_new'),len(self.reader.snapshots)-1)

    def test_new_session_wake_is_admitted_between_urgent_replays(self):
        from engmem.wake import send
        self.remote(budget=0)
        listener=self.cap._wake_listener();self.addCleanup(listener.close)
        for sid in list(self.reader.values): self.add_mutation(sid,'user',{'text':'urgent existing change'})
        original=self.cap.coordinator.sync;order=[]
        def sync(sid,directory,**kw):
            answer=original(sid,directory,**kw);order.append(sid)
            if len(order)==1:
                self.add_session('ses_new_during_urgent',updated=3000)
                self.assertTrue(send(listener.path,'ses_new_during_urgent'))
            return answer
        with patch.object(self.cap.coordinator,'sync',side_effect=sync): self.cap.cycle()
        self.assertEqual(order[1],'ses_new_during_urgent', order)
        self.assertEqual(self.store.admission('ses_new_during_urgent')['state'],'CURRENT')
        self.assertTrue(self.store.session_records('ses_new_during_urgent'))

    def test_woken_unlisted_session_requires_a_fresh_authorized_directory(self):
        from engmem.wake import send
        self.remote(budget=0);listener=self.cap._wake_listener();self.addCleanup(listener.close)
        for directory in ('/outside-enabled-scope',None):
            self.assertTrue(send(listener.path,'ses_new_unlisted'))
            sessions={}
            with patch.object(self.cap.api,'session',return_value={'id':'ses_new_unlisted','location':{'directory':directory}}):
                self.assertEqual(self.cap._woken_sessions(sessions),[])
            self.assertEqual(sessions,{})
        self.assertIsNone(self.store.admission('ses_new_unlisted'))

    def test_remote_woken_session_is_synced_between_background_items(self):
        """A recall that finds its session LAGGING wakes capture; the session is synced at the next hot pass."""
        from engmem.wake import send
        self.remote(budget=0);self.cap.cycle()
        listener=self.cap._wake_listener();self.assertIsNotNone(listener);self.addCleanup(listener.close)
        def mutate(first):
            target=next(sid for sid in sorted(self.reader.values) if sid!=first)
            self.add_mutation(target,'user',{'text':'a recall waits for this'})
            self.assertTrue(send(listener.path,target));return target
        target=self.wake_target_cycle(mutate)
        self.assertIn('a recall waits for this',[r['content'] for r in self.store.session_records(target)])
        self.assertEqual(self.store.admission(target)['state'],'CURRENT')
        self.assertGreaterEqual(self.cap.stats['hot']['woken_total'],1)

    def test_hot_pass_reprobes_all_hot_sessions_in_one_batched_request(self):
        self.remote(budget=0)
        for sid in ('ses_old_1','ses_old_3'):self.reader.values[sid]['session']['time_updated']=int(time.time()*1000)
        self.cap.cycle()
        calls=[]
        with patch.object(self.cap.coordinator,'prefetch_probes',side_effect=lambda sids:calls.append(list(sids))):
            self.cap.cycle()
        hot_calls=[c for c in calls if set(c)=={'ses_old_1','ses_old_3'}]
        self.assertTrue(hot_calls,calls)  # one request per hot pass carries every hot session
        self.assertIsNone(self.cap.coordinator.__dict__.get('_cycle_probes'))  # syncs read their own probe

    def test_wake_datagrams_carry_only_session_ids(self):
        from engmem.wake import WakeListener, send
        listener=WakeListener(self.root/'w.sock');self.addCleanup(listener.close)
        self.assertTrue(send(listener.path,'ses_abc'));self.assertTrue(send(listener.path,'ses_abc'))
        self.assertFalse(send(listener.path,'../etc/passwd'))
        listener.sock.sendto(b'not a session',str(listener.path))
        self.assertEqual(listener.drain(),['ses_abc'])
        self.assertEqual(listener.drain(),[])
        self.assertEqual(oct(Path(listener.path).stat().st_mode&0o777),'0o600')
        self.assertFalse(send(str(self.root/'nobody-listens.sock'),'ses_abc'))

    def test_remote_periodic_full_replays_are_rate_limited(self):
        self.remote(budget=100);self.overdue()
        first=self.cap.cycle();second=self.cap.cycle()
        self.assertEqual((first['scheduled']['periodic_selected'],second['scheduled']['periodic_selected']),(1,0))
        self.assertEqual(second['scheduled']['periodic_deferred'],second['scheduled']['periodic_due'])
        self.cap._last_periodic_at-=61
        self.assertEqual(self.cap.cycle()['scheduled']['periodic_selected'],1)


if __name__=='__main__':unittest.main()
