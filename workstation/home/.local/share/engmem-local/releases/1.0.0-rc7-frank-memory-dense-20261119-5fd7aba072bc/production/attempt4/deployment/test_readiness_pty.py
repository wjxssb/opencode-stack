"""Native 0bf location/ordinary-PTY readiness contracts; no services/models."""
import copy
import unittest
import urllib.parse

import readiness


class NativeSnapshot:
    def __init__(self,locations=None,ptys=None):
        self.locations=locations if locations is not None else [{'directory':'/home/frank'},{'directory':'/repo/worktree'}]
        self.ptys=ptys or{};self.shells={};self.calls=[];self.list_reads=0;self.active_reads=0
        self.after_locations=None;self.active_before={};self.active_after={}
        self.identity={'pid':101,'start_ticks':987,'exe_sha256':'a'*64,'db_fds':['/native/opencode.db']}
        self.response_scope=None;self.response_data=None;self.info_pid=101;self.info_sha='a'*64
    def get(self,registration,path):
        self.calls.append(path)
        if path=='/api/debug/location':
            self.list_reads+=1
            return copy.deepcopy(self.after_locations if self.list_reads>1 and self.after_locations is not None else self.locations)
        if path=='/api/session/active':
            self.active_reads+=1
            return {'data':self.active_after if self.active_reads>1 else self.active_before}
        if path=='/api/info':return {'pid':self.info_pid,'build':{'sha256':self.info_sha}}
        if path.startswith('/api/pty?'):
            query=urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            assert set(query)=={'location[directory]'}
            directory=query['location[directory]'][0]
            return {'location':self.response_scope or{'directory':directory},'data':self.response_data if self.response_data is not None else copy.deepcopy(self.ptys.get(directory,[]))}
        if path.startswith('/api/shell?'):
            query=urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            assert set(query)=={'location[directory]'}
            directory=query['location[directory]'][0]
            return {'location':{'directory':directory},'data':copy.deepcopy(self.shells.get(directory,[]))}
        raise AssertionError('unexpected_native_route:'+path)
    def observe(self,pid):
        assert pid==self.info_pid
        return copy.deepcopy(self.identity)
    def snapshot(self):
        expected={'pid':101,'start_ticks':987,'exe_sha256':'a'*64,'db_fds':['/native/opencode.db']}
        return readiness.ordinary_pty_snapshot({'pid':101},expected,getter=self.get,observer=self.observe)


