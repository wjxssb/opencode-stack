"""Unit tests for oc_try. Everything runs in a temp directory against a fake live API; nothing live is touched.

    python3 -B -m unittest -q
"""
import argparse
import contextlib
import http.server
import importlib.util
import io
import json
import os
import pwd
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse

import oc_try

SAMPLE = """{
  // top comment
  "model": "a // not a comment", /* block, with a comma */
  "providers": { "x": { "key": "SECRET-VALUE" } },
  "plugins": [
    { "package": "ONE" },
    {
      "package": "TWO", // keep this note
      "options": { "list": [1, 2,], }
    },
  ],
  "mcp": { "servers": { "web": { "type": "local", "command": ["x"] } } },
}
"""

STUB = """#!%s
import http.server, json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
b = json.load(open(os.path.join(here, "behavior.json")))
cfg = json.load(open(os.path.join(os.environ["OPENCODE_CONFIG_DIR"], "opencode.json")))
json.dump({"env": dict(os.environ), "config": cfg, "argv": sys.argv[1:]}, open(os.path.join(here, "seen.json"), "w"))
plugins = [{"id": "opencode.agent", "source": {"type": "builtin"}, "features": {}, "state": {"status": "active"}}]
for e in cfg["plugins"]:
    if b.get("fail"):  # the real server lists a plugin that failed to load by its directory, without an id
        plugins.append({"source": {"type": "local", "path": e["package"]}, "state": {"status": "failed", "error": "boom"}})
    else:
        plugins.append({"id": "cand", "source": {"type": "local", "path": e["package"] + "/index.mjs"},
                        "state": {"status": "active"}})
catalog_bad = list(b.get("catalog_bad", []))
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/api/info": body = {"version": "stub"}
        elif self.path == "/api/plugin": body = {"location": {}, "data": plugins}
        elif self.path == "/api/experimental/runtime/catalog" and "tools" in b:
            bad = catalog_bad.pop(0) if catalog_bad else None  # the first answers can be made useless
            if bad == "error":
                self.send_response(500); self.end_headers(); return
            body = {"locations": [{} if bad else {"registeredTools": [{"kind": "tool", "name": n} for n in b["tools"]]}]}
        else:
            self.send_response(404); self.end_headers(); return
        raw = json.dumps(body).encode()
        self.send_response(200); self.send_header("content-length", str(len(raw))); self.end_headers()
        self.wfile.write(raw)
server = http.server.HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H)
print("server listening on http://127.0.0.1:%%d" %% server.server_port, flush=True)
print("server password stub-pw", flush=True)
for line in b.get("log", []): print(line, flush=True)
server.serve_forever()
""" % sys.executable


SESSIONS_STUB = """#!%s
import http.server, json, os, sqlite3, sys
here = os.path.dirname(os.path.abspath(__file__))
b = json.load(open(os.path.join(here, "behavior.json")))
db = sqlite3.connect(os.environ["OPENCODE_DB"], isolation_level=None)
if not db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
    for sql in b["first"]: db.execute(sql)
    for i, _ in b["changes"]: db.execute("INSERT INTO migration VALUES (?, 1)", (i,))
done = {i for i, in db.execute("SELECT id FROM migration")}
for i, sql in b["changes"]:
    if i not in done:
        db.execute(sql); db.execute("INSERT INTO migration VALUES (?, 1)", (i,))
if b.get("needs"): db.execute(b["needs"])
json.dump([list(r) for r in db.execute("SELECT * FROM session_v2")], open(os.path.join(here, "seen.json"), "w"))
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def answer(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200); self.send_header("content-length", str(len(raw))); self.end_headers()
        self.wfile.write(raw)
    def do_GET(self):
        at = self.path.split("/")
        if self.path == "/api/info": self.answer({"version": "stub"})
        elif self.path == "/api/plugin": self.answer({"data": []})
        elif at[-1] == "message": self.answer({"data": [{"id": str(i), "type": "synthetic", "text": json.loads(d).get("text")} for i, d in db.execute("SELECT id, data FROM session_message WHERE session_id = ?", (at[3],))]})
        elif at[2] == "session": self.answer({"data": dict(zip(("id", "title"), db.execute("SELECT id, title FROM session_v2 WHERE id = ?", (at[3],)).fetchone()))})
        else: self.answer({"locations": []})
    def do_POST(self):
        try: self.posted()
        except sqlite3.Error as e:  # as OpenCode does it: an empty answer, and why is in the log
            print('level=INFO cause="SQLiteError: %%s\\\\n    at prepare (unknown)" role=server http.method=POST http.status=500' %% e, flush=True)
            self.send_response(500); self.send_header("content-length", "0"); self.end_headers()
    def posted(self):
        said = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.path.endswith("/synthetic"):
            db.execute("INSERT INTO session_message (session_id, data) VALUES (?, ?)", (self.path.split("/")[3], json.dumps({"text": said["text"]}))); self.answer({"data": {}})
        else:
            s = "ses_%%d" %% db.execute("SELECT count(*) FROM session_v2").fetchone()[0]
            db.execute("INSERT INTO session_v2 (id, title, directory) VALUES (?, ?, ?)", (s, "a title", said["location"]["directory"])); self.answer({"data": {"id": s}})
server = http.server.HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H)
print("server listening on http://127.0.0.1:%%d" %% server.server_port, flush=True)
print("server password stub-pw", flush=True)
server.serve_forever()
""" % sys.executable


class JsoncTest(unittest.TestCase):
    text = SAMPLE.replace("ONE", "/p/one").replace("TWO", "/p/two")

    def test_parse_comments_trailing_commas_and_slashes_in_strings(self):
        doc = oc_try.parse_jsonc(self.text)
        self.assertEqual(doc["model"], "a // not a comment")
        self.assertEqual(doc["plugins"], [{"package": "/p/one"}, {"package": "/p/two", "options": {"list": [1, 2]}}])
        self.assertEqual(oc_try.parse_jsonc('{"a": "/* x */", "b": "q\\"//", /* c */ "c": [1, /* d */ 2 , ] , }'),
                         {"a": "/* x */", "b": 'q"//', "c": [1, 2]})

    def test_parse_refuses_broken_text(self):
        for bad in ('{"a": 1', '{"a": "x}', '{"a": 1 /* open', '{"a" 1}', '{,}', ""):
            with self.assertRaises(oc_try.Refuse, msg=bad):
                oc_try.parse_jsonc(bad)

    def test_add_keeps_every_other_byte(self):
        out = oc_try.edit_plugins(self.text, add="/p/three")
        self.assertEqual(out, self.text.replace('    },\n  ],', '    },\n    { "package": "/p/three" },\n  ],'))
        self.assertEqual(oc_try.edit_plugins(out, remove="/p/three"), self.text)

    def test_replace_changes_only_the_path(self):
        out = oc_try.edit_plugins(self.text, replace=("/p/two", "/p/two-b"))
        self.assertEqual(out, self.text.replace('"/p/two"', '"/p/two-b"'))
        self.assertEqual(oc_try.parse_jsonc(out)["plugins"][1]["options"], {"list": [1, 2]})

    def test_remove_takes_only_that_element(self):
        self.assertEqual(oc_try.edit_plugins(self.text, remove="/p/one"),
                         self.text.replace('    { "package": "/p/one" },\n', ""))
        out = oc_try.edit_plugins(self.text, remove="/p/two")
        self.assertEqual(out, self.text[:self.text.index("    {\n")] + self.text[self.text.index("  ],"):])
        self.assertIn("// top comment", out)

    def test_edits_without_trailing_comma_and_on_one_line(self):
        multi = '{"plugins": [\n  "/a",\n  "/b" // last\n], "x": 1}'
        self.assertEqual(oc_try.edit_plugins(multi, add="/c"),
                         '{"plugins": [\n  "/a",\n  "/b", // last\n  { "package": "/c" }\n], "x": 1}')
        self.assertEqual(oc_try.edit_plugins('{"plugins": [\n  "/a",\n  "/b"\n]}', remove="/b"), '{"plugins": [\n  "/a"\n]}')
        one = '{"plugins": ["/a", "/b"], "x": [1]}'
        self.assertEqual(oc_try.edit_plugins(one, add="/c"), '{"plugins": ["/a", "/b", { "package": "/c" }], "x": [1]}')
        self.assertEqual(oc_try.edit_plugins(one, remove="/a"), '{"plugins": ["/b"], "x": [1]}')
        self.assertEqual(oc_try.edit_plugins(one, remove="/b"), '{"plugins": ["/a"], "x": [1]}')
        self.assertEqual(oc_try.edit_plugins(one, replace=("/a", "/z")), '{"plugins": ["/z", "/b"], "x": [1]}')
        self.assertEqual(oc_try.edit_plugins('{"plugins": []}', add="/c"), '{"plugins": [{ "package": "/c" }]}')

    def test_refusals(self):
        twice = '{"plugins": ["/a", {"package": "/a"}]}'
        cases = [
            (self.text, dict(replace=("/p/missing", "/p/new"))),  # OLD missing
            (twice, dict(replace=("/a", "/b"))),                  # OLD twice
            (twice, dict(remove="/a")),
            (self.text, dict(remove="/p/missing")),
            (self.text, dict(add="/p/one")),                      # DIR already present
            (self.text, dict(replace=("/p/one", "/p/two"))),      # NEW already present
            (self.text[:-3], dict(add="/p/three")),               # unparsable file
            ('{"plugins": "x"}', dict(add="/p/three")),
            ('{"other": 1}', dict(add="/p/three")),               # no plugins array to edit
            ('{"plugins": ["/a" /* note */, "/b" /* gap */\n , "/c"], "plugins": []}', dict(add="/d")),
            ('{"plugins": ["/a", /* about b */ "/b"]}', dict(remove="/b")),  # comment between comma and entry
        ]
        for text, kw in cases:
            with self.assertRaises(oc_try.Refuse, msg=kw):
                oc_try.edit_plugins(text, **kw)

    def test_shape_problems(self):
        ok = {"plugins": ["npm-thing", {"package": "/", "options": {}}], "mcp": {"servers": {
            "a": {"type": "local", "command": ["x"]}, "b": {"type": "remote", "url": "http://x"}}}}
        self.assertEqual(oc_try.shape_problems(ok), ([], []))
        bad = {"plugins": [{"pkg": "/x"}, {"package": "/no/such/dir"}, 3], "mcp": {"servers": {"a": {"type": "local"}}}}
        problems, missing = oc_try.shape_problems(bad)
        self.assertEqual(missing, ["/no/such/dir"])
        self.assertEqual(len(problems), 4)
        self.assertTrue(oc_try.shape_problems({"plugins": {}, "mcp": []})[0])


class FakeLive:
    """A stand-in for the live service: it "watches" the config files and reports what it would load.

    Like the real server it answers per location: the global config counts everywhere, a project's config only
    for requests that name that project (location[directory] query or x-opencode-directory header).
    """

    def __init__(self, config):
        self.config, self.failed, self.mcp, self.drop = config, set(), {"web": "connected", "gimp": "connected"}, {}
        self.rules, self.turns, self.starts = [{"action": "*", "resource": "*", "effect": "allow"}], [], {}  # agent build; sessions; {server: what it becomes}
        self.agent_there = lambda: True
        self.projects, self.locations = {}, []  # {project directory: its config file}, location of each request
        self.auth = "Basic b3BlbmNvZGU6cHc="  # opencode:pw
        self.requests, self.active, self.about, self.posts, self.shut = 0, {}, {}, [], 0  # sessions at work, what is known of one, messages put into sessions, how many more are refused
        live = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                session = self.path.split("/")[3]
                code = 401 if self.headers.get("authorization") != live.auth else 404 if session == "ses_gone" else 503 if live.shut else 409 if any(
                    x["id"] == body["id"] for x in live.posts) else 200
                live.shut = max(0, live.shut - (code == 503))
                if code == 200:
                    live.posts.append(dict(body, session=session, path=self.path))
                self.send_response(code)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def do_GET(self):
                live.requests += 1
                url = urllib.parse.urlsplit(self.path)
                header = self.headers.get("x-opencode-directory")
                location = (urllib.parse.parse_qs(url.query).get("location[directory]") or
                            [urllib.parse.unquote(header) if header else None])[0]
                live.locations.append(location)
                data = {"/api/plugin": live.plugins, "/api/mcp": live.servers, "/api/session": lambda _: live.turns, "/api/info": lambda _: {"version": "fake"},
                        "/api/session/active": lambda _: live.active, **{"/api/session/" + s: lambda _, s=s: dict({"id": s}, **live.about.get(s, {})) for s in ("ses_1", "ses_a")},
                        "/api/agent": lambda _: [{"id": "build", "permissions": live.rules_now()}] if live.agent_there() else []}.get(url.path)
                if self.headers.get("authorization") != live.auth or data is None:
                    self.send_response(401 if data else 404)
                    self.end_headers()
                    return
                raw = json.dumps({"location": {"directory": location or "/"}, "data": data(location)}).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def dirs(self, location=None):
        found = []
        for path in [self.config] + ([self.projects[location]] if location in self.projects else []):
            try:
                with open(path, encoding="utf-8") as f:
                    found += [oc_try.pkg(e) for e in oc_try.parse_jsonc(f.read()).get("plugins", [])]
            except (OSError, oc_try.Refuse):
                pass
        return found

    def plugins(self, location=None):
        out = [{"id": "opencode.agent", "source": {"type": "builtin"}, "state": {"status": "active"}}]
        for d in self.dirs(location):
            if d in self.failed:  # as the real server lists it: by directory, without an id
                out.append({"source": {"type": "local", "path": d}, "state": {"status": "failed", "error": "import threw"}})
            else:
                out.append({"id": os.path.basename(d), "source": {"type": "local", "path": d + "/server.js"},
                            "state": {"status": "active"}})
        return out

    def doc(self):
        with contextlib.suppress(OSError, oc_try.Refuse):
            with open(self.config, encoding="utf-8") as f:
                return oc_try.parse_jsonc(f.read())
        return {}

    def rules_now(self):
        return self.rules + self.doc().get("agents", {}).get("build", {}).get("permissions", [])

    def servers(self, location=None):
        gone = {name for d, name in self.drop.items() if d in self.dirs(location)}
        added = {n: self.starts.get(n, "connected") for n in self.doc().get("mcp", {}).get("servers", {}) if n not in self.mcp}
        return [{"name": n, "status": {"status": s}} for n, s in {**self.mcp, **added}.items() if n not in gone]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="oc-try-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dirs = {}
        for name in ("one", "two", "three"):
            self.dirs[name] = os.path.join(self.tmp, "plugins", name)
            os.makedirs(self.dirs[name])
        self.original = SAMPLE.replace("ONE", self.dirs["one"]).replace("TWO", self.dirs["two"])
        self.config = os.path.join(self.tmp, "live", "opencode.jsonc")
        os.makedirs(os.path.dirname(self.config))
        self.write(self.original)
        os.chmod(self.config, 0o600)
        self.state = os.path.join(self.tmp, "state")
        self.live = FakeLive(self.config)
        self.addCleanup(self.live.server.server_close)
        self.addCleanup(self.live.server.shutdown)
        saved = {k: getattr(oc_try, k) for k in ("DEFAULT_LIVE", "DEFAULT_STATE", "SERVICE_FILE", "LAUNCHER",
                                                 "GLOBAL_CONFIG_DIR", "RUNTIME_LINK", "SESSIONS", "UNIT_DIR", "NET", "HOME")}
        for k in saved:  # a test that forgets a flag must still not reach anything real
            setattr(oc_try, k, os.path.join(self.tmp, "unset", k))
        oc_try.GLOBAL_CONFIG_DIR = os.path.dirname(self.config)  # self.config plays the global config
        self.target = self.config  # the config file the commands are pointed at
        self.addCleanup(lambda: [setattr(oc_try, k, v) for k, v in saved.items()])
        env = {"OC_TRY_API_PASSWORD": "pw", "OC_TRY_GUARD": "inprocess"}
        old_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v) for k, v in old_env.items()])
        self.addCleanup(self.release_guards)

    def write(self, text, path=None):
        with open(path or self.config, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path=None):
        with open(path or self.config, encoding="utf-8") as f:
            return f.read()

    def release_guards(self):
        for name in os.listdir(self.state) if os.path.isdir(self.state) else []:  # guards still waiting stop here
            if os.path.isdir(os.path.join(self.state, name)):
                open(os.path.join(self.state, name, "kept"), "w").close()
        self.join_guards()

    def join_guards(self):
        while oc_try.GUARD_THREADS:
            oc_try.GUARD_THREADS.pop().join(20)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = oc_try.main(list(argv) + ["--live-config", self.target, "--state-dir", self.state, "--api", self.live.url])
        self.assertNotIn("SECRET-VALUE", out.getvalue())
        return code, json.loads(out.getvalue())

    def apply(self, *argv, confirm=30, check=False, settle=0):
        return self.run_cli("apply", *argv, *([] if check else ["--no-check"]), "--settle", str(settle),
                            "--watch-timeout", "1", "--confirm-within", str(confirm))

    def record(self, change_id):
        with open(os.path.join(self.state, change_id, "apply.json")) as f:
            return json.load(f)

    def plugin_dirs(self):
        return [oc_try.pkg(e) for e in oc_try.parse_jsonc(self.read())["plugins"]]


