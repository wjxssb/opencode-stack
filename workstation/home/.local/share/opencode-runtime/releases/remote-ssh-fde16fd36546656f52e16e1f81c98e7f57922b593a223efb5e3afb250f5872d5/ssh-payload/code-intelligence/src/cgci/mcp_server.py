"""cgci MCP server — the ONE high-level tool surface OpenCode sees (task §7/§8).

Speaks MCP 1.x JSON-RPC over stdio using the official `mcp` python package.
All heavy lifting happens in the cgci-daemon (http://127.0.0.1:18710); this
process stays thin and disposable.

Tools (9):
  code_overview, find_symbol, find_references, trace_call_graph,
  search_code, analyze_impact, explain_architecture, get_code_context,
  refresh_index
"""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import sys
import os
from contextvars import ContextVar
import threading
import urllib.request
import urllib.error
from typing import Any, Dict, Optional

from . import DAEMON_HOST, DAEMON_PORT

DAEMON = f"http://{DAEMON_HOST}:{DAEMON_PORT}"
SESSION_ID = ContextVar("cip_native_sid", default=None)
TIMEOUT_S = 240  # impact/architecture on huge repos can take a while
MAX_HTTP_BYTES = 1_048_576
MAX_RESPONSE_CHARS = 180_000
MAX_ACTIVE_CALLS = 4
_call_slots = threading.BoundedSemaphore(MAX_ACTIVE_CALLS)


class ResponseTooLarge(ValueError):
    pass


def _read_json(resp: Any) -> Any:
    # Check the actual bytes even when Content-Length is absent or inaccurate.
    raw = resp.read(MAX_HTTP_BYTES + 1)
    if len(raw) > MAX_HTTP_BYTES:
        raise ResponseTooLarge("daemon response exceeds byte budget")
    return json.loads(raw.decode("utf-8", "replace"))


def _http_request(req: Any, timeout: float) -> Any:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _read_json(resp)
    except urllib.error.HTTPError as e:
        try:
            with e:
                detail = _read_json(e).get("detail")
        except Exception:
            detail = e.reason
        return {"error": detail or str(e), "http_status": e.code}
    except ResponseTooLarge:
        return {"error": "DAEMON_RESPONSE_TOO_LARGE", "truncated": True,
                "hint": "refine query or request fewer items"}
    except (TimeoutError, socket.timeout):
        return {"error": "DAEMON_TIMEOUT", "timeout_s": timeout, "retryable": True}
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            return {"error": "DAEMON_TIMEOUT", "timeout_s": timeout, "retryable": True}
        return {"error": "DAEMON_UNAVAILABLE", "detail": str(e.reason),
                "hint": "is cgci-daemon.service running?"}
    except (ValueError, UnicodeError):
        return {"error": "DAEMON_INVALID_RESPONSE"}
    except (OSError, http.client.HTTPException) as e:
        return {"error": "DAEMON_UNAVAILABLE", "detail": str(e),
                "hint": "is cgci-daemon.service running?"}


def _post(path: str, body: Optional[Dict[str, Any]] = None, timeout: float = TIMEOUT_S) -> Any:
    req = urllib.request.Request(
        DAEMON + path,
        data=json.dumps(body or {}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + os.environ.get("CGCI_API_TOKEN", ""), "X-Opencode-Session-ID": SESSION_ID.get() or ""},
        method="POST",
    )
    result = _http_request(req, timeout)
    return result if isinstance(result, dict) else {"error": "DAEMON_INVALID_RESPONSE"}


def _get(path: str, timeout: float = 30) -> Any:
    return _http_request(urllib.request.Request(DAEMON + path, headers={"Authorization": "Bearer " + os.environ.get("CGCI_API_TOKEN", ""), "X-Opencode-Session-ID": SESSION_ID.get() or ""}), timeout)


