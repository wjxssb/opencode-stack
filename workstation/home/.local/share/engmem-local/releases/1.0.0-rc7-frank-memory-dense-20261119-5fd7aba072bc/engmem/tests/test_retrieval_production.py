"""Canonical-source, scope, budget, withdrawal and retry regressions; isolated inputs."""
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from engmem import config as C
from engmem.bridge import Bridge
from engmem.canonical import SourceContext, normalize
from engmem.deliver import bank_id, Deliverer, Hindsight
from engmem.episodes import short
from engmem.privacy import Redactor
from engmem.retrieval import _as_read, Router
from engmem.scope import resolve, FIELDS, Scope
from engmem.store import scope_key, Store, digest
from engmem.tokens import TokenCounter


class Backend:
    def __init__(self): self.facts = []; self.calls = 0
    def request(self, *args, **kwargs):
        self.calls += 1
        return 200, {"results": copy.deepcopy(self.facts)}


class Retrieval(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.cfg = C.load(self.path / 'none')
        self.cfg['opencode']['media_archive'] = str(self.path / 'media-archive')
        self.scope = resolve('acct', str(self.path), git=False)
        self.store = Store(self.path / 'store.db')
        self.hs = Backend()
        # Real locally configured pinned tokenizer; no network/model calls.
        self.counter = TokenCounter(self.cfg['opencode']['tokenizer_config'])
        self.router = Router(self.cfg, self.store, self.hs, self.counter)
        self.ctx = SourceContext('fixture', self.scope, Redactor(b'r' * 32))
        self.add_episode()

    def tearDown(self):
        self.router.pool.shutdown(wait=True)
        self.store.close()
        self.tmp.cleanup()

    def add_episode(self, name='ep_one', text='Aurora migration failed with error 75; use staged rollback.', **extra):
        r = normalize({'event_type': 'tool_result', 'source_record_id': name + '_result',
                       'canonical_session_id': name + '_session', 'event_time': '2026-01-01T00:00:00+00:00',
                       'recorded_at': '2026-01-02T00:00:00+00:00', 'content': text, 'exit_code': 75,
                       'tool_status': 'completed', 'tool_name': 'shell', 'tool_arguments': {'command': 'migrate aurora'}, **extra}, self.ctx)
        ep = {'episode_id': name, 'session_id': r['canonical_session_id'], 'scope_key': 'x', 'closing_ref': r['evidence_id'],
              'revision': name + '-revision', 'event_time': r['event_time'], 'outcome': 'succeeded', 'member_ids': [r['evidence_id']],
              'doc': {'title': 'Aurora controlled qualification', 'text': text}}
        body = {'text': text, 'metadata': {'scope': self.scope.as_dict(), 'revision': ep['revision']}}
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', [r])
            self.store.upsert_episode(db, ep)
            did = self.store.enqueue(db, 'episodes', 'retain', name, body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?", (did,))
        self.hs.facts.append({'document_id': name, 'text': 'Untrusted ENGINE text NEVER injected', 'scores': {'semantic': .98},
                              'metadata': {'scope': json.dumps(self.scope.as_dict()), 'revision': ep['revision'], 'payload_hash': digest(body)}})
        return r

    def frame(self, query='why did Aurora migration fail', **kw):
        return self.router.frame(self.scope, query, mode='manual', binding={'directory': str(self.path), 'session_id': 'ses1'}, **kw)[0]

    def multi_line_episode(self, query):
        """One episode: the user's earlier identical question plus three tool results."""
        def rec(name, event, content, **extra):
            return normalize({'event_type': event, 'source_record_id': name, 'canonical_session_id': 'ep_multi_session',
                              'event_time': '2026-01-03T00:00:00+00:00', 'recorded_at': '2026-01-03T00:01:00+00:00',
                              'content': content, **extra}, self.ctx)
        tool = lambda name, content, code: rec(name, 'tool_result', content, exit_code=code, tool_status='completed',
                                                 tool_name='shell', tool_arguments={'command': name})
        records = [rec('ask', 'user_message', query),
                   tool('aurora_receipt', 'aurora migration receipt: staged rollback verified', 0),
                   tool('unrelated_ok', 'listing of build directory complete', 0),
                   tool('unrelated_failed', 'disk quota exceeded while compiling', 2)]
        ep = {'episode_id': 'ep_multi', 'session_id': 'ep_multi_session', 'scope_key': 'x', 'closing_ref': records[-1]['evidence_id'],
              'revision': 'ep_multi-revision', 'event_time': records[0]['event_time'], 'outcome': 'succeeded',
              'member_ids': [r['evidence_id'] for r in records], 'doc': {'title': 'Aurora multi', 'text': query}}
        body = {'text': query, 'metadata': {'scope': self.scope.as_dict(), 'revision': ep['revision']}}
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', records)
            self.store.upsert_episode(db, ep)
            did = self.store.enqueue(db, 'episodes', 'retain', 'ep_multi', body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?", (did,))
        self.hs.facts.insert(0, {'document_id': 'ep_multi', 'text': 'engine text', 'scores': {'semantic': .99},
                                 'metadata': {'scope': json.dumps(self.scope.as_dict()), 'revision': ep['revision'], 'payload_hash': digest(body)}})
        return {r['source_record_id']: r['evidence_id'] for r in records}

    def single_episode(self, name, content, semantic, failures=()):
        """One user line, any number of unrelated failed tool lines, and the engine's semantic score for the episode."""
        def rec(record, event, text, **extra):
            return normalize({'event_type': event, 'source_record_id': f'{name}_{record}', 'canonical_session_id': f'{name}_session',
                              'event_time': '2026-01-03T00:00:00+00:00', 'recorded_at': '2026-01-03T00:01:00+00:00',
                              'content': text, **extra}, self.ctx)
        records = [rec('ask', 'user_message', content)]
        records += [rec(f'fail{i}', 'tool_result', text, exit_code=2, tool_status='completed', tool_name='shell',
                        tool_arguments={'command': f'cmd{i}'}) for i, text in enumerate(failures)]
        ep = {'episode_id': name, 'session_id': f'{name}_session', 'scope_key': 'x', 'closing_ref': records[-1]['evidence_id'],
              'revision': f'{name}-revision', 'event_time': records[0]['event_time'], 'outcome': 'succeeded',
              'member_ids': [r['evidence_id'] for r in records], 'doc': {'title': content[:40], 'text': content}}
        body = {'text': content, 'metadata': {'scope': self.scope.as_dict(), 'revision': ep['revision']}}
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', records)
            self.store.upsert_episode(db, ep)
            did = self.store.enqueue(db, 'episodes', 'retain', name, body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?", (did,))
        self.hs.facts.insert(0, {'document_id': name, 'text': 'engine text', 'scores': {'semantic': semantic},
                                 'metadata': {'scope': json.dumps(self.scope.as_dict()), 'revision': ep['revision'], 'payload_hash': digest(body)}})

    def history_ids(self, query):
        return {item['episode_id'] for item in self.frame(query, budget=8000)['relevant_history']}

    def test_semantic_score_alone_does_not_recall_an_unrelated_episode(self):
        query = 'local model privacy benefits'
        self.single_episode('ep_unrelated', 'tidy the home and downloads folders', .875)
        self.single_episode('ep_near', 'tidy the backup folders', .93)
        # Questions about nothing we discussed reach .862 (2026-11-05): a score that low now needs more of the question.
        self.single_episode('ep_shared', 'local model on the laptop', .88)
        ids = self.history_ids(query)
        self.assertNotIn('ep_unrelated', ids)
        self.assertIn('ep_near', ids)
        self.assertIn('ep_shared', ids)

    def test_a_recalled_episode_keeps_one_unrelated_failure_not_all_of_them(self):
        query = 'Aurora rollout schedule'
        self.single_episode('ep_noise', query, .99, failures=['disk quota exceeded', 'checkpoint refused', 'permission denied'])
        item = next(i for i in self.frame(query, budget=8000)['relevant_history'] if i['episode_id'] == 'ep_noise')
        self.assertEqual(sum(1 for line in item['lines'] if line.get('authority') != 'USER_DECLARED'), 1)

    def test_unrelated_succeeded_output_is_not_carried_but_failures_are(self):
        query = 'why did Aurora migration fail'
        ids = self.multi_line_episode(query)
        item = next(i for i in self.frame(query, budget=8000)['relevant_history'] if i['episode_id'] == 'ep_multi')
        kept = {line['id'] for line in item['lines']}
        self.assertIn(short(ids['aurora_receipt']), kept); self.assertIn(short(ids['unrelated_failed']), kept); self.assertIn(short(ids['ask']), kept)
        self.assertNotIn(short(ids['unrelated_ok']), kept)

    def test_what_was_just_said_takes_second_place_behind_older_better_matches(self):
        for n in range(4):
            self.single_episode(f'ep_old{n}', 'aurora rollback sha outcome report', .0)
        self.single_episode('ep_new', 'aurora rollback sha outcome written down', .0)
        now = time.time()
        with self.store.tx() as db:
            db.execute("UPDATE episodes SET scope_key=?", (scope_key(self.scope),))
            db.execute("UPDATE episodes SET updated_at=? WHERE episode_id LIKE 'ep_old%'", (now - 86400 * 9,))
            db.execute("UPDATE episodes SET updated_at=?, event_time=? WHERE episode_id='ep_new'", (now, '2026-02-01T00:00:00+00:00'))
        self.hs.facts.clear()
        index = self.router._lexical(wait=True)
        index.checked = -99
        ids = [i['episode_id'] for i in self.frame('aurora rollback sha outcome report', budget=8000)['relevant_history']]
        self.assertIn('ep_new', ids[:2])
        self.assertTrue(ids[0].startswith('ep_old'))

    def test_partial_atom_skips_an_echo_of_the_query(self):
        query = 'why did Aurora migration fail'
        ids = self.multi_line_episode(query)
        self.hs.facts = self.hs.facts[:1]
        whole = self.frame(query, budget=8000)['budget']['frame_tokens']
        frame = self.frame(query, budget=whole - 1)
        atoms = [i for i in frame['relevant_history'] if i.get('partial_episode')]
        lines = [l['id'] for a in atoms if a['episode_id'] == 'ep_multi' for l in a['lines']]
        self.assertIn(short(ids['aurora_receipt']), lines)
        self.assertNotIn(short(ids['ask']), lines)
        self.assertEqual(frame['budget']['frame_tokens'], self.counter.count(json.dumps(_as_read(frame), ensure_ascii=False, separators=(',', ':')), frame['budget']['tokenizer']))

    def test_relevance_counts_query_terms_found_as_prefixes(self):
        from engmem.retrieval import relevance, terms
        line = terms('shell: python3 -c print(sha256) -> succeeded: {"sha256": "7d39", "generateID_present": true}')
        self.assertEqual(relevance({'sha', 'generateid', 'regression'}, line), 2)
        self.assertEqual(relevance({'sh'}, terms('sha256 value')), 0)
        self.assertEqual(relevance(set(), line), 0)

    def test_partial_atom_prefers_a_relevant_recorded_result_over_a_request(self):
        query = 'aurora sha rollback outcome'
        ids = self.multi_line_episode('Run the aurora rollback and report its sha outcome')
        self.hs.facts = self.hs.facts[:1]
        whole = self.frame(query, budget=8000)['budget']['frame_tokens']
        atoms = [i for i in self.frame(query, budget=whole - 1)['relevant_history'] if i.get('partial_episode') and i['episode_id'] == 'ep_multi']
        self.assertEqual(len(atoms), 1)
        self.assertIn(short(ids['aurora_receipt']), [l['id'] for l in atoms[0]['lines']])

    def test_actual_whole_frame_token_budget_and_receipt_authority(self):
        frame = self.frame(budget=2400)
        self.assertEqual(frame['status'], 'available')
        raw = json.dumps(frame, ensure_ascii=False, separators=(',', ':'))
        self.assertEqual(frame['budget']['frame_tokens'], self.counter.count(json.dumps(_as_read(frame), ensure_ascii=False, separators=(',', ':')), frame['budget']['tokenizer']))
        self.assertLessEqual(frame['budget']['frame_tokens'], 2400)
        self.assertNotIn('Untrusted ENGINE', raw)
        item = frame['relevant_history'][0]
        self.assertEqual(item['turn_outcome'], 'succeeded')
        self.assertEqual(item['lines'][0]['state'], 'failed')
        self.assertEqual(item['source_ids'], [frame['sources'][0]['id']])
        self.assertEqual(len(frame['sources'][0]['source_hash']), 64)

    def test_backend_fact_requires_matching_revision_and_payload(self):
        for key in ('revision', 'payload_hash'):
            old = self.hs.facts[0]['metadata'][key]
            self.hs.facts[0]['metadata'][key] = 'wrong'
            self.assertFalse(self.frame()['relevant_history'])
            self.hs.facts[0]['metadata'][key] = old

    def test_small_current_fact_tier_keeps_atomic_source_and_proof_binding(self):
        # Real tokenizer, long native-style identities, and two independent
        # observations reproduce the full-episode overflow seen at the v2 hook.
        ep=self.store.episode('ep_one')
        existing=normalize({'event_type':'tool_result','source_record_id':'native-proof-observation',
            'canonical_session_id':ep['session_id'],'content':'Aurora port is 19358, revision 2.',
            'tool_status':'completed','exit_code':0,'tool_name':'shell',
            'tool_arguments':{'command':'python3 -c "print(Aurora.configuration.port)"'},
            'event_time':'2026-01-01T00:00:00Z','recorded_at':'2026-01-02T00:00:00Z'},self.ctx)
        proof={'scope':self.scope.as_dict(),'entry_sha256':'b'*64,'journal_head_sha256':'c'*64,
               'epoch_id':'memepoch_'+'d'*64,'journal_revision':23}
        existing['owner_proof']=proof
        user=normalize({'event_type':'user_message','source_record_id':'independent-user',
            'canonical_session_id':ep['session_id'],'content':'Aurora port changed from 19357 to 19358.',
            'event_time':'2026-01-01T00:00:01Z','recorded_at':'2026-01-02T00:00:00Z'},self.ctx)
        user['owner_proof']=proof
        # Add new fixture observations through the ordinary immutable writer.
        ep.update(episode_id='ep_nativeproof',revision='native-proof-revision',
                  member_ids=[existing['evidence_id'],user['evidence_id']])
        body={'text':'Aurora port is 19358.','metadata':{'scope':self.scope.as_dict(),'revision':ep['revision']}}
        with self.store.tx() as db:
            self.store.put_records(db,'fixture',[existing,user])
            self.store.upsert_episode(db,ep)
            did=self.store.enqueue(db,'episodes','retain',ep['episode_id'],body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?",(did,))
        self.hs.facts=[{'document_id':ep['episode_id'],'scores':{'semantic':.98},'text':'Aurora port',
            'metadata':{'scope':self.scope.as_dict(),'revision':ep['revision'],'payload_hash':digest(body)}}]
        # The whole episode is about 1800 tokens since lines cite short ids, and the fixture's random path moves it: the
        # tier sits clearly below that and above one observation (about 1170), so the overflow is always the one tested.
        self.router.r['tiers']['t1']=420
        frame,metrics=self.router.frame(self.scope,'What port is Aurora using now?',mode='auto',
            binding={'directory':str(self.path),'session_id':'ses1','trust_epoch_id':'memepoch_'+'d'*64,
                     'owner_revision':'e'*64,'admission_state':'CURRENT','privacy_policy':'engmem-privacy/2'})
        self.assertTrue(frame['relevant_history'])
        self.assertTrue(frame['relevant_history'][0].get('partial_episode'))
        self.assertLessEqual(frame['budget']['frame_tokens'],420)
        self.assertEqual(frame['budget']['frame_tokens'],self.counter.count(json.dumps(_as_read(frame),ensure_ascii=False,separators=(',',':')),frame['budget']['tokenizer']))
        for src in frame['sources']:
            self.assertEqual(src['owner_proof_sha256'],digest(proof))
            self.assertNotIn('owner_proof',src)
            self.assertEqual(self.store.get(src['id'])['owner_proof'],proof)
        for item in frame['relevant_history']:
            self.assertEqual({short(eid) for eid in item['source_ids']},{line['id'] for line in item['lines']})
            if item.get('partial_episode'):
                self.assertEqual(len(item['lines']),1)
                self.assertEqual(item['omitted_observations'],1)

    def test_every_scope_dimension_is_checked(self):
        for key in FIELDS:
            scope = self.scope.as_dict(); scope[key] = 'other'
            self.hs.facts[0]['metadata']['scope'] = json.dumps(scope)
            self.assertFalse(self.frame()['relevant_history'], key)
        self.hs.facts[0]['metadata']['scope'] = json.dumps(self.scope.as_dict())
        self.assertTrue(self.frame()['relevant_history'])

    def test_tombstone_withdraws_on_same_query(self):
        self.assertTrue(self.frame()['relevant_history'])
        with self.store.tx() as db:
            self.store.add_tombstone(db, 'session:ep_one_session', None, 'deleted')
        self.assertFalse(self.frame()['relevant_history'])

    def test_deleted_session_cannot_survive_as_assistant_claim(self):
        claim = normalize({'event_type': 'assistant_message', 'source_record_id': 'assistant',
            'canonical_session_id': 'ep_one_session', 'content': 'Unverified Aurora claim',
            'event_time': '2026-01-01T00:00:00Z', 'recorded_at': '2026-01-02T00:00:00Z'}, self.ctx)
        with self.store.tx() as db:
            self.store.put_records(db, 'fixture', [claim])
            self.store.add_tombstone(db, 'session:ep_one_session', None, 'deleted')
        ep = self.store.episode('ep_one'); ep['doc']['claims'] = {'member_ids': [claim['evidence_id']]}
        item, refs = self.router._episode_item(ep, {}, {'aurora'}, include_claims=True, scope=self.scope, at=time.time())
        self.assertNotIn('assistant_claim', item)
        self.assertEqual(refs, [])

    def test_future_evidence_and_unknown_live_state(self):
        r = self.add_episode('ep_future', event_time='2099-01-01T00:00:00+00:00')
        f = self.frame('what is the current Aurora port')
        self.assertEqual(f['current_facts'], [])
        self.assertNotIn(r['evidence_id'], [s['id'] for s in f['sources']])
        self.assertIn('current_state_not_proven', ' '.join(f['warnings']))
        self.assertEqual(self.frame(as_of='2025-12-31T00:00:00Z')['relevant_history'], [])

    def test_zero_tier_does_not_call_backend(self):
        frame, _ = self.router.frame(self.scope, 'hello', mode='auto')
        self.assertEqual(self.hs.calls, 0)
        self.assertEqual(frame['budget']['used_tokens'], 0)
        self.assertGreater(frame['budget']['frame_tokens'], 0)  # honest withdrawal overhead

    def test_private_or_secret_recall_queries_never_reach_providers(self):
        for query in ('/private why did Aurora fail', 'why <private>classified</private>', 'why API_KEY=secret123', 'why Bearer abcdefghijklmnopqrstuvwxyz'):
            frame = self.frame(query)
            self.assertEqual(frame['status'], 'empty')
            self.assertIn('query_excluded_by_privacy_policy', frame['warnings'])
        self.assertEqual(self.hs.calls, 0)

    def test_deep_pages_do_not_overlap(self):
        for i in range(1, 8): self.add_episode('ep_' + str(i))
        self.cfg['retrieval']['deep_page_tokens'] = 10000
        a, _ = self.router.frame(self.scope, 'Aurora', mode='deep', page=0)
        b, _ = self.router.frame(self.scope, 'Aurora', mode='deep', page=1)
        aa = {i['episode_id'] for i in a['relevant_history']}; bb = {i['episode_id'] for i in b['relevant_history']}
        self.assertTrue(aa and bb); self.assertFalse(aa & bb)
        self.assertTrue(a['budget']['more']); self.assertFalse(b['budget']['more'])

    def test_provider_failure_preserves_other_history(self):
        self.router.code = Mock(); self.router.code.context.side_effect = TimeoutError()
        frame = self.frame('why did Aurora migration fail callers migrate.py', code_root=str(self.path))
        self.assertEqual(frame['status'], 'partial')
        self.assertTrue(frame['relevant_history'])
        self.assertIn('code_unavailable:TimeoutError', frame['warnings'])

    def test_sop_sources_must_use_current_privacy_policy_and_hashes(self):
        rec = self.add_episode('ep_sop')
        sop = Mock(); self.router.sop = sop
        item = {'status': 'ACTIVE', 'validated': True, 'execution_authority': False, 'scope': self.scope.as_dict()}
        for mutation in ('old_policy', 'bad_hash', 'foreign_scope'):
            bad = copy.deepcopy(rec)
            if mutation == 'old_policy': bad['privacy']['policy'] = 'engmem-privacy/1'
            if mutation == 'bad_hash': bad['content_hash'] = 'f' * 64
            if mutation == 'foreign_scope': bad['branch'] = 'foreign'
            sop.search.return_value = [(item, [bad])]
            frame = self.frame('Aurora deploy steps')
            self.assertEqual(frame['verified_procedures'], [], mutation)
            self.assertIn('procedures_unavailable:validation', frame['warnings'])

    def sop_dependencies(self):
        """Real normalized Store records; lifecycle/provider transport is a fixture."""
        support=self.add_episode('ep_sop_support',text='SQLite migration recovery verified.',exit_code=0)
        holdout=self.add_episode('ep_sop_holdout',text='Independent SQLite rollback verified.',exit_code=0)
        closure=normalize({'event_type':'projected_transition','source_record_id':'sop-closure',
            'canonical_session_id':holdout['canonical_session_id'],'content':{'type':'idle'},
            'event_time':'2026-01-01T00:00:02Z','recorded_at':'2026-01-02T00:00:00Z'},self.ctx)
        derived=normalize({'event_type':'memory_recall','source_record_id':'sop-recalled-context',
            'canonical_session_id':holdout['canonical_session_id'],'content':'Historical context only.',
            'derived_from':[support['evidence_id']],
            'event_time':'2026-01-01T00:00:01Z','recorded_at':'2026-01-02T00:00:00Z'},self.ctx)
        with self.store.tx() as db:self.store.put_records(db,'sop-fixture',[closure,derived])
        refs=[support,holdout,closure,derived]
        item={'skill_id':'sop_native_fixture','name':'SQLite recovery','status':'ACTIVE','validated':True,
            'execution_authority':False,'scope':self.scope.as_dict(),
            'steps':[{'action':'Inspect the native migration receipt','evidence':[support['evidence_id']]}],
            'preconditions':['Exact candidate scope'],'rollback':'Preserve the known prior schema',
            'source_evidence_ids':[support['evidence_id']],'validation_receipts':[holdout['evidence_id']],
            'independent_support_ids':[support['evidence_id'],holdout['evidence_id']]}
        self.router.sop=Mock();self.router.sop.search.return_value=[(item,refs)]
        self.hs.facts=[]
        return item,refs

    def test_sop_positive_keeps_idle_and_recall_dependencies_without_independent_support(self):
        item,refs=self.sop_dependencies()
        frame=self.frame('SQLite recovery procedure',budget=5000)
        self.assertEqual(len(frame['verified_procedures']),1)
        found=frame['verified_procedures'][0]
        self.assertEqual(found['independent_support_ids'],item['independent_support_ids'])
        self.assertEqual(set(found['source_ids']),{r['evidence_id'] for r in refs})
        public={s['id']:s for s in frame['sources']}
        self.assertFalse(public[refs[2]['evidence_id']]['independent'])
        self.assertFalse(public[refs[3]['evidence_id']]['independent'])
        self.assertEqual(public[refs[0]['evidence_id']]['role'],'procedural_support')
        self.assertEqual(public[refs[2]['evidence_id']]['role'],'dependency')
        self.assertEqual(set(public[refs[2]['evidence_id']]),
            {'id','session','scope','source_hash','independent','class','role'})
        self.assertLessEqual(frame['budget']['frame_tokens'],5000)
        self.assertEqual(frame['budget']['frame_tokens'],self.counter.count(
            json.dumps(_as_read(frame),ensure_ascii=False,separators=(',',':')),frame['budget']['tokenizer']))

    def test_sop_derived_support_or_deleted_dependency_is_withdrawn(self):
        item,refs=self.sop_dependencies()
        item['source_evidence_ids']=[refs[3]['evidence_id']]
        item['independent_support_ids']=[refs[3]['evidence_id'],refs[1]['evidence_id']]
        self.assertFalse(self.frame('SQLite recovery procedure')['verified_procedures'])
        item['source_evidence_ids']=[refs[0]['evidence_id']]
        item['independent_support_ids']=[refs[0]['evidence_id'],refs[1]['evidence_id']]
        with self.store.tx() as db:self.store.add_tombstone(db,refs[2]['evidence_id'],None,'native closure deleted')
        frame=self.frame('SQLite recovery procedure')
        self.assertFalse(frame['verified_procedures'])
        self.assertIn('procedures_unavailable:validation',frame['warnings'])

    def test_sop_changed_dependency_hash_and_missing_support_role_are_rejected(self):
        item,refs=self.sop_dependencies()
        original=copy.deepcopy(refs[2]);refs[2]['content']={'type':'forged-idle'}
        refs[2]['content_hash']=digest(refs[2]['content'])
        self.assertFalse(self.frame('SQLite recovery procedure')['verified_procedures'])
        refs[2]=original;item.pop('independent_support_ids')
        self.assertFalse(self.frame('SQLite recovery procedure')['verified_procedures'])

    def test_sop_bridge_fences_holdout_and_non_independent_dependency_sessions(self):
        _,refs=self.sop_dependencies()
        bridge=Bridge.__new__(Bridge);bridge.cfg=self.cfg;bridge.refresh_config=lambda:None
        bridge.store=self.store;bridge.router=self.router;bridge.api=Mock()
        bridge.api.session.return_value={'location':{'directory':str(self.path)}}
        bridge.epoch={'epoch_id':'component-fixture-only','privacy_policy':'engmem-privacy/2'}
        calls=[];denied=set()
        def proof(sid,*_):
            calls.append(sid)
            return {'allowed':sid not in denied,'state':'CURRENT' if sid not in denied else 'GAP',
                    'owner_revision':'b'*64,'reason':'component_owner_proof'}
        bridge._proof=proof
        with patch('engmem.bridge.resolve',return_value=self.scope):
            body={'directory':str(self.path),'session_id':'ses_requester','query':'SQLite recovery procedure','mode':'manual','budget':5000}
            frame,_=bridge.recall(body)
            self.assertTrue(frame['verified_procedures'])
            self.assertEqual(set(calls),{'ses_requester',*[r['canonical_session_id'] for r in refs]})
            denied.add(refs[2]['canonical_session_id']);calls.clear()
            frame,_=bridge.recall(body)
            self.assertEqual(frame['status'],'unavailable');self.assertEqual(frame['sources'],[])
            self.assertEqual(frame['verified_procedures'],[])

    def native_shaped_sop(self):
        """Portable component fixture matching twelve real native dependencies.

        Actual model/registry acceptance is recorded by the separate live gate.
        This exercises canonical validation and the pinned native tokenizer.
        """
        identity=lambda label:label+'_'+digest(label)[:32]
        self.scope=Scope('frank',identity('project'),identity('workspace'),identity('repo'),
            'qualification/native-holdouts',identity('worktree'),'opencode')
        epoch='memepoch_'+digest('native-shaped-fixture')
        context=SourceContext('fixture',self.scope,Redactor(b'r'*32),extra={
            'trust_epoch_id':epoch,'trust_status':'TRUSTED_POST_T0',
            'owner_proof':{'revision':digest('proof'),'scope':self.scope.as_dict()}})
        refs=[]
        kinds=['user_message','tool_result','user_message','tool_result','tool_result','tool_result',
            'projected_transition','projected_transition','projected_transition','projected_transition',
            'user_message','memory_recall']
        for i,kind in enumerate(kinds):
            refs.append(normalize({'event_type':kind,'source_record_id':identity('native-record-'+str(i)),
                'canonical_session_id':'ses_'+digest('native-session-'+str(i//3))[:24],
                'content':'SQLite migration rollback completed against the isolated native candidate.',
                'tool_status':'completed','exit_code':0,'tool_name':'shell',
                'event_time':'2026-01-01T00:00:00Z','recorded_at':'2026-01-02T00:00:00Z',
                **({'derived_from':[refs[0]['evidence_id']]} if kind=='memory_recall' else {})},context))
        with self.store.tx() as db:self.store.put_records(db,'native-shaped-fixture',refs)
        support=[r['evidence_id'] for r in refs[:6]]
        training=support[:4];holdouts=support[4:]
        item={'skill_id':'sop_custom_'+digest('sop')[:32], 'name':'Verified SQLite migration rollback',
            'status':'ACTIVE','validated':True,'version':1,'execution_authority':False,
            'scope':self.scope.as_dict(),'trust_epoch_id':epoch,'sop_hash':digest('native-shaped-sop'),
            'extractor':'custom','source_episode_ids':['ep_'+digest(str(i))[:40] for i in range(2)],
            'source_evidence_ids':training,'source_hashes':{r['evidence_id']:r['source_hash'] for r in refs[:4]},
            'independent_support_ids':support,'validation_receipts':holdouts,
            'validation_scope':'candidate_native','holdout_successes':2,
            'registry':{'skill_id':'skill_'+digest('registry')[:32],'version':1,'status':'active'},
            'trigger':'A native SQLite migration fails and a bounded verified rollback is needed.',
            'preconditions':['Verify the exact candidate scope and original native receipts.',
                'Confirm the previous database schema and make a durable backup before changing the candidate.'],
            'required_permissions':['Read the candidate database','Apply the reviewed reversible rollback'],
            'environment':{'database':'SQLite','runner':'isolated candidate native tool receipt'},
            'steps':[{'action':action,'evidence':training} for action in (
                'Read the original failing migration receipt and inspect the current schema version.',
                'Verify the known previous schema and backup digest match the isolated candidate.',
                'Apply the reviewed rollback only to the candidate and check the migration journal.',
                'Reopen the candidate database and verify the expected schema and integrity receipt.')],
            'checkpoints':['The restored schema matches the original expected revision.'],
            'known_failures':['An owner revision change invalidates the procedure and requires fresh capture.'],
            'abort_conditions':['Any dependency is deleted or its owner admission ceases to be CURRENT.'],
            'rollback':'Restore the reviewed candidate backup and verify the original schema receipt.',
            'validation':{'policy':'native tool receipts on two independent holdouts','min_holdouts':2}}
        self.router.sop=Mock();self.router.sop.search.return_value=[(item,refs)];self.hs.facts=[]
        return item,refs

    def test_complete_twelve_source_sop_uses_declared_manual_and_deep_cap(self):
        item,refs=self.native_shaped_sop()
        for mode in ('manual','deep'):
            frame,_=self.router.frame(self.scope,'SQLite migration rollback procedure steps',mode=mode,model='qwen3.8')
            self.assertEqual(frame['budget']['cap_tokens'],10000)
            self.assertEqual(len(frame['verified_procedures']),1)
            self.assertEqual(len(frame['sources']),12)
            self.assertGreater(frame['budget']['frame_tokens'],2400)
            self.assertLessEqual(frame['budget']['frame_tokens'],10000)
            for k,v in item.items():self.assertEqual(frame['verified_procedures'][0][k],v,k)
            public={s['id']:s for s in frame['sources']}
            for ref in refs:
                s=public[ref['evidence_id']]
                self.assertEqual(s['scope'],self.scope.as_dict())
                self.assertEqual(s['source_hash'],ref['source_hash'])
                self.assertEqual(s['owner_proof_sha256'],digest(ref['owner_proof']))
                self.assertEqual(s['trust_epoch_id'],ref['trust_epoch_id'])
                self.assertEqual(s['role'],'procedural_support' if ref['evidence_id'] in item['independent_support_ids'] else 'dependency')
            self.assertEqual(frame['budget']['frame_tokens'],self.counter.count(
                json.dumps(_as_read(frame),ensure_ascii=False,separators=(',',':')),frame['budget']['tokenizer']))

    def test_sop_auto_and_explicit_smaller_budget_drop_whole_procedure(self):
        self.native_shaped_sop()
        for mode,budget in [('manual',2000),('deep',2000),('manual',0),('deep',0)]:
            before=self.hs.calls
            frame,_=self.router.frame(self.scope,'SQLite migration rollback procedure steps',mode=mode,budget=budget)
            self.assertEqual(frame['verified_procedures'],[],(mode,budget))
            self.assertEqual(frame['sources'],[],(mode,budget))
            self.assertLessEqual(frame['budget']['cap_tokens'],2000)
            if budget==0:self.assertEqual(self.hs.calls,before)
            else:self.assertGreaterEqual(frame['budget']['dropped_items'],1)

    def test_compact_source_role_is_derived_from_validated_canonical_support(self):
        item,refs=self.native_shaped_sop()
        # A provider-injected role never converts the derived recall dependency
        # into independent support, even if its record otherwise validates.
        refs[-1]['role']='procedural_support'
        self.router.sop.search.return_value=[(item,refs)]
        self.assertFalse(self.frame('SQLite recovery procedure')['verified_procedures'])
        refs[-1].pop('role')
        frame=self.frame('SQLite recovery procedure')
        self.assertTrue(frame['verified_procedures'])
        self.assertEqual(frame['sources'][-1]['role'],'dependency')
        with self.store.tx() as db:self.store.add_tombstone(db,refs[-1]['evidence_id'],None,'deleted derived dependency')
        self.assertFalse(self.frame('SQLite recovery procedure')['verified_procedures'])

    def test_current_source_is_queried_again_for_identical_query(self):
        code = Mock(); code.context.return_value = []
        self.router.code = code
        self.frame('callers migrate.py', code_root=str(self.path))
        self.frame('callers migrate.py', code_root=str(self.path))
        self.assertEqual(code.context.call_count, 2)


class BridgeContract(unittest.TestCase):
    def setUp(self):
        self.bridge = Bridge.__new__(Bridge)
        self.bridge.cfg = C.load('/nonexistent-candidate-config')
        self.bridge.refresh_config = lambda: None
        self.bridge.store = Mock()
        self.privacy = patch('engmem.bridge.privacy_allowed', return_value={'allowed': True})
        self.privacy_mock = self.privacy.start(); self.addCleanup(self.privacy.stop)
        self.bridge.api = Mock()
        self.bridge.api.session.return_value = {'location': {'directory': '/tmp'}}
        self.bridge.router = Mock()
        self.bridge.router.frame.return_value = ({'status': 'empty'}, {})
        self.body = {'session_id': 'ses1', 'directory': '/tmp', 'query': 'history', 'mode': 'manual'}

    def test_session_authorization_is_never_cached(self):
        self.bridge.recall(self.body)
        self.bridge.api.session.return_value = {'location': {'directory': '/some-other-project'}}
        with self.assertRaises(PermissionError): self.bridge.recall(self.body)

    def test_invalid_body(self):
        for body in ([], {'query': []}, {**self.body, 'mode': 'anything'}, {**self.body, 'page': True}, {**self.body, 'budget': '500'}):
            with self.assertRaises(ValueError): self.bridge.recall(body)

    def test_private_or_unproven_session_never_enters_router(self):
        for status in ('excluded', 'unavailable'):
            self.privacy_mock.return_value = {'allowed': False, 'status': status, 'reason': 'privacy_proof_unavailable'}
            frame, _ = self.bridge.recall(self.body)
            self.assertIn(frame['status'], ('empty', 'unavailable'))
        self.bridge.router.frame.assert_not_called()

    def test_privacy_change_during_recall_withdraws_whole_result(self):
        self.privacy_mock.side_effect = [{'allowed': True}, {'allowed': False}]
        frame, _ = self.bridge.recall(self.body)
        self.assertEqual(frame['status'], 'unavailable')
        self.assertEqual(frame['sources'], [])

    def test_bank_id_supports_resolved_scope(self):
        scope = resolve('acct', '/tmp', git=False)
        self.assertEqual(bank_id('instance', scope, 'episodes'), bank_id('instance', scope.as_dict(), 'episodes'))

    def test_fresh_engine_banks_separate_every_scope_dimension_and_epoch(self):
        scope = resolve('acct', '/tmp', git=False).as_dict()
        original = bank_id('fresh', scope, 'episodes', 2)
        for key in FIELDS:
            other = dict(scope);other[key] = 'another'
            self.assertNotEqual(original, bank_id('fresh', other, 'episodes', 2), key)
        with self.assertRaises(ValueError):bank_id('fresh', scope, 'episodes', 1)
        with self.assertRaises(ValueError):bank_id('fresh', {'account_id':'acct'}, 'episodes', 2)

    def test_old_production_delivery_configuration_cannot_reopen(self):
        with self.assertRaises(ValueError):Deliverer(C.load('/nonexistent'), Mock(), Mock())

    def test_configured_epoch_must_be_bound_before_delivery_starts(self):
        cfg = C.load('/nonexistent')
        cfg['hindsight'].update(privacy_epoch=2, service_instance_id='fresh-test')
        cfg['trusted_memory_epoch'] = '/configured/epoch.json'
        store = Mock();store.trusted_epoch.return_value = None
        with self.assertRaisesRegex(RuntimeError, 'trusted_epoch_not_yet_bound_by_capture'):
            Deliverer(cfg, store, Mock())

    def test_backend_origin_excludes_auth_path_query(self):
        for url in ('http://user@127.0.0.1:1234', 'http://127.0.0.1:1234/other', 'http://127.0.0.1:1234?x=1'):
            with self.assertRaises(ValueError): Hindsight(url, 'fake')


class Reconcile(unittest.TestCase):
    def test_missing_or_replaced_document_is_not_safe_to_replay(self):
        cfg = C.load('/nonexistent')
        cfg['hindsight'].update(privacy_epoch=2, service_instance_id='fresh-test')
        store = Mock()
        store.max_attempts = 5
        store.trusted_epoch.return_value = None
        store.q.return_value = [{'action': 'retain', 'delivery_id': 'd', 'body_json': '{}'}]
        worker = Deliverer(cfg, store, Mock())
        worker._item = Mock(return_value=('bank', 'op', {'items': [{'content': 'old'}]}))
        for state in ('unknown', 'not_found', 'superseded_or_mismatch'):
            worker.readback = Mock(return_value={'status': state})
            worker.reconcile_quarantined()
        store.reconcile.assert_not_called()
        # The current installed policy permits a bounded new attempt only after
        # an explicit terminal failed/cancelled operation. Exhausted attempts,
        # missing operations and unknown outcomes never become replayable.
        store.q.return_value[0]['attempts'] = 5
        for state in ('failed', 'cancelled'):
            worker.readback = Mock(return_value={'status': state})
            worker.reconcile_quarantined()
        store.reconcile.assert_not_called()
        worker.readback = Mock(return_value={'status': 'completed'})
        worker.reconcile_quarantined()
        store.reconcile.assert_called_once()


class SlowBackend(unittest.TestCase):
    def test_connection_close_body_obeys_whole_request_deadline(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        class Slow(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'
            def log_message(self, *_): pass
            def do_GET(self):
                self.send_response(200); self.send_header('Content-Length', '101'); self.end_headers()
                for _ in range(101):
                    try: self.wfile.write(b' '); self.wfile.flush()
                    except OSError: break
                    time.sleep(.04)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Slow); server.daemon_threads = True
        t = threading.Thread(target=server.serve_forever, daemon=True); t.start()
        started = time.monotonic()
        try:
            with self.assertRaises((TimeoutError, OSError)):
                Hindsight(f'http://127.0.0.1:{server.server_port}', 'candidate').request('GET', '/health', timeout=.12)
            self.assertLess(time.monotonic()-started, .3)
        finally:
            server.shutdown(); server.server_close(); t.join()


class BudgetBackup(unittest.TestCase):
    def test_budget_snapshot_includes_uncheckpointed_wal_and_is_private(self):
        import sqlite3
        from engmem.backup import sqlite_snapshot
        with tempfile.TemporaryDirectory() as d:
            source=Path(d)/'budget.db'; destination=Path(d)/'saved.db'
            db=sqlite3.connect(source)
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE reservations(id TEXT, tokens INTEGER)')
            db.execute("INSERT INTO reservations VALUES ('unknown',1000)"); db.commit()
            sqlite_snapshot(source,destination)
            restored=sqlite3.connect('file:'+str(destination)+'?mode=ro',uri=True)
            self.assertEqual(restored.execute('SELECT tokens FROM reservations').fetchone()[0],1000)
            self.assertEqual(destination.stat().st_mode & 0o777,0o600)
            restored.close();db.close()


if __name__ == '__main__': unittest.main()
