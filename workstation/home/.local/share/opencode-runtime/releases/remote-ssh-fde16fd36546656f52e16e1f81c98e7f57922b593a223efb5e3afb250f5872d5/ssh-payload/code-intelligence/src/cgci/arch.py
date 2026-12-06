"""explain_architecture — structural repository overview (task §20/§21)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from . import gitmeta
from .graph import Graph


def _rel(repo_path: str, p: Optional[str]) -> str:
    if not p:
        return ""
    try:
        return str(Path(p).resolve().relative_to(Path(repo_path).resolve()))
    except Exception:
        return p or ""


def explain_architecture(graph: Graph, repo_record: Dict[str, Any]) -> Dict[str, Any]:
    repo_path = repo_record["path"]
    stats = graph.repo_stats(repo_path)
    mods = graph.modules_overview(repo_path)
    central = graph.central_symbols(repo_path, limit=25)
    entries = graph.entrypoints(repo_path, limit=40)
    gstats = gitmeta.load(repo_record["repo_id"], repo_path)

    scip_edges = sum(int(e.get("scip_n") or 0) for e in stats.get("edges", [])
                     if e.get("rel") in ("CALLS", "HEURISTIC_CALLS"))
    call_edges = sum(int(e.get("n") or 0) for e in stats.get("edges", [])
                     if e.get("rel") in ("CALLS", "HEURISTIC_CALLS"))

    module_list = []
    for m in mods[:20]:
        module_list.append({
            "module": m["module"],
            "files": m.get("files", 0),
            "imports_out": sorted(
                ({"to": k, "weight": v} for k, v in m.get("imports_out", {}).items()),
                key=lambda x: -x["weight"])[:8],
        })

    # circular dependency detection at module level (DFS)
    dep_map: Dict[str, set] = {}
    for m in mods:
        dep_map[m["module"]] = {k for k, _v in m.get("imports_out", {}).items()
                                if k in {x["module"] for x in module_list}}

    cycles: List[List[str]] = []
    color: Dict[str, int] = {}
    stack: List[str] = []

    def dfs(u: str) -> None:
        color[u] = 1
        stack.append(u)
        for v in sorted(dep_map.get(u, ())):
            if v not in dep_map:
                continue
            if color.get(v, 0) == 0:
                dfs(v)
            elif color.get(v) == 1:
                i = stack.index(v)
                cycles.append(stack[i:] + [v])
                if len(cycles) >= 8:
                    return
        stack.pop()
        color[u] = 2

    for name in sorted(dep_map):
        if color.get(name, 0) == 0 and len(cycles) < 8:
            dfs(name)

    hotspots = [
        {"file": h["file"], "churn": h["churn"]}
        for h in gstats.get("hotspots", [])[:15]
    ] if gstats.get("available") else []

    tests_dirs = sorted({
        m["module"] for m in mods
        if m["module"].lower() in ("test", "tests", "__tests__", "spec", "e2e", "unit", "integration")
    })

    return {
        "repo": repo_record.get("name") or repo_path,
        "path": repo_path,
        "files": stats.get("files"),
        "node_labels": stats.get("labels"),
        "edge_types": stats.get("edges"),
        "edge_precision": {
            "call_edges_total": call_edges,
            "call_edges_precise_scip": scip_edges,
            "share_precise": round(scip_edges / call_edges, 2) if call_edges else 0.0,
        },
        "modules": module_list,
        "central_symbols": [
            {"symbol": c["symbol"], "kind": c["kind"], "degree": c["degree"],
             "path": _rel(repo_path, c.get("path"))}
            for c in central
        ],
        "entrypoints": [
            {"kind": e["kind"], "name": e["e"].get("name"),
             "path": _rel(repo_path, e["e"].get("path")), "line": e["e"].get("line")}
            for e in entries
        ],
        "module_cycles": cycles[:8],
        "test_modules": tests_dirs,
        "git_hotspots": hotspots,
        "commits_analyzed": gstats.get("commits_analyzed"),
        "git_history_available": gstats.get("available", False),
        "git_history_error": gstats.get("error"),
        "git_cochange_truncated": gstats.get("cochange_truncated", False),
        "note": "entrypoints use framework heuristics (precision=ast_heuristic); "
                "verify critical routing claims with search_code before refactors",
    }