class ReadinessPty(unittest.TestCase):
    def test_all_loaded_locations_queried_including_non_session_worktree(self):
        f=NativeSnapshot(ptys={'/repo/worktree':[{'id':'pty_external','status':'running','pid':202,'command':'private command never enters receipt'}]})
        r=f.snapshot()
        self.assertTrue(r['complete_loaded_directory_inventory'])
        self.assertEqual(r['running_ptys'],[{'directory':'/repo/worktree','id':'pty_external','status':'running','pid':202}])
        self.assertEqual(len([p for p in f.calls if p.startswith('/api/pty?')]),2)
        self.assertNotIn('private command',str(r))
    def test_empty_default_directory_does_not_hide_other_running_pty(self):
        f=NativeSnapshot(ptys={'/repo/worktree':[{'id':'pty_second','status':'running'}]})
        self.assertTrue(f.snapshot()['running_ptys'])
    def test_exited_ptys_are_retained_but_not_running(self):
        r=NativeSnapshot(ptys={'/home/frank':[{'id':'pty_finished','status':'exited'}]}).snapshot()
        self.assertEqual(r['running_ptys'],[])
        self.assertEqual(r['locations'][0]['ptys'],[{'id':'pty_finished','status':'exited'}])
    def test_empty_loaded_inventory_is_complete_without_booting_a_location(self):
        f=NativeSnapshot(locations=[]);r=f.snapshot()
        self.assertEqual(r['locations'],[])
        self.assertFalse(any(p.startswith('/api/pty?') for p in f.calls))
    def test_duplicate_public_directory_hidden_workspace_denied_before_lookup(self):
        f=NativeSnapshot(locations=[{'directory':'/repo'},{'directory':'/repo'}])
        with self.assertRaisesRegex(ValueError,'ambiguous_loaded_workspace'):f.snapshot()
        self.assertFalse(any(p.startswith('/api/pty?') for p in f.calls))
    def test_unqueryable_workspace_field_not_silently_forwarded_or_stripped(self):
        f=NativeSnapshot(locations=[{'directory':'/repo','workspaceID':'hidden_workspace'}])
        with self.assertRaisesRegex(ValueError,'directory_only_PublicRef'):f.snapshot()
    def test_hidden_workspace_default_graph_creation_detected_by_inventory_change(self):
        f=NativeSnapshot(locations=[{'directory':'/repo'}]);f.after_locations=[{'directory':'/repo'},{'directory':'/repo'}]
        with self.assertRaisesRegex(ValueError,'ambiguous_loaded_workspace'):f.snapshot()
    def test_new_location_race_denies_incomplete_snapshot(self):
        f=NativeSnapshot();f.after_locations=[*f.locations,{'directory':'/new'}]
        with self.assertRaisesRegex(ValueError,'inventory_changed'):f.snapshot()
    def test_removed_location_race_denies_incomplete_snapshot(self):
        f=NativeSnapshot();f.after_locations=f.locations[:1]
        with self.assertRaisesRegex(ValueError,'inventory_changed'):f.snapshot()
    def test_scoped_response_must_match_exact_requested_directory(self):
        f=NativeSnapshot();f.response_scope={'directory':'/wrong'}
        with self.assertRaisesRegex(ValueError,'scoped_native_ordinary_PTY'):f.snapshot()
    def test_unknown_hidden_scope_in_pty_response_is_denied(self):
        f=NativeSnapshot();f.response_scope={'directory':'/home/frank','workspaceID':'hidden'}
        with self.assertRaisesRegex(ValueError,'scoped_native_ordinary_PTY'):f.snapshot()
    def test_non_array_or_unbounded_inventory_is_denied(self):
        for locations in ({'data':[]},[{'directory':f'/repo/{n}'} for n in range(129)]):
            with self.subTest(locations_type=type(locations).__name__):
                with self.assertRaisesRegex(ValueError,'bounded_complete'):NativeSnapshot(locations=locations).snapshot()
    def test_non_absolute_location_is_denied(self):
        with self.assertRaisesRegex(ValueError,'directory_only_PublicRef'):NativeSnapshot(locations=[{'directory':'relative'}]).snapshot()
    def test_unknown_pty_state_cannot_be_treated_as_empty(self):
        with self.assertRaisesRegex(ValueError,'PTY_status'):NativeSnapshot(ptys={'/home/frank':[{'id':'pty_unknown','status':'unknown'}]}).snapshot()
    def test_missing_pty_ids_denied(self):
        with self.assertRaisesRegex(ValueError,'PTY_status'):NativeSnapshot(ptys={'/home/frank':[{'status':'running'}]}).snapshot()
    def test_native_owner_change_denied(self):
        for name,value in (('start_ticks',988),('exe_sha256','b'*64),('pid',102)):
            f=NativeSnapshot();f.identity[name]=value
            with self.subTest(field=name):
                with self.assertRaisesRegex(ValueError,'native_owner_changed'):f.snapshot()
    def test_native_info_process_hash_mismatch_denied(self):
        f=NativeSnapshot();f.info_sha='b'*64
        with self.assertRaisesRegex(ValueError,'native_owner_changed'):f.snapshot()
    def test_global_foreground_execution_checked_before_and_after(self):
        f=NativeSnapshot();f.active_after={'ses_other_directory':{'type':'running'}}
        r=f.snapshot();self.assertEqual(r['active_sessions_after'],['ses_other_directory'])
        self.assertEqual(f.calls.count('/api/session/active'),2)
    def test_non_global_active_record_shape_denied(self):
        f=NativeSnapshot();f.active_before=[]
        with self.assertRaisesRegex(ValueError,'global_native_active_session_Record'):f.snapshot()
    def test_persistent_lookup_never_called_or_claimed(self):
        f=NativeSnapshot();r=f.snapshot()
        self.assertTrue(r['persistent_pty_status'].startswith('NOT_QUERIED'))
        self.assertFalse(any('persistent-pty' in path or '/terminal' in path for path in f.calls))
    def test_non_session_background_shell_blocks_even_with_global_session_idle(self):
        f=NativeSnapshot();f.shells={'/repo/worktree':[{'id':'sh_background','status':'running','pid':303,'command':'private native command'}]}
        r=f.snapshot()
        self.assertFalse(r['active_sessions_before'] or r['active_sessions_after'])
        self.assertEqual(r['running_shells'],[{'directory':'/repo/worktree','id':'sh_background','status':'running','pid':303}])
        self.assertNotIn('private native command',str(r))
    def test_unknown_background_shell_status_is_not_treated_as_idle(self):
        f=NativeSnapshot();f.shells={'/repo/worktree':[{'id':'sh_unknown','status':'unknown'}]}
        with self.assertRaisesRegex(ValueError,'running_Shell_status'):f.snapshot()


if __name__=='__main__':unittest.main()
