import unittest,tempfile,json,importlib.util,subprocess
from pathlib import Path
from unittest.mock import patch,Mock
spec=importlib.util.spec_from_file_location('recovery',Path(__file__).with_name('recovery.py'));r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
h=r.h
class RecoveryTests(unittest.TestCase):
    def rows(self,action='None'):return [dict(uuid=u,used='15',free='16000',recovery=action) for u in sorted(h.UUIDS)]
    def test_cold_start_pid_is_not_a_hung_admitted_backend(self):
        active={'boot_id':'boot','service':'qwen27b.service','pid':123,'backend':'http://127.0.0.1:18082'}
        with patch.object(h,'read',return_value=active),patch.object(h,'boot',return_value='boot'),patch.object(r,'unit',return_value={'ActiveState':'active','MainPID':'456'}),patch.object(r.urllib.request,'urlopen') as http:
            self.assertIsNone(r.admitted_backend_health());http.assert_not_called()
    def test_hung_admitted_backend_does_not_depend_on_gateway_drain_state(self):
        active={'boot_id':'boot','service':'qwen27b.service','pid':123,'backend':'http://127.0.0.1:18082'}
        with patch.object(h,'read',return_value=active),patch.object(h,'boot',return_value='boot'),patch.object(r,'unit',return_value={'ActiveState':'active','MainPID':'123'}),patch.object(r.urllib.request,'urlopen',side_effect=TimeoutError):
            self.assertIs(r.admitted_backend_health(),False)
    def test_recovery_actions(self):
        for action,state in [('None','HEALTHY'),('Reset','GPU_RESET_REQUIRED'),('Drain P2P','GPU_RESET_REQUIRED'),('Drain and Reset','GPU_RESET_REQUIRED'),('Reboot','REBOOT_REQUIRED')]:
            self.assertEqual(h.classify(self.rows(action),''),state)
        self.assertEqual(h.classify([],''),'GPU_UNAVAILABLE_RETRY')
        self.assertEqual(h.classify(self.rows(),'NVRM: Xid (PCI:0000:01:00): 154, Node Reboot Required'),'REBOOT_REQUIRED')
        self.assertEqual(h.classify(self.rows(),'NVRM: Xid (PCI:0000:01:00): 79, GPU has fallen off the bus'),'RESTART_APP_PROBES_REQUIRED')
    def test_single_transient_tick_never_cycles_but_sustained_does(self):
        self.assertEqual(r.sustained('HEALTHY',None,1000),(None,None))
        self.assertEqual(r.sustained('REBOOT_REQUIRED',None,1000),('REBOOT_REQUIRED',None))
        reason,since=r.sustained('GPU_UNAVAILABLE_RETRY',None,1000)
        self.assertIsNone(reason);self.assertEqual(since,1000)
        reason,since=r.sustained('GPU_UNAVAILABLE_RETRY',since,1029)
        self.assertIsNone(reason);self.assertEqual(since,1000)
        reason,since=r.sustained('GPU_UNAVAILABLE_RETRY',since,1030)
        self.assertEqual(reason,'GPU_UNAVAILABLE_RETRY')
        self.assertEqual(r.sustained('HEALTHY',since,2000),(None,None))
    def test_quarantine_cycles_only_after_sustained_window(self):
        self.assertEqual(r.sustained('OWNED_NVIDIA_QUARANTINE',None,1000),(None,1000))
        reason,since=r.sustained('OWNED_NVIDIA_QUARANTINE',1000,1029)
        self.assertIsNone(reason)
        self.assertEqual(r.sustained('OWNED_NVIDIA_QUARANTINE',since,1030)[0],'OWNED_NVIDIA_QUARANTINE')
        self.assertEqual(r.sustained('OWNED_NVIDIA_ORPHAN',since,9999),('OWNED_NVIDIA_ORPHAN',None))
        self.assertEqual(r.sustained(None,since,9999),(None,None))
    def test_transient_query_failure_recovers_without_latch(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(h,'STATE',Path(tmp)),patch.object(h,'boot',return_value='boot'):
            h.save(Path(tmp)/'hardware-cursor.json',{'boot_id':'boot','cursor':'cursor'})
            fail=True
            def command(args):
                if args[0]=='journalctl':return '-- cursor: same'
                if fail:raise subprocess.TimeoutExpired(args,20)
                return '\n'.join(f"{x['uuid']}, 15, 16000, None" for x in self.rows())
            with patch.object(h,'command',side_effect=command):
                self.assertEqual(h.observe()['state'],'GPU_UNAVAILABLE_RETRY');self.assertFalse((Path(tmp)/'hardware-blocked.json').exists())
                fail=False;self.assertEqual(h.check()['state'],'HEALTHY')
    def test_explicit_reboot_latches_same_boot(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(h,'STATE',Path(tmp)),patch.object(h,'boot',return_value='boot'):
            h.save(Path(tmp)/'hardware-cursor.json',{'boot_id':'boot','cursor':'cursor'})
            h.save(Path(tmp)/'hardware-blocked.json',{'boot_id':'boot','state':'REBOOT_REQUIRED'})
            with patch.object(h,'command',side_effect=lambda a:'-- cursor: same' if a[0]=='journalctl' else '\n'.join(f"{x['uuid']}, 15, 16000, None" for x in self.rows())):
                with self.assertRaisesRegex(RuntimeError,'REBOOT_REQUIRED'):h.check()
    def test_no_reset_healthy_or_inaccessible(self):
        with patch.object(r.subprocess,'run') as run:
            for state in ['HEALTHY','GPU_UNAVAILABLE_RETRY','REBOOT_REQUIRED','RESTART_APP_PROBES_REQUIRED']:r.reset_if_required({'state':state},Path('/unused'))
            run.assert_not_called()
    def test_reset_refuses_foreign_gpu_owner(self):
        with patch.object(r,'cmd',return_value='12345'),patch.object(r.subprocess,'run') as run:
            with self.assertRaisesRegex(RuntimeError,'Foreign GPU'):r.reset_if_required({'state':'GPU_RESET_REQUIRED'},Path('/unused'))
            run.assert_not_called()
    def test_failed_reset_cannot_become_pass(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'cmd',return_value=''),patch.object(r.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'','Not Supported')) as run:
            with self.assertRaisesRegex(RuntimeError,'not available'):r.reset_if_required({'state':'GPU_RESET_REQUIRED'},Path(tmp))
            self.assertEqual(json.loads((Path(tmp)/'gpu-reset.json').read_text())['returncode'],1)
            self.assertIn('--gpu-reset',run.call_args.args[0])
    def test_successful_reset_uses_exact_gpu_pair(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'cmd',return_value=''),patch.object(r.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'Reset successful','')) as run:
            r.reset_if_required({'state':'GPU_RESET_REQUIRED'},Path(tmp))
            self.assertEqual(set(run.call_args.args[0][-1].split(',')),h.UUIDS)
    def test_pid_identity_mismatch_never_signals(self):
        with patch.object(r,'ticks',return_value='new'),patch.object(r.signal,'pidfd_send_signal') as kill:
            r.signal_exact(123,'old',9);kill.assert_not_called()
    def test_unproved_old_incident_not_admitted(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'STATE',Path(tmp)):
            self.assertFalse(r.validate_receipt({'instance_id':'abc'},Path('/unused')))
    def test_failed_probe_never_publishes_recovery(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'observation_idle',return_value={'journal':''}),patch.object(r,'pci_identity',return_value=[]),patch.object(r,'cmd',return_value='-- cursor: cursor'),patch.object(r.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'{"status":"FAIL"}','')),patch.object(r,'status') as status:
            with self.assertRaisesRegex(RuntimeError,'probe failed'):r.proof(Path(tmp))
            status.assert_not_called()
    def test_cycle_dispatches_stop_before_capture_then_stops_owned(self):
        events=[]
        def stop_owned(run):
            events.append(('stop_owned',));raise RuntimeError('sentinel-stop')
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'ROOT',Path(tmp)),patch.object(r,'STATE',Path(tmp)/'state'), \
                patch.object(r.h,'observe',return_value={}),patch.object(r.h,'save'),patch.object(r,'status'), \
                patch.object(r,'cmd',side_effect=lambda a: events.append(('cmd',tuple(a)))), \
                patch.object(r.forensics,'capture',side_effect=lambda run,reason: events.append(('capture',reason))), \
                patch.object(r,'stop_owned',side_effect=stop_owned):
            with self.assertRaisesRegex(RuntimeError,'sentinel-stop'):r.cycle('BACKEND_UNRESPONSIVE_120S')
        self.assertEqual(events,[('cmd',('systemctl','--user','stop','--no-block','qwen27b.service')),
                                 ('capture','BACKEND_UNRESPONSIVE_120S'),('stop_owned',)])
if __name__=='__main__':unittest.main(verbosity=2)
