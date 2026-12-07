"""
This module implements the live file-watching functionality using the `watchdog` library.
It observes directories for changes and triggers updates to the code graph.
"""

import os
import sys
import threading
import time
from pathlib import Path
import typing

from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver
from watchdog.events import FileSystemEventHandler

if typing.TYPE_CHECKING:
    from pathspec import PathSpec
    from ..tools.graph_builder import GraphBuilder
    from ..core.jobs import JobManager

from .cgcignore import build_ignore_spec
from ..tools.indexing.constants import DEFAULT_IGNORE_PATTERNS
from ..cli.config_manager import get_config_value
from ..utils.debug_log import debug_log, info_logger, error_logger, warning_logger


POLLING_ENV_VAR = "CGC_WATCH_POLLING"
TRUE_ENV_VALUES = {"1", "true", "yes", "on"}


def should_use_polling_observer(use_polling: typing.Optional[bool] = None) -> bool:
    if use_polling is not None:
        return use_polling
    return os.getenv(POLLING_ENV_VAR, "").strip().lower() in TRUE_ENV_VALUES


class RepositoryEventHandler(FileSystemEventHandler):
    def __init__(
        self,
        graph_builder: "GraphBuilder",
        repo_path: Path,
        debounce_interval=2.0,
        perform_initial_scan: bool = True,
        cgcignore_path: str = None,
        ignore_spec: "PathSpec" = None,
        sync_on_start: bool = False,
        max_pending_paths: int = 1024,
        on_overflow: typing.Optional[typing.Callable[[Path], None]] = None,
        before_update: typing.Optional[typing.Callable[[], bool]] = None,
    ):
        super().__init__()
        self.graph_builder = graph_builder
        self.repo_path = repo_path.resolve()
        self.debounce_interval = debounce_interval
        if max_pending_paths < 1:
            raise ValueError("max_pending_paths must be positive")
        self.max_pending_paths = max_pending_paths
        self.on_overflow = on_overflow
        self.before_update = before_update
        self.timers = {}
        # Keep the legacy registry name, but store deadlines and callbacks,
        # not one OS thread per changed path. No append-only deadline heap:
        # repeated saves must also remain bounded while updates are paused.
        self._timers_lock = threading.Lock()
        self._pending_condition = threading.Condition(self._timers_lock)
        self._worker = None
        self._closed = False
        self._generation = 0
        self._overflow_pending = False
        self._overflow_due = 0.0
        self.overflow_count = 0
        self._update_lock = threading.RLock()

        self.ignore_root = self.repo_path
        self.ignore_spec = ignore_spec
        self.cgcignore_path = cgcignore_path
        self._load_ignore_spec(cgcignore_path)

        self.all_file_data = []
        self.imports_map = {}

        if sync_on_start:
            self.synchronize_with_disk()
        elif perform_initial_scan:
            self._initial_scan()

    def _load_ignore_spec(self, cgcignore_path: str = None) -> None:
        if self.ignore_spec is not None:
            return
        try:
            self.ignore_spec, resolved = build_ignore_spec(
                ignore_root=self.ignore_root,
                default_patterns=DEFAULT_IGNORE_PATTERNS,
                explicit_path=cgcignore_path,
            )
            if resolved:
                debug_log(f"Watcher using ignore file: {resolved}")
        except OSError as e:
            self.ignore_spec = None
            warning_logger(f"Could not load ignore rules: {e}")

    def _should_ignore(self, path: str | Path) -> bool:
        path_obj = Path(path).resolve()
        ignore_root = getattr(self, "ignore_root", self.repo_path)

        ignore_dirs_str = get_config_value("IGNORE_DIRS") or ""
        if ignore_dirs_str:
            ignore_dirs = {d.strip().lower() for d in ignore_dirs_str.split(",") if d.strip()}
            try:
                parts = {p.lower() for p in path_obj.relative_to(ignore_root).parent.parts}
                if parts.intersection(ignore_dirs):
                    return True
            except ValueError:
                pass

        ignore_spec = getattr(self, "ignore_spec", None)
        if not ignore_spec:
            return False

        try:
            rel = path_obj.relative_to(ignore_root).as_posix()
        except ValueError:
            return False

        return ignore_spec.match_file(rel)

    def _is_supported_code_path(self, path: str | Path) -> bool:
        """Apply the same filters to live files and vanished event paths."""
        path_obj = Path(path)
        if path_obj.suffix not in self.graph_builder.parsers:
            return False
        try:
            path_obj.resolve().relative_to(self.repo_path)
        except (OSError, RuntimeError, ValueError):
            return False
        return not self._should_ignore(path_obj)

    def _should_ignore_directory(self, path: str | Path) -> bool:
        path_obj = Path(path).resolve()
        if path_obj == self.repo_path:
            return False
        try:
            relative = path_obj.relative_to(self.repo_path).as_posix()
        except ValueError:
            return True
        # The dummy child puts the directory itself in IGNORE_DIRS' parent
        # segments. No extension: file-only patterns must not hide directories
        # that contain other supported source languages.
        if self._should_ignore(path_obj / "__cgc_directory_probe__"):
            return True
        return bool(self.ignore_spec and self.ignore_spec.match_file(relative + "/"))

    def _is_supported_code_file(self, path: str | Path) -> bool:
        return self._is_supported_code_path(path) and Path(path).is_file()

    def _iter_supported_files(self) -> list[Path]:
        from ..tools.indexing.discovery import discover_files_to_index

        supported = self.graph_builder.parsers.keys()
        # Forward the explicit ignore file and re-apply this handler's own spec.
        # Without them, discovery fell back to the repo-local .cgcignore, so the
        # initial scan and disk sync indexed files that later change events
        # would skip — the graph kept entries the user asked to exclude, and
        # they went stale on edit.
        files, _ = discover_files_to_index(
            self.repo_path,
            cgcignore_path=getattr(self, "cgcignore_path", None),
            supported_extensions=set(supported),
        )
        return [f for f in files if not self._should_ignore(f)]

    def _initial_scan(self):
        info_logger(f"Initial scan: {self.repo_path}")
        all_files = self._iter_supported_files()

        self.imports_map = self.graph_builder.pre_scan_imports(all_files)

        for f in all_files:
            parsed = self.graph_builder.parse_file(self.repo_path, f)
            if "error" not in parsed:
                self.all_file_data.append(parsed)

        repo_name = self.repo_path.name
        repo_path_str = self.repo_path.resolve().as_posix()

        self.graph_builder.add_repository_to_graph(self.repo_path, is_dependency=False)

        for fd in self.all_file_data:
            self.graph_builder.add_file_to_graph(
                fd, repo_name, self.imports_map, repo_path_str=repo_path_str
            )

        self.graph_builder.link_function_calls(self.all_file_data, self.imports_map)
        self.graph_builder.link_inheritance(self.all_file_data, self.imports_map)

        self.all_file_data.clear()
        info_logger("Initial scan complete")

    def synchronize_with_disk(self) -> None:
        info_logger(f"Syncing: {self.repo_path}")

        current_files = self._iter_supported_files()
        current_paths = {p.resolve().as_posix() for p in current_files}
        indexed = self.graph_builder.get_repo_file_paths(self.repo_path)

        self.imports_map = self.graph_builder.pre_scan_imports(current_files)

        for stale in indexed - current_paths:
            self.graph_builder.delete_file_from_graph(stale)

        refreshed = []
        refreshed_paths: list[str] = []
        for p in current_files:
            fd = self.graph_builder.update_file_in_graph(
                p, self.repo_path, self.imports_map
            )
            if fd and "error" not in fd:
                refreshed.append(fd)
                refreshed_paths.append(p.resolve().as_posix())

        if refreshed_paths:
            # Only clear edges originating from the files we touched — do not
            # wipe the entire repo call graph like delete_relationship_links().
            self.graph_builder.delete_outgoing_calls_from_files(refreshed_paths)
            self.graph_builder.delete_inherits_for_files(refreshed_paths)
            self.graph_builder.link_function_calls(refreshed, self.imports_map)
            self.graph_builder.link_inheritance(refreshed, self.imports_map)

        info_logger("Sync complete")

    def _debounce(self, event_path, action):
        """Coalesce by path using one lazy worker and a bounded registry.

        Overflow is represented by one reconciliation request rather than
        silently dropping changes or retaining an unbounded backlog. An
        appliance can replace the default disk sync with its own job queue.
        """
        with self._pending_condition:
            if self._closed:
                return
            if event_path not in self.timers and len(self.timers) >= self.max_pending_paths:
                self.overflow_count += 1
                self._request_reconciliation_locked()
            else:
                self.timers[event_path] = (time.monotonic() + self.debounce_interval, action)
            self._start_worker_locked()
            self._pending_condition.notify_all()

    def _start_worker_locked(self):
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(
                target=self._run_debounced_actions,
                name=f"cgc-watch:{self.repo_path.name}",
                daemon=True,
            )
            self._worker.start()

    def request_reconciliation(self):
        """Retain one recovery request after a partial graph update fails."""
        with self._pending_condition:
            if not self._closed:
                self._request_reconciliation_locked(retry_delay=1.0)
                self._start_worker_locked()
                self._pending_condition.notify_all()

    def _request_reconciliation_locked(self, retry_delay=None):
        if not self._overflow_pending:
            self._overflow_pending = True
            delay = self.debounce_interval if retry_delay is None else retry_delay
            self._overflow_due = time.monotonic() + max(0.0, delay)

    def _run_debounced_actions(self):
        while True:
            with self._pending_condition:
                if self._closed:
                    return
                if not self.timers and not self._overflow_pending:
                    self._pending_condition.wait()
                    continue
                event_path, entry = min(
                    self.timers.items(), key=lambda item: item[1][0], default=(None, None)
                )
                reconcile = self._overflow_pending and (
                    entry is None or self._overflow_due <= entry[0]
                )
                deadline = self._overflow_due if reconcile else entry[0]
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._pending_condition.wait(remaining)
                    continue
                generation = self._generation

            # The appliance may share this lock across repositories and full
            # indexes. Admission is checked before removing the pending entry,
            # so memory pressure and shutdown cannot discard valid updates.
            admitted = False
            with self._update_lock:
                try:
                    admitted = self.before_update is None or self.before_update()
                except Exception as exc:
                    error_logger(f"[WATCH] update admission failed: {exc}")
                if admitted:
                    with self._pending_condition:
                        if self._closed:
                            return
                        if generation != self._generation:
                            continue
                        if reconcile:
                            if not self._overflow_pending:
                                continue
                            self._overflow_pending = False
                            action = None
                        else:
                            if self.timers.get(event_path) is not entry:
                                continue
                            del self.timers[event_path]
                            action = entry[1]
                    try:
                        if reconcile:
                            if self.on_overflow is not None:
                                self.on_overflow(self.repo_path)
                            else:
                                self.synchronize_with_disk()
                        else:
                            action()
                    except Exception as exc:
                        error_logger(f"[WATCH] update failed; reconciliation requested: {exc}")
                        with self._pending_condition:
                            if not self._closed and generation == self._generation:
                                self._request_reconciliation_locked(retry_delay=1.0)
                                self._pending_condition.notify_all()
            if not admitted:
                with self._pending_condition:
                    if self._closed:
                        return
                    self._pending_condition.wait(0.25)

    def cancel_timers(self):
        """Cancel the current batch; later events can still be scheduled."""
        with self._timers_lock:
            self.timers.clear()
            self._overflow_pending = False
            self._generation += 1
            self._pending_condition.notify_all()

    def close(self, wait: bool = True, timeout: float = 2.0):
        """Permanently close a handler; never resurrect it on a late event.

        Joining is bounded because a running graph update may be waiting for
        the caller's shared update lock. An already-running action may finish;
        pending and newly arriving actions cannot start after closure.
        """
        with self._pending_condition:
            self._closed = True
            self.timers.clear()
            self._overflow_pending = False
            self._generation += 1
            self._pending_condition.notify_all()
            worker = self._worker
        if wait and worker is not None and worker is not threading.current_thread():
            worker.join(timeout=timeout)

    def _update_imports_map_for_file(self, changed_path: Path):
        """Re-scan a single file and merge its contributions into self.imports_map."""
        changed_str = str(changed_path.resolve())
        for symbol in list(self.imports_map.keys()):
            old_list = self.imports_map[symbol]
            if changed_str in old_list:
                new_list = [p for p in old_list if p != changed_str]
                if new_list:
                    self.imports_map[symbol] = new_list
                else:
                    del self.imports_map[symbol]
        if changed_path.exists():
            new_map = self.graph_builder.pre_scan_imports([changed_path])
            for symbol, paths in new_map.items():
                if symbol not in self.imports_map:
                    self.imports_map[symbol] = []
                self.imports_map[symbol].extend(paths)

    def _handle_modification(self, event_path_str: str):
        """Incremental update: re-parse and re-link only the changed file and its neighbours."""
        # Serialised: concurrent handlers previously did read-modify-write on
        # the shared imports_map (lost updates) and interleaved
        # delete_file_from_graph / add_file_to_graph /
        # delete_outgoing_calls_from_files for overlapping caller sets, so one
        # could delete edges another had just created.
        with self._update_lock:
            self._handle_modification_locked(event_path_str)

    def _handle_modification_locked(self, event_path_str: str):
        info_logger(f"File change detected (incremental update): {event_path_str}")
        changed_path = Path(event_path_str)
        if not self._is_supported_code_path(changed_path):
            debug_log(f"Ignored watcher update based on .cgcignore: {changed_path}")
            return

        changed_path_str = changed_path.resolve().as_posix()
        supported_extensions = self.graph_builder.parsers.keys()

        caller_paths = {
            p
            for p in self.graph_builder.get_caller_file_paths(changed_path_str)
            if p and not self._should_ignore(p)
        }
        inheritor_paths = {
            p
            for p in self.graph_builder.get_inheritance_neighbor_paths(changed_path_str)
            if p and not self._should_ignore(p)
        }
        affected_paths = {changed_path_str} | caller_paths | inheritor_paths
        info_logger(
            f"[INCREMENTAL] affected={len(affected_paths)} files "
            f"(callers={len(caller_paths)}, inheritors={len(inheritor_paths)})"
        )

        self._update_imports_map_for_file(changed_path)

        self.graph_builder.update_file_in_graph(changed_path, self.repo_path, self.imports_map)

        # Every file in affected_paths is re-parsed below and fed back into
        # link_function_calls, so every one of them needs its outgoing CALLS
        # cleared first. Clearing only caller_paths left the inheritance-only
        # neighbours to have their edges re-created on top of the existing ones
        # — and on Neo4j/Nornic the writer uses CREATE, not MERGE, so duplicate
        # CALLS multiplied on every save. (FalkorDB and Kùzu use MERGE, which is
        # why this never showed up there.) The changed file itself is excluded:
        # update_file_in_graph above already deleted and rebuilt it.
        other_callers = list(affected_paths - {changed_path_str})
        other_inheritors = list(inheritor_paths)
        if other_callers:
            self.graph_builder.delete_outgoing_calls_from_files(other_callers)
        if other_inheritors:
            self.graph_builder.delete_inherits_for_files(other_inheritors)

        subset_file_data = []
        for path_str in affected_paths:
            p = Path(path_str)
            if p.exists() and p.suffix in supported_extensions and not self._should_ignore(p):
                parsed = self.graph_builder.parse_file(self.repo_path, p)
                if "error" not in parsed:
                    subset_file_data.append(parsed)

        file_class_lookup = self.graph_builder.get_repo_class_lookup(self.repo_path)

        info_logger(f"[INCREMENTAL] Re-linking {len(subset_file_data)} files...")
        self.graph_builder.link_function_calls(
            subset_file_data, self.imports_map, file_class_lookup
        )
        self.graph_builder.link_inheritance(subset_file_data, self.imports_map)

        try:
            from codegraphcontext.cli.config_manager import get_config_value as _gcv
            _vector_enabled = (_gcv("ENABLE_VECTOR_RESOLVE") or "false").lower() == "true"
            _inherit_enabled = (_gcv("ENABLE_INHERIT_RESOLVE") or "false").lower() == "true"
        except Exception as _cfg_e:
            warning_logger(f"[PHASE4/5] Could not read config flags: {_cfg_e}")
            _vector_enabled = False
            _inherit_enabled = False

        if _vector_enabled:
            try:
                from codegraphcontext.tools.indexing.embeddings import EmbeddingPipeline
                embed_pipeline = EmbeddingPipeline(self.graph_builder.driver)
                embed_pipeline.invalidate_for_file(changed_path_str)
                embed_pipeline.run(str(self.repo_path))
                info_logger(f"[EMBED] Incremental embedding complete for {changed_path_str}")
            except Exception as _e:
                warning_logger(f"[EMBED] Incremental embedding failed: {_e}")

        if _inherit_enabled:
            try:
                from codegraphcontext.tools.indexing.resolution.post_resolution import run_inheritance_reresolve
                _vector_resolver = None
                if _vector_enabled:
                    try:
                        from codegraphcontext.tools.indexing.vector_resolver import VectorResolver
                        _vector_resolver = VectorResolver(self.graph_builder.driver)
                    except Exception as _ve:
                        warning_logger(f"[VECTOR] Resolver unavailable for watcher: {_ve}")
                n_improved = run_inheritance_reresolve(
                    self.graph_builder.driver, str(self.repo_path), _vector_resolver
                )
                info_logger(f"[INHERIT-RESOLVE] Incremental: {n_improved} edges improved")
            except Exception as _e:
                warning_logger(f"[INHERIT-RESOLVE] Incremental failed: {_e}")

        info_logger(f"[INCREMENTAL] Done. Graph refresh for {event_path_str} complete! ✅")

    def on_created(self, event):
        if not event.is_directory and self._is_supported_code_path(event.src_path):
            self._debounce(event.src_path, lambda: self._handle_modification(event.src_path))

    def on_modified(self, event):
        if not event.is_directory and self._is_supported_code_path(event.src_path):
            self._debounce(event.src_path, lambda: self._handle_modification(event.src_path))

    def on_deleted(self, event):
        if event.is_directory:
            if not self._should_ignore_directory(event.src_path):
                self.request_reconciliation()
            return
        if not event.is_directory and self._is_supported_code_path(event.src_path):
            self._debounce(event.src_path, lambda: self._handle_modification(event.src_path))

    def on_moved(self, event):
        if event.is_directory:
            if (not self._should_ignore_directory(event.src_path)
                or not self._should_ignore_directory(event.dest_path)):
                self.request_reconciliation()
            return
        # Both endpoints matter. Only dest_path was handled, so the node for
        # the *old* path and all of its symbols stayed in the graph forever:
        # every rename duplicated every symbol in the file, and a normal
        # refactoring session or a `git checkout` between branches accumulated
        # them indefinitely until find_callers started returning dead paths.
        src_path = getattr(event, "src_path", None)
        if src_path and self._is_supported_code_path(src_path):
            self._debounce(src_path, lambda: self._handle_removal(src_path))
        dest_path = getattr(event, "dest_path", None)
        if dest_path and self._is_supported_code_path(dest_path):
            self._debounce(dest_path, lambda: self._handle_modification(dest_path))

    def _handle_removal(self, path_str):
        """Drop a path that no longer exists (the source side of a rename)."""
        with self._update_lock:
            try:
                # An editor can move a file away and replace it at the same
                # path during the debounce window. Re-index the replacement
                # rather than deleting its newly created graph node.
                if Path(path_str).exists():
                    self._handle_modification(path_str)
                    return
                if not self._is_supported_code_path(path_str):
                    return
                self._update_imports_map_for_file(Path(path_str))
                self.graph_builder.delete_file_from_graph(str(Path(path_str).resolve()))
                info_logger(f"[WATCH] removed stale node for moved file: {path_str}")
            except Exception as exc:  # noqa: BLE001 - a watcher must not die on one file
                error_logger(f"[WATCH] failed to remove {path_str}: {exc}")
                self.request_reconciliation()


