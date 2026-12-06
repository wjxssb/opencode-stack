"""No listener/model call: in-memory HTTP handler + fake backend and real SQLite."""
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from engmem.llmgate import Ledger, SharedModelMonitor, make_handler, prepare_payload, verified_usage, _read_limited

ROOT=Path(__file__).resolve().parents[1]
CFG={'backend':'http://fixture.invalid','gateway_status':'http://fixture.invalid/status','model':'fixture-model',
     'gateway_model':'fixture-owner','max_tokens':64,'hold_seconds':0,'quiet_seconds':1}
PAYLOAD={'messages':[{'role':'user','content':'example'}],'max_tokens':32}

class Response(io.BytesIO):
    pass

class FakeMonitor:
    def __init__(self, allow=True): self.allow=allow;self.ours_inflight=False;self.admissions=0
    def admit(self, seconds):
        self.admissions+=1;self.ours_inflight=self.allow;return self.allow
    def finish(self): self.ours_inflight=False

class GateTests(unittest.TestCase):
    def setUp(self):
        self.counter = patch('engmem.llmgate.NativeCounter.count', return_value=20)
        self.counter.start();self.addCleanup(self.counter.stop)
        root=ROOT/'state/tests-gate';root.mkdir(parents=True,exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=root);self.root=Path(self.temp.name)
        self.ledger=Ledger(self.root/'ledger.jsonl',10_000)
    def tearDown(self): self.temp.cleanup()
    def invoke(self, payload=PAYLOAD, monitor=None, backend=None, headers=None):
        self.monitor=monitor or FakeMonitor();stats={k:0 for k in ('completed','rejected_busy','rejected_budget','rejected_concurrency','backend_errors')}
        H=make_handler(CFG,'fixture-key',self.monitor,self.ledger,stats)
        h=H.__new__(H);h.path='/v1/chat/completions';raw=json.dumps(payload).encode()
        h.headers={'Authorization':'Bearer fixture-key','Content-Length':str(len(raw)),**(headers or {})}
        h.rfile=io.BytesIO(raw);h.connection=None;h.reply=lambda code,body:(code,body)
        with patch('engmem.llmgate.urllib.request.urlopen',side_effect=backend) as request:
            result=h.do_POST()
        return result,stats,request.call_count
    def success(self, request, timeout):
        rows=self.rows();self.assertEqual(rows[-1][1],'reserved')
        self.assertLess(self.ledger.remaining(),10_000)
        self.assertTrue(self.monitor.ours_inflight)
        return Response(json.dumps({'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':'ok'}}],
                                    'usage':{'prompt_tokens':20,'completion_tokens':2,'total_tokens':22}}).encode())
    def rows(self):
        with sqlite3.connect(self.ledger.db_path) as db:
            return db.execute('SELECT reserved,state,charged,event FROM reservation').fetchall()
    def test_reserve_before_dispatch_and_settle_actual_usage(self):
        result,stats,calls=self.invoke(backend=self.success)
        self.assertEqual((result[0],calls,stats['completed']),(200,1,1))
        self.assertEqual(self.ledger.remaining(),9978);self.assertFalse(self.monitor.ours_inflight)
        self.assertEqual(self.rows()[0][1:3],('completed',22))
        self.assertNotIn('example',(self.root/'ledger.jsonl').read_text())
        self.assertNotIn('fixture-key',(self.root/'ledger.jsonl').read_text())
    def test_unknown_transport_is_fully_charged_on_restart(self):
        result,_,_=self.invoke(backend=TimeoutError())
        self.assertEqual(result[0],503);row=self.rows()[0]
        self.assertEqual(row[1],'unknown');self.assertEqual(row[0],row[2])
        again=Ledger(self.root/'ledger.jsonl',10_000)
        self.assertEqual(again.remaining(),10_000-row[0])
    def test_real_child_crash_after_reserve_survives_restart(self):
        code="from engmem.llmgate import Ledger; import os; l=Ledger(%r,10000); l.reserve(4000); os._exit(71)" % str(self.root/'ledger.jsonl')
        result=subprocess.run([sys.executable,'-B','-c',code],cwd=ROOT,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'},timeout=5)
        self.assertEqual(result.returncode,71)
        self.assertEqual(Ledger(self.root/'ledger.jsonl',10_000).remaining(),6000)
    def test_pending_and_unknown_carry_across_day_boundary(self):
        with patch.object(self.ledger,'_today',return_value='2026-10-08'):
            first=self.ledger.reserve(4000);second=self.ledger.reserve(2000)
            self.ledger.settle(second,{'status':'unknown'})
        with patch.object(self.ledger,'_today',return_value='2026-10-09'):
            self.assertEqual(self.ledger.remaining(),4000)
            self.ledger.settle(first,{'status':'completed'},500)
            self.assertEqual(self.ledger.remaining(),8000)
    def test_two_ledger_instances_cannot_oversubscribe(self):
        other=Ledger(self.root/'ledger.jsonl',10_000)
        barrier=threading.Barrier(2);results=[]
        def reserve(ledger): barrier.wait();results.append(ledger.reserve(6000))
        threads=[threading.Thread(target=reserve,args=(ledger,)) for ledger in (self.ledger,other)]
        for t in threads:t.start()
        for t in threads:t.join(5);self.assertFalse(t.is_alive())
        self.assertEqual(sum(v is not None for v in results),1)
        self.assertEqual(self.ledger.remaining(),4000)
    def test_legacy_current_day_budget_imported_once(self):
        path=self.root/'legacy.jsonl';path.with_suffix('.state.json').write_text(json.dumps({'day':self.ledger._today(),'tokens':1700,'calls':4}))
        ledger=Ledger(path,10_000);self.assertEqual(ledger.remaining(),8300)
        self.assertEqual(Ledger(path,10_000).remaining(),8300)
    def test_settle_duplicate_does_not_double_charge_or_refund_unknown(self):
        ident=self.ledger.reserve(1500);self.ledger.settle(ident,{'status':'unknown'})
        self.ledger.settle(ident,{'status':'completed'},10)
        self.assertEqual(self.ledger.remaining(),8500)
    def test_insufficient_full_reservation_rejects_before_network(self):
        self.ledger.reserve(9950)
        result,_,calls=self.invoke(backend=self.success)
        self.assertEqual((result[0],calls),(429,0))
    def test_fresh_admission_busy_rejects_before_dispatch(self):
        result,_,calls=self.invoke(monitor=FakeMonitor(False),backend=self.success)
        self.assertEqual((result[0],calls),(503,0));self.assertEqual(self.rows(),[])
    def test_missing_usage_cannot_refund_unknown(self):
        result,_,_=self.invoke(backend=lambda *a,**k:Response(b'{"choices":[{}]}'))
        self.assertEqual(result[0],503);self.assertEqual(self.rows()[0][1],'unknown')
    def test_response_oversize_is_rejected_and_charged(self):
        result,_,_=self.invoke(backend=lambda *a,**k:Response(b'x'*4_000_001))
        self.assertEqual(result[0],503);self.assertEqual(self.rows()[0][1],'unknown')
    def test_usage_over_bound_is_charged_at_least_observed(self):
        data={'choices':[{}],'usage':{'prompt_tokens':20_000,'completion_tokens':10,'total_tokens':20_010}}
        result,_,_=self.invoke(backend=lambda *a,**k:Response(json.dumps(data).encode()))
        self.assertEqual(result[0],503);self.assertEqual(self.rows()[0][2],20_010)
    def test_input_types_multimodal_multiple_completions_and_limits(self):
        bad=[[],{}, {'messages':[]},{**PAYLOAD,'max_tokens':True},{**PAYLOAD,'n':2},
             {'messages':[{'role':'user','content':[{'type':'image_url','image_url':'private'}]}]},
             {'messages':[{'role':'user','content':'x'*256000}]}]
        for value in bad:
            with self.subTest(value=str(value)[:80]),self.assertRaises(ValueError):prepare_payload(value,CFG)
    def test_invalid_http_length_and_chunked_request_rejected(self):
        for headers in ({'Content-Length':'oops'},{'Content-Length':'9999999'},{'Transfer-Encoding':'chunked'}):
            result,_,calls=self.invoke(headers=headers,backend=self.success)
            self.assertEqual((result[0],calls),(400,0))
    def test_total_response_deadline_does_not_extend_for_trickle(self):
        class Slow:
            def read(self,n): time.sleep(.02);return b'x'
        with self.assertRaises(TimeoutError): _read_limited(Slow(),100,time.monotonic()+.01)
    def test_template_override_and_hidden_multiplicity_removed(self):
        raw,cap,upper=prepare_payload({**PAYLOAD,'model':'wrong','stream':True,'temperature':2,
                                     'chat_template_kwargs':{'enable_thinking':True},'ignore_eos':True},CFG)
        value=json.loads(raw);self.assertEqual(value['model'],CFG['model']);self.assertFalse(value['stream'])
        self.assertEqual(value['chat_template_kwargs'],{'enable_thinking':False})
        self.assertNotIn('ignore_eos',value);self.assertEqual(upper,20+cap)
    def test_finite_request_limit_survives_settlement_restart_and_midnight(self):
        path=self.root/'finite.jsonl';ledger=Ledger(path,10000,max_requests=1)
        ident=ledger.reserve(100);ledger.settle(ident,{'status':'completed'},10)
        restarted=Ledger(path,10000,max_requests=1)
        with patch.object(restarted,'_today',return_value='2026-10-09'):
            self.assertIsNone(restarted.reserve(100));self.assertEqual(restarted.requests_remaining(),0)
    def test_two_instances_cannot_oversubscribe_request_limit(self):
        path=self.root/'finite.jsonl';ledgers=[Ledger(path,10000,max_requests=1) for _ in range(2)]
        barrier=threading.Barrier(2);results=[]
        def run(ledger):barrier.wait();results.append(ledger.reserve(100))
        threads=[threading.Thread(target=run,args=(ledger,)) for ledger in ledgers]
        for thread in threads:thread.start()
        for thread in threads:thread.join(5);self.assertFalse(thread.is_alive())
        self.assertEqual(sum(x is not None for x in results),1)
    def test_exact_counter_unavailable_prevents_dispatch(self):
        with patch('engmem.llmgate.NativeCounter.count',side_effect=ValueError('unavailable')):
            result,_,calls=self.invoke(backend=self.success)
        self.assertEqual((result[0],calls),(400,0));self.assertEqual(self.rows(),[])
    def test_exact_prompt_count_mismatch_is_ambiguous_and_fully_charged(self):
        data={'choices':[{}],'usage':{'prompt_tokens':21,'completion_tokens':2,'total_tokens':23}}
        result,_,_=self.invoke(backend=lambda *a,**k:Response(json.dumps(data).encode()))
        self.assertEqual(result[0],503);self.assertEqual(self.rows()[0][1:3],('unknown',52))
    def test_exact_prompt_limit_is_enforced(self):
        with patch('engmem.llmgate.NativeCounter.count',return_value=12001):
            with self.assertRaises(ValueError):prepare_payload(PAYLOAD,CFG)

class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.monitor=SharedModelMonitor(CFG)
        self.metrics={'live':{'state':'idle','queued':0}}
        self.gateway={'state':'ready','active_model':CFG['gateway_model'],'pid':os.getpid(),'active_requests':0,'queued_requests':0}
        self.models={'data':[{'id':CFG['model']}]}
    def get(self,url,timeout=3):
        if url.endswith('/metrics'):return self.metrics
        if url.endswith('/v1/models'):return self.models
        return self.gateway
    def prime(self):
        self.monitor.sample();self.monitor.last_foreign_busy=time.time()-100
    def test_admission_fresh_identity_and_busy_check(self):
        with patch('engmem.llmgate._get',side_effect=self.get):
            self.prime();self.gateway['active_requests']=1
            self.assertFalse(self.monitor.admit(1));self.assertFalse(self.monitor.ours_inflight)
    def test_foreign_collision_resets_quiet_while_ours_inflight(self):
        with patch('engmem.llmgate._get',side_effect=self.get):
            self.prime();self.assertTrue(self.monitor.admit(1))
            self.gateway['active_requests']=1;self.monitor.sample();first=self.monitor.last_foreign_busy
            time.sleep(.002);self.monitor.sample()
            self.assertGreater(self.monitor.last_foreign_busy,first);self.assertEqual(self.monitor.collisions,1)
            self.monitor.finish();self.gateway['active_requests']=0
            self.assertFalse(self.monitor.admit(1))
    def test_backend_model_mismatch_fails_closed(self):
        with patch('engmem.llmgate._get',side_effect=self.get):
            self.prime();self.models={'data':[{'id':'different'}]}
            self.assertFalse(self.monitor.admit(1))
    def test_pid_starttime_change_resets_quiet(self):
        with patch('engmem.llmgate._get',side_effect=self.get):
            self.prime();self.monitor.identity=(os.getpid(),'old-start-ticks')
            self.assertFalse(self.monitor.admit(1));self.assertEqual(self.monitor.identity_changes,1)
    def test_monitor_error_is_unknown_and_cannot_admit(self):
        with patch('engmem.llmgate._get',side_effect=TimeoutError()):
            self.monitor.last_foreign_busy=time.time()-100
            self.assertFalse(self.monitor.admit(0));self.assertFalse(self.monitor.last_sample['ready'])

if __name__=='__main__':unittest.main()
