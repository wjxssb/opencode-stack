"""Real SQLite leases: unavailable/lagging owner preflight never spends a dispatch attempt."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from engmem.deliver import OwnerAdmissionDeferred
from engmem.tests import test_delivery_crash_requeue as crash


class OwnerDeferral(unittest.TestCase):
    setUp = crash.CrashRequeue.setUp
    episode = crash.CrashRequeue.episode

    def prepare(self):
        self.episode()
        self.worker.gate_quiet = lambda: True
        self.worker.owner = SimpleNamespace(remote=False)
        self.worker.hs.request.return_value = (202, {})
        self.worker.readback = lambda *args: {'status':'completed','document_id':'ep_fixture'}
        body={'text':'finite fixture','member_ids':[], 'metadata':{
            'scope':self.scope,'episode_id':'ep_fixture','revision':'rev1',
            'trust_epoch_id':self.worker.epoch['epoch_id']}}
        with self.store.tx() as db:
            return self.store.enqueue(db,'episodes','retain','ep_fixture',body)

    def row(self, did): return dict(self.store.delivery(did))
    def ready(self):
        with self.store.tx() as db: db.execute('UPDATE deliveries SET available_at=0')

    def test_transient_preflight_waits_beyond_retry_limit_then_delivers_once(self):
        for state in ('LAGGING','UNAVAILABLE'):
            with self.subTest(state=state):
                did=self.prepare()
                with patch('engmem.coordinator.owner_admission',return_value={'allowed':False,'state':state}):
                    for _ in range(self.store.max_attempts+3):
                        self.ready()
                        self.assertEqual(self.worker.run_once(),'deferred')
                        row=self.row(did)
                        self.assertEqual((row['state'],row['attempts']),('pending',0))
                        self.assertIsNone(row['dispatch_started_at'])
                        self.assertGreater(row['available_at'],time.time()+20)
                self.worker.hs.request.assert_not_called()
                with patch('engmem.coordinator.owner_admission',return_value={'allowed':True,'state':'CURRENT'}):
                    self.ready();self.assertEqual(self.worker.run_once(),'acked')
                self.assertEqual(self.row(did)['attempts'],1)
                self.assertEqual(self.worker.hs.request.call_count,1)
                self.worker.hs.reset_mock()
                # Use a new immutable payload/revision for the next owned case.
                with self.store.tx() as db:db.execute('DELETE FROM deliveries WHERE delivery_id=?',(did,))

    def test_scope_and_integrity_denials_keep_bounded_failure(self):
        for state in ('GAP','QUARANTINED'):
            with self.subTest(state=state):
                did=self.prepare()
                with patch('engmem.coordinator.owner_admission',return_value={'allowed':False,'state':state}):
                    for _ in range(self.store.max_attempts):self.ready();self.worker.run_once()
                self.assertEqual((self.row(did)['state'],self.row(did)['attempts']),('deadletter',self.store.max_attempts))
                self.worker.hs.request.assert_not_called()
                with self.store.tx() as db:db.execute('DELETE FROM deliveries WHERE delivery_id=?',(did,))

    def test_episode_mismatch_is_not_refunded_as_owner_wait(self):
        did=self.prepare();self.episode(revision='different')
        with patch('engmem.coordinator.owner_admission') as admission:
            self.assertEqual(self.worker.run_once(),'retry')
            admission.assert_not_called()
        self.assertEqual(self.row(did)['attempts'],1)
        self.worker.hs.request.assert_not_called()

    def test_durable_dispatch_marker_prevents_refund_and_still_quarantines(self):
        did=self.prepare()
        def ambiguous(d):
            self.store.mark_dispatching(d['delivery_id'],d['lease_token'])
            raise OwnerAdmissionDeferred('UNAVAILABLE')
        self.worker.deliver_one=ambiguous
        self.assertEqual(self.worker.run_once(),'quarantined')
        self.assertEqual(self.row(did)['attempts'],1)
        self.worker.hs.request.assert_not_called()

if __name__=='__main__':unittest.main()
