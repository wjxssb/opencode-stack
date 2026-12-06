import copy
import json
from unittest.mock import Mock
import unittest

from engmem import config,epoch
from engmem.capture import Capture
from engmem.skills.registry import SkillProvider,TencentRegistry,GateError
from engmem.store import Store
from engmem.tests import test_owner_scope_revision as scope_fixtures


class DynamicScopeConsumerTests(unittest.TestCase):
    def test_capture_discovery_uses_owner_global_listing_only_under_explicit_dynamic_epoch_mode(self):
        capture=Capture.__new__(Capture);capture.coordinator=object();capture.directories=['/first'];capture.cap={}
        capture.api=Mock();capture.api.sessions.return_value=[{'id':'ses_second','location':{'directory':'/second'}}]
        self.assertEqual(capture.sessions(),[])
        capture.api.sessions.assert_called_once_with(directory='/first')
        capture.api.reset_mock();capture.cap['native_owner_dynamic_scopes']=True
        self.assertEqual(capture.sessions()[0]['id'],'ses_second')
        capture.api.sessions.assert_called_once_with()

    def test_dynamic_sop_mapping_requires_real_verified_scope_chain_and_keeps_authorized_team(self):
        fixture=scope_fixtures.OwnerScopeRevisionTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        f=fixture.f
        receipt=epoch.create(t0_unix_ms=1,mode='QUALIFICATION',owner={'scope_bindings_sha256':'b'*64},
            memory_release={'source':'isolated-scope-test'},privacy_policy='engmem-privacy/2',schema_version=3,
            capture_cursor_start={'kind':'new'},scope_policy={'scope':f.scope},hindsight_namespace='isolated_scope_bank',
            sop_generation='explicit-authorized-team',code_provider_generation='fixed-helper')
        f.epoch={key:receipt[key] for key in ('epoch_id','t0_unix_ms','receipt_sha256')}
        fixture.receipt=receipt;fixture.prefix=f"owner-scope/v1/{f.epoch['epoch_id']}/{__import__('hashlib').sha256(str(f.root).encode()).hexdigest()}/entry/"
        fixture.revision();f.session();f.append(row=f.row('public native scope'))
        cfg=config.load(f.root/'none.json');cfg.update(account_id=f.scope['account_id'],state_dir=str(f.root),trusted_memory_epoch=receipt)
        cfg['opencode']['db']=str(f.path);cfg['sop'].update(enabled=True,native_owner_dynamic_scopes=True)
        other={**f.scope,'project_id':'initial_explicit_project'}
        authorized={'team_id':'existing_team','agent_id':'existing_agent','user_id':'same_user'}
        transport=Mock(side_effect=AssertionError('an empty isolated ledger needs no registry network call'))
        registry=TencentRegistry(instance_id='existing_registry',service_id='existing_service',
            bindings=[{'scope':other,**authorized}],transport=transport)
        store=Store(f.root/'bank.db');self.addCleanup(store.close)
        store.bind_privacy_namespace(receipt['hindsight_namespace'],2);store.bind_trusted_epoch(receipt)
        ledger=Mock();ledger.eligible.return_value=[]
        provider=SkillProvider(cfg,store,ledger=ledger,registry=registry)
        from engmem.admission import revision
        snapshot=provider.owner_reader.snapshot('ses_epoch')
        with store.tx() as db:
            store.set_admission(db,'ses_epoch',f.scope,state='CURRENT',reason='exact isolated native scope fixture',
                revision=revision(snapshot),epoch=2,trust_epoch_id=receipt['epoch_id'])
        self.assertEqual(provider.search(f.scope,'procedure',session_id='ses_epoch',directory=str(f.root)),[])
        self.assertEqual(provider.dynamic_identity,authorized);transport.assert_not_called()
        with self.assertRaisesRegex(GateError,'fresh native owner scope'):
            provider.search({**f.scope,'account_id':'wrong_account'},'procedure',session_id='ses_epoch',directory=str(f.root))
        with self.assertRaisesRegex(GateError,'scope not explicitly allowlisted'):
            provider.search(f.scope,'procedure')
        f.append(row=f.row('/private newly private owner material'))
        with self.assertRaisesRegex(GateError,'fresh native owner scope'):
            provider.search(f.scope,'procedure',session_id='ses_epoch',directory=str(f.root))
        self.assertEqual(list(registry.bindings.values()),[authorized])


if __name__=='__main__':unittest.main()