TOOLS: list[Dict[str, Any]] = [
    {
        "name": "code_overview",
        "description": (
            "Overview of an indexed repository: languages, file counts, symbol/edge "
            "counts with precision share, top-level modules, entrypoints, git hotspots. "
            "Use FIRST when you need orientation in a repo you do not know."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "current native project root; omitted uses this session project"},
            },
        },
    },
    {
        "name": "find_symbol",
        "description": (
            "Resolve a symbol (function/class/method) to its exact definition(s): "
            "kind, file, line, signature. Handles overloads by listing all candidates. "
            "Prefer this over grep for definitions."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "repo": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "find_references",
        "description": (
            "Find references/callers/importers of a symbol or module with edge "
            "provenance (precise_scip vs ast_heuristic). query_type: find_callers "
            "| find_callees | find_all_callers (transitive) | find_all_callees | "
            "find_importers | class_hierarchy | overrides | dead_code | module_deps "
            "| variable_scope | find_functions_by_argument | find_functions_by_decorator"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "query_type": {"type": "string", "default": "find_callers"},
                "depth": {"type": "integer", "default": 3,
                          "description": "transitive depth for find_all_* (1-6)"},
                "repo": {"type": "string"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "trace_call_graph",
        "description": (
            "Call-graph traversal from a symbol: direct + transitive callers or "
            "callees, hop-labeled, budget-limited, provenance-annotated. "
            "direction: callers|callees; depth 1=direct only, 2-3=normal impact."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "direction": {"type": "string", "enum": ["callers", "callees"], "default": "callers"},
                "depth": {"type": "integer", "default": 2},
                "repo": {"type": "string"},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "search_code",
        "description": (
            "Exact lexical / regex / symbol-name / file-path search across indexed "
            "repos (Zoekt plane). Use for: identifiers, literals, error strings, "
            "config keys, FEATURE_FLAGS, regex patterns. mode: literal|regex|symbol|path."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "mode": {"type": "string", "enum": ["literal", "regex", "symbol", "path"], "default": "literal"},
                "repo": {"type": "string"},
                "limit": {"type": "integer", "default": 30},
            },
            "required": ["query"],
        },
    },
    {
        "name": "analyze_impact",
        "description": (
            "Impact analysis for a symbol or file: direct callers (with SCIP vs "
            "heuristic provenance), transitive callers, subclasses/implementations, "
            "tests referencing it, config/flag literal usages, git co-change "
            "evidence, likely affected modules, confidence. THE tool before any "
            "signature change or refactor."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "symbol name, or repo-relative file path"},
                "repo": {"type": "string"},
                "depth": {"type": "integer", "default": 3},
                "include_tests": {"type": "boolean", "default": True},
            },
            "required": ["target"],
        },
    },
    {
        "name": "explain_architecture",
        "description": (
            "Structured architecture context: modules + dependency graph, central "
            "symbols, entrypoints, module dependency cycles, test layout, git "
            "hotspots. Not a README summary — derived from the code graph."),
        "inputSchema": {
            "type": "object",
            "properties": {"repo": {"type": "string"}},
        },
    },
    {
        "name": "get_code_context",
        "description": (
            "Fused context for a keyword/question: precise symbol facts + lexical "
            "matches (CURRENT_CODE_FACTS) plus Engineering Memory recall "
            "(HISTORICAL_MEMORY, clearly separated; current code wins conflicts)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "repo": {"type": "string"},
                "em": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
    },
    {
        "name": "refresh_index",
        "description": (
            "Trigger (re)indexing for a repo; also use after large mechanical "
            "changes. Returns a job; poll /jobs via a second call or rely on "
            "freshness fields in later query results."),
        "inputSchema": {
            "type": "object",
            "properties": {"repo": {"type": "string"}},
        },
    },
]


def _select_repo(recs: Any, wanted: Optional[str]) -> Dict[str, Any]:
    if not isinstance(recs, list):
        return {"error": "DAEMON_INVALID_RESPONSE"}
    if not recs:
        return {"error": "REPO_NOT_INDEXED", "indexed": []}
    if not wanted:
        return max(recs, key=lambda r: r.get("last_updated") or 0)
    exact = [r for r in recs if wanted == r.get("repo_id") or wanted == r.get("name")]
    candidates = exact or [r for r in recs if wanted in (r.get("repo_id") or "")]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        return {"error": "AMBIGUOUS_REPO", "candidates": [r.get("repo_id") for r in candidates]}
    return {"error": "REPO_NOT_INDEXED", "indexed": [r.get("repo_id") for r in recs]}


def _dispatch_sync(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "code_overview":
        repos = _get("/repos")
        if isinstance(repos, dict) and repos.get("error"):
            return repos
        recs = repos or []
        rec = _select_repo(recs, args.get("repo"))
        if rec.get("error"):
            return rec
        if rec.get("index_deferred") is True and not rec.get("index_generation"):
            return {"repo_id": rec["repo_id"], "repo": rec.get("name"), "index_generation": None,
                    "freshness": "never_indexed", "index_status": "NOT_BUILT", "automatic_index": False,
                    "data": {"reason": "NON_GIT_USER_HOME", "next_action": {"tool": "refresh_index", "arguments": {"repo": rec["repo_id"]}}},
                    "indexed_repos": [{"repo": r.get("repo_id"), "name": r.get("name"), "generation": r.get("index_generation")} for r in recs]}
        return _post("/graph_stats", {"repo": rec["repo_id"]}) | {"indexed_repos": [
            {"repo": r.get("repo_id"), "name": r.get("name"), "generation": r.get("index_generation")} for r in recs]}
    if name == "find_symbol":
        return _post("/symbol", {"symbol": args["symbol"], "repo": args.get("repo"),
                                 "limit": int(args.get("limit", 20))})
    if name == "find_references":
        qt = args.get("query_type", "find_callers")
        return _post("/relations", {"query_type": qt, "target": args["symbol"],
                                    "repo": args.get("repo"),
                                    "depth": args.get("depth"),
                                    "limit": 120 if "all" in qt else 60})
    if name == "trace_call_graph":
        d = "find_all_callers" if args.get("direction", "callers") == "callers" else "find_all_callees"
        return _post("/relations", {"query_type": d, "target": args["symbol"],
                                    "repo": args.get("repo"), "depth": args.get("depth", 2),
                                    "limit": 400})
    if name == "search_code":
        return _post("/search", {"query": args["query"], "mode": args.get("mode", "literal"),
                                 "repo": args.get("repo"), "limit": int(args.get("limit", 30))})
    if name == "analyze_impact":
        return _post("/impact", {"target": args["target"], "repo": args.get("repo"),
                                 "depth": int(args.get("depth", 3)),
                                 "include_tests": bool(args.get("include_tests", True))})
    if name == "explain_architecture":
        return _post("/architecture", {"repo": args.get("repo")})
    if name == "get_code_context":
        return _post("/context", {"query": args["query"], "repo": args.get("repo"),
                                  "em": bool(args.get("em", True))})
    if name == "refresh_index":
        repos = _get("/repos")
        if isinstance(repos, dict) and repos.get("error"):
            return repos
        rec = _select_repo(repos, args.get("repo"))
        if rec.get("error"):
            return rec
        return _post("/index", {"repo": rec["repo_id"], "force": True})
    return {"error": f"UNKNOWN_TOOL {name}"}


def _dispatch_admitted(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _dispatch_sync(name, args)
    except (KeyError, TypeError, ValueError) as e:
        return {"error": "INVALID_ARGUMENTS", "detail": str(e)}
    finally:
        _call_slots.release()


async def _dispatch(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    # Admission happens before scheduling a thread, so overload cannot grow an
    # executor queue. The worker owns its slot until HTTP actually finishes;
    # canceling a tool request does not release capacity while urllib still runs.
    if not _call_slots.acquire(blocking=False):
        return {"error": "CODE_INTELLIGENCE_BUSY", "retryable": True}
    try:
        worker = asyncio.create_task(asyncio.to_thread(_dispatch_admitted, name, args))
    except BaseException:
        _call_slots.release()
        raise
    return await asyncio.shield(worker)


def _format_result(result: Any) -> str:
    text = json.dumps(result, ensure_ascii=False, indent=1, default=str)
    if len(text) > MAX_RESPONSE_CHARS:
        # Keep a complete JSON document: slicing JSON made a large response
        # unparsable and obscured whether the result was complete.
        return json.dumps({"error": "TOOL_RESPONSE_TOO_LARGE", "truncated": True,
                           "hint": "refine query or request fewer items"})
    return text


# ----------------------------------------------------------------------
# MCP stdio plumbing (official `mcp` package)
# ----------------------------------------------------------------------
def build_server() -> Any:
    from importlib.metadata import version as _v  # noqa: F401
    try:
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        import mcp.types as t
    except Exception as e:  # pragma: no cover
        print(f"mcp package unavailable: {e}", file=sys.stderr)
        raise

    srv: Any = Server("code-intelligence")

    @srv.list_tools()
    async def _list_tools() -> list:
        return [t.Tool(name=x["name"], description=x["description"],
                       inputSchema=x["inputSchema"]) for x in TOOLS]

    @srv.call_tool()
    async def _call_tool(name: str, arguments: Dict[str, Any]) -> t.CallToolResult:
        from owner_binding import ACTIVE
        meta = srv.request_context.meta
        raw = meta.model_dump(by_alias=True) if meta else {}
        session_id = raw.get("ai.opencode/sessionID")
        args = await asyncio.to_thread(ACTIVE.prepare, session_id, arguments or {})
        scope = SESSION_ID.set(session_id)
        try:
            result = await _dispatch(name, args)
        finally:
            SESSION_ID.reset(scope)
        text = _format_result(result)
        # Preserve the current upstream error contract, including the final
        # bounded JSON replacement; keep successful partial/degraded results.
        payload = json.loads(text)
        failed = isinstance(payload, dict) and (
            bool(payload.get("error"))
            or (isinstance(payload.get("http_status"), int) and payload["http_status"] >= 400)
        )
        return t.CallToolResult(content=[t.TextContent(type="text", text=text)], isError=failed)

    return srv


async def amain() -> None:
    srv = build_server()
    from mcp.server.stdio import stdio_server
    async with stdio_server() as (read, write):
        try:
            await srv.run(read, write, srv.create_initialization_options())
        finally:
            from owner_binding import ACTIVE
            await asyncio.to_thread(ACTIVE.close)


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
