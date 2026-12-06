import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from engmem.job_budget import JobLedger, JobLimits, JobStopped, payload_hash

ROOT = Path(__file__).resolve().parents[1]


class JobBudgetTests(unittest.TestCase):
    def setUp(self):
        state = ROOT / 'production/attempt4/hindsight/test-state'
        state.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=state)
        self.root = Path(self.temp.name)
        self.path = self.root / 'jobs.db'
        self.db = JobLedger(self.path, allowed_root=self.root)
        self.limits = dict(max_rounds=5, max_calls=10, max_prompt_tokens=1000,
                           max_completion_tokens=1000, deadline=time.time()+60)

    def tearDown(self):
        self.temp.cleanup()

    def create(self, name='j', **limits):
        return self.db.create(name, 'bank', 'consolidation', JobLimits(**{**self.limits, **limits}), payload_hash({'input': name}))

    def start(self, key='initial', job='j', **kwargs):
        r=self.db.reserve_round(job,key,payload_hash({'round':key}))
        return r['round_id'], self.db.start_round(job,r['round_id'],'worker',**kwargs)

    def call(self, rid, fence, *, prompt=10, cap=20, actual=7, job='j'):
        h=payload_hash({'model':'m','messages':['fixture']})
        grant=self.db.reserve_call(job,rid,h,prompt,cap,fence=fence)
        self.db.authorize_dispatch(job,grant['reservation_id'],h,prompt_tokens=prompt,completion_cap=cap)
        self.db.settle(job,grant['reservation_id'],prompt,actual)
        return grant

    def test_one_round_completes_at_exact_bounds(self):
        self.create(max_rounds=1,max_calls=1,max_prompt_tokens=10,max_completion_tokens=20)
        rid,fence=self.start();self.call(rid,fence)
        self.db.finish_round('j',rid,fence);self.db.complete('j')
        r=self.db.get('j');self.assertEqual((r['status'],r['rounds'],r['calls'],r['prompt_charged'],r['completion_charged']),('COMPLETED',1,1,10,7))

    def test_multi_round_same_job(self):
        self.create()
        for n in range(3):
            rid,fence=self.start(str(n));self.call(rid,fence);self.db.finish_round('j',rid,fence)
        self.db.complete('j');r=self.db.get('j')
        self.assertEqual((r['rounds'],r['calls'],len(r['round_records'])),(3,3,3))
        self.assertEqual({x['job_id'] for x in r['call_records']},{'j'})

    def test_continuation_round_limit_is_terminal_durable(self):
        self.create(max_rounds=1);rid,fence=self.start();self.call(rid,fence)
        with self.assertRaises(JobStopped) as e:self.start('follow-on')
        self.assertEqual(e.exception.reason,'max_rounds')
        again=JobLedger(self.path,allowed_root=self.root)
        self.assertEqual(again.get('j')['status'],'BUDGET_EXHAUSTED')
        with self.assertRaises(JobStopped):again.complete('j')
        self.assertEqual(again.get('j')['rounds'],1)

    def test_call_limit_does_not_dispatch_second(self):
        self.create(max_calls=1);rid,fence=self.start();self.call(rid,fence)
        with self.assertRaises(JobStopped) as e:self.call(rid,fence)
        self.assertEqual(e.exception.reason,'max_calls');self.assertEqual(self.db.get('j')['calls'],1)

    def test_prompt_token_limit_precedes_dispatch(self):
        self.create(max_prompt_tokens=9);rid,fence=self.start()
        with self.assertRaises(JobStopped) as e:self.call(rid,fence)
        self.assertEqual(e.exception.reason,'prompt_tokens');self.assertEqual(self.db.get('j')['calls'],0)

    def test_completion_limit_reserves_cap_not_expected_output(self):
        self.create(max_completion_tokens=19);rid,fence=self.start()
        with self.assertRaises(JobStopped) as e:self.call(rid,fence,actual=1)
        self.assertEqual(e.exception.reason,'completion_tokens');self.assertEqual(self.db.get('j')['calls'],0)

    def test_deadline_expiry_prevents_new_work(self):
        self.create(deadline=time.time()+.03);time.sleep(.04)
        with self.assertRaises(JobStopped) as e:self.start()
        self.assertEqual(e.exception.reason,'deadline');self.assertEqual(self.db.get('j')['rounds'],0)

    def test_deadline_expiry_after_reservation_denies_dispatch(self):
        self.create(deadline=time.time()+.08);rid,fence=self.start()
        grant=self.db.reserve_call('j',rid,'a'*64,10,20,fence=fence);time.sleep(.09)
        with self.assertRaises(JobStopped):self.db.authorize_dispatch('j',grant['reservation_id'],'a'*64)
        self.assertEqual(self.db.get('j')['completion_charged'],20)

    def test_cancel_blocks_queued_and_future_calls(self):
        self.create();rid,fence=self.start();self.db.cancel('j')
        with self.assertRaises(JobStopped):self.call(rid,fence)
        with self.assertRaises(JobStopped):self.start('next')
        self.assertEqual(self.db.get('j')['status'],'CANCELLED')

    def test_cancel_inflight_keeps_terminal_after_real_usage(self):
        self.create();rid,fence=self.start();h='a'*64
        grant=self.db.reserve_call('j',rid,h,10,20,fence=fence)
        self.db.authorize_dispatch('j',grant['reservation_id'],h);self.db.cancel('j')
        self.db.settle('j',grant['reservation_id'],10,5)
        self.assertEqual(self.db.get('j')['status'],'CANCELLED')

    def test_duplicate_grant_cannot_send_twice(self):
        self.create();rid,fence=self.start();g=self.call(rid,fence)
        with self.assertRaises(ValueError):self.db.authorize_dispatch('j',g['reservation_id'],g['request_hash'])
        self.db.settle('j',g['reservation_id'],10,7)
        with self.assertRaises(ValueError):self.db.settle('j',g['reservation_id'],10,8)
        self.assertEqual(self.db.get('j')['calls'],1)

    def test_body_bank_round_and_fence_binding(self):
        self.create();rid,fence=self.start()
        with self.assertRaises(ValueError):self.db.checkpoint('j',bank_id='other')
        with self.assertRaises(ValueError):self.db.checkpoint('j',request_hash='0'*64)
        with self.assertRaises(ValueError):self.db.reserve_call('j',rid,'a'*64,10,20,fence='other')
        g=self.db.reserve_call('j',rid,'a'*64,10,20,fence=fence)
        with self.assertRaises(ValueError):self.db.authorize_dispatch('j',g['reservation_id'],'b'*64)
        with self.assertRaises(ValueError):self.db.authorize_dispatch('j',g['reservation_id'],'a'*64,prompt_tokens=11)
        self.assertEqual(self.db.get('j')['call_records'][0]['status'],'RESERVED')

    def test_ambiguous_remote_preserves_full_charge_and_blocks_restart(self):
        self.create();rid,fence=self.start();g=self.db.reserve_call('j',rid,'a'*64,10,20,fence=fence)
        self.db.authorize_dispatch('j',g['reservation_id'],'a'*64)
        with self.assertRaises(JobStopped):self.db.unknown('j',g['reservation_id'])
        reopened=JobLedger(self.path,allowed_root=self.root)
        with self.assertRaises(JobStopped):reopened.reserve_round('j','new','b'*64)
        r=reopened.get('j');self.assertEqual((r['status'],r['prompt_charged'],r['completion_charged']),('AMBIGUOUS',10,20))

    def test_usage_mismatch_cannot_refund(self):
        self.create();rid,fence=self.start();g=self.db.reserve_call('j',rid,'a'*64,10,20,fence=fence)
        self.db.authorize_dispatch('j',g['reservation_id'],'a'*64)
        with self.assertRaises(JobStopped):self.db.settle('j',g['reservation_id'],9,1)
        self.assertEqual(self.db.get('j')['completion_charged'],20)

    def test_hosted_prompt_may_be_below_conservative_reservation_but_not_above(self):
        self.create();rid,fence=self.start();g=self.db.reserve_call('j',rid,'a'*64,10,20,fence=fence)
        self.db.authorize_dispatch('j',g['reservation_id'],'a'*64)
        self.db.settle('j',g['reservation_id'],9,1,prompt_exact=False)
        r=self.db.get('j');self.assertEqual((r['prompt_charged'],r['completion_charged']),(10,1))
        self.create('k');rid,fence=self.start(job='k');g=self.db.reserve_call('k',rid,'a'*64,10,20,fence=fence)
        self.db.authorize_dispatch('k',g['reservation_id'],'a'*64)
        with self.assertRaises(JobStopped):self.db.settle('k',g['reservation_id'],11,1,prompt_exact=False)

    def test_immutable_limits_cannot_reset_budget(self):
        self.create();rid,fence=self.start();self.call(rid,fence)
        self.create()
        with self.assertRaises(ValueError):self.create(max_calls=100)
        self.assertEqual(self.db.get('j')['calls'],1)

    def test_concurrent_round_reservations_cannot_oversubscribe(self):
        self.create(max_rounds=1)
        def run(n):
            try:return self.db.reserve_round('j',str(n),'a'*64)['round_id']
            except JobStopped:return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:r=list(pool.map(run,range(8)))
        self.assertEqual(sum(x is not None for x in r),1)
        self.assertEqual(self.db.get('j')['rounds'],1)

    def test_concurrent_duplicate_schedule_is_idempotent(self):
        self.create()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids=list(pool.map(lambda _:self.db.reserve_round('j','same','a'*64)['round_id'],range(8)))
        self.assertEqual(len(set(ids)),1);self.assertEqual(self.db.get('j')['rounds'],1)
        with self.assertRaises(ValueError):self.db.reserve_round('j','same','b'*64)

    def test_scheduled_work_survives_real_subprocess_restart(self):
        self.create();r=self.db.reserve_round('j','first','a'*64)
        code="""import sys;from engmem.job_budget import JobLedger
x=JobLedger(sys.argv[1],allowed_root=sys.argv[2]); f=x.start_round('j',sys.argv[3],'new-process');x.finish_round('j',sys.argv[3],f);x.complete('j')
"""
        subprocess.run([sys.executable,'-B','-c',code,str(self.path),str(self.root),r['round_id']],cwd=ROOT,check=True,capture_output=True)
        self.assertEqual(self.db.get('j')['status'],'COMPLETED')

    def test_actual_worker_kill_retains_unknown_reservation(self):
        self.create();r=self.db.reserve_round('j','first','a'*64)
        code="""import sys,time;from engmem.job_budget import JobLedger
x=JobLedger(sys.argv[1],allowed_root=sys.argv[2]);f=x.start_round('j',sys.argv[3],'killed-worker',lease_seconds=.05)
g=x.reserve_call('j',sys.argv[3],'b'*64,10,20,fence=f);x.authorize_dispatch('j',g['reservation_id'],'b'*64)
print('durable',flush=True);time.sleep(30)
"""
        child=subprocess.Popen([sys.executable,'-B','-c',code,str(self.path),str(self.root),r['round_id']],cwd=ROOT,stdout=subprocess.PIPE,text=True)
        try:self.assertEqual(child.stdout.readline().strip(),'durable')
        finally:child.kill();child.wait(timeout=3);child.stdout.close()
        time.sleep(.06)
        reopened=JobLedger(self.path,allowed_root=self.root)
        with self.assertRaises(JobStopped) as e:reopened.start_round('j',r['round_id'],'restart')
        self.assertEqual(e.exception.status,'AMBIGUOUS')
        self.assertEqual(reopened.get('j')['completion_charged'],20)

    def test_no_day_reset_and_api_object_restart(self):
        self.create();rid,fence=self.start();self.call(rid,fence)
        fresh=JobLedger(self.path,allowed_root=self.root)
        self.assertEqual(fresh.get('j')['calls'],1)
        self.assertEqual(fresh.get('j')['spec']['limits']['deadline'],self.limits['deadline'])

    def test_path_escape_and_symlink_rejected(self):
        with self.assertRaises(ValueError):JobLedger(self.root.parent/'escape.db',allowed_root=self.root)
        symlink=self.root/'link';symlink.symlink_to(self.root,target_is_directory=True)
        with self.assertRaises(ValueError):JobLedger(symlink/'other.db',allowed_root=self.root)

    def test_boolean_and_nonfinite_limits_rejected(self):
        for change in ({'max_calls':True},{'deadline':float('inf')},{'max_rounds':0}):
            with self.assertRaises(ValueError):self.create(**change)

    def test_summary_has_only_aggregate_metrics(self):
        self.create();rid,fence=self.start();self.call(rid,fence);self.db.cancel('j')
        summary=self.db.summary()
        self.assertEqual((summary['calls'],summary['rounds'],summary['charged_prompt_tokens'],summary['charged_completion_tokens'],summary['cancelled_jobs']),(1,1,10,7,1))
        self.assertNotIn('request_hash',json.dumps(summary))
        self.assertEqual(summary['states'],{'CANCELLED':1})

    def test_expired_round_reconciles_without_new_dispatch(self):
        self.create();r=self.db.reserve_round('j','first','a'*64)
        fence=self.db.start_round('j',r['round_id'],'worker',lease_seconds=.02)
        g=self.db.reserve_call('j',r['round_id'],'b'*64,10,20,fence=fence)
        self.db.authorize_dispatch('j',g['reservation_id'],'b'*64)
        time.sleep(.03)
        reopened=JobLedger(self.path,allowed_root=self.root)
        self.assertEqual(reopened.reconcile_expired()[0]['status'],'AMBIGUOUS')
        state=reopened.get('j')
        self.assertEqual((state['calls'],state['completion_charged'],state['call_records'][0]['status']),(1,20,'UNKNOWN'))
        self.assertEqual(reopened.reconcile_expired(),[])

    def test_reconciliation_preserves_queued_and_live_rounds(self):
        self.create();self.db.reserve_round('j','queued','a'*64)
        self.assertEqual(self.db.reconcile_expired(),[])
        self.start();self.assertEqual(self.db.reconcile_expired(),[])

    def test_reconciliation_deadline_and_kind_filter(self):
        self.create(deadline=time.time()+.02);time.sleep(.03)
        self.assertEqual(self.db.reconcile_expired(kinds=('other',)),[])
        changed=self.db.reconcile_expired(kinds=('consolidation',))
        self.assertEqual(changed[0]['status'],'BUDGET_EXHAUSTED')


if __name__=='__main__':unittest.main()
