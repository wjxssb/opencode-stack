import unittest
import copy
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

from engmem import config as C
from engmem.retrieval import _as_read, _compact_code, choose_tier, Router
from engmem.bridge import Bridge
from engmem.scope import resolve
from engmem.store import digest
from engmem.tokens import TokenCounter

TIERS = {"t0": 0, "t1": 1800, "t2": 2400, "t3": 5000}


class CodeFrameBudget(unittest.TestCase):
    def test_explicit_code_recall_gets_the_large_tier_auto_stays_small(self):
        self.assertEqual(choose_tier(["code"], TIERS, "manual"), ("t3", 5000))
        self.assertEqual(choose_tier(["code", "current_fact"], TIERS, "manual"), ("t3", 5000))
        self.assertEqual(choose_tier(["code", "episodic"], TIERS, "manual"), ("t3", 5000))
        self.assertEqual(choose_tier(["code"], TIERS, "auto"), ("t1", 1800))
        self.assertEqual(choose_tier(["current_fact"], TIERS, "manual"), ("t1", 1800))
        self.assertEqual(choose_tier(["code"], TIERS, "manual", 1200), ("custom", 1200))

    def test_compaction_binds_bulky_proofs_by_digest_and_keeps_code_truth(self):
        links = [{"logical_path": "a.d.ts", "resolved_realpath": "b.d.ts"}]
        worker = {"pid": 1, "executable": "/usr/bin/node"}
        item = {"root": "/repo", "freshness": "current", "definition": {"file": "src/id.ts", "line": 24},
                "callers": [{"name": "ascending"}], "qualified_symlinks": links, "qualified_symlink_count": 1,
                "worker_identity": worker, "scope": {"account_id": "a"}, "dependency_manifest_hash": "f" * 64}
        compact = _compact_code(item)
        self.assertNotIn("qualified_symlinks", compact); self.assertNotIn("worker_identity", compact); self.assertNotIn("scope", compact)
        self.assertEqual(compact["qualified_symlinks_sha256"], digest(links))
        self.assertEqual(compact["qualified_symlinks_bound_count"], len(links))
        self.assertEqual(compact["worker_identity_sha256"], digest(worker))
        for key in ("root", "freshness", "definition", "callers", "qualified_symlink_count", "dependency_manifest_hash"):
            self.assertEqual(compact[key], item[key])
        self.assertIn("qualified_symlinks", item)  # the provider's full proof is untouched


