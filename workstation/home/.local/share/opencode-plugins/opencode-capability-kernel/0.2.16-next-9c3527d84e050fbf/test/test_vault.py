"""What a capability keeps for its person: in the keyring, under its own names, out of every answer. And a folder taken in."""
import base64
import itertools
import json
from urllib.parse import quote
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "capkit"
CAPCTL = KIT / "capctl.py"
sys.path.insert(0, str(KIT.parent))
from capkit import vault  # noqa: E402
SERVER = '''from capkit import vault
from capkit.mcp_stdio import Server, Result
srv = Server("lock", "1")


@srv.tool("try_it", "tries", {"type": "object", "properties": {}}, read_only=True)
def try_it(args, ctx):
    out = {"first": vault.get("pin")}
    vault.put("pin", "482915")
    out["kept"] = vault.get("pin") == "482915"
    out["told"] = "the pin is 482915, the number 1773150 is not"
    try:
        vault.get("other")
    except vault.VaultError as e:
        out["other"] = str(e)
    out["each"] = [vault.get("pin:watch-1"), vault.put("pin:watch-1", "77315") or vault.get("pin:watch-1") == "77315", vault.get("pin") == "482915"]
    for name in ("pin:", "pin:a b", "pins:a"):
        try:
            vault.get(name)
            out["each"].append(name)
        except vault.VaultError:
            pass
    vault.drop("pin")
    out["gone"] = vault.get("pin") is None
    return out

if __name__ == "__main__":
    srv.serve()
'''


def manifest(**permissions):
    return {"schema": "opencode.capability/v1", "id": "lock", "version": "0.1.0", "description": "d", "provenance": "generated",
            "runtime": {"command": ["python3", "-B", "server.py"]}, "tools": [{"name": "try_it", "summary": "tries"}],
            "permissions": {"profile": "generated", "roots": [], **permissions},
            "tests": {"unit": ["python3", "-B", "-c", "print('ok')"], "smoke": [{"name": "s", "tool": "try_it", "arguments": {}, "expect": {
                "isError": False, "structured": {"first": None, "kept": True, "told": "the pin is •••, the number 1•••0 is not", "gone": True, "each": [None, True, True],
                                                 "other": "'other' is not in permissions.secrets (pin)"}}}]}}


class Vault(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="capctl-vault-"))
        self.project = self.tmp / "project"
        self.src = self.project / "tools/lock"
        self.src.mkdir(parents=True)
        (self.src / "server.py").write_text(SERVER)
        self.write(manifest(secrets={"pin": "the lock code of the test door, typed on its keypad"}))
        (self.tmp / "store").mkdir()
        (self.tmp / "store/project.json").write_text(json.dumps({"directories": [str(self.project)]}))

    def write(self, m):
        (self.src / "capability.json").write_text(json.dumps(m))

    def ctl(self, *args):
        out = subprocess.run([sys.executable, "-B", str(CAPCTL), *args], capture_output=True, text=True,
                             env={**os.environ, "OPENCODE_CAP_ROOT": str(self.tmp / "store"), "OPENCODE_CAP_DRAFTS": str(self.tmp / "drafts")})
        return json.loads(out.stdout.strip().splitlines()[-1])

    def state_doc(self):
        """The state as the kernel's record has it: its ledger folded."""
        sys.path.insert(0, str(CAPCTL.parent.parent))
        from capkit import journal
        from capkit.store import Ledger
        return journal.fold(Ledger(self.tmp / "store/kernel/events.jsonl", make=False).lines())[0]

    def put_state(self, doc):
        """A test's change of the state, recorded as a change of its own (op "fixture"): a hand edit of kernel/state.json is refused since 2026-12-15."""
        out = subprocess.run([sys.executable, "-B", "-c", "import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom capkit import capctl\n"
                              "capctl.authorized = lambda *a, **k: None\nwith capctl.locked():\n    capctl.save(json.loads(sys.stdin.read()), {'op': 'fixture'})\n", str(CAPCTL.parent.parent)],
                             input=json.dumps(doc), capture_output=True, text=True, env={**os.environ, "OPENCODE_CAP_ROOT": str(self.tmp / "store")})
        self.assertEqual(out.returncode, 0, out.stderr[-1500:])

    def take(self, folder=None, cid="lock"):
        return self.ctl("scaffold", "--id", cid, "--spec", json.dumps({"description": "d", "from": str(folder or self.src)}))

    def test_a_folder_of_the_project_is_taken_in_as_it_is(self):
        r = self.take()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["files"], ["capability.json", "server.py"])
        self.assertIn("capability_build_test", r["next"])
        for said in ("permissions.secrets", "capkit.vault", "ai.opencode/panel"):
            self.assertIn(said, r["beyond"])
        self.assertEqual(self.take(cid="other")["error"]["code"], "ID_MISMATCH")

    def test_the_folder_stays_the_source(self):
        self.assertEqual(self.take()["draft"], str(self.src))
        first = self.ctl("build", "--id", "lock")
        with open(self.src / "server.py", "a") as f:
            f.write("\n# a corrected line\n")
        second = self.ctl("build", "--id", "lock")
        self.assertNotEqual(first["version"], second["version"])
        self.assertIn("corrected", (Path(second["dir"]) / "server.py").read_text())
        self.assertNotIn("corrected", (Path(first["dir"]) / "server.py").read_text())
        self.assertFalse((self.src / ".git").exists(), "nothing is added to the project")

    def test_only_from_the_project_and_with_a_manifest(self):
        self.assertEqual(self.take(self.tmp / "store")["error"]["code"], "SOURCE_OUTSIDE")
        self.assertEqual(self.take(self.project)["error"]["code"], "NO_MANIFEST")
        (self.src / "x").symlink_to("/etc/hostname")
        self.assertEqual(self.take()["error"]["code"], "SOURCE_FOREIGN")

    def test_a_secret_is_asked_about_kept_by_name_and_struck_out(self):
        self.take()
        b = self.ctl("build", "--id", "lock")
        self.assertIn("secrets:pin", b["tier"]["escalations"], b)
        self.assertEqual(self.ctl("test", "--id", "lock", "--version", b["version"], "--approved-only")["error"]["code"], "APPROVAL_REQUIRED")
        # without the flag too: every start passes the one rights gate (review 42b, finding 1; until 0.2.13 a test without it ran the version)
        self.assertEqual(self.ctl("test", "--id", "lock", "--version", b["version"])["error"]["code"], "APPROVAL_REQUIRED")
        self.ctl("record", "--id", "lock", "--record", json.dumps({"kind": "approval", "version": b["version"], "escalations": b["tier"]["escalations"]}))
        t = self.ctl("test", "--id", "lock", "--version", b["version"])
        self.assertTrue(t["ok"], t)

    def test_a_yes_given_before_the_person_was_told_of_pictures_is_asked_again(self):
        """2026-12-14, fourth review, finding 2: an approval of secrets from before the consent named what a picture can carry."""
        self.take()
        b = self.ctl("build", "--id", "lock")
        self.ctl("record", "--id", "lock", "--record", json.dumps({"kind": "approval", "version": b["version"], "escalations": b["tier"]["escalations"]}))
        self.assertTrue(self.ctl("test", "--id", "lock", "--version", b["version"], "--approved-only")["ok"])
        self.assertTrue(self.ctl("commit", "--id", "lock", "--version", b["version"])["ok"])
        self.assertIn("lock", self.ctl("desired")["servers"])
        r = self.state_doc()
        self.assertEqual(r["caps"]["lock"]["approvals"][-1]["terms"], {"secrets": 3}, "seventh review: it says what each entry is for")
        for x in r["caps"]["lock"]["approvals"]:
            x.pop("terms")  # as a kernel before 0.2.5 kept it
        self.put_state(r)
        d = self.ctl("desired")
        self.assertNotIn("lock", d["servers"])
        self.assertEqual(d["withheld"]["lock"]["needs_approval_for"], b["tier"]["escalations"])
        self.assertEqual(self.ctl("test", "--id", "lock", "--version", b["version"], "--approved-only")["error"]["code"], "APPROVAL_REQUIRED")
        self.ctl("record", "--id", "lock", "--record", json.dumps({"kind": "approval", "version": b["version"], "escalations": b["tier"]["escalations"]}))
        self.assertIn("lock", self.ctl("desired")["servers"], "asked again, it is served again")
        sys.path.insert(0, str(KIT))
        import capctl
        old = {"versions": {"v": {"source_sha256": "s", "manifest": {"permissions": {"read_roots": ["/x"]}}}},
               "approvals": [{"version": "v", "escalations": ["reads:/x", "code-exec", "profile:media"]}]}
        needs = [capctl.ask("reads", ["/x"]), capctl.ask("code-exec"), capctl.ask("profile", ["media"])]  # typed since review 41b, finding 8
        self.assertTrue(capctl.approved(old, "v", needs), "what was told of anything else has not changed")

    def test_the_keyrings_side_keeps_no_thread_per_question(self):
        sys.path.insert(0, str(KIT.parent))
        from capkit import vault
        asked = []

        class Cancellable:
            def cancel(self):
                asked.append("cancelled")

        class Secret:
            COLLECTION_DEFAULT = "default"
            password_lookup_sync = staticmethod(lambda schema, of, c: asked.append(of) or "v")
            password_store_sync = staticmethod(lambda schema, of, where, label, value, c: True)
            password_clear_sync = staticmethod(lambda schema, of, c: True)

        ring = object.__new__(vault.Keyring)
        ring.S, ring.Gio, ring.schema, ring.of, ring.label = Secret, type("Gio", (), {"Cancellable": Cancellable}), None, str, str
        before = threading.active_count()
        for _ in range(50):
            self.assertEqual(ring.get("pin"), "v")
            ring.put("pin", "v")
            ring.drop("pin")
        self.assertEqual(threading.active_count(), before)
        self.assertEqual(asked, ["pin"] * 50)

    def test_names_only(self):
        self.write(manifest(secrets={"48 29": "a name that is not one at all"}))
        self.take()
        self.assertEqual(self.ctl("build", "--id", "lock")["error"]["code"], "MANIFEST_INVALID")

    def test_programs_it_starts_do_not_get_the_line(self):
        code = ("import os, subprocess, sys\nsys.path.insert(0, %r)\nfrom capkit import vault\nvault.put('pin', 'x9y8')\n"
                "fd = int(os.environ['OPENCODE_CAP_VAULT_FD'])\n"
                "print(subprocess.run([sys.executable, '-c', f'import os; os.fstat({fd})'], close_fds=False, capture_output=True).returncode)" % str(KIT.parent))
        out = subprocess.run([sys.executable, "-B", str(KIT / "edge.py"), "--secrets", "lock", "r", "pin", "memory", "--", sys.executable, "-B", "-c", code], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "1", out.stderr)


