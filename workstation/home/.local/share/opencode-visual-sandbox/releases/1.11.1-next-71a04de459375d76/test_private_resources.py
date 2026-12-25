import importlib.util,unittest
from pathlib import Path
from unittest.mock import patch, Mock
import os, tempfile
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
s=importlib.util.spec_from_file_location('private_sandbox',Path(__file__).with_name('server.py'));m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
class PrivateResources(unittest.TestCase):
 def test_clipboard_completion_does_not_end_live_gui_sandbox(self):
  box=m.Sandbox.__new__(m.Sandbox);box.gui=True;box.env={};critical=m.subprocess.Popen(['sleep','30']);self.addCleanup(critical.wait);self.addCleanup(critical.kill);box.procs=[critical];box.aux_procs=[]
  clipboard=Mock();clipboard.poll.return_value=0
  with patch.object(m,'get',return_value=box),patch.object(m.subprocess,'Popen',return_value=clipboard),patch.object(m,'run'),patch.object(m,'observation',return_value=[]),patch.object(m.time,'sleep'):
   m.t_type({'text':'中文','method':'paste'})
  self.assertEqual(box.procs,[critical]);self.assertIn(clipboard,box.aux_procs);self.assertTrue(box.alive())
  critical.kill();critical.wait();self.assertFalse(box.alive())
 def test_shared_bus_user_profile_and_snap_rejected_before_resources_exist(self):
  for args,snap,dbus in [({'bus':'user'},False,'/bin/dbus-run-session'),({'profile':'user'},False,'/bin/dbus-run-session'),({},True,'/bin/dbus-run-session'),({},False,None)]:
   for gui in [True,False]:
    with patch.object(m,'PRIVATE_ONLY',True),patch.object(m,'is_snap',return_value=snap),patch.object(m.shutil,'which',return_value=dbus),patch.object(m.tempfile,'mkdtemp')as create:
     with self.assertRaisesRegex(m.ToolError,'isolated profile'):m.Sandbox({'gui':gui,'command':['/bin/true'],**args})
     create.assert_not_called()
 def test_audio_is_explicitly_private_after_session_sanitization(self):
  env={'PULSE_SERVER':'unix:/user/speaker','PIPEWIRE_REMOTE':'user-audio','PIPEWIRE_RUNTIME_DIR':'/user/runtime','XDG_RUNTIME_DIR':'/run/user/1000','LD_PRELOAD':'bad.so','GTK_MODULES':'atk-bridge','SSH_AUTH_SOCK':'/user/agent','AUTH_TOKEN':'secret','OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME':'/run/user/1000/opencode-browser-audio'}
  state=m.tempfile.mkdtemp();self.addCleanup(m.shutil.rmtree,state,True)
  with patch.object(m,'PRIVATE_ONLY',True),patch.object(m,'SERVER_ENV',env),patch.object(m,'STATE_DIR',state):actual=m.base_env()
  self.assertNotIn('AUTH_TOKEN',actual);self.assertEqual(actual['PULSE_SERVER'],'unix:/run/user/1000/opencode-browser-audio/pulse/native');self.assertEqual(actual['PIPEWIRE_REMOTE'],'pipewire-0');self.assertIn(actual['ALSA_CONFIG_PATH'],('/run/user/1000/opencode-browser-audio/alsa-null.conf',m.os.path.join(state,'alsa-private.conf')));
  if actual['ALSA_CONFIG_PATH'].startswith(state):self.assertIn('type pulse device auto_null fallback "null"',__import__('pathlib').Path(actual['ALSA_CONFIG_PATH']).read_text())
  self.assertEqual((actual['PULSE_SINK'],actual['PIPEWIRE_NODE'],actual['SDL_AUDIODRIVER']),('auto_null','auto_null','pulseaudio,dummy'));self.assertEqual(actual['SPEECHD_CMD'],'/usr/bin/false')
  for key in ['LD_PRELOAD','GTK_MODULES','SSH_AUTH_SOCK']:self.assertNotIn(key,actual)
  self.assertEqual(actual['XDG_RUNTIME_DIR'],'/run/user/1000/opencode-browser-audio');self.assertTrue(actual['DBUS_SESSION_BUS_ADDRESS'].endswith('/disabled-session-bus'))
 def test_real_desktop_disabled_without_opt_in(self):
  with patch.object(m,'PRIVATE_ONLY',True),patch.object(m,'SERVER_ENV',{}):
   with self.assertRaisesRegex(m.ToolError,'Real desktop observation'):m.desktop_windows({})
 def test_missing_audio_configuration_refused(self):
  with patch.object(m,'PRIVATE_ONLY',True),patch.object(m,'SERVER_ENV',{}):
   with self.assertRaises(m.ToolError):m.base_env()
if __name__=='__main__':unittest.main()