class ApplyTest(Base):
    def test_healthy_apply_then_keep(self):
        code, out = self.apply("--plugin-add", self.dirs["three"], confirm=2)
        self.assertEqual((code, out["ok"], out["state"]), (0, True, "applied"))
        self.assertEqual(self.plugin_dirs(), [self.dirs["one"], self.dirs["two"], self.dirs["three"]])
        self.assertIn("// keep this note", self.read())
        self.assertTrue(out["keep"].endswith("keep %s --state-dir %s" % (out["id"], self.state)))
        folder = os.path.join(self.state, out["id"])
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        for name in ("apply.json", "preimage"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(folder, name)).st_mode), 0o600)
        self.assertEqual(self.read(os.path.join(folder, "preimage")), self.original)
        rec = self.record(out["id"])
        self.assertEqual(rec["items"], [{"path": self.config, "kind": "file", "pre": oc_try.sha(self.original.encode()),
                                         "post": oc_try.sha(self.read().encode()), "mode": "0600"}])
        self.assertEqual((rec["pid"], rec["api"]), (os.getpid(), self.live.url))
        self.assertEqual(rec["request"], {"op": "plugin-add", "dir": self.dirs["three"]})
        self.assertEqual(rec["before"]["mcp_connected"], ["gimp", "web"])
        self.assertNotIn("SECRET-VALUE", json.dumps(rec))
        code, kept = self.run_cli("keep", out["id"])
        self.assertEqual((code, kept["state"]), (0, "kept"))
        self.join_guards()
        time.sleep(max(0.0, rec["deadline"] - time.time()) + 0.1)
        self.assertIn(self.dirs["three"], self.plugin_dirs())
        code, status = self.run_cli("status")
        self.assertEqual([(c["id"], c["state"]) for c in status["changes"]], [(out["id"], "kept")])
        self.assertEqual(self.record(out["id"])["events"][-1]["outcome"], "kept, nothing done")

    def test_plugin_that_fails_is_put_back_at_once(self):
        self.live.failed.add(self.dirs["three"])
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["ok"], out["state"], out["put_back"]), (1, False, "reverted", "reverted"))
        self.assertIn("import threw", out["problems"][0])
        self.assertEqual(self.read(), self.original)
        self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), 0o600)
        self.assertEqual(self.record(out["id"])["state"], "reverted")

    def test_lost_mcp_server_is_put_back(self):
        self.live.drop[self.dirs["three"]] = "web"
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["state"]), (1, "reverted"))
        self.assertEqual(out["problems"], ["MCP server web was connected and is now gone"])
        self.assertEqual(self.read(), self.original)

    def test_plugin_that_never_loads_is_put_back(self):
        self.live.config = os.path.join(self.tmp, "unwatched")  # the "watcher" never sees the change
        self.write(self.original, self.live.config)
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["state"]), (1, "reverted"))
        self.assertEqual(out["problems"], ["plugin %s is not loaded" % self.dirs["three"]])
        self.assertEqual(self.read(), self.original)

    def test_only_a_plugin_that_was_active_counts_as_lost(self):
        self.live.failed.add(self.dirs["one"])  # failed before the change: not caused by it
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual(code, 0)
        self.run_cli("back", out["id"])
        self.live.failed.clear()
        real = self.live.plugins  # now "one" vanishes as soon as "three" is configured
        self.live.plugins = lambda where=None: [p for p in real(where) if self.dirs["three"] not in self.live.dirs()
                                     or not p["source"].get("path", "").startswith(self.dirs["one"])]
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["state"]), (1, "reverted"))
        self.assertEqual(out["problems"], ["plugin %s/server.js was active and is now missing" % self.dirs["one"]])
        self.assertEqual(self.read(), self.original)

    def test_no_keep_before_the_deadline_guard_puts_back(self):
        code, out = self.apply("--plugin-add", self.dirs["three"], confirm=1)
        self.assertEqual(code, 0)
        self.assertIn(self.dirs["three"], self.plugin_dirs())
        self.join_guards()
        self.assertEqual(self.read(), self.original)
        rec = self.record(out["id"])
        self.assertEqual(rec["state"], "reverted")
        self.assertEqual({k: rec["events"][-1][k] for k in ("by", "outcome")}, {"by": "guard", "outcome": "reverted"})
        code, refused = self.run_cli("keep", out["id"])
        self.assertEqual((code, refused["ok"]), (2, False))

    def test_deadline_passing_during_the_live_check_is_not_reported_as_applied(self):
        candidate = os.path.join(self.tmp, "candidate.jsonc")  # a model-only change: the inventories stay the same
        self.write(self.original.replace("a // not a comment", "b // not a comment"), candidate)
        code, out = self.apply("--config", candidate, confirm=0.5, settle=1.5)
        self.assertEqual((code, out["ok"], out["state"]), (1, False, "reverted"), out)
        self.assertIn("guard", out["problems"][0])
        self.assertIn("deadline", out["problems"][0])
        self.assertNotIn("keep", out)
        self.assertEqual(self.read(), self.original)
        self.assertEqual(self.record(out["id"])["state"], "reverted")

    def test_file_changed_by_someone_else_during_the_live_check(self):
        real = oc_try.watch  # the edit keeps the new plugin, so the live check itself still passes
        self.addCleanup(setattr, oc_try, "watch", real)
        oc_try.watch = lambda *a: self.write(self.read().replace("// top comment", "// edited meanwhile")) or real(*a)
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["ok"], out["state"]), (1, False, "conflict"), out)
        self.assertIn("someone else", out["problems"][0])
        self.assertNotIn("keep", out)
        self.assertIn("// edited meanwhile", self.read())
        self.assertIn(self.dirs["three"], self.plugin_dirs())
        self.assertEqual(self.record(out["id"])["state"], "conflict")

    def test_keep_during_the_live_check_is_reported_as_kept(self):
        real, ids = oc_try.watch, lambda: [n for n in os.listdir(self.state) if n != "lock"]
        self.addCleanup(setattr, oc_try, "watch", real)

        def keep_then_watch(*a):
            with contextlib.redirect_stdout(io.StringIO()):
                oc_try.main(["keep", ids()[0], "--state-dir", self.state])
            return real(*a)
        oc_try.watch = keep_then_watch
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["ok"], out["state"]), (0, True, "kept"), out)
        self.assertEqual(out["guard"], {"how": "inprocess"})
        self.assertIn(self.dirs["three"], self.plugin_dirs())

    def test_put_back_refuses_when_the_file_changed(self):
        code, out = self.apply("--plugin-add", self.dirs["three"], confirm=1)
        self.assertEqual(code, 0)
        other = self.read().replace("// top comment", "// someone else edited this")
        self.write(other)
        self.join_guards()
        self.assertEqual(self.read(), other)
        self.assertEqual(self.record(out["id"])["state"], "conflict")
        code, back = self.run_cli("back", out["id"])
        self.assertEqual((code, back["ok"], back["put_back"]), (1, False, "conflict"))
        self.assertEqual(self.read(), other)
        code, status = self.run_cli("status", out["id"])
        self.assertEqual(status["changes"][0]["state"], "conflict")

    def test_back_works_for_a_kept_change(self):
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.run_cli("keep", out["id"])
        code, back = self.run_cli("back", out["id"])
        self.assertEqual((code, back["state"], back["put_back"]), (0, "reverted", "reverted"))
        self.assertEqual(self.read(), self.original)
        code, again = self.run_cli("back", out["id"])
        self.assertEqual((code, again["put_back"]), (0, "already"))

    def test_file_changed_between_read_and_write(self):
        other = self.original.replace("// top comment", "// edited while oc-try was working")
        real = oc_try.start_guard
        self.addCleanup(setattr, oc_try, "start_guard", real)
        oc_try.start_guard = lambda *a: self.write(other) or {"how": "test"}
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["ok"], out["state"]), (1, False, "conflict"))
        self.assertEqual(self.read(), other)
        with self.assertRaises(oc_try.Conflict):
            oc_try.guarded_write(self.config, oc_try.sha(self.original.encode()), b"{}")
        self.assertEqual(self.read(), other)

    def test_mode_is_kept(self):
        for mode in (0o600, 0o640):
            os.chmod(self.config, mode)
            code, out = self.apply("--plugin-add", self.dirs["three"])
            self.assertEqual(code, 0)
            self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), mode)
            self.run_cli("back", out["id"])
            self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), mode)
            self.assertEqual(self.read(), self.original)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.config)) if n != "opencode.jsonc"], [])

    def test_symlinked_config_edits_the_target(self):
        target = os.path.join(self.tmp, "elsewhere", "real.jsonc")
        os.makedirs(os.path.dirname(target))
        os.rename(self.config, target)
        os.symlink(target, self.config)
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual(code, 0)
        self.assertTrue(os.path.islink(self.config))
        self.assertEqual(out["live_config"], os.path.realpath(target))
        self.assertIn(self.dirs["three"], self.read(target))
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        self.run_cli("back", out["id"])
        self.assertTrue(os.path.islink(self.config))
        self.assertEqual(self.read(target), self.original)

    def test_second_apply_waits_for_the_first_to_be_settled(self):
        code, first = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual(code, 0)
        applied = self.read()
        code, out = self.apply("--plugin-remove", self.dirs["one"])
        self.assertEqual((code, out["ok"]), (2, False))
        self.assertIn(first["id"], out["refused"])
        self.assertEqual(self.read(), applied)

    def test_replace_and_remove(self):
        code, out = self.apply("--plugin-replace", self.dirs["two"], self.dirs["three"])
        self.assertEqual(code, 0)
        self.run_cli("keep", out["id"])
        self.assertEqual(self.plugin_dirs(), [self.dirs["one"], self.dirs["three"]])
        self.assertEqual(oc_try.parse_jsonc(self.read())["plugins"][1]["options"], {"list": [1, 2]})
        self.assertEqual(self.record(out["id"])["expect"], {"active": [self.dirs["three"]], "gone": [self.dirs["two"]],
                                                           "mcp_may_go": [], "connect": [], "agent": None})
        code, out = self.apply("--plugin-remove", self.dirs["one"])
        self.assertEqual(code, 0)
        self.assertEqual(self.plugin_dirs(), [self.dirs["three"]])

    def test_a_server_the_candidate_switches_off_is_not_a_lost_connection(self):
        candidate = os.path.join(self.tmp, "candidate.jsonc")
        entry = '"web": { "type": "local", "command": ["x"] }'
        self.assertIn(entry, self.original)
        self.write(oc_try.edit_plugins(self.original, add=self.dirs["three"]).replace(
            entry, '"web": { "type": "local", "command": ["x"], "disabled": true }'), candidate)
        self.live.drop[self.dirs["three"]] = "web"  # Core reports the disabled server as not connected
        code, out = self.apply("--config", candidate)
        self.assertEqual(code, 0, out)                 # before: put back with "web was connected and is now …"
        self.assertEqual(self.read(), self.read(candidate))
        self.assertEqual(self.record(out["id"])["expect"]["mcp_may_go"], ["web"])

    def test_config_file_candidate(self):
        candidate = os.path.join(self.tmp, "candidate.jsonc")
        self.write(oc_try.edit_plugins(self.original, add=self.dirs["three"]).replace(
            '"web": { "type": "local", "command": ["x"] }', ""), candidate)
        self.live.drop[self.dirs["three"]] = "web"  # the candidate removes web itself: not a loss
        code, out = self.apply("--config", candidate)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read(), self.read(candidate))
        self.assertEqual(self.record(out["id"])["expect"]["mcp_may_go"], ["web"])
        self.run_cli("keep", out["id"])
        applied = self.read()
        self.write(self.original[:-3], candidate)  # a candidate that does not parse
        code, out = self.apply("--config", candidate)
        self.assertEqual((code, out["ok"]), (2, False))
        self.assertEqual(self.read(), applied)

    def test_refusals_change_nothing(self):
        cases = [
            (["--plugin-add", self.dirs["one"]], 2),                        # already present
            (["--plugin-add", os.path.join(self.tmp, "nowhere")], 1),       # directory does not exist
            (["--plugin-remove", self.dirs["three"]], 2),                   # not present
            (["--plugin-replace", self.dirs["three"], self.dirs["one"]], 2),
        ]
        for argv, expected in cases:
            code, out = self.apply(*argv)
            self.assertEqual((code, out["ok"]), (expected, False), argv)
        self.write(self.original[:-3])
        broken = self.read()
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual(code, 2)
        self.assertEqual(self.read(), broken)
        self.assertFalse(os.path.exists(self.state))

    def test_live_api_down_or_wrong_password_refuses_before_any_change(self):
        os.environ["OC_TRY_API_PASSWORD"] = "wrong"
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["ok"]), (2, False))
        self.assertEqual(self.read(), self.original)
        self.assertFalse(os.path.exists(self.state))

    def test_detached_guard_process_puts_back(self):
        os.environ["OC_TRY_GUARD"] = "fork"
        code, out = self.apply("--plugin-add", self.dirs["three"], confirm=1)
        self.assertEqual((code, out["guard"]), (0, {"how": "fork"}))
        self.assertIn(self.dirs["three"], self.plugin_dirs())
        end = time.time() + 15
        while self.read() != self.original and time.time() < end:
            time.sleep(0.2)
        self.assertEqual(self.read(), self.original)
        while self.record(out["id"])["state"] != "reverted" and time.time() < end:
            time.sleep(0.2)
        self.assertEqual(self.record(out["id"])["events"][-1]["by"], "guard")


class MemberTest(unittest.TestCase):
    ENTRY = {"type": "local", "command": ["python3", "/x/y.py"]}

    def test_added_and_taken_out_again_is_the_same_text(self):
        for text in (SAMPLE, '{"a": 1, "mcp": {"servers": {"web": {"type": "remote", "url": "u"}}}}', '{\n  // note\n  "a": 1\n}\n', '{ "a": 1 }',
                     '{\n  "mcp": {\n    "servers": {\n      "web": {"type": "remote", "url": "u"}, // the web\n    },\n  },\n}\n'):
            out = oc_try.edit_member(text, ("mcp", "servers"), "notes", self.ENTRY)
            self.assertEqual(oc_try.parse_jsonc(out)["mcp"]["servers"]["notes"], self.ENTRY)
            again = oc_try.edit_member(out, ("mcp", "servers"), "notes", None)
            want = oc_try.parse_jsonc(text)
            want.setdefault("mcp", {}).setdefault("servers", {})
            self.assertEqual(oc_try.parse_jsonc(again), want)
            if "servers" in text:
                self.assertEqual(again, text)

    def test_each_member_can_go_and_be_replaced(self):
        text = '{\n  "one": {"a": 1}, // first\n  "two": [1, 2],\n  /* third */\n  "three": "x"\n}\n'
        for name in ("one", "two", "three"):
            want = oc_try.parse_jsonc(text)
            del want[name]
            out = oc_try.edit_member(text, (), name, None)
            self.assertEqual(oc_try.parse_jsonc(out), want)
            self.assertEqual(oc_try.edit_member(text, (), name, {"n": 1}).count("// first"), 1)
        self.assertIn("/* third */", oc_try.edit_member(text, (), "two", None))

    def test_refusals(self):
        for text, trail, name, value in (('{"a": 1, "a": 2}', (), "a", None), ('{"a": 1}', (), "b", None), ('{"mcp": 3}', ("mcp", "servers"), "x", {}),
                                         ("[]", (), "a", 1), ('{ /* only a comment */ }', (), "a", 1)):
            with self.assertRaises(oc_try.Refuse, msg=text):
                oc_try.edit_member(text, trail, name, value)


