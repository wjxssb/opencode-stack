import types, unittest
import agent_screens as a

class LateStartup(unittest.TestCase):
    def test_a_startup_id_that_appears_after_wm_class_is_observed(self):
        atoms={name:name for name in ('_NET_CLIENT_LIST','_NET_WM_NAME','UTF8_STRING','_NET_FRAME_EXTENTS','_NET_WM_WINDOW_TYPE','_NET_WM_WINDOW_TYPE_DIALOG','_NET_WM_STATE','_NET_WM_STATE_ABOVE','_NET_WM_STATE_FULLSCREEN','_NET_WM_STATE_MAXIMIZED_VERT','_NET_WM_STATE_MAXIMIZED_HORZ','_NET_STARTUP_ID','_OPENCODE_CARD','_OPENCODE_CONTROL_DIR','_OPENCODE_REPLACES')}
        class W:
            startup=None
            def query_tree(self): return types.SimpleNamespace(parent=types.SimpleNamespace(id=8))
            def get_wm_class(self): return ('chrome','Google-chrome')
            def get_full_property(self, atom, _type):
                if atom == '_NET_STARTUP_ID' and self.startup:
                    return types.SimpleNamespace(value=self.startup.encode())
                return None
            def get_geometry(self): return types.SimpleNamespace(width=800,height=600)
            def translate_coords(self,*args): return types.SimpleNamespace(x=0,y=0)
            def get_wm_transient_for(self): return None
            def get_wm_normal_hints(self): return None
        w=W()
        root=types.SimpleNamespace(get_full_property=lambda *args:types.SimpleNamespace(value=[7]))
        d=types.SimpleNamespace(screen=lambda:types.SimpleNamespace(root=root),create_resource_object=lambda *args:w)
        cache={}
        self.assertIsNone(a.read_windows(d,atoms,cache)[7].startup)
        w.startup='panel-1234abcd'
        self.assertEqual(a.read_windows(d,atoms,cache)[7].startup,'panel-1234abcd')
