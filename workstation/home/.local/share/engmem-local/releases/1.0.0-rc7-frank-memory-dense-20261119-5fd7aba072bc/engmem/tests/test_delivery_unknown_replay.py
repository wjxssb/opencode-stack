"""Real SQLite outbox/job history with a no-network backend; no models."""
import copy
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from engmem import config
from engmem.deliver import Deliverer
from engmem.job_budget import JobLedger, JobLimits, JobStopped, payload_hash
from engmem.scope import resolve
from engmem.store import Store


class DeliveryUnknownReplayTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name);self.store=Store(self.root/'store.db');self.addCleanup(self.store.close)
        cfg=config.load(self.root/'absent-config.json')
        cfg['hindsight'].update(service_instance_id='retry-component-fixture',privacy_epoch=2)
        cfg['hindsight']['deliver_lanes']=['episodes']
        scope=resolve('candidate',str(self.root),git=False).as_dict()
        self.body={'text':'fixture retained material','metadata':{'scope':scope,'episode_id':'fixture','revision':'fixture'},'member_ids':[]}
        with self.store.tx() as db:self.store.enqueue(db,'episodes','retain','fixture-document',self.body)
        self.backend=Mock();self.backend.request.return_value=(202,{})
        self.worker=Deliverer(cfg,self.store,self.backend);self.worker.gate_quiet=lambda:True
        self.worker.owner=SimpleNamespace(remote=False)
        self.worker.jobs=JobLedger(self.root/'jobs.db',allowed_root=self.root)

    def claim(self,attempt=1):
        with self.store.tx() as db:db.execute('UPDATE deliveries SET attempts=?',(attempt-1,))
        return self.store.claim('component',limit=1)[0]

    def prior_job(self,d,attempt,state):
        prior={**d,'attempts':attempt};bank,_,body=self.worker._item(prior)
        job_id=self.worker._job_id(bank,d['delivery_id'],attempt);jobs=self.worker.jobs
        jobs.create(job_id,bank,'retain',JobLimits(1,2,100,100,time.time()+60),payload_hash(body))
        if state=='FAILED':jobs.fail(job_id,'known_failure_before_any_model_call')
        else:
            r=jobs.reserve_round(job_id,'first',payload_hash(body));fence=jobs.start_round(job_id,r['round_id'],'fixture')
            call=jobs.reserve_call(job_id,r['round_id'],payload_hash(body),10,10,fence=fence)
            if state=='UNKNOWN':
                jobs.authorize_dispatch(job_id,call['reservation_id'],payload_hash(body))
                with self.assertRaises(JobStopped):jobs.unknown(job_id,call['reservation_id'],'fixture_transport_unknown')
        return job_id

    def state(self,d):
        return dict(self.store.q('SELECT * FROM deliveries WHERE delivery_id=?',(d['delivery_id'],))[0])

    def test_new_attempt_cannot_replay_previous_unknown_job_or_refund_charge(self):
        d=self.claim(attempt=2);old=self.prior_job(d,1,'UNKNOWN')
        before=copy.deepcopy(self.worker.jobs.get(old));bank,_,_=self.worker._item(d)
        self.assertEqual(self.worker.deliver_one(d),'quarantined')
        self.backend.request.assert_not_called();self.assertEqual(self.worker.jobs.get(old),before)
        self.assertEqual(self.state(d)['last_error'],'delivery_prior_job_outcome_unknown')
        with self.assertRaisesRegex(ValueError,'unknown_job'):self.worker.jobs.get(self.worker._job_id(bank,d['delivery_id'],2))

    def test_pending_attempt_one_still_finds_unknown_historical_second_attempt(self):
        d=self.claim(attempt=1);old=self.prior_job(d,2,'UNKNOWN');before=copy.deepcopy(self.worker.jobs.get(old))
        self.assertEqual(self.worker.deliver_one(d),'quarantined')
        self.backend.request.assert_not_called();self.assertEqual(self.worker.jobs.get(old),before)

    def test_reserved_call_is_not_proof_of_safe_retry(self):
        d=self.claim(attempt=2);old=self.prior_job(d,1,'RESERVED');before=copy.deepcopy(self.worker.jobs.get(old))
        self.assertEqual(self.worker.deliver_one(d),'quarantined');self.backend.request.assert_not_called()
        self.assertEqual(self.worker.jobs.get(old),before)

    def test_operation_failed_with_current_unknown_call_quarantines_instead_of_retry(self):
        d=self.claim();bank,_,body=self.worker._item(d);job=self.worker._job_id(bank,d['delivery_id'],1)
        def submit(*args,**kwargs):
            jobs=self.worker.jobs;r=jobs.reserve_round(job,'first',payload_hash(body));fence=jobs.start_round(job,r['round_id'],'fixture')
            call=jobs.reserve_call(job,r['round_id'],payload_hash(body),10,10,fence=fence)
            jobs.authorize_dispatch(job,call['reservation_id'],payload_hash(body))
            with self.assertRaises(JobStopped):jobs.unknown(job,call['reservation_id'],'fixture_transport_unknown')
            return 202,{}
        self.backend.request.side_effect=submit;self.worker.readback=lambda *args:{'status':'failed'}
        self.assertEqual(self.worker.deliver_one(d),'quarantined');self.assertEqual(self.backend.request.call_count,1)
        self.assertEqual(self.worker.jobs.get(job)['call_records'][0]['status'],'UNKNOWN')
        self.assertEqual(self.state(d)['last_error'],'delivery_prior_job_outcome_unknown')

    def test_known_failure_without_any_call_keeps_existing_bounded_retry(self):
        d=self.claim(attempt=2);old=self.prior_job(d,1,'FAILED');before=copy.deepcopy(self.worker.jobs.get(old))
        bank,_,_=self.worker._item(d);current=self.worker._job_id(bank,d['delivery_id'],2)
        def submit(*args,**kwargs):self.worker.jobs.fail(current,'fixture_known_no_call_failure');return 202,{}
        self.backend.request.side_effect=submit;self.worker.readback=lambda *args:{'status':'failed'}
        self.assertEqual(self.worker.deliver_one(d),'retry');self.assertEqual(self.backend.request.call_count,1)
        self.assertEqual(self.worker.jobs.get(old),before);self.assertEqual(self.worker.jobs.get(current)['call_records'],[])

    def test_failed_operation_readback_cannot_requeue_unknown_quarantine(self):
        d=self.claim();old=self.prior_job(d,1,'UNKNOWN')
        self.store.fail(d['delivery_id'],d['lease_token'],'fixture_unknown',ambiguous=True)
        before=self.state(d);job=copy.deepcopy(self.worker.jobs.get(old))
        self.worker.readback=lambda *args:{'status':'failed'}
        self.worker.reconcile_quarantined()
        self.assertEqual(self.state(d),before);self.assertEqual(self.worker.jobs.get(old),job)
        self.assertEqual(self.store.q('SELECT count(*) FROM reconciliations')[0][0],0)
        self.backend.request.assert_not_called()

    def test_failed_zero_call_operation_can_reconcile_under_existing_retry_cap(self):
        d=self.claim();old=self.prior_job(d,1,'FAILED')
        self.store.fail(d['delivery_id'],d['lease_token'],'fixture_uncertain_transport',ambiguous=True)
        before=copy.deepcopy(self.worker.jobs.get(old));self.worker.readback=lambda *args:{'status':'failed'}
        self.worker.reconcile_quarantined()
        self.assertEqual(self.state(d)['state'],'retry');self.assertEqual(self.worker.jobs.get(old),before)
        self.assertEqual(self.store.q('SELECT count(*) FROM reconciliations')[0][0],1)
        self.backend.request.assert_not_called()


if __name__=='__main__':unittest.main()
