"""Inputs may come from the folders other tools write (never outputs); a refusal is one short line.
Unit tests of capkit.paths / capkit.say / capctl's read roots, then the Kdenlive and GIMP servers over MCP (no GIMP or
Kdenlive process is started: path checks happen before any work). Run in a PID namespace."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "test"))
os.environ.setdefault("OPENCODE_CAP_ROOT", tempfile.mkdtemp(prefix="capctl-paths-"))

from capkit import capctl  # noqa: E402
from capkit.mcp_stdio import ToolError, validate  # noqa: E402
from capkit.paths import Roots  # noqa: E402
from capkit.say import listed, short  # noqa: E402
from mcp_client import McpClient  # noqa: E402

HOME = os.path.expanduser("~")
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000c49444154789c63f8cfc000000301010018dd8db00000000049454e44ae426082")


def one_line(text: str) -> bool:
    """What a terminal row can show: no list or dict dumps, nothing longer than two short lines."""
    lines = text.splitlines()
    return len(lines) <= 2 and all(len(line) <= 120 for line in lines) and "['" not in text and "[\"" not in text and "{'" not in text


class Say(unittest.TestCase):
    def test_short(self):
        self.assertEqual(short(HOME + "/opencode/work/a.png"), "~/opencode/work/a.png")
        self.assertEqual(short("/etc/x.png"), "/etc/x.png")
        long = HOME + "/.local/share/opencode-screen-journal/objects/5e/" + "5e" + "a1b2c3d4" * 7 + "ff.png"
        s = short(long)
        self.assertLessEqual(len(s), 64)
        self.assertTrue(s.startswith("~/.local/share/") and s.endswith("ff.png") and "…" in s, s)

    def test_listed(self):
        self.assertEqual(listed(["a", "b"]), "a, b")
        self.assertEqual(listed(range(15), 3), "0, 1, 2 … and 12 more")
        self.assertEqual(listed([]), "none")

    def test_schema_refusals_have_no_brackets(self):
        with self.assertRaises(ToolError) as e:
            validate({"type": "string", "enum": ["a", "b", "c"]}, "z")
        self.assertEqual(e.exception.message, "$ must be one of: a, b, c")
        self.assertEqual(e.exception.extra["allowed"], ["a", "b", "c"])
        with self.assertRaises(ToolError) as e:
            validate({"type": "object", "properties": {}, "additionalProperties": False}, {"q": 1, "p": 2})
        self.assertEqual(e.exception.message, "$ has unknown parameters, not used: p, q. It takes no parameters")
        # a tool that names its parameters refuses others even without additionalProperties, and says which it meant
        # (2026-12-09: media_evidence {at, time} ran as if nothing had been asked)
        with self.assertRaises(ToolError) as e:
            validate({"type": "object", "properties": {"asset": {"type": "string"}, "times": {"type": "array"}}}, {"asset": "a", "time": [3], "at": 1})
        self.assertEqual(e.exception.message,
                         "$ has unknown parameters, not used: at, time (time: did you mean times?). Its parameters: asset, times")
        self.assertEqual(e.exception.extra["unknown"], ["at", "time"])
        # nested objects keep JSON Schema's own rule, and an open root keeps taking extra keys
        validate({"type": "object", "properties": {"o": {"type": "object", "properties": {"a": {}}}}}, {"o": {"b": 1}})
        validate({"type": "object", "properties": {"a": {}}, "additionalProperties": True}, {"b": 1})


class Paths(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        (self.d / "work").mkdir()
        (self.d / "journal").mkdir()
        (self.d / "private").mkdir()
        for name in ("work/a.png", "journal/shot.png", "private/p.png"):
            (self.d / name).write_bytes(PNG)
        self.roots = Roots([str(self.d / "work")], [str(self.d / "journal")])

    def test_inputs_come_from_work_and_from_other_tools_output(self):
        self.assertEqual(self.roots.readable(str(self.d / "work/a.png")), os.path.realpath(self.d / "work/a.png"))
        self.assertEqual(self.roots.readable(str(self.d / "journal/shot.png")), os.path.realpath(self.d / "journal/shot.png"))
        self.assertTrue(self.roots.owned(str(self.d / "work/a.png")))
        self.assertFalse(self.roots.owned(str(self.d / "journal/shot.png")))

    def test_outputs_stay_in_the_work_folder(self):
        self.roots.writable(str(self.d / "work/out.png"))
        for path in (self.d / "journal/out.png", self.d / "private/out.png"):
            with self.assertRaises(ToolError) as e:
                self.roots.writable(str(path))
            self.assertEqual(e.exception.code, "PATH_OUTSIDE_ROOTS")

    def test_other_folders_are_refused_in_one_short_line(self):
        with self.assertRaises(ToolError) as e:
            self.roots.readable(str(self.d / "private/p.png"))
        x = e.exception
        self.assertEqual(x.code, "PATH_OUTSIDE_ROOTS")
        self.assertIn("is not in a folder this tool reads", x.message)
        self.assertIn("copy it under", x.next_action)
        os.environ["OPENCODE_CAP_WORK_HINT"] = "your work package ($OPENCODE_WORK)"
        try:
            named = Roots(self.roots.write, self.roots.read)
        finally:
            del os.environ["OPENCODE_CAP_WORK_HINT"]
        with self.assertRaises(ToolError) as e:
            named.readable(str(self.d / "private/p.png"))
        self.assertEqual(e.exception.next_action, "copy it into your work package ($OPENCODE_WORK), then use that path")
        with self.assertRaises(ToolError) as e:
            named.writable("/etc/x.png")
        self.assertEqual(e.exception.next_action, "use a path in your work package ($OPENCODE_WORK)")
        self.assertTrue(one_line(f"{x.code}: {x.message}\nNext: {x.next_action}"))
        self.assertEqual(x.extra["roots"], self.roots.write)  # the folders stay in the structured result
        self.assertEqual(x.extra["read_roots"], self.roots.read)

    def test_a_link_out_of_a_readable_folder_is_refused(self):
        os.symlink(self.d / "private/p.png", self.d / "journal/link.png")
        with self.assertRaises(ToolError):
            self.roots.readable(str(self.d / "journal/link.png"))

    def test_missing_and_relative(self):
        with self.assertRaises(ToolError) as e:
            self.roots.readable(str(self.d / "journal/none.png"))
        self.assertEqual(e.exception.code, "FILE_NOT_FOUND")
        with self.assertRaises(ToolError) as e:
            self.roots.readable("a.png")
        self.assertEqual(e.exception.code, "PATH_INVALID")


class Kernel(unittest.TestCase):
    MANIFEST = {"id": "x", "version": "0.1.0", "runtime": {"command": ["python3", "-B", "server.py"]},
                "permissions": {"roots": [], "read_roots": ["~/extra-own"]}}

    def test_read_roots(self):
        os.environ["OPENCODE_CAP_EXTRA_READ_ROOTS"] = json.dumps(["~/extra-option", 7])
        try:
            got = capctl.read_roots_of(self.MANIFEST, first=True)
            self.assertEqual(capctl.read_roots_of(self.MANIFEST), [os.path.realpath(HOME + "/extra-own")])  # everybody's captures are not a generated tool's
        finally:
            del os.environ["OPENCODE_CAP_EXTRA_READ_ROOTS"]
        self.assertIn(os.path.realpath(HOME + "/.local/share/opencode-screen-journal/objects"), got)
        self.assertIn(os.path.realpath(HOME + "/extra-option"), got)
        self.assertIn(os.path.realpath(HOME + "/extra-own"), got)
        self.assertEqual(len(got), len(set(got)))
        self.assertFalse([r for r in got if "quarantine" in r or r.endswith("opencode-video")])  # untrusted files, keys

    @staticmethod
    def granted(m):
        """What the rights gate gives a version the person said yes to (capctl.rights "serve"), for a manifest with no record behind it."""
        pl = capctl.Places(m)  # the gate's one resolution of what it names (review 45b, finding 1), carried by the Grant
        return capctl.Grant(capctl.Grant._made, purpose="serve", roots=list(pl.roots), read_roots=capctl.read_roots_of(m, places=pl), network=False,
                            left_out=[], places=pl, runtime=m["runtime"], program=capctl.start_program(m["id"], m, None, pl))  # its command and program as the gate decides them (review 46b, finding 1)

    def test_servers_get_the_read_roots_and_the_manifest_accepts_them(self):
        argv = capctl.launch_argv(self.MANIFEST, Path(tempfile.mkdtemp()), unit="opencode-capx-test", grant=self.granted(self.MANIFEST))
        env = next(a for a in argv if a.startswith("--setenv=OPENCODE_CAP_READ_ROOTS="))
        self.assertIn(os.path.realpath(HOME + "/extra-own"), json.loads(env.split("=", 2)[2]))
        self.assertNotIn("--bind " + os.path.realpath(HOME + "/extra-own"), " ".join(argv))  # readable, never writable
        self.assertFalse([a for a in argv if "OPENCODE_CAP_WORK_HINT" in a])  # no root in the work folder: no hint
        in_work = {**self.MANIFEST, "permissions": {"roots": ["~/opencode/work"]}}
        argv = capctl.launch_argv(in_work, Path(tempfile.mkdtemp()), unit="opencode-capx-test", grant=self.granted(in_work))
        self.assertIn("--setenv=OPENCODE_CAP_WORK_HINT=your work package ($OPENCODE_WORK)", argv)
        self.assertFalse(os.path.exists(HOME + "/extra-own"))  # and not created


class Servers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Path(tempfile.mkdtemp(dir=os.environ.get("CAP_TEST_TMP") or None))
        for sub in ("work", "journal", "private", "state-k", "state-g"):
            (cls.d / sub).mkdir()
        cls.shot = cls.d / "journal" / ("ab" * 32 + ".png")
        cls.shot.write_bytes(PNG)
        (cls.d / "private/p.png").write_bytes(PNG)
        (cls.d / "journal/old.kdenlive").write_text("<mlt/>")
        env = {"OPENCODE_CAP_ROOTS": json.dumps([str(cls.d / "work")]), "OPENCODE_CAP_READ_ROOTS": json.dumps([str(cls.d / "journal")]),
               "PYTHONPATH": str(ROOT)}
        cls.k = McpClient([sys.executable, "-B", str(ROOT / "capabilities/kdenlive/server.py")], env={**env, "OPENCODE_CAP_STATE": str(cls.d / "state-k")})
        cls.g = McpClient([sys.executable, "-B", str(ROOT / "capabilities/gimp/server.py")], env={**env, "OPENCODE_CAP_STATE": str(cls.d / "state-g"),
                                                                                               "OPENCODE_GIMP_TEST_HEADLESS": "1"})

    @classmethod
    def tearDownClass(cls):
        cls.k.close()
        cls.g.close()

    def text(self, r):
        return "\n".join(c.get("text", "") for c in r.get("content", []) if c.get("type") == "text")

    def test_kdenlive_keeps_its_own_copy_of_another_tools_file(self):
        project = self.d / "work/p/p.kdenlive"
        project.parent.mkdir()
        r = self.k.call("video_project_create", {"doc": "p", "path": str(project)})
        self.assertFalse(r.get("isError"), r)
        r = self.k.call("video_media_import", {"doc": "p", "path": str(self.shot), "name": "shot", "duration": 2})
        self.assertFalse(r.get("isError"), r)
        res = r["structuredContent"]["result"]
        copy = Path(res["copied_to"])
        self.assertEqual(copy.parent, project.parent / "media")
        self.assertEqual(copy.read_bytes(), PNG)
        self.assertEqual(res["copied_from"], str(self.shot))
        self.assertIn("media/", project.read_text())           # the project names its copy,
        self.assertNotIn("journal", project.read_text())       # not the other tool's folder
        self.assertIn("the project keeps its own copy", self.text(r))
        self.assertEqual(sorted(p.name for p in self.shot.parent.iterdir()), sorted([self.shot.name, "old.kdenlive"]))  # nothing written there
        # a file in the work folder stays where it is
        own = self.d / "work/own.png"
        own.write_bytes(PNG)
        r = self.k.call("video_media_import", {"doc": "p", "path": str(own), "name": "own", "duration": 2})
        self.assertNotIn("copied_to", r["structuredContent"]["result"])

    def test_kdenlive_refusals(self):
        for tool, args in (("video_media_import", {"doc": "p0", "path": str(self.d / "private/p.png")}),
                           ("video_project_create", {"doc": "q", "path": str(self.d / "journal/q.kdenlive")}),
                           ("video_project_open", {"doc": "o", "path": str(self.d / "journal/old.kdenlive")}),
                           ("video_project_create", {"doc": "e", "path": "/etc/x.kdenlive"})):
            r = self.k.call(tool, args)
            self.assertTrue(r.get("isError"), (tool, r))
            self.assertTrue(self.text(r).startswith("PATH_OUTSIDE_ROOTS: "), self.text(r))
            self.assertTrue(one_line(self.text(r)), self.text(r))
            self.assertNotIn(str(self.d), self.text(r).splitlines()[0] if len(str(self.d)) > 56 else "")

    def test_gimp_refusals_and_input_check(self):
        for tool, args in (("image_open", {"doc": "a", "path": str(self.d / "private/p.png")}),
                           ("image_export", {"doc": "nope", "path": "/etc/x.png"}),
                           ("image_export", {"doc": "nope", "path": str(self.d / "journal/x.png")})):
            r = self.g.call(tool, args)
            self.assertTrue(r.get("isError"), (tool, r))
            self.assertTrue(self.text(r).startswith("PATH_OUTSIDE_ROOTS: "), self.text(r))
            self.assertTrue(one_line(self.text(r)), self.text(r))
        r = self.g.call("image_batch", {"doc": "nope", "ops": [{"op": "no_such_op"}]})
        self.assertTrue(self.text(r).startswith("INVALID_ARGUMENT: $.ops[0].op must be one of: "), self.text(r))
        self.assertNotIn("[", self.text(r).split("one of:")[1])


class ImageBudget(unittest.TestCase):
    """2026-12-09 vision audit: a host that states the model's image limits gets the images unchanged; it fits them, keeps
    the original and records what it sent. Only a host that says nothing gets capkit's fixed inline budget."""

    def picture(self, w, h):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "PNG")
        return buf.getvalue()

    def test_host_with_vision_limits_gets_the_original(self):
        import base64
        from capkit.mcp_stdio import Result, Server
        png = self.picture(3000, 1600)
        res = Result("frame", images=[("image/png", png)])
        out = Server._render(res, {"ai.opencode/vision": {"maxSide": 2048, "maxPixels": 1048576}})
        self.assertEqual(base64.b64decode(out["content"][1]["data"]), png)
        self.assertEqual(out["content"][0]["text"], "frame")
        legacy = Server._render(res, {})
        self.assertNotEqual(base64.b64decode(legacy["content"][1]["data"]), png)
        self.assertIn("shown at 1024x546", legacy["content"][0]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