class ManyTest(Base):
    def test_a_plugin_and_a_server_are_one_change(self):
        code, out = self.apply("--plugin-add", self.dirs["three"], "--mcp-add", 'notes={"type":"local","command":["python3","/x.py"]}',
                               "--session", "ses_1", "--agent", "build", "--summary", "a notes tool")
        self.assertEqual((code, out["state"], [x["op"] for x in out["request"]["parts"]]), (0, "applied", ["plugin-add", "mcp-add"]))
        self.assertIn(self.dirs["three"], self.plugin_dirs())
        self.assertIn("notes", oc_try.parse_jsonc(self.read())["mcp"]["servers"])
        code, status = self.run_cli("status", "--session", "ses_1")
        self.assertEqual([(c["id"], c["summary"], c["state"]) for c in status["changes"]], [(out["id"], "a notes tool", "applied")])
        self.assertEqual(self.run_cli("status", "--session", "ses_2")[1]["changes"], [])
        code, kept = self.run_cli("keep", out["id"], "--saw", "the notes list on the agent's screen")
        self.assertEqual((code, self.record(out["id"])["events"][-1]["saw"]), (0, "the notes list on the agent's screen"))

    def test_a_server_that_does_not_start_is_put_back(self):
        self.live.starts["notes"] = "failed"
        code, out = self.apply("--mcp-add", 'notes={"type":"local","command":["false"]}')
        self.assertEqual((code, out["state"], out["problems"]), (1, "reverted", ["MCP server notes is failed"]))
        self.assertEqual(self.read(), self.original)
        self.live.starts["notes"] = "needs_auth"  # waits for the person's sign-in: there as far as it can be
        self.assertEqual(self.apply("--mcp-add", 'notes={"type":"remote","url":"https://x"}')[1]["state"], "applied")

    def test_what_locks_the_agent_out_is_put_back(self):
        candidate = os.path.join(self.tmp, "candidate.jsonc")
        doc = oc_try.parse_jsonc(self.original)
        doc["agents"] = {"build": {"permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}}
        self.write(json.dumps(doc), candidate)
        code, out = self.apply("--config", candidate, "--agent", "build")
        self.assertEqual((code, out["state"]), (1, "reverted"), out)
        self.assertIn("agent build may no longer use read, edit, shell, execute", out["problems"][0])
        self.assertEqual(self.read(), self.original)
        self.live.rules = [{"action": "edit", "resource": "*", "effect": "deny"}]  # what it could not do before is no loss
        doc["agents"]["build"]["permissions"] = [{"action": "edit", "resource": "*", "effect": "deny"}]
        self.write(json.dumps(doc), candidate)
        self.assertEqual(self.apply("--config", candidate, "--agent", "build")[1]["state"], "applied")

    def test_own_files(self):
        folder = os.path.dirname(self.config)
        source, agent = os.path.join(self.tmp, "new.md"), os.path.join(folder, "agents", "helper.md")
        self.write("---\nmode: subagent\n---\nhelp\n", source)
        code, out = self.apply("--file", "%s=%s" % (agent, source))
        self.assertEqual((code, out["state"], self.read(agent)), (0, "applied", self.read(source)), out)
        self.assertEqual(self.run_cli("back", out["id"])[1]["put_back"], "reverted")
        self.assertFalse(os.path.exists(agent))
        self.assertEqual(self.read(os.path.join(self.state, out["id"], "taken-out")), self.read(source))  # to be mended
        for path, why in ((os.path.join(folder, "secrets", "key"), "only the person"), (os.path.join(folder, "service.json"), "only the person"),
                          (os.path.join(folder, "ssh.json"), "only the person"), ("/etc/passwd", "not one of OpenCode's own files"),
                          (os.path.join(self.dirs["one"], "server.js"), "changed in a copy"), (self.config, "--config or the single edits")):
            code, out = self.apply("--file", "%s=%s" % (path, source))
            self.assertEqual((code, out["ok"]), (2, False), path)
            self.assertIn(why, out["refused"])
        units = lambda *names: [os.path.join(oc_try.UNIT_DIR, n) for n in names]
        for path in units("opencode.service", "opencode-watch.timer", "opencode.service.d/20-own.conf", "opencode-stack-heal.service.d/20-tend.conf"):
            self.assertEqual(oc_try.own_file(path, {}), path)
        for path in units("other.service", "other.service.d/opencode.conf", "opencode.service.wants/x.service", "opencode.service.d/a/b.conf"):
            self.assertRaises(oc_try.Refuse, oc_try.own_file, path, {})


class DryTest(Base):
    def test_nothing_is_written(self):
        code, out = self.apply("--plugin-add", self.dirs["three"], "--dry-run")
        self.assertEqual((code, out["dry_run"], out["restart"], out["files"]), (0, True, False, [self.config]))
        self.assertEqual((self.read(), os.path.exists(self.state)), (self.original, False))


class NoteTest(Base):
    """A change made by another tool."""

    def note(self, *files):
        code, out = self.run_cli("note", *[x for f in files for x in ("--file", f)], "--by", "edit", "--session", "ses_1", "--agent", "build")
        self.assertEqual((code, out["ok"]), (0, True), out)
        return out["id"]

    def adopt(self, change_id, confirm=30):
        return self.run_cli("adopt", change_id, "--settle", "0", "--watch-timeout", "1", "--confirm-within", str(confirm))

    def test_a_good_edit_is_on_trial(self):
        i = self.note(self.config)
        self.write(self.original.replace("a // not a comment", "b // not a comment"))
        code, out = self.adopt(i, confirm=1)
        self.assertEqual((code, out["state"], out["request"]), (0, "applied", {"op": "edit", "by": "edit"}), out)
        self.join_guards()
        self.assertEqual((self.read(), self.record(i)["state"]), (self.original, "reverted"))

    def test_an_unreadable_edit_goes_back_at_once(self):
        i = self.note(self.config)
        self.write(self.original[:-3])
        code, out = self.adopt(i)
        self.assertEqual((code, out["state"], self.read()), (1, "reverted", self.original))
        self.assertIn("not valid JSONC", out["problems"][0])
        self.assertEqual(self.read(os.path.join(self.state, i, "taken-out")), self.original[:-3])

    def test_an_edit_that_breaks_a_plugin_goes_back(self):
        i = self.note(self.config)
        self.live.failed.add(self.dirs["three"])
        self.write(oc_try.edit_plugins(self.original, add=self.dirs["three"]))
        code, out = self.adopt(i)
        self.assertEqual((code, out["state"], self.read()), (1, "reverted", self.original))
        self.assertIn("import threw", out["problems"][0])

    def test_a_command_that_may_change_any_of_them(self):
        folder = os.path.dirname(self.config)
        os.makedirs(os.path.join(folder, "agents"))
        oc_try.UNIT_DIR = os.path.join(self.tmp, "units")
        drop = os.path.join(oc_try.UNIT_DIR, oc_try.UNIT + ".d")
        os.makedirs(drop)
        a, b, new, gone = (os.path.join(folder, "agents", n) for n in ("a.md", "b.md", "new.md", "z.md"))
        for f in (a, b, gone, os.path.join(drop, "x.conf")):
            self.write("was " + f, f)
        i = self.run_cli("note", "--own", "--by", "shell", "--session", "ses_1")[1]["id"]
        self.write("changed", b)
        self.write("came", new)
        os.unlink(gone)
        code, out = self.adopt(i)
        self.assertEqual((code, out["state"], sorted(out["files"])), (0, "applied", sorted(map(os.path.realpath, (b, new, gone)))), out)
        self.assertEqual(sorted(n for n in os.listdir(os.path.join(self.state, i)) if n.startswith("preimage")), ["preimage", "preimage-1"])
        self.assertEqual(self.run_cli("back", i)[1]["put_back"], "reverted")
        self.assertEqual((self.read(b), self.read(gone), os.path.exists(new), self.read(a)), ("was " + b, "was " + gone, False, "was " + a))
        i = self.run_cli("note", "--own", "--by", "shell")[1]["id"]
        self.assertEqual(self.adopt(i)[1]["state"], "nothing changed")

    def test_the_same_file_again(self):
        first = self.note(self.config)
        self.write(self.original.replace("a // not", "b // not"))
        self.assertEqual(self.adopt(first)[0], 0)
        second = self.note(self.config)  # an edit goes on from the one before it, which was looked at
        self.assertEqual(self.record(first)["state"], "kept")
        self.write(self.original[:-3])
        self.assertEqual((self.adopt(second)[0], self.read()), (1, self.original.replace("a // not", "b // not")))
        trial = self.apply("--plugin-add", self.dirs["three"])[1]["id"]  # what waits for a look is decided on first
        code, out = self.run_cli("note", "--file", self.config, "--by", "edit")
        self.assertEqual((code, out["held_by"]), (2, trial), out)
        agent = os.path.join(os.path.dirname(self.config), "agents", "a.md")
        os.makedirs(os.path.dirname(agent))
        own = self.run_cli("note", "--own", "--by", "shell")  # a command may not touch it at all: that file is left to its own trial
        self.assertEqual(own[0], 2, own)  # nothing else is there yet
        self.write("a", agent)
        own = self.run_cli("note", "--own", "--by", "shell")[1]["id"]
        self.write("b", agent), self.write(self.read() + "\n")
        out = self.adopt(own)[1]
        self.assertEqual(out["files"], [os.path.realpath(agent)])

    def test_nothing_changed_and_no_other_files(self):
        i = self.note(self.config)
        self.assertEqual(self.adopt(i)[1]["state"], "nothing changed")
        self.assertFalse(os.path.exists(os.path.join(self.state, i)))
        self.assertEqual(self.run_cli("note", "--file", "/etc/hosts")[0], 2)


class ServiceBase(Base):
    """`boot`, `tend` and a new version, with a stand-in for systemd and for the service it runs."""

    def setUp(self):
        super().setUp()
        self.calls, self.restarts, self.busy, self.on_restart = [], 0, "", lambda: None
        self.state_of_unit, self.up = ("loaded", "inactive", "dead", ""), {"graphical-session.target"}
        folder = oc_try.RUNTIME_LINK = os.path.join(self.tmp, "share", "current")
        self.releases = {}
        for name in ("old", "new"):
            self.releases[name] = r = os.path.join(self.tmp, "share", "releases", name)
            for part in ("bin/opencode", "libexec/opencode"):
                os.makedirs(os.path.dirname(os.path.join(r, part)), exist_ok=True)
                self.write("x", os.path.join(r, part))
                os.chmod(os.path.join(r, part), 0o755)
        os.symlink(self.releases["old"], folder)
        oc_try.LAUNCHER = os.path.join(self.tmp, "bin", "opencode")
        os.makedirs(os.path.dirname(oc_try.LAUNCHER))
        os.symlink(os.path.join(self.releases["old"], "bin/opencode"), oc_try.LAUNCHER)
        for d in ("one", "two"):
            self.write("export default 1\n", os.path.join(self.dirs[d], "server.js"))
        self.svc = {"api": oc_try.Api(self.live.url, "pw"), "pid": 100, "unit": "opencode.service", "age": 5000}
        saved = {k: getattr(oc_try, k) for k in ("sc", "service", "answers", "runs_this", "unit_of", "RESTART_S")}
        self.addCleanup(lambda: [setattr(oc_try, k, v) for k, v in saved.items()])
        self.deaf, self.real_service, self.real_answers = False, oc_try.service, oc_try.answers
        oc_try.sc, oc_try.service, oc_try.RESTART_S = self.sc, lambda state_dir=None: self.svc and dict(self.svc), 3
        oc_try.answers = lambda s, timeout=20: bool(s["api"]) and not self.deaf
        oc_try.unit_of = lambda path: "opencode.service" if "self" not in path or self.inside else "ocsvc-update-1.service"
        oc_try.runs_this = lambda s, files: self.running == os.readlink(oc_try.RUNTIME_LINK)
        self.inside, self.running = True, self.releases["old"]

    def sc(self, *args, seconds=20):
        self.calls.append(args)
        if args[0] == "is-active":
            return "active" if args[1] in self.up else None
        if args[0] == "show" and args[3].startswith("LoadState"):
            return "\n".join("%s=%s" % x for x in zip(("LoadState", "ActiveState", "SubState", "WantedBy"), self.state_of_unit))
        if args[0] == "show":
            return str(self.restarts if "NRestarts" in args else self.svc["pid"] if self.svc else 0)
        if args[0] == "list-units":
            return self.busy
        if args[0] == "restart":
            self.svc = dict(self.svc or {"api": oc_try.Api(self.live.url, "pw"), "unit": "opencode.service"}, pid=(self.svc or {"pid": 100})["pid"] + 1, age=1)
            self.on_restart()
        return ""

    def boot(self, crash=False):
        self.restarts = self.restarts + 1 if crash else 0
        code, out = self.run_cli("boot")
        self.assertEqual(code, 0, out)
        return out

    def tend(self, *more):
        code, out = self.run_cli("tend", *more)
        self.assertEqual(code, 0, out)
        return out

    def prove(self):
        self.live.turns = [{"outcome": "succeeded", "time": {"idle": (time.time() + 60) * 1000}}]
        first = self.tend("--prove-after", "0")["learned"]
        return self.tend("--prove-after", "0")["learned"] or first


class TellTest(ServiceBase):
    """What becomes of a change reaches the session that made it, once."""

    def setUp(self):
        super().setUp()
        saved = {k: getattr(oc_try, k) for k in ("LOOK_S", "TELL_S")}
        self.addCleanup(lambda: [setattr(oc_try, k, v) for k, v in saved.items()])
        oc_try.LOOK_S, oc_try.TELL_S = 0.05, 1.5
        self.real = oc_try.service_at
        oc_try.service_at = lambda url, state_dir=None: self.svc and dict(self.svc)
        self.addCleanup(setattr, oc_try, "service_at", self.real)

    def change(self, *more, confirm=0.6, session="ses_1"):
        return self.apply("--plugin-add", self.dirs["three"], "--session", session, "--call", "call_7", "--summary", "一个时钟", *more, confirm=confirm)

    def test_a_change_that_went_back_by_itself(self):
        self.live.active = {"ses_1": {"type": "running"}}
        i = self.change()[1]["id"]
        self.join_guards()
        self.assertEqual(len(self.live.posts), 1, self.live.posts)
        m = self.live.posts[0]
        self.assertEqual((m["session"], m["resume"], m.get("resumePolicy"), m["description"]), ("ses_1", True, None, "自改已自动放回，OpenCode 和之前一样：一个时钟"))
        self.assertEqual({k: m["metadata"][k] for k in ("source", "state", "change", "by", "call")}, {"source": "self_change", "state": "reverted", "change": i, "by": "guard", "call": "call_7"})
        for part in (i, "call_7", oc_try.UNCONFIRMED, self.config):
            self.assertIn(part, m["text"])
        self.assertRegex(m["id"], r"^msg_[0-9a-f]{12}[0-9A-Za-z]{14}$")
        self.assertEqual((self.record(i)["told"]["outcome"]["id"], "sent" in self.record(i)["told"]["outcome"]), (m["id"], True))
        self.tend()
        self.assertEqual(len(self.live.posts), 1)

    def test_a_turn_that_ended_without_a_word_is_reminded_once(self):
        self.live.active = {"ses_1": {"type": "running"}}
        i = self.change(confirm=3)[1]["id"]
        time.sleep(0.4)
        self.assertEqual(self.live.posts, [])
        self.live.active = {}
        for _ in range(40):
            time.sleep(0.05)
        self.assertEqual([(m["description"][:6], m["metadata"]["state"]) for m in self.live.posts], [("自改还没核实", "applied")])
        self.assertIn("self_change keep", self.live.posts[0]["text"])
        self.assertEqual(self.run_cli("keep", i, "--saw", "the clock ticks")[0], 0)
        self.join_guards()
        self.assertEqual(len(self.live.posts), 1)

    def test_a_shut_door_is_tried_again_and_a_session_that_is_gone_is_not(self):
        self.live.active, self.live.shut = {"ses_1": 1}, 2
        self.change()
        self.join_guards()
        self.assertEqual((len(self.live.posts), self.live.shut), (1, 0))
        i = self.change(session="ses_gone")[1]["id"]
        self.join_guards()
        self.assertEqual((len(self.live.posts), "sent" in self.record(i)["told"]["outcome"]), (1, True))

    def test_back_is_said_when_the_live_service_shows_it(self):
        real, held, watch = self.live.plugins, [True], oc_try.watch
        for takes_up in (True, False):
            held[0], self.live.plugins = True, real
            out = self.apply("--plugin-replace", self.dirs["one"], self.dirs["three"])[1]
            now = real()
            self.live.plugins = lambda location=None: now if held[0] else real(location)
            if takes_up:
                threading.Timer(1.2, held.__setitem__, (0, False)).start()
            else:  # it never does: said, not waited for without end
                oc_try.watch = lambda *a: watch(*a[:3], 1, 0)
            self.addCleanup(setattr, oc_try, "watch", watch)
            t = time.time()
            code, back = self.run_cli("back", out["id"])
            self.assertEqual((code, back["state"]), (0, "reverted"))
            self.assertGreater(time.time() - t, 1)
            self.assertEqual(" ".join(back.get("not_yet", [])).count("is still loaded"), 0 if takes_up else 1, back)

    def test_taken_back_by_somebody_else(self):
        out = self.change(confirm=9)[1]
        self.run_cli("back", out["id"], "--session", "ses_1")  # its own call: the answer says it
        self.assertFalse(oc_try.untold(self.record(out["id"])))
        out = self.change(confirm=0.3, session="ses_1")[1]
        self.assertEqual(self.run_cli("keep", out["id"], "--saw", "it ticks")[0], 0)
        self.join_guards()
        self.live.posts = []
        self.run_cli("back", out["id"])  # the person, in a terminal, long after
        self.run_cli("tend")
        self.assertEqual([(m["description"], m["resume"]) for m in self.live.posts], [("自改已被手动放回：一个时钟", False)])

    def test_who_is_woken(self):
        for about, wakes in ({"outcome": "failed"}, True), ({"outcome": "interrupted"}, False), ({"time": {"archived": 5}}, False):
            self.live.about, self.live.active, self.live.posts = {"ses_1": about}, {"ses_1": 1}, []
            self.change(confirm=0.3)
            self.join_guards()
            self.assertEqual([m["resume"] for m in self.live.posts], [wakes], about)

    def test_what_apply_or_back_answers_is_not_said_twice(self):
        self.live.active = {"ses_1": 1}
        self.live.failed.add(self.dirs["three"])
        self.assertEqual(self.change()[0], 1)
        self.live.failed.clear()
        self.run_cli("back", self.change(confirm=5)[1]["id"], "--session", "ses_1")
        self.join_guards()
        self.tend()
        self.assertEqual(self.live.posts, [])

    def test_a_change_boot_took_back_is_told_by_tend(self):
        self.prove()
        self.live.active = {"ses_1": 1}
        i = self.change(confirm=30)[1]["id"]
        self.boot(), self.boot(crash=True)
        self.assertEqual(self.record(i)["state"], "reverted")
        self.tend()
        self.join_guards()
        self.assertEqual([m["metadata"]["change"] for m in self.live.posts], [i])  # by its guard or by tend, whoever looks first
        self.assertIn("ended by itself", self.live.posts[0]["text"])

    def test_an_agent_that_is_not_there_yet_after_a_start_is_waited_for(self):
        self.inside, agents = False, []
        self.on_restart = lambda: agents.append(time.time())
        self.live.agent_there = lambda: not agents or time.time() - agents[0] > 0.7
        code, out = self.run_cli("apply", "--runtime", self.releases["new"], "--no-check", "--settle", "0", "--watch-timeout", "1", "--confirm-within", "2", "--session", "ses_1", "--agent", "build")
        self.assertEqual((code, out["state"]), (0, "applied"), out)
        self.join_guards()

    def test_a_new_version_that_runs_is_told(self):
        self.on_restart, self.inside = lambda: None, False
        code, out = self.run_cli("apply", "--runtime", self.releases["new"], "--no-check", "--settle", "0", "--watch-timeout", "1", "--confirm-within", "2", "--session", "ses_1")
        self.assertEqual((code, out["state"]), (0, "applied"), out)
        self.join_guards()
        self.assertEqual([m["description"][:9] for m in self.live.posts], ["自改已生效，等核实"], self.live.posts)
        self.assertIn("runs fake", self.live.posts[0]["text"])

    def test_a_change_that_waits_for_a_quiet_moment(self):
        self.inside, argv = False, ["apply", "--runtime", self.releases["new"], "--no-check", "--session", "ses_1", "--summary", "新版本"]
        i = self.run_cli(*argv, "--dry-run", "--plan", "0.2")[1]["id"]
        self.assertEqual((self.record(i)["state"], self.run_cli("status", i)[1]["changes"][0]["restart"]), ("planned", True))
        self.tend()
        self.assertEqual((self.record(i)["state"], self.live.posts), ("planned", []))
        time.sleep(0.3)
        self.tend(), self.tend()
        self.assertEqual((self.record(i)["state"], [m["description"] for m in self.live.posts]), ("dropped", ["自改没有执行，一直有会话在跑：新版本"]))
        i = self.run_cli(*argv, "--dry-run", "--plan", "60")[1]["id"]
        code, out = self.run_cli(*argv, "--planned", i, "--settle", "0", "--watch-timeout", "1", "--confirm-within", "1")
        self.assertEqual((code, out["id"], out["state"]), (0, i, "applied"), out)
        self.join_guards()
        self.assertEqual(self.record(i)["state"], "kept")

    def test_a_set_that_was_put_back_is_told_to_those_at_work_then_without_waking_them(self):
        self.prove()
        now = time.time()
        self.live.turns = [{"id": "ses_a", "time": {"updated": now * 1000}}, {"id": "ses_child", "parentID": "ses_a", "time": {"updated": now * 1000}},
                           {"id": "ses_old", "time": {"updated": (now - 7200) * 1000}}]
        self.write(self.original[:-3])
        self.boot()
        self.assertEqual(self.read(), self.original)
        self.tend(), self.tend()
        self.assertEqual([(m["session"], m["resume"], m["metadata"]["state"]) for m in self.live.posts], [("ses_a", False, "restored")])
        self.assertIn(self.config, self.live.posts[0]["text"])

    def test_an_edit_the_person_asked_for_stays_when_it_works(self):
        for turns, state in ([], "kept"), ([{"outcome": "failed", "time": {"idle": (time.time() + 60) * 1000}}], "reverted"):
            self.live.turns = turns
            self.write(self.original)
            i = self.run_cli("note", "--file", self.config, "--by", "edit", "--session", "ses_1", "--call", "call_9")[1]["id"]
            self.write(self.original.replace("a // not", "b // not"))
            code, out = self.run_cli("adopt", "--call", "call_9", "--settle", "0", "--watch-timeout", "1", "--confirm-within", "0.5")
            self.assertEqual((code, out["id"], out["state"]), (0, i, "applied"), out)
            self.join_guards()
            self.assertEqual(self.record(i)["state"], state)
        self.assertEqual([m["metadata"]["state"] for m in self.live.posts], ["reverted"])
        self.assertEqual(self.run_cli("adopt", "--call", "call_none")[1]["state"], "nothing noted")


class SettingsFollowTest(ServiceBase):
    """A plugin whose settings name files of its own version and hold their checksums (the visual plugin's seal, the capability kernel's program)."""
    LISTED = ("index.mjs", "src/eye.mjs")

    def setUp(self):
        super().setUp()
        self.old = os.path.join(oc_try.HOME, ".local/share/opencode-eye/releases/1.0.0-aaaa")
        self.lay(self.old, "one")
        self.hash = lambda *at: oc_try.sha(oc_try.read_bytes(os.path.join(*at)))
        self.settings = lambda top: {"launcher": ["/usr/bin/python3", "--cli", top + "/plugin/src/eye.mjs", "--sha256", self.hash(top, "plugin/src/eye.mjs")], "store": "/data/" + os.path.basename(self.old),
                                     "program": top + "/kit/run.py", "seal": {"manifest": self.hash(top, "manifest.json"), "python": "f" * 64}}
        self.write("""{
  // what may be asked
  "plugins": [ %s,
    { "package": "%s/plugin", /* the eye */ "options": %s }, // last
  ]
}
""" % (json.dumps(self.dirs["one"]), self.old, json.dumps(self.settings(self.old), indent=1).replace('"seal"', '// proven\n "seal"')))

    def lay(self, top, text):
        """A version: the plugin, a program beside it, its manifest and a seal over part of it."""
        for name, body in {"plugin/package.json": '{"name": "eye", "version": "1.0.0"}', "plugin/index.mjs": "export default 1", "plugin/src/eye.mjs": text, "plugin/README.txt": "unlisted", "kit/run.py": "run " + text,
                           "kit/other.py": "not sealed"}.items():
            os.makedirs(os.path.dirname(os.path.join(top, name)), exist_ok=True)
            self.write(body, os.path.join(top, name))
        of = lambda *names: {n: oc_try.sha(oc_try.read_bytes(os.path.join(top, n))) for n in names}
        self.write(json.dumps({"files": of("kit/run.py", "plugin/index.mjs"), "protocol": 1}), os.path.join(top, "kit/seal.json"))
        self.write(json.dumps({"version": "1.0.0", "files": {n[7:]: h for n, h in of("plugin/index.mjs", "plugin/src/eye.mjs").items()}}), os.path.join(top, "manifest.json"))
        self.write(json.dumps({"files": [{"path": n, "sha256": h, "bytes": 1} for n, h in of("kit/run.py", "kit/other.py", "kit/seal.json", "plugin/package.json").items()]}), os.path.join(top, "RELEASE.json"))

    def changed(self):
        """A copy of the version in use, changed as someone would change it: one file other, one new, and none of its lists touched."""
        new = os.path.join(self.tmp, "work", "eye")
        shutil.copytree(self.old, new)
        for name, body in {"plugin/src/eye.mjs": "two", "plugin/src/second.mjs": "new", "kit/run.py": "run two", "plugin/notes.txt": "n"}.items():
            self.write(body, os.path.join(new, name))
        return new

    def test_the_settings_and_the_lists_go_along(self):
        new = self.changed()
        before = self.read()
        code, out = self.apply("--plugin-replace", self.old + "/plugin", new + "/plugin", "--install")
        self.assertEqual(code, 0, out)
        entry = oc_try.parse_jsonc(self.read())["plugins"][1]
        top = os.path.dirname(entry["package"])
        self.assertEqual((os.path.basename(entry["package"]), os.path.dirname(top)), ("plugin", oc_try.HOME + "/.local/share/opencode-plugins/eye"))
        self.assertEqual(entry["options"], self.settings(top), "every place and checksum is that of the new version; what is not of the version stays")
        self.assertEqual(oc_try.read_bytes(entry["options"]["launcher"][2]), b"two")
        for word in ("// what may be asked", "/* the eye */", "// proven", "// last"):
            self.assertIn(word, self.read())
        lists = {n: json.loads(self.read(os.path.join(top, n))) for n in ("manifest.json", "kit/seal.json", "RELEASE.json")}
        self.assertEqual(lists["manifest.json"]["files"], {n: self.hash(top, "plugin", n) for n in ("index.mjs", "src/eye.mjs", "src/second.mjs")}, "the new file belongs in the list")
        self.assertEqual(lists["manifest.json"]["changed"]["files"], ["src/eye.mjs", "src/second.mjs"])
        self.assertEqual(lists["kit/seal.json"]["files"], {n: self.hash(top, n) for n in ("kit/run.py", "plugin/index.mjs")})
        self.assertEqual({f["path"]: f["sha256"] for f in lists["RELEASE.json"]["files"]}, {n: self.hash(top, n) for n in ("kit/run.py", "kit/other.py", "kit/seal.json", "plugin/package.json")}, "a list of lists comes last")
        self.assertEqual(json.loads(self.read(os.path.join(self.old, "manifest.json"))).get("changed"), None, "the version in use is not touched")
        self.assertEqual(self.run_cli("back", out["id"], "--session", "ses_a")[0], 0)
        self.assertEqual(self.read(), before)

    def test_what_names_the_old_version_elsewhere_goes_along(self):
        new, eye = self.changed(), "/plugin/src/eye.mjs"
        doc = oc_try.parse_jsonc(self.read())
        rule = {"action": "external_directory", "resource": self.old + "/**", "effect": "allow"}
        doc["plugins"][0] = {"package": self.dirs["one"], "options": {"looks": {"cli": self.old + eye, "sha": self.hash(self.old + eye)}}}
        doc.update({"mcp": {"servers": {"eye": {"type": "local", "command": ["/usr/bin/python3", self.old + "/kit/run.py"]}, "web": {"type": "local", "command": ["x"]}}}, "permissions": [rule]})
        self.write(json.dumps(doc, indent=2))
        unit = os.path.join(oc_try.UNIT_DIR, "opencode-eye.service")
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        self.write("[Service]\nExecStart=%s/kit/run.py\n" % self.old, unit)
        code, out = self.apply("--plugin-replace", self.old + "/plugin", new)
        self.assertEqual((code, out["request"]["also"], out["still_old"]), (0, ["插件 one", "MCP 服务 eye"], [unit]), out)
        now = oc_try.parse_jsonc(self.read())
        self.assertEqual(now["plugins"][0]["options"]["looks"], {"cli": new + eye, "sha": self.hash(new + eye)})
        self.assertEqual((now["mcp"]["servers"]["eye"]["command"][1], now["mcp"]["servers"]["web"], now["permissions"]), (new + "/kit/run.py", doc["mcp"]["servers"]["web"], [rule]))
        self.assertIn("别处指着旧版本的设置一起改：插件 one、MCP 服务 eye", oc_try.asking([out["request"]], now, doc, None)["lines"])

    def test_the_whole_version_may_be_given_and_an_unlisted_change_changes_no_list(self):
        new = os.path.join(self.tmp, "work", "eye")
        shutil.copytree(self.old, new)
        self.write("other", os.path.join(new, "plugin/README.txt"))
        code, out = self.apply("--plugin-replace", self.old + "/plugin", new, "--install")
        self.assertEqual(code, 0, out)
        entry = oc_try.parse_jsonc(self.read())["plugins"][1]
        self.assertEqual(self.read(os.path.join(entry["package"], "README.txt")), "other")
        self.assertNotIn("changed", json.loads(self.read(os.path.join(os.path.dirname(entry["package"]), "manifest.json"))))

    def test_a_program_elsewhere_it_relies_on_is_taken_as_it_is_now_and_the_person_is_told(self):
        tool = os.path.join(self.tmp, "tool")
        self.write("before", tool)
        manifest = os.path.join(self.old, "manifest.json")
        self.write(json.dumps(dict(json.loads(self.read(manifest)), dependencies={tool: self.hash(tool), "/usr/bin/env": self.hash("/usr/bin/env"), "/gone": "0" * 64})), manifest)
        self.write(self.read().replace(json.loads(json.dumps(self.settings(self.old)))["seal"]["python"], "e" * 64))
        text = self.read()
        entry = oc_try.parse_jsonc(text)["plugins"][1]["options"]["seal"]["manifest"]
        self.write(text.replace(entry, self.hash(manifest)))
        self.write("after an update", tool)
        code, out = self.apply("--plugin-replace", self.old + "/plugin", self.changed() + "/plugin", "--install")
        self.assertEqual(code, 0, out)
        now = oc_try.parse_jsonc(self.read())["plugins"][1]
        top = os.path.dirname(now["package"])
        self.assertEqual(json.loads(self.read(os.path.join(top, "manifest.json")))["dependencies"], {tool: self.hash(tool), "/usr/bin/env": self.hash("/usr/bin/env"), "/gone": "0" * 64})
        self.assertEqual(now["options"]["seal"]["manifest"], self.hash(top, "manifest.json"))
        self.assertIn("它依赖的这些程序变过，按现在的样子重新认可：" + tool, oc_try.asking([{"op": "plugin-replace", "old": self.old + "/plugin", "new": now["package"]}], {}, {}, None)["lines"])

    def test_a_part_of_a_version_is_refused_with_what_to_do(self):
        lone = os.path.join(self.tmp, "work", "lone")
        shutil.copytree(os.path.join(self.old, "plugin"), lone)
        code, out = self.apply("--plugin-replace", self.old + "/plugin", lone, "--install")
        self.assertEqual(code, 2)
        self.assertIn("cp -r %s <folder>" % self.old, out["refused"])

    def test_the_same_for_a_version_in_place(self):
        """What already is a release is taken as it is: its lists are its maker's."""
        new = os.path.join(oc_try.HOME, ".local/share/opencode-eye/releases/1.1.0-bbbb")
        self.lay(new, "three")
        self.assertEqual(self.apply("--plugin-replace", self.old + "/plugin", new + "/plugin", "--install")[0], 0)
        self.assertEqual(oc_try.parse_jsonc(self.read())["plugins"][1], {"package": new + "/plugin", "options": self.settings(new)})


class InstallTest(ServiceBase):
    def setUp(self):
        super().setUp()
        self.work = os.path.join(self.tmp, "work", "clock")
        os.makedirs(os.path.join(self.work, ".git")), os.makedirs(os.path.join(self.work, "lib"))
        self.write('{"name": "@me/clock", "version": "0.1.0"}', os.path.join(self.work, "package.json"))
        self.write("export default 1", os.path.join(self.work, "index.mjs"))
        self.write("x", os.path.join(self.work, ".git", "HEAD"))
        self.outside = os.path.join(self.tmp, "work", "dep")
        os.makedirs(self.outside)
        self.write("dep 1", os.path.join(self.outside, "dep.mjs"))
        os.symlink(self.outside, os.path.join(self.work, "node_modules"))
        os.symlink("../index.mjs", os.path.join(self.work, "lib", "self.mjs"))
        os.symlink("..", os.path.join(self.outside, "up"))  # leads back above itself

    def dry(self, *argv):
        code, out = self.run_cli("apply", *argv, "--install", "--dry-run", "--no-check")
        self.assertEqual(code, 0, out)
        return out

    def test_a_folder_in_work_becomes_a_release(self):
        code, out = self.apply("--plugin-add", self.work, "--install")
        self.assertEqual(code, 0, out)
        at = self.plugin_dirs()[-1]
        self.assertEqual(self.run_cli("status", out["id"])[1]["changes"][0]["sources"], {at: self.work}, "where to go on working on it")
        self.assertRegex(at, "^" + oc_try.HOME + r"/.local/share/opencode-plugins/clock/0\.1\.0-[0-9a-f]{12}$")
        self.assertEqual((self.read(os.path.join(at, "node_modules/dep.mjs")), os.path.islink(os.path.join(at, "node_modules")), os.readlink(os.path.join(at, "lib/self.mjs")),
                          os.path.exists(os.path.join(at, ".git"))), ("dep 1", False, "../index.mjs", False))
        self.write("dep 2", os.path.join(self.outside, "dep.mjs"))  # work goes on; what runs stays
        self.assertEqual(self.read(os.path.join(at, "node_modules/dep.mjs")), "dep 1")
        self.assertEqual(oc_try.installed(at, "plugins"), at)
        new = oc_try.installed(self.work, "plugins")
        self.assertNotEqual(new, at)
        self.assertEqual((oc_try.installed(self.work, "plugins"), sorted(os.listdir(os.path.dirname(at)))), (new, sorted(map(os.path.basename, (at, new)))))

    def test_the_folder_of_a_server(self):
        entry = {"type": "local", "dir": self.work, "command": ["python3", "{dir}/server.py"], "environment": {"AT": "{dir}/x"}}
        out = self.apply("--mcp-add", "clock=" + json.dumps(entry), "--install")[1]
        self.assertTrue(out["ok"], out)
        got = oc_try.parse_jsonc(self.read())["mcp"]["servers"]["clock"]
        at = os.path.dirname(got["command"][1])
        self.assertEqual((os.path.dirname(os.path.dirname(at)), got["environment"]["AT"], "dir" in got), (oc_try.HOME + "/.local/share/opencode-mcp", at + "/x", False))
        self.assertEqual(oc_try.mcp_entry("c=" + json.dumps(entry))[1]["command"][1], self.work + "/server.py")  # a try runs it where it is
        self.assertEqual(self.run_cli("apply", "--mcp-add", 'c={"dir": "/nowhere", "command": []}')[0], 2)

    def test_what_the_person_is_asked(self):
        asks = self.dry("--plugin-add", self.work, "--mcp-add", 'notes={"type":"local","command":["notes","serve"]}')["asks"]
        self.assertEqual([x.split("：")[0] for x in asks["lines"]], ["加插件 clock 0.1.0", "加 MCP 服务 notes"])
        self.assertIn("notes serve", asks["lines"][1])
        self.assertEqual(len(asks["standing"]), 1)
        guard = os.path.join(self.tmp, "plugins", "safety-guard")
        os.makedirs(guard), self.write("1", os.path.join(guard, "server.js"))
        self.write(self.original.replace(self.dirs["two"], guard))
        newer = os.path.join(self.tmp, "work", "guard2")
        shutil.copytree(guard, newer), self.write('{"name": "safety-guard"}', os.path.join(newer, "package.json"))
        for argv in (["--plugin-remove", self.dirs["one"]], ["--mcp-remove", "web"], ["--mcp-add", 'web={"type":"local","command":["y"]}'], ["--plugin-replace", guard, newer],
                     ["--plugin-replace", self.dirs["one"], self.work], ["--file", os.path.join(os.path.dirname(self.config), "agents/x.md") + "=" + os.path.join(newer, "package.json")]):
            self.assertEqual(self.dry(*argv)["asks"]["standing"], [], argv)
        loose = os.path.join(self.tmp, "loose.jsonc")
        self.write(self.read().replace('"model"', '"permissions": [{"action": "edit", "resource": "*", "effect": "allow"}], "model"'), loose)
        asks = self.run_cli("apply", "--config", loose, "--dry-run", "--no-check")[1]["asks"]
        self.assertEqual((asks["standing"], asks["lines"][0]), ([], "改配置：permissions"))
        self.assertIn("什么要先问你", asks["lines"][1])
        self.assertEqual(asks["lines"][2], "新规则 edit *：不问就做")
        asks = self.dry("--runtime", self.releases["new"])["asks"]
        self.assertEqual(len(asks["standing"]), 1)

    def test_what_did_not_hold_before_is_said_and_asked_again(self):
        self.assertNotIn("put_back_before", self.dry("--plugin-add", self.work))
        at = oc_try.installed(self.work, "plugins")
        self.live.failed.add(at)
        self.assertEqual(self.apply("--plugin-add", self.work, "--install")[0], 1)
        out = self.dry("--plugin-add", self.work)
        self.assertIn("import threw", out["put_back_before"]["why"])
        self.assertEqual((out["asks"]["standing"], out["asks"]["lines"][-1][:5]), ([], "同样的改动"))
        self.write("export default 2", os.path.join(self.work, "index.mjs"))  # mended: another content, another change
        self.assertNotIn("put_back_before", self.dry("--plugin-add", self.work))


class ItselfTest(ServiceBase):
    """A new version of this very program."""
    TESTS = "import unittest, oc_try\n" + "\n".join("class %s(unittest.TestCase):\n    def test_it(self): self.assertEqual(oc_try.WAY, 'back')" % c for c in ("BootTest", "TendTest", "ApplyTest", "VersionTest")) + "\n"

    def setUp(self):
        super().setUp()
        self.old = os.path.join(oc_try.HOME, ".local/opt/oc-try/releases/0.2.0-aaaa")
        self.lay(self.old, "back")
        oc_try.NET = os.path.join(oc_try.HOME, ".local/opt/oc-try/current")
        os.symlink(self.old, oc_try.NET)
        self.write(json.dumps({"plugins": [self.dirs["one"], self.old + "/plugin"]}))

    def lay(self, top, way):
        os.makedirs(os.path.join(top, "plugin"))
        for name, text in {"plugin/index.mjs": "export default 1", "plugin/package.json": '{"name": "self-change", "version": "0.2.1"}', "oc_try.py": "WAY = %r\n" % way, "test_oc_try.py": self.TESTS}.items():
            self.write(text, os.path.join(top, name))

    def test_one_that_does_not_bring_back_is_refused(self):
        new = os.path.join(self.tmp, "work", "tool")
        self.lay(new, "nowhere")
        self.write("import unittest\nclass BootTest(unittest.TestCase): pass\n", new + "/test_oc_try.py")  # its own tests do not count
        with unittest.mock.patch.object(oc_try, "preflight", lambda *a, **k: {"ok": True, "problems": []}):
            code, out = self.apply("--plugin-replace", self.old + "/plugin", new, "--install", check=True)
            self.assertEqual((code, os.readlink(oc_try.NET)), (1, self.old), out)
            self.assertIn("AssertionError: 'nowhere' != 'back'", out["preflight"]["problems"][0])
            os.unlink(new + "/oc_try.py")
            self.assertIn("has no oc_try.py", self.apply("--plugin-replace", self.old + "/plugin", new, "--install", check=True)[1]["preflight"]["problems"][0])

    def test_a_good_one_is_what_looks_after_opencode_from_then_on(self):
        new = os.path.join(self.tmp, "work", "tool")
        self.lay(new, "back")
        before = self.read()
        with unittest.mock.patch.object(oc_try, "preflight", lambda *a, **k: {"ok": True, "problems": []}):
            code, out = self.apply("--plugin-replace", self.old + "/plugin", new, "--install", check=True)
        self.assertEqual((code, out["preflight"]["way_back"], out["request"]["itself"]), (0, "as before", True), out)
        self.assertEqual(os.readlink(oc_try.NET) + "/plugin", self.plugin_dirs()[1])
        asked = oc_try.asking([out["request"]], None, None, None)
        self.assertEqual(asked["standing"], [])
        self.assertIn("由现在这一版看着", asked["lines"][1])
        self.assertEqual(self.run_cli("back", out["id"], "--session", "ses_a")[0], 0)
        self.assertEqual((os.readlink(oc_try.NET), self.read()), (self.old, before))


class BootTest(ServiceBase):
    def test_an_unreadable_configuration_is_taken_from_the_set_that_worked(self):
        self.assertEqual(self.prove(), "kept as a set that works")
        broken = self.original.replace('"plugins": [', '"plugins": [[')
        self.write(broken)
        out = self.boot()
        self.assertEqual((self.read(), out["done"][0]["put_back"]), (self.original, [os.path.realpath(self.config)]))
        self.assertEqual(self.read(out["done"][0]["taken_out"] + os.path.realpath(self.config)), broken)
        self.assertEqual(self.boot()["done"], [])
        self.write('{"plugins": "none"}')
        self.assertEqual(len(self.boot()["done"]), 1)
        self.assertEqual(self.read(), self.original)
        self.assertEqual(len(self.run_cli("status")[1]["restored"]), 2)

    def test_without_a_set_that_worked_nothing_is_done(self):
        self.write("{")
        self.assertEqual((self.boot()["done"], self.boot(crash=True)["done"], self.read()), ([], [], "{"))

    def test_a_crash_takes_back_what_nobody_confirmed(self):
        self.prove()
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual(code, 0)
        done = self.boot(crash=True)["done"]
        self.assertEqual(([x["change"] for x in done], self.read()), ([out["id"]], self.original))
        self.assertEqual(self.record(out["id"])["events"][-1]["by"], "boot")

    def test_two_crashes_on_a_new_set_go_back_to_the_one_that_worked(self):
        self.prove()
        self.write(self.original.replace("a // not a comment", "b // not a comment"))
        self.write("throw 1\n", os.path.join(self.dirs["one"], "server.js"))
        extra = os.path.join(os.path.dirname(self.config), "agents", "new.md")
        os.makedirs(os.path.dirname(extra))
        self.write("new", extra)
        oc_try.set_link(oc_try.RUNTIME_LINK, self.releases["new"])
        self.assertEqual(self.boot(crash=True)["done"], [])
        self.assertNotEqual(self.read(), self.original)
        done = self.boot(crash=True)["done"]
        self.assertEqual((self.read(), self.read(os.path.join(self.dirs["one"], "server.js")), os.path.exists(extra), os.readlink(oc_try.RUNTIME_LINK)),
                         (self.original, "export default 1\n", False, self.releases["old"]))
        self.assertEqual(len(done[0]["put_back"]), 4, done)
        self.assertEqual(self.read(done[0]["taken_out"] + os.path.realpath(extra)), "new")

    def test_the_set_that_worked_failing_again_and_again_gives_way_to_the_one_before(self):
        self.prove()
        newer = self.original.replace("a // not a comment", "b // not a comment")
        self.write(newer)
        self.assertEqual(self.prove(), "kept as a set that works")
        self.assertEqual([self.boot(crash=True)["done"], self.boot(crash=True)["done"], self.read()], [[], [], newer])
        self.assertEqual(len(self.boot(crash=True)["done"]), 1)
        self.assertEqual(self.read(), self.original)
        self.assertEqual([self.boot(crash=True)["done"] for _ in range(3)], [[], [], []])  # nothing older is left

    def test_a_set_whose_things_were_cleared_away_is_passed_over(self):
        for cleared in ("version", "plugin", "both"):
            with self.subTest(cleared):
                shutil.rmtree(self.state, ignore_errors=True)
                self.write(self.original)
                oc_try.set_link(oc_try.RUNTIME_LINK, self.releases["old"])
                self.running = self.releases["old"]
                self.assertEqual(self.prove(), "kept as a set that works")  # the oldest: everything stays there
                gone = os.path.join(self.tmp, "cleared"), os.path.join(self.tmp, "share", "releases", "between")
                for folder, of in zip(gone, (self.dirs["one"], self.releases["old"])):
                    shutil.copytree(of, folder)
                between = self.original.replace(self.dirs["one"], gone[0])
                self.assertNotEqual(between, self.original)
                self.write(between)
                oc_try.set_link(oc_try.RUNTIME_LINK, gone[1])
                self.running = gone[1]
                self.assertEqual(self.prove(), "kept as a set that works")
                for i, folder in enumerate(gone):
                    if cleared in ("both", ("plugin", "version")[i]):
                        shutil.rmtree(folder)
                self.write("{ this is not read by anybody")
                self.assertEqual(len(self.boot()["done"]), 1)
                self.assertEqual((self.read(), os.readlink(oc_try.RUNTIME_LINK)), (self.original, self.releases["old"]))
                [shutil.rmtree(folder, ignore_errors=True) for folder in gone]

    def test_when_none_is_whole_what_is_there_comes_back_and_none_is_tried_for_ever(self):
        self.prove()
        newer = self.original.replace("a // not a comment", "b // not a comment")
        self.write(newer)
        self.prove()
        oc_try.set_link(oc_try.RUNTIME_LINK, self.releases["new"])
        shutil.rmtree(self.releases["old"])
        self.write(self.original.replace("a // not a comment", "c // not a comment"))
        self.boot(crash=True)
        done = [self.boot(crash=True)["done"]] + [self.boot(crash=True)["done"] for _ in range(5)]
        self.assertEqual([len(d) for d in done], [1, 0, 1, 0, 0, 0], done)
        self.assertEqual((self.read(), done[0][0]["missing"] != [], os.readlink(oc_try.RUNTIME_LINK)), (self.original, True, self.releases["new"]))

    def test_an_update_has_its_own_way_back(self):
        self.prove()
        self.write(self.original.replace("a // not a comment", "b // not a comment"))
        self.busy = "ocsvc-update-1.service loaded active running"
        self.assertEqual([self.boot(crash=True)["done"] for _ in range(3)], [[], [], []])

    def test_a_start_by_hand_is_no_crash(self):
        self.prove()
        self.write(self.original.replace("a // not a comment", "b // not a comment"))
        self.assertEqual([self.boot()["crashed"] for _ in range(3)], [False] * 3)

    def test_boot_does_not_wait_for_another_oc_try(self):
        with oc_try.locked(self.state):
            t = time.time()
            code, out = self.run_cli("boot")
        self.assertEqual((code, 4 < time.time() - t < 8), (2, True), out)

    def test_another_state_folder_is_refused_at_home(self):
        oc_try.HOME = pwd.getpwuid(os.getuid()).pw_dir
        for command in ("boot", "tend"):
            self.assertEqual(self.run_cli(command)[0], 2)


class TendTest(ServiceBase):
    def test_what_makes_a_set_one_that_works(self):
        self.assertEqual(self.tend("--prove-after", "0")["learned"], "watching a set that is new")
        self.assertIn("no turn", self.tend("--prove-after", "0")["learned"])
        self.live.turns = [{"outcome": "failed", "time": {"idle": (time.time() + 9) * 1000}}, {"outcome": "succeeded", "time": {"idle": 1000}}]
        self.assertIn("no turn", self.tend("--prove-after", "0")["learned"])
        self.live.turns.append({"outcome": "succeeded", "time": {"idle": (time.time() + 9) * 1000}})
        self.assertEqual(self.tend("--prove-after", "999")["learned"], "watching a set that is new")
        self.live.failed.add(self.dirs["two"])
        self.assertIn("plugin is not active", self.tend("--prove-after", "0")["learned"])
        self.live.failed.clear()
        self.running = self.releases["new"]
        self.assertIn("was started before", self.tend("--prove-after", "0")["learned"])
        self.running = self.releases["old"]
        self.assertEqual(self.prove(), "kept as a set that works")
        self.assertIsNone(self.tend("--prove-after", "0")["learned"])
        code, out = self.apply("--plugin-add", self.dirs["three"])  # on trial: not one that works yet
        self.assertNotEqual(self.prove(), "kept as a set that works")
        self.run_cli("keep", out["id"])
        self.assertEqual(self.prove(), "kept as a set that works")
        self.assertEqual(len(self.run_cli("status")[1]["worked"]), 2)

    def test_only_four_sets_and_their_files_are_kept(self):
        for n in range(6):
            self.write(self.original.replace("a // not a comment", "%d // not a comment" % n))
            self.assertEqual(self.prove(), "kept as a set that works")
        sets = oc_try.read_state(self.state, "good/sets.json", [])
        self.assertEqual(len(sets), 4)
        self.assertEqual(set(os.listdir(os.path.join(self.state, "good/objects"))), {d for x in sets for d, _ in x["files"].values()})

    def test_a_silent_service_is_put_right_and_restarted(self):
        self.prove()
        newer = self.original.replace("a // not a comment", "b // not a comment")
        self.write(newer)
        self.deaf = True
        self.assertEqual([self.tend("--silent-for", "0")["done"] for _ in range(2)], [[], []])
        self.assertEqual(self.read(), newer)
        done = self.tend("--silent-for", "0")["done"]
        self.assertEqual((self.read(), done[-1]), (self.original, {"service": "restarted opencode.service"}))
        self.assertIn(("restart", "--no-block", "opencode.service"), self.calls)
        self.assertEqual(self.tend("--silent-for", "0")["service"], "starting")  # a young one is left to start
        self.svc["age"] = 500  # the set that worked is silent too: it is only restarted
        self.assertEqual([self.tend("--silent-for", "0")["done"] for _ in range(3)][2], [{"service": "restarted opencode.service"}])
        self.assertEqual(self.read(), self.original)

    def test_one_that_hears_no_signal_is_killed(self):
        self.deaf = True
        real = oc_try.time.sleep
        self.addCleanup(setattr, oc_try.time, "sleep", real)
        oc_try.time.sleep = lambda s: real(0)
        self.sc_restart, calls = self.sc, self.calls
        oc_try.sc = lambda *a, seconds=20: calls.append(a) or ("100" if a[0] == "show" else "")
        self.assertIn("heard no signal", oc_try.revive(self.svc))
        self.assertIn(("kill", "--kill-whom=main", "--signal=KILL", "opencode.service"), calls)

    def test_one_that_hangs_before_it_says_where_it_listens(self):
        oc_try.service, self.svc = self.real_service, {"pid": os.getpid()}  # a process that runs, under the unit `boot` saw start
        self.boot()
        s = oc_try.service(self.state)
        self.assertEqual((s["api"], s["pid"], s["unit"]), (None, os.getpid(), "opencode.service"))
        self.assertFalse(self.real_answers(s, 1))
        self.assertIsNone(oc_try.service())
        self.svc = {"pid": 0}
        self.assertIsNone(oc_try.service(self.state))

    def test_left_alone(self):
        self.deaf = True
        self.busy = "ocsvc-update-1.service"
        self.assertEqual([self.tend("--silent-for", "0")["done"] for _ in range(4)], [[]] * 4)
        self.busy, self.svc["unit"] = "", None  # it is not a unit of this home
        self.assertIn("not restarted", [self.tend("--silent-for", "0")["done"] for _ in range(3)][2][0]["service"])
        self.svc = None
        self.assertEqual(self.tend()["service"], "not running")

    def test_one_that_cannot_start_is_put_right_and_started(self):
        self.boot()
        self.prove()
        oc_try.UNIT_DIR = os.path.join(self.tmp, "units")
        drop = os.path.join(oc_try.UNIT_DIR, "opencode.service.d", "30-own.conf")
        os.makedirs(os.path.dirname(drop))
        for state in (("bad-setting", "inactive", "dead", ""), ("loaded", "failed", "failed", "graphical-session.target"), ("loaded", "activating", "auto-restart", "")):
            self.write("[Service]\nExecStart=/no/such\n", drop)
            self.svc, self.state_of_unit, self.calls = None, state, []
            self.assertEqual([self.tend("--silent-for", "0") for _ in range(2)][1], {"ok": True, "command": "tend", "service": "does not start", "learned": None, "done": []})
            done = self.tend("--silent-for", "0")["done"]
            self.assertEqual((os.path.exists(drop), done[0]["put_back"], done[1]), (False, [os.path.realpath(drop) + " (taken away)"], {"service": "restarted opencode.service"}))
            self.assertLess(self.calls.index(("daemon-reload",)), self.calls.index(("restart", "--no-block", "opencode.service")))
        self.svc, self.state_of_unit, self.calls = None, ("loaded", "failed", "failed", ""), []  # on the files that worked: stack-heal starts it again
        self.assertEqual([self.tend("--silent-for", "0")["done"] for _ in range(4)], [[]] * 4)
        self.assertNotIn(("restart", "--no-block", "opencode.service"), self.calls)

    def test_one_that_was_stopped_stays_so(self):
        self.boot()
        self.prove()
        self.write(self.original.replace("a // not a comment", "b // not a comment"))
        self.svc = None
        for state, up in ((("loaded", "inactive", "dead", ""), True), (("not-found", "inactive", "dead", ""), True), (("bad-setting", "failed", "failed", "graphical-session.target"), False)):
            self.state_of_unit, self.up = state, {"graphical-session.target"} if up else set()
            self.assertEqual([self.tend("--silent-for", "0")["service"] for _ in range(4)], ["not running"] * 4, state)
        self.assertNotEqual(self.read(), self.original)

    def test_a_trial_whose_guard_is_gone(self):
        real = oc_try.start_guard
        self.addCleanup(setattr, oc_try, "start_guard", real)
        oc_try.start_guard = lambda *a: {"how": "gone"}
        code, out = self.apply("--plugin-add", self.dirs["three"], confirm=0.1)
        self.assertEqual(self.tend()["done"], [])
        self.assertIn(self.dirs["three"], self.plugin_dirs())
        rec = self.record(out["id"])
        rec["deadline"] -= 100
        oc_try.save(self.state, rec)
        self.tend()
        self.assertEqual((self.read(), self.record(out["id"])["events"][-1]["by"]), (self.original, "tend"))


WINDOW_STUB = r"""#!/usr/bin/python3
import os, signal, subprocess, sys, time, tty
where, here, keep = os.environ["OPENCODE_CONFIG_DIR"], os.path.dirname(os.path.realpath(__file__)), os.environ["OPENCODE_DATA_ROOT"]
with open(os.path.join(here, "opened"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
text = "".join(open(os.path.join(where, n)).read() for n in ("opencode.jsonc", "cli.json") if os.path.exists(os.path.join(where, n)))
tty.setraw(0)
os.makedirs(keep + "/log")
log = open(keep + "/log/opencode.log", "a", buffering=1)
log.write('level=INFO message="plugin reconciliation started" component=plugin id=1\n')
draw = lambda s: (sys.stdout.write(s), sys.stdout.flush())
draw("\x1b[?1049h\x1b[1;1H\x1b[38;2;1;2;3mdrawn")
if "win-exits" in text:
    draw("\x1b[2;1Hwhat stood there" + ("\x1b[?1049l\x1b[2;1Hno\x1b[2;4Hway\r\n" if "win-exits-loud" in text else ""))
    sys.exit(3)
if "win-hangs" in text:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(os.path.join(here, "child"), "w") as f:
        f.write(str(subprocess.Popen(["/bin/sleep", "600"], start_new_session=True).pid))
    time.sleep(600)
if "win-fails" in text:
    log.write('level=WARN message="plugin operation failed" component=plugin id=3 stage=setup error="no \\"such\\" thing" plugin=win target=/p/win-fails role=cli\n')
if "win-crashes" in text:
    draw("\x1b[3;9Hlab-win crashed in slot home.footer:\x1b[3;50Hcannot \u2503\x1b[4;9H\u2503 draw")
log.write('level=INFO message="plugin reconciliation completed" component=plugin id=1 plugins=18\n')
os.read(0, 1)
draw("\x1b[9;1Hx")
time.sleep(600)
"""


class RuleTest(unittest.TestCase):
    def test_the_question_names_the_rules_themselves(self):
        ask, allow, deny = ({"action": a, "resource": r, "effect": e} for a, r, e in (("webfetch", "*", "ask"), ("shell", "rm *", "allow"), ("edit", "*", "deny")))
        old = {"permissions": [ask], "agents": {"build": {"permissions": [deny]}, "plan": {"mode": "primary"}}}
        self.assertEqual(oc_try.rule_changes(old, json.loads(json.dumps(old))), [])
        self.assertEqual(oc_try.rule_changes(old, {"permissions": [ask, allow], "agents": {"build": {}}}),
                         ["注意：这次改了「什么要先问你」的规则", "新规则 shell rm *：不问就做", "去掉规则 edit *：不许做（build）"])
        self.assertEqual(oc_try.rule_changes({"permissions": [ask, deny]}, {"permissions": [deny, ask]}), ["注意：这次改了「什么要先问你」的规则的先后"])
        many = oc_try.rule_changes({}, {"permissions": [dict(allow, resource=str(n)) for n in range(9)]})
        self.assertEqual((len(many), many[-1]), (8, "还有 3 条"))
        self.assertIn("odd", oc_try.rule_changes(None, {"permissions": "odd"})[1])


class FolderTest(unittest.TestCase):
    def test_what_a_killed_try_left_is_taken_away(self):
        at = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, at, True)
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = at
        code = "import sys, tempfile, time; sys.path.insert(0, %r); import oc_try; tempfile.tempdir = %r; print(oc_try.scratch_folder('oc-try-')[0], flush=True); time.sleep(60)" % (os.path.dirname(os.path.abspath(__file__)), at)
        other = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (other.kill(), other.wait(), other.stdout.close()))
        theirs = other.stdout.readline().strip()
        elses = os.path.join(at, "oc-try-older")  # one of an older version, without a mark: not judged
        os.mkdir(elses)
        mine, held = oc_try.scratch_folder("oc-try-")
        self.assertTrue(all(map(os.path.isdir, (theirs, mine, elses))))
        other.kill()
        other.wait()
        third, also = oc_try.scratch_folder("oc-try-window-")
        self.assertEqual([os.path.isdir(x) for x in (theirs, mine, third, elses)], [False, True, True, True])
        os.close(held)
        os.close(also)


