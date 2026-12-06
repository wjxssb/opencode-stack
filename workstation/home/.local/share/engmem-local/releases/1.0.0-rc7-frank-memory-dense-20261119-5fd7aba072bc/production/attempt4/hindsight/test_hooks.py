"""No-network hook checks against the actual installed candidate overlay."""
import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from engmem.job_budget import JobLedger, JobLimits, JobStopped, payload_hash
from hindsight_api.engine import engmem_jobs as hooks


class HookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir='/job-state')
        self.root=Path(self.tmp.name);self.db=JobLedger(self.root/'jobs.db',allowed_root=self.root)
        self.patch=patch.dict(os.environ,{'ENGMEM_REQUIRE_JOBS':'true','ENGMEM_JOB_LEDGER_ROOT':str(self.root),'ENGMEM_JOB_LEDGER_PATH':str(self.db.path),'ENGMEM_JOB_GATE_URL':'http://127.0.0.1:1'})
        self.patch.start();self.token=hooks.CURRENT.set(None)

    def tearDown(self):
        hooks.CURRENT.reset(self.token);self.patch.stop();self.tmp.cleanup()

    def context(self,name='j',kind='consolidation',bank='bank'):
        self.db.create(name,bank,kind,JobLimits(3,4,1000,1000,time.time()+60),payload_hash({}))
        return hooks.JobContext(name,bank,kind,payload_hash({}))

    async def test_missing_context_blocks_central_llm_before_provider(self):
        called=[]
        class LLM:provider='openai'
        async def inner(self):called.append(True)
        with self.assertRaisesRegex(ValueError,'durable_job_context_required'):await hooks.model_entry(inner)(LLM())
        self.assertEqual(called,[])

    async def test_other_provider_cannot_bypass_budgeted_openai_transport(self):
        hooks.CURRENT.set(self.context())
        class LLM:provider='anthropic'
        async def inner(self):raise AssertionError('must never enter')
        with self.assertRaisesRegex(ValueError,'provider_not_job_qualified'):await hooks.model_entry(inner)(LLM())

    async def test_automatic_followon_has_no_authority_to_borrow_parent_job(self):
        self.assertFalse(hooks.allow_consolidation(False,False))
        hooks.CURRENT.set(self.context(kind='retain'))
        self.assertFalse(hooks.allow_consolidation(False,False))
        self.assertFalse(hooks.automatic_refresh_allowed())
        with self.assertRaises(ValueError):hooks.allow_consolidation(True,False)

    async def test_child_contexts_do_not_bleed_between_jobs(self):
        contexts=[self.context('a',bank='bank-a'),self.context('b',bank='bank-b')]
        async def branch(c):
            token=hooks.CURRENT.set(c)
            try:
                await asyncio.sleep(.01)
                threaded=await asyncio.to_thread(hooks.current)
                return hooks.current(),threaded
            finally:hooks.CURRENT.reset(token)
        values=await asyncio.gather(*(branch(c) for c in contexts))
        self.assertEqual(values,[(c,c) for c in contexts]);self.assertIsNone(hooks.CURRENT.get())

    async def test_persisted_task_datetime_runtime_metadata_and_collision(self):
        c=self.context();hooks.CURRENT.set(c)
        payload={'timestamp':datetime(2026,10,8,tzinfo=timezone.utc),'force':True}
        bound,op=hooks.prepare_task('bank','consolidation',payload)
        # JSON persistence preserves the precise engine-normalized datetime.
        from hindsight_api.engine.memory_engine import _json_default
        import json
        persisted=json.loads(json.dumps(bound,default=_json_default))
        persisted.update(type='consolidation',operation_id=str(op),operation_type='consolidation',bank_id='bank',_schema='test',_retry_count=0)
        self.assertEqual(hooks.task_hash(persisted),bound['_engmem_payload_hash'])
        _,again=hooks.prepare_task('bank','consolidation',payload);self.assertEqual(op,again)
        with self.assertRaises(ValueError):hooks.prepare_task('bank','consolidation',{**payload,'force':False})

    async def test_continuation_remains_same_durable_job(self):
        c=self.context();hooks.CURRENT.set(c)
        bound,op=hooks.prepare_task('bank','consolidation',{'force':True})
        fence=self.db.start_round('j',str(op),'worker')
        hooks.CURRENT.set(hooks.JobContext(c.job_id,c.bank_id,c.kind,c.request_hash,str(op),fence))
        self.assertTrue(hooks.allow_consolidation(False,True))
        follow,follow_id=hooks.prepare_task('bank','consolidation',{'force':False})
        self.assertEqual(follow['_engmem_job_id'],'j');self.assertNotEqual(follow_id,op)
        self.assertEqual(self.db.get('j')['rounds'],2)

    async def test_gate_origin_is_fixed_before_any_http(self):
        c=self.context();r=self.db.reserve_round('j','first',payload_hash({}));fence=self.db.start_round('j',r['round_id'],'worker')
        hooks.CURRENT.set(hooks.JobContext(c.job_id,c.bank_id,c.kind,c.request_hash,r['round_id'],fence))
        class Provider:base_url='http://example.invalid/v1'
        with self.assertRaisesRegex(ValueError,'unqualified_job_gate_origin'):await hooks.budgeted_create(Provider(),{})
        self.assertEqual(self.db.get('j')['calls'],0)


if __name__=='__main__':unittest.main(verbosity=2)
