"""CPU-only fault/recovery tests; no real service or GPU actions."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import recovery as r


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.row = dict(schema_version=1, process_role='engine-core', pid=158,
                        monotonic_ns=2_000_000_000, reason='TP_WORKER_EXIT', hard_stop=False)

    def detect(self, row=None):
        (self.root/'first-failure-engine-core.json').write_text(json.dumps(self.row if row is None else row))
        with patch.object(r.os, 'sysconf', return_value=100):
            return r.fatal_tp_marker(self.root, 100, 3_000_000_000)

    def test_real_exit_does_not_wait_for_rpc_context_or_cuda_error(self):
        evidence = self.detect()
        self.assertEqual(evidence['reason'], 'OWNED_NVIDIA_TP_FAILED')
        self.assertFalse(evidence['failure']['hard_stop'])

    def test_foreign_role_unknown_reason_old_and_future_timestamps_rejected(self):
        for field, value in [('process_role','worker-rank-1'), ('reason','diagnostic_warning'),
                             ('schema_version',2), ('monotonic_ns',999_999_999),
                             ('monotonic_ns',3_000_000_001), ('monotonic_ns',True), ('pid',0)]:
            with self.subTest(field=field, value=value):
                self.assertIsNone(self.detect(dict(self.row, **{field:value})))

    def test_missing_partial_and_oversized_markers_are_not_failures(self):
        path = self.root/'first-failure-engine-core.json'
        with patch.object(r.os, 'sysconf', return_value=100):
            for raw in ('{', '[]', ' '*16385):
                path.write_text(raw)
                self.assertIsNone(r.fatal_tp_marker(self.root,100,3_000_000_000))
            path.unlink()
            self.assertIsNone(r.fatal_tp_marker(self.root,100,3_000_000_000))

    def test_per_worker_marker_survives_secondary_engine_marker(self):
        self.detect(dict(self.row, reason='secondary_warning'))
        row=dict(self.row, process_role='worker-rank-1', reason='ASYNC_OUTPUT_THREAD_FAILED')
        (self.root/'first-failure-worker-rank-1.json').write_text(json.dumps(row))
        with patch.object(r.os, 'sysconf', return_value=100):
            self.assertEqual(r.fatal_tp_marker(self.root,100,3_000_000_000)['failure'],row)


class StopTests(unittest.TestCase):
    def setUp(self):
        self.intent=dict(boot_id='boot',instance_id='a'*32,container_id='b'*64,
                         pid=123,supervisor_start_ticks=100)
        self.owned=(Path('/unused/intent.json'),self.intent,{'State':{'Running':True}})

    def test_owner_change_rejects_stop_before_dispatch(self):
        replacement=(self.owned[0],dict(self.intent,instance_id='c'*32),self.owned[2])
        with patch.object(r,'nv_intent',return_value=replacement),patch.object(r,'cmd') as cmd:
            with self.assertRaisesRegex(RuntimeError,'owner changed'):
                r.stop_owned(Path('/unused'),owned=self.owned,deadline=0)
            cmd.assert_not_called()

    def test_reused_supervisor_pid_never_stops(self):
        with patch.object(r,'nv_intent',return_value=self.owned), \
                patch.object(r,'unit',return_value={'MainPID':'123'}), \
                patch.object(r,'ticks',return_value=101),patch.object(r,'cmd') as cmd:
            with self.assertRaisesRegex(RuntimeError,'identity changed'):
                r.stop_owned(Path('/unused'),owned=self.owned,deadline=0)
            cmd.assert_not_called()

    def test_missing_pid_identity_never_opens_pidfd(self):
        with patch.object(r.os,'pidfd_open') as opened:
            r.signal_exact(123,None,9)
            opened.assert_not_called()

    def test_cpu_waiter_pid_reuse_after_cmdline_read_never_signals(self):
        with patch.object(r,'cmd',return_value='456'),patch.object(r,'ticks',side_effect=[200,201]), \
                patch.object(Path,'read_bytes',return_value=b'python3\0/home/frank/nvidia-dense-runtime/nvidia-owned-stop.py\0'), \
                patch.object(r,'check_stop_owner'),patch.object(r.os,'pidfd_open') as opened:
            r.stop_cpu_waiter(self.owned)
            opened.assert_not_called()

    def test_cpu_waiter_exit_or_service_control_change_never_signals(self):
        with patch.object(r,'cmd',return_value='456'),patch.object(r,'ticks',return_value=200), \
                patch.object(Path,'read_bytes',side_effect=FileNotFoundError),patch.object(r,'signal_exact') as kill:
            r.stop_cpu_waiter(self.owned);kill.assert_not_called()
        with patch.object(r,'cmd',side_effect=['456','457']),patch.object(r,'ticks',return_value=200), \
                patch.object(Path,'read_bytes',return_value=b'python3\0/home/frank/nvidia-dense-runtime/nvidia-owned-stop.py\0'), \
                patch.object(r,'check_stop_owner'),patch.object(r,'signal_exact') as kill:
            r.stop_cpu_waiter(self.owned);kill.assert_not_called()

    def test_stall_that_resumed_does_not_publish_recovery_or_stop(self):
        with patch.object(r,'owned_rpc_stall',return_value=None), \
                patch.object(r,'status') as status,patch.object(r,'cmd') as cmd:
            r.cycle('OWNED_NVIDIA_RPC_STALLED_90S')
            status.assert_not_called();cmd.assert_not_called()

    def test_fast_stop_shares_deadline_with_forensics(self):
        clock=[100.0];seen=[]
        fault=dict(self.intent,reason='OWNED_NVIDIA_TP_FAILED')
        def capture(run,reason,**kwargs):
            seen.append(('capture',kwargs['budget_s']))
            clock[0]+=8
        def stop(run,**kwargs):
            self.assertEqual(kwargs['deadline'],115)
            self.assertEqual(kwargs['owned'],self.owned)
            self.assertEqual(clock[0],108)
            seen.append(('stop',));raise RuntimeError('stop-test')
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'ROOT',Path(tmp)), \
                patch.object(r,'owned_rpc_stall',return_value=fault),patch.object(r,'nv_intent',return_value=self.owned), \
                patch.object(r,'check_stop_owner'),patch.object(r.h,'observe',return_value={}), \
                patch.object(r.h,'save'),patch.object(r.h,'read',return_value={}),patch.object(r,'status'),patch.object(r,'cmd'), \
                patch.object(r.time,'monotonic',side_effect=lambda:clock[0]), \
                patch.object(r.forensics,'capture',side_effect=capture),patch.object(r,'stop_owned',side_effect=stop):
            with self.assertRaisesRegex(RuntimeError,'stop-test'):r.cycle(fault['reason'])
        self.assertEqual(seen,[('capture',8),('stop',)])

    def test_pending_recovery_retains_owner_and_cannot_stop_replacement(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'STATE',Path(tmp)),patch.object(r.h,'boot',return_value='boot'):
            r.status('RECOVERING',recovery_owner=self.intent)
            r.status('RETRY_WAIT',reason='temporary failure')
            self.assertEqual(r.h.read(Path(tmp)/'recovery-status.json')['recovery_owner'],self.intent)
            replacement=(self.owned[0],dict(self.intent,instance_id='c'*32),self.owned[2])
            with patch.object(r,'nv_intent',return_value=replacement),patch.object(r,'cmd') as cmd:
                with self.assertRaises(r.RecoveryOwnerChanged):r.cycle('INCOMPLETE_RECOVERY')
                cmd.assert_not_called()
            r.status('IDLE',reason='STALE_RECOVERY_OWNER_CHANGED')
            self.assertNotIn('recovery_owner',r.h.read(Path(tmp)/'recovery-status.json'))

    def test_reaped_own_supervisor_requires_exact_container_exit(self):
        exited=(self.owned[0],self.intent,{'State':{'Running':False}})
        with patch.object(r,'nv_intent',return_value=exited), \
                patch.object(r,'unit',return_value={'MainPID':'123'}),patch.object(r,'ticks',return_value=None), \
                patch.object(r,'stopped',return_value=True):
            r.check_stop_owner(self.owned)
        with patch.object(r,'nv_intent',return_value=self.owned), \
                patch.object(r,'unit',return_value={'MainPID':'123'}),patch.object(r,'ticks',return_value=None), \
                patch.object(r,'stopped',return_value=False):
            with self.assertRaisesRegex(RuntimeError,'before owned container exit'):r.check_stop_owner(self.owned)

    def test_exact_owned_container_escalates_after_grace_without_120s_wait(self):
        running={'State':{'Running':True}}
        exited={'State':{'Running':False}}
        commands=[]
        def command(args):
            commands.append(args)
            if 'inspect' in args:return json.dumps([running if sum('inspect' in x for x in commands)==1 else exited])
            if 'ControlPID' in args:return '0'
            return ''
        with tempfile.TemporaryDirectory() as tmp,patch.object(r,'check_stop_owner'), \
                patch.object(r,'cmd',side_effect=command),patch.object(r,'ticks',return_value=None), \
                patch.object(r.s,'exact_owned'),patch.object(r,'stopped',side_effect=lambda row:not row['State']['Running']), \
                patch.object(r,'unit',return_value={'ActiveState':'inactive'}),patch.object(r.time,'sleep') as sleep:
            r.stop_owned(Path(tmp),owned=self.owned,deadline=0)
            sleep.assert_not_called()
        kills=[args for args in commands if 'kill' in args]
        self.assertEqual(kills,[r.l.DOCKER+['kill','--signal=SIGKILL',self.intent['container_id']]])


if __name__=='__main__':unittest.main()
