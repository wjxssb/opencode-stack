"""Durable job grants through the actual gate handler; fake model, real ledgers."""
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from engmem.job_budget import JobLedger, payload_hash
from engmem.llmgate import Ledger, make_handler

CFG={'backend':'http://fixture.invalid','model':'fixture-model','max_tokens':64,
     'hold_seconds':0,'quiet_seconds':1,'require_jobs':True}
PAYLOAD={'messages':[{'role':'user','content':'example'}],'max_tokens':32}


class Monitor:
    def admit(self,seconds):return True
    def finish(self):pass


class JobGate(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.jobs=JobLedger(self.root/'jobs.db',allowed_root=self.root)
        self.global_ledger=Ledger(self.root/'global.jsonl',10000,max_requests=10)
        self.jobs.create('job','bank','retain',{'max_rounds':2,'max_calls':2,'max_prompt_tokens':100,
            'max_completion_tokens':100,'deadline':time.time()+60},payload_hash(PAYLOAD))
        self.round=self.jobs.reserve_round('job','retain',payload_hash(PAYLOAD))
        self.fence=self.jobs.start_round('job',self.round['round_id'],'worker')
        self.counter=patch('engmem.llmgate.NativeCounter.count',return_value=20)
        self.counter.start();self.addCleanup(self.counter.stop)
        self.stats={k:0 for k in ('completed','rejected_budget','rejected_busy','rejected_concurrency','backend_errors')}
        self.H=make_handler(CFG,'component-key',Monitor(),self.global_ledger,self.stats,self.jobs)

    def invoke(self,path,body,headers=None,backend=None):
        h=self.H.__new__(self.H);raw=json.dumps(body).encode()
        h.path=path;h.connection=None;h.rfile=io.BytesIO(raw)
        h.headers={'Authorization':'Bearer component-key','Content-Length':str(len(raw)),**(headers or {})}
        h.reply=lambda code,value:(code,value)
        with patch('engmem.llmgate.urllib.request.urlopen',side_effect=backend) as network:
            result=h.do_POST()
        return result,network.call_count

    def reserve(self):
        result,calls=self.invoke('/internal/job/reserve',{'job_id':'job','round_id':self.round['round_id'],
            'fence':self.fence,'payload':PAYLOAD})
        self.assertEqual((result[0],calls),(200,0))
        return result[1]

    def backend(self,request,timeout):
        job=self.jobs.get('job');self.assertEqual(job['call_records'][-1]['status'],'DISPATCHED')
        self.assertEqual(job['calls'],1)
        return io.BytesIO(json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'ok'}}],
             'usage':{'prompt_tokens':20,'completion_tokens':2,'total_tokens':22}}).encode())

    def dispatch(self,grant,backend=None,body=None):
        return self.invoke('/v1/chat/completions',body or grant['payload'],{
            'X-Engmem-Job-ID':'job','X-Engmem-Reservation-ID':grant['reservation_id']},backend or self.backend)

    def test_reserve_then_dispatch_charges_job_once_and_global_independently(self):
        grant=self.reserve();result,calls=self.dispatch(grant)
        self.assertEqual((result[0],calls),(200,1))
        job=self.jobs.get('job');self.assertEqual((job['calls'],job['prompt_charged'],job['completion_charged']),(1,20,2))
        self.assertEqual(self.global_ledger.remaining(),9978)

    def test_missing_job_never_contacts_model(self):
        result,calls=self.invoke('/v1/chat/completions',PAYLOAD,backend=self.backend)
        self.assertEqual((result[0],calls),(403,0))

    def test_cancel_between_grant_and_dispatch_denies_network(self):
        grant=self.reserve();self.jobs.cancel('job')
        result,calls=self.dispatch(grant)
        self.assertEqual((result[0],calls),(429,0))

    def test_body_change_or_reused_grant_never_dispatches_twice(self):
        grant=self.reserve();bad={**grant['payload'],'messages':[{'role':'user','content':'changed'}]}
        result,calls=self.dispatch(grant,body=bad)
        self.assertEqual(calls,0)
        self.assertNotEqual(result[0],200)
        result,calls=self.dispatch(grant);self.assertEqual((result[0],calls),(200,1))
        result,calls=self.dispatch(grant);self.assertEqual(calls,0);self.assertNotEqual(result[0],200)

    def test_transport_unknown_blocks_continuation_after_gate_restart(self):
        grant=self.reserve();result,calls=self.dispatch(grant,backend=TimeoutError())
        self.assertEqual((result[0],calls),(503,1))
        again=JobLedger(self.root/'jobs.db',allowed_root=self.root)
        self.assertEqual(again.get('job')['status'],'AMBIGUOUS')
        self.assertEqual(again.get('job')['completion_charged'],32)
        from engmem.job_budget import JobStopped
        with self.assertRaises(JobStopped):again.reserve_round('job','later','a'*64)

    def test_reserve_exact_native_token_count_and_fence_mandatory(self):
        result,calls=self.invoke('/internal/job/reserve',{'job_id':'job','round_id':self.round['round_id'],
            'fence':'wrong','payload':PAYLOAD})
        self.assertEqual((result[0],calls),(409,0))
        result,calls=self.invoke('/internal/job/reserve',{'job_id':'job','round_id':self.round['round_id'],'payload':PAYLOAD})
        self.assertEqual((result[0],calls),(409,0))
        result,calls=self.invoke('/internal/job/reserve',[])
        self.assertEqual((result[0],calls),(400,0))


if __name__=='__main__':unittest.main()