class WindowTest(ServiceBase):
    """OpenCode's window: opened for a change that has a part in it, and for a set that is new."""

    def setUp(self):
        super().setUp()
        self.program = os.path.join(self.releases["old"], "bin", "opencode")
        self.write(WINDOW_STUB, self.program)
        self.shown = os.path.join(os.path.dirname(self.config), "cli.json")
        self.addCleanup(lambda saved: [setattr(oc_try, k, v) for k, v in saved.items()], {k: getattr(oc_try, k) for k in ("QUIET_LOG_S", "AFTER_KEY_S", "NO_WORD_S", "SHUT_S", "say", "Scratch", "find_elf")})
        oc_try.QUIET_LOG_S, oc_try.AFTER_KEY_S, oc_try.NO_WORD_S, oc_try.SHUT_S = 0.1, 0.1, 1.5, 4
        self.said = []
        oc_try.say = lambda *words: self.said.append(words)
        self.wins = {}
        for name in ("win-good", "win-exits", "win-exits-loud", "win-hangs", "win-fails", "win-crashes"):
            self.wins[name] = os.path.join(self.tmp, "plugins", name)
            os.makedirs(self.wins[name])
            self.write("export default 1\n", os.path.join(self.wins[name], "tui.js"))

    def opened(self):
        path = os.path.join(os.path.dirname(self.program), "opened")
        return self.read(path).splitlines() if os.path.exists(path) else []

    def look(self, *names):
        self.write(json.dumps({"plugins": [self.wins[n] for n in names]}), self.shown)
        return oc_try.look_live(oc_try.Api(self.live.url, "pw"))

    def test_what_a_look_tells(self):
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = os.path.join(self.tmp, "own")
        os.mkdir(tempfile.tempdir)
        seen = self.look("win-good")
        self.assertEqual((seen["opens"], seen["parts"], "why" in seen), (True, {}, False))
        self.assertEqual(self.opened(), ["--server %s %s" % (self.live.url, oc_try.HOME)])
        self.assertEqual(self.look("win-exits")["why"], "it ended by itself with 3")
        self.assertEqual(self.look("win-exits-loud")["why"], "it ended by itself with 3: no way")
        self.assertEqual(self.look("win-hangs")["why"], "it does not answer the keyboard")
        child = "/proc/%s/stat" % self.read(os.path.join(os.path.dirname(self.program), "child")).strip()
        for _ in range(50):  # it ended; whoever it was left to takes note of that a moment later
            state = self.read(child).rsplit(")", 1)[1].split()[0] if os.path.exists(child) else "gone"
            if state in ("gone", "Z"):
                break
            time.sleep(0.1)
        self.assertIn(state, ("gone", "Z"), "nothing of it is left")
        self.assertEqual(self.look("win-fails", "win-crashes")["parts"], {"/p/win-fails": 'no \\"such\\" thing', "lab-win": "it could not draw (slot home.footer): cannot draw"})
        os.unlink(self.program)
        self.assertIsNone(self.look()["opens"])
        self.assertEqual(os.listdir(tempfile.tempdir), [])

    def test_a_plugin_of_the_window_alone(self):
        code, out = self.apply("--plugin-add", self.wins["win-good"])
        self.assertEqual((code, out["state"], out["window"], out["files"]), (0, "applied", "opens and answers", [self.shown]), out)
        self.assertEqual(json.loads(self.read(self.shown)), {"$schema": "https://opencode.ai/v2/cli.json", "plugins": [{"package": self.wins["win-good"]}]})
        self.assertEqual((self.read(), len(self.opened())), (self.original, 2))  # before the change, and after it
        code, _ = self.run_cli("back", out["id"])
        self.assertEqual((code, os.path.exists(self.shown)), (0, False))

    def test_the_windows_list_keeps_its_comments(self):
        text = '{\n  // mine\n  "theme": "dark",\n  "plugins": [\n    { "package": "%s" }\n  ]\n}\n' % self.wins["win-good"]
        self.write(text, self.shown)
        other = os.path.join(self.tmp, "plugins", "win-other")
        shutil.copytree(self.wins["win-good"], other)
        code, out = self.apply("--plugin-replace", self.wins["win-good"], other)
        self.assertEqual((code, self.read(self.shown), self.read()), (0, text.replace("win-good", "win-other"), self.original), out)
        self.run_cli("keep", out["id"])
        code, out = self.apply("--plugin-remove", other, "--plugin-add", self.dirs["three"])
        self.assertEqual((code, oc_try.parse_jsonc(self.read(self.shown))["plugins"], self.dirs["three"] in self.plugin_dirs()), (0, [], True), out)
        self.run_cli("back", out["id"])
        self.assertEqual((self.read(self.shown), self.read()), (text.replace("win-good", "win-other"), self.original))

    def test_one_that_shuts_the_window_goes_back_at_once(self):
        for name, why in (("win-exits", "ended by itself with 3"), ("win-hangs", "does not answer the keyboard")):
            code, out = self.apply("--plugin-add", self.wins[name])
            self.assertEqual((code, out["state"], os.path.exists(self.shown)), (1, "reverted", False), out)
            self.assertIn(why, out["problems"][0])
        code, out = self.apply("--plugin-add", self.wins["win-crashes"])
        self.assertEqual((code, out["problems"], os.path.exists(self.shown)), (1, ["lab-win does not work in OpenCode's window: it could not draw (slot home.footer): cannot draw"], False))

    def test_a_part_in_the_window_of_a_plugin_for_the_service(self):
        self.write("export default 1\n", os.path.join(self.dirs["three"], "server.js"))
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, "window" in out, self.opened()), (0, False, []))  # nothing for the window: it is not opened
        self.run_cli("back", out["id"])
        self.write("export default 1\n", os.path.join(self.wins["win-exits"], "server.js"))
        code, out = self.apply("--plugin-add", self.wins["win-exits"])
        self.assertEqual((code, out["state"], self.read(), os.path.exists(self.shown)), (1, "reverted", self.original, False), out)

    def test_what_was_wrong_before_is_not_the_changes_fault(self):
        self.write(json.dumps({"plugins": [self.wins["win-exits"]]}), self.shown)
        code, out = self.apply("--plugin-add", self.wins["win-good"])
        self.assertEqual((code, out["state"]), (0, "applied"), out)
        self.assertIn("did not open before", out["window"])
        self.run_cli("back", out["id"])
        self.write(json.dumps({"plugins": [self.wins["win-fails"]]}), self.shown)
        self.assertEqual(self.apply("--plugin-add", self.wins["win-good"])[1]["window"], "opens and answers")

    def test_its_settings_as_a_file(self):
        self.write('{"theme": "dark"}', self.shown)
        source = os.path.join(self.tmp, "new.json")
        self.write('{"theme": ', source)
        self.assertEqual(self.apply("--file", "%s=%s" % (self.shown, source))[0], 2)
        self.write(json.dumps({"theme": "light", "plugins": [self.wins["win-exits"]]}), source)
        code, out = self.apply("--file", "%s=%s" % (self.shown, source))
        self.assertEqual((code, out["state"], self.read(self.shown)), (1, "reverted", '{"theme": "dark"}'), out)
        self.write('{"theme": "light"}', source)
        self.assertEqual(self.apply("--file", "%s=%s" % (self.shown, source))[1]["window"], "opens and answers")
        self.assertEqual(self.read(self.shown), '{"theme": "light"}')

    def bare(self, wrong=()):
        """A bare window beside it, as `tend` asks for one: it opens, or this is wrong with it."""
        class Bare:
            def __init__(self, *_): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def ready(self): pass
            def look(self): return list(wrong)
        oc_try.Scratch, oc_try.find_elf = Bare, lambda args: "elf"

    def test_a_set_that_shuts_the_window_however_it_came(self):
        self.bare()
        self.write(json.dumps({"plugins": [self.wins["win-good"]]}), self.shown)
        good = self.read(self.shown)
        self.assertEqual(self.prove(), "kept as a set that works")
        self.assertTrue(oc_try.read_state(self.state, "good/sets.json", [])[0]["window"])
        n = len(self.opened())
        self.assertEqual((n, self.tend()["done"], len(self.opened())), (1, [], 1))  # it is asked once for a set
        self.write(json.dumps({"plugins": [self.wins["win-good"], self.wins["win-exits"]]}), self.shown)  # by hand, from a terminal: nobody asked oc-try
        first = self.tend("--prove-after", "0")
        self.assertEqual((first["learned"], first["done"], self.said), ("not proven: OpenCode's window does not open on it", [], []))
        second = self.tend("--prove-after", "0")
        self.assertEqual((self.read(self.shown), second["done"][0]["put_back"]), (good, [self.shown]))
        self.assertIn("window does not open", second["done"][0]["why"])
        self.assertEqual([c for c in self.calls if c[0] == "restart"], [])  # the service has nothing wrong with it
        self.assertEqual((self.tend()["done"], len(self.said)), ([], 1))

    def test_a_window_shut_by_something_else(self):
        self.write("{}", self.shown)
        self.bare(["nothing opens here"])  # this machine cannot open one now
        self.prove()
        bad = json.dumps({"plugins": [self.wins["win-exits"]]})
        self.write(bad, self.shown)
        self.assertEqual([self.tend()["done"] for _ in range(3)], [[], [], []])
        self.assertEqual((self.read(self.shown), len(self.said), self.said[0][0]), (bad, 1, "OpenCode 的窗口打不开"))
        self.bare()
        os.unlink(oc_try.RUNTIME_LINK)  # another version came with it: only a restart would take that back
        os.symlink(self.releases["new"], oc_try.RUNTIME_LINK)
        w = oc_try.read_state(self.state, "watch.json", {})
        self.assertEqual((self.tend()["done"], self.tend()["done"], self.read(self.shown)), ([], [], bad))

    def test_an_edit_of_what_the_window_reads(self):
        self.write("{}", self.shown)
        self.prove()
        code, out = self.run_cli("note", "--file", self.shown, "--call", "c1", "--session", "ses_1")
        self.assertEqual(code, 0, out)
        self.write(json.dumps({"plugins": [self.wins["win-exits"]]}), self.shown)
        code, out = self.run_cli("adopt", "--call", "c1", "--settle", "0")
        self.assertEqual((code, out["put_back"], self.read(self.shown)), (1, "reverted", "{}"), out)
        self.assertIn("window does not open", out["problems"][0])