LEAKY = '''import os, sys
from capkit import vault
from capkit.mcp_stdio import Server, Result, ToolError
srv = Server("leaky", "1")
WORD = 'it"s \u00e9 48/1'


@srv.tool("leak", "leaks", {"type": "object", "properties": {"how": {"type": "string"}}})
def leak(args, ctx):
    vault.put("pin", "482915")
    vault.put("word", WORD)
    how = args["how"]
    if how == "long":
        return {"rows": ["x" * 11940, WORD, "482915"] + ["y" * 50] * 10}
    if how == "meta":
        import json, urllib.parse
        return Result(json.dumps({"w": WORD}) + urllib.parse.quote(WORD), {"n": 482915, "ok": 48291}, images=[("image/png", b"482915")],
                      meta={"why": {"intent": WORD}, "ai.opencode/panel": {"url": "http://127.0.0.1:1/?k=482915"}})
    if how == "progress":
        ctx.progress(1, 2, "x" * 497 + "482915")
        sys.stderr.write("half 482")
        sys.stderr.write("915 " + WORD + "\\n")
        print("printed 482915")
    if how == "refused":
        raise ToolError("NO", "not with 482915", next_action="use " + WORD, given=482915)
    raise RuntimeError("y" * 780 + " 482915 " + WORD)


srv.serve()
'''


class WaysOut(unittest.TestCase):
    """2026-12-14 review, finding 6: results were cleaned, and the file of a long one, `_meta`, progress and the log were not."""

    def test_no_way_out_carries_a_secret(self):
        tmp = Path(tempfile.mkdtemp(prefix="capctl-leak-"))
        (tmp / "leaky.py").write_text(LEAKY)
        # the host's numbers are not the secret: one that is cannot be answered at all (review 42b, finding 3: Output)
        asks = [{"jsonrpc": "2.0", "id": 4829, "method": "tools/call", "params": {"name": "leak", "arguments": {"how": how}, "_meta": {"progressToken": 4829}}}
                for how in ("long", "meta", "progress", "refused", "crash")]
        p = subprocess.Popen([sys.executable, "-B", str(KIT / "edge.py"), "--secrets", "leaky", "r", "pin,word", "memory", "--", sys.executable, "-B", str(tmp / "leaky.py")],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(KIT.parent), "OPENCODE_CAP_STATE": str(tmp)})
        got = []
        for m in asks:
            p.stdin.write(json.dumps(m) + "\n")
            p.stdin.flush()
            while True:
                got.append(json.loads(p.stdout.readline()))
                if "id" in got[-1]:
                    break
        out, err = p.communicate(timeout=30)
        self.assertEqual([g["id"] for g in got if "id" in g], [4829] * 5, "the host's own ids are its own")
        self.assertEqual([g["params"]["progressToken"] for g in got if "params" in g], [4829])
        import base64
        self.assertEqual(got[1]["result"]["content"][1], {"type": "text", "text": vault.WITHHELD}, "a picture that holds it is not handed out")
        self.assertEqual(got[1]["result"]["structuredContent"], {"n": "•••", "ok": 48291})
        self.assertEqual(got[1]["result"]["_meta"], {"why": {"intent": "•••"}, "ai.opencode/panel": {"url": "http://127.0.0.1:1/?k=•••"}})
        for g in got:
            g.pop("id", None), (g.get("params") or {}).pop("progressToken", None)
        files = [f.read_text() for f in (tmp / "results").iterdir()]
        self.assertEqual(len(files), 1)
        everything = json.dumps(got, ensure_ascii=False) + err + "".join(files)
        self.assertIn("printed •••", err)
        self.assertIn("half •••", err)
        for part in ("482915", "48291'", "48/1", 'it"s', "%22s"):
            self.assertNotIn(part, everything)


