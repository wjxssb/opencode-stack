import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from control import Controller

class StructureTests(unittest.TestCase):
    def test_router_docs_and_links(self):
        root=Path(__file__).parent
        self.assertLess(len((root/'AGENTS.md').read_text()),1200)
        for name in ('README.md','AGENTS.md','AUTHORITY.md','OPERATIONS.md','POLICY.md','ARCHITECTURE.md'):
            text=(root/name).read_text()
            for link in re.findall(r'\]\(([^)]+)\)',text):
                if '://' not in link:self.assertTrue((root/link.split('#')[0]).exists(),(name,link))
        self.assertNotIn('AGENTS', (root/'policy.js').read_text().split('export const FILE_CONTRACT')[1].split('export const HANDOFF_CONTRACT')[0])
    def test_controller_invocation_keeps_actual_identity_without_a_shell_launcher(self):
        # 2026-10-30: the bwrap launcher replaced /dev with a fresh devtmpfs and set no_new_privs, so agent shells
        # lost USB/GPU/FUSE devices and sudo. The native shell now runs unwrapped; the controller binding stays.
        root=Path(__file__).parent
        self.assertFalse((root/'managed-shell.py').exists())
        server=(root/'server.js').read_text()
        self.assertNotIn('invocation.shell=',server)
        self.assertNotIn('bwrap',server)
        with tempfile.TemporaryDirectory(prefix='oc-controller-') as temp:
            home=Path(temp);c=Controller(home/'opencode');package=Path(c.package_new('fixture')['directory'])
            src=package/'tmp/input';src.write_text('published through scalar CLI')
            cli=Path(__file__).with_name('files.py').resolve()
            command='WORK='+__import__('shlex').quote(str(package))+'\n'+str(cli)+' --home '+str(home)+' register "$WORK/evidence/ok.txt" --from "$WORK/tmp/input"'
            js='import {correlateController,parseShell} from "./policy.js";const s=parseShell("/home/frank/.local/share/opencode-plugins/inline-reviewer/model-authority-51ada28ee4c1/src/vendor/mvdan-sh.cjs");process.stdout.write(correlateController('+__import__('json').dumps(command)+',s,'+__import__('json').dumps(str(home))+','+__import__('json').dumps(str(cli))+',{agent:"build",sessionID:"ses_actual",id:"call_actual"}));'
            trusted=subprocess.check_output(['node','--input-type=module','-e',js],cwd=root,text=True)
            bound={**os.environ,'OPENCODE_FILES_BOUND_HOME':str(home)}
            r=subprocess.run(['/bin/bash','-c',trusted],env=bound,capture_output=True,text=True)
            self.assertEqual(r.returncode,0,r.stderr)
            row=__import__('json').loads(r.stdout)['artifacts'][0]
            self.assertEqual(row['session_id'],'ses_actual');self.assertEqual(row['producer'],'build')
            # The binding refuses an alternate controller HOME before any mutation.
            r=subprocess.run([sys.executable,str(cli),'--home',str(home/'other'),'status'],env=bound,capture_output=True,text=True)
            self.assertNotEqual(r.returncode,0);self.assertFalse((home/'other').exists())
if __name__=='__main__':unittest.main()
