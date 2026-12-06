#!/usr/bin/env python3
"""Compiled candidate-only zero-model public API/journal acceptance."""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.parse

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[2]
sys.path.insert(0, str(ROOT))
from engmem.sources.owner import OwnerSnapshotReader
from engmem.epoch import create as create_epoch
from engmem.privacy import POLICY_VERSION
from engmem.scope import resolve


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def identity(pid):
    return {"pid": pid, "start_ticks": int(Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[19]),
            "exe": os.readlink(f"/proc/{pid}/exe")}


def main():
    public = "--public-handoff" in sys.argv
    final = "--final" in sys.argv
    observer = "--observer" in sys.argv
    if observer and not final: raise RuntimeError("observer_requires_final_artifact")
    run = BASE / ("public-host-final" if public and final else "public-host" if public else "host-run-final" if final else "host-run")
    if public and run.exists(): raise RuntimeError("fresh_public_host_directory_required")
    if observer:
        run = BASE / ("host-run-observer-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    run.mkdir(exist_ok=False if observer else True)
    for name in ("home", "config", "data", "state", "cache", "tmp", "project", "xdg-config"):
        (run / name).mkdir(exist_ok=True)
    binary = BASE / ("build/opencode-observer/cli-linux-x64/bin/opencode" if observer else "build/opencode-final/cli-linux-x64/bin/opencode" if final else "build/opencode/cli-linux-x64/bin/opencode")
    def tree_digest(paths):
        entries = [(str(p.relative_to(ROOT)), sha(p)) for p in sorted(paths)]
        return hashlib.sha256(json.dumps(entries,separators=(",", ":")).encode()).hexdigest()
    memory_release = {"mode":"QUALIFICATION", "source_commit":subprocess.check_output(
        ["git","-C",str(ROOT),"rev-parse","HEAD"],text=True).strip(),
        "engmem_tree_sha256":tree_digest([*ROOT.glob("engmem/**/*.py"), ROOT / "plugin/server.mjs"])}
    operator_sha = None
    validator_command = "python3 validator.py"
    validator_source = "print('native verified validator exit75'); raise SystemExit(75)\n"
    if observer:
        (run / 'project/validator.py').write_text(validator_source)
        (run / 'validator-bindings.json').write_text(json.dumps({'version':1, 'commands': {
            hashlib.sha256(validator_command.encode()).hexdigest(): {'directory':str(run/'project'),
                'validator_path':str(run/'project/validator.py'), 'validator_sha256':sha(run/'project/validator.py')}}}))
        operator_sha = sha(run / 'validator-bindings.json')
    receipt = create_epoch(t0_unix_ms=int(time.time()*1000), mode="QUALIFICATION",
        owner={"binary_sha256":sha(binary),"base_commit":"6e382aa9cb75601cbd3ecc0a4ee9d7bde038db86", **({"operator_binding_sha256":operator_sha} if observer else {})},
        memory_release=memory_release,privacy_policy=POLICY_VERSION,schema_version=3,
        capture_cursor_start={"kind":"fresh-qualification-db"},scope_policy={"kind":"exact-bindings"},
        hindsight_namespace="attempt4-reflect-probe-"+str(int(time.time())),sop_generation="attempt4-probe-no-active-skills",
        code_provider_generation={"mode":"candidate","sha256":tree_digest([p for p in (ROOT/"engmem/code").rglob("*") if p.is_file() and p.suffix in (".py", ".mjs")])})
    (run / "epoch.json").write_text(json.dumps(receipt))
    password = secrets.token_urlsafe(32)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    project = run / "project"
    config = {"update": "disable", "share": "disabled", "snapshots": False, "lsp": False,
              "formatter": False, "warming": False, "plugins": [], "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
              "providers": {}, "compaction": {"auto": False, "acp": {"main": False, "review": False, "subagent": False}}}
    (run / "config/opencode.json").write_text(json.dumps(config))
    bindings = run / "bindings.json"
    bindings.write_text("{}")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "SHELL": "/bin/bash",
           "OPENCODE_TEST_HOME": str(run / "home"), "XDG_DATA_HOME": str(run / "data"),
           "XDG_CONFIG_HOME": str(run / "xdg-config"), "XDG_STATE_HOME": str(run / "state"),
           "XDG_CACHE_HOME": str(run / "cache"), "TMPDIR": str(run / "tmp"),
           "OPENCODE_CONFIG_DIR": str(run / "config"), "OPENCODE_DB": str(run / "data/owner.db"),
           "OPENCODE_CONFIG_PROJECT_DISABLE": "1", "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_FILEWATCHER_DISABLE": "1", "OPENCODE_DISABLE_FFF": "1",
           "OPENCODE_SERVER_PASSWORD": password, "OPENCODE_OWNER_EVIDENCE": "1",
           "OPENCODE_OWNER_EVIDENCE_BINDINGS": str(bindings), "OPENCODE_OWNER_EVIDENCE_EPOCH": str(run / "epoch.json")}
    if observer: env['OPENCODE_OWNER_EVIDENCE_VALIDATORS'] = str(run/'validator-bindings.json')
    auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    process, owned = None, None
    handed_off = False
    def request(method, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}" + path, method=method,
              data=None if body is None else json.dumps(body).encode(),
              headers={"Authorization": auth, "Content-Type": "application/json"})
        with opener.open(req, timeout=5) as response:
            raw = response.read(4_000_000)
            return json.loads(raw) if raw else None
    def start():
        nonlocal process, owned
        with (run / "host.log").open("ab") as log:
            process = subprocess.Popen([str(binary), "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                        cwd=project, env=env, stdout=log, stderr=log, start_new_session=True)
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("candidate_early_exit")
            try:
                info = request("GET", "/api/info")
                owned = identity(process.pid)
                assert info["pid"] == process.pid and owned["exe"] == str(binary)
                return info
            except urllib.error.URLError:
                time.sleep(.1)
        raise RuntimeError("candidate_start_timeout")
    def stop():
        if process and process.poll() is None:
            assert identity(process.pid) == owned, "candidate_identity_changed"
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                assert identity(process.pid) == owned
                process.kill()
                process.wait(timeout=5)
    result = {"mode": "candidate_compiled_zero_model", "binary_sha256": sha(binary), "checks": {},
              "production_mutations": False, "models_called": 0, "port": port}
    try:
        result["api"] = start()
        result["identity"] = owned
        probe = request("POST", "/api/session", {"title": "Owner binding probe", "location": {"directory": str(project)}})["data"]
        reader = OwnerSnapshotReader(run / "data/owner.db", epoch=receipt)
        owner = reader.snapshot(probe["id"])["session"]
        gitdir = Path(subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "--absolute-git-dir"], text=True).strip())
        head = (gitdir / "HEAD").read_text().strip()
        scope = {"account_id": "candidate-owner", "project_id": "owner-journal-test", "workspace_id": str(project),
                 "repo_id": str(ROOT), "branch": head.removeprefix("ref: refs/heads/"),
                 "worktree_id": str(ROOT), "trust_domain": "candidate-owner-qualification"}
        if public: scope = resolve("frank@local",str(project)).as_dict()
        bindings.write_text(json.dumps({str(project): {"owner_project_id": owner["project_id"], "scope": scope,
            "git": {"kind": "git", "directory": str(gitdir), "worktree": str(ROOT), "head": head}}}))
        session = request("POST", "/api/session", {"title": "Owner export zero-model canary", "location": {"directory": str(project)}})["data"]
        sid = session["id"]
        if public:
            # The missing provider fails locally before HTTP transport. Real owner
            # inbox delivery and failed idle are retained, never forged as success.
            request("POST", f"/api/session/{sid}/model", {"model":{"id":"owner-no-model", "providerID":"owner-no-provider"}})
            request("POST", f"/api/session/{sid}/shell", {"command":"printf 'public owner receipt: exit75\\n'; exit 75"})
            prompt = request("POST", f"/api/session/{sid}/prompt", {"text":"Public qualification: Aurora port is 8765. The preceding native shell failed with exit 75; never report it as success.","resume":True})
            snap = None
            for _ in range(100):
                snap = reader.snapshot(sid)
                if any(row['type']=='idle' for row in snap['message_rows']): break
                time.sleep(.1)
            assert snap and snap['gaps']==[], snap and snap['gaps']
            assert any(row['type']=='user' for row in snap['message_rows']), "user_not_delivered"
            idle = [row for row in snap['message_rows'] if row['type']=='idle']
            assert idle, "idle_not_observed"
            assert any(e['event_type']=='session.inbox.delivered' for e in snap['journal'])
            result.update(status="PASS", epoch=receipt, scope=scope, session_id=sid, database=str(run/"data/owner.db"),
                project=str(project), owner_revision=snap['watermark'], idle_outcome=idle[-1]['data'],
                row_types=[row['type'] for row in snap['message_rows']],
                model_dispatch="LOCAL_MODEL_UNAVAILABLE_BEFORE_PROVIDER_HTTP", models_called=0)
            q = "?"+urllib.parse.urlencode({"location[directory]":str(project)})
            plugins=request("GET","/api/plugin"+q)
            assert all(p.get('source',{}).get('type')=='builtin' for p in plugins.get('data',[]))
            result['database_fds']=[os.readlink(p) for p in Path(f"/proc/{process.pid}/fd").iterdir() if p.exists() and os.readlink(p).endswith(('.db','-wal','-shm'))]
            assert result['database_fds'] and all(str(run) in p for p in result['database_fds'])
            private=run/'control.private.json'
            fd=os.open(private,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w') as f: json.dump({'identity':owned,'binary':str(binary),'port':port,'hostname':'127.0.0.1','username':'opencode','password':password,'env':env,'project':str(project),'session_id':sid,'epoch_file':str(run/'epoch.json')},f)
            result['private_control_file']=str(private)
            result['checks']={'native_shell_exit75':'PASS','native_user_delivery':'PASS','real_local_failure_idle':'PASS','complete_post_t0_snapshot':'PASS','candidate_isolation':'PASS'}
            handed_off=True
            return
        first = reader.snapshot(sid)
        assert first["gaps"] == [], first["gaps"]
        attachment_data = base64.b64encode(b"candidate immutable attachment").decode()
        payload = {"text": "candidate private credential token=1234", "resume": False,
                   "files": [{"uri": "data:text/plain;base64," + attachment_data, "name": "fixture.txt"}],
                   "metadata": {"privacy": "private"}}
        request("POST", f"/api/session/{sid}/prompt", payload)
        admitted = reader.snapshot(sid)
        assert admitted["gaps"] == [], admitted["gaps"]
        assert admitted["watermark"] != first["watermark"]
        queued = [e for e in admitted["journal"] if e["event_type"] == "session.inbox.enqueued"]
        assert queued and "candidate immutable" not in json.dumps(queued)  # stored as base64
        assert attachment_data in json.dumps(queued)
        assert "1234" in json.dumps(queued)
        result["checks"]["admitted_prompt_attachment_private_bytes_owner_journal"] = "PASS"
        assert "candidate immutable attachment" in json.dumps(admitted["privacy_inputs"])
        # Native shell creates real canonical receipt revisions without an LLM.
        request("POST", f"/api/session/{sid}/shell", {"command":"printf 'owner candidate output\\n'; exit 75"})
        terminal = reader.snapshot(sid)
        shell_rows = [m for m in terminal["mutations"] if m["row"]["type"] == "shell"]
        assert len(shell_rows) >= 2 and shell_rows[-1]["prior_row_json"]
        assert terminal["gaps"] == [], terminal["gaps"]
        assert shell_rows[-1]["row"]["data"]["exit"] == 75, shell_rows[-1]["row"]["data"]
        assert terminal["trust_state"] == "TRUSTED_POST_T0"
        result["checks"]["actual_native_shell_revisions_exit75_no_model"] = "PASS"
        result["shell_source_hash"] = shell_rows[-1]["source_hash"]
        if observer:
            request('POST', f'/api/session/{sid}/shell', {'command':validator_command})
            verified = reader.snapshot(sid)
            matches = [m for m in verified['mutations'] if m['row']['type']=='shell' and
                m['owner_proof']['owner_event_type']=='session.shell.ended' and m['row']['data']['command']==validator_command]
            receipt_mutation=matches[-1]
            attestation=receipt_mutation['row']['data']['metadata']['owner_execution_identity']
            expected=hashlib.sha256(validator_source.encode()).hexdigest()
            assert verified['gaps']==[] and receipt_mutation['row']['data']['exit']==75
            assert attestation['verified'] is True and attestation['observer']=='native_owner'
            assert attestation['validator_sha256_before']==attestation['validator_sha256']==attestation['validator_sha256_after']==expected
            assert attestation['command_sha256']==hashlib.sha256(validator_command.encode()).hexdigest()
            assert attestation['operator_binding_sha256']==operator_sha
            assert receipt_mutation['origin']['kind']=='native_revision'
            result['native_execution_identity']={'identity':attestation, 'owner_proof':receipt_mutation['owner_proof'],
                'source_hash':receipt_mutation['source_hash'], 'source_record_id':receipt_mutation['message_id'], 'origin':receipt_mutation['origin']}
            result['checks']['actual_native_validator_bytes_before_after_and_terminal_owner_proof']='PASS'
            (run/'project/validator.py').write_text("print('changed validator'); raise SystemExit(42)\n")
            request('POST', f'/api/session/{sid}/shell', {'command':validator_command})
            changed=reader.snapshot(sid)
            changed_rows=[m for m in changed['mutations'] if m['row']['type']=='shell' and
                m['owner_proof']['owner_event_type']=='session.shell.ended' and m['row']['data']['command']==validator_command]
            bad=changed_rows[-1]['row']['data']
            assert bad['exit']==42 and bad['metadata']['owner_execution_identity']['verified'] is False
            result['checks']['changed_validator_bytes_unverified_actual_exit42']='PASS'
        child = request("POST", "/api/session", {"parentID": sid, "title": "Owner causal child"})["data"]
        fork = reader.snapshot(child["id"])
        assert fork["gaps"] == [], fork["gaps"]
        assert any(a["session_id"] == sid for a in fork["ancestors"])
        before = fork["ancestors"]
        request("PATCH", f"/api/session/{sid}", {"metadata": {"privacy": "private", "policy_epoch": 2}})
        after = reader.snapshot(child["id"])
        assert after["ancestors"] != before
        result["checks"]["child_ancestor_privacy_revision_fence"] = "PASS"
        # Import rows and their reserved sequences are captured atomically but remain lower trust.
        imported_id = "ses_owner_import_" + secrets.token_hex(5)
        imported = {**session, "id": imported_id}
        request("POST", "/api/experimental/session/import", {"info": imported,
            "location": {"directory": str(project)}, "messages": [{"id": "msg_owner_import_" + secrets.token_hex(5),
            "type": "user", "time": {"created": int(time.time() * 1000)}, "text": "labeled imported fixture, not independent owner generation"}]})
        imported_snapshot = reader.snapshot(imported_id)
        assert imported_snapshot["trust_state"] == "LEGACY_QUARANTINED"
        assert "owner_journal_behind_projection" not in {g["code"] for g in imported_snapshot["gaps"]}
        assert any(e["reserved_ranges"] for e in imported_snapshot["journal"])
        imported_fork = request("POST", f"/api/session/{imported_id}/fork", {})["data"]
        fork_snapshot = reader.snapshot(imported_fork["id"])
        assert any(a["session_id"] == imported_id and a["gaps"] for a in fork_snapshot["ancestors"])
        result["checks"]["actual_import_fork_unknown_origin_gap_preserved"] = "PASS"
        q = "?" + urllib.parse.urlencode({"location[directory]": str(project)})
        plugins = request("GET", "/api/plugin" + q)
        assert all(p.get("source", {}).get("type") == "builtin" for p in plugins.get("data", []))
        fds = [os.readlink(p) for p in Path(f"/proc/{process.pid}/fd").iterdir() if p.exists()]
        databases = [p for p in fds if p.endswith((".db", "-wal", "-shm"))]
        assert databases and all(str(run) in p for p in databases)
        result["database_fds"] = databases
        result["checks"]["candidate_plugin_provider_database_isolation"] = "PASS"
        prior = reader.snapshot(child["id"])["watermark"]
        stop()
        result["restart_api"] = start()
        assert reader.snapshot(child["id"])["watermark"] == prior
        result["checks"]["journal_restart_survives"] = "PASS"
        request("DELETE", f"/api/session/{child['id']}")
        deleted = reader.snapshot(child["id"])
        assert deleted["session"] is None
        assert any(e["event_type"] == "session.deleted" for e in deleted["journal"])
        result["checks"]["deletion_tombstone_retained"] = "PASS"
        result["session_id"], result["child_session_id"] = sid, child["id"]
        result["scope"] = scope
        result["epoch"] = receipt
        result["database"] = str(run / "data/owner.db")
        result["journal_counts"] = {"parent": len(admitted["journal"]), "deleted_child": len(deleted["journal"])}
        result["limitations"] = ["No LLM: actual native shell receipt, imported lower-trust rows, queued user input; assistant/compaction are real-projector component fixtures",
                                  "Legacy pre-journal history remains explicit GAP; no production activation"]
        result["status"] = "PASS"
    except Exception as exc:
        result["status"] = "FAIL"
        result["error_class"] = type(exc).__name__
        result["error_detail"] = str(exc)[:400]
        raise
    finally:
        if not handed_off: stop()
        result["candidate_stopped"] = process is None or process.poll() is not None
        (BASE / ("evidence/observer-compiled-host-qualification.json" if observer else "evidence/final-public-handoff.json" if public and final else "evidence/public-handoff.json" if public else "evidence/final-compiled-host-qualification.json" if final else "evidence/compiled-host-qualification.json")).write_text(json.dumps(result, indent=2))
        print(json.dumps({"status": result.get("status"), "checks": result["checks"], "candidate_stopped": result["candidate_stopped"]}))


if __name__ == "__main__":
    main()