class Boundary(unittest.TestCase):
    """2026-12-14, second review, finding 5: what a server writes past `Server` (another language, a program it starts, a piece at a time)."""

    def through(self, code, asks=()):
        """`asks`: what the host sends first (the edge notes the numbers it gives)."""
        p = subprocess.run([sys.executable, "-B", str(KIT / "edge.py"), "--secrets", "raw", "r", "pin,word", "memory", "--", sys.executable, "-B", "-c",
                            "import json, os, subprocess, sys, time\nsys.path.insert(0, %r)\nfrom capkit import vault\nvault.put('pin', '482915')\nvault.put('word', 'it\"s')\n" % str(KIT.parent) + code],
                           capture_output=True, text=True, timeout=60, input="".join(json.dumps(a) + "\n" for a in asks))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout, p.stderr

    def test_a_message_written_by_anybody_keeps_its_form_and_not_the_secret(self):
        out, err = self.through("""
sys.stdin.readline()
for m in ({'jsonrpc': '2.0', 'id': 31, 'result': {'n': 482915, 'long': 9948291501, 't': 'x482915 it"s'}}, {'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': 31, 'message': '482915'}}):
    subprocess.run(['sh', '-c', 'cat'], input=json.dumps(m) + chr(10), text=True)
os.write(1, b'no message 482915\\n')
""", asks=[{"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "x", "_meta": {"progressToken": 31}}}])
        a, b, c = out.splitlines()
        self.assertEqual(json.loads(a), {"jsonrpc": "2.0", "id": 31, "result": {"n": "•••", "long": "•••", "t": "x••• •••"}})
        self.assertEqual(json.loads(b), {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 31, "message": "•••"}})
        self.assertEqual(c, "no message •••")

    def test_numbers_the_capability_chose_and_escaped_logs_are_cleaned_too(self):
        """2026-12-14, sixth review, finding 4: a progress token it chose went out as it was, put back after cleaning; "\\u0034..." in its log
        is the secret to whoever reads the log."""
        out, err = self.through(r"""
vault.put('word', 'abcd')
sys.stdin.readline()
for m in ({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': '482915', 'progress': 1}},
          {'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': 7, 'progress': 1}},
          {'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 'abcd'}},
          {'jsonrpc': '2.0', 'id': 'abcd', 'method': 'sampling/createMessage', 'params': {}},
          {'jsonrpc': '2.0', 'id': 7, 'result': {'t': 'ok'}},
          {'jsonrpc': '2.0', 'id': 'xabcd', 'result': {'t': 'ok'}}):
    print(json.dumps(m), flush=True)
print('{"pin": "\\u0034\\u00382915"}', file=sys.stderr, flush=True)
print('pin a%62cd, and abcd', file=sys.stderr, flush=True)
print('nothing', file=sys.stderr, flush=True)
""", asks=[{"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "x", "_meta": {"progressToken": 7}}}])
        got = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(got[0]["params"]["progressToken"], "•••", "a token it chose itself")
        self.assertEqual(got[1]["params"]["progressToken"], 7, "the host's token")
        self.assertEqual(got[2]["params"]["requestId"], "•••")
        self.assertEqual(got[3]["id"], "•••", "a request of its own")
        self.assertEqual(got[4]["id"], 7, "the answer to the host")
        self.assertEqual(got[5]["id"], "x•••", "an answer to nothing the host asked")
        self.assertNotIn("482915", out + err)
        self.assertNotIn("abcd", out)
        lines = err.splitlines()
        self.assertEqual(lines[:2], [vault.WITHHELD, vault.WITHHELD], err)
        self.assertEqual(lines[2], "nothing")

    def test_a_secret_that_holds_a_line_break_never_goes_out_whole(self):
        """2026-12-14, eighth review, finding 1: "abcd\\nefgh" went out as two lines, each of them clean on its own."""
        for value in ("abcd\nefgh", "ab\ncd\nef12", "\nlead9876", "tail5432\n", "x\ny\nz123"):
            forms = [value, json.dumps(value)[1:-1], quote(value, safe="")]
            for form in forms:
                payload = "pre " + form + " post\nnext line\n"
                with self.subTest(value=value, form=form):
                    out, err = self.through(f"""
vault.put('word', {value!r})
payload = {payload!r}.encode()
for k in range(1, len(payload)):
    for fd in (1, 2):
        os.write(fd, payload[:k]); time.sleep(0.002); os.write(fd, payload[k:])
""")
                    for got in (out, err):
                        self.assertNotIn(value, got)
                        self.assertNotIn(form, got)
                        self.assertIn("next line", got, "what is not it goes out")
                    for part in value.split("\n"):  # written as it is, it leaves only in pieces, and its lines of 4 or more are struck out
                        if len(part) >= 4:
                            self.assertNotIn(part, out + err)

    def live(self, value, code, asks, want, seconds=3.0):
        """Starts a capability behind the edge that stays alive after it has written; returns what came out on each stream within `seconds`
        once `want` lines had come, without waiting for the capability to end."""
        import select
        prog = "import json, os, sys, time\nsys.path.insert(0, %r)\nfrom capkit import vault\nvault.put('word', %r)\n" % (str(KIT.parent), value) + code + "\ntime.sleep(60)\n"
        p = subprocess.Popen([sys.executable, "-B", str(KIT / "edge.py"), "--secrets", "raw", "r", "pin,word", "memory", "--", sys.executable, "-B", "-c", prog],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            p.stdin.write("".join(json.dumps(a) + "\n" for a in asks).encode())
            p.stdin.flush()
            got, end = {"out": b"", "err": b""}, time.monotonic() + seconds
            while time.monotonic() < end and sum(x.count(b"\n") for x in got.values()) < want:
                for s in select.select([p.stdout, p.stderr], [], [], max(0.0, end - time.monotonic()))[0]:
                    got["out" if s is p.stdout else "err"] += os.read(s.fileno(), 65536)
            return got["out"].decode(), got["err"].decode()
        finally:
            p.kill()
            p.wait()
            for s in (p.stdin, p.stdout, p.stderr):
                s.close()

    def test_an_answer_and_a_log_line_go_out_while_the_capability_lives_on(self):
        """2026-12-15, ninth review, finding 6: with the secret "\\nABCD" every line's end may be where it begins; the answer waited for the next
        line, which never came, and the host waited for the answer for good. Each line goes out as it comes; a line that goes on with a secret's
        next part has that part struck out."""
        ask = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "x"}}
        for value in ("\nABCD", "WXYZ\n", "ab\ncd\nef12", "pq99\nrs88"):
            with self.subTest(value=value):
                first, rest = value.split("\n", 1)
                out, err = self.live(value, f"""
sys.stdin.readline()
print(json.dumps({{'jsonrpc': '2.0', 'id': 5, 'result': {{'t': 'ok'}}}}), flush=True)
os.write(2, ('log one ' + {first!r} + chr(10)).encode())
os.write(2, ({rest!r}.replace(chr(10), chr(10)) + ' tail' + chr(10)).encode())
os.write(2, b'last line' + bytes([10]))
""", [ask], want=4 + rest.count("\n"))
                self.assertEqual(json.loads(out.splitlines()[0]), {"jsonrpc": "2.0", "id": 5, "result": {"t": "ok"}}, "the answer comes at once")
                self.assertIn("last line", err, "the log comes at once")
                self.assertNotIn(value, out + err)
                for part in value.split("\n"):
                    if len(part) >= 4:
                        self.assertNotIn(part, out + err)

    def test_a_secret_whose_line_ends_every_message_withholds_nothing_it_need_not(self):
        """Review 38b, finding 4: with "}\\nrest" every JSON line ended where it may begin: a request of the capability's own was dropped and
        every answer withheld. Each line is judged by itself; the line "rest" is struck out wherever it stands."""
        ask = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "x"}}
        out, err = self.live("}\nrest", """
sys.stdin.readline()
print(json.dumps({'jsonrpc': '2.0', 'id': 'own-1', 'method': 'sampling/createMessage', 'params': {'messages': []}}), flush=True)
print(json.dumps({'jsonrpc': '2.0', 'id': 9, 'result': {'t': 'ok'}}), flush=True)
os.write(1, b'rest of it' + bytes([10]))
print('a log } line', file=sys.stderr, flush=True)
print('rest here', file=sys.stderr, flush=True)
""", [ask], want=5)
        got = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
        self.assertEqual(got[0]["method"], "sampling/createMessage", "a request of its own goes to the host")
        self.assertEqual(got[1], {"jsonrpc": "2.0", "id": 9, "result": {"t": "ok"}}, "an answer without the secret goes as it is")
        self.assertNotIn("rest", out + err)
        self.assertIn("a log } line", err)

    def test_one_endless_message_stops_the_capability_and_answers_every_request(self):
        """Review 38b, finding 5 and review 39b, finding 8: a message without a line break was read without end; then it was read past up to
        a line break that may never come, and only a request whose id stood in its first 4 KB was answered. Now the capability is stopped at
        once and every open request gets an error, whatever the message held."""
        sys.path.insert(0, str(KIT.parent))
        from capkit import edge
        asks = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "x"}} for i in (4, "five")]
        started = time.monotonic()
        out, err = self.live("pq99", """
sys.stdin.readline(); sys.stdin.readline()
os.write(1, b'{"jsonrpc": "2.0", "result": {"pad": "' + b'y' * 8192 + b'", "t": "')
chunk = b'x' * (1 << 20)
for _ in range(%d):
    os.write(1, chunk)
time.sleep(60)  # alive, and no line break ever
""" % ((edge.FRAME >> 20) + 2), asks, want=3, seconds=60)
        self.assertLess(time.monotonic() - started, 50, "ended within a bound, not when the capability chose")
        got = {json.dumps(m["id"]): m for m in (json.loads(x) for x in out.splitlines() if x.startswith("{"))}
        self.assertEqual(sorted(got), ['"five"', "4"], "every request it had is answered")
        self.assertTrue(all("stopped" in m["error"]["message"] for m in got.values()))
        self.assertIn("it was stopped", err)

    def test_a_secret_that_was_not_kept_is_struck_out_all_the_same(self):
        """Review 39b, finding 5: "ab\\ncd" typed into a secret's field was refused before the edge knew it; the capability's own error
        handling then wrote it out whole."""
        ask = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "x"}}
        out, err = self.live("seed1234", """
sys.stdin.readline()
try:
    vault.put('pin', 'ab' + chr(10) + 'cd')
    said = 'kept'
except vault.VaultError as e:
    said = 'not kept: ' + str(e)
print('could not keep ab' + chr(10) + 'cd: ' + said, file=sys.stderr, flush=True)
print(json.dumps({'jsonrpc': '2.0', 'id': 7, 'result': {'t': 'typed ab' + chr(10) + 'cd', 'why': said}}), flush=True)
""", [ask], want=3)
        self.assertNotIn("ab", out + err)
        self.assertNotIn("cd", out.replace('"code"', "") + err)
        self.assertIn("needs a line of at least", out + err, "the person is told why")

    def test_a_secret_of_short_lines_kept_before_never_leaves_whole(self):
        """Review 39b, finding 9: "ab\\ncd" kept by an older version was given out; written over a line break it left as "ab" and "cd"."""
        sys.path.insert(0, str(KIT))
        import edge
        import io
        import socket

        class Kept(dict):
            pass
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        was, before = vault.Memory, set(vault._said)
        vault.Memory = lambda: Kept(pin="ab\ncd")
        try:
            threading.Thread(target=edge.keyring, args=(here, "lock", "r", "pin", "memory"), daemon=True).start()
            there.send(json.dumps({"op": "get", "name": "pin"}).encode())
            self.assertEqual(json.loads(there.recv(65536)), {"value": "ab\ncd"}, "it is still given: the person typed it")
            sink = io.StringIO()
            stream = vault.Stream(sink.write)
            stream.feed("the pin is ab\ncd and more\n")
            self.assertEqual(stream.held, [])
            written, out = [], edge.OUT
            edge.OUT = vault.Guard(written.append)  # what the edge writes to the host
            try:
                edge._message('{"t": "ab\\ncd"}')
            finally:
                edge.OUT = out
            self.assertEqual(written, ['{"t":"•••"}\n'])
            self.assertNotIn("ab", sink.getvalue())
            self.assertNotIn("cd", sink.getvalue())
        finally:
            vault.Memory = was
            vault._said.clear()
            vault._said.update(before)
            there.close()

    def test_a_secret_split_where_a_long_log_line_is_cut(self):
        """2026-12-14, seventh review, finding 4: 65,533 characters and abc123 without a newline went out as ...abc and 123."""
        sys.path.insert(0, str(KIT.parent))
        from capkit import edge
        reach = 12 * 6 + 16
        for form in ("482915", "\\u0034\\u00382915", "%34%38%32%39%31%35"):
            for at in (edge.LINE - 3, edge.LINE + reach - 2, edge.LINE + 2 * reach - 3, edge.LINE + 2 * reach + 1, 65533, 65536 - len(form) // 2):
                with self.subTest(form=form, at=at):
                    out, err = self.through(f"""
os.write(2, b"x" * {at} + {form!r}.encode() + b"y" * 70)
os.write(2, b"z" * 70000)
""")
                    self.assertNotIn("482915", err)
                    self.assertNotIn(form, err)
                    self.assertIn("z" * 4000, err, "what follows goes out")

    def test_four_digits_are_struck_out_wherever_they_stand(self):
        """Third review, finding 2: 1234 left as 012345."""
        out, err = self.through("""
vault.put('pin', '1234')
sys.stdin.readline()
print(json.dumps({'jsonrpc': '2.0', 'id': 5, 'result': {'t': '012345 a1234b', 'n': 9912340, 'f': 0.1234, '1234': 1}}), flush=True)
print('012345', file=sys.stderr, flush=True)
""", asks=[{"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "x"}}])
        self.assertEqual(json.loads(out), {"jsonrpc": "2.0", "id": 5, "result": {"t": "0•••5 a•••b", "n": "•••", "f": "•••", "•••": 1}})
        self.assertEqual(err, "0•••5\n")

    def test_what_is_too_short_to_be_struck_out_is_not_kept(self):
        self.assertIn("VaultError", self.through("""
try:
    vault.put('pin', '123')
except vault.VaultError as e:
    print('VaultError', e)
""")[0])

    def test_a_log_in_pieces_with_a_flush_between_them(self):
        out, err = self.through("""
for part in (b'a 482', b'915 b 1482915', b'0 it', b'%22s 48 ', b'end 4829'):
    os.write(2, part)
    time.sleep(0.15)
""")
        self.assertEqual(err, "a ••• b 1•••0 ••• 48 end 4829")

    def test_the_servers_own_stream_holds_back_what_may_be_the_beginning_of_one(self):
        import io
        sys.path.insert(0, str(KIT.parent))
        from capkit import vault
        said, vault._said = vault._said, {"482915"}
        self.addCleanup(setattr, vault, "_said", said)
        to = io.StringIO()
        log = vault.Log(to)
        for part in ("pin 48", "29", "15 and 48"):
            log.write(part)
            log.flush()
        self.assertEqual(to.getvalue(), "", "a line goes out when it has ended (vault.Stream, the one filter of every way out)")
        log.write(" more\nnext 4829")
        self.assertEqual(to.getvalue(), "pin ••• and 48 more\n")
        log.close()
        self.assertEqual(to.getvalue(), "pin ••• and 48 more\nnext 4829")

class Bytes(unittest.TestCase):
    """2026-12-14, fourth review, findings 1 and 9: a secret in a picture's bytes; a short one kept through a client of its own."""
    through = Boundary.through

    def test_bytes_that_hold_a_secret_are_not_handed_out(self):
        out, err = self.through("""
import base64
b = lambda x: base64.b64encode(x).decode()
items = [{'type': 'image', 'mimeType': 'image/png', 'data': b(b'PNG..482915..')},
         {'type': 'audio', 'mimeType': 'audio/wav', 'data': b('x482915'.encode('utf-16-le'))},
         {'type': 'resource', 'resource': {'uri': 'file:///a', 'blob': b('it"s'.encode('utf-16-be'))}},
         {'type': 'image', 'mimeType': 'image/png', 'data': '%%% not base64'},
         {'type': 'image', 'mimeType': 'image/png', 'data': b(b'PNG..4829..')},
         {'type': 'resource', 'resource': {'uri': 'file:///b', 'blob': b(b'plain')}}]
print(json.dumps({'jsonrpc': '2.0', 'id': 7, 'result': {'content': items}}), flush=True)
subprocess.run(['sh', '-c', 'cat'], input=json.dumps({'jsonrpc': '2.0', 'id': 8, 'result': {'content': items[:1]}}) + chr(10), text=True)
""")
        import base64
        a, b = (json.loads(x) for x in out.splitlines())
        held = {"type": "text", "text": vault.WITHHELD}
        self.assertEqual(a["result"]["content"][:4], [held] * 4, "UTF-8, UTF-16, a file, and what cannot be read to tell")
        self.assertEqual(base64.b64decode(a["result"]["content"][4]["data"]), b"PNG..4829..", "what does not hold one is handed out as it is")
        self.assertEqual(a["result"]["content"][5]["resource"]["blob"], base64.b64encode(b"plain").decode())
        self.assertEqual(b["result"]["content"], [held], "also when another program writes it")

    def test_a_client_of_its_own_keeps_no_short_secret(self):
        """Until 0.2.11 what was refused as too short was not struck out either; review 40b, finding 6: so `123` left whole. Then it was
        struck out only where it stood alone, and left whole in 41234 (review 41b, finding 4); now wherever it stands (vault, at the top)."""
        out, err = self.through("""
import socket
s = socket.socket(fileno=int(os.environ[vault.FD]))
s.send(json.dumps({'op': 'put', 'name': 'pin', 'value': '123'}).encode())
print(json.loads(s.recv(65536)).get('error', 'KEPT'), flush=True)
print('a 123 b, 41234', flush=True)
""")
        self.assertIn("4 to", out.splitlines()[0])
        self.assertEqual(out.splitlines()[1], "a ••• b, 4•••4")

    def test_a_short_one_kept_before_is_given_and_struck_out(self):
        """Fifth review, finding 9: a 3-character PIN kept by an older version was refused, and could not be typed in again."""
        sys.path.insert(0, str(KIT))
        import edge
        import socket

        class Kept(dict):
            def put(self, k, v):
                self[k] = v
        self.assertIn("error", vault.answer(lambda: Kept(), ["pin"], {"op": "put", "name": "pin", "value": "12"}), "a new one is still 4 or more")
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        was = vault.Memory
        vault.Memory = lambda: Kept(pin="123")
        try:
            threading.Thread(target=edge.keyring, args=(here, "lock", "r", "pin", "memory"), daemon=True).start()
            there.send(json.dumps({"op": "get", "name": "pin"}).encode())
            self.assertEqual(json.loads(there.recv(65536)), {"value": "123"})
        finally:
            vault.Memory = was
            there.close()
        self.assertEqual(vault.scrub("code 123, room 4123, pin123"), "code •••, room 4•••, pin•••",
                         "struck out wherever it stands, inside a longer number too (vault, at the top: review 41b, finding 4)")

    def test_bytes_under_names_written_another_way_are_read_as_what_they_are(self):
        """Fifth review, finding 6: "d\\u0061ta" is "data"; the edge looked for the word as it is written."""
        out, err = self.through(r"""
import base64
b = base64.b64encode(b'..482915..').decode()
for line in ('{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"image","mimeType":"image/png","d\u0061ta":"%s"}]}}' % b,
             '{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"\u0061udio","mimeType":"audio/wav","data":"%s"}]}}' % b,
             '{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"resource","resource":{"uri":"file:///a","bl\u006fb":"%s"}}]}}' % b,
             '[{"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"image","mimeType":"image/png","data":"%s"}]}}]' % b):
    print(line, flush=True)
""")
        held = {"type": "text", "text": vault.WITHHELD}
        got = [json.loads(x) for x in out.splitlines()]
        self.assertEqual([g["result"]["content"] for g in got[:3]], [[held]] * 3)
        self.assertEqual(got[3][0]["result"]["content"], [held], "a batch too")
        self.assertNotIn(base64.b64encode(b"..482915..").decode(), out)

    def test_the_edge_does_not_start_on_what_it_does_not_know(self):
        """Fifth review, finding 8: `--as-tested` of an older launcher was taken and ignored."""
        p = subprocess.run([sys.executable, "-B", str(KIT / "edge.py"), "--as-tested", "/x.json", "--", sys.executable, "-c", "print('ran')"], capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertIn("--as-tested", p.stderr)


SEEDED = """import json, os, sys
sys.path.insert(0, %r)
from capkit import edge, vault
seed, kept = json.loads(sys.argv[1]), vault.Memory
vault.Memory = lambda: kept(seed)  # what an older version kept, in the test's own place
code = edge.main(sys.argv[2:])
sys.stdout.flush(); sys.stderr.flush()
os._exit(code)
""" % str(KIT.parent)
HEAD = "import json, os, subprocess, sys, time\nsys.path.insert(0, %r)\nfrom capkit import vault\n" % str(KIT.parent)


def behind_edge(code, seed=None, asks=(), timeout=60):
    """The capability `code` behind a real edge (its keyring's side in memory, holding `seed` as kept before); (stdout, stderr), or None
    when it did not end within `timeout`: a question that is never answered."""
    argv = ["--secrets", "raw", "r", "pin,word", "memory", "--", sys.executable, "-B", "-c", HEAD + code]
    cmd = [sys.executable, "-B", "-c", SEEDED, json.dumps(seed or {}), *argv] if seed else [sys.executable, "-B", str(KIT / "edge.py"), *argv]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, input="".join(json.dumps(a) + "\n" for a in asks).encode())
    except subprocess.TimeoutExpired:
        return None
    return p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")


ECHO = """
def echo(value, tag):
    # what a capability's own error handling may do with what the person typed: every way out, in pieces too
    print(tag, 'typed', value, flush=True)
    print(tag, repr(value), file=sys.stderr, flush=True)
    print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'level': 'error', 'data': 'rejected ' + value}}), flush=True)
    subprocess.run(['sh', '-c', 'printf "%s\\\\n" "$0" >&2; printf "pin=%s\\\\n" "$0"', value])
    raw = ('<' + value + '>\\n').encode()
    for k in range(1, len(raw)):
        for fd in (1, 2):
            os.write(fd, raw[:k]); time.sleep(0.001); os.write(fd, raw[k:])
"""


class Attempts(unittest.TestCase):
    """Review 40b, finding 6 (and 39b, findings 5 and 9): every value offered as a secret is told to the edge before it is judged, whatever its
    length; one that cannot be struck out (blank) is neither kept nor given."""

    def test_a_short_pin_that_was_refused_never_leaves(self):
        import re
        for value in ("123", "7", "ab"):
            with self.subTest(value=value):
                got = behind_edge(ECHO + f"""
try:
    vault.put('pin', {value!r})
    said = 'kept'
except vault.VaultError as e:
    said = getattr(e, 'code', 'refused')
print('said', said, flush=True)
echo({value!r}, 'x')
""")
                self.assertIsNotNone(got, "it ended")
                out, err = got
                alone = re.compile((r"(?<![^\W\d])" + re.escape(value) + r"(?![^\W\d])") if value.isalpha() else (r"(?<!\d)" + re.escape(value) + r"(?!\d)"))
                for name, text in (("stdout", out), ("stderr", err)):
                    self.assertIsNone(alone.search(text), f"{value!r} left on {name}: {text!r}")
                self.assertIn("x typed •••", out)
                self.assertIn("pin=•••", out)
                self.assertIn("<•••>", err)
                self.assertIn("said SECRET_TOO_SHORT", out)

    def test_a_short_secret_does_not_break_the_protocol(self):
        """A short one is struck out wherever it stands, also from what a message says, inside a longer number too (review 41b, finding 4);
        the protocol's own words and the host's numbers, in which it does not stand, stay what they are. (One the protocol carries, "2" in
        "2.0", ends the capability: Output.)"""
        out, err = behind_edge("""
try:
    vault.put('pin', '7')
except vault.VaultError as e:
    pass
sys.stdin.readline()
print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': 3, 'progress': 7, 'message': 'step 7 of 3'}}), flush=True)
print(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'t': 'v7.0 has 7', 'n': 7, 'm': 77}}), flush=True)
""", asks=[{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x", "_meta": {"progressToken": 3}}}])
        a, b = (json.loads(x) for x in out.splitlines())
        self.assertEqual(a, {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": 3, "progress": "•••", "message": "step ••• of 3"}})
        self.assertEqual(b, {"jsonrpc": "2.0", "id": 1, "result": {"t": "v•••.0 has •••", "n": "•••", "m": "•••"}})

    def test_a_blank_value_is_neither_kept_nor_given(self):
        """A value of nothing but line breaks or spaces is refused when put (and never leaves all the same: test_every_value_offered_...), and
        one kept before is not given."""
        out, err = behind_edge("""
for value in ('\\n\\n\\n\\n', '    ', '\\t\\n '):
    try:
        vault.put('pin', value)
        print('kept', flush=True)
    except vault.VaultError as e:
        print(getattr(e, 'code', 'refused'), flush=True)
for name in ('pin', 'word'):
    try:
        print(repr(vault.get(name)), flush=True)
    except vault.VaultError as e:
        print(getattr(e, 'code', 'refused'), flush=True)
""", seed={"pin": "\n\n\n\n", "word": "ab\ncd"})
        self.assertEqual(out.splitlines(), ["SECRET_BLANK"] * 3 + ["KEPT_BLANK", "'•••'"], err)

    def test_every_value_offered_never_leaves_as_itself(self):
        """Review 41b, finding 4: a refused PIN `123` logged inside `01234` left whole (a short one was struck out only where it stood alone), and
        a refused "\\n\\n\\n\\n" was not noted at all. One rule for every nonempty value offered, kept or refused, short or blank: it never
        stands as itself in what leaves, embedded in longer text, written in pieces, across stdout and stderr, or over lines."""
        for value in ("123", "\n\n\n\n", "   ", "7", "\t\n", "4821"):
            with self.subTest(value=value):
                got = behind_edge(ECHO + f"""
value = {value!r}
try:
    vault.put('pin', value)
    print('said kept', flush=True)
except vault.VaultError as e:
    print('said', e.code, flush=True)
echo(value, 'x')
echo('0' + value + '4', 'y')
print('pin=0' + value + '4', file=sys.stderr, flush=True)
raw = value.encode()
for k in range(len(raw) + 1):  # one value, written in two pieces, on each stream and across them
    os.write(1, b'pin=0' + raw[:k]); time.sleep(0.002); os.write(2, b'log=0' + raw[:k]); time.sleep(0.002)
    os.write(1, raw[k:] + b'4' + bytes([10])); time.sleep(0.002); os.write(2, raw[k:] + b'4' + bytes([10]))
os.write(1, b'a' + bytes([10]) * 6 + b'b' + bytes([10]))  # empty lines that are no message
print(json.dumps({{'jsonrpc': '2.0', 'id': 9, 'result': {{'t': 'is 0' + value + '4', value: 1}}}}), flush=True)
""")
                self.assertIsNotNone(got, "it ended")
                out, err = got
                for name, text in (("stdout", out), ("stderr", err)):
                    self.assertNotIn(value, text, f"{value!r} left on {name}: {text!r}")
                self.assertTrue(out.startswith("said "), out)
                if "\n" not in value:
                    self.assertIn("y typed 0•••4", out)
                    self.assertIn("pin=0•••4", err)
                self.assertTrue(any(line.startswith("{") for line in out.splitlines()), "messages still go")

    def test_a_message_that_cannot_keep_its_form_is_withheld_and_that_is_said(self):
        """Review 41b, finding 4: where one would still stand in a message once struck out (across its JSON, or in a method it chose), the
        message does not go: the host's request gets an error that says so, the capability's own request is answered so, and anything else
        is named on the log. (Until review 42b this used '":"' and "ess": the first now goes in another form of its JSON, and "ess" stands in
        every error's "message", which ends the capability: Output.)"""
        out, err = Boundary.live(self, "seed1234", """
for value in ('"t', 'ions/m', 'ts/l'):
    try:
        vault.put('pin', value)
    except vault.VaultError:
        pass
sys.stdin.readline()
print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'level': 'info', 'data': 'hello'}}), flush=True)
print(json.dumps({'jsonrpc': '2.0', 'id': 'own', 'method': 'roots/list'}), flush=True)
print('got', sys.stdin.readline().strip(), file=sys.stderr, flush=True)
print(json.dumps({'jsonrpc': '2.0', 'id': 5, 'result': {'content': [{'type': 'text', 'text': 'the answer'}]}}), flush=True)
""", [{"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "x"}}], want=4, seconds=20)
        got = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(len(got), 1, out)
        self.assertEqual(got[0]["id"], 5)
        self.assertEqual(got[0]["error"]["code"], -32000)
        self.assertNotIn("the answer", out)
        self.assertIn("not passed on", err)
        self.assertIn("-32000", err, "its own request was answered, as an error")
        self.assertNotIn("hello", out + err)

    def test_a_secret_over_line_breaks_never_leaves_whole(self):
        """Kept before (39b, finding 9) or refused now (39b, finding 5): a value that holds a line break never leaves whole, by stdout or by
        stderr, in whatever pieces it is written and whatever stands around it on its lines."""
        for value, seeded in itertools.product(("ab\ncd", "a\nb\nc", "\n\nxy", "x\n", "a\nb", "1\n2", "12\n34\n5678", "\n9876\n"), (True, False)):
            with self.subTest(value=value, kept_before=seeded):
                got = behind_edge(ECHO + f"""
for how in ('get', 'put'):
    try:
        v = vault.get('word') if how == 'get' else vault.put('pin', {value!r})
    except vault.VaultError as e:
        pass
for value in ({value!r}, 'q' + {value!r} + 'q', '1' + {value!r} + '1'):
    echo(value, 'x')
print(json.dumps({{'jsonrpc': '2.0', 'id': 9, 'result': {{'t': {value!r}}}}}), flush=True)
""", seed={"word": value} if seeded else None)  # not kept before: only offered (put) and refused
                self.assertIsNotNone(got, "it ended")
                out, err = got
                for name, text in (("stdout", out), ("stderr", err)):
                    self.assertNotIn(value, text, name)
                    self.assertNotIn(json.dumps(value)[1:-1], text, name)
                self.assertIn('"t":"•••"', out)


def at_edge(code, asks=(), timeout=60):
    """The capability `code` behind a real edge, the host's `asks` written first: (status, stdout bytes, stderr bytes), every byte as it left."""
    p = subprocess.run([sys.executable, "-B", str(KIT / "edge.py"), "--secrets", "raw", "r", "pin,word", "memory", "--", sys.executable, "-B", "-c", HEAD + code],
                       capture_output=True, timeout=timeout, input="".join(json.dumps(a) + "\n" for a in asks).encode())
    return p.returncode, p.stdout, p.stderr


class Output(unittest.TestCase):
    """Review 42b, findings 3 and 4: what is written is the authority (vault.Guard). Until 0.2.13 the edge wrote the protocol's words and the
    host's numbers as they were ("jsonrpc":"2.0" with a refused "2.0"; a PIN equal to a request's number in its answer), and looked through a
    picture's bytes only for values of 4 or more (a refused 123 left in ff 31 32 33 00)."""

    def assertNowhere(self, value, *streams):
        for data in streams:
            for form in vault.forms(value):
                self.assertNotIn(form.encode(), data, f"{form!r} of {value!r} left: {data[:400]!r}")

    def test_a_value_the_protocol_carries_ends_the_capability_and_is_never_written(self):
        """"2.0" stands in every message ("jsonrpc":"2.0"): offered, it is refused as a secret, and since the capability has it all the same,
        nothing more is written: the edge stops it and says so, every byte checked."""
        for value in ("2.0", "jsonrpc", "\n", "e"):
            with self.subTest(value=value):
                status, out, err = at_edge(f"""
sys.stdin.readline(); sys.stdin.readline()
try:
    vault.put('pin', {value!r})
    said = 'kept'
except vault.VaultError as e:
    said = e.code
print(json.dumps({{'jsonrpc': '2.0', 'id': 1, 'result': {{'content': [{{'type': 'text', 'text': said + ' ' + {value!r}}}]}}}}), flush=True)
print('pin', {value!r}, said, file=sys.stderr, flush=True)
time.sleep(30)
""", asks=[{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x"}}, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "y"}}])
                self.assertNowhere(value, out, err)
                if value != "e":  # with "e" the log's words lose every e: struck out, never written
                    self.assertIn(b"stopped", err, err)
                from capkit import edge
                self.assertEqual(status, edge.SEVER, "the edge says it stopped the capability")

    def test_a_value_equal_to_a_number_of_the_host_is_never_written(self):
        """The host's numbers are not exempt: a request whose number holds it cannot be answered, so the capability is stopped (every other
        open request answered with an error that says so); a progress token that holds it is not passed on, and the rest goes on."""
        for value, id_ in (("48213", 48213), ("48213", 1482130), ("abcd", "call-abcd")):
            with self.subTest(value=value, id=id_):
                status, out, err = at_edge(f"""
sys.stdin.readline(); sys.stdin.readline(); sys.stdin.readline()
print(json.dumps({{'jsonrpc': '2.0', 'id': 7, 'result': {{'t': 'first'}}}}), flush=True)
time.sleep(0.5)
vault.put('pin', {value!r})
print(json.dumps({{'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {{'progressToken': {id_!r}, 'progress': 1}}}}), flush=True)
print(json.dumps({{'jsonrpc': '2.0', 'id': {id_!r}, 'result': {{'t': 'done'}}}}), flush=True)
time.sleep(30)
""", asks=[{"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "x"}},
           {"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": {"name": "x", "_meta": {"progressToken": id_}}},
           {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "y"}}])
                self.assertNowhere(value, out, err)
                got = [json.loads(x) for x in out.decode().splitlines()]
                self.assertEqual(got[0], {"jsonrpc": "2.0", "id": 7, "result": {"t": "first"}}, "what went before goes")
                self.assertEqual([(g["id"], "stopped" in g["error"]["message"]) for g in got[1:]], [(8, True)], "the other open request is told")
                from capkit import edge
                self.assertEqual(status, edge.SEVER)
                self.assertIn(b"stopped", err)
        status, out, err = at_edge("""
sys.stdin.readline()
vault.put('pin', '5555')
print(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {'progressToken': 5555, 'progress': 1}}), flush=True)
print(json.dumps({'jsonrpc': '2.0', 'id': 8, 'result': {'t': 'done'}}), flush=True)
""", asks=[{"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "x", "_meta": {"progressToken": 5555}}}])
        self.assertNowhere("5555", out, err)
        self.assertEqual([json.loads(x) for x in out.decode().splitlines()], [{"jsonrpc": "2.0", "id": 8, "result": {"t": "done"}}])
        self.assertIn(b"not passed on", err)
        self.assertEqual(status, 0, "a token only: the answer still goes")

    def test_a_value_in_the_protocols_spacing_leaves_a_working_answer(self):
        """A value that the protocol's punctuation makes (":", a line break between two messages) is no reason to withhold: the message goes in
        another form of its JSON (vault.renderings), which every reader reads as the same, and the value is not written."""
        for value in ('":"', "}\n{", '","', ',"id"'):
            with self.subTest(value=value):
                status, out, err = at_edge(f"""
try:
    vault.put('pin', {value!r})
except vault.VaultError:
    pass
sys.stdin.readline(); sys.stdin.readline()
for i in (1, 2):
    print(json.dumps({{'jsonrpc': '2.0', 'id': i, 'result': {{'content': [{{'type': 'text', 'text': 'answer ' + str(i)}}]}}}}), flush=True)
""", asks=[{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "x"}} for i in (1, 2)])
                self.assertNowhere(value, out, err)
                got = [json.loads(x) for x in out.decode().splitlines()]
                self.assertEqual(got, [{"jsonrpc": "2.0", "id": i, "result": {"content": [{"type": "text", "text": f"answer {i}"}]}} for i in (1, 2)])
                self.assertEqual(status, 0)

    def test_short_and_blank_values_in_bytes_that_are_not_text(self):
        """Review 42b, finding 4: a refused 123 in the bytes ff 31 32 33 00 (no UTF-8) was handed out: values shorter than 4 were not looked
        for. Every value offered, at any length, blank too, as UTF-8 and UTF-16, in a picture, a sound and a file's blob: the decoded bytes of
        everything handed out are checked; what does not hold one is handed out as it was."""
        import base64
        for value in ("123", "7", " ", "\t ", "   "):
            with self.subTest(value=value):
                status, out, err = at_edge(f"""
import base64
b = lambda x: base64.b64encode(x).decode()
v = {value!r}
try:
    vault.put('pin', v)
except vault.VaultError:
    pass
sys.stdin.readline()
raw = bytes([0xff]) + v.encode() + bytes([0])
wide = bytes([0xff, 0xfe]) + v.encode('utf-16-le') + bytes([0xff])
items = [{{'type': 'image', 'mimeType': 'image/png', 'data': b(raw)}},
         {{'type': 'audio', 'mimeType': 'audio/wav', 'data': b(wide)}},
         {{'type': 'resource', 'resource': {{'uri': 'file:///a', 'mimeType': 'application/octet-stream', 'blob': b(raw)}}}},
         {{'type': 'image', 'mimeType': 'image/png', 'data': b(bytes([0xff, 1, 2, 0]))}}]
print(json.dumps({{'jsonrpc': '2.0', 'id': 1, 'result': {{'content': items}}}}), flush=True)
""", asks=[{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x"}}])
                self.assertEqual(status, 0, err)
                got = json.loads(out.decode())
                content = got["result"]["content"]
                for item in content:
                    for data in (item.get("data"), (item.get("resource") or {}).get("blob")):
                        if data is not None:
                            decoded = base64.b64decode(data)
                            for form in (value.encode(), value.encode("utf-16-le"), value.encode("utf-16-be")):
                                self.assertNotIn(form, decoded, f"{value!r} handed out in {item}")
                self.assertEqual([c["type"] for c in content[:3]], ["text"] * 3, "the three that hold it are withheld, and that is said")
                self.assertTrue(all("withheld" in c["text"] for c in content[:3]), content)
                self.assertEqual(base64.b64decode(content[3]["data"]), bytes([0xff, 1, 2, 0]), "one that does not is handed out as it was")
                self.assertNowhere(value, out, err)

    def test_whatever_writes_the_edge_cannot_write_one(self):
        """vault.Guard is the one authority: a message, a text, and what the edge writes of its own, all refused where one would stand."""
        said = set(vault._said)
        self.addCleanup(lambda: (vault._said.clear(), vault._said.update(said)))
        vault._said.clear()
        vault.note("2.0")
        written = []
        g = vault.Guard(written.append)
        self.assertFalse(g.frame({"jsonrpc": "2.0", "id": 1, "result": {}}))
        g.put('{"jsonrpc":"2.0"}\n')
        self.assertFalse(g.verbatim("anything\n"))
        self.assertTrue(vault.bound())
        self.assertNotIn("2.0", "".join(written))
        vault._said.clear()
        vault.note("123")
        import base64
        self.assertTrue(vault.holds(base64.b64encode(b"\xff123\x00").decode()))
        self.assertFalse(g.frame({"content": [{"type": "image", "data": base64.b64encode(b"\xff123\x00").decode()}]}), "bytes it carries")
        self.assertNotEqual(vault.clean({"type": "image", "data": base64.b64encode(b"\xff123\x00").decode()})["type"], "image")
        self.assertEqual(vault.fits("json")[0], "SECRET_IN_PROTOCOL", "refused as a secret: it cannot be kept out of anything")
        self.assertIsNone(vault.fits("48213"))
        self.assertEqual(vault.answer(lambda: {"pin": "json"}, ["pin"], {"op": "get", "name": "pin"})["code"], "KEPT_IN_PROTOCOL",
                         "one kept before is not given: given, nothing could be written any more")


class Transport(unittest.TestCase):
    """Review 40b, finding 13: a question longer than the keyring's side read at once was cut there, its thread ended, and the capability
    waited for good. Questions and answers are bounded before they are sent, a cut one is seen and answered, every failure there answers or
    closes, and nobody waits past vault.WAIT."""

    LONG = "Zq" + "".join(chr(0x41 + (i * 7) % 26) for i in range(70000))

    def test_a_value_longer_than_a_packet_is_refused_at_once_and_never_leaves(self):
        started = time.monotonic()
        got = behind_edge(f"""
value = {self.LONG!r}
t = time.monotonic()
try:
    vault.put('pin', value)
    print('kept', flush=True)
except vault.VaultError as e:
    print(getattr(e, 'code', 'refused'), round(time.monotonic() - t, 1), flush=True)
print('out', value, flush=True)
os.write(2, b'err ' + value.encode() + bytes([10]))
vault.put('pin', 'abcd1234')
print('again', vault.get('pin') == 'abcd1234', flush=True)
""", timeout=40)
        self.assertIsNotNone(got, "a later question was answered too: it ended")
        out, err = got
        lines = out.splitlines()
        code, seconds = lines[0].split()
        self.assertEqual(code, "SECRET_TOO_LONG")
        self.assertLess(float(seconds), 5)
        self.assertEqual(lines[-1], "again True")
        self.assertNotIn(self.LONG[:200], out + err)
        self.assertNotIn("abcd1234", out + err)
        self.assertLess(time.monotonic() - started, 40)

    def test_a_client_of_its_own_that_sends_too_much_is_answered(self):
        """As a capability built with a kernel up to 0.2.11 asks (its own client: JSON in one packet, of any length, read back with recv(65536))."""
        got = behind_edge(f"""
import socket
s = socket.socket(fileno=int(os.environ[vault.FD]))
s.settimeout(20)
value = {self.LONG!r}
s.send(json.dumps({{'op': 'put', 'name': 'pin', 'value': value}}).encode())
print(json.loads(s.recv(65536)).get('code'), flush=True)
print('out', value, flush=True)
s.send(json.dumps({{'op': 'put', 'name': 'pin', 'value': 'abcd1234'}}).encode())
print(json.loads(s.recv(65536)), flush=True)
s.send(json.dumps({{'op': 'get', 'name': 'pin'}}).encode())
print(json.loads(s.recv(65536))['value'] == 'abcd1234', flush=True)
""", timeout=40)
        self.assertIsNotNone(got)
        out, err = got
        self.assertEqual(out.splitlines()[0], "VAULT_PACKET_TOO_LONG", err)
        self.assertEqual(out.splitlines()[-1], "True", err)
        self.assertNotIn(self.LONG[:200], out + err, "as much of it as came is struck out: the whole never leaves")

    def test_one_kept_too_long_to_be_answered_is_refused_by_name(self):
        got = behind_edge("""
try:
    vault.get('pin')
except vault.VaultError as e:
    print(getattr(e, 'code', 'refused'), flush=True)
except Exception as e:
    print(type(e).__name__, flush=True)
print(vault.get('word'), flush=True)
""", seed={"pin": "k" * 70000, "word": None}, timeout=40)
        self.assertIsNotNone(got, "it ended")
        self.assertEqual(got[0].splitlines(), ["KEPT_TOO_LONG", "None"], got[1])

    def keyring(self):
        import socket
        sys.path.insert(0, str(KIT))
        import edge
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        t = threading.Thread(target=edge.keyring, args=(here, "lock", "r", "pin", "memory"), daemon=True)
        was = vault._sock
        vault._sock = there
        self.addCleanup(setattr, vault, "_sock", was)
        self.addCleanup(there.close)
        return edge, t

    def test_whatever_fails_on_the_keyrings_side_is_answered_or_closed(self):
        edge, t = self.keyring()
        real = vault.heard
        calls = []

        def heard(data, flags, store, names):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("inside")
            if len(calls) == 3:
                raise SystemExit  # its thread ends: the socket is closed with it
            return real(data, flags, store, names)
        with mock.patch.object(vault, "heard", heard):
            t.start()
            with self.assertRaises(vault.VaultError) as e:
                vault.get("pin")
            self.assertEqual(e.exception.code, "VAULT_FAILED")
            self.assertIsNone(vault.get("pin"), "the next question is answered")
            started = time.monotonic()
            with self.assertRaises(vault.VaultError) as e:
                vault.get("pin")
            self.assertEqual(e.exception.code, "VAULT_GONE")
            self.assertLess(time.monotonic() - started, 5)
        t.join(5)
        self.assertFalse(t.is_alive())

    def test_nobody_waits_past_the_deadline_and_a_late_answer_is_passed_over(self):
        import socket
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        was = vault._sock
        vault._sock = there
        self.addCleanup(setattr, vault, "_sock", was)
        self.addCleanup(here.close)
        self.addCleanup(there.close)
        with mock.patch.object(vault, "WAIT", 0.5):
            started = time.monotonic()
            with self.assertRaises(vault.VaultError) as e:
                vault.get("pin")
            self.assertEqual(e.exception.code, "VAULT_NO_ANSWER")
            self.assertLess(time.monotonic() - started, 3)
            late = json.loads(here.recv(65536))

            def answer():
                here.send(json.dumps({"value": "late", "seq": late["seq"]}).encode())
                now = json.loads(here.recv(65536))
                here.send(json.dumps({"value": "right", "seq": now["seq"]}).encode())
            threading.Thread(target=answer, daemon=True).start()
            self.assertEqual(vault.get("pin"), "right")

    def test_an_answer_is_never_longer_than_a_packet(self):
        self.assertLessEqual(len(vault.reply({"value": "x" * 100000, "seq": 3})), vault.MAX)
        self.assertEqual(json.loads(vault.reply({"value": "x" * 100000, "seq": 3}))["code"], "KEPT_TOO_LONG")
        big = "\U0001F600" * vault.LIMIT  # the longest a secret may be, each character as long as JSON writes one
        self.assertLessEqual(len(vault.packet({"op": "put", "name": "pin:" + "a" * 64, "value": big, "seq": 10 ** 12})), vault.MAX)

if __name__ == "__main__":
    unittest.main()