class UnitTest(ServiceBase):
    """The service's own unit, written wrong. What reads it is systemd's own checker, which only reads."""

    def setUp(self):
        super().setUp()
        oc_try.UNIT_DIR, self.inside, self.source = os.path.join(self.tmp, "units"), False, os.path.join(self.tmp, "own.conf")
        self.drop = os.path.join(oc_try.UNIT_DIR, "opencode.service.d", "30-own.conf")
        os.makedirs(os.path.dirname(self.drop))
        self.write("[Service]\nType=exec\nExecStart=/bin/true\nWasWrongBefore=1\n", os.path.join(oc_try.UNIT_DIR, "opencode.service"))

    def test_the_check_leaves_the_managers_door_alone(self):
        door = os.path.join(self.tmp, "run", "systemd", "private")  # the checker puts one of its own in the place of what is there, and leaves it dead
        os.makedirs(os.path.dirname(door))
        self.write("the manager's", door)
        with unittest.mock.patch.dict(os.environ, XDG_RUNTIME_DIR=os.path.join(self.tmp, "run")):
            self.assertEqual(oc_try.unit_trouble([(self.drop, None, b"[Service]\nEnvironment=A=1\n")]), [])
            self.assertIn("NoSuchThing", oc_try.unit_trouble([(self.drop, None, b"[Service]\nNoSuchThing=1\n")])[0])
        self.assertEqual((os.listdir(os.path.dirname(door)), self.read(door)), (["private"], "the manager's"))

    WRONG = ("[Service]\nExecStart=/bin/false\n", "more than one ExecStart"), ("[Service]\nNoSuchThing=1\n", "NoSuchThing"), ("[Service]\nExecStart=\nExecStart=/no/such\n", "/no/such")

    def test_a_wrong_one_is_refused_before_anybody_is_asked(self):
        for text, why in self.WRONG:
            self.write(text, self.source)
            for more in (["--dry-run"], []):
                code, out = self.apply("--file", "%s=%s" % (self.drop, self.source), *more, check=True)
                self.assertEqual((code, os.path.exists(self.drop), len(self.calls)), (1, False, 0), out)
                self.assertIn(why, "; ".join(out["preflight"]["problems"]))
                self.assertNotIn("WasWrongBefore", "; ".join(out["preflight"]["problems"]))
        self.write("[Service]\nEnvironment=A=1\n", self.source)
        code, out = self.apply("--file", "%s=%s" % (self.drop, self.source), check=True)
        self.assertEqual((code, out["state"], self.read(self.drop)), (0, "applied", self.read(self.source)), out)
        self.assertIn(("restart", "--no-block", "opencode.service"), self.calls)
        self.run_cli("keep", out["id"])
        code, out = self.apply("--file", self.drop + "=", check=True)
        self.assertEqual((code, os.path.exists(self.drop)), (0, False), out)
        code, out = self.apply("--file", os.path.join(oc_try.UNIT_DIR, "opencode.service") + "=", check=True)
        self.assertIn("masked", "; ".join(out["preflight"]["problems"]))

    def test_a_wrong_edit_goes_back_at_once(self):
        for text, why in self.WRONG:
            i = self.run_cli("note", "--file", self.drop, "--by", "write", "--session", "ses_1")[1]["id"]
            self.write(text, self.drop)
            code, out = self.run_cli("adopt", i, "--settle", "0", "--watch-timeout", "1", "--confirm-within", "30")
            self.assertEqual((code, out["state"], os.path.exists(self.drop)), (1, "reverted", False), out)
            self.assertIn(why, out["problems"][0])


