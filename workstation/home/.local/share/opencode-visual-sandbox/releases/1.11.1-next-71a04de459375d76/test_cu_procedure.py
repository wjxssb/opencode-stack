"""procedure.v1 built by the sandbox host (cu_procedure): classes from cu-semantic/1, keyed tokens, two evidence families,
no coordinates or label text in what leaves the host."""
import json
import os
import re
import stat
import tempfile
import unittest

import cu_procedure as cp

HEX = re.compile(r"^[a-f0-9]{64}$")
APP = {"fingerprint": "a" * 64, "version": "1.0", "theme": "b" * 64, "layout": "c" * 64}
DONE = {"status": "verified", "constraints": [
    {"kind": "file_output", "status": "met", "predicate": {"kind": "file", "path": "/tmp/x.png", "state": "exists"}},
    {"kind": "roi_pixels", "status": "met", "predicate": {"kind": "roi", "sandbox_id": "sbx_1", "region": {"x": 1}}}]}


def rows(*named):
    out = []
    for i, (tool, role, name, level) in enumerate(named):
        out.append({"step": f"sbx_1234abcd:{i:08x}", "tool": tool, "target": {"role": role, "name": name} if role else {},
                    "dispatched": "yes", "verification_level": level, "surface": "appsandbox"})
    return out


class Vocabulary(unittest.TestCase):
    def test_generic_classes_from_words(self):
        self.assertEqual(cp.classify("Paint Bucket Tool"), "tool.fill")
        self.assertEqual(cp.classify("填充"), "tool.fill")
        self.assertEqual(cp.classify("Eraser"), "tool.erase")
        self.assertEqual(cp.classify("Select All"), "selection.all")
        self.assertEqual(cp.classify("Export As…"), "file.export")
        self.assertEqual(cp.classify("Frobnicate"), "unknown")

    def test_every_class_fits_memorys_check(self):
        for c in list(cp.CLASSES) + ["unknown"]:
            self.assertRegex(c, cp.CLASS_RX)

    def test_goal_classes(self):
        self.assertEqual(cp.intent_classes("fill the circle red and export it as PNG"),
                         ["tool.fill", "shape.ellipse", "file.export"])


class Key(unittest.TestCase):
    def test_key_is_private_and_stable(self):
        root = tempfile.mkdtemp()
        k = cp.host_key(root)
        self.assertEqual(len(k), 32)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root, "procedure.key")).st_mode), 0o600)
        self.assertEqual(cp.host_key(root), k)
        self.assertEqual(cp.match_token(k, "push button", "Fill"), cp.match_token(k, "push button", " fill "))
        self.assertNotEqual(cp.match_token(k, "push button", "Fill"), cp.match_token(os.urandom(32), "push button", "Fill"))


class Build(unittest.TestCase):
    key = b"k" * 32

    def build(self, steps, completion=DONE, trace="00-abc-def-01"):
        return cp.build(self.key, session="ses_1", sandbox="sbx_1234abcd", step="sbx_1234abcd:0000000a", observed_ms=1,
                        app=APP, goal="Fill the circle and export PNG", completion=completion, journal_steps=steps,
                        traceparent=trace)

    def test_a_verified_two_family_task_gives_a_record_memory_accepts(self):
        rec, why = self.build(rows(("click", "push button", "Paint Bucket", "screen_changed"),
                                   ("click", "push button", "Paint Bucket", "sent"),           # changed nothing: dropped
                                   ("click", "menu item", "Export As…", "independently_verified")))
        self.assertIsNone(why)
        self.assertEqual(len(rec["steps"]), 2)
        for s in rec["steps"]:
            self.assertRegex(s["role"], cp.ROLE_RX)
            for k in ("appearance", "semantic", "match"):
                self.assertRegex(s[k], HEX)
            self.assertIn(s["action"], ("press", "drag", "type", "select", "key"))
            self.assertRegex(s["semantic_class"], cp.CLASS_RX)
        self.assertEqual([s["semantic_class"] for s in rec["steps"]], ["tool.fill", "file.export"])
        self.assertEqual(rec["steps"][1]["relation"], "after")
        self.assertEqual({s["kind"] for s in rec["success"]}, {"file_output", "roi_pixels"})
        self.assertEqual(rec["basis"], "verified")
        self.assertEqual(rec["contract"], "cu-verify/1")
        text = json.dumps(rec)
        self.assertNotIn("Paint Bucket", text)
        self.assertNotIn("/tmp/x.png", text)
        self.assertNotIn('"x"', text)

    def test_pixels_only_or_unverified_offers_nothing(self):
        px = {"status": "verified", "constraints": [{"kind": "roi_pixels", "status": "met", "predicate": {}},
                                                    {"kind": "ocr", "status": "met", "predicate": {}}]}
        self.assertEqual(self.build(rows(("click", "push button", "Fill", "screen_changed")), px)[1], "needs_two_evidence_families")
        self.assertEqual(self.build(rows(("click", "push button", "Fill", "screen_changed")), {"status": "pending_verification"})[1],
                         "task_not_verified")

    def test_a_step_known_only_by_pixels_is_not_learnt(self):
        self.assertEqual(self.build(rows(("click", None, None, "screen_changed")))[1], "step_without_named_control")

    def test_no_trace_or_recording_is_refused(self):
        self.assertEqual(self.build(rows(("click", "push button", "Fill", "screen_changed")), trace=None)[1], "no_replay_or_trace")

    def test_lookup_uses_the_same_goal_digest(self):
        rec, _ = self.build(rows(("click", "push button", "Fill", "screen_changed")))
        q = cp.lookup(self.key, session="ses_1", sandbox="sbx_1234abcd", app=APP, goal="fill the circle and export png")
        self.assertEqual(q["goal"], rec["goal"])
        self.assertEqual(q["intent_classes"], rec["intent_classes"])


