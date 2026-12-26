"""analyze_impact — the core composition (task §9).

Combines, in priority order:
  1. precise symbol resolution        (graph, SCIP-fed)
  2. direct callers / references      (edge provenance preserved)
  3. transitive callers (bounded BFS) (hop-labeled)
  4. inheritance / implementations    (INHERITS edges)
  5. import-level module impact       (IMPORTS aggregation to dirs)
  6. tests referencing the target     (paths + imports)
  7. config / literal dependencies    (Zoekt: config keys, feature flags)
  8. Git co-change evidence           (structural history)
Result sections are budget-truncated with provenance labels and confidence.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import gitmeta
from .budgets import filter_sensitive
from .graph import Graph, SYMBOL_LABEL_CYPHER
from . import zoekt as zoekt_plane


def _rel(repo_path: str, p: Optional[str]) -> str:
    if not p:
        return ""
    try:
        return str(Path(p).resolve().relative_to(Path(repo_path).resolve()))
    except Exception:
        return p or ""


def _affected_dirs(paths: List[str], repo_path: str, top: int = 12) -> List[Dict[str, Any]]:
    c: Dict[str, int] = {}
    for p in paths:
        rel = _rel(repo_path, p)
        if not rel:
            continue
        parts = rel.split("/")
        key = parts[0] if len(parts) > 1 else "."
        c[key] = c.get(key, 0) + 1
    out = [{"module": k, "affected_files": v} for k, v in sorted(c.items(), key=lambda kv: -kv[1])]
    return out[:top]


def analyze_impact(graph: Graph, target: str, repo_record: Dict[str, Any],
                   depth: int = 3, include_tests: bool = True,
                   node_budget: int = 400) -> Dict[str, Any]:
    repo_path = repo_record["path"]
    started = time.time()
    t = target.strip()

    # ---- 0. file target shortcut ------------------------------------
    is_file_target = "/" in t or t.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".c", ".h", ".cpp", ".hpp", ".cc", ".cu"))
    target_path: Optional[str] = None
    if is_file_target:
        cand = Path(repo_path) / t
        if cand.exists():
            target_path = str(cand.resolve())
        else:
            hits = graph.query(
                "MATCH (f:File) WHERE f.path CONTAINS $frag RETURN f.path AS p LIMIT 5",
                frag=t.replace("*", ""),
            )
            exact = [h["p"] for h in hits if h.get("p", "").endswith(t)]
            target_path = exact[0] if exact else (hits[0]["p"] if hits else None)
        symbol_name = None
    else:
        symbol_name = t

    result: Dict[str, Any] = {
        "target": t,
        "repo": repo_record.get("name") or repo_path,
        "sections": {},
        "likely_affected_modules": [],
        "confidence_note": "",
    }

    if is_file_target:
        if not target_path:
            result["error"] = "REPO_PATH_NOT_FOUND"
            return result
        symbol_defs: List[Dict[str, Any]] = []
        anchor_name: Optional[str] = None
    else:
        symbol_defs = graph.find_symbol(t, repo_path=repo_path, limit=20)
        if not symbol_defs:
            # module-name fallback: a file whose basename matches the target
            file_hits = graph.query(
                "MATCH (f:File) WHERE toLower(f.path) CONTAINS $frag "
                "RETURN f.path AS p ORDER BY size(f.path) LIMIT 5",
                frag=t.lower(),
            )
            exact = [h["p"] for h in file_hits
                     if (h.get("p") or "").rsplit("/", 1)[-1].split(".")[0] == t]
            if exact or file_hits:
                target_path = exact[0] if exact else file_hits[0]["p"]
                result["resolved_as_file"] = _rel(repo_path, target_path)
                symbol_name = None
                anchor_name = None
                # fall through to the file-target analysis below by switching mode
                is_file_target = True
            else:
                result["error"] = "SYMBOL_NOT_FOUND"
                result["hint"] = "try search_code for the literal, or qualify with more context"
                return result
        if symbol_defs:
            defs = [d for d in symbol_defs if not d.get("is_dependency")]
            if len(defs) > 1 and len({d["path"] for d in defs}) > 1:
                result["error"] = "AMBIGUOUS_SYMBOL"
                result["candidates"] = [
                    {"name": d["name"], "kind": d["kind"], "path": _rel(repo_path, d["path"]), "line": d.get("line")}
                    for d in defs[:10]
                ]
                result["hint"] = "re-run with file: qualified target like 'src/x.py::name'"
                # continue analysis on the first non-dependency def, flagged ambiguous
            anchor = defs[0] if defs else symbol_defs[0]
            anchor_name = anchor["name"]
            target_path = anchor["path"]

    # ---- direct callers (with provenance) ----------------------------
    direct: List[Dict[str, Any]] = []
    if symbol_name:
        direct = graph.callers(anchor_name, None, repo_path)
    else:
        # callers of any symbol defined in this file: aggregate top
        syms = []
        for _label in ("Function", "Class", "Variable", "Macro", "Struct",
                       "Record", "Interface", "Enum", "Object"):
            try:
                syms.extend(graph.query(
                    f"MATCH (s:{_label}) WHERE s.path = $p "
                    "OPTIONAL MATCH (caller)-[c:CALLS|HEURISTIC_CALLS]->(s) "
                    "RETURN s.name AS name, caller.name AS caller, caller.path AS caller_path, "
                    "c.line_number AS call_site_line, coalesce(c.source,'') AS edge_source "
                    "LIMIT $lim",
                    p=target_path, lim=node_budget,
                ))
            except Exception:
                continue
        seen = set()
        for r in syms:
            if not r.get("caller"):
                continue
            key = (r["caller"], r["caller_path"], r["call_site_line"])
            if key in seen:
                continue
            seen.add(key)
            from .budgets import edge_confidence
            row = {
                "caller": r["caller"], "caller_path": r["caller_path"],
                "call_site_line": r["call_site_line"],
            }
            row.update(edge_confidence(r.get("edge_source", "")))
            direct.append(row)
        anchor_name = None

    # ---- transitive callers ------------------------------------------
    trans = {"symbols": [], "truncated": False}
    if symbol_name:
        trans = graph.transitive(anchor_name, None, "callers", repo_path, depth=min(depth, 5),
                                 node_budget=node_budget)
    else:
        # file-level: no symbolic BFS; approximate via importers of the file
        imps = graph.importers_of_file(target_path or "", repo_path)
        trans = {"symbols": [
            {"symbol": f"importer:{_rel(repo_path, i['importer_path'])}", "kind": "File",
             "path": i["importer_path"], "hops": 1} for i in imps], "truncated": False}

    direct_paths = [d.get("caller_path") for d in direct if d.get("caller_path")]
    trans_paths = [x.get("path") for x in trans.get("symbols", []) if x.get("path")]

    # ---- inheritance / implementations --------------------------------
    hier: Dict[str, Any] = {"parents": [], "children": [], "implementations": []}
    subclass_hits: List[Dict[str, Any]] = []
    if symbol_name:
        hier = graph.hierarchy(anchor_name, repo_path)
        for role_key in ("children", "implementations"):
            for row in hier.get(role_key, []):
                if row.get("path"):
                    subclass_hits.append({"role": role_key.rstrip("s"), **row})

    # ---- tests --------------------------------------------------------
    tests: List[str] = []
    if include_tests and target_path:
        tests = graph.tests_referencing(target_path, anchor_name, repo_path)

    # ---- lexical plane: config/flag literals near the target name ------
    lexical_refs: List[Dict[str, Any]] = []
    if symbol_name:
        for pattern in (f"{anchor_name}", ):
            zr = zoekt_plane.search(pattern, mode="literal", repo=repo_record["repo_id"], limit=20)
            lexical_refs = filter_sensitive(zr.get("matches", []))

    # ---- git co-change -------------------------------------------------
    rel_file = _rel(repo_path, target_path)
    gstats = gitmeta.load(repo_record["repo_id"], repo_path)
    partners = gitmeta.cochange_partners(gstats, target_path or "", rel_file) if target_path else []
    hotspot = gitmeta.hotspot_score(gstats, rel_file)

    # ---- assemble ------------------------------------------------------
    affected_all = list({*direct_paths, *trans_paths,
                         *[h.get("path") for h in subclass_hits if h.get("path")],
                         *tests})
    modules = _affected_dirs(affected_all, repo_path)

    n_precise = sum(1 for d in direct if d.get("precision") == "precise_scip")
    n_heur = len(direct) - n_precise
    sections = {
        "direct_callers": {
            "count": len(direct),
            "precise_scip": n_precise,
            "ast_heuristic": n_heur,
            "items": direct[:60],
            "truncated": len(direct) > 60,
        },
        "transitive_callers": {
            "count": len(trans.get("symbols", [])),
            "depth": depth,
            "items": trans.get("symbols", [])[:80],
            "truncated": trans.get("truncated", False),
        },
        "inheritance": hier,
        "tests": {"count": len(tests), "items": tests[:30]},
        "config_references": {
            "note": "lexical matches for the symbol name across repo (feature flags/config keys)",
            "items": [
                {"file": m["file"], "lines": [lm["line"] for lm in m["line_matches"][:3]]}
                for m in lexical_refs[:12]
            ],
        },
        "git_cochange": {
            "available": gstats.get("available", False),
            "error": gstats.get("error"),
            "retryable": gstats.get("retryable", False),
            "partners": partners[:8],
            "hotspot_churn": hotspot,
            "commits_analyzed": gstats.get("commits_analyzed"),
            "truncated": gstats.get("cochange_truncated", False),
            "oversized_commits": gstats.get("cochange_oversized_commits", 0),
        },
    }
    result["sections"] = sections
    result["likely_affected_modules"] = modules
    result["summary"] = {
        "direct": len(direct),
        "transitive": len(trans.get("symbols", [])),
        "subclasses_implementations": len(subclass_hits),
        "tests": len(tests),
        "affected_modules": len(modules),
        "precise_edge_share": (round(n_precise / len(direct), 2) if direct else 0.0),
    }
    result["elapsed_ms"] = int((time.time() - started) * 1000)
    if n_heur and not n_precise:
        result["confidence_note"] = (
            "no compiler-resolved edges for this symbol: AST-heuristic only, "
            "treat caller lists as candidates")
    return result
