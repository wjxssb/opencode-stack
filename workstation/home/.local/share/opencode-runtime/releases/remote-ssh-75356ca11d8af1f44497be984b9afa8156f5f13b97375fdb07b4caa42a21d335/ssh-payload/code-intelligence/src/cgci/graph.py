"""Read layer over the CGC code graph with edge provenance.

All queries are READ-ONLY (FalkorDB session default_access_mode=READ routes
through GRAPH.RO_QUERY — enforced server-side by CGC's driver wrapper).

Precision contract (task §10/§35):
  CALLS edge e.source == 'scip'   -> precise_scip  (compiler-resolved)
  CALLS edge without source       -> ast_heuristic (Tree-sitter inference)
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from .budgets import edge_confidence

SYMBOL_LABELS = [
    "Function", "Class", "Interface", "Trait", "Struct", "Enum", "Union",
    "Record", "Mixin", "Extension", "Macro", "Annotation", "Object",
]
SYMBOL_LABEL_CYPHER = "|".join(SYMBOL_LABELS)


class GraphUnavailable(RuntimeError):
    pass


class Graph:
    def __init__(self, db_manager: Any):
        self.db = db_manager
        self._driver = None
        self._query_slots = threading.BoundedSemaphore(2)

    @property
    def driver(self):
        if self._driver is None:
            try:
                self._driver = self.db.get_driver()
            except Exception as e:  # pragma: no cover - worker spawn failure
                raise GraphUnavailable(str(e)) from e
        return self._driver

    def query(self, cypher: str, **params: Any) -> List[Dict[str, Any]]:
        if not self._query_slots.acquire(timeout=0.25):
            raise GraphUnavailable("QUERY_BUSY")
        try:
            return self._query(cypher, **params)
        finally:
            self._query_slots.release()

    def _query(self, cypher: str, **params: Any) -> List[Dict[str, Any]]:
        import redis.exceptions as _rex
        for attempt in (0, 1):
            try:
                with self.driver.session(default_access_mode="READ") as s:
                    rows = list(s.run(cypher, **params))
                return [dict(r) if hasattr(r, "keys") else dict(r.items()) if hasattr(r, "items") else r for r in rows]
            except (_rex.ConnectionError, _rex.TimeoutError, OSError) as e:
                if attempt == 1:
                    raise GraphUnavailable(f"worker connection lost after respawn attempt: {e}") from e
                # The FalkorDB worker process died (crash / kill). Ask the
                # daemon to respawn it on the same socket, then retry once.
                reconnect = getattr(self, "on_worker_lost", None)
                if reconnect:
                    try:
                        reconnect()
                        continue
                    except GraphUnavailable:
                        raise
                    except Exception:
                        raise GraphUnavailable("worker respawn failed") from e
                raise
            except _rex.ResponseError as e:
                if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                    raise GraphUnavailable("GRAPH_QUERY_TIMEOUT") from e
                raise

    # ------------------------------------------------------------------
    # Symbol resolution
    # ------------------------------------------------------------------
    def find_symbol(self, name: str, repo_path: Optional[str] = None,
                    limit: int = 20, exact_first: bool = True) -> List[Dict[str, Any]]:
        """Per-label exact lookup (FalkorDB has no `:A|B` label alternation).

        Labels are ordered by expected hit density so common cases resolve in
        the first queries; merges results until `limit`.
        """
        name = name.strip()
        repo = repo_path.rstrip("/") + "/" if repo_path else None
        params: Dict[str, Any] = {"name": name, "repo": repo, "lim": limit}
        rows: List[Dict[str, Any]] = []

        def run_for(label: str, mode: str) -> List[Dict[str, Any]]:
            eq = "s.name = $name"
            if mode == "prefix":
                eq = "s.name STARTS WITH $name"
            elif mode == "infix":
                eq = "s.name CONTAINS $name"
            q = f"""
                MATCH (s:{label}) WHERE {eq}
                {"AND s.path STARTS WITH $repo" if repo else ""}
                RETURN s.name AS name, '{label}' AS kind, s.path AS path,
                       s.line_number AS line, s.type AS signature,
                       s.docstring_first_line AS doc,
                       coalesce(s.is_dependency, false) AS is_dependency
                ORDER BY is_dependency ASC, s.path, s.line_number
                LIMIT $lim
            """
            try:
                return self.query(q, **params)
            except GraphUnavailable:
                raise
            except Exception:
                return []

        modes = ["exact"] if exact_first else ["exact", "prefix", "infix"]
        for mode in modes:
            if mode != "exact" and rows:
                break  # fuzzy tiers only fire when exact tier found nothing
            for label in SYMBOL_LABELS:
                got = run_for(label, mode)
                rows.extend(got)
                if len(rows) >= limit:
                    rows = rows[:limit]
                    if mode == "exact":
                        return rows
            if rows:
                return rows
        return rows

    def ambiguous(self, rows: List[Dict[str, Any]]) -> bool:
        """Same-named symbols in >1 non-dependency definition = ambiguous."""
        defs = [r for r in rows if not r.get("is_dependency")]
        paths = {r.get("path") for r in defs}
        return len([p for p in paths if p]) > 1

    # ------------------------------------------------------------------
    # Direct calls with provenance
    # ------------------------------------------------------------------
    _ANCHOR_LABELS = "(t:Function OR t:Class OR t:Variable OR t:Macro OR t:Struct OR t:Record OR t:Interface OR t:Enum OR t:Object)"

    def callers(self, name: str, file_path: Optional[str], repo_path: Optional[str],
                limit: int = 60) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"name": name, "lim": limit}
        tprops = "{name: $name}"
        if file_path:
            params["tpath"] = file_path
            tprops = "{name: $name, path: $tpath}"
        repof = ""
        if repo_path:
            params["repo"] = repo_path.rstrip("/") + "/"
            repof = "AND caller.path STARTS WITH $repo"
        q = f"""
            MATCH (caller)-[c:CALLS]->(t {tprops})
            WHERE (caller:Function OR caller:Class OR caller:Variable OR caller:File) {repof}
            RETURN DISTINCT caller.name AS caller, labels(caller)[0] AS caller_kind,
                   caller.path AS caller_path, caller.line_number AS caller_line,
                   c.line_number AS call_site_line, coalesce(c.source,'') AS edge_source,
                   coalesce(c.full_call_name,'') AS full_call_name
            ORDER BY caller_path, caller_line
            LIMIT $lim
        """
        try:
            out = self.query(q, **params)
        except GraphUnavailable:
            raise
        except Exception:
            out = []
        if not out:
            # HEURISTIC_CALLS fallback (some languages/paths)
            q2 = q.replace(":[c:CALLS]->", "")  # unused; keep structure clear below
            q2 = f"""
                MATCH (caller)-[c:HEURISTIC_CALLS]->(t {tprops})
                WHERE (caller:Function OR caller:Class OR caller:Variable OR caller:File) {repof}
                RETURN DISTINCT caller.name AS caller, labels(caller)[0] AS caller_kind,
                       caller.path AS caller_path, caller.line_number AS caller_line,
                       c.line_number AS call_site_line, '' AS edge_source,
                       coalesce(c.full_call_name,'') AS full_call_name
                ORDER BY caller_path, caller_line
                LIMIT $lim
            """
            try:
                out = self.query(q2, **params)
            except GraphUnavailable:
                raise
            except Exception:
                out = []
        seen_rows = set()
        deduped = []
        for r in out:
            r.update(edge_confidence(r.pop("edge_source", "")))
            key = (r.get("caller"), r.get("caller_path"), r.get("call_site_line"),
                   r.get("precision"), r.get("full_call_name"))
            if key in seen_rows:
                continue
            seen_rows.add(key)
            deduped.append(r)
        return deduped

    def callees(self, name: str, file_path: Optional[str], repo_path: Optional[str],
                limit: int = 60) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"name": name, "lim": limit}
        cprops = "{name: $name}"
        if file_path:
            params["cpath"] = file_path
            cprops = "{name: $name, path: $cpath}"
        repof = ""
        if repo_path:
            params["repo"] = repo_path.rstrip("/") + "/"
            repof = "AND t.path STARTS WITH $repo"
        q = f"""
            MATCH (c {cprops})-[edge:CALLS]->(t)
            WHERE ({self._ANCHOR_LABELS.replace("t:", "t:")}) {repof.replace("t.path", "t.path")}
            RETURN DISTINCT t.name AS callee, labels(t)[0] AS callee_kind,
                   t.path AS callee_path, t.line_number AS callee_line,
                   edge.line_number AS call_site_line, coalesce(edge.source,'') AS edge_source,
                   coalesce(edge.full_call_name,'') AS full_call_name
            ORDER BY callee_path, callee_line
            LIMIT $lim
        """
        try:
            out = self.query(q, **params)
        except GraphUnavailable:
            raise
        except Exception:
            out = []
        for r in out:
            r.update(edge_confidence(r.pop("edge_source", "")))
        return out

    # ------------------------------------------------------------------
    # Transitive traversal with budgets
    # ------------------------------------------------------------------
    def transitive(self, name: str, file_path: Optional[str], direction: str,
                   repo_path: Optional[str], depth: int,
                   node_budget: int = 400) -> Dict[str, Any]:
        """Hop-by-hop BFS from the resolved symbol. Budget-capped, hop-labeled.

        Implemented level-by-level rather than as one variable-length path so
        every hop stays a fast indexed lookup and hop counts are exact.
        """
        depth = max(1, min(depth, 6))
        rel = "CALLS|HEURISTIC_CALLS"
        repof = "x" if repo_path else ""
        if repo_path:
            repo_path = repo_path.rstrip("/") + "/"
        rows: List[Dict[str, Any]] = []
        visited_pairs: set = set()
        truncated = False
        frontier: List[Tuple[str, Optional[str]]] = [(name, file_path)]
        for hop in range(1, depth + 1):
            if not frontier or len(frontier) > 200:
                if len(frontier) > 200:
                    truncated = True
                break
            found_here: List[Dict[str, Any]] = []
            for aname, apath in frontier:
                params: Dict[str, Any] = {"name": aname, "lim": 400,
                                          "repo": repo_path if repo_path else None}
                filt = "{name: $name}" if not apath else "{name: $name, path: $apath}"
                if apath:
                    params["apath"] = apath
                _TLAB = ("(t:Function OR t:Class OR t:Variable OR t:Macro OR "
                         "t:Struct OR t:Record OR t:Interface OR t:Enum OR t:Object)")
                _CLAB = ("(c:Function OR c:Class OR c:Variable OR c:Macro OR "
                         "c:Struct OR c:Record OR c:Interface OR c:Enum OR c:Object)")
                if direction == "callers":
                    qh = f"""
                        MATCH (caller)-[:{rel}]->(t {filt})
                        WHERE {(_TLAB.replace("t:", "t.")[:-1] + ")").replace("t.", "t:")}
                          AND (caller:Function OR caller:Class OR caller:Variable OR caller:File)
                        {"AND caller.path STARTS WITH $repo" if repof else ""}
                        RETURN DISTINCT caller.name AS symbol, labels(caller)[0] AS kind, caller.path AS path
                        LIMIT $lim
                    """
                else:
                    qh = f"""
                        MATCH (c {filt})-[:{rel}]->(t)
                        WHERE {_CLAB}
                          AND (t:Function OR t:Class OR t:Variable OR t:File OR t:Macro)
                        {"AND t.path STARTS WITH $repo" if repof else ""}
                        RETURN DISTINCT t.name AS symbol, labels(t)[0] AS kind, t.path AS path
                        LIMIT $lim
                    """
                try:
                    found = self.query(qh, **params)
                except GraphUnavailable:
                    raise
                except Exception:
                    continue
                for f in found:
                    key = (f["symbol"], f["path"])
                    if key in visited_pairs or (f["symbol"], f["path"]) in {(a, p) for a, p in frontier}:
                        continue
                    visited_pairs.add(key)
                    found_here.append({"symbol": f["symbol"], "kind": f["kind"],
                                       "path": f["path"], "hops": hop})
            if not found_here:
                break
            rows.extend(found_here)
            if len(rows) >= node_budget:
                truncated = True
                rows = rows[:node_budget]
                break
            frontier = [(r["symbol"], r["path"]) for r in found_here]
        return {"symbols": rows[:node_budget], "truncated": truncated, "depth_requested": depth}

    # ------------------------------------------------------------------
    # Inheritance / overrides
    # ------------------------------------------------------------------
    def hierarchy(self, name: str, repo_path: Optional[str], limit: int = 60) -> Dict[str, Any]:
        """Inheritance edges around `name`, merged per-label (FalkorDB has no
        label alternation)."""
        repo = repo_path.rstrip("/") + "/" if repo_path else None
        params: Dict[str, Any] = {"name": name, "repo": repo, "lim": limit}
        rp = ("AND {al}.path STARTS WITH $repo")

        parents: List[Dict[str, Any]] = []
        children: List[Dict[str, Any]] = []
        impls: List[Dict[str, Any]] = []
        for label in SYMBOL_LABELS:
            q_p = f"""
                MATCH (s:{label} {{name: $name}})-[:INHERITS]->(p)
                WHERE s.path IS NOT NULL {rp.format(al='s') if repo else ""}
                RETURN DISTINCT p.name AS name, labels(p)[0] AS kind, p.path AS path, 'parent' AS role
                LIMIT $lim
            """
            q_c = f"""
                MATCH (s:{label} {{name: $name}})<-[:INHERITS]-(d)
                WHERE s.path IS NOT NULL {rp.format(al='s') if repo else ""}
                RETURN DISTINCT d.name AS name, labels(d)[0] AS kind, d.path AS path, 'child' AS role
                LIMIT $lim
            """
            q_i = f"""
                MATCH (s:{label} {{name: $name}})<-[:IMPLEMENTS|IMPLEMENTS_INTERFACE]-(d)
                WHERE s.path IS NOT NULL {rp.format(al='s') if repo else ""}
                RETURN DISTINCT d.name AS name, labels(d)[0] AS kind, d.path AS path, 'implementation' AS role
                LIMIT $lim
            """
            for q, bucket in ((q_p, parents), (q_c, children), (q_i, impls)):
                try:
                    bucket.extend(self.query(q, **params))
                except GraphUnavailable:
                    raise
                except Exception:
                    continue
        # dedup
        def dd(rows):
            seen = set()
            out = []
            for r in rows:
                k = (r.get("name"), r.get("path"), r.get("role"))
                if k in seen:
                    continue
                seen.add(k)
                out.append(r)
            return out
        return {"parents": dd(parents)[:limit], "children": dd(children)[:limit],
                "implementations": dd(impls)[:limit]}

    # ------------------------------------------------------------------
    # Imports / module deps
    # ------------------------------------------------------------------
    def importers_of_file(self, file_path: str, repo_path: Optional[str], limit: int = 60) -> List[Dict[str, Any]]:
        """Files importing `file_path`.

        CGC stores imports as Module nodes whose NAME is the literal specifier
        ("./x.js", "../src/y.py"), so exact resolution must rebase each
        specifier against the importer's directory. Fetch basename-matching
        candidates broadly, resolve in Python, return precise matches.
        """
        import os as _os
        base = _os.path.basename(file_path)
        params: Dict[str, Any] = {"base": base, "slashbase": "/" + base, "lim": 4000}
        repof = ""
        if repo_path:
            params["repo"] = repo_path.rstrip("/") + "/"
            repof = "AND m.path STARTS WITH $repo"
        rows = self.query(f"""
            MATCH (m:File)-[:IMPORTS]->(t:Module)
            WHERE (t.name ENDS WITH $slashbase OR t.name = $base) {repof}
            RETURN DISTINCT m.path AS importer_path, t.name AS imported
            LIMIT $lim
        """, **params)
        target_norm = _os.path.normpath(file_path)
        out = []
        for r in rows:
            spec = r.get("imported") or ""
            if not spec.startswith("."):
                # bare specifier (package import) cannot resolve to this file
                continue
            resolved = _os.path.normpath(_os.path.join(
                _os.path.dirname(r.get("importer_path") or ""), spec))
            if resolved == target_norm:
                out.append({"importer_path": r["importer_path"], "imported": spec,
                            "imported_path": file_path})
                if len(out) >= limit:
                    break
        return out

    def imports_of_file(self, file_path: str, limit: int = 80) -> List[Dict[str, Any]]:
        return self.query("""
            MATCH (m:File {path: $fp})-[:IMPORTS]->(t)
            RETURN DISTINCT t.name AS imported, t.path AS imported_path
            LIMIT $lim
        """, fp=file_path, lim=limit)

    def module_deps(self, repo_path: str, limit: int = 400) -> List[Dict[str, Any]]:
        repo = repo_path.rstrip("/") + "/"
        return self.query("""
            MATCH (a:File)-[:IMPORTS]->(b:File)
            WHERE a.path STARTS WITH $repo AND b.path STARTS WITH $repo
            RETURN a.path AS src, b.path AS dst, count(*) AS weight
            ORDER BY weight DESC LIMIT $lim
        """, repo=repo, lim=limit)

    # ------------------------------------------------------------------
    # Tests linkage
    # ------------------------------------------------------------------
    TEST_PATH_RE = re.compile(r"(^|/)(tests?|__tests__|spec|e2e|test)/", re.IGNORECASE)
    TEST_NAME_RE = re.compile(r"(test_|_test|\.test\.|\.spec\.|_test\.|Test\.py$|Tests?\.swift$)", re.IGNORECASE)

    def is_test_file(self, path: str) -> bool:
        return bool(self.TEST_PATH_RE.search(path) or self.TEST_NAME_RE.search(path))

    def tests_referencing(self, target_path: str, symbol_name: Optional[str],
                          repo_path: str, limit: int = 40) -> List[Dict[str, Any]]:
        """Test files that genuinely reference the target: a test-dir file
        which either IMPORTS the target module (specifier rebased) or has a
        direct CALLS edge to the target symbol/file. Repo scoping stays a
        separate AND-condition, never a test-selector."""
        repo = repo_path.rstrip("/") + "/"
        test_pred = ("(toLower(m.path) CONTAINS 'test' OR toLower(m.path) CONTAINS 'spec' "
                     "OR toLower(m.path) CONTAINS 'e2e')")
        base = os.path.basename(target_path)
        params: Dict[str, Any] = {
            "repo": repo, "fp": target_path, "base": base,
            "slashbase": "/" + base, "lim": limit,
        }
        sym_edge = ""
        if symbol_name:
            sym_edge = ("OPTIONAL MATCH (m)-[:CALLS|HEURISTIC_CALLS]->(s {name: $sym}) "
                        "WITH m, collect(DISTINCT s.name) AS hit_syms, collect(DISTINCT t.name) AS specs "
                        "WHERE size(hit_syms) > 0 OR size([x IN specs WHERE x ENDS WITH $slashbase OR x = $base]) > 0")
            params["sym"] = symbol_name
        q = f"""
            MATCH (m:File)
            WHERE m.path STARTS WITH $repo AND {test_pred}
            OPTIONAL MATCH (m)-[:IMPORTS]->(t:Module)
            WHERE t.name ENDS WITH $slashbase OR t.name = $base
            WITH m, collect(DISTINCT t.name) AS specs
            WHERE size([x IN specs WHERE x ENDS WITH $slashbase OR x = $base]) > 0
            RETURN DISTINCT m.path AS test_file LIMIT $lim
        """
        rows = [r["test_file"] for r in self.query(q, **params) if r.get("test_file")]
        if symbol_name:
            q2 = f"""
                MATCH (m:File)-[:CALLS|HEURISTIC_CALLS]->(s)
                WHERE m.path STARTS WITH $repo AND {test_pred}
                  AND (s.path = $fp OR s.name = $sym)
                RETURN DISTINCT m.path AS test_file LIMIT $lim
            """
            rows.extend(r["test_file"] for r in self.query(q2, **params)
                        if r.get("test_file") and r["test_file"] not in rows)
        return rows[:limit]

    # ------------------------------------------------------------------
    # Stats / architecture helpers
    # ------------------------------------------------------------------
    def repo_stats(self, repo_path: str) -> Dict[str, Any]:
        repo = repo_path.rstrip("/") + "/"
        labels = self.query("""
            MATCH (n) WHERE n.path STARTS WITH $repo
            RETURN labels(n)[0] AS label, count(*) AS n ORDER BY n DESC
        """, repo=repo)
        edges = self.query("""
            MATCH (a)-[r]->(b) WHERE a.path STARTS WITH $repo AND b.path STARTS WITH $repo
            RETURN type(r) AS rel, count(*) AS n,
                   sum(CASE WHEN coalesce(r.source,'')='scip' THEN 1 ELSE 0 END) AS scip_n
            ORDER BY n DESC
        """, repo=repo)
        files = self.query(
            "MATCH (f:File) WHERE f.path STARTS WITH $repo RETURN count(f) AS n", repo=repo)
        return {"labels": [{k: v for k, v in r.items()} for r in labels],
                "edges": [{k: v for k, v in r.items()} for r in edges],
                "files": files[0]["n"] if files else 0}

    def central_symbols(self, repo_path: str, limit: int = 40) -> List[Dict[str, Any]]:
        repo = repo_path.rstrip("/") + "/"
        out: List[Dict[str, Any]] = []
        for label in SYMBOL_LABELS:
            q = f"""
                MATCH (s:{label})
                WHERE s.path STARTS WITH $repo AND coalesce(s.is_dependency,false) = false
                OPTIONAL MATCH (s)-[r1]->(x) WHERE x.path STARTS WITH $repo
                WITH s, count(DISTINCT x) AS out_degree
                OPTIONAL MATCH (y)-[r2]->(s) WHERE y.path STARTS WITH $repo
                WITH s, out_degree + count(DISTINCT y) AS degree
                RETURN s.name AS symbol, '{label}' AS kind, s.path AS path, degree
                ORDER BY degree DESC LIMIT $lim
            """
            try:
                out.extend(self.query(q, repo=repo, lim=limit))
            except GraphUnavailable:
                raise
            except Exception:
                continue
        out.sort(key=lambda r: -(r.get("degree") or 0))
        return out[:limit]

    def modules_overview(self, repo_path: str) -> List[Dict[str, Any]]:
        """Top-level directory grouping with file/import aggregates."""
        repo = repo_path.rstrip("/") + "/"
        rows = self.query("""
            MATCH (f:File) WHERE f.path STARTS WITH $repo
            RETURN f.path AS path
        """, repo=repo)
        mods: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            rel = r["path"][len(repo):] if r["path"] and r["path"].startswith(repo) else (r["path"] or "")
            parts = [p for p in rel.split("/") if p]
            if not parts:
                continue
            top = parts[0] if len(parts) > 1 else "."
            mods.setdefault(top, {"module": top, "files": 0})
            mods[top]["files"] += 1
        deps = self.module_deps(repo_path, limit=20000)
        for d in deps:
            def top_of(p: str) -> str:
                rel = p[len(repo):] if p and p.startswith(repo) else (p or "")
                parts = [x for x in rel.split("/") if x]
                return parts[0] if len(parts) > 1 else "."
            a, b = top_of(d["src"]), top_of(d["dst"])
            if a != b:
                mods.setdefault(a, {"module": a, "files": mods.get(a, {}).get("files", 0)})
                mods[a].setdefault("imports_out", {})
                mods[a]["imports_out"][b] = mods[a]["imports_out"].get(b, 0) + d["weight"]
        return sorted(mods.values(), key=lambda m: -m.get("files", 0))

    def entrypoints(self, repo_path: str, limit: int = 40) -> List[Dict[str, Any]]:
        repo = repo_path.rstrip("/") + "/"
        params = {"repo": repo, "lim": limit}
        out: List[Dict[str, Any]] = []
        # CLI mains
        out += [{"e": r, "kind": "cli_main", "precision": "ast_heuristic"} for r in self.query(f"""
            MATCH (f:Function) WHERE f.path STARTS WITH $repo
              AND (f.name IN ['main','_main','run','__main__','cli','serve','start','app'] )
            RETURN f.name AS name, f.path AS path, f.line_number AS line LIMIT $lim
        """, **params)]
        # decorated HTTP / task handlers (framework metadata heuristics)
        out += [{"e": r, "kind": "decorated_handler", "precision": "ast_heuristic"} for r in self.query(f"""
            MATCH (f:Function) WHERE f.path STARTS WITH $repo
              AND f.decorators IS NOT NULL
              AND any(d IN f.decorators WHERE
                    d CONTAINS 'route' OR d CONTAINS 'get(' OR d CONTAINS 'post('
                    OR d CONTAINS 'app.' OR d CONTAINS 'task'
                    OR d CONTAINS 'worker' OR d CONTAINS 'listener'
                    OR d CONTAINS 'schedule' OR d CONTAINS 'Get(' OR d CONTAINS 'Post(')
            RETURN f.name AS name, f.path AS path, f.line_number AS line LIMIT $lim
        """, **params)]
        return out[:limit]

    def dead_code_candidates(self, repo_path: str, limit: int = 60) -> List[Dict[str, Any]]:
        repo = repo_path.rstrip("/") + "/"
        rows = self.query(f"""
            MATCH (f:Function) WHERE f.path STARTS WITH $repo
              AND coalesce(f.is_dependency,false) = false
              AND NOT (f.name IN ['main','run','serve','start','app','cli'])
            OPTIONAL MATCH (x)-[r:CALLS|HEURISTIC_CALLS]->(f)
            WITH f, count(r) AS inbound
            WHERE inbound = 0
            RETURN f.name AS name, f.path AS path, f.line_number AS line
            ORDER BY path LIMIT $lim
        """, repo=repo, lim=limit)
        return rows
