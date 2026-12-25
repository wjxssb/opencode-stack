import importlib.util
from pathlib import Path
import tempfile, unittest
from unittest.mock import patch, Mock

import os
os.environ["OPENCODE_SCREEN_JOURNAL"] = tempfile.mkdtemp()      # never the real screen journal
spec=importlib.util.spec_from_file_location('application_sandbox',Path(__file__).with_name('server.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class Applications(unittest.TestCase):
    def test_user_desktop_entry_precedes_system_and_preserves_flags(self):
        with tempfile.TemporaryDirectory()as root:
            path=Path(root)/'applications';path.mkdir()
            (path/'owned.desktop').write_text('[Desktop Entry]\nType=Application\nExec=/bin/true --native-flag %U\nStartupWMClass=owned\n')
            with patch.dict(m.SERVER_ENV,{'XDG_DATA_HOME':root},clear=True):
                app=m.installed_application('owned.desktop')
            self.assertEqual(app['command'],['/bin/true','--native-flag'])
            self.assertEqual(app['entry'],str(path/'owned.desktop'))
    def test_a_program_opened_without_a_title_is_called_by_its_own_name(self):
        """2026-12-24: 73 of 89 openings in real use had no title, and each tab in the side panel was called "visual sandbox"."""
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'applications'; path.mkdir()
            entry = '[Desktop Entry]\nType=Application\nName=%s\nName[zh_CN]=%s\nExec=%s\n[Desktop Action new]\nName=New\nExec=calc --new\n'
            (path / 'org.calc.desktop').write_text(entry % ('Calculator', '计算器', 'calc %U'))
            (path / 'office.desktop').write_text(entry % ('Office', '办公', 'office %U'))
            (path / 'office-writer.desktop').write_text(entry % ('Office Writer', '办公 文字', 'env A=1 office --writer %U'))
            (path / 'odd.desktop').write_text('[Desktop Entry]\nExec=calc "unclosed\nName=Odd\n')
            with patch.dict(m.SERVER_ENV, {'XDG_DATA_HOME': root, 'XDG_DATA_DIRS': root}, clear=True):
                for command, name in ((['/usr/bin/calc'], '计算器'), (['env', 'LANG=C', 'calc', '1+1'], '计算器'),
                                      (['office', '/tmp/a.docx'], '办公'), (['office', '--writer', '/tmp/a.docx'], '办公 文字'),
                                      (['/opt/games/2048'], '2048'), (['python3', '-B', '/tmp/quiz.py', '--fast'], 'quiz.py'),
                                      (['bash', '-lc', 'cd /tmp && ./run'], 'bash'), (['htop'], 'htop')):
                    self.assertEqual(m.called(command), name, command)
    def test_original_profile_rejects_live_app_without_resources_or_kills(self):
        with patch.object(m,'installed_application',return_value={'identities':['qqmusic']}),patch.object(m.os,'listdir',return_value=['731']),patch.object(m.os,'readlink',return_value='/opt/qqmusic/qqmusic'),patch.object(m.tempfile,'mkdtemp')as create:
            with self.assertRaisesRegex(m.ToolError,'already has a live process'):
                m.Sandbox(dict(gui=True,application_id='qqmusic.desktop',profile='user'))
        create.assert_not_called()
    def test_shared_bus_remains_unavailable(self):
        with patch.object(m,'PRIVATE_ONLY',True),patch.object(m.tempfile,'mkdtemp')as create:
            with self.assertRaises(m.ToolError):m.Sandbox(dict(gui=True,application_id='qqmusic.desktop',profile='user',bus='user'))
        create.assert_not_called()
    def test_managed_app_uses_owned_service_and_exact_environment(self):
        with tempfile.TemporaryDirectory()as root:
            box=m.Sandbox.__new__(m.Sandbox);box.root=root;box.id='sbx_731';box.units=[]
            with patch.object(m,'SCOPED',True),patch.object(m.subprocess,'Popen')as spawn:
                box.spawn('app',['/bin/true'],{'HOME':'owned-home'},service=True)
            argv=spawn.call_args.args[0]
            self.assertIn('--service-type=exec',argv);self.assertNotIn('--scope',argv)
            self.assertEqual(box.units,['visual-sandbox-sbx_731-app.service'])
            self.assertNotIn('--no-sandbox',argv)

if __name__=='__main__':unittest.main()
