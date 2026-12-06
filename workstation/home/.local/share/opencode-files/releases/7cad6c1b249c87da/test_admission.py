"""Denied commands and report-only operations must have no filesystem side effects."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI=Path(__file__).with_name('files.py')

class AdmissionTests(unittest.TestCase):
    def test_readonly_denial_before_first_directory_or_ledger(self):
        for role in ('research','explore','reviewer','debugger','plan'):
            with self.subTest(role=role),tempfile.TemporaryDirectory(prefix='oc-admission-') as tmp:
                result=subprocess.run([sys.executable,'-B',str(CLI),'--home',tmp,'new','denied'],
                    env={**os.environ,'OPENCODE_WORKSPACE_AGENT':role,'OPENCODE_FILES_BOUND_HOME':tmp},capture_output=True,text=True)
                self.assertNotEqual(result.returncode,0)
                self.assertIn('Read-only agent',result.stderr)
                self.assertEqual(list(Path(tmp).iterdir()),[])

    def test_report_only_reconcile_does_not_initialize_workspace(self):
        with tempfile.TemporaryDirectory(prefix='oc-admission-') as tmp:
            result=subprocess.run([sys.executable,'-B',str(CLI),'--home',tmp,'reconcile'],
                env={**os.environ,'OPENCODE_FILES_BOUND_HOME':tmp},capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            json.loads(result.stdout)
            self.assertEqual(list(Path(tmp).iterdir()),[])

    def test_status_help_exists_and_missing_catalog_is_not_a_fake_path(self):
        with tempfile.TemporaryDirectory(prefix='oc-status-docs-') as tmp:
            result=subprocess.run([sys.executable,'-B',str(CLI),'--home',tmp,'status'],
                env={**os.environ,'OPENCODE_FILES_BOUND_HOME':tmp},capture_output=True,text=True,check=True)
            data=json.loads(result.stdout)
            self.assertIsNone(data['catalog'])
            self.assertEqual(data['catalog_status'],'not_generated')
            self.assertTrue(Path(data['cli_help']).is_file())
            self.assertEqual(list(Path(tmp).iterdir()),[])
