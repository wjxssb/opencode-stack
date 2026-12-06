import unittest
from unittest.mock import patch
import recovery as r


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.active = dict(boot_id='boot', service='qwen27b.service', pid=123)
        self.latest = dict(boot_id='boot', instance_id='a'*32, container_id='b'*64, pid=123, supervisor_start_ticks=10)

    def check(self, current_pid=123, ticks=10, fatal=None, owner_intent=None):
        def read(path, default=None):
            return self.active if path.name == 'active-model.json' else self.latest
        with patch.object(r.h, 'read', side_effect=read), patch.object(r.h, 'boot', return_value='boot'), \
                patch.object(r, 'unit', return_value=dict(ActiveState='active', MainPID=str(current_pid))), \
                patch.object(r, 'ticks', return_value=ticks), \
                patch.object(r, 'fatal_tp_marker', return_value=fatal), \
                patch.object(r.progress, 'stalled_workers', return_value={'reason':'OWNED_NVIDIA_RPC_STALLED_90S'}), \
                patch.object(r, 'nv_intent', return_value=(None,owner_intent or self.latest,{'State':{'Running':True}})) as owner:
            result = r.owned_rpc_stall()
            return result, owner.call_count

    def test_exact_live_owner_is_bound(self):
        result, count = self.check()
        self.assertEqual(result['instance_id'], 'a'*32)
        self.assertEqual(count, 1)

    def test_pid_reuse_never_authorizes_recovery(self):
        self.assertEqual(self.check(ticks=11), (None,0))

    def test_new_startup_pid_is_exempt(self):
        self.assertEqual(self.check(current_pid=124), (None,0))

    def test_previous_boot_is_exempt(self):
        self.latest['boot_id'] = 'old'
        self.assertEqual(self.check(), (None,0))

    def test_wrong_instance_path_is_rejected(self):
        self.latest['instance_id'] = '../old'
        self.assertEqual(self.check(), (None,0))

    def test_fatal_marker_obeys_the_same_admitted_pid_boundary(self):
        fatal={'reason':'OWNED_NVIDIA_TP_FAILED'}
        self.assertEqual(self.check(current_pid=124,fatal=fatal),(None,0))
        self.assertEqual(self.check(fatal=fatal)[0]['reason'],'OWNED_NVIDIA_TP_FAILED')

    def test_container_or_supervisor_change_rejected_after_evidence(self):
        for key,value in [('container_id','c'*64),('supervisor_start_ticks',11),('boot_id','other')]:
            result,_=self.check(owner_intent=dict(self.latest,**{key:value}))
            self.assertIsNone(result)


if __name__ == '__main__':
    unittest.main()
