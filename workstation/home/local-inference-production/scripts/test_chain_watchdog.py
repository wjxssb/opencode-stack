"""Tests for the dense chain visibility watchdog and the pre-start gate."""
import os,subprocess,tempfile,unittest,importlib.util
from pathlib import Path
from unittest.mock import patch

HERE=Path(__file__).with_name('chain_watchdog.py')
spec=importlib.util.spec_from_file_location('chain_watchdog',HERE);w=importlib.util.module_from_spec(spec);spec.loader.exec_module(w)

def snap(**kw):
    base=dict(unit_state='inactive',unit_sub='',main_pid='0',relay_ok=False,hw_state='HEALTHY',
              recovery={'state':'IDLE','reason':'','attempt':0,'next_retry_epoch':None},
              foreign=[],gateway_active=True)
    base.update(kw);return base

class DecideTests(unittest.TestCase):
    def test_serving(self):
        self.assertEqual(w.decide(snap(unit_state='active',relay_ok=True))[0],'SERVING')
    def test_starting_while_model_loads(self):
        self.assertEqual(w.decide(snap(unit_state='active',relay_ok=False))[0],'STARTING')
    def test_gate_retry_loop_is_blocked_not_starting(self):
        key,_u,msg=w.decide(snap(unit_state='activating',unit_sub='auto-restart',relay_ok=False,
                                 recovery={'state':'RETRY_WAIT','reason':'GPU idle/recovery not clear','attempt':17,'next_retry_epoch':None}))
        self.assertEqual(key,'BLOCKED');self.assertIn('auto-restart',msg)
    def test_blocked_names_foreign_gpu_holder(self):
        key,urgency,msg=w.decide(snap(hw_state='RESTART_APP_PROBES_REQUIRED',
            recovery={'state':'RETRY_WAIT','reason':'GPU idle/recovery not clear','attempt':17,'next_retry_epoch':None},
            foreign=[{'pid':35927,'mib':'487','name':'Brotato.x86_64'}]))
        self.assertEqual(key,'BLOCKED');self.assertEqual(urgency,'critical')
        self.assertIn('RESTART_APP_PROBES_REQUIRED',msg);self.assertIn('Brotato.x86_64',msg)
        self.assertIn('487MiB',msg);self.assertIn('结束该进程',msg)
    def test_unknown_hardware_is_blocked_not_ungated(self):
        key,_u,msg=w.decide(snap(hw_state='UNKNOWN'))
        self.assertEqual(key,'BLOCKED');self.assertIn('观测不可用',msg)
    def test_owned_vllm_leftover_gets_no_kill_advice(self):
        _k,_u,msg=w.decide(snap(hw_state='RESTART_APP_PROBES_REQUIRED',
            recovery={'state':'RETRY_WAIT','reason':'r','attempt':1,'next_retry_epoch':None},
            foreign=[{'pid':99,'mib':'15064','name':'VLLM::Worker_TP'}]))
        self.assertIn('owned后端残留',msg);self.assertIn('勿手动 kill',msg)
        self.assertNotIn('结束该进程',msg)
    def test_blocked_by_pending_recovery_with_clean_hardware(self):
        key,_u,msg=w.decide(snap(recovery={'state':'RECOVERING','reason':'X','attempt':1,'next_retry_epoch':None}))
        self.assertEqual(key,'BLOCKED');self.assertIn('RECOVERING',msg)
    def test_retry_wait_mentions_seconds_to_next_retry(self):
        rec={'state':'RETRY_WAIT','reason':'r','attempt':2,'next_retry_epoch':1240.0}
        with patch.object(w.time,'time',return_value=1000.0):
            _k,_u,msg=w.decide(snap(recovery=rec))
        self.assertIn('240s',msg)
    def test_ungated_down_with_gateway_alive(self):
        self.assertEqual(w.decide(snap(gateway_active=True))[0],'UNGATED_DOWN')
    def test_gateway_down(self):
        key,_u,msg=w.decide(snap(gateway_active=False))
        self.assertEqual(key,'GATEWAY_DOWN');self.assertIn(w.GATEWAY,msg)

class GateTests(unittest.TestCase):
    @staticmethod
    def hw_script(tmp,body,rc):
        p=Path(tmp)/'hw.sh';p.write_text(f'#!/bin/sh\nprintf \'%s\' \'{body}\'\nexit {rc}\n')
        os.chmod(p,0o755);return str(p)
    def run_gate(self,env_extra,root):
        env=dict(os.environ,RECOVERY_GATE_ROOT=str(root),**env_extra)
        return subprocess.run(['/usr/bin/python3','-B','-I',str(HERE.with_name('recovery_gate.py'))],
                              env=env,text=True,capture_output=True,timeout=60)
    def test_pass_when_hardware_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            hw=self.hw_script(tmp,'{"state":"HEALTHY"}',0)
            r=self.run_gate({'RECOVERY_GATE_HW_CMD':f'{hw}'},Path(tmp))
            self.assertEqual(r.returncode,0);self.assertIn('PASS',r.stdout)
            self.assertIn('HEALTHY',r.stdout)
    def test_blocked_propagates_reason_and_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            hw=self.hw_script(tmp,'{"error":"RETRY_WAIT"}',3)
            r=self.run_gate({'RECOVERY_GATE_HW_CMD':hw},Path(tmp))
            self.assertEqual(r.returncode,3)
            self.assertIn('RECOVERY_GATE_BLOCKED',r.stderr);self.assertIn('RETRY_WAIT',r.stderr)
    def test_override_file_bypasses_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/'gateway/state').mkdir(parents=True)
            (Path(tmp)/'gateway/state/recovery-gate-override').write_text('')
            r=self.run_gate({'RECOVERY_GATE_HW_CMD':'/bin/false'},Path(tmp))
            self.assertEqual(r.returncode,0);self.assertIn('OVERRIDE',r.stderr)

if __name__=='__main__':unittest.main()
