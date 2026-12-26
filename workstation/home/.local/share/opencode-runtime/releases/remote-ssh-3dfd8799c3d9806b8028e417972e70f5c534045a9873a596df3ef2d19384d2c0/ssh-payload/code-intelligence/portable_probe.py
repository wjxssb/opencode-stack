"""Actual graph/index acceptance on an owned two-language fixture, no models."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
import owner_binding

active = owner_binding.OwnerBinding(sys.argv[1])
owner_binding.ACTIVE = active
os.environ["CGCI_STATE_DIR"] = str(active.root)
from cgci import mcp_server

results = []
def check(name, value):
    results.append({"check": name, "status": "PASS" if value else "FAIL"})
    if not value:
        raise RuntimeError(name)

try:
    active.prepare("ses_cipProbe", {})
    check("owned_remote_appliance", bool(active.daemon and active.child and active.child.poll() is None))
    try:
        active.prepare("ses_wrongDirectory", {})
    except Exception:
        check("native_session_scope_denied", True)
    else:
        check("native_session_scope_denied", False)
    try:
        active.prepare("ses_cipProbe", {"repo": "unrelated-most-recent"})
    except Exception:
        check("unrelated_repository_denied", True)
    else:
        check("unrelated_repository_denied", False)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        jobs = mcp_server._get("/jobs")
        values = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
        if values and all(row["status"] in {"completed", "failed"} for row in values):
            check("actual_index_completed", all(row["status"] == "completed" for row in values))
            break
        time.sleep(0.2)
    else:
        check("actual_index_completed", False)
    cases = [
        ("code_overview", {}), ("find_symbol", {"symbol": "generateID"}),
        ("find_references", {"symbol": "generateID"}), ("trace_call_graph", {"symbol": "generateID"}),
        ("search_code", {"query": "CIP_REMOTE_FIXTURE", "mode": "literal"}),
        ("analyze_impact", {"target": "generateID"}), ("explain_architecture", {}),
        ("get_code_context", {"query": "generateID", "em": False}), ("refresh_index", {}),
    ]
    observations = []
    for name, args in cases:
        response = asyncio.run(mcp_server._dispatch(name, {**args, "repo": str(active.project)}))
        observations.append({"tool": name, "response": response})
        check("tool." + name, isinstance(response, dict) and not response.get("error"))
    find = observations[1]["response"]
    check("actual_symbol_definition", "generateID" in json.dumps(find))
    check("actual_zoekt_search", "CIP_REMOTE_FIXTURE" in json.dumps(observations[4]["response"]))
    report = {"status": "PASS", "results": results, "observations": observations, "modelsCalled": 0,
              "directory": str(active.directory), "ownedState": str(active.root)}
except Exception as error:
    report = {"status": "FAIL", "error": type(error).__name__ + ":" + str(error), "results": results, "modelsCalled": 0,
              "ownedState": str(active.root)}
finally:
    try:
        active.close()
        results.append({"check": "actual_owned_process_drain", "status": "PASS"})
    except Exception as error:
        report["drainError"] = str(error); report["status"] = "FAIL"
    output = Path(sys.argv[2])
    with output.open("x") as stream:
        os.chmod(output, 0o600); json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"status": report["status"], "checks": len(results), "output": str(output), "modelsCalled": 0}))
if report["status"] != "PASS":
    raise SystemExit(1)
