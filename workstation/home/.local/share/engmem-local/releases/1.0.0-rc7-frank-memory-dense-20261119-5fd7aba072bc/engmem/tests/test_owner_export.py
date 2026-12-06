import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import unittest.mock
import sqlite3
import sys

from engmem.sources.owner import ACPReader, OwnerExportError, OwnerSnapshotReader, attachment, digest_bytes, full_output, origin_edges, projected_message, read_bound, trace_event


class OwnerRecoveryTests(unittest.TestCase):
    def test_admitted_attachment_ignores_current_file(self):
        message = {"id": "msg_1", "files": [{"data": base64.b64encode(b"admitted").decode(),
                    "mime": "text/plain", "source": {"type": "uri", "uri": "file:///changed"}}]}
        value = attachment(message, 0)
        self.assertEqual(value["content_bytes"], b"admitted")
        self.assertEqual(value["sha256"], digest_bytes(b"admitted"))
        self.assertTrue(value["privacy_admission_required"])

    def test_attachment_bad_base64_and_budget(self):
        for data in ("!!!!", base64.b64encode(b"1234").decode()):
            with self.assertRaises(OwnerExportError):
                attachment({"id": "m", "files": [{"data": data}]}, 0, maximum=3)

    def test_read_rejects_leaf_and_parent_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "file").write_text("data")
            (root / "alias").symlink_to(root / "file")
            (root / "sub").symlink_to(root, target_is_directory=True)
            for name in ("alias", "sub/file", "../file", "/etc/passwd"):
                with self.assertRaises((OSError, OwnerExportError)):
                    read_bound(root, name)

    def test_output_requires_matching_immutable_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "out").write_bytes(b"original")
            metadata = {"outputPath": str(root / "out"), "outputReceipt": {
                "version": 1, "bytes": 8, "sha256": digest_bytes(b"original")}}
            self.assertEqual(full_output(metadata, output_root=root)["content_bytes"], b"original")
            (root / "out").write_bytes(b"changed!")
            with self.assertRaisesRegex(OwnerExportError, "mismatch"):
                full_output(metadata, output_root=root)
            with self.assertRaises(OwnerExportError):
                full_output({"outputPath": "/etc/passwd"}, output_root=root)

    def test_trace_revisions_are_distinct_and_hash_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            (root / "events").mkdir()
            (root / "state/schema.json").write_text(json.dumps({"workspace": "/owner", "workspaceID": "ws"}))
            names = []
            for version in ("first", "edited"):
                payload = json.dumps({"id": "msg_same", "content": version}).encode()
                sha = digest_bytes(payload)
                folder = root / "blobs" / sha[:2]
                folder.mkdir(parents=True, exist_ok=True)
                (folder / sha).write_bytes(payload)
                body = {"schema": 1, "workspaceID": "ws", "type": "message.persisted",
                        "host": {"sessionID": "ses_s", "messageID": "msg_same"},
                        "payload": {"ref": "blob_" + sha, "sha256": sha, "bytes": len(payload)}}
                raw = json.dumps(body, separators=(",", ":"))
                ref = "evt_" + hashlib.sha256(raw.encode()).hexdigest()
                (root / "events" / (ref + ".json")).write_text(raw[:-1] + ',"at":1,"ref":' + json.dumps(ref) + '}')
                names.append(ref + ".json")
            versions = [trace_event(root, name) for name in names]
            self.assertEqual(versions[0]["canonical_message_id"], versions[1]["canonical_message_id"])
            self.assertNotEqual(versions[0]["source_revision"], versions[1]["source_revision"])
            self.assertFalse(versions[0]["independent_evidence"])
            p = root / "events" / names[0]
            p.write_text(p.read_text().replace("message.persisted", "tool.after"))
            with self.assertRaisesRegex(OwnerExportError, "integrity"):
                trace_event(root, names[0])

    def test_origin_requires_structural_owner_metadata(self):
        self.assertEqual(origin_edges({"content": "from secret task ses_a"}), [])
        self.assertEqual(origin_edges({"metadata": {"opencode_trace_mailbox": {"sender": "ses_a"}}})[0]["kind"], "peer_mailbox")


class ACPHistoryCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);root=Path(self.tmp.name)
        self.cas=root/'cas';base=self.cas/'main'/'ident';(base/'sources').mkdir(parents=True)
        (base/'state.json').write_text(json.dumps({'hash':'h','state':{'sources':{'a':{'revision':'r1'}}}}))
        (base/'sources/r1.json').write_text('[]');self.source=base/'sources/r1.json'
        self.calls=root/'calls';helper=root/'helper.py'
        helper.write_text('import json,sys\nopen(%r,"a").write("x")\nprint(json.dumps({"status":"verified"}))\n' % str(self.calls))
        exe=Path(sys.executable).resolve()
        self.reader=ACPReader(exe,helper,self.cas,helper_sha256=hashlib.sha256(helper.read_bytes()).hexdigest(),executable_sha256=hashlib.sha256(exe.read_bytes()).hexdigest())
        self.history=[{'binding':{'scope':'main'},'identity':'ident','revision':1}]
    def count(self):return len(self.calls.read_text()) if self.calls.exists() else 0
    def test_verdict_reused_only_while_every_read_file_is_unchanged(self):
        self.reader.verify_history(self.history);self.reader.verify_history(self.history);self.assertEqual(self.count(),1)
        self.source.write_text('[1]');self.reader.verify_history(self.history);self.assertEqual(self.count(),2)
        (self.cas/'main/ident/state.json').unlink();self.reader.verify_history(self.history);self.assertEqual(self.count(),3)
        self.reader.verify_history(self.history+self.history);self.assertEqual(self.count(),4)
    def test_journal_fingerprint_identifies_request(self):
        f=('a'*64,)
        self.reader.verify_history(self.history,fingerprint=f);self.reader.verify_history(self.history,fingerprint=f)
        self.assertEqual(self.count(),1)
        self.reader.verify_history(self.history,fingerprint=('b'*64,));self.assertEqual(self.count(),2)
        self.source.write_text('[1]');self.reader.verify_history(self.history,fingerprint=f);self.assertEqual(self.count(),3)


class OwnerSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "owner.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
        CREATE TABLE session_v2(id TEXT PRIMARY KEY,directory TEXT,parent_id TEXT,fork_session_id TEXT,metadata TEXT,time_updated INTEGER);
        CREATE TABLE session_message(id TEXT PRIMARY KEY,session_id TEXT,type TEXT,seq INTEGER,time_created INTEGER,time_updated INTEGER,data TEXT);
        CREATE TABLE event_sequence(aggregate_id TEXT PRIMARY KEY,seq INTEGER);
        CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);
        INSERT INTO session_v2 VALUES('ses_test','/fixture',NULL,NULL,'{}',1);
        INSERT INTO session_message VALUES('msg_a','ses_test','user',0,1,1,'{"text":"first"}');
        INSERT INTO event_sequence VALUES('ses_test',0);
        """)
        self.db.commit()

    def journal(self, *, sequence=0, revision=1, start=True):
        scope = {"account_id": "a", "project_id": "p", "workspace_id": "w", "repo_id": None,
                 "branch": None, "worktree_id": "w", "trust_domain": "fixture"}
        body = {"schema": 1, "session_id": "ses_test", "revision": revision, "event_seq": sequence,
                "event_type": "session.created", "previous_sha256": None,
                "scope_observation": {"status": "ATTESTED", "scope": scope},
                "coverage_start": {"prior_history_available": start}}
        sha = digest_bytes(json.dumps(body, separators=(",", ":")).encode())
        entry = {**body, "sha256": sha}
        head = {"revision": revision, "sha256": sha, "event_seq": sequence, "scope_observation": body["scope_observation"]}
        for key, value in ((f"entry/{revision:016}", entry), ("head", head)):
            self.db.execute("INSERT INTO kv VALUES(?,?)", ("owner-evidence/v1/ses_test/" + key, json.dumps(value, separators=(",", ":"))))
        self.db.commit()

    def test_legacy_not_silently_current_and_message_hash_detects_update(self):
        reader = OwnerSnapshotReader(self.path)
        before = reader.snapshot("ses_test")
        self.assertIn("owner_journal_not_started", {g["code"] for g in before["gaps"]})
        self.db.execute("UPDATE session_message SET data=?", ('{"text":"edited"}',))
        self.db.commit()
        after = reader.snapshot("ses_test")
        self.assertNotEqual(before["watermark"], after["watermark"])
        self.assertEqual(after["session"]["time_updated"], 1)

    def test_legacy_origin_reads_only_the_epoch_head(self):
        epoch = {"epoch_id": "memepoch_" + "a" * 64, "t0_unix_ms": 1000, "receipt_sha256": "b" * 64}
        reader = OwnerSnapshotReader(self.path, epoch=epoch)
        self.assertTrue(reader.legacy_origin("ses_test"))  # journal never started in this epoch
        key = f"owner-evidence/v2/{epoch['epoch_id']}/ses_test/head"
        for trust, legacy in (("LEGACY_QUARANTINED", True), ("TRUSTED_POST_T0", False)):
            self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, json.dumps({"epoch": epoch, "trust_state": trust})))
            self.db.commit()
            self.assertIs(reader.legacy_origin("ses_test"), legacy)
        # A head bound to another epoch is left to the full snapshot.
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, json.dumps({"epoch": {**epoch, "t0_unix_ms": 2}, "trust_state": "LEGACY_QUARANTINED"})))
        self.db.commit()
        self.assertFalse(reader.legacy_origin("ses_test"))
        self.assertFalse(OwnerSnapshotReader(self.path).legacy_origin("ses_test"))
        with self.assertRaises(OwnerExportError):
            reader.legacy_origin("../ses_test")

    def test_integrity_and_explicit_start_gap(self):
        self.journal(sequence=9, start=False)
        result = OwnerSnapshotReader(self.path).snapshot("ses_test")
        self.assertIn("owner_history_before_journal_unavailable", {g["code"] for g in result["gaps"]})
        self.assertIn("owner_journal_behind_projection", {g["code"] for g in result["gaps"]})
        self.db.execute("UPDATE kv SET value=replace(value,'session.created','session.deleted') WHERE key LIKE '%/entry/%'")
        self.db.commit()
        with self.assertRaisesRegex(OwnerExportError, "integrity"):
            OwnerSnapshotReader(self.path).snapshot("ses_test")

    def test_complete_new_owner_chain_and_no_database_writes(self):
        self.journal()
        before = self.path.read_bytes()
        result = OwnerSnapshotReader(self.path).snapshot("ses_test")
        self.assertTrue(result["consistent"])
        self.assertEqual(result["gaps"], [])
        self.assertEqual(before, self.path.read_bytes())

    def test_unknown_parent_cannot_be_assumed_public(self):
        self.journal()
        self.db.execute("UPDATE session_v2 SET parent_id='ses_missing'")
        self.db.commit()
        result = OwnerSnapshotReader(self.path).snapshot("ses_test")
        self.assertEqual(result["ancestors"][0]["session_id"], "ses_missing")
        self.assertIn("owner_session_deleted_or_missing", {g["code"] for g in result["ancestors"][0]["gaps"]})

    def test_row_budget_is_hard_failure(self):
        with self.assertRaisesRegex(OwnerExportError, "row_budget"):
            OwnerSnapshotReader(self.path, max_rows=0).snapshot("ses_test")

    def test_parent_journal_start_and_sequence_gaps_survive_child_export(self):
        self.journal(sequence=9, start=False)
        self.db.execute("INSERT INTO session_v2 VALUES('ses_child','/fixture','ses_test',NULL,'{}',1)")
        self.db.commit()
        result = OwnerSnapshotReader(self.path).snapshot("ses_child")
        gaps = {g["code"] for g in result["ancestors"][0]["gaps"]}
        self.assertIn("owner_history_before_journal_unavailable", gaps)
        self.assertIn("owner_journal_behind_projection", gaps)

    def test_ancestor_cycle_is_not_skipped_as_duplicate(self):
        self.journal()
        self.db.execute("UPDATE session_v2 SET parent_id='ses_test'")
        self.db.commit()
        result = OwnerSnapshotReader(self.path).snapshot("ses_test")
        self.assertIn("owner_ancestor_cycle", {g["code"] for g in result["gaps"]})

    def test_reconstruct_native_message_uses_owner_columns(self):
        value = projected_message({"id": "msg_owner", "type": "user", "session_id": "ses_owner",
                   "time_updated": 50, "data": {"id": "forged", "type": "assistant", "text": "test"}})
        self.assertEqual((value["id"], value["type"], value["sessionID"]), ("msg_owner", "user", "ses_owner"))
        self.assertNotIn("time", value)


class OwnerEpochSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'owner.db'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE session_v2(id TEXT PRIMARY KEY,directory TEXT,parent_id TEXT,fork_session_id TEXT,metadata TEXT);
        CREATE TABLE session_message(id TEXT PRIMARY KEY,session_id TEXT,type TEXT,seq INTEGER,time_created INTEGER,time_updated INTEGER,data TEXT);
        CREATE TABLE event_sequence(aggregate_id TEXT PRIMARY KEY,seq INTEGER);
        CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);''')
        self.epoch = {'epoch_id':'qualification_v2','t0_unix_ms':1,'receipt_sha256':'a'*64}
        self.scope = dict(account_id='candidate',project_id='p',workspace_id=str(self.root),repo_id=None,branch=None,worktree_id=str(self.root),trust_domain='qualification')
        self.obs = dict(status='ATTESTED',scope=self.scope,directory=str(self.root),proof={'kind':'owner_non_git_observation'})
        self.heads = {}
        self.reader = OwnerSnapshotReader(self.path,epoch=self.epoch)

    def packed(self, value):
        return json.dumps(value,separators=(',',':'),ensure_ascii=False)

    def session(self, sid='ses_epoch', parent=None):
        self.db.execute('INSERT INTO session_v2 VALUES(?,?,?,?,?)',(sid,str(self.root),parent,None,'{}'))
        self.append(sid)

    def row(self, text='initial', sid='ses_epoch', mid='msg_one', kind='user', **data):
        return dict(id=mid,session_id=sid,type=kind,seq=1,time_created=1,time_updated=1,data={'text':text,**data})

    def append(self, sid='ses_epoch', row=None, op='upsert', event='session.synthetic', linked=False, **extra):
        payload=extra.pop('payload',None)
        old = self.heads.get(sid)
        revision = (old or {}).get('revision',0)+1
        native = self.db.execute('SELECT * FROM session_v2 WHERE id=?',(sid,)).fetchone()
        native = dict(zip(('id','directory','parent_id','fork_session_id','metadata'),native)) if native else None
        if native: native['metadata'] = json.loads(native['metadata'])
        changes=[]
        if row:
            prior=self.db.execute('SELECT * FROM session_message WHERE id=?',(row['id'],)).fetchone()
            prior=dict(zip(('id','session_id','type','seq','time_created','time_updated','data'),prior)) if prior else None
            if prior: prior['data']=json.loads(prior['data'])
            raw=self.packed(row); h=digest_bytes(raw.encode())
            changes=[dict(op=op,message_id=row['id'],row_json=raw,source_hash=h,source_sequence=row['seq'],source_revision=f'{revision}:{h}',scope=self.scope,origin={'kind':'native_admission'},trust_status='TRUSTED_POST_T0',derived_from=[])]
            if op=='upsert':
                changes[0].update(prior_row_json=self.packed(prior) if prior and not linked else None,prior_source_hash=digest_bytes(self.packed(prior).encode()) if prior else None)
                self.db.execute('INSERT OR REPLACE INTO session_message VALUES(?,?,?,?,?,?,?)',(*[row[k] for k in ('id','session_id','type','seq','time_created','time_updated')],self.packed(row['data'])))
            else: self.db.execute('DELETE FROM session_message WHERE id=?',(row['id'],))
        nullhash=digest_bytes(b'null')
        body=dict(schema=2,epoch=self.epoch,session_id=sid,revision=revision,event_seq_before=revision-2,event_seq_after=revision-1,event_seq=revision-1,event_id=f'evt_{sid}_{revision}',event_type=event,previous_sha256=(old or {}).get('sha256'),observed_at_ms=revision,scope_observation=self.obs,trust_state='TRUSTED_POST_T0',before_session=native,after_session=native,baseline=None if old else {'trust_status':'TRUSTED_POST_T0','message_ids':[]},message_mutations=changes,frame_revision={'before_sha256':nullhash,'after_sha256':nullhash,'value':None},source_gaps=extra.pop('source_gaps',[]),event=payload,**extra)
        body['sha256']=digest_bytes(self.packed(body).encode())
        head=dict(revision=revision,sha256=body['sha256'],event_seq=revision-1,epoch=self.epoch,scope_observation=self.obs,trust_state=body['trust_state'])
        pre=f"owner-evidence/v2/{self.epoch['epoch_id']}/{sid}/"
        self.db.execute('INSERT OR REPLACE INTO kv VALUES(?,?)',(pre+f'entry/{revision:016}',self.packed(body)))
        self.db.execute('INSERT OR REPLACE INTO kv VALUES(?,?)',(pre+'head',self.packed(head)))
        self.db.execute('INSERT OR REPLACE INTO event_sequence VALUES(?,?)',(sid,revision-1))
        self.db.commit();self.heads[sid]=head
        return body

    def test_revision_delete_replay_and_proof_stays_immutable(self):
        self.session();first=self.row('old secret');self.append(row=first)
        before=self.reader.snapshot('ses_epoch');proof=before['mutations'][0]['owner_proof']
        revised=self.row('public revision');self.append(row=revised)
        after=self.reader.snapshot('ses_epoch')
        self.assertEqual(after['gaps'],[])
        self.assertEqual(proof,after['mutations'][0]['owner_proof'])
        self.assertNotEqual(before['watermark'],after['watermark'])
        self.assertIn('old secret',json.dumps(after['privacy_inputs']))
        self.append(row=revised,op='delete')
        final=self.reader.snapshot('ses_epoch')
        self.assertEqual(final['message_rows'],[])
        self.assertEqual(final['gaps'],[])
        self.assertTrue(final['privacy_complete'])

    def test_resumed_read_equals_fresh_full_read(self):
        self.session();self.append(row=self.row('first'))
        self.reader.snapshot('ses_epoch')
        self.append(row=self.row('second revision'));self.append(row=self.row('third', mid='msg_two'))
        resumed=self.reader.snapshot('ses_epoch');fresh=OwnerSnapshotReader(self.path,epoch=self.epoch).snapshot('ses_epoch')
        drop=lambda v:{k:x for k,x in v.items() if k!='observed_at'}
        self.assertEqual(drop(resumed),drop(fresh));self.assertEqual(resumed['gaps'],[])

    VERDICT=('gaps','watermark','scope_observation','trust_state','privacy_complete','deleted','row_provenance',
             'message_rows','ancestors','native_scope_admission_verified','epoch','session','last_session','privacy_excluded')

    def test_live_head_observation_time_keeps_incremental_replay(self):
        from engmem.sources import owner as O
        self.session();self.obs={**self.obs,'observed_at':1};self.append(row=self.row('first'))
        self.append(row=self.row('second', mid='msg_two'));self.reader.snapshot('ses_epoch',O.SUMMARY)
        # Each owner append re-observes scope; only its time changes.
        self.obs={**self.obs,'observed_at':2};self.append(row=self.row('third', mid='msg_three'))
        replayed=[];delivered=[]
        consumer=O.SnapshotConsumer({'ses_epoch':3});consumer.mutation=lambda sid,m:delivered.append(m['message_id'])
        real=O.verified_object
        with unittest.mock.patch.object(O,'verified_object',lambda raw:(replayed.append(raw),real(raw))[1]):
            resumed=self.reader.snapshot('ses_epoch',consumer)
        self.assertEqual(len(replayed),1);self.assertEqual(delivered,['msg_three'])
        fresh=OwnerSnapshotReader(self.path,epoch=self.epoch).snapshot('ses_epoch')
        self.assertEqual({k:resumed[k] for k in self.VERDICT},{k:fresh[k] for k in self.VERDICT})
        self.assertEqual(resumed['gaps'],[])

    def test_journal_cache_is_bounded_by_fold_bytes(self):
        from engmem.sources import owner as O
        self.session();self.append(row=self.row('first'))
        self.reader.snapshot('ses_epoch')
        self.assertEqual(self.reader._journal_cache,{})  # a full replay is never cached
        self.reader.snapshot('ses_epoch',O.SUMMARY)
        size=self.reader._journal_cache['ses_epoch'][1].size();self.reader._journal_cache.clear()
        with unittest.mock.patch.object(O,'JOURNAL_CACHE_BYTES',size-1):
            self.reader.snapshot('ses_epoch',O.SUMMARY);self.assertNotIn('ses_epoch',self.reader._journal_cache)
        with unittest.mock.patch.object(O,'JOURNAL_CACHE_BYTES',size):
            self.reader.snapshot('ses_epoch',O.SUMMARY);self.assertIn('ses_epoch',self.reader._journal_cache)
            other=O._Fold('TRUSTED_POST_T0',None);other.row_bytes={'msg':1}
            self.reader._journal_cache['ses_other']=(('ses_other',),other)
            self.reader.snapshot('ses_epoch',O.SUMMARY)
            self.assertEqual(list(self.reader._journal_cache),['ses_epoch'])

    def test_incremental_folds_equal_a_full_replay_at_every_revision(self):
        from engmem.sources import owner as O
        self.session();delivered=[];entries=[]
        steps=[dict(row=self.row('first')),dict(row=self.row('first revised'),linked=True),
               dict(row=self.row('second',mid='msg_two')),dict(row=self.row('second revised',mid='msg_two')),
               dict(row=self.row('first revised'),op='delete'),dict(row=self.row('third',mid='msg_three'),linked=True),
               dict(row=self.row('third again',mid='msg_three'),linked=True)]
        since=1
        for n,step in enumerate(steps):
            self.append(**step)
            if n%2:self.reader.snapshot('ses_epoch',O.SUMMARY)  # caches ahead of the consumer
            consumer=O.SnapshotConsumer({'ses_epoch':since})
            consumer.mutation=lambda sid,m:delivered.append(m)
            consumer.entry=lambda sid,e:entries.append(e['revision'])
            resumed=self.reader.snapshot('ses_epoch',consumer)
            fresh=OwnerSnapshotReader(self.path,epoch=self.epoch).snapshot('ses_epoch')
            self.assertEqual({k:resumed[k] for k in self.VERDICT},{k:fresh[k] for k in self.VERDICT})
            self.assertEqual(delivered,fresh['mutations'])
            since=resumed['watermark']['journal_revision']
        self.assertEqual(entries,list(range(2,len(steps)+2)))
        self.assertEqual(delivered,fresh['mutations'])
        self.assertEqual(resumed['gaps'],[])

    def test_linked_before_image_must_be_the_last_journaled_revision(self):
        from engmem.sources import owner as O
        self.session();self.append(row=self.row('first'));self.append(row=self.row('second'),linked=True)
        self.assertEqual(self.reader.snapshot('ses_epoch')['gaps'],[])
        pre=f"owner-evidence/v2/{self.epoch['epoch_id']}/ses_epoch/"
        for prior,code in (('f'*64,'owner_revision_before_image_mismatch'),(None,'owner_revision_before_image_missing')):
            saved=dict(self.heads['ses_epoch']);raw_head=self.db.execute('SELECT value FROM kv WHERE key=?',(pre+'head',)).fetchone()[0]
            body=self.append(row=self.row('third'),linked=True)
            body['message_mutations'][0]['prior_source_hash']=prior
            body.pop('sha256');body['sha256']=digest_bytes(self.packed(body).encode())
            self.db.execute('UPDATE kv SET value=? WHERE key=?',(self.packed(body),pre+f"entry/{body['revision']:016}"))
            head=json.loads(self.db.execute('SELECT value FROM kv WHERE key=?',(pre+'head',)).fetchone()[0])
            self.db.execute('UPDATE kv SET value=? WHERE key=?',(self.packed({**head,'sha256':body['sha256']}),pre+'head'));self.db.commit()
            with self.assertRaisesRegex(OwnerExportError,code):
                OwnerSnapshotReader(self.path,epoch=self.epoch).snapshot('ses_epoch',O.SUMMARY)
            self.db.execute('DELETE FROM kv WHERE key=?',(pre+f"entry/{body['revision']:016}",))
            self.db.execute('UPDATE kv SET value=? WHERE key=?',(raw_head,pre+'head'));self.db.commit()
            self.heads['ses_epoch']=saved

    def test_consumer_behind_a_cached_fold_gets_its_window_or_a_full_replay(self):
        from engmem.sources import owner as O
        self.session();self.append(row=self.row('first'))
        for n in range(4):self.append(row=self.row(f'next {n}',mid=f'msg_{n}'))
        def deliver(since):
            got=[];consumer=O.SnapshotConsumer({'ses_epoch':since})
            consumer.mutation=lambda sid,m:got.append(m['owner_proof']['journal_revision'])
            self.reader.snapshot('ses_epoch',consumer);return got
        self.reader.snapshot('ses_epoch',O.SUMMARY)
        self.assertEqual(deliver(3),[4,5,6])
        with unittest.mock.patch.object(O,'RECENT_FOLD_BYTES',1):
            self.reader._journal_cache.clear();self.reader.snapshot('ses_epoch',O.SUMMARY)
            self.assertEqual(deliver(3),[4,5,6])  # beyond the window: replayed from T0, delivered after 3
        self.assertEqual(deliver(6),[])

    def test_cached_fold_only_continues_its_own_chain(self):
        from engmem.sources import owner as O
        self.session();self.append(row=self.row('first'));self.reader.snapshot('ses_epoch',O.SUMMARY)
        pre=f"owner-evidence/v2/{self.epoch['epoch_id']}/ses_epoch/"
        # Another history of the same length, then one more entry: it does not continue the cached head.
        for key, in self.db.execute('SELECT key FROM kv WHERE key>=? AND key<?',(pre,pre+'\uffff')).fetchall():
            self.db.execute('DELETE FROM kv WHERE key=?',(key,))
        self.db.execute('DELETE FROM session_message');self.heads.clear();self.db.commit()
        self.append(event='session.renamed');self.append(row=self.row('other'));self.append(row=self.row('more',mid='msg_more'))
        with self.assertRaisesRegex(OwnerExportError,'owner_journal_integrity'):
            self.reader.snapshot('ses_epoch',O.SUMMARY)
        self.assertEqual(OwnerSnapshotReader(self.path,epoch=self.epoch).snapshot('ses_epoch',O.SUMMARY)['gaps'],[])

    def test_changed_cached_prefix_is_fully_reverified(self):
        self.session();self.append(row=self.row('original'));self.append(row=self.row('later'))
        self.reader.snapshot('ses_epoch')
        prefix=f"owner-evidence/v2/{self.epoch['epoch_id']}/ses_epoch/"
        raw=self.db.execute('SELECT value FROM kv WHERE key=?',(prefix+'entry/0000000000000002',)).fetchone()[0]
        self.db.execute('UPDATE kv SET value=? WHERE key=?',(raw.replace('original','tampered'),prefix+'entry/0000000000000002'));self.db.commit()
        with self.assertRaises(OwnerExportError):self.reader.snapshot('ses_epoch')

    def terminal_delete(self):
        self.session();row=self.row('deleted original history');self.append(row=row)
        seq=self.heads['ses_epoch']['event_seq']+1
        event={'id':'evt_deleted','type':'session.deleted','data':{'sessionID':'ses_epoch'},
               'durable':{'aggregateID':'ses_epoch','seq':seq,'version':2}}
        body=self.append(row=row,op='delete',event='session.deleted',payload=event)
        body['event_id']=event['id'];body['after_session']=None
        self.rewrite_terminal(body)
        self.db.execute('DELETE FROM session_v2');self.db.execute('DELETE FROM event_sequence');self.db.commit()
        return body

    def rewrite_terminal(self,body):
        body={k:v for k,v in body.items() if k!='sha256'}
        body['sha256']=digest_bytes(self.packed(body).encode())
        prefix=f"owner-evidence/v2/{self.epoch['epoch_id']}/ses_epoch/"
        head={**self.heads['ses_epoch'],'sha256':body['sha256']}
        self.db.execute('UPDATE kv SET value=? WHERE key=?',(self.packed(body),prefix+f"entry/{body['revision']:016}"))
        self.db.execute('UPDATE kv SET value=? WHERE key=?',(self.packed(head),prefix+'head'))
        self.db.commit();self.heads['ses_epoch']=head

    def test_native_deleted_sequence_is_absent_but_terminal_proof_replays(self):
        body=self.terminal_delete();value=self.reader.snapshot('ses_epoch')
        self.assertTrue(value['deleted']);self.assertTrue(value['privacy_complete'])
        self.assertEqual(value['gaps'],[]);self.assertEqual(value['message_rows'],[])
        self.assertEqual(value['watermark']['event_seq'],-1)
        self.assertEqual(value['journal'][-1]['sha256'],digest_bytes(self.packed({k:v for k,v in body.items() if k!='sha256'}).encode()))
        self.assertIn('deleted original history',json.dumps(value['privacy_inputs']))

    def test_missing_live_sequence_is_still_a_gap(self):
        self.session();self.append(row=self.row());self.db.execute('DELETE FROM event_sequence');self.db.commit()
        value=self.reader.snapshot('ses_epoch')
        self.assertFalse(value['deleted']);self.assertFalse(value['privacy_complete'])
        self.assertIn('owner_journal_behind_projection',{g['code'] for g in value['gaps']})

    def test_terminal_delete_requires_exact_durable_native_identity(self):
        import copy
        original=self.terminal_delete()
        changes=[('type','session.updated'),('id','evt_foreign'),('data',{'sessionID':'ses_foreign'}),
                 ('durable',{'aggregateID':'ses_foreign','seq':original['event_seq'],'version':2}),
                 ('durable',{'aggregateID':'ses_epoch','seq':original['event_seq']+1,'version':2}),
                 ('durable',{'aggregateID':'ses_epoch','seq':original['event_seq'],'version':1})]
        for key,value in changes:
            with self.subTest(key=key,value=value):
                body=copy.deepcopy(original);body['event'][key]=value;self.rewrite_terminal(body)
                result=self.reader.snapshot('ses_epoch')
                self.assertFalse(result['deleted']);self.assertFalse(result['privacy_complete'])
                self.assertIn('owner_journal_behind_projection',{g['code'] for g in result['gaps']})

    def test_deleted_cursor_cannot_hide_resurrection_or_remaining_messages(self):
        self.terminal_delete()
        self.db.execute('INSERT INTO session_v2 VALUES(?,?,?,?,?)',('ses_epoch',str(self.root),None,None,'{}'));self.db.commit()
        self.assertFalse(self.reader.snapshot('ses_epoch')['privacy_complete'])
        self.db.execute('DELETE FROM session_v2');row=self.row('unlogged residue')
        self.db.execute('INSERT INTO session_message VALUES(?,?,?,?,?,?,?)',(*[row[k] for k in ('id','session_id','type','seq','time_created','time_updated')],self.packed(row['data'])));self.db.commit()
        result=self.reader.snapshot('ses_epoch')
        self.assertFalse(result['deleted']);self.assertFalse(result['privacy_complete'])
        self.assertIn('owner_projection_outside_journal',{g['code'] for g in result['gaps']})

    def test_delete_is_terminal_and_cannot_erase_existing_gaps(self):
        import copy
        original=self.terminal_delete()
        for change in ({'source_gaps':[{'code':'owner_event_sequence_gap'}]},
                       {'after_session':original['before_session']}, {'before_session':{'id':'ses_foreign'}},
                       {'trust_state':'LEGACY_QUARANTINED'}):
            with self.subTest(change=change):
                body=copy.deepcopy(original);body.update(change);self.rewrite_terminal(body)
                result=self.reader.snapshot('ses_epoch');self.assertFalse(result['privacy_complete'])
        self.rewrite_terminal(original)
        self.append(event='owner.runtime_frames')
        self.db.execute('DELETE FROM event_sequence');self.db.commit()
        result=self.reader.snapshot('ses_epoch')
        self.assertFalse(result['deleted']);self.assertFalse(result['privacy_complete'])

    def test_deleted_journal_tampering_is_an_integrity_error(self):
        self.terminal_delete()
        self.db.execute("UPDATE kv SET value=replace(value,'session.deleted','session.updated') WHERE key LIKE '%/entry/%'");self.db.commit()
        with self.assertRaisesRegex(OwnerExportError,'owner_journal_integrity'):
            self.reader.snapshot('ses_epoch')

    def test_deleted_cursor_with_a_different_live_sequence_still_denies(self):
        body=self.terminal_delete()
        self.db.execute('INSERT INTO event_sequence VALUES(?,?)',('ses_epoch',body['event_seq']+1));self.db.commit()
        result=self.reader.snapshot('ses_epoch')
        self.assertFalse(result['privacy_complete'])
        self.assertIn('owner_journal_behind_projection',{g['code'] for g in result['gaps']})

    def test_probe_is_stable_and_changes_with_every_owner_input(self):
        self.session();self.session('ses_parent');self.append(row=self.row())
        probe=lambda:self.reader.probe(['ses_epoch','ses_parent'])
        first=probe();self.assertEqual(first,probe())
        seen={first}
        self.append(row=self.row('second revision'));seen.add(probe())
        self.append('ses_parent');seen.add(probe())
        self.db.execute('UPDATE session_message SET data=?',(self.packed({'text':'unlogged'}),));self.db.commit();seen.add(probe())
        self.db.execute('INSERT INTO kv VALUES(?,?)',('session-frames/ses_epoch','{"frame":1}'));self.db.commit();seen.add(probe())
        self.db.execute("UPDATE session_v2 SET metadata='{\"privacy\":\"private\"}' WHERE id='ses_epoch'");self.db.commit();seen.add(probe())
        self.assertEqual(len(seen),6)
        with self.assertRaises(OwnerExportError):self.reader.probe(['../ses_epoch'])
        self.assertIsNone(OwnerSnapshotReader(self.path).probe(['ses_epoch']))

    def test_epoch_namespace_never_retrusts_old_projection(self):
        self.session();self.append(row=self.row())
        epoch={**self.epoch,'epoch_id':'other_epoch'}
        result=OwnerSnapshotReader(self.path,epoch=epoch).snapshot('ses_epoch')
        self.assertEqual(result['trust_state'],'LEGACY_QUARANTINED')
        self.assertIn('owner_epoch_journal_not_started',{g['code'] for g in result['gaps']})

    def test_owner_mutation_outside_journal_denied(self):
        self.session();self.append(row=self.row())
        self.db.execute('UPDATE session_message SET data=?',(self.packed({'text':'unlogged'}),));self.db.commit()
        result=self.reader.snapshot('ses_epoch')
        self.assertIn('owner_projection_outside_journal',{g['code'] for g in result['gaps']})
        self.assertFalse(result['privacy_complete'])

    def test_opaque_attachment_and_truncation_are_not_clean(self):
        self.session();self.append(row=self.row(files=[{'data':base64.b64encode(b'private bytes').decode(),'mime':'image/png'}]))
        self.append(row=self.row(metadata={'truncated':True,'outputPath':'/arbitrary'}))
        result=self.reader.snapshot('ses_epoch')
        self.assertTrue({'attachment_privacy_bytes_unresolved','truncated_output_privacy_unresolved'} <= {g['code'] for g in result['privacy_excluded']})
        self.assertEqual(result['gaps'],[])
        self.assertTrue(result['privacy_complete'])

    def test_step_snapshot_file_paths_are_inline_text_not_attachments(self):
        # An assistant step that changed files records snapshot.files as path strings.
        self.session();self.append(row=self.row(snapshot={'start':'a'*40,'end':'b'*40,'files':['packages/tui/test/x.test.tsx']}))
        result=self.reader.snapshot('ses_epoch')
        self.assertNotIn('attachment_privacy_bytes_unresolved',{g['code'] for g in result['gaps']})
        self.assertTrue(result['privacy_complete'])

    def test_page_limit_truncation_is_complete_but_receipt_without_body_is_not(self):
        # Native read/grep/list page limits: the recorded content is complete.
        self.session();self.append(row=self.row(metadata={'truncated':True}))
        result=self.reader.snapshot('ses_epoch')
        self.assertNotIn('truncated_output_privacy_unresolved',{g['code'] for g in result['gaps']})
        self.assertTrue(result['privacy_complete'])
        # A byte-bounded result names its retained body; without it the body is excluded.
        receipt={'version':1,'sha256':'a'*64,'bytes':10}
        self.append(row=self.row(metadata={'truncated':True,'outputReceipt':receipt}))
        result=self.reader.snapshot('ses_epoch')
        self.assertIn('truncated_output_privacy_unresolved',{g['code'] for g in result['privacy_excluded']})
        self.assertTrue(result['privacy_complete'])

    def test_deleted_text_attachment_remains_in_privacy_prescan(self):
        self.session();row=self.row(files=[{'data':base64.b64encode(b'.env secret=4321').decode(),'mime':'text/plain','name':'.env'}])
        self.append(row=row);self.append(row=row,op='delete')
        result=self.reader.snapshot('ses_epoch')
        self.assertEqual(result['gaps'],[])
        self.assertIn('.env secret=4321',json.dumps(result['privacy_inputs']))

    def file_row(self, part, **kwargs):
        return self.row(kind='assistant', content=[{'type':'tool','id':'call_file','name':'webfetch',
            'state':{'status':'completed','input':{'url':'https://example.test/image'},
                     'content':[part]}}], **kwargs)

    def test_native_tool_image_is_an_explicit_privacy_gap(self):
        self.session()
        part={'type':'file','uri':'data:image/png;base64,'+base64.b64encode(b'opaque').decode(),
              'mime':'image/png','name':'https://example.test/image'}
        self.append(row=self.file_row(part))
        before=self.path.read_bytes(); result=self.reader.snapshot('ses_epoch')
        # An image cannot be inspected as text: it is excluded, never the whole session.
        self.assertIn('file_part_privacy_bytes_unresolved',{g['code'] for g in result['privacy_excluded']})
        self.assertTrue(result['privacy_complete']);self.assertEqual(before,self.path.read_bytes())
        self.assertEqual(result['message_rows'][0]['data']['content'][0]['state']['content'][0],part)

    def test_native_text_file_recovers_private_deleted_and_revised_before_images(self):
        from engmem.privacy import Redactor
        self.session()
        original=self.file_row({'type':'file','uri':'data:text/plain;charset=utf-8;base64,'+
            base64.b64encode(b'/private\nAPI_KEY=mediaSmallSecret').decode(), 'mime':'text/plain','name':'note.txt'})
        self.append(row=original);self.append(row=self.file_row({'type':'text','text':'public replacement'}))
        self.append(row=self.file_row({'type':'text','text':'public replacement'}),op='delete')
        before=self.path.read_bytes(); result=self.reader.snapshot('ses_epoch')
        self.assertEqual(result['gaps'],[]); self.assertTrue(result['privacy_complete'])
        self.assertEqual(result['message_rows'],[]);self.assertEqual(before,self.path.read_bytes())
        recovered=[v for v in result['privacy_inputs'] if isinstance(v,dict) and v.get('kind')=='native_admitted_file_part']
        self.assertTrue(recovered);self.assertEqual(recovered[0]['text'],'/private\nAPI_KEY=mediaSmallSecret')
        redactor=Redactor(b'x'*32);redactor.learn(result['privacy_inputs'])
        self.assertNotIn('mediaSmallSecret',redactor.text('Echo mediaSmallSecret'))
        self.assertTrue(redactor.private_message(recovered[0]['text']))

    def test_native_file_rejects_opaque_invalid_and_unbound_representations(self):
        from engmem.sources.owner import _privacy_material
        from unittest.mock import patch
        valid={'type':'file','mime':'text/plain','uri':'data:text/plain;base64,'+base64.b64encode(b'plain').decode()}
        parts=[{**valid,'mime':'image/png'}, {**valid,'uri':'file:///etc/passwd'},
               {**valid,'mime':'text/plain;charset=utf-16'},
               {**valid,'mime':'text/plain;charset=us-ascii'},
               {**valid,'uri':'https://example.test/private.txt'}, {**valid,'uri':'data:text/html;base64,cGxhaW4='},
               {**valid,'uri':'data:text/plain,plain'}, {**valid,'uri':'data:text/plain;base64,!!!!'},
               {**valid,'uri':'data:text/plain;gzip;base64,cGxhaW4='},
               {**valid,'uri':'data:text/plain;base64,/w=='}, {'type':'file'},
               {**valid,'uri':'data:text/plain;base64,'+base64.b64encode(b'x'*33).decode()}]
        class BoundedReader: max_bytes=32
        with patch('builtins.open',side_effect=AssertionError('must not open original URI')):
            for part in parts:
                with self.subTest(part=part):
                    gaps=[];recovered=[];excluded=[]
                    _privacy_material({'content':[part]},BoundedReader(),gaps,recovered,excluded=excluded)
                    self.assertEqual(gaps,[]);self.assertEqual(recovered,[])
                    self.assertEqual(excluded,[{'code':'file_part_privacy_bytes_unresolved'}])
            gaps=[];recovered=[]
            _privacy_material({'metadata':{'type':'file','description':'unrelated descriptor'},'content':[valid]},BoundedReader(),gaps,recovered)
            self.assertEqual(gaps,[]);self.assertEqual(recovered[0]['text'],'plain')

    def test_unknown_private_ancestor_cannot_be_washed(self):
        self.session('ses_child',parent='ses_unknown')
        result=self.reader.snapshot('ses_child')
        self.assertEqual(result['trust_state'],'LEGACY_QUARANTINED')
        self.assertFalse(result['privacy_complete'])
        self.assertIn('legacy_ancestor_quarantined',{g['code'] for g in result['gaps']})

    def test_structural_cross_task_origin_requires_parent_export(self):
        self.session();self.append(row=self.row(metadata={'opencode_trace_mailbox':{'sender':'ses_missing'}}))
        result=self.reader.snapshot('ses_epoch')
        self.assertFalse(result['privacy_complete'])
        self.assertEqual(result['ancestors'][0]['session_id'],'ses_missing')

    def test_acp_not_mistaken_for_native_atomic_history(self):
        self.session();self.append(event='session.context.compressed')
        result=self.reader.snapshot('ses_epoch')
        self.assertIn('acp_cas_history_not_bound',{g['code'] for g in result['gaps']})
        self.assertFalse(result['privacy_complete'])

    def test_frame_write_outside_journal_denied(self):
        self.session();self.db.execute('INSERT INTO kv VALUES(?,?)',('session-frames/ses_epoch','{"version":1}'));self.db.commit()
        self.assertIn('owner_frames_outside_journal',{g['code'] for g in self.reader.snapshot('ses_epoch')['gaps']})

    def test_unresolved_intent_fails_closed(self):
        self.session()
        self.append(event='owner.coverage_intent',payload={'surface':'acp','operation_id':'acp_1','operation':'read','binding':{}})
        value=self.reader.snapshot('ses_epoch')
        self.assertIn('owner_acp_coverage_intent_unresolved',{g['code'] for g in value['gaps']})
        self.assertFalse(value['privacy_complete'])

    def test_completion_requires_same_binding_and_official_verifier(self):
        self.session()
        binding={'scope':'main','hostSessionID':'ses_epoch','workspace':str(self.root)}
        payload={'surface':'acp','operation_id':'acp_1','operation':'read','binding':binding}
        self.append(event='owner.coverage_intent',payload=payload)
        self.append(event='owner.coverage_completed',payload={**payload,'outcome':'completed','originals':[]})
        value=self.reader.snapshot('ses_epoch')
        self.assertIn('acp_cas_history_not_bound',{g['code'] for g in value['gaps']})
        self.assertNotIn('owner_acp_coverage_intent_unresolved',{g['code'] for g in value['gaps']})

    def test_foreign_completion_cannot_resolve_intent(self):
        self.session()
        payload={'surface':'acp','operation_id':'acp_1','operation':'read','binding':{'hostSessionID':'ses_epoch'}}
        self.append(event='owner.coverage_intent',payload=payload)
        self.append(event='owner.coverage_completed',payload={**payload,'binding':{'hostSessionID':'ses_foreign'},'outcome':'completed'})
        gaps={g['code'] for g in self.reader.snapshot('ses_epoch')['gaps']}
        self.assertTrue({'owner_coverage_completion_unresolved','owner_acp_coverage_intent_unresolved'} <= gaps)

class ACPArtifactTests(unittest.TestCase):
    def test_pinned_executable_replacement_detected_before_and_after_run(self):
        from unittest.mock import patch
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); executable=root/'bun'; helper=root/'helper'
            executable.write_bytes(b'qualified-executable');helper.write_bytes(b'qualified-helper')
            reader=ACPReader(executable,helper,root,executable_sha256=digest_bytes(executable.read_bytes()),
                             helper_sha256=digest_bytes(helper.read_bytes()))
            response=subprocess.CompletedProcess([],0,b'{"status":"verified"}',b'')
            with patch('engmem.sources.owner.subprocess.run',return_value=response) as run:
                self.assertEqual(reader.verify_history([])['status'],'verified')
                executable.write_bytes(b'replaced-executable')
                with self.assertRaisesRegex(OwnerExportError,'artifact_changed'):reader.verify_history([])
                self.assertEqual(run.call_count,1)
            executable.write_bytes(b'qualified-executable')
            def replace_during_run(*args,**kwargs):
                executable.write_bytes(b'replaced-during-run')
                return response
            reader._history_cache.clear()  # a fresh verification must actually run the helper
            with patch('engmem.sources.owner.subprocess.run',side_effect=replace_during_run):
                with self.assertRaisesRegex(OwnerExportError,'artifact_changed'):reader.verify_history([])

if __name__ == "__main__":
    unittest.main()