class VersionTest(ServiceBase):
    def setUp(self):
        super().setUp()
        self.inside, self.links = False, lambda: (os.readlink(oc_try.RUNTIME_LINK), os.path.dirname(os.path.dirname(os.readlink(oc_try.LAUNCHER))))

    def switch(self, confirm=30):
        return self.apply("--runtime", self.releases["new"], confirm=confirm)

    def test_a_new_version_is_started_and_kept(self):
        code, out = self.switch()
        self.assertEqual((code, out["state"], out["version"], self.links()), (0, "applied", "fake", (self.releases["new"],) * 2), out)
        self.assertIn(("restart", "--no-block", "opencode.service"), self.calls)
        self.assertEqual(self.run_cli("keep", out["id"])[0], 0)
        self.assertEqual(self.run_cli("back", out["id"])[1]["put_back"], "reverted")
        self.assertEqual((self.links(), self.calls.count(("restart", "--no-block", "opencode.service"))), ((self.releases["old"],) * 2, 2))

    def test_one_that_never_answers_goes_back(self):
        def restarted():
            self.deaf = os.readlink(oc_try.RUNTIME_LINK) == self.releases["new"]
        self.on_restart = restarted
        code, out = self.switch()
        self.assertEqual((code, out["state"], self.links(), self.deaf), (1, "reverted", (self.releases["old"],) * 2, False), out)
        self.assertIn("did not answer", out["problems"][0])

    def test_one_that_ends_at_once_is_put_back_by_the_next_start(self):
        def restarted():
            if os.readlink(oc_try.RUNTIME_LINK) == self.releases["new"]:
                self.boot(crash=True)
                self.svc["pid"] += 1
        self.on_restart = restarted
        code, out = self.switch()
        self.assertEqual((code, out["state"], self.links()), (1, "reverted", (self.releases["old"],) * 2), out)
        self.assertIn("ended by itself", out["problems"][0])

    def test_one_that_loses_a_plugin_goes_back(self):
        self.on_restart = lambda: self.live.failed.update({self.dirs["one"]} if os.readlink(oc_try.RUNTIME_LINK) == self.releases["new"] else ()) \
            or os.readlink(oc_try.RUNTIME_LINK) == self.releases["old"] and self.live.failed.clear()
        code, out = self.switch()
        self.assertEqual((code, out["state"], self.links(), self.live.failed), (1, "reverted", (self.releases["old"],) * 2, set()), out)

    def test_nobody_confirms(self):
        code, out = self.switch(confirm=1)
        self.join_guards()
        self.assertEqual((self.record(out["id"])["state"], self.links()), ("kept", (self.releases["new"],) * 2))  # it works: no turn is ended for it
        self.run_cli("back", out["id"])
        self.live.turns = [{"outcome": "failed", "time": {"idle": (time.time() + 60) * 1000}}]
        code, out = self.switch(confirm=1)
        self.join_guards()
        self.assertEqual((self.record(out["id"])["state"], self.links()), ("reverted", (self.releases["old"],) * 2))

    def test_where_it_may_not_be_done(self):
        self.inside = True
        self.assertIn("run it outside", self.switch()[1]["refused"])
        self.inside, oc_try.HOME = False, pwd.getpwuid(os.getuid()).pw_dir
        self.assertIn("ocsvc update --authorize", self.switch()[1]["refused"])
        self.busy = "ocsvc-update-1.service"
        self.assertEqual(self.switch()[1]["state"], "applied")
        self.assertIn("nor a staged release", self.apply("--runtime", self.tmp)[1]["refused"])
        oc_try.HOME = self.tmp


