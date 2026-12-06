import base64
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import threading
import unittest
from unittest.mock import Mock, patch

from engmem.sources.owner import OwnerExportError
from engmem.sources.remote_owner import RemoteOwnerReader
from engmem.tests import test_owner_export as owner_fixtures
from engmem.admission import evaluate, revision
from engmem import config, epoch
from engmem.coordinator import Coordinator
from engmem.privacy import Redactor
from engmem.store import Store


def identity(owner="a"):
    return {"schema": "opencode-owner-identity/v1", "owner_id": "owner_" + owner * 64,
        "epoch": {"kind": "ephemeral-owner", "id": "ownerepoch_" + "b" * 64},
        "process": {"host": "remote-fixture", "boot_id": "fixture-boot", "pid": 123,
            "proc_start": "99", "executable": {"path": "/fixture/bin", "sha256": "c" * 64}},
        "database": {"kind": "file", "path": "/remote/owner.db", "dev": "1", "ino": "2", "instance_id": "file_fixture", "stat": {"size": 1}},
        "owner_evidence_epoch": None}


class RemoteOwnerTests(unittest.TestCase):
    def setUp(self):
        self.owner = identity()
        self.password = 'fixture'
        self.text = 'hello 中文'
        self.redirect = False
        self.bad_scope = False
        self.journal = False
        case = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def reply(self, value):
                raw = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
            def check(self):
                if self.headers.get("Authorization") != "Basic " + base64.b64encode(('opencode:'+case.password).encode()).decode():
                    self.send_error(401); return False
                return True
            def do_GET(self):
                if not self.check(): return
                if case.redirect:
                    self.send_response(302); self.send_header("Location", "http://192.0.2.1/private"); self.end_headers(); return
                self.reply(case.owner)
            def do_POST(self):
                if not self.check(): return
                value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                sid = value["session_id"]
                raw = json.dumps({"text": case.text}, ensure_ascii=False, separators=(",", ":"))
                entries, checks = [], []
                if case.journal:
                    head = json.dumps({"scope_observation": {"status": "ATTESTED", "directory": "/remote/only", "scope": {"project_id": "remote"}}})
                    key = "owner-evidence/v1/" + sid + "/head"
                    entries = [{"key": key, "value": head}]
                    checks = [{"head_key": key, "value_sha256": ("d" * 64 if case.bad_scope else hashlib.sha256(head.encode()).hexdigest()), "current": True}]
                self.reply({"schema": "opencode-owner-material/v1", "owner": case.owner,
                    "session_id": sid, "consistent": True, "privacy_admission_required": True,
                    "sessions": [{"session_id": sid, "session_row": {"id": sid, "directory": "/remote/only", "parent_id": None, "fork_session_id": None, "metadata": "{}", "time_updated": 1},
                        "message_rows": [{"id": "msg_fixture", "session_id": sid, "type": "user", "seq": 0, "time_created": 1, "time_updated": 1, "data": raw}],
                        "event_seq": 0, "kv": entries, "scope_checks": checks}]})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:" + str(self.server.server_port)
        self.reader = RemoteOwnerReader(self.base, "fixture", expected_identity=copy.deepcopy(self.owner))

    def test_actual_http_raw_rows_reach_existing_privacy_and_gap_reader_in_memory(self):
        value = self.reader.snapshot("ses_remote")
        self.assertEqual(value["session"]["directory"], "/remote/only")
        self.assertEqual(value["owner_id"], self.owner["owner_id"])
        self.assertEqual(value["remote_session_key"], self.owner["owner_id"] + "/ses_remote")
        self.assertIn("owner_journal_not_started", {gap["code"] for gap in value["gaps"]})
        self.assertIn("hello 中文", json.dumps(value, ensure_ascii=False))
        self.assertIsNone(self.reader.probe(["ses_remote"]))
        self.assertFalse(self.reader.legacy_origin("ses_remote"))
        db = self.reader._open(["ses_remote"])
        try:
            self.assertEqual(db.execute("PRAGMA database_list").fetchone()[2], "")
            with self.assertRaises(sqlite3.OperationalError): db.execute("DELETE FROM session_message")
        finally: db.close()

    def test_process_epoch_change_is_refused_but_live_database_size_change_is_allowed(self):
        self.owner["database"]["stat"] = {"size": 900, "mtime_ns": "123"}
        self.reader.snapshot("ses_remote")
        self.owner["process"]["pid"] += 1
        with self.assertRaisesRegex(OwnerExportError, "identity_changed"):
            self.reader.snapshot("ses_remote")

    def test_no_remote_scope_check_uses_a_local_path_and_hash_mismatch_is_refused(self):
        self.assertFalse(self.reader.scope_current({"status": "ATTESTED", "directory": "/tmp"}))
        self.journal = True
        db = self.reader._open(["ses_remote"]); db.close()
        self.assertTrue(self.reader.scope_current({"status": "ATTESTED", "directory": "/remote/only", "scope": {"project_id": "remote"}}))
        self.bad_scope = True
        with self.assertRaisesRegex(OwnerExportError, "scope_binding"):
            self.reader._open(["ses_remote"])

    def test_authenticated_transport_rejects_redirect_and_body_over_budget(self):
        bad = RemoteOwnerReader(self.base, "wrong", expected_identity=self.owner)
        with self.assertRaisesRegex(OwnerExportError, "http_401"): bad.snapshot("ses_remote")
        self.redirect = True
        with self.assertRaisesRegex(OwnerExportError, "redirect_refused"): self.reader.snapshot("ses_remote")
        self.redirect = False; self.text = "x" * 10000
        small = RemoteOwnerReader(self.base, "fixture", expected_identity=self.owner, max_bytes=2048)
        with self.assertRaisesRegex(OwnerExportError, "byte_budget"): small.snapshot("ses_remote")

    def test_same_session_id_has_distinct_bank_owner_key(self):
        first = self.reader.snapshot("ses_remote")
        self.owner = identity("d")
        other = RemoteOwnerReader(self.base, "fixture", expected_identity=self.owner)
        second = other.snapshot("ses_remote")
        self.assertNotEqual(first["remote_session_key"], second["remote_session_key"])
        with self.assertRaisesRegex(OwnerExportError, "identity_changed"): self.reader.snapshot("ses_remote")

    def test_callers_mutable_identity_object_cannot_rewrite_the_pinned_epoch(self):
        supplied = copy.deepcopy(self.owner)
        reader = RemoteOwnerReader(self.base, "fixture", expected_identity=supplied)
        supplied["epoch"]["id"] = "ownerepoch_" + "d" * 64
        self.owner["epoch"]["id"] = supplied["epoch"]["id"]
        with self.assertRaisesRegex(OwnerExportError, "identity_changed"):
            reader.snapshot("ses_remote")


