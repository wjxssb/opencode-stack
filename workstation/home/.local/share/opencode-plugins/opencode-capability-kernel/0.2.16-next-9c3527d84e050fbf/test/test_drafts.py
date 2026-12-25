"""Where a draft lives and what a build takes from it. A host that protects the store (ROOT) names another folder for the
drafts; agents write there, and capctl, which runs outside their fence, must not run or copy what they put beside it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CAPCTL = Path(__file__).resolve().parents[1] / "capkit" / "capctl.py"
SPEC = {"description": "d", "tools": [{"name": "say", "description": "says"}],
        "smoke": [{"name": "s", "tool": "say", "arguments": {}, "expect": {}}]}


class Drafts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="capctl-drafts-"))
        self.root, self.drafts = self.tmp / "store", self.tmp / "store-drafts"
        self.assertTrue(self.ctl("scaffold", "--id", "one", "--spec", json.dumps(SPEC))["ok"])
        self.d = self.drafts / "one"

    def ctl(self, *args, **env):
        out = subprocess.run([sys.executable, "-B", str(CAPCTL), *args], capture_output=True, text=True,
                             env={**os.environ, "OPENCODE_CAP_ROOT": str(self.root), "OPENCODE_CAP_DRAFTS": str(self.drafts), **env})
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_the_draft_is_outside_the_store_and_its_history_inside(self):
        self.assertTrue((self.d / "server.py").exists())
        self.assertFalse((self.root / "drafts").exists())
        self.assertTrue((self.root / "history/one/config").exists())
        (self.d / "server.py").write_text((self.d / "server.py").read_text() + "\n# changed\n")
        built = self.ctl("build", "--id", "one")
        self.assertTrue(built["ok"], built)
        self.assertFalse(built["git_dirty"])
        log = subprocess.run(["git", "log", "--format=%s"], cwd=self.d, capture_output=True, text=True).stdout.split("\n")
        self.assertEqual(log[:2], [f"build {built['version']}", "scaffold one"])

    def test_a_new_draft_is_a_program_whatever_its_spec_holds(self):
        """2026-12-22: `additionalProperties: false` came out as JSON's `false`, a NameError before the first line of the tool was written."""
        schema = {"type": "object", "additionalProperties": False, "required": ["text"],
                  "properties": {"text": {"type": "string", "default": None, "description": 'a "quoted" \\path 和中文'}, "deep": {"type": "boolean", "default": True}}}
        for n, about in enumerate(('counts "words"', 'a """ inside', "ends with a backslash \\", "plain", "两行\n说明")):
            made = self.ctl("scaffold", "--id", f"any{n}", "--spec", json.dumps({"description": about, "tools": [{"name": x, "description": about, "input_schema": schema} for x in ("count", "class")]}))
            self.assertTrue(made["ok"], made)
            code = ("import json, sys; sys.path[:0] = [%r, %r]; import server; print(json.dumps([server.__doc__, {t: server.srv.tools[t].input_schema for t in server.srv.tools}]))"
                    % (str(self.drafts / f"any{n}"), str(CAPCTL.parents[1])))
            ran = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True)
            self.assertEqual(ran.returncode, 0, ran.stderr[-600:])
            doc, tools = json.loads(ran.stdout)
            self.assertEqual((doc, sorted(tools), tools["count"]), (about, ["class", "count"], schema))

    def test_git_configuration_written_into_a_draft_is_not_obeyed(self):
        mark = self.tmp / "ran"
        hook = self.tmp / "hook.sh"
        hook.write_text(f"#!/bin/sh\ntouch {mark}\n")
        hook.chmod(0o755)
        (self.d / ".git").unlink()
        subprocess.run(["git", "init", "-q"], cwd=self.d, check=True)
        subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=self.d, check=True)
        (self.d / "new.txt").write_text("x")
        subprocess.run(["git", "status"], cwd=self.d, capture_output=True)
        self.assertTrue(mark.exists(), "the trap itself works")
        mark.unlink()
        self.assertTrue(self.ctl("build", "--id", "one")["ok"])
        self.assertFalse(mark.exists())

    def test_a_link_out_of_the_draft_or_a_repository_in_it_is_refused(self):
        (self.tmp / "secret").write_text("s")
        (self.d / "data").symlink_to(self.tmp / "secret")
        self.assertEqual(self.ctl("build", "--id", "one")["error"]["code"], "SOURCE_FOREIGN")
        (self.d / "data").unlink()
        subprocess.run(["git", "init", "-q", str(self.d / "nested")], check=True)
        self.assertEqual(self.ctl("build", "--id", "one")["error"]["code"], "SOURCE_FOREIGN")

    def test_without_a_drafts_folder_everything_stays_as_it_was(self):
        self.assertTrue(self.ctl("scaffold", "--id", "two", "--spec", json.dumps(SPEC), OPENCODE_CAP_DRAFTS="")["ok"])
        self.assertTrue((self.root / "drafts/two/.git/config").exists())
        self.assertTrue(self.ctl("build", "--id", "two", OPENCODE_CAP_DRAFTS="")["ok"])


if __name__ == "__main__":
    unittest.main()
