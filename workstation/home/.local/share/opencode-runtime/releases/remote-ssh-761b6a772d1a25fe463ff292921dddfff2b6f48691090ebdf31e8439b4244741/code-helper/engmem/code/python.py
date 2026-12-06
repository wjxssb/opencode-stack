"""Persistent Python AST relationship index, conservative about dynamic dispatch.

Parsing uses Python's compiler AST, never imports or executes indexed code. Supported:
lexically bound direct calls, imported-function calls, module attributes, declarations,
references and module imports. This is not a whole-program runtime call graph.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os  # noqa: F811 (needed before ROOT)
from pathlib import Path
import tempfile
import time
from typing import Any


ROOT = Path(os.environ.get("ENGMEM_CODE_STORE_ROOT", str(Path.home() / ".local/state/engineering-memory")))
FRONTEND = "python-stdlib-ast/1"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}


class CodeMemoryError(Exception):
    pass


class CodeScopeError(CodeMemoryError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _scope(source_root, repo_id, branch, worktree_id):
    if not repo_id or branch is None or not worktree_id:
        raise CodeScopeError("explicit repo_id, branch and worktree_id required")
    return {"source_root": str(Path(source_root).resolve()), "repo_id": str(repo_id),
            "branch": str(branch), "worktree_id": str(worktree_id)}


def _store_path(path):
    root = ROOT.resolve()
    if root != ROOT:
        raise CodeScopeError("candidate workspace must not be redirected")
    p = Path(path)
    p = (ROOT / p if not p.is_absolute() else p).resolve()
    if p == root or not p.is_relative_to(root):
        raise CodeScopeError("code index writes are restricted to the candidate workspace")
    return p


def _files(source_root: Path, selected: list[str] | None):
    if selected is not None:
        paths = [source_root / item for item in selected]
    else:
        paths = []
        for base, directories, names in os.walk(source_root, followlinks=False):
            directories[:] = sorted(d for d in directories if d not in SKIP_DIRS and not d.startswith("."))
            paths.extend(Path(base) / n for n in sorted(names) if n.endswith(".py"))
    return sorted(set(paths))


def _snapshot(root: Path, selected: list[str] | None):
    manifest, texts, errors = {}, {}, []
    if not root.is_dir():
        return {}, {}, [{"kind": "missing_source_root", "path": str(root)}]
    for path in _files(root, selected):
        try:
            rel = str(path.relative_to(root))
            if not path.resolve().is_relative_to(root):
                raise CodeScopeError("source symlink leaves declared worktree")
            raw = path.read_bytes()
            manifest[rel] = hashlib.sha256(raw).hexdigest()
            texts[rel] = raw
        except (OSError, ValueError, CodeScopeError) as exc:
            errors.append({"kind": "unreadable_source", "path": str(path), "reason": str(exc)})
    return manifest, texts, errors


def _module(path: str):
    parts = list(Path(path).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) or "__root__"


class _Collector(ast.NodeVisitor):
    """Collect declarations and lexical bindings before resolving any calls."""
    def __init__(self, path, tree, namespace):
        self.path, self.tree, self.module, self.namespace = path, tree, _module(path), namespace
        self.class_ids = {id(node) for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
        self.symbols = []
        self.bindings = {id(tree): {}}
        self.parents = {id(tree): None}
        self.scope_names = {id(tree): self.module}
        self.scope_owners = {}
        self.stack = [tree]
        self.qual = []
        self.conditional = 0
        self.issues = []
        module_symbol = self.symbol(self.module, "module", tree)
        self.scope_owners[id(tree)] = module_symbol["symbol_id"]
        self.visit(tree)

    def symbol(self, qualified, kind, node):
        value = {"symbol_id": "sym_" + _hash([self.namespace, self.path, qualified, kind]),
                 "qualified_name": qualified, "name": qualified.split(".")[-1], "kind": kind,
                 "path": self.path, "line": getattr(node, "lineno", 1),
                 "end_line": getattr(node, "end_lineno", 1)}
        self.symbols.append(value)
        return value

    def bind(self, name, target, node):
        bindings = self.bindings[id(self.stack[-1])]
        if name in bindings or self.conditional:
            target = None  # Rebinding/control flow must not be guessed as a current target.
        bindings[name] = target

    def declaration(self, node, kind):
        qualified = ".".join([self.module, *self.qual, node.name])
        symbol = self.symbol(qualified, kind, node)
        self.bind(node.name, qualified, node)
        self.parents[id(node)] = id(self.stack[-1])
        self.scope_names[id(node)] = qualified
        self.scope_owners[id(node)] = symbol["symbol_id"]
        self.bindings[id(node)] = {}
        self.stack.append(node)
        self.qual.append(node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            args += [x for x in (node.args.vararg, node.args.kwarg) if x]
            for arg in args:
                self.bind(arg.arg, None, node)
        for child in node.body:
            self.visit(child)
        self.qual.pop()
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self.declaration(node, "function")

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.declaration(node, "class")

    def visit_Import(self, node):
        for item in node.names:
            self.bind(item.asname or item.name.split(".")[0], item.name if item.asname else item.name.split(".")[0], node)

    def import_from(self, node):
        if not node.level:
            return node.module or ""
        package = self.module.split(".") if Path(self.path).name == "__init__.py" else self.module.split(".")[:-1]
        keep = len(package) - node.level + 1
        if keep < 0:
            return "<invalid-relative-import>"
        return ".".join(package[:keep] + ([node.module] if node.module else []))

    def visit_ImportFrom(self, node):
        base = self.import_from(node)
        for item in node.names:
            if item.name == "*":
                self.issues.append({"kind": "wildcard_import", "path": self.path, "line": node.lineno})
            else:
                self.bind(item.asname or item.name, ".".join(x for x in (base, item.name) if x), node)

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bind(node.id, None, node)

    def visit_Global(self, node):
        for name in node.names:
            self.bind(name, None, node)

    visit_Nonlocal = visit_Global

    def visit_If(self, node):
        self.conditional += 1
        self.generic_visit(node)
        self.conditional -= 1

    visit_Try = visit_If
    visit_For = visit_If
    visit_AsyncFor = visit_If
    visit_While = visit_If
    visit_Match = visit_If

    def visit_Lambda(self, node):
        self.issues.append({"kind": "lambda_scope_not_resolved", "path": self.path, "line": node.lineno})

    def visit_ListComp(self, node):
        self.issues.append({"kind": "comprehension_scope_not_resolved", "path": self.path, "line": node.lineno})

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp


class _Edges(ast.NodeVisitor):
    def __init__(self, collector, targets):
        self.c, self.targets = collector, targets
        self.stack = [collector.tree]
        self.edges, self.unknowns = [], list(collector.issues)
        self.visit(collector.tree)

    @property
    def owner(self):
        return self.c.scope_owners[id(self.stack[-1])]

    def lookup(self, name):
        scope = id(self.stack[-1])
        # Python methods do not close over their class namespace. Only a class
        # body's own expressions can use bare names from that namespace.
        class_body = isinstance(self.stack[-1], ast.ClassDef)
        while scope is not None:
            if scope in self.c.class_ids and not (class_body and scope == id(self.stack[-1])):
                scope = self.c.parents[scope]
                continue
            if name in self.c.bindings[scope]:
                return self.c.bindings[scope][name]
            scope = self.c.parents[scope]
        return None

    def target(self, node):
        if isinstance(node, ast.Name):
            return self.lookup(node.id)
        if isinstance(node, ast.Attribute):
            base = self.target(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def add(self, target, kind, node):
        entries = self.targets.get(target, [])
        if len(entries) != 1:
            return False
        self.edges.append({"source": self.owner, "target": entries[0]["symbol_id"], "kind": kind,
                           "path": self.c.path, "line": getattr(node, "lineno", 1),
                           "column": getattr(node, "col_offset", 0), "resolution": "lexical_static"})
        return True

    def visit_FunctionDef(self, node):
        # Decorators/default expressions execute in the outer scope, not the function body.
        for value in [*node.decorator_list, *node.args.defaults, *[v for v in node.args.kw_defaults if v]]:
            self.visit(value)
        self.stack.append(node)
        for child in node.body:
            self.visit(child)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        for value in [*node.decorator_list, *node.bases, *[v.value for v in node.keywords]]:
            self.visit(value)
        self.stack.append(node)
        for child in node.body:
            self.visit(child)
        self.stack.pop()

    def visit_Call(self, node):
        target = self.target(node.func)
        if not target or not self.add(target, "call", node):
            self.unknowns.append({"kind": "unresolved_call", "source": self.owner, "path": self.c.path,
                                  "line": node.lineno, "expression": ast.unparse(node.func),
                                  "reason": "dynamic_rebound_or_external_target"})
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            target = self.target(node)
            if target:
                self.add(target, "reference", node)

    def visit_Attribute(self, node):
        target = self.target(node)
        if target:
            self.add(target, "reference", node)
        self.generic_visit(node)

    def visit_Import(self, node):
        for item in node.names:
            self.add(item.name, "import", node)

    def visit_ImportFrom(self, node):
        self.add(self.c.import_from(node), "import", node)

    def visit_Lambda(self, node):
        pass

    visit_ListComp = visit_Lambda
    visit_SetComp = visit_Lambda
    visit_DictComp = visit_Lambda
    visit_GeneratorExp = visit_Lambda


class CurrentCodeTruth:
    """Atomic JSON generations. Every query hashes current source before returning edges.

    repo/branch/worktree labels are caller-supplied namespace claims; source root and
    byte manifest are checked here. An adapter must obtain branch labels from its host.
    """
    def __init__(self, store_path: str | Path):
        self.store_path = _store_path(store_path)
        self.store_path.mkdir(parents=True, exist_ok=True)

    def _path(self, scope):
        return self.store_path / (_hash(scope) + ".json")

    def build(self, source_root, *, repo_id: str, branch: str, worktree_id: str,
              files: list[str] | None = None) -> dict:
        scope = _scope(source_root, repo_id, branch, worktree_id)
        root = Path(scope["source_root"])
        if files is not None:
            files = sorted(set(files))
            if any(Path(p).is_absolute() or ".." in Path(p).parts or not p.endswith(".py") for p in files):
                raise CodeScopeError("selected Python paths must be relative to the declared worktree")
        started = time.perf_counter()
        manifest, texts, errors = _snapshot(root, files)
        collectors = []
        for path, raw in texts.items():
            try:
                tree = ast.parse(raw, filename=path, type_comments=True)
                collectors.append(_Collector(path, tree, scope))
            except (SyntaxError, UnicodeError, ValueError) as exc:
                errors.append({"kind": "parse_error", "path": path, "reason": str(exc)})
        targets = {}
        for collector in collectors:
            for symbol in collector.symbols:
                targets.setdefault(symbol["qualified_name"], []).append(symbol)
        edges, unknowns, symbols = [], list(errors), []
        for collector in collectors:
            resolved = _Edges(collector, targets)
            edges.extend(resolved.edges)
            unknowns.extend(resolved.unknowns)
            symbols.extend(collector.symbols)
        unique_edges = {_json(e): e for e in edges}
        payload = {"schema_version": 1, "frontend": FRONTEND, "language": "python",
                   "scope": scope, "selection": files, "manifest": manifest,
                   "working_tree_hash": _hash(manifest), "symbols": symbols,
                   "edges": [unique_edges[k] for k in sorted(unique_edges)], "unknowns": unknowns,
                   "supported_scope": "lexically_resolved_static_python; not runtime dispatch completeness",
                   "vcs_label_status": "caller_supplied_not_independently_verified"}
        payload["index_generation"] = "cg_" + _hash(payload)
        # Detect files changing while ASTs were being built; never publish a mixed snapshot.
        final_manifest, _, final_errors = _snapshot(root, files)
        if manifest != final_manifest or errors[:len(final_errors)] != final_errors and final_errors:
            raise CodeMemoryError("source changed or became unreadable during graph construction")
        payload["built_at"] = time.time()
        payload["build_ms"] = (time.perf_counter() - started) * 1000
        destination = self._path(scope)
        fd, temporary = tempfile.mkstemp(prefix=".code-generation-", dir=self.store_path)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(_json(payload))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
            directory_fd = os.open(self.store_path, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return payload

    def query(self, symbol: str, relation: str = "callers", *, source_root, repo_id: str,
              branch: str, worktree_id: str, max_depth: int = 8) -> dict:
        if relation not in {"callers", "callees", "references", "impact", "symbols", "imports"}:
            raise ValueError("unsupported relationship")
        if not 1 <= max_depth <= 64:
            raise ValueError("max_depth must be between 1 and 64")
        scope = _scope(source_root, repo_id, branch, worktree_id)
        base = {"scope": scope, "source": "current-code-truth", "relation": relation,
                "edges": [], "symbols": [], "sources": [], "unknowns": [], "complete": False}
        path = self._path(scope)
        if not path.is_file():
            return {**base, "status": "unavailable", "reason": "no_generation_for_exact_scope"}
        try:
            graph = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            return {**base, "status": "unavailable", "reason": "unreadable_index", "detail": str(exc)}
        if graph.get("scope") != scope or graph.get("frontend") != FRONTEND:
            return {**base, "status": "unavailable", "reason": "scope_or_frontend_mismatch"}
        expected_generation = "cg_" + _hash({k: v for k, v in graph.items() if k not in ("index_generation", "built_at", "build_ms")})
        if graph.get("index_generation") != expected_generation:
            return {**base, "status": "unavailable", "reason": "index_content_hash_mismatch"}
        manifest, _, errors = _snapshot(Path(scope["source_root"]), graph["selection"])
        if errors or manifest != graph["manifest"]:
            before = graph["manifest"]
            changes = {"added": sorted(set(manifest) - set(before)), "deleted": sorted(set(before) - set(manifest)),
                       "changed": sorted(k for k in set(before) & set(manifest) if before[k] != manifest[k])}
            return {**base, "status": "stale", "reason": "current_source_hash_mismatch", "changes": changes,
                    "index_generation": graph["index_generation"], "unknowns": errors}
        nodes = {n["symbol_id"]: n for n in graph["symbols"]}
        matches = [n for n in nodes.values() if symbol in (n["symbol_id"], n["qualified_name"], n["name"])]
        common = {**base, "index_generation": graph["index_generation"],
                  "working_tree_hash": graph["working_tree_hash"], "freshness": "verified_current_file_hashes",
                  "frontend": FRONTEND, "unknowns": graph["unknowns"],
                  "supported_scope": graph["supported_scope"], "vcs_label_status": graph["vcs_label_status"]}
        if relation == "symbols":
            chosen = matches if symbol else list(nodes.values())
            return {**common, "status": "available" if chosen else "empty", "symbols": chosen}
        if not matches:
            return {**common, "status": "empty", "reason": "symbol_not_found"}
        if len(matches) != 1:
            return {**common, "status": "ambiguous", "reason": "use_qualified_symbol_name", "symbols": matches}
        target = matches[0]["symbol_id"]
        reached, chosen_edges, frontier, truncated = {target}, [], {target}, False
        if relation == "impact":
            for depth in range(max_depth):
                next_frontier = set()
                for edge in graph["edges"]:
                    if edge["kind"] in ("call", "reference", "import") and edge["target"] in frontier:
                        chosen_edges.append({**edge, "depth": depth + 1})
                        if edge["source"] not in reached:
                            next_frontier.add(edge["source"])
                reached.update(next_frontier)
                frontier = next_frontier
                if not frontier:
                    break
            truncated = bool(frontier)
        else:
            kind = {"callers": "call", "callees": "call", "references": "reference", "imports": "import"}[relation]
            field = "source" if relation in ("callees", "imports") else "target"
            chosen_edges = [e for e in graph["edges"] if e["kind"] == kind and e[field] == target]
            for edge in chosen_edges:
                reached.update((edge["source"], edge["target"]))
        for edge in chosen_edges:
            edge["source_name"] = nodes[edge["source"]]["qualified_name"]
            edge["target_name"] = nodes[edge["target"]]["qualified_name"]
        source_paths = {e["path"] for e in chosen_edges} | {nodes[target]["path"]}
        sources = [{"path": str(Path(scope["source_root"]) / p), "relative_path": p,
                    "sha256": manifest[p], "index_generation": graph["index_generation"]} for p in sorted(source_paths)]
        return {**common, "status": "available" if chosen_edges else "empty", "edges": chosen_edges,
                "symbols": [nodes[n] for n in sorted(reached)], "sources": sources, "truncated": truncated}

    def callers(self, symbol, **scope):
        return self.query(symbol, "callers", **scope)

    def callees(self, symbol, **scope):
        return self.query(symbol, "callees", **scope)

    def impact(self, symbol, **scope):
        return self.query(symbol, "impact", **scope)