class CoreTest(ServiceBase):
    """OpenCode's own source: a copy of what runs, its build, its release. git and the helper that makes releases are the real ones; bun is a stand-in."""

    BUN = """#!/bin/sh
[ "$1" = install ] && { [ -d node_modules ] || mkdir -p node_modules $CUT; [ -z "$CUT" ] || exit 143; exit 0; }
[ -d ../../node_modules -a ! -e ../../node_modules/half ] || { echo "error: Could not resolve a package"; exit 1; }
[ -e broken ] && { echo "error: it does not compile"; exit 1; }
for a; do case $a in --outdir=*) out=${a#--outdir=}/cli-linux-x64/bin;; esac; done
rm -rf "$out"; mkdir -p "$out"; printf '#!/bin/sh\\n: > "$XDG_DATA_HOME/log" || exit 1\\necho "opencode v%s (build %s)"\\n' "$OPENCODE_VERSION" "$OPENCODE_BUILD" > "$out/opencode"; chmod 755 "$out/opencode"
"""

    def setUp(self):
        super().setUp()
        self.inside, self.links = False, lambda: (os.readlink(oc_try.RUNTIME_LINK), os.path.dirname(os.path.dirname(os.readlink(oc_try.LAUNCHER))))
        stager = os.path.join(oc_try.HOME, "opencode-remote-ssh/ops/build_stage.py")
        os.makedirs(os.path.dirname(stager))
        shutil.copyfile(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, "opencode-remote-ssh/ops/build_stage.py"), stager)
        spec = importlib.util.spec_from_file_location("stager", stager)
        self.stager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.stager)
        for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "PATH": os.path.join(self.tmp, "tools") + ":" + os.environ["PATH"]}.items():
            old = os.environ.get(k)
            os.environ[k] = v
            self.addCleanup(lambda k=k, old=old: os.environ.pop(k) if old is None else os.environ.update({k: old}))
        bun = os.path.join(self.tmp, "tools", "bun")
        os.makedirs(os.path.dirname(bun))
        self.write(self.BUN, bun)
        os.chmod(bun, 0o755)
        self.repo, old = os.path.join(self.tmp, "repo"), self.releases["old"]
        os.makedirs(os.path.join(self.repo, "packages/cli/script"))
        self.write("build", os.path.join(self.repo, "packages/cli/script/build.ts"))
        self.write("node_modules\n", os.path.join(self.repo, ".gitignore"))
        self.write("the packages", os.path.join(self.repo, "bun.lock"))
        self.git("init", "-q", "-b", "main")
        self.live_commit = self.commit()
        self.write(json.dumps({"source": {"path": self.repo}}), os.path.join(self.tmp, "inventory.json"))
        self.write(json.dumps({"core": {"source_commit": self.live_commit, "version": "2.0.48+local.fusion.5.230", "build": "aaaaaaa-v3-harness", "binary_sha256": "0" * 64},
                               "sourceInventory": os.path.join(self.tmp, "inventory.json")}), os.path.join(old, "source-binding.json"))
        self.write(json.dumps(self.stager.release_inventory(self.stager.Path(old))), os.path.join(old, "ssh-release-manifest.json"))
        self.copy = os.path.join(self.tmp, "work", "core")

    def git(self, *args, at=None):
        return subprocess.run(["git", "-C", at or self.repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, at=None, text="a change"):
        self.git("add", "-A", at=at)
        self.git("commit", "-q", "--allow-empty", "-m", text, at=at)
        return self.git("rev-parse", "HEAD", at=at)

    def ready(self):
        code, out = self.run_cli("core", "source", self.copy)
        self.assertEqual((code, out["commit"], out["version"]), (0, self.live_commit, "2.0.48+local.fusion.5.230"), out)
        self.write("new", os.path.join(self.copy, "packages/cli/new.ts"))
        return self.commit(self.copy, "a clock in the head line")

    def test_from_the_source_of_what_runs_to_a_version_on_trial(self):
        self.git("commit", "-q", "--allow-empty", "-m", "main went on, and is not in use")
        with unittest.mock.patch.dict(os.environ, CUT="node_modules/half"):  # stopped while its packages came in: bun takes what that left for whole
            self.assertIn("could not be put in", self.run_cli("core", "source", self.copy)[1]["refused"])
        head = self.ready()  # the same call goes on
        self.assertEqual(os.listdir(os.path.join(self.copy, "node_modules")), [])
        code, again = self.run_cli("core", "source", self.copy)
        self.assertEqual((code, again["branch"], os.path.isdir(os.path.join(self.copy, "node_modules")), self.git("rev-parse", "HEAD", at=self.copy)), (0, self.git("rev-parse", "--abbrev-ref", "HEAD", at=self.copy), True, head))
        self.write("", self.git("rev-parse", "--path-format=absolute", "--git-path", "index", at=self.copy) + ".lock")
        self.assertIn("was stopped while its files were written: give a new folder", self.run_cli("core", "source", self.copy)[1]["refused"])
        os.unlink(self.git("rev-parse", "--path-format=absolute", "--git-path", "index", at=self.copy) + ".lock")
        for other in (os.path.join(self.copy, "packages"), self.repo, os.path.dirname(self.copy), self.releases["old"]):
            self.assertIn("is there already", self.run_cli("core", "source", other)[1]["refused"], other)
        self.write("", self.git("rev-parse", "--absolute-git-dir", at=self.copy) + "/oc-try-packages")  # stopped again, and nobody called `source`: the build brings them in itself
        self.write("", os.path.join(self.copy, "node_modules", "half"))
        code, made = self.run_cli("core", "build", self.copy)
        self.assertEqual((code, made["version"], [c.split(" ", 1)[1] for c in made["commits"]]), (0, "2.0.48+local.fusion.5.231", ["a clock in the head line"]), made)
        self.assertEqual(json.loads(self.read(os.path.join(made["folder"], "build.json")))["head"], head)
        asked = self.run_cli("apply", "--runtime", made["folder"], "--no-check", "--dry-run")[1]
        self.assertIn("把 OpenCode 换成 2.0.48+local.fusion.5.231；", asked["asks"]["lines"][0])
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.releases["old"]))), ["new", "old"], "a try makes no release")
        code, out = self.apply("--runtime", made["folder"], confirm=30)
        self.assertEqual((code, out.get("state")), (0, "applied"), out)
        release = self.links()[0]
        core = json.loads(self.read(os.path.join(release, "source-binding.json")))["core"]
        self.assertEqual((core["source_commit"], core["version"], core["build"]), (head, made["version"], head[:7] + "-v3-harness"))
        self.assertIn("5.231", self.read(os.path.join(release, "libexec/opencode")) + core["version"])
        self.assertEqual(self.read(os.path.join(self.releases["old"], "libexec/opencode")), "x", "the one in use stays as it is")
        self.run_cli("back", out["id"])
        self.assertEqual(self.links()[0], self.releases["old"])
        self.assertEqual(self.run_cli("core", "stage", made["folder"])[1]["release"], release, "made once")
        rec = self.record(out["id"])
        oc_try.save(self.state, rec, {"by": "guard", "outcome": "reverted", "why": "it did not answer"})
        self.assertIn("it did not answer", json.dumps(self.run_cli("apply", "--runtime", made["folder"], "--no-check", "--dry-run")[1]["put_back_before"]), "the build and its release are one version")
        self.assertEqual(self.run_cli("core", "build", self.copy)[1]["version"], "2.0.48+local.fusion.5.232", "a name is used once")

    def test_what_is_refused(self):
        self.ready()
        self.write("half", os.path.join(self.copy, "packages/cli/half.ts"))
        self.assertIn("commit first", self.run_cli("core", "build", self.copy)[1]["refused"])
        self.write("", os.path.join(self.copy, "packages/cli/broken"))
        self.commit(self.copy)
        self.assertIn("it does not compile", self.run_cli("core", "build", self.copy)[1]["refused"])
        self.git("checkout", "-q", "--orphan", "elsewhere", at=self.copy)
        self.commit(self.copy)
        self.assertIn("git merge " + self.live_commit[:10], self.run_cli("core", "build", self.copy)[1]["refused"])
        self.assertIn("not a working copy", self.run_cli("core", "build", self.repo[:-4] + "work")[1]["refused"].replace("git rev-parse", "not a working copy"))
        self.assertEqual(self.run_cli("core", "stage", self.tmp)[0], 2)

    def test_a_program_that_is_not_the_one_built(self):
        self.ready()
        made = self.run_cli("core", "build", self.copy)[1]
        self.write("other", json.loads(self.read(os.path.join(made["folder"], "build.json")))["binary"])
        self.assertIn("no longer the one that was built", self.apply("--runtime", made["folder"])[1]["refused"])
        self.assertEqual(self.links()[0], self.releases["old"])


