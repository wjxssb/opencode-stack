"""Receiver code transport never interprets a remote pathname locally."""
import copy
import unittest
from unittest.mock import Mock,patch
from engmem.code.remote import RemoteCodeProvider
from engmem.scope import Scope


class RemoteCodeTests(unittest.TestCase):
    def setUp(self):
        self.scope=Scope('fixture','p','w','r','main','wt','host')
        self.owner=Mock(remote=True,epoch={'epoch_id':'fixture'},owner_id='owner_fixture',
            expected={'epoch':{'id':'epoch_fixture'}})
        self.owner.scope_for.return_value=self.scope
        self.cfg={'account_id':'fixture','opencode':{'remote_owner':{}},'code':{'enabled':True}}
        self.item={'freshness':'current','scope':self.scope.as_dict(),'source_ids':['code:remote:module.py@abc']}
        self.ref={**self.scope.as_dict(),'id':self.item['source_ids'][0],'source_hash':'a'*64}
        self.response={'schema':'opencode-owner-code/v1','owner':{},'session_id':'ses_fixture',
            'directory':'/same/path','scope':self.scope.as_dict(),'helper_digest':'d'*64,
            'rows':[[self.item,[self.ref]]]}
        self.owner._request.return_value=(self.response,100)
        self.provider=RemoteCodeProvider(self.cfg,self.owner)

    def call(self):return self.provider.context('/same/path','code functionCall()',scope=self.scope,session_id='ses_fixture')

    def test_remote_current_source_uses_session_native_transport_and_owner_namespaced_ids(self):
        with patch('engmem.code.provider.roots_for',side_effect=AssertionError('local directory read')) as roots:
            item,refs=self.call()[0]
            self.assertEqual(item['freshness'],'current');self.assertEqual(refs[0]['owner_id'],'owner_fixture')
            self.assertEqual(item['source_ids'],[refs[0]['id']]);self.assertTrue(refs[0]['id'].startswith('code-owner:owner_fixture:'))
            roots.assert_not_called()
        self.assertEqual(self.owner.scope_for.call_count,2)
        args,kwargs=self.owner._request.call_args
        self.assertEqual(args[0],'/api/experimental/owner/code')
        self.assertEqual(args[1]['session_id'],'ses_fixture');self.assertEqual(args[1]['epoch_id'],'epoch_fixture')
        self.assertEqual(self.response['rows'][0][1][0]['id'],'code:remote:module.py@abc')

    def test_changed_scope_owner_or_source_scope_refuses_all_current_code(self):
        self.owner.scope_for.side_effect=[self.scope,Scope('fixture','different','w','r','main','wt','host')]
        self.assertEqual(self.call()[0][0]['status'],'unavailable')
        self.owner.scope_for.side_effect=None
        self.owner._check.side_effect=ValueError('changed owner')
        self.assertEqual(self.call()[0][0]['status'],'unavailable')
        self.owner._check.side_effect=None
        self.response['rows'][0][1][0]['account_id']='other-account'
        self.assertEqual(self.call()[0][0]['status'],'unavailable')

    def test_missing_session_or_unqualified_owner_refuses_before_native_or_local_calls(self):
        self.assertEqual(self.provider.context('/same/path','code functionCall()',scope=self.scope)[0][0]['status'],'unavailable')
        self.owner._request.assert_not_called();self.owner.scope_for.assert_not_called()
        with self.assertRaisesRegex(ValueError,'qualified_owner'):
            RemoteCodeProvider(self.cfg,Mock(remote=True,epoch=None))


if __name__=='__main__':unittest.main()
