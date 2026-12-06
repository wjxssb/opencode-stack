"""A discarded code provider cannot keep the shared reader locked beyond its budget."""
import threading
import time
import unittest
from unittest.mock import Mock,patch
from engmem import bridge
from engmem.code.remote import RemoteCodeProvider
from engmem.tests import test_remote_owner
from engmem.scope import Scope


class SharedReaderDeadline(unittest.TestCase):
    def setUp(self):
        test_remote_owner.RemoteOwnerEpochTests.setUp(self)
        self.incremental_export=True;self.probe_endpoint=True
        self.source.session();self.source.append(row=self.source.row('public scoped source'))
        self.reader=bridge.reuse_verified_snapshots(bridge.bound_owner_reads(self.remote))
        self.scope=self.reader.scope_for('candidate',str(self.source.root),'ses_epoch')
        self.cfg={'account_id':'candidate','code':{'enabled':True}}
        self.code_response={'schema':'opencode-owner-code/v1','owner':self.owner,'session_id':'ses_epoch',
                            'directory':str(self.source.root),'scope':self.scope.as_dict(),'helper_digest':'d'*64,'rows':[]}
        self.provider=RemoteCodeProvider(self.cfg,self.reader)
        self.addCleanup(lambda:setattr(bridge._recall_deadline,'at',None))

    def test_provider_wait_for_background_replay_ends_with_its_budget_and_next_call_recovers(self):
        held,release=threading.Event(),threading.Event()
        def hold():
            with self.reader._remote_lock:held.set();release.wait(1)
        worker=threading.Thread(target=hold);worker.start();self.assertTrue(held.wait(1))
        try:
            started=time.monotonic()
            result=self.provider.context(str(self.source.root),'moduleCall',scope=self.scope,session_id='ses_epoch',budget_s=.04)
            self.assertLess(time.monotonic()-started,.25)
            self.assertEqual(result[0][0]['reason'],'code_query_deadline')
            self.assertIsNone(getattr(bridge._recall_deadline,'at',None))
        finally:release.set();worker.join()
        self.assertEqual(self.provider.context(str(self.source.root),'moduleCall',scope=self.scope,session_id='ses_epoch',budget_s=.5),[])

    def test_existing_shorter_deadline_is_preserved_and_restored(self):
        prior=time.monotonic()+.3;bridge._recall_deadline.at=prior
        with patch.object(self.reader,'_request',wraps=self.reader._request) as request:
            self.assertEqual(self.provider.context(str(self.source.root),'moduleCall',scope=self.scope,session_id='ses_epoch',budget_s=1.2),[])
        call=next(x for x in request.call_args_list if x.args[0]=='/api/experimental/owner/code')
        self.assertLessEqual(call.kwargs['timeout'],.3)
        self.assertLessEqual(call.args[1]['budget_ms'],300)
        self.assertEqual(bridge._recall_deadline.at,prior)


class ProviderBudgetAccounting(unittest.TestCase):
    def test_scope_time_is_charged_before_the_request_and_deadline_clears(self):
        clock=[100.0];scope=Scope('a','p','w',None,None,'wt')
        owner=Mock(remote=True,epoch={'epoch_id':'fixture'},owner_id='owner_fixture',expected={'epoch':{'id':'epoch_fixture'}})
        def observe(*args):clock[0]+=.04;return scope
        owner.scope_for.side_effect=observe
        owner._request.return_value=({'schema':'opencode-owner-code/v1','owner':{},'session_id':'ses_fixture',
                                     'directory':'/w','scope':scope.as_dict(),'helper_digest':'d'*64,'rows':[]},1)
        provider=RemoteCodeProvider({'account_id':'a','code':{'enabled':True}},owner)
        self.addCleanup(lambda:setattr(bridge._recall_deadline,'at',None))
        with patch('engmem.code.remote.time.monotonic',side_effect=lambda:clock[0]):
            self.assertEqual(provider.context('/w','moduleCall',scope=scope,session_id='ses_fixture',budget_s=.1),[])
        self.assertAlmostEqual(owner._request.call_args.kwargs['timeout'],.06)
        self.assertLessEqual(owner._request.call_args.args[1]['budget_ms'],60)
        self.assertIsNone(getattr(bridge._recall_deadline,'at',None))

    def test_expired_scope_work_never_dispatches_a_native_code_request(self):
        scope=Scope('a','p','w',None,None,'wt');clock=[100.0]
        owner=Mock(remote=True,epoch={'epoch_id':'fixture'},owner_id='owner_fixture',expected={'epoch':{'id':'epoch_fixture'}})
        def observe(*args):clock[0]+=.2;return scope
        owner.scope_for.side_effect=observe
        provider=RemoteCodeProvider({'account_id':'a','code':{'enabled':True}},owner)
        self.addCleanup(lambda:setattr(bridge._recall_deadline,'at',None))
        with patch('engmem.code.remote.time.monotonic',side_effect=lambda:clock[0]):
            result=provider.context('/w','moduleCall',scope=scope,session_id='ses_fixture',budget_s=.1)
        self.assertEqual(result[0][0]['reason'],'code_query_deadline');owner._request.assert_not_called()


class QueuedProviderDeadline(unittest.TestCase):
    def test_expired_queued_work_never_starts_and_restores_thread_context(self):
        from engmem.retrieval import _timed
        fn=Mock();times={};bridge._recall_deadline.at=None
        with patch('engmem.retrieval.time.monotonic',return_value=10):
            with self.assertRaises(TimeoutError): _timed(times,'code',fn,_owner_deadline=9)
        fn.assert_not_called();self.assertIsNone(bridge._recall_deadline.at);self.assertIn('code',times)

    def test_provider_sees_the_absolute_parent_deadline_not_a_fresh_budget(self):
        from engmem.retrieval import _timed
        bridge._recall_deadline.at=None
        def call():return bridge._recall_deadline.at
        with patch('engmem.retrieval.time.monotonic',return_value=10):
            self.assertEqual(_timed({},'procedures',call,_owner_deadline=10.2),10.2)
        self.assertIsNone(bridge._recall_deadline.at)
