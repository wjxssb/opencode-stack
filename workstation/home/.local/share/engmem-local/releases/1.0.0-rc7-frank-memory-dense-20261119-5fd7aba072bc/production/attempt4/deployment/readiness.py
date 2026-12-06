"""Read-only readiness for the managed OpenCode owner cutover.

Does not set T0, update routing/configuration, activate a release, or stop a
service. A previously saved result never authorizes a later process identity.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.parse
import urllib.request

BASE = Path(__file__).resolve().parent
REPO = BASE.parents[2]
HOME = Path.home()
RUNTIME = HOME/".local/share/opencode-runtime/current"
CONFIG = HOME/".config/opencode/opencode.jsonc"
REGISTRATION = HOME/".local/state/opencode/service.json"
SERVICE_CONFIG = HOME/".config/opencode/service.json"
LOCATION = '?location%5Bdirectory%5D=%2Fhome%2Ffrank'


def sha(p):
    h = hashlib.sha256()
    with Path(p).open("rb") as file:
        for chunk in iter(lambda: file.read(1<<20), b""):
            h.update(chunk)
    return h.hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def review_output(value, release=None):
    output = Path(value).absolute()
    if output.parent.resolve() != output.parent or not output.parent.is_dir():
        raise ValueError("physical_readiness_receipt_parent_required")
    if release is not None and output.is_relative_to(Path(release).absolute()):
        raise ValueError("review_receipt_must_be_outside_immutable_release")
    return output


def native_get(registration, path):
    auth = base64.b64encode(("opencode:"+registration["password"]).encode()).decode()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(registration["url"]+path, headers={"Authorization": "Basic "+auth})
    with opener.open(request, timeout=5) as response:
        body = response.read(16_000_001)
    if len(body) > 16_000_000:
        raise ValueError("native_response_bound")
    return json.loads(body)


def process(pid):
    root = Path("/proc")/str(pid)
    fields = (root/"stat").read_text().rsplit(")", 1)[1].split()
    fds = []
    for item in (root/"fd").iterdir():
        try:
            name = os.readlink(item)
            if name.endswith((".db", ".db-wal", ".db-shm")):
                fds.append(name)
        except OSError:
            pass
    return {"pid": pid, "start_ticks": int(fields[19]), "exe": os.readlink(root/"exe"),
            "exe_sha256": sha(root/"exe"), "db_fds": sorted(set(fds))}


def loaded_locations(value):
    """0bf's public contract exposes directory only, never workspaceID.

    RcMap keys retain workspaces internally, but PublicRef omits that field.
    Duplicate public directories are consequently ambiguous and cannot be
    queried safely through the directory-only location middleware.
    """
    if not isinstance(value,list) or len(value)>128:
        raise ValueError('bounded_complete_native_location_inventory_required')
    directories=[]
    for ref in value:
        if not isinstance(ref,dict) or set(ref)!={'directory'} or not isinstance(ref['directory'],str) or not Path(ref['directory']).is_absolute():
            raise ValueError('actual_native_directory_only_PublicRef_required')
        directories.append(ref['directory'])
    if len(set(directories))!=len(directories):
        raise ValueError('ambiguous_loaded_workspace_locations_cannot_prove_global_ordinary_PTY_idle')
    return sorted(directories)


def ordinary_pty_snapshot(registration,expected_owner,*,getter=None,observer=None):
    """Bounded read-only global ordinary-PTY observation on existing graphs.

    The final inventory must be identical. In particular, a hidden workspace
    graph cannot be mistaken for its default-directory graph: querying it
    would create an extra public entry, so this fence rejects that snapshot.
    Persistent terminal lookup is deliberately absent because it may claim
    ownership. The exact guarded SDK handoff handles that separate subsystem.
    """
    get=getter or native_get;identity=observer or process
    active_before=get(registration,'/api/session/active')['data']
    if not isinstance(active_before,dict):raise ValueError('actual_global_native_active_session_Record_required')
    before=loaded_locations(get(registration,'/api/debug/location'))
    inventory=[]
    for directory in before:
        value=get(registration,'/api/pty?'+urllib.parse.urlencode({'location[directory]':directory}))
        if not isinstance(value,dict) or value.get('location')!={'directory':directory} or not isinstance(value.get('data'),list) or len(value['data'])>4096:
            raise ValueError('actual_scoped_native_ordinary_PTY_response_required')
        ptys=[]
        for pty in value['data']:
            if not isinstance(pty,dict) or not isinstance(pty.get('id'),str) or not pty['id'] or pty.get('status') not in ('running','exited'):
                raise ValueError('actual_native_ordinary_PTY_status_required')
            ptys.append({'id':pty['id'],'status':pty['status'],**({'pid':pty['pid']} if type(pty.get('pid')) is int else {})})
        value=get(registration,'/api/shell?'+urllib.parse.urlencode({'location[directory]':directory}))
        if not isinstance(value,dict) or value.get('location')!={'directory':directory} or not isinstance(value.get('data'),list) or len(value['data'])>4096:
            raise ValueError('actual_scoped_native_running_Shell_response_required')
        shells=[]
        for shell in value['data']:
            if not isinstance(shell,dict) or not isinstance(shell.get('id'),str) or not shell['id'] or shell.get('status')!='running':
                raise ValueError('actual_native_running_Shell_status_required')
            shells.append({'id':shell['id'],'status':shell['status'],**({'pid':shell['pid']} if type(shell.get('pid')) is int else {})})
        inventory.append({'directory':directory,'ptys':ptys,'running_shells':shells})
    after=loaded_locations(get(registration,'/api/debug/location'))
    if before!=after:raise ValueError('native_loaded_location_inventory_changed_during_ordinary_PTY_observation')
    active_after=get(registration,'/api/session/active')['data']
    if not isinstance(active_after,dict):raise ValueError('actual_global_native_active_session_Record_required')
    info=get(registration,'/api/info');live=identity(info['pid'])
    if info['pid']!=registration['pid'] or info['build']['sha256']!=live['exe_sha256'] or any(live[k]!=expected_owner[k] for k in ('pid','start_ticks','exe_sha256')):
        raise ValueError('native_owner_changed_during_ordinary_PTY_observation')
    return {'schema':'engineering-memory-complete-ordinary-PTY-snapshot/1','complete_loaded_directory_inventory':True,
        'locations_before':before,'locations_after':after,'locations':inventory,
        'active_sessions_before':sorted(active_before),'active_sessions_after':sorted(active_after),
        'running_ptys':[{'directory':item['directory'],**pty} for item in inventory for pty in item['ptys'] if pty['status']=='running'],
        'running_shells':[{'directory':item['directory'],**shell} for item in inventory for shell in item['running_shells']],
        'owner':live,'basis':'OFFICIAL_DEBUG_RcMap_PUBLIC_DIRECTORY_INVENTORY_STABLE_OWNER_AND_GLOBAL_SESSION_DRAINS',
        'persistent_pty_status':'NOT_QUERIED_LOOKUP_CAN_CLAIM_OWNERSHIP_GUARDED_SDK_HANDOFF_REQUIRED',
        'concurrency_limit':'OBSERVED_INTERVAL_ONLY_RECHECK_AT_ACTUAL_HANDOFF'}


def observe(release=None, expected_manifest=None, artifact_tests=None, owner_binding=None):
    selected_release = Path(release).absolute() if release else None
    registration = json.loads(REGISTRATION.read_text())
    if REGISTRATION.stat().st_mode & 0o077:
        raise ValueError("private_native_registration_required")
    info = native_get(registration, "/api/info")
    live = process(info["pid"])
    if registration["pid"] != live["pid"] or info["build"]["sha256"] != live["exe_sha256"]:
        raise ValueError("native_registration_api_process_mismatch")
    loaded = native_get(registration, "/api/plugin"+LOCATION)["data"]
    terminals=ordinary_pty_snapshot(registration,live)
    active=sorted(set(terminals['active_sessions_before'])|set(terminals['active_sessions_after']))
    binding = json.loads((RUNTIME/"source-binding.json").read_text())["core"]
    default_binding = (selected_release/"owner/source-binding.json" if selected_release
                       else REPO/"production/attempt4/owner/evidence/source-binding.json")
    owner_binding=Path(owner_binding or default_binding).absolute()
    owner = json.loads(owner_binding.read_text())
    core = HOME/"opencode-canonical/core"
    head = subprocess.check_output(["git", "--no-optional-locks", "-C", str(core), "rev-parse", "HEAD"], text=True).strip()
    # A packaged handoff must remain usable without the qualification checkout
    # or its build directory. Bind the exact patch and binary inside rc7.
    patch = (selected_release/"owner/owner-epoch-v2.patch" if selected_release
             else REPO/"production/attempt4/owner/owner-epoch-v2.patch")
    candidate_binary = (selected_release/"owner/bin/opencode" if selected_release
                        else Path(owner["binary"]))
    patch_check = subprocess.run(["git", "--no-optional-locks", "-C", str(core), "apply", "--check", str(patch)],
                                  capture_output=True, timeout=10)
    owner_compatible = (head == owner["base_commit"] == binding["source_commit"]
        and binding["binary_sha256"] == live["exe_sha256"]
        and patch_check.returncode == 0 and sha(patch) == owner["patch_sha256"]
        and sha(candidate_binary) == owner["binary_sha256"])
    result = {"schema": "engineering-memory-cutover-readiness/1", "status": "NOT_READY", "observed_unix": time.time(),
        "read_only": True, "model_calls": 0, "production_t0_set": False,
        "native_owner": live, "api_version": info["version"],
        "registration_generation": registration.get("id"),
        "service_registry": str(REGISTRATION), "service_config": str(SERVICE_CONFIG),
        "launcher": str(HOME/".local/bin/opencode"), "launcher_sha256": sha(HOME/".local/bin/opencode"),
        "runtime": str(RUNTIME.resolve()), "current_source_commit": head,
        "owner_base_compatible": owner_compatible,
        "owner_candidate_sha256": owner["binary_sha256"], "owner_patch_sha256": sha(patch),
        'owner_binding':str(owner_binding),'owner_binding_sha256':sha(owner_binding),
        "active_sessions": active, "running_ptys": [p['id'] for p in terminals['running_ptys']],
        "running_shells":[p['id'] for p in terminals['running_shells']],
        "ordinary_pty_inventory":terminals,
        "config_sha256": sha(CONFIG), "service_config_sha256": sha(SERVICE_CONFIG),
        "non_memory_plugins": [{"id": p["id"], "status": p["state"]["status"],
            "source_type": p["source"]["type"],
            **({"path": p["source"]["path"], "sha256": sha(p["source"]["path"])} if p["source"].get("path") else {})}
            for p in loaded if p["id"] != "engineering-memory"],
        "gates": {"owner_base": owner_compatible, "native_idle": not active,
                  "existing_local_plugins_healthy": bool(loaded) and all(p['state']['status']=='active' for p in loaded if p['source']['type']=='local'),
                  "complete_ordinary_pty_inventory":terminals['complete_loaded_directory_inventory'],
                  "no_running_pty": not terminals['running_ptys'],
                  "no_running_shell":not terminals['running_shells'],
                  "immutable_rc7": False, "packaged_artifact_tests": False}}
    if release:
        release = Path(release).absolute()
        spec = importlib.util.spec_from_file_location("cutover_release", REPO/"production/tools/release.py")
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        tool.REL = release.parent
        import contextlib, io
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            verified = tool.verify(release.name)
        m = json.loads((release/"MANIFEST.json").read_text())
        qualified_owner = [name for name, checksum in m["files"].items() if checksum == owner["binary_sha256"]]
        matches = expected_manifest is not None and sha(release/"MANIFEST.json") == expected_manifest
        result["release"] = {"path": str(release), "version": m["version"],
            "manifest_sha256": sha(release/"MANIFEST.json"), "qualified_owner_packages": qualified_owner,
            "verifier": json.loads(output.getvalue())}
        result["gates"]["immutable_rc7"] = bool(verified and matches and qualified_owner
            and sha(owner_binding) in m['files'].values()
            and m["version"].startswith("1.0.0-rc7-"))
        if artifact_tests:
            tests = json.loads(Path(artifact_tests).read_text())
            result["gates"]["packaged_artifact_tests"] = (tests.get("status") == "PASS"
                and tests.get("artifact_manifest_sha256") == expected_manifest
                and tests.get("tested_from_artifact") is True)
            result["artifact_tests_receipt_sha256"] = sha(artifact_tests)
    if all(result["gates"].values()):
        result["status"] = "READY_FOR_BOUNDED_OWNER_CUTOVER"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--release")
    parser.add_argument("--expected-manifest-sha256")
    parser.add_argument("--artifact-tests")
    parser.add_argument('--registration',help='explicit actual private managed native registration')
    parser.add_argument('--service-config',help='explicit matching managed native service configuration')
    parser.add_argument('--owner-binding',help='exact qualified latest observer source binding, also included in rc7')
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    try:
        if args.registration:REGISTRATION=Path(args.registration).absolute()
        if args.service_config:SERVICE_CONFIG=Path(args.service_config).absolute()
        for selected in (REGISTRATION,SERVICE_CONFIG):
            if selected.resolve()!=selected or not selected.is_file() or selected.stat().st_mode&0o077:raise ValueError('physical_private_managed_binding_required')
        output = review_output(args.output, args.release)
        result = observe(args.release, args.expected_manifest_sha256, args.artifact_tests,args.owner_binding)
        with open(os.open(output, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), "w") as file:
            json.dump(result, file, indent=2)
        print(json.dumps({"status": result["status"], "receipt": str(output), "gates": result["gates"]}))
    except Exception as exc:
        print(json.dumps({"status": "FAIL_CUTOVER_READINESS", "error_type": type(exc).__name__}))
        raise SystemExit(1)
