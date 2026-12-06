"""The Memory chip says which status check failed, not only the exception class (2026-10-18)."""
import unittest
from unittest.mock import patch

from engmem import remote_status
from engmem.tests import test_remote_controls as controls


class StatusReason(controls.BankControlTests):
    def test_not_proven_names_the_failed_check(self):
        healthy={'budget_remaining':100,'sample':{'ready':True}}
        # A new release is being verified, not broken; no proof at all, or a failed probe of this code, is what stops it.
        with patch('engmem.remote_status.source_digest',return_value='0'*64):
            body=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status=healthy)
            self.assertEqual(body['availability'],'AVAILABLE')
            self.assertEqual(body['health']['state'],'error')
            from engmem import config as C
            C.state_path(self.cfg,'status','probe.json').write_text('{"ok":false,"source":"'+'0'*64+'","failed":"recall: not within 120s","updated_at":1}')
            body=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status=healthy)
        self.assertEqual(body['availability'],'NOT_PROVEN')
        self.assertTrue(body['reason'].startswith('remote_status_probe_failed'))
        import os
        os.unlink(C.state_path(self.cfg,'status','probe.json'))
        body=remote_status.publish(self.cfg,self.co.store,self.fixture.remote,now=2000,gate_status={'budget_remaining':0,'sample':{'ready':True}})
        self.assertEqual(body['reason'],'remote_status_gate_unavailable')


for _name in [n for n in vars(controls.BankControlTests) if n.startswith('test_')]:
    setattr(StatusReason, _name, None)


if __name__ == '__main__':
    unittest.main()