if __name__ == "__main__":
    unittest.main()


class Resolve(unittest.TestCase):
    def test_a_recalled_step_finds_its_control_now(self):
        import types
        import server
        key = os.urandom(32)
        items = [{"id": "p1", "role": "push button", "name": "Paint Bucket", "box": [10, 10, 20, 20], "states": []},
                 {"id": "p2", "role": "push button", "name": "Eraser", "box": [40, 10, 20, 20], "states": []}]
        orig = (server.read_parts, server.cu_procedure.host_key, )
        server.read_parts = lambda b, why="look", until=None: {"items": items}
        server.cu_procedure.host_key = lambda root=None: key
        try:
            b = types.SimpleNamespace(geometry=lambda: (200, 100), listed_parts=None, parts=None)
            x, y, part = server.resolve_part(b, {"match": cp.match_token(key, "push button", "Paint Bucket")})
            self.assertEqual(part["id"], "p1")
            with self.assertRaises(server.ToolError) as caught:
                server.resolve_part(b, {"match": cp.match_token(key, "push button", "Fill")})
            self.assertEqual(caught.exception.code, "MATCH_ABSENT")
            with self.assertRaises(server.ToolError):
                server.resolve_part(b, {"match": cp.match_token(os.urandom(32), "push button", "Paint Bucket")})
        finally:
            server.read_parts, server.cu_procedure.host_key = orig


class Identity(unittest.TestCase):
    def test_a_packaged_program_and_a_changed_layout(self):
        a = cp.app_identity(["/usr/bin/python3"], {}, {"items": [{"role": "push button"}] * 3})
        b = cp.app_identity(["python3"], {}, {"items": [{"role": "push button"}] * 3})
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        self.assertNotEqual(a["version"], "unknown")
        c = cp.app_identity(["python3"], {}, {"items": [{"role": "push button"}] * 9})
        self.assertNotEqual(a["layout"], c["layout"])
        d = cp.app_identity(["python3"], {"GTK_THEME": "Adwaita:dark"}, {"items": [{"role": "push button"}] * 3})
        self.assertNotEqual(a["theme"], d["theme"])

    def test_an_interpreter_is_identified_by_what_it_runs(self):
        # Codex round 17 on #101: two Python apps with the same control counts had one identity
        import tempfile
        d = tempfile.mkdtemp()
        one, two = os.path.join(d, "one.py"), os.path.join(d, "two.py")
        for path, body in ((one, "print(1)\n"), (two, "print(2)\n")):
            with open(path, "w") as f:
                f.write(body)
        parts = {"items": [{"role": "push button"}] * 3}
        a = cp.app_identity(["/usr/bin/python3", one], {}, parts)
        b = cp.app_identity(["/usr/bin/python3", two], {}, parts)
        self.assertNotEqual(a["fingerprint"], b["fingerprint"])
        # env, options and a relative path reach the same script
        self.assertEqual(cp.app_identity(["env", "LANG=C", "python3", "-u", one], {}, parts)["fingerprint"], a["fingerprint"])
        self.assertEqual(cp.app_identity(["python3", "one.py"], {"PWD": d}, parts)["fingerprint"], a["fingerprint"])
        # an edited script is another version of the same app
        with open(one, "a") as f:
            f.write("print(3)\n")
        edited = cp.app_identity(["/usr/bin/python3", one], {}, parts)
        self.assertEqual(edited["fingerprint"], a["fingerprint"])
        self.assertNotEqual(edited["version"], a["version"])
        # modules and inline code are told apart too
        self.assertNotEqual(cp.app_identity(["python3", "-m", "app_a"], {}, parts)["fingerprint"],
                            cp.app_identity(["python3", "-m", "app_b"], {}, parts)["fingerprint"])
        self.assertNotEqual(cp.app_identity(["sh", "-c", "xterm"], {}, parts)["fingerprint"],
                            cp.app_identity(["sh", "-c", "xclock"], {}, parts)["fingerprint"])
        # a program that is not an interpreter keeps its identity as before
        self.assertEqual(cp.app_identity(["/usr/bin/python3"], {}, parts)["fingerprint"] != a["fingerprint"], True)

    def test_no_command_is_still_an_identity(self):
        self.assertRegex(cp.app_identity(None)["fingerprint"], HEX)