class CodeFrameActualTokenizer(unittest.TestCase):
    """Provider transport is a fixture; serialization/counting uses real pins."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.cfg=C.load(self.root/'absent-config.json')
        self.scope=resolve('component-account',str(self.root),git=False)
        self.store=Mock();self.store.trusted_epoch.return_value=None;self.store.q.return_value=[]
        self.backend=Mock();self.backend.request.return_value=(200,{'results':[]})
        self.counter=TokenCounter(self.cfg['opencode']['tokenizer_config'])
        self.code=Mock()
        self.router=Router(self.cfg,self.store,self.backend,self.counter,code=self.code)
        self.addCleanup(lambda:self.router.pool.shutdown(wait=True,cancel_futures=True))
        self.links=[{'logical_path':f'dependency/{i}.d.ts','resolved_realpath':f'/fixture/dependency/{i}.d.ts','source_hash':'b'*64} for i in range(80)]
        self.item={'root':str(self.root),'scope':self.scope.as_dict(),'freshness':'current',
            'dependency_manifest_hash':'a'*64,'qualified_symlink_count':len(self.links),
            'qualified_symlinks':self.links,'worker_identity':{'pid':1,'exe_sha256':'c'*64},
            'definition':{'file':'src/id.ts','line':24},'callers':[{'file':'src/use.ts','line':5}],
            'complete':False,'unknowns':['dynamic dispatch not proven']}
        self.refs=[{**self.scope.as_dict(),'id':'code:fixture:'+name,'source_system':'current_source',
            'source_record_id':name,'source_hash':'d'*64,'canonical_session_id':None,'event_time':None,
            'evidence_class':'CURRENT_SOURCE'} for name in ('src/id.ts','src/use.ts')]
        self.code.context.return_value=[(self.item,self.refs)]

    def frame(self,query='why did generateID callers differ?',**kw):
        return self.router.frame(self.scope,query,mode='manual',code_root=str(self.root),**kw)

    def test_real_whole_frame_count_preserves_all_code_refs_and_compact_proof_binding(self):
        before=copy.deepcopy(self.item);frame,metrics=self.frame()
        self.assertEqual(frame['budget']['tier'],'t3')
        self.assertEqual(len(frame['current_code_context']),1)
        item=frame['current_code_context'][0]
        self.assertEqual(item['qualified_symlinks_sha256'],digest(self.links))
        self.assertEqual(item['qualified_symlinks_bound_count'],len(self.links))
        self.assertEqual(item['worker_identity_sha256'],digest(before['worker_identity']))
        self.assertEqual(item['definition'],before['definition']);self.assertEqual(item['callers'],before['callers'])
        self.assertEqual(self.item,before)
        self.assertEqual(set(item['source_ids']),{s['id'] for s in frame['sources']})
        self.assertEqual(metrics['sources'],2)
        for source in frame['sources']:self.assertEqual(source['scope'],self.scope.as_dict())
        count=self.counter.count(json.dumps(_as_read(frame),ensure_ascii=False,separators=(',',':')),frame['budget']['tokenizer'])
        self.assertEqual(frame['budget']['frame_tokens'],count);self.assertLessEqual(count,5000)

    def test_explicit_small_budget_drops_whole_code_and_every_source(self):
        frame,_=self.frame(budget=1)
        self.assertEqual(frame['current_code_context'],[]);self.assertEqual(frame['sources'],[])
        self.assertEqual(frame['budget']['dropped_items'],1)
        self.assertIn('code_unavailable:budget',frame['warnings'])
        self.assertNotIn('code_unavailable:deadline',frame['warnings'])

    def test_actual_completed_code_over_auto_cap_withdraws_for_budget(self):
        self.item['definition']['text']='complete native-shaped code proof '*2000
        frame,_=self.router.frame(self.scope,'generateID callers',mode='auto',code_root=str(self.root))
        self.assertEqual(frame['budget']['tier'],'t1')
        self.assertEqual(frame['status'],'unavailable')
        self.assertEqual(frame['sources'],[]);self.assertEqual(frame['current_code_context'],[])
        self.assertEqual(frame['warnings'],['code_unavailable:budget'])
        self.assertEqual(frame['budget']['dropped_items'],1)
        exact=self.counter.count(json.dumps(_as_read(frame),ensure_ascii=False,separators=(',',':')),frame['budget']['tokenizer'])
        self.assertEqual(frame['budget']['frame_tokens'],exact);self.assertLessEqual(exact,1800)

    def test_withdrawal_warning_overhead_retracts_whole_items_and_orphan_refs(self):
        baseline,_=self.frame();size=baseline['budget']['frame_tokens']
        huge=copy.deepcopy(self.item);huge['definition']['text']='complete code proof '*2000
        self.code.context.return_value=[(self.item,self.refs),(huge,self.refs)]
        real_count=self.counter.count;overloaded=[]
        def observe(text,family):
            count=real_count(text,family);value=json.loads(text)
            if ('budget' not in value and 'code_unavailable:budget' in value.get('warnings',[]) and value.get('current_code_context')
                    and count>cap):overloaded.append(count)
            return count
        with patch.object(self.counter,'count',side_effect=observe):
            for cap in range(size-16,size+17):
                frame,_=self.frame(budget=cap)
                self.assertLessEqual(frame['budget']['frame_tokens'],cap)
                referenced={eid for item in frame['current_code_context'] for eid in item['source_ids']}
                self.assertEqual(referenced,{source['id'] for source in frame['sources']})
        self.assertTrue(overloaded,'real tokenizer must witness warning overhead crossing the prior accepted cap')

    def test_real_canonical_history_survives_code_budget_withdrawal(self):
        from engmem.tests.test_retrieval_production import Retrieval
        fixture=Retrieval('test_zero_tier_does_not_call_backend');fixture.setUp();self.addCleanup(fixture.tearDown)
        item=copy.deepcopy(self.item);item['scope']=fixture.scope.as_dict()
        item['definition']['text']='complete code proof '*2000
        refs=[{**ref,**fixture.scope.as_dict()} for ref in self.refs]
        fixture.router.code=Mock();fixture.router.code.context.return_value=[(item,refs)]
        frame,_=fixture.router.frame(fixture.scope,'current Aurora port generateID callers',mode='auto',code_root=str(fixture.path))
        self.assertEqual(frame['status'],'partial');self.assertTrue(frame['relevant_history'])
        self.assertEqual(frame['current_code_context'],[])
        self.assertIn('code_unavailable:budget',frame['warnings']);self.assertNotIn('code_unavailable:deadline',frame['warnings'])
        self.assertTrue(frame['sources']);self.assertTrue(all(s['class']!='CURRENT_SOURCE' for s in frame['sources']))
        self.assertLessEqual(frame['budget']['frame_tokens'],1800)

    def test_timeout_sentinel_is_classified_without_injecting_content_or_sources(self):
        self.code.context.return_value=[({'status':'pending','freshness':'unknown','reason':'code_query_deadline',
            'definition':{'text':'FORBIDDEN_DEADLINE_CONTENT'}},self.refs)]
        frame,_=self.frame();self.assertEqual(frame['status'],'unavailable')
        self.assertEqual(frame['sources'],[]);self.assertEqual(frame['current_code_context'],[])
        self.assertIn('code_unavailable:deadline',frame['warnings'])
        self.assertNotIn('unverified_source_scope',' '.join(frame['warnings']))
        self.assertNotIn('FORBIDDEN_DEADLINE_CONTENT',json.dumps(frame))

    def test_current_code_never_bypasses_item_scope_source_scope_class_or_manifest(self):
        for kind in ('item_scope','source_scope','source_class','source_hash','manifest'):
            item,refs=copy.deepcopy(self.item),copy.deepcopy(self.refs)
            if kind=='item_scope':item['scope']['branch']='foreign'
            if kind=='source_scope':refs[0]['branch']='foreign'
            if kind=='source_class':refs[0]['evidence_class']='MODEL_CLAIM'
            if kind=='source_hash':refs[0]['source_hash']='invalid'
            if kind=='manifest':item['dependency_manifest_hash']='wrong'
            self.code.context.return_value=[(item,refs)];frame,_=self.frame()
            self.assertEqual(frame['sources'],[],kind);self.assertEqual(frame['current_code_context'],[],kind)
            self.assertIn('code_unavailable:unverified_source_scope',frame['warnings'])

    def test_real_count_cannot_return_a_frame_after_the_absolute_deadline(self):
        now=[0.0];real_count=self.counter.count
        def count(*args):
            value=real_count(*args);now[0]=2.0;return value
        with patch('engmem.retrieval.time.monotonic',side_effect=lambda:now[0]),patch.object(self.counter,'count',side_effect=count):
            with self.assertRaises(TimeoutError):self.frame(deadline=1.0)


class BridgeWholeRequestBudget(unittest.TestCase):
    """Fake owner/API/clock, proving budget wiring without production calls."""
    def setUp(self):
        self.now=[0.0];self.scope=resolve('component-account','/tmp',git=False)
        self.bridge=Bridge.__new__(Bridge);self.bridge.cfg=C.load('/absent-component-config')
        self.bridge.cfg['retrieval']['auto_recall_directories']=['/tmp']
        self.bridge.refresh_config=lambda:None;self.bridge.api=Mock()
        self.bridge.api.session.return_value={'location':{'directory':'/tmp'}}
        self.bridge.epoch={'epoch_id':'component-epoch','privacy_policy':'engmem-privacy/2'}
        self.bridge._proof=Mock(return_value={'allowed':True,'owner_revision':'b'*64,'state':'CURRENT'})
        self.bridge.router=Mock();self.bridge.router.frame.return_value=({'status':'available','sources':[],'current_code_context':[{'freshness':'current'}]}, {})
        self.body={'session_id':'ses_component','directory':'/tmp','query':'generateID callers','mode':'auto'}

    def call(self):
        with patch('engmem.bridge.time.monotonic',side_effect=lambda:self.now[0]),patch('engmem.bridge.resolve',return_value=self.scope):
            return self.bridge.recall(self.body)

    def test_provider_gets_only_remaining_budget_and_final_owner_scope_checks_still_run(self):
        frame,_=self.call();self.assertEqual(frame['status'],'available')
        kw=self.bridge.router.frame.call_args.kwargs
        # 1.4 s auto deadline - 0.25 s final reserve (- 0.12 s accounting for providers).
        self.assertLessEqual(kw['provider_budget_s'],1.03)
        self.assertAlmostEqual(kw['deadline'],1.15)
        self.assertEqual(self.bridge._proof.call_count,2);self.assertEqual(self.bridge.api.session.call_count,2)

    def test_late_final_owner_observation_withdraws_every_result(self):
        def proof(*args):
            if self.bridge._proof.call_count>1:self.now[0]=2.0
            return {'allowed':True,'owner_revision':'b'*64,'state':'CURRENT'}
        self.bridge._proof.side_effect=proof
        frame,_=self.call();self.assertEqual(frame['reason'],'recall_deadline')
        self.assertEqual(frame['sources'],[]);self.assertEqual(frame['current_code_context'],[])

    def test_overrun_router_result_never_reaches_final_owner_or_returns_trusted_content(self):
        def result(*args,**kwargs):self.now[0]=2.0;return {'status':'available','sources':[{'id':'forbidden'}]},{}
        self.bridge.router.frame.side_effect=result
        frame,_=self.call();self.assertEqual(frame['status'],'unavailable');self.assertEqual(frame['sources'],[])
        self.assertEqual(self.bridge._proof.call_count,1)


if __name__ == "__main__":
    unittest.main()