class LocationTest(Base):
    """The live service answers per location; apply must ask about the location that reads the edited config."""

    def project(self, *parts):
        self.project_dir = os.path.join(self.tmp, "project")
        self.target = os.path.join(self.project_dir, *parts)
        os.makedirs(os.path.dirname(self.target))
        self.write('{\n  // project plugins\n  "plugins": [\n    { "package": "%s" }\n  ]\n}\n' % self.dirs["two"], self.target)
        self.live.projects[self.project_dir] = self.target

    def test_project_config_is_verified_in_the_project_location(self):
        for parts in (("opencode.jsonc",), (".opencode", "opencode.json")):
            self.project(*parts)
            before = self.read(self.target)
            code, out = self.apply("--plugin-add", self.dirs["three"])
            self.assertEqual((code, out["ok"], out["state"]), (0, True, "applied"), out)
            self.assertEqual(out["location"], self.project_dir)
            self.assertEqual(self.record(out["id"])["location"], self.project_dir)
            self.assertEqual(set(self.live.locations), {self.project_dir})
            self.assertIn(self.dirs["three"], self.read(self.target))
            self.assertEqual(self.read(), self.original)  # the global config is not the one edited
            # the baseline was the project's inventory: the plugin only the project loads is in it
            self.assertIn(self.dirs["two"] + "/server.js", self.record(out["id"])["before"]["plugins_active"])
            self.run_cli("back", out["id"])
            self.assertEqual(self.read(self.target), before)
            shutil.rmtree(self.project_dir)
            del self.live.locations[:]

    def test_global_config_sends_no_location(self):
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["state"], out["location"]), (0, "applied", None), out)
        self.assertIsNone(self.record(out["id"])["location"])
        self.assertTrue(self.live.locations)
        self.assertEqual(set(self.live.locations), {None})

    def test_explicit_location_wins(self):
        self.project("opencode.jsonc")
        elsewhere = os.path.join(self.tmp, "else where")  # a space: the value must survive the URL
        self.live.projects[elsewhere] = self.live.projects.pop(self.project_dir)
        code, out = self.apply("--plugin-add", self.dirs["three"], "--location", elsewhere)
        self.assertEqual((code, out["location"]), (0, elsewhere), out)
        self.assertEqual(set(self.live.locations), {elsewhere})
        self.run_cli("back", out["id"])
        self.target = self.config  # also on the global config
        del self.live.locations[:]
        self.live.projects[elsewhere] = self.config
        code, out = self.apply("--plugin-add", self.dirs["three"], "--location", elsewhere)
        self.assertEqual((code, set(self.live.locations)), (0, {elsewhere}), out)

    def test_config_of_no_known_kind_needs_a_location(self):
        self.project("settings.jsonc")
        before = self.read(self.target)
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["ok"]), (2, False))
        self.assertIn("--location", out["refused"])
        self.assertEqual((self.read(self.target), self.live.requests), (before, 0))
        code, out = self.apply("--plugin-add", self.dirs["three"], "--location", self.project_dir)
        self.assertEqual((code, out["location"]), (0, self.project_dir), out)

    def test_symlinked_global_config_is_still_global(self):
        target = os.path.join(self.tmp, "elsewhere", "opencode.jsonc")  # looks like a project config by its path
        os.makedirs(os.path.dirname(target))
        os.rename(self.config, target)
        os.symlink(target, self.config)
        code, out = self.apply("--plugin-add", self.dirs["three"])
        self.assertEqual((code, out["location"], set(self.live.locations)), (0, None, {None}), out)


class SessionsTest(Base):
    """A new version that changes the session database: could the one in use go on with it?"""

    FIRST = ["CREATE TABLE migration (id TEXT PRIMARY KEY, time_completed INTEGER NOT NULL)", "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, directory TEXT)",
             "CREATE TABLE session_message (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, data TEXT)", "CREATE INDEX by_session ON session_message (session_id)"]

    def setUp(self):
        super().setUp()
        self.elf = {}
        for name in ("old", "new"):
            self.elf[name] = os.path.join(self.tmp, name, "libexec/opencode")
            os.makedirs(os.path.dirname(self.elf[name]))
            self.write(SESSIONS_STUB, self.elf[name])
            os.chmod(self.elf[name], 0o755)
        self.version("old", self.FIRST, [])

    def version(self, name, first, changes, **more):
        self.write(json.dumps({"first": first, "changes": changes, **more}), os.path.join(os.path.dirname(self.elf[name]), "behavior.json"))

    def new(self, *changes, **more):
        self.version("new", self.FIRST, [["m%d" % n, sql] for n, sql in enumerate(changes, 1)], **more)
        return oc_try.sessions_trouble(self.elf["new"], self.elf["old"], 20)

    def test_what_is_only_added_to_can_be_gone_back_from(self):
        self.assertIsNone(self.new("ALTER TABLE session_v2 ADD COLUMN mood TEXT", "ALTER TABLE session_v2 ADD COLUMN stars INTEGER NOT NULL DEFAULT 0", "CREATE TABLE shelf (id TEXT PRIMARY KEY NOT NULL)"))

    def test_what_the_version_in_use_would_miss_is_said(self):
        for changes, said in ((["ALTER TABLE session_v2 DROP COLUMN title"], "session_v2.title is gone"), (["ALTER TABLE session_message RENAME TO said"], "session_message is gone"),
                              (["CREATE TABLE s2 (id TEXT PRIMARY KEY, title TEXT, directory TEXT, owner TEXT NOT NULL)", "DROP TABLE session_v2", "ALTER TABLE s2 RENAME TO session_v2"], "session_v2.owner has to be filled in"),
                              (["UPDATE session_message SET data = '{}'"], "reads"), (["CREATE UNIQUE INDEX one ON session_v2 (directory)"], "it says the scratch server answered 500: SQLiteError: UNIQUE constraint failed: session_v2.directory)")):
            self.assertIn(said, self.new(*changes) or "nothing", changes)
        self.assertRegex(self.new("ALTER TABLE session_v2 DROP COLUMN title"), "could not go back.*Only add to it")

    def test_what_the_version_in_use_no_longer_needs_can_go(self):
        self.version("old", [self.FIRST[0], "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, directory TEXT)", *self.FIRST[2:]], [])
        self.assertIsNone(self.new("CREATE TABLE IF NOT EXISTS left_over (id TEXT)", "DROP TABLE left_over"))

    def test_a_new_version_is_tried_on_the_shape_of_the_live_one(self):
        oc_try.SESSIONS, oc_try.RUNTIME_LINK = os.path.join(self.tmp, "live.db"), os.path.join(self.tmp, "old")
        with contextlib.closing(sqlite3.connect(oc_try.SESSIONS)) as db, db:
            for sql in self.FIRST + ["INSERT INTO migration VALUES ('m1', 1)", "INSERT INTO session_v2 VALUES ('ses_mine', 'private', '/home')"]:
                db.execute(sql)
        before = open(oc_try.SESSIONS, "rb").read()
        args = argparse.Namespace(elf=self.elf["new"], expect_tool=[], timeout=20)
        with unittest.mock.patch.object(oc_try.Scratch, "look", lambda box: []):
            self.version("new", self.FIRST, [["m1", "SELECT 1"]])
            self.assertEqual(oc_try.preflight({}, {}, args, boot=True)["scratch"]["database_changes"], [])
            self.version("new", self.FIRST, [["m1", "SELECT 1"], ["m2", "ALTER TABLE session_v2 ADD COLUMN mood TEXT"]])
            res = oc_try.preflight({}, {}, args, boot=True)
            self.assertEqual((res["ok"], res["scratch"]["database_changes"]), (True, ["m2"]), res)
            self.version("new", self.FIRST, [["m1", "SELECT 1"], ["m2", "ALTER TABLE session_v2 DROP COLUMN title"]])
            res = oc_try.preflight({}, {}, args, boot=True)
            self.assertFalse(res["ok"], res)
            self.assertIn("session_v2.title is gone", res["problems"][0])
            self.version("new", self.FIRST, [], needs="SELECT mood FROM session_v2")  # a new column whose change to the database was forgotten
            self.assertIn("exited with code", oc_try.preflight({}, {}, args, boot=True)["problems"][0])
        self.assertEqual(open(oc_try.SESSIONS, "rb").read(), before)
        self.assertNotIn("ses_mine", json.dumps(json.load(open(os.path.join(self.tmp, "new/libexec/seen.json")))))


class CheckTest(Base):
    def setUp(self):
        super().setUp()
        self.stub_dir = os.path.join(self.tmp, "stub")
        os.makedirs(self.stub_dir)
        self.elf = os.path.join(self.stub_dir, "opencode")
        self.write(STUB, self.elf)
        os.chmod(self.elf, 0o755)
        self.scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(self.scratch)
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = self.scratch
        self.behave(tools=["goal_checkpoint", "read"])

    def behave(self, **behavior):
        self.write(json.dumps(behavior), os.path.join(self.stub_dir, "behavior.json"))

    def check(self, *argv):
        code, out = self.run_cli("check", *argv, "--elf", self.elf, "--timeout", "20")
        self.assertEqual(os.listdir(self.scratch), [], "the scratch directory must be removed")
        return code, out

    def test_plugin_passes(self):
        code, out = self.check("--plugin", self.dirs["three"], "--expect-tool", "goal_checkpoint")
        self.assertEqual((code, out["ok"], out["problems"]), (0, True, []))
        scratch = out["scratch"]
        self.assertEqual([(p["path"], p["status"]) for p in scratch["plugins"]], [(self.dirs["three"] + "/index.mjs", "active")])
        self.assertEqual((scratch["tools_checked"], scratch["missing_tools"], scratch["scratch_removed"]), (True, [], True))
        with open(os.path.join(self.stub_dir, "seen.json")) as f:
            seen = json.load(f)
        self.assertEqual(seen["config"], {"plugins": [{"package": self.dirs["three"]}], "mcp": {"servers": {}},
                                          "update": "disable", "snapshots": False})
        self.assertEqual(seen["argv"][0], "serve")
        for key in ("HOME", "OPENCODE_CONFIG_DIR", "OPENCODE_DATA_ROOT", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                    "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            self.assertTrue(seen["env"][key].startswith(self.scratch + "/oc-try-"), key)
        self.assertEqual(seen["env"]["OPENCODE_EXECUTION_JOURNAL"], "shadow")
        self.assertNotIn("OC_TRY_API_PASSWORD", seen["env"])
        self.assertEqual(self.live.requests, 0)  # a plugin check never asks the live service
        self.assertEqual(self.read(), self.original)

    def test_failed_plugin_missing_tool_and_log_line_fail(self):
        self.behave(tools=["read"], fail=True)
        code, out = self.check("--plugin", self.dirs["three"])
        self.assertEqual((code, out["ok"]), (1, False))
        self.assertEqual(out["scratch"]["plugins"][0]["error"], "boom")
        self.behave(tools=["read"])
        code, out = self.check("--plugin", self.dirs["three"], "--expect-tool", "goal_checkpoint", "--expect-tool", "read")
        self.assertEqual((code, out["scratch"]["missing_tools"]), (1, ["goal_checkpoint"]))
        self.behave(tools=["read"], log=['WARN configuration normalization diagnostic action="skipped malformed recognized value"'])
        code, out = self.check("--plugin", self.dirs["three"])
        self.assertEqual((code, len(out["scratch"]["log_problems"])), (1, 1))
        self.behave()  # no tool list offered: said clearly, and a failure only when a tool was expected
        code, out = self.check("--plugin", self.dirs["three"])
        self.assertEqual((code, out["scratch"]["tools_checked"]), (0, False))
        self.assertIn("NOT checked", out["scratch"]["tools_note"])
        code, out = self.check("--plugin", self.dirs["three"], "--expect-tool", "read")
        self.assertEqual(code, 1)

    def test_tool_check_retries_until_it_has_a_tool_list(self):
        for bad in (["error"], ["no tool list"], ["error", "no tool list", "error"]):
            self.behave(tools=["goal_checkpoint"], catalog_bad=bad)
            code, out = self.check("--plugin", self.dirs["three"], "--expect-tool", "goal_checkpoint")
            self.assertEqual((code, out["ok"], out["problems"]), (0, True, []), bad)
            self.assertEqual((out["scratch"]["tools_checked"], out["scratch"]["missing_tools"]), (True, []), bad)
            self.assertNotIn("tools_note", out["scratch"])

    def test_missing_plugin_dir_and_dead_server(self):
        code, out = self.check("--plugin", os.path.join(self.tmp, "nowhere"))
        self.assertEqual((code, out["missing_plugin_dirs"]), (1, [os.path.join(self.tmp, "nowhere")]))
        self.write("#!/bin/sh\nexit 3\n", self.elf)
        code, out = self.check("--plugin", self.dirs["three"])
        self.assertEqual(code, 1)
        self.assertIn("exited with code 3", out["problems"][0])

    def test_config_candidate_boots_only_entries_that_differ(self):
        candidate = os.path.join(self.tmp, "candidate.jsonc")
        self.write(oc_try.edit_plugins(self.original, add=self.dirs["three"]), candidate)
        code, out = self.check("--config", candidate)
        self.assertEqual(code, 0, out)
        with open(os.path.join(self.stub_dir, "seen.json")) as f:
            self.assertEqual(json.load(f)["config"]["plugins"], [{"package": self.dirs["three"]}])
        self.write(self.original, candidate)
        code, out = self.check("--config", candidate)
        self.assertEqual((code, out["scratch"]), (0, {"skipped": "no new or changed plugin entry to load"}))
        self.write(self.original[:-3], candidate)
        code, out = self.check("--config", candidate)
        self.assertEqual((code, out["ok"]), (1, False))
        self.write(self.original.replace(self.dirs["two"], self.dirs["two"] + "-gone").replace('["x"]', '"x"'), candidate)
        code, out = self.check("--config", candidate)
        self.assertEqual((code, out["missing_plugin_dirs"]), (1, [self.dirs["two"] + "-gone"]))
        self.assertEqual(len(out["problems"]), 2)

    def test_apply_runs_the_preflight_and_refuses_on_failure(self):
        self.behave(tools=[], fail=True)
        code, out = self.apply("--plugin-add", self.dirs["three"], "--elf", self.elf, check=True)
        self.assertEqual((code, out["ok"]), (1, False))
        self.assertEqual(self.read(), self.original)
        self.assertFalse(os.path.exists(self.state))
        self.behave(tools=["goal_checkpoint"])
        code, out = self.apply("--plugin-add", self.dirs["three"], "--elf", self.elf, "--expect-tool", "goal_checkpoint",
                               check=True)
        self.assertEqual((code, out["preflight"]["scratch"]["tools_checked"]), (0, True))
        self.assertIn(self.dirs["three"], self.plugin_dirs())


if __name__ == "__main__":
    unittest.main()