class RemoteOwnerEpochTests(unittest.TestCase):
    """Real authenticated HTTP with the existing complete v2 owner fixture.

    This exercises the transport/reader seam, not a model, writer, or production
    qualification. Raw column/JSON bytes come from one readonly SQL transaction.
    """
    def setUp(self):
        self.source = owner_fixtures.OwnerEpochSnapshotTests()
        self.source.setUp()
        self.addCleanup(self.source.doCleanups)
        self.owner = identity()
        self.owner["owner_evidence_epoch"] = self.source.epoch
        self.scope_current = True
        self.tamper = False
        self.supplemental = {}
        self.code_response = None
        self.page_entries = None  # a paging owner: at most this many journal entries per page
        self.requests = []
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def check(self):
                if self.headers.get("Authorization") != "Basic " + base64.b64encode(b"opencode:fixture").decode():
                    self.send_error(401); return False
                return True
            def reply(self, value):
                raw = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
            def do_GET(self):
                if self.check(): self.reply(case.owner)
            def do_POST(self):
                if not self.check(): return
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path=='/api/experimental/owner/code' and case.code_response is not None:
                    self.reply(case.code_response);return
                if self.path=='/api/experimental/owner/probe':
                    if not getattr(case,'probe_endpoint',False):self.send_error(404);return
                    # As the owner's ownerProbe (owner-material.ts): point reads per session, frames as a digest.
                    db = sqlite3.connect("file:" + str(case.source.path) + "?mode=ro", uri=True);db.row_factory = sqlite3.Row
                    try:
                        rows=[]
                        for sid in request["session_ids"]:
                            head=db.execute("SELECT value FROM kv WHERE key=?",(f"owner-evidence/v2/{case.source.epoch['epoch_id']}/{sid}/head",)).fetchone()
                            seq=db.execute("SELECT seq FROM event_sequence WHERE aggregate_id=?",(sid,)).fetchone()
                            frames=db.execute("SELECT value FROM kv WHERE key=?",("session-frames/"+sid,)).fetchone()
                            session=db.execute("SELECT * FROM session_v2 WHERE id=?",(sid,)).fetchone()
                            stats=db.execute("SELECT count(*),max(seq),max(time_updated),coalesce(sum(length(cast(data as blob))),0) FROM session_message WHERE session_id=?",(sid,)).fetchone()
                            rows.append({"session_id":sid,"head":head[0] if head else None,"event_seq":seq[0] if seq else None,
                                **({'scope_current': case.scope_current} if getattr(case, 'incremental_export', False) else {}),
                                "frames":"sha256:"+hashlib.sha256(frames[0].encode()).hexdigest() if frames else None,
                                "session":dict(session) if session else None,
                                "messages":{"count":stats[0],"max_seq":stats[1],"max_time_updated":stats[2],"sum_bytes":stats[3]}})
                    finally:db.close()
                    case.probes=getattr(case,'probes',0)+1
                    transform = getattr(case, 'probe_transform', None)
                    if transform: rows = transform(rows)
                    self.reply({"schema":"opencode-owner-probe/v1","owner":case.owner,"sessions":rows});return
                case.requests.append(request)
                db = sqlite3.connect("file:" + str(case.source.path) + "?mode=ro", uri=True)
                db.row_factory = sqlite3.Row
                try:
                    db.execute("PRAGMA query_only=1"); db.execute("BEGIN")
                    if getattr(case, 'reject_known', False) and (request.get('v2') or {}).get('known'):
                        self.send_error(400); return
                    part = (request.get('v2') or {}).get('slice')
                    if part and getattr(case, 'incremental_export', False):
                        raw = (db.execute('SELECT data FROM session_message WHERE session_id=? AND id=?', (part['session_id'], part['id'])).fetchone()
                               if part['kind'] == 'row' else db.execute('SELECT value FROM kv WHERE key=?', (part['id'],)).fetchone())
                        encoded = raw[0].encode() if raw else b''
                        if hashlib.sha256(encoded).hexdigest() != part['sha256']:
                            self.send_error(409); return
                        text = encoded[part['offset']:part['offset'] + part['length']].decode()
                        self.reply({'owner': case.owner, 'slice': {**part, 'content': text, 'length': len(text.encode()), 'bytes_total': len(encoded)}})
                        return
                    # An owner that answers export protocol v2 `since` (test_incremental_export.delta_answer).
                    if getattr(case, 'delta_handler', None) and (request.get('v2') or {}).get('since'):
                        self.reply(case.delta_handler(db, request)); return
                    cursors = (request.get("journal_after") or {}) if case.page_entries else {}
                    pending, seen, sessions = [request["session_id"], *cursors], set(), []
                    while pending:
                        sid = pending.pop(0)
                        if sid in seen: continue
                        seen.add(sid)
                        # Like the owner: an ancestor left out of a full page comes on a later one.
                        if sid != request["session_id"] and any(not item.get("journal_complete", True) for item in sessions):
                            continue
                        row = db.execute("SELECT * FROM session_v2 WHERE id=?", (sid,)).fetchone()
                        row = dict(row) if row else None
                        messages = [dict(item) for item in db.execute("SELECT * FROM session_message WHERE session_id=? ORDER BY seq", (sid,))]
                        seq = db.execute("SELECT seq FROM event_sequence WHERE aggregate_id=?", (sid,)).fetchone()
                        prefix = f"owner-evidence/v2/{case.source.epoch['epoch_id']}/{sid}/"
                        cursor = cursors.get(sid) or {"revision": 0}
                        if cursor["revision"]:
                            at = db.execute("SELECT value FROM kv WHERE key=?", (prefix + f"entry/{cursor['revision']:016}",)).fetchone()
                            if at is None or json.loads(at[0]).get("sha256") != cursor["sha256"]:
                                body = json.dumps({'message': 'owner_material_cursor_mismatch'}).encode()
                                self.send_response(409); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body); return
                        kv = [dict(item) for item in db.execute("SELECT key,value FROM kv WHERE key=? OR key=? ORDER BY key",
                            ("session-frames/"+sid, prefix+"head"))]
                        journal = [dict(item) for item in db.execute("SELECT key,value FROM kv WHERE key>=? AND key<? ORDER BY key",
                            (prefix + "entry/" + (f"{cursor['revision']+1:016}" if cursor["revision"] else ""), prefix+"entry0"))]
                        complete = case.page_entries is None or len(journal) <= case.page_entries
                        kv.extend(journal if case.page_entries is None else journal[:case.page_entries])
                        scope_prefix=f"owner-scope/v1/{case.source.epoch['epoch_id']}/{hashlib.sha256(str(case.source.root).encode()).hexdigest()}/"
                        kv.extend(dict(item) for item in db.execute('SELECT key,value FROM kv WHERE key>=? AND key<? ORDER BY key',
                            (scope_prefix,scope_prefix+'\uffff')))
                        checks = []
                        for item in kv:
                            if item["key"].startswith('owner-evidence/') and item["key"].endswith("/head"):
                                checks.append({"head_key": item["key"], "value_sha256": hashlib.sha256(item["value"].encode()).hexdigest(), "current": case.scope_current})
                            elif item["key"].startswith('owner-evidence/') and "/entry/" in item["key"]:
                                entry = json.loads(item["value"])
                                for mutation in entry.get("message_mutations") or []:
                                    metadata = json.loads(mutation["row_json"]).get("data", {}).get("metadata", {})
                                    for name in ("opencode_trace_mailbox", "opencode_trace_assignment", "opencode.acp.review-origin"):
                                        origin = metadata.get(name) or {}
                                        pending.extend(origin[key] for key in ("sessionID", "session_id", "sender", "sourceSessionID", "workerSessionID", "logicalSessionID")
                                            if isinstance(origin.get(key), str) and origin[key].startswith("ses_") and origin[key] != sid)
                                if case.tamper:
                                    item["value"] = item["value"].replace('"session.synthetic"', '"session.renamed"')
                        if row: pending.extend(parent for parent in (row.get("parent_id"), row.get("fork_session_id")) if parent)
                        sessions.append({"session_id": sid, "session_row": row, "message_rows": messages,
                            "event_seq": seq["seq"] if seq else None, "kv": kv, "scope_checks": checks,
                            **({"journal_after_revision": cursor["revision"], "journal_complete": complete} if case.page_entries else {})})
                    supplemental = copy.deepcopy(case.supplemental)
                    exported = {}
                    if getattr(case, 'incremental_export', False):
                        v2 = request.get('v2') or {}; known = v2.get('known') or {}
                        generation = {item['session_id']: item['event_seq'] for item in sessions}
                        exported = {'export': {'mode': 'rows' if 'rows_after' in v2 else 'main', 'generation': generation}}
                        if 'rows_after' in v2:
                            sessions = [item for item in sessions if item['session_id'] in v2['rows_after']]
                        for item in sessions:
                            rows = item['message_rows']
                            item['rows_page'] = {'total_rows': len(rows), 'total_bytes': sum(len(row['data'].encode()) for row in rows), 'next': None}
                            if v2.get('rows') == 'page':
                                item['message_rows'] = []
                                item['rows_page']['next'] = {'seq': -1, 'id': ''} if rows else None
                            elif 'rows_after' in v2:
                                item['kv'] = []; item['scope_checks'] = []
                            for kind, values, field in [('data', item['message_rows'], 'data'), ('kv', item['kv'], 'value')]:
                                for entry in values:
                                    raw = entry[field]; sha = hashlib.sha256(raw.encode()).hexdigest()
                                    if sha in known.get(kind, []) and not entry.get('key', '').endswith('/head'):
                                        entry[field + '_stub'] = {'bytes': len(raw.encode()), 'sha256': sha}; entry[field] = ''
                        outputs = supplemental.get('full_outputs', [])
                        supplemental['full_output_stubs'] = [{k: v for k, v in output.items() if k != 'content_base64'} for output in outputs if output['sha256'] in known.get('outputs', [])]
                        supplemental['full_outputs'] = [output for output in outputs if output['sha256'] not in known.get('outputs', [])]
                    self.reply({"schema": "opencode-owner-material/v1", "owner": case.owner,
                        "session_id": request["session_id"], "consistent": True, "privacy_admission_required": True,
                        "budgets": {"max_rows": 20000, "max_journal": 20000, "max_ancestors": 32, "max_bytes": 32*1024*1024},
                        "observed_at_ms": 1, "sessions": sessions, "supplemental": supplemental, **exported})
                finally: db.close()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        self.remote = RemoteOwnerReader("http://127.0.0.1:" + str(self.server.server_port), "fixture",
            expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)

    def test_armed_owner_restart_is_followed_and_registry_refreshed(self):
        import os, tempfile
        from pathlib import Path
        directory = Path(tempfile.mkdtemp()); self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        registry = directory / "infrastructure-owner-service.json"
        record = {"schema": "opencode.ssh.owner-registration.v1", "url": "http://127.0.0.1:" + str(self.server.server_port),
            "password": "fixture", "pid": self.owner["process"]["pid"], "owner": copy.deepcopy(self.owner), "catalogDigest": "e" * 64}
        with os.fdopen(os.open(registry, os.O_WRONLY | os.O_CREAT, 0o600), "w") as output: json.dump(record, output)
        reader = RemoteOwnerReader.from_registry(registry, expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)
        reader._identity()
        restarted = copy.deepcopy(self.owner)
        restarted["process"].update(pid=456, proc_start="1234", boot_id="fixture-boot-2")
        restarted["process"]["executable"]["sha256"] = "f" * 64
        restarted["epoch"]["id"] = "ownerepoch_" + "e" * 64
        self.owner = restarted
        reader._identity()
        self.assertEqual(reader.expected["pid"], 456)
        refreshed = json.loads(registry.read_text())
        self.assertEqual((refreshed["pid"], refreshed["owner"]["process"]["pid"], refreshed["password"]), (456, 456, "fixture"))
        self.assertEqual(registry.stat().st_mode & 0o777, 0o600)
        # A stale locator written before the restart still admits the same armed owner.
        with os.fdopen(os.open(registry, os.O_WRONLY | os.O_TRUNC), "w") as output: json.dump(record, output)
        reader._identity()
        # The same follow rule is what a freshly bound gate reader sees.
        RemoteOwnerReader.from_registry(registry, expected_identity=copy.deepcopy(restarted), epoch=self.source.epoch)._identity()

    def test_restart_with_other_database_host_or_memory_epoch_is_refused(self):
        for change in ("database", "host", "epoch"):
            reader = RemoteOwnerReader("http://127.0.0.1:" + str(self.server.server_port), "fixture",
                expected_identity=copy.deepcopy(self.owner), epoch=self.source.epoch)
            original = copy.deepcopy(self.owner)
            other = copy.deepcopy(self.owner); other["process"]["pid"] = 789
            if change == "database": other["database"]["ino"] = "3"
            if change == "host": other["process"]["host"] = "elsewhere"
            if change == "epoch": other["owner_evidence_epoch"] = {**self.source.epoch, "epoch_id": "memepoch_other"}
            self.owner = other
            with self.assertRaisesRegex(OwnerExportError, "identity_changed"):
                reader._identity()
            self.owner = original

    def test_actual_http_scope_revision_raw_bytes_shared_ancestors_and_cache_tamper(self):
        prefix=f"owner-scope/v1/{self.source.epoch['epoch_id']}/{hashlib.sha256(str(self.source.root).encode()).hexdigest()}/"
        key=prefix+'entry/0000000000000001'
        value={'schema':'opencode.owner-scope-revision/v1','memory_epoch':self.source.epoch,
            'initial_bindings_sha256':'b'*64,'directory':str(self.source.root),
            'binding':{'scope':self.source.scope,'owner_project_id':'native_fixture','git':{'kind':'none'}},
            'revision':1,'previous':None,'helper_manifest_sha256':'c'*64,'observed_at_ms':1}
        raw=self.source.packed(value);reference={'key':key,'sha256':hashlib.sha256(raw.encode()).hexdigest()}
        self.source.db.execute('INSERT INTO kv VALUES(?,?)',(key,raw))
        self.source.db.execute('INSERT INTO kv VALUES(?,?)',(prefix+'head',self.source.packed(reference)))
        self.source.db.commit()
        self.source.obs['proof']={**self.source.obs['proof'],'owner_project_id':'native_fixture','scope_admission':reference}
        self.source.session('ses_parent');self.source.session('ses_child',parent='ses_parent')
        self.source.append(sid='ses_child',row=self.source.row('remote raw scopes',sid='ses_child'))
        receipt={**self.source.epoch,'owner':{'scope_bindings_sha256':'b'*64}}
        reader=RemoteOwnerReader('http://127.0.0.1:'+str(self.server.server_port),'fixture',
            expected_identity=copy.deepcopy(self.owner),epoch=receipt)
        snapshot=reader.snapshot('ses_child')
        self.assertTrue(snapshot['native_scope_admission_verified'])
        self.assertTrue(snapshot['privacy_complete']);self.assertEqual(snapshot['gaps'],[])
        self.assertEqual(len(snapshot['ancestors']),1)
        db=reader._open(['ses_child'])
        try:self.assertEqual(db.execute('SELECT value FROM kv WHERE key=?',(key,)).fetchone()[0],raw)
        finally:db.close()
        self.source.db.execute('UPDATE kv SET value=? WHERE key=?',(raw+' ',key));self.source.db.commit()
        with self.assertRaisesRegex(OwnerExportError,'scope_revision_integrity'):reader.snapshot('ses_child')

    def coordinator(self):
        """Fresh isolated qualification fixture; no production writer or model."""
        cfg=config.load(self.source.root/'absent-config.json')
        cfg.update(account_id='candidate',state_dir=str(self.source.root))
        cfg['hindsight'].update(service_instance_id='remote-scope-component',privacy_epoch=2)
        receipt=epoch.create(t0_unix_ms=1,mode='QUALIFICATION',owner={'exe_sha256':'c'*64},
            memory_release={'source':'component'},privacy_policy='engmem-privacy/2',schema_version=3,
            capture_cursor_start={'event_seq':0},scope_policy={'scope':self.source.scope},
            hindsight_namespace='remote-scope-component',sop_generation='component',code_provider_generation='component')
        cfg['trusted_memory_epoch']=receipt
        self.source.epoch={key:receipt[key] for key in ('epoch_id','t0_unix_ms','receipt_sha256')}
        self.owner['owner_evidence_epoch']=self.source.epoch
        self.remote=RemoteOwnerReader('http://127.0.0.1:'+str(self.server.server_port),'fixture',
            expected_identity=copy.deepcopy(self.owner),epoch=receipt)
        store=Store(self.source.root/'scope-store.db');self.addCleanup(store.close)
        store.bind_privacy_namespace('remote-scope-component',2)
        return Coordinator(cfg,store,self.remote,Redactor(b'r'*32))

    def admit_episode(self, coordinator):
        self.source.session()
        self.source.append(row=self.source.row('Remember bounded retry',mid='msg_user'))
        idle=self.source.row('',mid='msg_idle',kind='idle',outcome='success');idle['seq']=2
        self.source.append(row=idle)
        result=coordinator.sync('ses_epoch',str(self.source.root))
        self.assertEqual(result['state'],'CURRENT')
        self.assertEqual(coordinator.store.q('SELECT count(*) FROM episodes')[0][0],1)
        return idle

    def assert_withdrawn(self, coordinator, reason):
        self.assertEqual(coordinator.store.admission('ses_epoch')['reason'],reason)
        self.assertEqual(coordinator.store.q('SELECT status FROM episodes')[0][0],'deleted')
        self.assertEqual(coordinator.store.q("SELECT count(*) FROM deliveries WHERE action='retain' AND state='pending'")[0][0],0)
        self.assertEqual(coordinator.store.q("SELECT count(*) FROM deliveries WHERE action='delete' AND state='pending'")[0][0],2)

    def test_remote_scope_uses_exact_fresh_complete_journal_and_never_local_same_path(self):
        self.source.session();self.source.append(row=self.source.row('fixture'))
        with patch('engmem.scope.resolve',side_effect=AssertionError('local scope used')):
            scope=self.remote.scope_for('candidate',str(self.source.root),'ses_epoch')
            self.assertEqual(scope.as_dict(),self.source.scope)
            for account,directory in [('foreign',str(self.source.root)),('candidate','/same-name/local')]:
                with self.assertRaisesRegex(OwnerExportError,'scope_unavailable'):
                    self.remote.scope_for(account,directory,'ses_epoch')
            self.source.append(event='session.context.compressed')
            with self.assertRaisesRegex(OwnerExportError,'scope_unavailable'):
                self.remote.scope_for('candidate',str(self.source.root),'ses_epoch')

    def test_remote_current_to_private_withdraws_existing_episode_without_local_scope(self):
        coordinator=self.coordinator()
        with patch('engmem.scope.resolve',side_effect=AssertionError('local scope used')):
            self.admit_episode(coordinator)
            self.source.append(row=self.source.row('/private changed owner policy',mid='msg_user'))
            result=coordinator.sync('ses_epoch',str(self.source.root))
            self.assertEqual(result['state'],'QUARANTINED')
            self.assert_withdrawn(coordinator,'private_conversation_lineage')

    def test_remote_current_to_terminal_delete_uses_verified_last_scope_and_withdraws(self):
        coordinator=self.coordinator()
        with patch('engmem.scope.resolve',side_effect=AssertionError('local scope used')):
            idle=self.admit_episode(coordinator)
            self.source.append(row=self.source.row('Remember bounded retry',mid='msg_user'),op='delete')
            seq=self.source.heads['ses_epoch']['event_seq']+1
            event={'id':'evt_deleted','type':'session.deleted','data':{'sessionID':'ses_epoch'},
                'durable':{'aggregateID':'ses_epoch','seq':seq,'version':2}}
            body=self.source.append(row=idle,op='delete',event='session.deleted',payload=event)
            body['event_id']=event['id'];body['after_session']=None
            self.source.rewrite_terminal(body)
            self.source.db.execute('DELETE FROM session_v2');self.source.db.execute('DELETE FROM event_sequence');self.source.db.commit()
            self.assertTrue(self.remote.snapshot('ses_epoch')['deleted'])
            result=coordinator.sync('ses_epoch',str(self.source.root))
            self.assertEqual(result['state'],'QUARANTINED')
            self.assert_withdrawn(coordinator,'owner_session_deleted')

    def test_batched_planning_probe_digests_equal_the_single_probe(self):
        """2026-10-18: planning batches its owner probes; a session's digest must equal its own probe's, or an
        unchanged session would be replayed every cycle (and a changed one must still differ)."""
        self.probe_endpoint=True
        coordinator=self.coordinator();self.admit_episode(coordinator)
        single=coordinator._probe('ses_epoch');probes=self.probes
        self.assertGreaterEqual(probes,1)  # the single probe used the owner endpoint, not its local fallback
        coordinator.prefetch_probes(['ses_epoch'])
        self.assertEqual(self.probes,probes+1)
        self.assertEqual(coordinator._cycle_probes['ses_epoch'],single)
        before=coordinator._cycle_probes['ses_epoch']
        self.source.append(row=self.source.row('public later revision',mid='msg_later'))
        coordinator.prefetch_probes(['ses_epoch'])
        self.assertNotEqual(coordinator._cycle_probes['ses_epoch'],before)
        self.assertEqual(coordinator._cycle_probes['ses_epoch'],coordinator._probe('ses_epoch'))
        with patch.object(self.remote,'_request',side_effect=OSError('link down')):
            coordinator.prefetch_probes(['ses_epoch'])
        self.assertIsNone(coordinator._cycle_probes)

    def test_remote_scope_gap_withdraws_prior_current_and_bypasses_cycle_cache(self):
        # Since 2026-10-18 remote planning schedules from the probe alone (a remote scope observation is a full owner
        # snapshot; doing it for every session in planning made a capture cycle 120 s). The unchanged session waits
        # for its scope turn, where sync() observes the fresh remote scope, never the cycle cache, and withdraws.
        coordinator=self.coordinator()
        with patch('engmem.scope.resolve',side_effect=AssertionError('local scope used')):
            self.admit_episode(coordinator)
            coordinator._cycle_scopes={str(self.source.root):Mock()}
            self.scope_current=False
            with patch.object(self.remote,'scope_for',side_effect=AssertionError('planning observed scope')):
                self.assertIn(coordinator.capture_schedule('ses_epoch',str(self.source.root))['priority'],('unchanged','periodic'))
            self.assertEqual(coordinator.sync('ses_epoch',str(self.source.root))['state'],'GAP')
            self.assert_withdrawn(coordinator,'owner_scope_unavailable')

    def test_remote_scope_changes_without_revision_change_during_capture_withdraws(self):
        coordinator=self.coordinator();self.admit_episode(coordinator)
        self.source.append(row=self.source.row('public updated revision',mid='msg_user'))
        observed=[];snapshot=self.remote.snapshot
        def change_at_final(sid,*consumer):
            if len(observed)==2:self.scope_current=False
            value=snapshot(sid,*consumer);observed.append(value)
            return value
        with patch.object(self.remote,'snapshot',side_effect=change_at_final),patch('engmem.scope.resolve',side_effect=AssertionError('local scope used')):
            self.assertEqual(coordinator.sync('ses_epoch',str(self.source.root))['state'],'GAP')
        self.assertEqual(revision(observed[1]),revision(observed[2]))
        self.assertTrue(observed[1]['privacy_complete']);self.assertFalse(observed[2]['privacy_complete'])
        self.assert_withdrawn(coordinator,'owner_scope_unavailable')

    def test_remote_capture_cycle_exception_withdraws_without_local_scope(self):
        from engmem.capture import Capture
        coordinator=self.coordinator();self.admit_episode(coordinator)
        capture=Capture.__new__(Capture);capture.cfg=coordinator.cfg;capture.store=coordinator.store
        capture.coordinator=coordinator;capture.directories=[str(self.source.root)]
        capture._legacy_settled=set();capture.skill_ledger=None;capture.progress=None
        capture.stats={'errors':0,'records_inserted':0,'sessions_synced':0,'cycles':0}
        capture.sessions=lambda:[{'id':'ses_epoch','location':{'directory':str(self.source.root)},'time':{'created':1,'updated':4}}]
        with patch.object(coordinator,'sync',side_effect=RuntimeError('fixture capture failure')),patch('engmem.capture.resolve',side_effect=AssertionError('local scope used')):
            result=capture._owner_cycle()
        self.assertEqual(len(result['errors']),1)
        self.assert_withdrawn(coordinator,'owner_scope_unavailable')

    def test_unreachable_remote_owner_keeps_admission_instead_of_withdrawing(self):
        from engmem.capture import Capture
        from engmem.coordinator import OwnerUnreachable
        coordinator=self.coordinator();self.admit_episode(coordinator)
        capture=Capture.__new__(Capture);capture.cfg=coordinator.cfg;capture.store=coordinator.store
        capture.coordinator=coordinator;capture.directories=[str(self.source.root)]
        capture._legacy_settled=set();capture.skill_ledger=None;capture.progress=None
        capture.stats={'errors':0,'records_inserted':0,'sessions_synced':0,'cycles':0}
        def listing():raise OwnerExportError('remote_owner_unavailable')
        capture.sessions=listing
        # The owner restarts: nothing answers on its loopback port.
        self.server.shutdown();self.server.server_close()
        result=capture._owner_cycle()
        self.assertTrue(result['errors'])
        with self.assertRaises(OwnerUnreachable):coordinator._scope_unavailable('ses_epoch')
        self.assertEqual(coordinator.store.admission('ses_epoch')['state'],'CURRENT')
        self.assertEqual(coordinator.store.q('SELECT status FROM episodes')[0][0],'current')
        self.assertEqual(coordinator.store.q("SELECT count(*) FROM deliveries WHERE action='delete'")[0][0],0)

    def test_bridge_remote_scope_initial_and_final_fences_never_resolve_local_directory(self):
        from engmem.bridge import Bridge
        coordinator=self.coordinator();self.admit_episode(coordinator)
        bridge=Bridge.__new__(Bridge);bridge.cfg=coordinator.cfg;bridge.store=coordinator.store
        bridge.cfg['opencode']['remote_owner']={'identity':self.owner}
        bridge.cfg['retrieval']['manual_recall']=True
        bridge.epoch=coordinator.epoch;bridge.owner=self.remote;bridge.refresh_config=lambda:None
        bridge.session_directory=lambda sid:str(self.source.root)
        bridge.router=Mock()
        bridge.router.frame.return_value=({'status':'available','sources':[]},{'tier':'fixture'})
        body={'directory':str(self.source.root),'session_id':'ses_epoch','query':'bounded retry','mode':'manual'}
        with patch('engmem.bridge.resolve',side_effect=AssertionError('local bridge scope used')),patch('engmem.scope.resolve',side_effect=AssertionError('local scope used')):
            frame,_=bridge.recall(body)
            self.assertEqual(frame['status'],'available')
            def change_scope(*args,**kwargs):
                self.scope_current=False
                return {'status':'available','sources':[]},{'tier':'fixture'}
            bridge.router.frame.side_effect=change_scope
            frame,_=bridge.recall(body)
            self.assertEqual(frame['status'],'unavailable');self.assertEqual(frame['sources'],[])
            bridge.router.frame.reset_mock()
            frame,_=bridge.recall(body)
            self.assertEqual(frame['reason'],'owner_scope_unavailable');bridge.router.frame.assert_not_called()

    def test_the_local_probe_sizes_messages_in_bytes_as_the_owner_does(self):
        """The owner's probe sums message bytes (Core: octet_length). The local probe summed characters before
        2026-11-08, reading every body to count them; non-ASCII text made the two disagree."""
        from unittest.mock import patch
        from engmem.sources import owner as owner_source, remote_owner
        source = self.source
        text = "原始 private fixture · 非 ASCII"
        source.session(); source.append(row=source.row(text))
        rows, real = [], owner_source.digest_bytes
        spy = lambda data: (rows.append(json.loads(data)), real(data))[1]
        with patch.object(owner_source, "digest_bytes", spy), patch.object(remote_owner, "digest_bytes", spy):
            self.remote.probe(["ses_epoch"]); source.reader.probe(["ses_epoch"])
        remote_messages, local_messages = rows[0][0][5], rows[1][0][5]
        self.assertEqual(local_messages, remote_messages)
        db = sqlite3.connect(source.path)
        size = sum(len(data.encode()) for (data,) in db.execute("SELECT data FROM session_message WHERE session_id='ses_epoch'"))
        db.close()
        self.assertEqual(local_messages[3], size)

    def test_complete_v2_raw_projection_replay_and_deleted_privacy_equal_local_reader(self):
        source = self.source
        source.session(); first = source.row("原始 private fixture")
        source.append(row=first)
        local, remote = source.reader.snapshot("ses_epoch"), self.remote.snapshot("ses_epoch")
        for field in ("session", "message_rows", "watermark", "journal", "mutations", "privacy_inputs", "gaps", "privacy_complete"):
            self.assertEqual(remote[field], local[field], field)
        self.assertEqual(remote["gaps"], [])
        self.assertTrue(remote["privacy_complete"])
        self.assertFalse(self.remote.legacy_origin("ses_epoch"))
        probe = self.remote.probe(["ses_epoch"])
        source.append(row=source.row("public revision"))
        changed = self.remote.snapshot("ses_epoch")
        self.assertNotEqual(probe, self.remote.probe(["ses_epoch"]))
        self.assertIn("原始 private fixture", json.dumps(changed["privacy_inputs"], ensure_ascii=False))
        source.append(row=source.row("public revision"), op="delete")
        deleted = self.remote.snapshot("ses_epoch")
        self.assertEqual(deleted["message_rows"], [])
        self.assertEqual(deleted["gaps"], [])
        self.assertIn("原始 private fixture", json.dumps(deleted["privacy_inputs"], ensure_ascii=False))

    def verdict(self, value):
        return {key: value[key] for key in owner_fixtures.OwnerEpochSnapshotTests.VERDICT}

    def material_requests(self):
        return [request for request in self.requests if "session_id" in request]

    def test_paged_owner_replays_a_long_journal_in_pages_and_resumes_after_its_head(self):
        from engmem.sources.owner import SnapshotConsumer
        source = self.source; source.session(); self.page_entries = 2
        for n in range(6):
            source.append(row=source.row(f"text {n}", mid=f"msg_{n % 3}"), linked=n >= 3)
        delivered = []
        consumer = SnapshotConsumer(); consumer.mutation = lambda sid, m: delivered.append(m)
        value = self.remote.snapshot("ses_epoch", consumer)
        local = source.reader.snapshot("ses_epoch")
        self.assertEqual(self.verdict(value), self.verdict(local))
        self.assertEqual(delivered, local["mutations"])
        self.assertEqual([r["journal_after"]["ses_epoch"]["revision"] for r in self.material_requests()], [0, 2, 4, 6])
        self.requests.clear(); source.append(row=source.row("later", mid="msg_9"))
        got = []
        resumed = SnapshotConsumer({"ses_epoch": value["watermark"]["journal_revision"]})
        resumed.mutation = lambda sid, m: got.append(m["message_id"])
        again = self.remote.snapshot("ses_epoch", resumed)
        self.assertEqual(got, ["msg_9"])
        self.assertEqual([r["journal_after"]["ses_epoch"]["revision"] for r in self.material_requests()], [7])
        self.assertEqual(self.verdict(again), self.verdict(source.reader.snapshot("ses_epoch")))

    def test_paged_owner_defers_an_ancestor_until_a_page_has_room(self):
        from engmem.sources.owner import SUMMARY
        source = self.source; self.page_entries = 1
        source.session("ses_parent"); source.append("ses_parent", row=source.row("parent", sid="ses_parent", mid="msg_parent"))
        source.session("ses_epoch", parent="ses_parent")
        for n in range(3):
            source.append(row=source.row(f"child {n}", mid=f"msg_{n}"))
        value = self.remote.snapshot("ses_epoch", SUMMARY)
        local = source.reader.snapshot("ses_epoch")
        self.assertEqual(self.verdict(value), self.verdict(local))
        self.assertEqual([a["session_id"] for a in value["ancestors"]], ["ses_parent"])
        first = self.material_requests()[0]
        self.assertNotIn("ses_parent", first["journal_after"])  # not yet known; the owner found it from the session row

    def test_paged_owner_refuses_a_cursor_from_another_chain(self):
        from engmem.sources.owner import SUMMARY
        source = self.source; source.session(); self.page_entries = 4
        source.append(row=source.row("first"))
        self.remote.snapshot("ses_epoch", SUMMARY)
        pre = f"owner-evidence/v2/{source.epoch['epoch_id']}/ses_epoch/"
        source.db.execute("DELETE FROM kv WHERE key>=? AND key<?", (pre, pre + "\uffff"))
        source.db.execute("DELETE FROM session_message"); source.heads.clear(); source.db.commit()
        source.append(event="session.renamed"); source.append(row=source.row("other")); source.append(row=source.row("more", mid="msg_more"))
        with self.assertRaisesRegex(OwnerExportError, "remote_owner_cursor_refused"):
            self.remote.snapshot("ses_epoch", SUMMARY)

    def test_owner_without_paging_still_serves_an_incremental_consumer(self):
        from engmem.sources.owner import SnapshotConsumer, SUMMARY
        source = self.source; source.session(); source.append(row=source.row("first"))
        cached = self.remote.snapshot("ses_epoch", SUMMARY)
        source.append(row=source.row("second", mid="msg_two"), linked=True)
        got = []
        consumer = SnapshotConsumer({"ses_epoch": cached["watermark"]["journal_revision"]})
        consumer.mutation = lambda sid, m: got.append(m["message_id"])
        value = self.remote.snapshot("ses_epoch", consumer)
        self.assertEqual(got, ["msg_two"])
        self.assertEqual(self.verdict(value), self.verdict(source.reader.snapshot("ses_epoch")))

    def test_incremental_capture_keeps_secrets_learned_from_folded_entries(self):
        coordinator = self.coordinator(); self.page_entries = 2; source = self.source
        source.session()
        source.append(row=source.row("Configure it", mid="msg_cfg", api_key="zetaVeryPrivateValue", time={"created": 1}))
        idle = source.row("", mid="msg_idle", kind="idle", outcome="success"); idle["seq"] = 2; source.append(row=idle)
        with patch("engmem.scope.resolve", side_effect=AssertionError("local scope used")):
            self.assertEqual(coordinator.sync("ses_epoch", str(source.root))["state"], "CURRENT")
            self.requests.clear()
            echo = source.row("The value is zetaVeryPrivateValue", mid="msg_echo", time={"created": 3}); echo["seq"] = 3; source.append(row=echo)
            self.assertEqual(coordinator.sync("ses_epoch", str(source.root))["state"], "CURRENT")
        # The second sync never read the journal from T0, yet the echo is still redacted.
        self.assertTrue(all(r["journal_after"]["ses_epoch"]["revision"] >= 3 for r in self.material_requests()))
        record = [r for r in coordinator.store.session_records("ses_epoch") if r.get("message_id") == "msg_echo"][0]
        self.assertNotIn("zetaVeryPrivateValue", json.dumps(record))
        self.assertIn("REDACTED", record["content"])

    def test_paged_consumer_behind_the_cache_window_is_replayed_from_the_first_entry(self):
        from engmem.sources import owner as O
        source = self.source; source.session(); self.page_entries = 2
        for n in range(5):
            source.append(row=source.row(f"text {n}", mid=f"msg_{n}"))
        self.remote.snapshot("ses_epoch", O.SUMMARY)  # caches the head, as a capture's scope check does
        got = []
        consumer = O.SnapshotConsumer({"ses_epoch": 2}); consumer.mutation = lambda sid, m: got.append(m["owner_proof"]["journal_revision"])
        with patch.object(O, "RECENT_FOLD_BYTES", 1):  # the window cannot reach back to revision 2
            self.remote._journal_cache.clear(); self.remote.snapshot("ses_epoch", O.SUMMARY)
            value = self.remote.snapshot("ses_epoch", consumer)
        self.assertEqual(got, [3, 4, 5, 6])
        self.assertEqual(self.verdict(value), self.verdict(source.reader.snapshot("ses_epoch")))

    def test_warmed_v2_prefix_tampering_is_reverified_and_remote_scope_false_denies(self):
        self.source.session(); self.source.append(row=self.source.row("fixture"))
        self.remote.snapshot("ses_epoch")
        self.scope_current = False
        value = self.remote.snapshot("ses_epoch")
        self.assertIn("owner_current_scope_unattested", {gap["code"] for gap in value["gaps"]})
        self.assertFalse(value["privacy_complete"])
        self.tamper = True
        with self.assertRaisesRegex(OwnerExportError, "owner_journal_integrity"):
            self.remote.snapshot("ses_epoch")

    def test_v2_missing_acp_and_full_output_cannot_admit_even_with_matching_current_revision(self):
        self.source.session()
        output = self.source.root / "locally-visible-output"
        output.write_bytes(b"historical fixture body")
        self.source.append(row=self.source.row(metadata={"truncated": True, "outputPath": str(output),
            "outputReceipt": {"version": 1, "bytes": output.stat().st_size,
                "sha256": hashlib.sha256(output.read_bytes()).hexdigest()}}))
        self.source.append(event="session.context.compressed")
        value = self.remote.snapshot("ses_epoch")
        self.assertIn("acp_cas_history_not_bound", {gap["code"] for gap in value["gaps"]})
        self.assertIn("truncated_output_privacy_unresolved", {item["code"] for item in value["privacy_excluded"]})
        self.assertFalse(value["privacy_complete"])
        captured = {"privacy_epoch": 2, "state": "CURRENT", "scope": self.source.scope,
            "owner_revision": revision(value)}
        self.assertEqual(evaluate(value, captured, self.source.scope)["state"], "GAP")
        self.assertFalse(evaluate(value, captured, self.source.scope)["allowed"])

    def test_exact_remote_full_output_enters_historical_privacy_and_tamper_is_refused(self):
        self.source.session();raw=b'historical remote producer bytes\n'
        metadata={'truncated':True,'outputPath':'/remote/tool-output/fixture',
            'outputReceipt':{'version':1,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}}
        self.source.append(row=self.source.row('visible preview',metadata=metadata))
        self.supplemental={'full_outputs':[{'path':metadata['outputPath'],
            'sha256':metadata['outputReceipt']['sha256'],'bytes':len(raw),
            'content_base64':base64.b64encode(raw).decode()}],'acp_history_checks':[]}
        value=self.remote.snapshot('ses_epoch')
        self.assertTrue(value['privacy_complete']);self.assertEqual(value['gaps'],[])
        self.assertIn(raw.decode(),[entry.get('text') for entry in value['privacy_inputs'] if isinstance(entry,dict)])
        # Recovery remains relevant after the visible projection is deleted.
        self.source.append(row=self.source.row('visible preview',metadata=metadata),op='delete')
        self.assertTrue(self.remote.snapshot('ses_epoch')['privacy_complete'])
        self.supplemental['full_outputs'][0]['content_base64']=base64.b64encode(b'tampered').decode()
        with self.assertRaisesRegex(OwnerExportError,'remote_full_output'):
            self.remote.snapshot('ses_epoch')

    def test_remote_acp_verdict_is_exact_material_and_entry_fingerprint_bound(self):
        self.source.session()
        check={'session_id':'ses_epoch','entry_fingerprints':['a'*64],
            'status':'verified','captures':1,'sources':1,'identities':1}
        self.supplemental={'full_outputs':[],'acp_history_checks':[check]}
        self.remote.snapshot('ses_epoch')
        self.assertEqual(self.remote.acp_reader.verify_history([{}],fingerprint=('a'*64,))['status'],'verified')
        with self.assertRaisesRegex(OwnerExportError,'unverified'):
            self.remote.acp_reader.verify_history([{}],fingerprint=('b'*64,))
        check['status']='unavailable';self.remote.snapshot('ses_epoch')
        with self.assertRaisesRegex(OwnerExportError,'unverified'):
            self.remote.acp_reader.verify_history([{}],fingerprint=('a'*64,))

    def test_native_shell_full_bytes_privacy_survives_deleted_projection_and_requires_tuple(self):
        self.source.session()
        raw=b'visible preview\n'+b'x'*300000+b'\nPRIVATE_NATIVE_HIDDEN_BYTES\n'
        receipt={'version':1,'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw),
            'session_id':'ses_epoch','shell_id':'sh_fixture','project_id':'fixture'}
        path='/remote/data/shell/fixture/sh_fixture.out'
        data={'type':'shell','output':{'output':'visible preview','truncated':True},
            'outputPath':path,'outputReceipt':receipt}
        row=self.source.row('visible preview',kind='shell',**data)
        self.source.append(row=row)
        self.supplemental={'full_outputs':[{'path':path,'sha256':receipt['sha256'],
            'bytes':len(raw),'content_base64':base64.b64encode(raw).decode(),
            **{key:receipt[key] for key in ('session_id','shell_id','project_id')}}]}
        before=self.remote.snapshot('ses_epoch')
        self.assertTrue(before['privacy_complete'])
        self.assertIn(raw.decode(),[part.get('text') for part in before['privacy_inputs'] if isinstance(part,dict)])
        self.source.append(row=row,op='delete')
        deleted=self.remote.snapshot('ses_epoch')
        self.assertTrue(deleted['privacy_complete'])
        self.assertIn(raw.decode(),[part.get('text') for part in deleted['privacy_inputs'] if isinstance(part,dict)])
        # Bytes verified once keep their verdict by sha256 after the body is evicted or rebound.
        self.supplemental['full_outputs'][0]['session_id']='ses_other'
        rebound=self.remote.snapshot('ses_epoch')
        self.assertTrue(rebound['privacy_complete'])
        self.assertIn(raw.decode(),[part.get('text') for part in rebound['privacy_inputs'] if isinstance(part,dict)])
        self.supplemental['full_outputs']=[]
        evicted=self.remote.snapshot('ses_epoch')
        self.assertTrue(evicted['privacy_complete'])
        self.assertIn(raw.decode(),[part.get('text') for part in evicted['privacy_inputs'] if isinstance(part,dict)])
        # A reader that never saw the bytes excludes them, and learns nothing from them.
        fresh=RemoteOwnerReader('http://127.0.0.1:'+str(self.server.server_port),'fixture',
            expected_identity=copy.deepcopy(self.owner),epoch=self.source.epoch).snapshot('ses_epoch')
        self.assertTrue(fresh['privacy_complete'])
        self.assertIn('truncated_output_privacy_unresolved',{item['code'] for item in fresh['privacy_excluded']})
        self.assertNotIn(raw.decode(),[part.get('text') for part in fresh['privacy_inputs'] if isinstance(part,dict)])

    def test_legacy_short_shell_and_tool_pages_remain_complete_but_native_clipped_shell_does_not(self):
        self.source.session()
        self.source.append(row=self.source.row('original short output',kind='shell',
            type='shell',output={'output':'original short output','truncated':False}))
        self.source.append(row=self.source.row(kind='assistant',mid='msg_read',
            content=[{'type':'tool','name':'read','state':{'status':'completed','metadata':{'truncated':True}}}]))
        self.assertTrue(self.remote.snapshot('ses_epoch')['privacy_complete'])
        self.source.append(row=self.source.row(kind='assistant',mid='msg_native',
            content=[{'type':'tool','name':'shell','state':{'status':'completed',
                'metadata':{'truncated':True},'content':[{'type':'text','text':'clipped preview'}]}}]))
        clipped=self.remote.snapshot('ses_epoch')
        self.assertTrue(clipped['privacy_complete'])
        self.assertIn('native_shell_output_unsealed',{item['code'] for item in clipped['privacy_excluded']})

    def test_malformed_output_receipt_is_privacy_gap_instead_of_crashing_reader(self):
        self.source.session()
        self.source.append(row=self.source.row(metadata={'truncated':True,
            'outputPath':'/remote/tool-output/fixture','outputReceipt':'malformed'}))
        value=self.remote.snapshot('ses_epoch')
        self.assertTrue(value['privacy_complete'])
        self.assertIn('truncated_output_privacy_unresolved',{item['code'] for item in value['privacy_excluded']})

    def test_generic_wrapper_seal_cannot_clear_supervisor_original_seal_gap(self):
        self.source.session();raw=b'supervisor bounded wrapper preview'
        metadata={'truncated':True,'outputPath':'/remote/tool-output/fixture',
            'outputReceipt':{'version':1,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()},
            'supervisor':{'outputSealGap':'native_original_receipt_unavailable'}}
        self.source.append(row=self.source.row('wrapper preview',metadata=metadata))
        self.supplemental={'full_outputs':[{'path':metadata['outputPath'],
            'sha256':metadata['outputReceipt']['sha256'],'bytes':len(raw),
            'content_base64':base64.b64encode(raw).decode()}]}
        value=self.remote.snapshot('ses_epoch')
        # The unsealed original is left out of memory; the displayed wrapper is the record.
        self.assertTrue(value['privacy_complete'])
        self.assertIn('native_shell_output_unsealed',{item['code'] for item in value['privacy_excluded']})
        self.assertNotIn('native_shell_output_unsealed',{gap['code'] for gap in value['gaps']})

    def test_v2_structural_missing_ancestor_remains_quarantined(self):
        self.source.session(); self.source.append(row=self.source.row(metadata={"opencode_trace_mailbox": {"sender": "ses_missing"}}))
        value = self.remote.snapshot("ses_epoch")
        self.assertEqual(value["ancestors"][0]["session_id"], "ses_missing")
        self.assertEqual(value["trust_state"], "LEGACY_QUARANTINED")
        self.assertFalse(value["privacy_complete"])
        self.assertFalse(evaluate(value, None, self.source.scope)["allowed"])


if __name__ == "__main__": unittest.main()
