"""cgci-daemon: the Code Intelligence Appliance control plane.

One long-lived service owns:
  - the CGC database manager (FalkorDB Lite worker child),
  - indexing jobs (serialized, RAM-bounded) with per-repo locking,
  - live file watchers (CGC CodeWatcher per repo) with debounce,
  - Zoekt shard maintenance after index events,
  - registry freshness bookkeeping (branch/commit/dirty/generation),
  - the local HTTP API consumed by the stdio MCP server.

Listen: 127.0.0.1:18710 only (source service; never exposed).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Make CGC importable + our package
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "vendor/cgc/src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ["PATH"] = str(Path(__file__).resolve().parents[2] / "tools/bin") + ":" + os.environ.get("PATH", "")
os.environ.setdefault("CGCI_ALLOW_DOCKER_INDEXER", "0")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from cgci import DAEMON_HOST, DAEMON_PORT, STATE_DIR  # noqa: E402
from cgci import arch, gitmeta, impact, registry, zoekt  # noqa: E402
from cgci.budgets import filter_sensitive  # noqa: E402
from cgci.emclient import health as em_health, recall as em_recall  # noqa: E402
from cgci.graph import Graph, GraphUnavailable  # noqa: E402
from cgci.resources import DebouncedWorker, background_block_reason, memory_snapshot  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("cgci-daemon")

INDEX_CONCURRENCY = 1          # RAM-bounded: one heavy index at a time
ZOEKT_DEBOUNCE_S = 45          # burst debounce before lexical reindex
COMPONENTS: Dict[str, str] = {"graph": "unknown", "zoekt": "unknown",
                              "watcher": "unknown", "engineering_memory": "unknown"}
LAST_ERRORS: List[str] = []

app = FastAPI(title="cgci-daemon", docs_url=None, redoc_url=None)


class State:
    db_manager: Any = None
    graph: Optional[Graph] = None
    watcher: Any = None                # CGC CodeWatcher
    watcher_builder: Any = None        # GraphBuilder wired into the watcher
    loop: Optional[asyncio.AbstractEventLoop] = None
    index_executor: Any = None
    jobs: Dict[str, Dict[str, Any]] = {}
    job_seq: int = 0
    zoekt_timers: Dict[str, Any] = {}  # repo_id -> threading.Timer
    zoekt_lock = threading.Lock()
    repo_locks: Dict[str, asyncio.Lock] = {}

    def __init__(self):
        self.jobs = {}
        self.job_seq = 0
        self.jobs_lock = threading.Lock()
        self.write_lock = threading.RLock()
        self.recovery_lock = threading.Lock()
        self.stopping = False
        self.index_queue = None
        self.index_task = None
        self.registry_task = None
        self.lexical_worker = None
        self.active_requests = 0
        self.pending_reconciles = set()


STATE = State()


@app.middleware("http")
async def bounded_requests(request, call_next):
    if STATE.active_requests >= 16:
        return JSONResponse(status_code=503, content={"detail": "QUERY_BUSY"})
    STATE.active_requests += 1
    try:
        return await call_next(request)
    finally:
        STATE.active_requests -= 1


def note_error(msg: str) -> None:
    log.error(msg)
    LAST_ERRORS.append(f"{time.strftime('%H:%M:%S')} {msg}")
    del LAST_ERRORS[:-50]


# ----------------------------------------------------------------------
# Startup
# ----------------------------------------------------------------------
def init_core() -> None:
    # The persisted graph is FalkorDB. The upstream factory silently opens a
    # different (empty) Kuzu database on startup failure, with a host-sized
    # buffer pool. Fail closed and keep lexical queries available instead.
    from codegraphcontext.core.database_falkordb import FalkorDBManager
    STATE.db_manager = FalkorDBManager()
    STATE.graph = Graph(STATE.db_manager)
    try:
        if background_block_reason():
            raise RuntimeError(background_block_reason())
        STATE.graph.query("RETURN 1 AS ok")
        COMPONENTS["graph"] = "ok"
    except Exception as e:
        COMPONENTS["graph"] = "degraded"
        note_error(f"graph not healthy at startup: {e}")

    def _respawn_worker() -> None:
        """Recreate the FalkorDB Lite worker after its process died.

        Full singleton reset: close_driver(teardown=True) drops the dead
        process ref AND clears FalkorDBManager._failed_configurations for our
        socket (one failed connect blacklists the config class-wide and would
        otherwise block every respawn). test_connection() cannot be used — it
        is a static helper that runs an ephemeral manager and stops the
        freshly-spawned worker on return.
        """
        import logging as _lg
        _lg.getLogger("cgci-daemon").warning("FalkorDB worker lost; respawning")
        with STATE.recovery_lock:
            if STATE.stopping or background_block_reason():
                raise RuntimeError("WORKER_RECOVERY_DEFERRED_MEMORY_PRESSURE")
            db = STATE.db_manager
            # Another query may already have restored the connection.
            if db.is_connected():
                return
            db.close_driver(teardown=True)
            FalkorDBManager._failed_configurations.discard(db._configuration_key)
            STATE.graph._driver = None
            db.get_driver()
        _lg.getLogger("cgci-daemon").warning("FalkorDB worker respawned OK")

    STATE.graph.on_worker_lost = _respawn_worker
    import concurrent.futures
    STATE.index_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=INDEX_CONCURRENCY, thread_name_prefix="cgci-index")
    STATE.lexical_worker = DebouncedWorker(
        _run_zoekt, admitted=lambda: not STATE.stopping and not background_block_reason(),
        on_error=lambda exc: note_error(f"lexical worker: {exc}"))

    if COMPONENTS["graph"] != "ok":
        return

    _init_watcher()


def _init_watcher() -> None:

    from codegraphcontext.core.jobs import JobManager
    from codegraphcontext.core.watcher import CodeWatcher
    from codegraphcontext.tools.graph_builder import GraphBuilder
    gm = JobManager()
    gb = GraphBuilder(STATE.db_manager, gm, STATE.loop)
    STATE.watcher_builder = gb
    STATE.watcher = CodeWatcher(gb, gm)
    # The watcher's debounce timers call graph updates synchronously inside its
    # own threads; those updates run through CGC's own DB session handling.


@app.on_event("startup")
async def _startup() -> None:
    STATE.stopping = False
    STATE.loop = asyncio.get_running_loop()
    import concurrent.futures
    STATE.loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(
        max_workers=4, thread_name_prefix="cgci-query"))
    STATE.index_queue = asyncio.Queue(maxsize=64)
    await asyncio.get_running_loop().run_in_executor(None, init_core)
    # No index job can survive a daemon restart: clear in-flight flags so
    # they cannot suppress future watcher events forever.
    try:
        with _ws_lock:
            ws = _load_watch_state()
            changed = False
            for st in ws.values():
                if st.pop("indexing_since", None) is not None:
                    changed = True
            if changed:
                _save_watch_state(ws)
    except Exception:
        pass
    # resume watchers for registered repos
    for rec in registry.list_repos():
        try:
            start_watch(rec)
        except Exception as e:
            note_error(f"watch start failed for {rec['repo_id']}: {e}")
            COMPONENTS["watcher"] = "degraded"
    STATE.index_task = asyncio.create_task(_index_queue_loop())
    STATE.registry_task = asyncio.create_task(refresh_registry_loop())


@app.on_event("shutdown")
async def _shutdown() -> None:
    STATE.stopping = True
    for task in (STATE.registry_task, STATE.index_task):
        if task:
            task.cancel()
    await asyncio.gather(*(t for t in (STATE.registry_task, STATE.index_task) if t),
                         return_exceptions=True)
    if STATE.watcher:
        await asyncio.to_thread(STATE.watcher.stop)
    if STATE.lexical_worker:
        await asyncio.to_thread(STATE.lexical_worker.close)
    if STATE.index_executor:
        await asyncio.to_thread(STATE.index_executor.shutdown, wait=True, cancel_futures=True)
    if STATE.db_manager:
        def close_database():
            # A bounded join cannot guarantee an in-flight writer is done.
            # Wait for its shared lock before closing the driver's connection.
            with STATE.write_lock:
                STATE.db_manager.close_driver(teardown=True)
        await asyncio.to_thread(close_database)


async def refresh_registry_loop() -> None:
    """Periodically re-read git head/dirty so freshness stays honest."""
    while True:
        try:
            if COMPONENTS["graph"] != "ok" and not background_block_reason():
                try:
                    await asyncio.to_thread(STATE.graph.on_worker_lost)
                    await asyncio.to_thread(STATE.graph.query, "RETURN 1 AS ok")
                    COMPONENTS["graph"] = "ok"
                    if STATE.watcher is None:
                        await asyncio.to_thread(_init_watcher)
                        for rec in registry.list_repos():
                            start_watch(rec)
                except Exception as exc:
                    note_error(f"graph recovery deferred: {exc}")
            for rec in registry.list_repos():
                head = await asyncio.get_running_loop().run_in_executor(
                    None, registry.git_head, rec["path"])
                # Preserve the commit at index time; overwriting it would
                # hide a moved HEAD and racing watcher bookkeeping.
                registry.upsert_repo({"repo_id": rec["repo_id"],
                    "observed_head": head, "head_checked_at": time.time()})
        except Exception as e:
            note_error(f"registry refresh: {e}")
        await asyncio.sleep(300)


# ----------------------------------------------------------------------
# Indexing
# ----------------------------------------------------------------------
def find_repo_in_cgc(path: str) -> Optional[Dict[str, Any]]:
    try:
        rows = STATE.graph.query(
            "MATCH (r:Repository) WHERE r.path STARTS WITH $p OR $p STARTS WITH r.path "
            "RETURN r.name AS name, r.path AS path LIMIT 5", p=path)
        return rows[0] if rows else None
    except Exception:
        return None


async def run_index_job(job: Dict[str, Any]) -> None:
    """Submit once to the bounded, coalescing queue; never flood the executor."""
    if job.get("submitted") or job["status"] != "queued":
        return
    if STATE.stopping or STATE.index_queue is None:
        job.update(status="failed", error="DAEMON_STOPPING", ended_at=time.time())
        return
    try:
        STATE.index_queue.put_nowait(job)
        job["submitted"] = True
    except asyncio.QueueFull:
        job.update(status="failed", error="INDEX_QUEUE_FULL", ended_at=time.time())


async def _index_queue_loop() -> None:
    while True:
        job = await STATE.index_queue.get()
        try:
            while not STATE.stopping:
                reason = background_block_reason()
                if COMPONENTS["graph"] != "ok":
                    reason = "GRAPH_UNAVAILABLE"
                if not reason:
                    break
                job["wait_reason"] = reason
                await asyncio.sleep(2)
            if STATE.stopping:
                return
            job.pop("wait_reason", None)
            await STATE.loop.run_in_executor(STATE.index_executor, _index_job_sync, job)
            if job.pop("rerun_requested", False):
                STATE.pending_reconciles.add(job["repo_id"])
        except Exception as exc:
            job.update(status="failed", error=str(exc)[-800:], ended_at=time.time())
            note_error(f"index worker job failed: {exc}")
        finally:
            STATE.index_queue.task_done()
        # Keep overflow follow-ups outside the bounded submission queue until
        # capacity is available. A saturated queue must not kill its worker.
        for rid in list(STATE.pending_reconciles):
            try:
                await run_index_job(new_job(rid, force=True))
                STATE.pending_reconciles.discard(rid)
            except HTTPException:
                break


def _index_job_sync(job: Dict[str, Any]) -> None:
    repo_id = job["repo_id"]
    job["status"] = "running"
    job["started_at"] = time.time()
    try:
        # Reset freshness/tombstones before releasing the same lock used by
        # live updates; otherwise a just-completed edit can be erased by the
        # full-index bookkeeping racing after it.
        with STATE.write_lock:
            asyncio.run(_do_index(job))
            if job["status"] != "failed":
                _post_index_bookkeeping(job)
                job["status"] = "completed"
    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)[-800:]
        note_error(f"index {repo_id}: {e}")
        try:
            with _ws_lock:
                ws = _load_watch_state()
                _repo_ws(ws, repo_id).pop("indexing_since", None)
                _save_watch_state(ws)
        except Exception:
            pass
    if job["status"] != "completed":
        # A partial/failed write must never advance the generation, clear
        # tombstones, or pretend the precise index is fresh.
        with _ws_lock:
            ws = _load_watch_state()
            _repo_ws(ws, repo_id).pop("indexing_since", None)
            _save_watch_state(ws)
        registry.upsert_repo({"repo_id": repo_id, "last_index_error": job.get("error", "INDEX_FAILED")})
    job["ended_at"] = time.time()


async def _do_index(job: Dict[str, Any]) -> None:
    repo_id = job["repo_id"]
    job["indexed_head"] = registry.git_head(repo_id)
    import time as _t
    try:
        with _ws_lock:
            ws = _load_watch_state()
            _repo_ws(ws, repo_id)["indexing_since"] = _t.time()
            _save_watch_state(ws)
    except Exception:
        pass
    from codegraphcontext.core.jobs import JobManager
    from codegraphcontext.tools.graph_builder import GraphBuilder
    gm = JobManager()
    upstream_job = gm.create_job(repo_id)
    from codegraphcontext.tools.indexing.discovery import discover_files_to_index
    gb = GraphBuilder(STATE.db_manager, gm, asyncio.get_running_loop())
    # Serialize a full (re)index against the repo's live watcher: the handler
    # serializes its own incremental updates with _update_lock, and racing a
    # full rebuild against flood events orphaned symbol subgraphs (duplicate
    # File nodes, undeletable ghosts). Same lock = one writer per repo.
    with STATE.write_lock:
        if STATE.stopping:
            raise RuntimeError("DAEMON_STOPPING")
        reason = background_block_reason()
        if reason:
            raise RuntimeError(reason)
        # Full refresh must also reconcile directory deletions and files now
        # excluded by ignore rules. Upstream's build operation only upserts.
        current, _ = discover_files_to_index(Path(repo_id), supported_extensions=set(gb.parsers))
        live_paths = {p.resolve().as_posix() for p in current if p.is_file()}
        stale_paths = sorted(gb.get_repo_file_paths(Path(repo_id)) - live_paths)
        with STATE.db_manager.get_driver().session() as session:
            for offset in range(0, len(stale_paths), 100):
                session.run("UNWIND $paths AS p MATCH (n) WHERE n.path = p DETACH DELETE n",
                            paths=stale_paths[offset:offset + 100])
        job["pruned_stale_files"] = len(stale_paths)
        await gb.build_graph_from_path_async(
            Path(repo_id), is_dependency=False, job_id=upstream_job, cgcignore_path=None)
        result = gm.get_job(upstream_job)
        if result.status.value == "completed":
            handler = (getattr(STATE.watcher, "handlers", {}) or {}).get(repo_id)
            if handler:
                handler.imports_map = gb.pre_scan_imports(handler._iter_supported_files())
    job["summary"] = getattr(gb, "last_index_summary", {}) or {}
    result = gm.get_job(upstream_job)
    if result.status.value != "completed" or job["summary"].get("failed_files"):
        raise RuntimeError("INDEX_INCOMPLETE: " + "; ".join(result.errors or [])
                           + str(job["summary"].get("failed_file_details", ""))[:500])


def _post_index_bookkeeping(job: Dict[str, Any]) -> None:
    repo_id = job["repo_id"]
    try:
        rec = registry.get_repo(repo_id) or {"repo_id": repo_id, "path": repo_id}
        head = registry.git_head(repo_id)
        rec.update(job.get("indexed_head", head))
        rec["observed_head"] = head
        rec["index_generation"] = registry.next_generation(repo_id)
        rec["incremental_saves_since_full_index"] = 0
        rec["last_index_error"] = ""
        _drift_counts[repo_id] = 0
        rec["last_updated"] = time.time()
        try:
            stats = STATE.graph.repo_stats(repo_id)
            rec["graph_stats"] = {
                "files": stats.get("files"),
                "labels": {r["label"]: r["n"] for r in stats.get("labels", []) if r.get("label")},
                "edges": {r["rel"]: r["n"] for r in stats.get("edges", []) if r.get("rel")},
                "scip_call_edges": sum(int(e.get("scip_n") or 0) for e in stats.get("edges", []) if e.get("rel") == "CALLS"),
            }
        except Exception as e:
            note_error(f"post-index stats: {e}")
        registry.upsert_repo(rec)
        try:
            clear_repo_tombstones(repo_id)
            rec = registry.get_repo(repo_id) or rec
            rec["active_tombstones"] = 0
            registry.upsert_repo(rec)
        except Exception as e:
            note_error(f"tombstone clear after index: {e}")
        try:
            # The full index just ingested every current file. Pending
            # debounce timers from the event flood that raced it carry no new
            # information (their per-file incremental re-links are O(seconds)
            # each on the shared graph) — drop them, and mark the index
            # completion time so already-armed events can be rejected by
            # mtime in the wrapper.
            import time as _t
            with _ws_lock:
                ws = _load_watch_state()
                st = _repo_ws(ws, repo_id)
                # Files saved while indexing was running have not necessarily
                # been read by the scan. Only discard events predating start.
                st["full_index_at"] = float(st.get("indexing_since") or job["started_at"])
                st.pop("indexing_since", None)
                _save_watch_state(ws)
        except Exception as e:
            note_error(f"post-index timer cancel: {e}")
        try:
            # orphan sweep: parsed symbols whose file path has no File node
            # left (historical full-index/watcher races) are undeletable by
            # the normal path-based deletion — remove them explicitly.
            driver = STATE.db_manager.get_driver()
            with driver.session() as sess:
                sess.run(
                    "MATCH (n) WHERE n.path STARTS WITH $rp "
                    "AND (n:Function OR n:Class OR n:Struct OR n:Interface "
                    "     OR n:Trait OR n:Enum OR n:Record OR n:Variable OR n:Macro) "
                    "OPTIONAL MATCH (f:File) WHERE f.path = n.path "
                    "WITH n, count(f) AS files WHERE files = 0 "
                    "DETACH DELETE n",
                    rp=repo_id + "/")
        except Exception as e:
            note_error(f"orphan sweep {repo_id}: {e}")
        try:
            if not STATE.stopping:
                STATE.loop.call_soon_threadsafe(start_watch, rec)
        except Exception:
            start_watch(rec)
    except Exception as e:
        note_error(f"post-index registry: {e}")
        raise
    # Persist the graph: without this, incremental work lives only in the
    # worker's RAM until a graceful shutdown (kill -9 would lose it).
    job["persisted"] = _persist_graph(repo_id)
    # lexical plane refresh (thread, debounced burst-safe full rebuild)
    schedule_zoekt(repo_id, delay=2.0 if job.get("force") else 0.0)


def start_watch(rec: Dict[str, Any]) -> None:
    if STATE.stopping or STATE.watcher is None or rec.get("index_deferred") is True:
        return
    rid = rec["repo_id"]
    COMPONENTS["watcher"] = "degraded"
    try:
        if rid in STATE.watcher.watched_paths:
            handler = STATE.watcher.handlers.get(rid)
            current_inode = os.stat(rid).st_ino
            if handler and getattr(handler, "_watched_inode", None) == current_inode:
                _watcher_health()
                return
            # An inotify watch silently dies when its directory is removed
            # (rm -rf / checkout / copytree) even if the path is immediately
            # recreated — path existence cannot distinguish a live watch from
            # a dead one. start_watch runs at startup and after each index
            # job only, so unconditionally reschedule: idempotent, cheap.
            w = STATE.watcher.watches.get(rid)
            try:
                if w is not None:
                    STATE.watcher.observer.unschedule(w)
            except Exception:
                pass
            STATE.watcher.watches.pop(rid, None)
            old_handler = STATE.watcher.handlers.pop(rid, None)
            if old_handler is not None:
                old_handler.close(wait=False)
            STATE.watcher.watched_paths.discard(rid)
        res = STATE.watcher.watch_directory(rid, perform_initial_scan=False,
                                            sync_on_start=False)
        # Upstream CodeWatcher only calls observer.start() inside
        # unwatch_directory — scheduling a watch never starts the observer
        # thread, so no filesystem events would ever fire. Start it here.
        if not STATE.watcher.observer.is_alive():
            STATE.watcher.observer.start()
            log.info("watchdog observer started")
        handler = STATE.watcher.handlers.get(rid)
        if handler is not None:
            handler._watched_inode = os.stat(rid).st_ino
            handler._update_lock = STATE.write_lock
            handler.before_update = lambda: (not STATE.stopping and COMPONENTS["graph"] == "ok"
                                             and not background_block_reason())
            handler.on_overflow = lambda path: _schedule_reconcile(str(path))
            # Remove irrelevant historical tombstones from accounting. They
            # never represented code; no database deletion is needed.
            with _ws_lock:
                ws = _load_watch_state()
                st = _repo_ws(ws, rid)
                st["tombstones"] = {p: g for p, g in st.get("tombstones", {}).items()
                    if Path(p).suffix in handler.graph_builder.parsers and not handler._should_ignore(p)}
                _save_watch_state(ws)
            _wrap_handler_for_scip_drift(rid, handler)
        _watcher_health()
        log.info("watching %s -> %s", rid, res)
    except Exception as e:
        note_error(f"watch {rid}: {e}")
        COMPONENTS["watcher"] = "degraded"


def _watcher_health() -> None:
    registered = len([rec for rec in registry.list_repos() if rec.get("index_deferred") is not True])
    watcher = STATE.watcher
    if watcher is None:
        COMPONENTS["watcher"] = "degraded" if registered else "ok"
        return
    errors = any(getattr(h, "_watch_error", "") for h in watcher.handlers.values())
    emitters = getattr(watcher.observer, "emitters", ())
    live = all(e.is_alive() for e in emitters)
    COMPONENTS["watcher"] = "ok" if (len(watcher.watched_paths) == registered and not errors and live) else "degraded"


# Incremental saves re-link CALLS with Tree-sitter only: SCIP-precise edges
# drift on edited files. Track drift; schedule a full (SCIP) reindex once the
# counter passes a threshold, and surface the drift in freshness labels.
SCIP_DRIFT_REINDEX_THRESHOLD = 25
_drift_counts: Dict[str, int] = {}

# ---------------------------------------------------------------------------
# v1.1 watch consistency: monotonic per-repo generation + tombstones.
#
# Mechanism (replaces "hope the debounce ordering is right"):
#   * every accepted watcher event bumps repo.generation
#   * DELETE records  tombstones[path] = generation
#   * a MODIFY/CREATE for a path that no longer exists on disk is a STALE
#     event (debounce firing after the delete) -> dropped before it can write
#   * after every incremental update, nodes whose path is tombstoned are
#     purged (DETACH DELETE) — this removes ghosts that late caller-file
#     relinks re-created via MERGE (callee {name, path} match recreates the
#     node), so ghost lifetime is bounded by the next event, not by the
#     drift>=25 full-rebuild backstop
#   * a MODIFY for a tombstoned path whose file EXISTS again is a legitimate
#     re-create -> tombstone cleared
# ---------------------------------------------------------------------------
WATCH_STATE_PATH = f"{STATE_DIR}/watch_state.json"
_ws_lock = threading.Lock()


def _load_watch_state() -> Dict[str, Any]:
    try:
        with open(WATCH_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_watch_state(ws: Dict[str, Any]) -> None:
    tmp = WATCH_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ws, f)
    os.replace(tmp, WATCH_STATE_PATH)


def _repo_ws(ws: Dict[str, Any], repo_id: str) -> Dict[str, Any]:
    return ws.setdefault(repo_id, {"generation": 0, "tombstones": {}})


def _purge_tombstoned_paths(repo_id: str) -> None:
    with _ws_lock:
        ws = _load_watch_state()
        st = _repo_ws(ws, repo_id)
        paths = list(st.get("tombstones", {}).keys())
        recent = list(st.get("recent_paths", []))
    if not paths and not recent:
        return
    try:
        driver = STATE.db_manager.get_driver()
        with driver.session() as sess:
            for offset in range(0, len(paths), 100):
                sess.run("UNWIND $paths AS p MATCH (n) WHERE n.path = p DETACH DELETE n",
                         paths=paths[offset:offset + 100])
            if recent:
                # defense-in-depth: MERGE-resurrected callee stubs carry only
                # {name, path} (no line_number) — real parsed symbols always
                # have one. Remove stubs on recently-touched paths only.
                sess.run(
                    "UNWIND $paths AS p MATCH (n) WHERE n.path = p "
                    "AND (n:Function OR n:Class OR n:Struct OR n:Interface "
                    "     OR n:Trait OR n:Enum OR n:Record) "
                    "AND n.line_number IS NULL DETACH DELETE n",
                    paths=recent)
        if paths:
            log.info("tombstone purge for %s: %d path(s)", repo_id, len(paths))
    except Exception as e:
        note_error(f"tombstone purge {repo_id}: {e}")


def _sync_tombstone_count(repo_id: str) -> None:
    with _ws_lock:
        ws = _load_watch_state()
        n = len(_repo_ws(ws, repo_id).get("tombstones", {}))
    rec = registry.get_repo(repo_id) or {"repo_id": repo_id, "path": repo_id}
    rec["active_tombstones"] = n
    registry.upsert_repo(rec)


def clear_repo_tombstones(repo_id: str) -> None:
    """A full (re)index reconciles everything — drop stale tombstones."""
    with _ws_lock:
        ws = _load_watch_state()
        st = ws.get(repo_id)
        if st and st.get("tombstones"):
            st["tombstones"] = {}
            _save_watch_state(ws)


def _wrap_handler_for_scip_drift(repo_id: str, handler: Any) -> None:
    """v1.1: wrap modification + removal with generation/tombstone semantics
    (stale-event rejection, ghost purge) and the pre-existing SCIP-drift
    accounting."""
    orig = handler._handle_modification
    orig_removal = handler._handle_removal

    def wrapped(event_path_str: str) -> None:
        import pathlib as _pl
        pth = _pl.Path(event_path_str)
        if pth.suffix not in handler.graph_builder.parsers or handler._should_ignore(pth):
            return
        with _ws_lock:
            ws = _load_watch_state()
            st = _repo_ws(ws, repo_id)
            st["generation"] = int(st.get("generation", 0)) + 1
            norm = pth.resolve().as_posix()
            if not pth.exists():
                # Path gone: upstream on_deleted routes here (it calls
                # _handle_modification, NOT _handle_removal), and a
                # modify-then-delete race lands here too. Treat as DELETE:
                # tombstone + real removal + purge. Dropping it (the naive
                # "stale event" response) would leave the old nodes forever.
                st["tombstones"][norm] = st["generation"]
                _save_watch_state(ws)
                log.info("watcher event for missing path -> DELETE: %s", norm)
                _ws_delete = True
            else:
                fia = float(st.get("full_index_at") or 0)
                isr = float(st.get("indexing_since") or 0)
                try:
                    mtime = pth.stat().st_mtime
                except OSError:
                    mtime = None
                if isr and mtime and mtime <= isr:
                    # a full index for this repo is queued/running and will
                    # ingest this exact content — the event is redundant.
                    _save_watch_state(ws)
                    log.debug("event dropped (full index in flight): %s", norm)
                    return
                if fia and mtime and mtime <= fia:
                    # content already ingested by the full index that just
                    # completed -> this flood event is redundant, drop it
                    _save_watch_state(ws)
                    log.debug("redundant flood event dropped (pre-index mtime): %s", norm)
                    return
                _ws_delete = False
                recent = st.setdefault("recent_paths", [])
                if norm in recent:
                    recent.remove(norm)
                recent.append(norm)
                del recent[:-50]
                if norm in st.get("tombstones", {}):
                    # file exists again -> legitimate re-create
                    del st["tombstones"][norm]
                    log.info("tombstone cleared (file re-created): %s", norm)
                _save_watch_state(ws)

        if _ws_delete:
            orig_removal(event_path_str)
            _purge_tombstoned_paths(repo_id)
            _sync_tombstone_count(repo_id)
            schedule_zoekt(repo_id, delay=ZOEKT_DEBOUNCE_S)
            return

        orig(event_path_str)

        n = _drift_counts.get(repo_id, 0) + 1
        _drift_counts[repo_id] = n
        rec = registry.get_repo(repo_id) or {"repo_id": repo_id, "path": repo_id}
        rec["incremental_saves_since_full_index"] = n
        rec["incremental_precision"] = "ast_heuristic"
        registry.upsert_repo(rec)

        # remove ghosts that this (or any earlier late) event re-created
        _purge_tombstoned_paths(repo_id)
        _sync_tombstone_count(repo_id)

        if n == SCIP_DRIFT_REINDEX_THRESHOLD:
            log.info("scip drift threshold hit for %s; scheduling full reindex", repo_id)
            _schedule_reconcile(repo_id)

        schedule_zoekt(repo_id, delay=ZOEKT_DEBOUNCE_S)

    def wrapped_removal(path_str: str) -> None:
        pth = Path(path_str)
        if pth.suffix not in handler.graph_builder.parsers or handler._should_ignore(pth):
            return
        if pth.exists():
            wrapped(path_str)
            return
        orig_removal(path_str)
        import pathlib as _pl
        norm = _pl.Path(path_str).resolve().as_posix()
        with _ws_lock:
            ws = _load_watch_state()
            st = _repo_ws(ws, repo_id)
            st["generation"] = int(st.get("generation", 0)) + 1
            st["tombstones"][norm] = st["generation"]
            _save_watch_state(ws)
        log.info("tombstone recorded: %s", norm)
        _purge_tombstoned_paths(repo_id)
        _sync_tombstone_count(repo_id)
        schedule_zoekt(repo_id, delay=ZOEKT_DEBOUNCE_S)

    handler._handle_modification = wrapped  # type: ignore[method-assign]
    handler._handle_removal = wrapped_removal  # type: ignore[method-assign]


def schedule_zoekt(repo_id: str, delay: float = 0.0) -> None:
    """All repositories share one bounded, debounced lexical worker."""
    if not STATE.stopping and STATE.lexical_worker:
        registry.upsert_repo({"repo_id": repo_id, "lexical_dirty": True,
                              "lexical_dirty_at": time.time()})
        try:
            STATE.lexical_worker.schedule(repo_id, delay)
        except RuntimeError as exc:
            note_error(f"lexical scheduling: {exc}")
            registry.upsert_repo({"repo_id": repo_id, "zoekt_last_ok": False,
                                  "zoekt_last_error": str(exc)})


def _run_zoekt(repo_id: str) -> None:
    with STATE.write_lock:
        if STATE.stopping:
            return
        if background_block_reason():
            schedule_zoekt(repo_id, delay=2)
            return
        t0 = time.time()
        rec = registry.get_repo(repo_id)
        if not rec:
            return
        try:
            _index_zoekt(repo_id, rec, t0)
        finally:
            _persist_graph(repo_id)


def _index_zoekt(repo_id, rec, t0):
    try:
        res = zoekt.index_repo(repo_id, rec["path"])
    except Exception as exc:
        res = {"ok": False, "stderr": str(exc)[-300:]}
    dur = time.time() - t0
    log.info("zoekt index %s ok=%s %.1fs", repo_id, res.get("ok"), dur)
    rec2 = registry.get_repo(repo_id) or {"repo_id": repo_id, "path": repo_id}
    rec2["zoekt_last_ok"] = bool(res.get("ok"))
    rec2["lexical_dirty"] = not bool(res.get("ok"))
    rec2["zoekt_last_updated"] = time.time()
    rec2["zoekt_last_duration_s"] = round(dur, 1)
    rec2["zoekt_last_error"] = "" if res.get("ok") else (res.get("stderr") or "")[-300:]
    if res.get("repo_name"):
        rec2["zoekt_name"] = res["repo_name"]
    registry.upsert_repo(rec2)
    COMPONENTS["zoekt"] = "ok" if res.get("ok") else "degraded"
    if not res.get("ok"):
        note_error(f"zoekt-index failed for {repo_id}: {res.get('stderr','')[:200]}")


def _persist_graph(repo_id: str) -> bool:
    error = ""
    try:
        import redis
        with redis.Redis(unix_socket_path=STATE.db_manager.socket_path,
                         socket_connect_timeout=2, socket_timeout=60) as client:
            client.save()
    except Exception as exc:
        error = str(exc)[-300:]
        note_error(f"graph persistence: {error}")
    registry.upsert_repo({"repo_id": repo_id, "graph_persistence_error": error})
    return not error

class AddRepoBody(BaseModel):
    path: str
    name: Optional[str] = None
    index: bool = True
    defer_home_index: bool = False


@app.post("/repos/add")
async def repos_add(body: AddRepoBody):
    p = Path(body.path).expanduser().resolve()
    if not p.is_dir():
        raise HTTPException(404, "REPO_NOT_FOUND")
    if body.defer_home_index:
        import pwd
        import subprocess
        actual_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        git = subprocess.run(["/usr/bin/git", "-C", str(p), "rev-parse", "--show-toplevel"],
                             capture_output=True, timeout=5,
                             env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
        if body.index or p != actual_home or git.returncode == 0:
            raise HTTPException(400, "DEFERRED_INDEX_REQUIRES_NON_GIT_UID_HOME")
    rid = registry.repo_id_for(str(p))
    if registry.get_repo(rid):
        raise HTTPException(409, "REPO_ALREADY_REGISTERED")
    rec = {
        "repo_id": rid,
        "path": str(p),
        "name": body.name or p.name,
        "registered_at": time.time(),
    }
    rec.update(registry.git_head(str(p)))
    if body.defer_home_index:
        rec["index_deferred"] = True
    registry.upsert_repo(rec)
    if body.index:
        job = new_job(rid, force=False)
        asyncio.create_task(run_index_job(job))
        return {"repo": rec, "job": job_public(job)}
    return {"repo": rec}


class IndexBody(BaseModel):
    repo: Optional[str] = None
    path: Optional[str] = None
    force: bool = True


def new_job(repo_id: str, force: bool) -> Dict[str, Any]:
    with STATE.jobs_lock:
        active = [j for j in STATE.jobs.values() if j["status"] in ("queued", "running")]
        for existing in active:
            if existing["repo_id"] == repo_id:
                existing["force"] |= force
                if existing["status"] == "running":
                    existing["rerun_requested"] = True
                return existing
        if len(active) >= 64:
            raise HTTPException(429, "INDEX_QUEUE_FULL")
        finished = sorted((j for j in STATE.jobs.values() if j["status"] not in ("queued", "running")),
                          key=lambda j: j["queued_at"], reverse=True)
        for old in finished[127:]:
            del STATE.jobs[old["job_id"]]
        STATE.job_seq += 1
        job = {"job_id": f"idx-{STATE.job_seq}-{int(time.time())}",
               "repo_id": repo_id, "force": force, "status": "queued", "queued_at": time.time()}
        STATE.jobs[job["job_id"]] = job
        return job


def _schedule_reconcile(repo_id: str) -> None:
    def submit():
        if STATE.stopping:
            return
        try:
            job = new_job(repo_id, force=True)
            asyncio.create_task(run_index_job(job))
        except HTTPException as exc:
            if len(STATE.pending_reconciles) < 64:
                STATE.pending_reconciles.add(repo_id)
            note_error(f"reconcile {repo_id}: {exc.detail}")
            registry.upsert_repo({"repo_id": repo_id, "last_index_error": exc.detail})
    STATE.loop.call_soon_threadsafe(submit)


def job_public(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if k not in ("repo_id", "submitted")} | {"repo": job.get("repo_id")}


@app.post("/index")
async def index(body: IndexBody):
    rid = body.path and registry.repo_id_for(body.path)
    if not rid:
        rec = registry.resolve_repo(body.repo) if body.repo else registry.default_repo()
        if not rec:
            raise HTTPException(404, "REPO_NOT_INDEXED")
        rid = rec["repo_id"]
    job = new_job(rid, body.force)
    rec = registry.get_repo(rid)
    if rec and rec.get("index_deferred") is True:
        # Only a successfully admitted explicit refresh enables the normal
        # index/watch lifecycle; a full queue must keep HOME deferred.
        registry.upsert_repo({"repo_id": rid, "index_deferred": False})
    asyncio.create_task(run_index_job(job))
    return job_public(job)


@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    job = STATE.jobs.get(job_id)
    if not job:
        raise HTTPException(404, "JOB_NOT_FOUND")
    return job_public(job)


@app.get("/jobs")
async def list_jobs():
    with STATE.jobs_lock:
        return [job_public(j) for j in sorted(STATE.jobs.values(), key=lambda x: -x["queued_at"])[:50]]


# ----------------------------------------------------------------------
# Queries
# ----------------------------------------------------------------------
def _resolve(rec_repo: Optional[str]) -> Dict[str, Any]:
    rec = registry.resolve_repo(rec_repo or "") if rec_repo else registry.default_repo()
    if not rec:
        raise HTTPException(404, "REPO_NOT_INDEXED")
    return rec


def envelope(rec: Dict[str, Any], data: Any, degraded: Optional[List[str]] = None) -> Dict[str, Any]:
    d = degraded or []
    if COMPONENTS["graph"] != "ok":
        d = list({*d, "graph:" + COMPONENTS["graph"]})
    if COMPONENTS["zoekt"] != "ok":
        d = list({*d, "zoekt:" + COMPONENTS["zoekt"]})
    if COMPONENTS["watcher"] != "ok":
        d = list({*d, "watcher:" + COMPONENTS["watcher"]})
    if rec.get("last_index_error"):
        d = list({*d, "index:" + rec["last_index_error"][:100]})
    if rec.get("zoekt_last_ok") is False:
        d = list({*d, "lexical_index_stale"})
    elif rec.get("lexical_dirty"):
        d = list({*d, "lexical_index_pending"})
    if rec.get("graph_persistence_error"):
        d = list({*d, "graph_persistence_failed"})
    return {
        "repo": rec.get("name"),
        "repo_id": rec.get("repo_id"),
        "commit": rec.get("commit_sha"),
        "branch": rec.get("branch"),
        "working_tree_dirty": rec.get("working_tree_dirty"),
        "index_generation": rec.get("index_generation"),
        "freshness": registry.freshness(rec),
        "degraded": d,
        "data": data,
    }


async def async_envelope(rec, data, degraded=None):
    return await asyncio.to_thread(envelope, rec, data, degraded)


@app.get("/health")
async def health():
    ok = True
    busy = False
    try:
        if STATE.graph is None:
            raise RuntimeError("GRAPH_NOT_INITIALIZED")
        await asyncio.to_thread(STATE.graph.query, "RETURN 1 AS ok")
        COMPONENTS["graph"] = "ok"
    except GraphUnavailable as e:
        if str(e) == "QUERY_BUSY":
            busy = True
        else:
            COMPONENTS["graph"] = "degraded"
            ok = False
            note_error(f"health graph: {e}")
    except Exception as e:
        COMPONENTS["graph"] = "degraded"
        ok = False
        note_error(f"health graph: {e}")
    shards_ok = any(Path(zoekt.SHARD_DIR).glob("*.zoekt"))
    COMPONENTS["zoekt"] = "ok" if shards_ok else ("empty" if Path(zoekt.SHARD_DIR).exists() else "unknown")
    COMPONENTS["engineering_memory"] = await asyncio.get_running_loop().run_in_executor(None, em_health)
    _watcher_health()
    if registry.list_repos() and COMPONENTS["watcher"] != "ok":
        ok = False
    return {
        "status": "busy" if busy else ("ok" if ok else "degraded"),
        "components": COMPONENTS,
        "repos": len(registry.list_repos()),
        "last_errors": LAST_ERRORS[-10:],
        "resources": memory_snapshot(),
        "background_wait_reason": background_block_reason(),
        "graph_backend": "falkordb",
        "watched_repos": len(STATE.watcher.watched_paths) if STATE.watcher else 0,
    }


class SearchBody(BaseModel):
    query: str
    mode: str = "literal"
    repo: Optional[str] = None
    limit: int = Field(default=30, ge=1, le=200)


@app.post("/search")
async def search_code(body: SearchBody):
    if body.mode not in ("literal", "regex", "symbol", "path"):
        raise HTTPException(400, "INVALID_MODE")
    rec = _resolve(body.repo) if body.repo else None
    rid = rec["repo_id"] if rec else None
    res = await asyncio.get_running_loop().run_in_executor(
        None, lambda: zoekt.search(body.query, body.mode, rid, body.limit))
    matches = filter_sensitive(res.get("matches", []))
    data = {"matches": matches, "truncated": res.get("truncated", False),
            "query": body.query, "mode": body.mode, "precision": "lexical"}
    if res.get("error"):
        data["error"] = res["error"]
    for key in ("retryable", "limit_capped", "detail", "stats"):
        if key in res:
            data[key] = res[key]
    return await async_envelope(rec, data) if rec else {"repo": None, "data": data}


class SymbolBody(BaseModel):
    symbol: str
    repo: Optional[str] = None
    limit: int = Field(default=20, ge=1, le=200)


@app.post("/symbol")
async def find_symbol(body: SymbolBody):
    rec = _resolve(body.repo)
    try:
        rows = await asyncio.get_running_loop().run_in_executor(
            None, lambda: STATE.graph.find_symbol(body.symbol, rec["path"], body.limit))
    except Exception as e:
        raise HTTPException(503, f"GRAPH_UNAVAILABLE: {e}")
    rows = [dict(r, path_rel=_rel(rec["path"], r.get("path"))) for r in rows]
    data = {"matches": rows, "count": len(rows)}
    if not rows:
        data["error"] = "SYMBOL_NOT_FOUND"
    elif STATE.graph.ambiguous(rows):
        data["error"] = "AMBIGUOUS_SYMBOL"
    return await async_envelope(rec, data)


class RelationBody(BaseModel):
    query_type: str
    target: str
    repo: Optional[str] = None
    depth: Optional[int] = Field(default=None, ge=1, le=6)
    context: Optional[str] = None
    limit: int = Field(default=100, ge=1, le=800)


VALID_REL = {
    "find_callers", "find_callees", "find_all_callers", "find_all_callees",
    "find_importers", "who_modifies", "class_hierarchy", "overrides",
    "dead_code", "call_chain", "module_deps", "variable_scope",
    "find_complexity", "find_functions_by_argument", "find_functions_by_decorator",
}


@app.post("/relations")
async def relations(body: RelationBody):
    if body.query_type not in VALID_REL:
        raise HTTPException(400, f"INVALID_QUERY_TYPE; valid: {sorted(VALID_REL)}")
    rec = _resolve(body.repo)
    try:
        rows = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: STATE.graph.relations(body.query_type, body.target,
                                          rec_path=rec["path"], depth=body.depth,
                                          context=body.context, limit=body.limit))
    except Exception as e:
        raise HTTPException(503, f"GRAPH_UNAVAILABLE: {e}")
    data = {"query_type": body.query_type, "target": body.target, "results": rows}
    if isinstance(rows, dict):
        data["results"] = rows
    return await async_envelope(rec, data)


class ImpactBody(BaseModel):
    target: str
    repo: Optional[str] = None
    depth: int = Field(default=3, ge=1, le=6)
    include_tests: bool = True


@app.post("/impact")
async def analyze_impact(body: ImpactBody):
    rec = _resolve(body.repo)
    if not rec.get("index_generation"):
        raise HTTPException(409, "INDEXING_IN_PROGRESS_OR_NEVER_INDEXED")
    try:
        res = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: impact.analyze_impact(
                STATE.graph, body.target, rec,
                depth=body.depth, include_tests=body.include_tests))
    except Exception as e:
        raise HTTPException(503, f"GRAPH_UNAVAILABLE: {e}")
    if isinstance(res, dict) and res.get("error") == "SYMBOL_NOT_FOUND":
        raise HTTPException(404, "SYMBOL_NOT_FOUND")
    if isinstance(res, dict) and res.get("error") == "REPO_PATH_NOT_FOUND":
        raise HTTPException(404, "REPO_PATH_NOT_FOUND")
    return await async_envelope(rec, res)


class ArchBody(BaseModel):
    repo: Optional[str] = None


@app.post("/architecture")
async def architecture(body: ArchBody):
    rec = _resolve(body.repo)
    try:
        res = await asyncio.get_running_loop().run_in_executor(
            None, lambda: arch.explain_architecture(STATE.graph, rec))
    except Exception as e:
        raise HTTPException(503, f"GRAPH_UNAVAILABLE: {e}")
    return await async_envelope(rec, res)


class ContextBody(BaseModel):
    query: str
    repo: Optional[str] = None
    em: bool = True


@app.post("/context")
async def get_context(body: ContextBody):
    rec = _resolve(body.repo) if body.repo else registry.default_repo()
    loop = asyncio.get_running_loop()
    # 1) graph symbols
    def graph_part_sync():
        try:
            rows = STATE.graph.find_symbol(body.query, rec["path"] if rec else None, 10) if rec else []
            callers = STATE.graph.callers(body.query, None, rec["path"])[:20] if rows else []
            return {"symbol_matches": rows, "direct_callers": callers}
        except Exception as e:
            note_error(f"context graph: {e}")
            return {"graph_degraded": True}
    # 2) lexical
    async def lexical_part():
        try:
            rid = rec["repo_id"] if rec else None
            z = await loop.run_in_executor(None, lambda: zoekt.search(body.query, "literal", rid, 12))
            return {"lexical_matches": z.get("matches", []), "lexical_error": z.get("error")}
        except Exception as e:
            return {"lexical_degraded": str(e)}
    # 3) engineering memory (optional)
    async def em_part():
        if not body.em:
            return None
        return await loop.run_in_executor(None, lambda: em_recall(body.query))

    g, z, m = await asyncio.gather(asyncio.to_thread(graph_part_sync), lexical_part(), em_part())
    data: Dict[str, Any] = {
        "CURRENT_CODE_FACTS": {"graph": g, "lexical": z, "precision": "mixed"},
    }
    if m:
        data["HISTORICAL_MEMORY"] = m
        data["note_em"] = ("historical context; current repository state wins on conflict "
                           "(task §19)")
    degraded = []
    if g.get("graph_degraded"):
        degraded.append("graph")
    return await async_envelope(rec, data, degraded) if rec else {"repo": None, "data": data}


@app.get("/graph_stats")
async def graph_stats(repo: Optional[str] = None):
    rec = _resolve(repo)
    stats = await asyncio.get_running_loop().run_in_executor(
        None, lambda: STATE.graph.repo_stats(rec["path"]))
    return await async_envelope(rec, stats)


@app.post("/graph_stats")
async def graph_stats_post(body: ArchBody):
    return await architecture(body)


@app.get("/repos")
async def list_repos():
    return registry.list_repos()


def _rel(repo_path: str, p: Optional[str]) -> str:
    from pathlib import Path as _P
    if not p:
        return ""
    try:
        return str(_P(p).resolve().relative_to(_P(repo_path).resolve()))
    except Exception:
        return p or ""


# relations via Graph facade + CodeFinder fallback
def _graph_relations(self, query_type: str, target: str, rec_path: str,
                     depth: Optional[int], context: Optional[str], limit: int):
    g: Graph = self
    d = max(1, min(depth or 3, 6))
    if query_type == "find_callers":
        sym = g.find_symbol(target, rec_path, limit=1)
        fp = sym[0]["path"] if sym else None
        return g.callers(target, None, rec_path, limit=limit)
    if query_type == "find_callees":
        return g.callees(target, None, rec_path, limit=limit)
    if query_type == "find_all_callers":
        return g.transitive(target, None, "callers", rec_path, depth=d, node_budget=min(limit, 800))
    if query_type == "find_all_callees":
        return g.transitive(target, None, "callees", rec_path, depth=d, node_budget=min(limit, 800))
    if query_type == "class_hierarchy":
        return g.hierarchy(target, rec_path)
    if query_type == "dead_code":
        return {"candidates": g.dead_code_candidates(rec_path, limit)}
    if query_type == "module_deps":
        return {"module_edges": g.module_deps(rec_path, limit)}
    if query_type == "find_importers":
        sym = g.find_symbol(target, rec_path, limit=1)
        if sym:
            fp = sym[0]["path"]
        else:
            # module-name fallback: resolve by file basename
            hits = g.query(
                "MATCH (f:File) WHERE toLower(f.path) CONTAINS $frag "
                "RETURN f.path AS p ORDER BY size(f.path) LIMIT 5",
                frag=target.lower(),
            )
            exact = [h["p"] for h in hits
                     if (h.get("p") or "").rsplit("/", 1)[-1].split(".")[0] == target]
            fp = exact[0] if exact else (hits[0]["p"] if hits else None)
            if not fp:
                return []
        return g.importers_of_file(fp, rec_path, limit)
    # remaining types: delegate to CGC CodeFinder (heavier query surface)
    from codegraphcontext.tools.code_finder import CodeFinder
    cf = CodeFinder(STATE.db_manager)
    return cf.analyze_code_relationships(query_type, target, context,
                                         repo_path=rec_path, depth=depth)


Graph.relations = _graph_relations  # type: ignore[attr-defined]


def main() -> None:
    import uvicorn
    uvicorn.run(app, host=DAEMON_HOST, port=DAEMON_PORT, log_level="info",
                access_log=False)


if __name__ == "__main__":
    main()