class CodeWatcher:
    def __init__(
        self,
        graph_builder: "GraphBuilder",
        job_manager="JobManager",
        use_polling: typing.Optional[bool] = None,
    ):
        self.graph_builder = graph_builder
        observer_cls = PollingObserver if should_use_polling_observer(use_polling) else Observer
        if observer_cls is Observer and sys.platform == "linux":
            from .filtered_observer import PrunedInotifyObserver
            observer_cls = PrunedInotifyObserver
        self.observer = observer_cls()

        self.watched_paths = set()
        self.watches = {}
        self.handlers = {}

    def watch_directory(
        self,
        path: str,
        perform_initial_scan: bool = True,
        cgcignore_path: str = None,
        sync_on_start: bool = False,
    ):
        path_obj = Path(path).resolve()
        path_str = str(path_obj)

        if path_str in self.watched_paths:
            return {"message": "Already watching"}

        handler = RepositoryEventHandler(
            self.graph_builder,
            path_obj,
            perform_initial_scan=perform_initial_scan,
            sync_on_start=sync_on_start,
            cgcignore_path=cgcignore_path,
        )

        watch = None
        try:
            watch = self.observer.schedule(handler, path_str, recursive=True)
            # cgci appliance patch (0003): start on first watch.
            if not self.observer.is_alive():
                self.observer.start()
        except BaseException:
            handler.close(wait=False)
            if watch is not None:
                try:
                    self.observer.unschedule(watch)
                except KeyError:
                    pass
            raise

        self.watches[path_str] = watch
        self.handlers[path_str] = handler
        self.watched_paths.add(path_str)

        return {"message": f"Watching {path_str}"}

    def unwatch_directory(self, path: str):
        path_str = str(Path(path).resolve())

        handler = self.handlers.pop(path_str, None)
        if handler:
            handler.close()

        watch = self.watches.pop(path_str, None)
        if watch:
            self.observer.unschedule(watch)

        self.watched_paths.discard(path_str)

        return {"message": f"Stopped watching {path_str}"}

    def list_watched_paths(self):
        return list(self.watched_paths)

    def start(self):
        if not self.observer.is_alive():
            self.observer.start()

    def stop(self):
        for h in self.handlers.values():
            h.close()
        self.handlers.clear()

        if self.observer.is_alive():
            self.observer.stop()
            self.observer.join()
