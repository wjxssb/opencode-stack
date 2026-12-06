"""L1's vector lane and the reranker, as a service of their own, reached by a unix socket: a separate CPU-only process and memory limit.

  python -m engmem.l1_vectors --state <bank state dir> --socket <path> --embedder <onnx> --tokenizer <json> --profile <name>
                              [--reranker <onnx> --reranker-tokenizer <json>] [--threads 4] [--idle-unload 900]
  python -m engmem.l1_vectors --state <bank state dir> --socket <path> --directory <state>/l1-vectors-<model>
                              --remote-socket <rag.sock> --remote-token-file <token> --remote-embedder <id> [--remote-reranker <id>]

The second form embeds and reranks on Debian's V100 (engmem.remote_models). Its index is a directory of its own, stamped with the
model it was built with: an index is never read with another model's vectors, and the CPU index stays as it was for the way back.

Vectors live here, not in the engine's pgvector: the engine keeps its own, and turning this off is the way back. Each line of each
current episode's digest is embedded when its episode changes, and a withdrawn or changed episode leaves at once. Only candidates come
from here: the frame renders from the canonical record behind every fence. On disk: this directory, private, derived, rebuildable.

New lines go first and a build behind them fills in after: a line without a vector yet is found by exact and word search, and the frame
says when the lane is still building. A model not used for a while leaves memory and comes back on the next call. Recalls wait for no
index work beyond one small batch.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import socketserver
import sqlite3
import threading
import time

_LINE = re.compile(r"^\[([a-f0-9]{12}) (USER_DECLARED|TOOL_REPORTED|OWNER_REPORTED|SESSION_PROJECTED)[^\]]*\] ?(.*)$", re.M)
MIN_LINE = 12
MAX_LINE_CHARS = 1600
POLL_SECONDS = 2.0
SAVE_SECONDS = 60.0
BATCH_EPISODES = 8
# What the embedders were measured at. A digest line's start says what it is about, and cost rises with length.
EMBED_TOKENS = 256
TITLE_CHARS = 80
EMBED_CHUNK = 16
RECONCILE_SECONDS = 30.0
IDLE_UNLOAD_SECONDS = 900.0


def digest_lines(doc):
    """(short id, text to embed) of a digest's lines: what was said and done, under the session's title."""
    text, title = str(doc.get("text") or ""), str(doc.get("title") or "")
    lead = title[:TITLE_CHARS] + " — " if title else ""
    return [(m[1], lead + m[3][:MAX_LINE_CHARS]) for m in _LINE.finditer(text) if len(m[3]) >= MIN_LINE]


class Held:
    """A model that is in memory only while it is used. ``load`` builds it; ``get`` returns it, loading if it left; ``sweep`` lets it go once
    idle. Callers hold the service's one model lock around get and the use of what it returned."""

    def __init__(self, load, idle=IDLE_UNLOAD_SECONDS, clock=time.monotonic):
        self.load, self.idle, self.clock = load, idle, clock
        self.value, self.used, self.loads, self.load_ms = None, 0.0, 0, None

    def get(self):
        if self.value is None:
            began = self.clock()
            self.value = self.load()
            self.loads, self.load_ms = self.loads + 1, round((self.clock() - began) * 1000, 1)
        self.used = self.clock()
        return self.value

    def sweep(self):
        if self.value is None or self.clock() - self.used < self.idle:
            return False
        self.value = None
        _give_back()
        return True


def _give_back():
    import ctypes, gc
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


class VectorIndex:
    def __init__(self, store_path, directory, embedder, gate=None, model=None, remote_dense=None):
        """``embedder``: an object with passages() and queries(), or a Held of one. ``model``: the embedder's identity, written into
        the index; an index stamped with another model is refused, not mixed."""
        import numpy
        self.np = numpy
        self.store_path, self.dir, self.embedder = str(store_path), Path(directory), embedder
        # The one lock every model call takes. Index work takes it a small batch at a time and steps aside for a recall that is waiting.
        self.gate, self.asking, self._counting = gate or threading.Lock(), 0, threading.Lock()
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.matrix, self.rows, self.alive = None, [], None
        self.by_episode, self.revisions = {}, {}
        self.stamp, self.head, self.saved_at, self.dirty = 0.0, 0.0, 0.0, False
        self.reconciled_at = 0.0
        self.ready = False
        self.model = model
        self.remote_dense, self.generation, self.remote_generation, self.remote_revision = remote_dense, 0, None, None
        self.dense_served, self.dense_error, self.dense_retry = {'v100_node': 0, 'cpu': 0}, None, 0.
        self.remote_state, self.remote_until = None, 0.0
        self._load()
        # Before anything is served: what was withdrawn while this was not running stays out of every answer.
        self.reconcile()
        self.save()

    def _store(self):
        return sqlite3.connect(f"file:{self.store_path}?mode=ro", uri=True, timeout=5)

    def _load(self):
        np = self.np
        try:
            meta = json.loads((self.dir / "index.json").read_text())
            matrix = np.load(self.dir / "vectors.npy")
        except FileNotFoundError:
            return
        except (OSError, ValueError, EOFError) as error:
            # A file a crash left empty or cut short (numpy says EOFError for 0 bytes) is no index: the lines are embedded again
            # from the store. Before 2026-11-19 EOFError was not expected here and the lane crashed on every start.
            print(json.dumps({"event": "l1_index_unreadable", "error": type(error).__name__, "directory": self.dir.name}), flush=True)
            return
        if not isinstance(meta, dict) or not isinstance(meta.get("rows"), list) or getattr(matrix, "ndim", 0) != 2 or len(meta["rows"]) != len(matrix):
            print(json.dumps({"event": "l1_index_unreadable", "error": "shape", "directory": self.dir.name}), flush=True)
            return
        if meta.get("model") != self.model:
            raise SystemExit(f"l1_index_model_mismatch: {self.dir} holds vectors of {meta.get('model')!r}, this service embeds with {self.model!r}")
        self.matrix, self.rows = matrix, [tuple(row) for row in meta["rows"]]
        self.alive = np.ones(len(self.rows), dtype=bool)
        self.revisions, self.stamp = meta["revisions"], meta["stamp"]
        self.head = meta.get("head", self.stamp)
        for at, row in enumerate(self.rows):
            self.by_episode.setdefault(row[0], []).append(at)

    def save(self):
        np = self.np
        with self.lock:
            if not self.dirty or self.matrix is None:
                return
            keep = np.flatnonzero(self.alive)
            matrix, rows = self.matrix[keep], [self.rows[i] for i in keep]
            self.matrix, self.rows, self.alive = matrix, rows, np.ones(len(rows), dtype=bool)
            self.by_episode = {}
            for at, row in enumerate(rows):
                self.by_episode.setdefault(row[0], []).append(at)
            meta = {"rows": rows, "revisions": self.revisions, "stamp": self.stamp, "head": self.head, **({"model": self.model} if self.model else {})}
            self.dirty = False
        # Each file reaches the disk before it takes the old one's name, and the directory after both: a rename of bytes still in
        # the page cache left vectors.npy at 0 bytes when the machine went down a second later (2026-11-19).
        for name, write in (("vectors.npy", lambda stream: np.save(stream, matrix)), ("index.json", lambda stream: stream.write(json.dumps(meta).encode()))):
            temporary = self.dir / (name + ".tmp")
            with open(temporary, "wb") as stream:
                write(stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.dir / name)
        folder = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
        self.saved_at = time.monotonic()

    def _drop(self, episode):
        if episode in self.by_episode or episode in self.revisions:
            self.generation += 1
        for at in self.by_episode.pop(episode, ()):
            self.alive[at] = False
        self.revisions.pop(episode, None)
        self.dirty = True

    def reconcile(self):
        """Whatever the store no longer holds as current goes, however it left: a row removed outright never comes round in a scan by time.
        Written straight away, so a deleted line's vector does not outlive the next save on disk."""
        db = self._store()
        try:
            current = {row[0]: row[1] for row in db.execute("SELECT episode_id,revision FROM episodes WHERE status='current'")}
        finally:
            db.close()
        with self.lock:
            gone = [episode for episode in {*self.by_episode, *self.revisions} if episode not in current]
            for episode in gone:
                self._drop(episode)
        self.reconciled_at = time.monotonic()
        if gone:
            self.saved_at = 0.0
        return len(gone)

    def ask(self):
        """The model lock for a recall: index work sees someone waiting and steps aside before its next batch."""
        with self._counting:
            self.asking += 1
        try:
            self.gate.acquire()
        finally:
            with self._counting:
                self.asking -= 1

    def _embed(self, texts):
        """Passages a small batch at a time under the model lock, so a recall waits for one batch at most."""
        out = []
        for start in range(0, len(texts), EMBED_CHUNK):
            while self.asking:
                time.sleep(.01)
            with self.gate:
                embedder = self.embedder.get() if isinstance(self.embedder, Held) else self.embedder
                out.append(embedder.passages(texts[start:start + EMBED_CHUNK]))
        return self.np.concatenate(out)

    def _take(self, row):
        """One episode as it now is. True if a model was used."""
        episode, revision, status, scope, raw, _ = row
        if status != "current":
            with self.lock:
                self._drop(episode)
            self.saved_at = 0.0
            return False
        if self.revisions.get(episode) == revision:
            return False
        lines = digest_lines(json.loads(raw))
        vectors = self._embed([text for _, text in lines]) if lines else None
        with self.lock:
            self._drop(episode)
            self.revisions[episode] = revision
            if lines:
                self._append([(episode, line, scope) for line, _ in lines], vectors)
        return True

    def step(self, limit=BATCH_EPISODES):
        """The next changed episodes: newest first, so what was just said never waits behind a build; then the build, oldest first."""
        db = self._store()
        try:
            newest = db.execute("SELECT episode_id,revision,status,scope_key,doc_json,updated_at FROM episodes WHERE updated_at>? ORDER BY updated_at DESC LIMIT ?",
                                (self.head, limit * 8)).fetchall()
            rows = db.execute("SELECT episode_id,revision,status,scope_key,doc_json,updated_at FROM episodes WHERE updated_at>=? ORDER BY updated_at LIMIT ?",
                              (self.stamp, limit * 8)).fetchall()
        finally:
            db.close()
        embedded = 0
        for row in newest:
            if embedded >= limit:
                break
            embedded += self._take(row)
        if newest and embedded < limit:
            with self.lock:
                self.head, self.dirty = max(self.head, newest[0][5]), True
        if embedded:
            # More than one pass can take is a backlog, whenever it arrived, and the frame should say so.
            self.ready = self.ready and embedded < limit
            return embedded
        if not rows or (rows[-1][5] <= self.stamp and all(status != "current" and episode not in self.by_episode or self.revisions.get(episode) == revision
                                                           for episode, revision, status, _, _, _ in rows)):
            self.ready = True
            return 0
        last = self.stamp
        for row in rows:
            if embedded >= limit:
                break
            last = row[5]
            embedded += self._take(row)
        with self.lock:
            self.stamp, self.dirty = last, True
            self.ready = self.ready and not embedded
        return len(rows)

    def _append(self, rows, vectors):
        np = self.np
        at = len(self.rows)
        self.matrix = vectors if self.matrix is None or not len(self.rows) else np.concatenate([self.matrix, vectors])
        self.rows = [*self.rows, *rows]
        self.alive = np.concatenate([self.alive[:at] if self.alive is not None else np.zeros(0, dtype=bool), np.ones(len(rows), dtype=bool)])
        self.by_episode.setdefault(rows[0][0], []).extend(range(at, at + len(rows)))
        self.generation += 1

    def sync_remote(self):
        if not self.remote_dense or time.monotonic() < self.dense_retry or not self.remote_dense.available():
            return
        with self.lock:
            if self.matrix is None or not len(self.rows) or self.remote_generation == self.generation:
                return
            generation = self.generation
            keep = self.np.flatnonzero(self.alive)
            matrix, rows = self.matrix[keep].copy(), [self.rows[i] for i in keep]
        if not len(rows):
            return
        try:
            revision = self.remote_dense.sync(matrix, rows)
            with self.lock:
                if self.generation == generation:
                    self.remote_revision, self.remote_generation, self.dense_error = revision, generation, None
        except Exception as exc:
            self.dense_error = getattr(exc, 'code', type(exc).__name__)
            self.dense_retry = time.monotonic() + 10

    def search(self, query, scope, limit):
        """[(episode, line short id, cosine)] best first."""
        np = self.np
        vector = (self.embedder.get() if isinstance(self.embedder, Held) else self.embedder).queries([query])[0]
        with self.lock:
            generation, revision = self.generation, self.remote_revision
            can_remote = self.remote_dense and self.remote_generation == generation and self.remote_dense.available()
        if can_remote:
            try:
                hits = self.remote_dense.search(vector, scope, limit, revision)
                with self.lock:
                    # A withdrawal/update that raced the remote call cannot
                    # return an old line. Source/time checks remain canonical.
                    if self.generation == generation:
                        for episode, line, _ in hits:
                            if not any(self.alive[i] and self.rows[i][1] == line and self.rows[i][2] == scope for i in self.by_episode.get(episode, [])):
                                raise ValueError('remote_candidate_not_in_current_scope')
                        self.dense_served['v100_node'] += 1
                        return hits
            except Exception as exc:
                self.dense_error = getattr(exc, 'code', type(exc).__name__)
                if self.dense_error != 'DENSE_TIE_GUARD':
                    self.remote_generation = None
        with self.lock:
            if self.matrix is None or not len(self.rows):
                return []
            scores = self.matrix @ vector
            self.dense_served['cpu'] += 1
            allowed = self.alive & np.fromiter((row[2] == scope for row in self.rows), dtype=bool, count=len(self.rows))
            scores = np.where(allowed, scores, -2.0)
            top = np.argsort(-scores)[:limit]
            return [(self.rows[i][0], self.rows[i][1], float(scores[i])) for i in top if scores[i] > -2.0]

    def behind(self):
        db = self._store()
        try:
            return db.execute("SELECT count(*) FROM episodes WHERE updated_at>?", (self.stamp,)).fetchone()[0]
        finally:
            db.close()

    def run(self, stop, sweep=lambda: None):
        while not stop.is_set():
            sweep()
            if self.remote_until and time.monotonic() < self.remote_until:
                # The V100 service is down or busy: lines wait (exact and word search still find them); one line per change of state.
                stop.wait(min(POLL_SECONDS * 5, self.remote_until - time.monotonic()))
                continue
            if time.monotonic() - self.reconciled_at >= RECONCILE_SECONDS:
                try:
                    self.reconcile()
                except Exception as exc:
                    print(json.dumps({"event": "l1_vector_reconcile_failed", "error": type(exc).__name__}), flush=True)
            try:
                busy = self.step()
                if self.remote_state is not None:
                    print(json.dumps({"event": "l1_remote_back", "was": self.remote_state}), flush=True)
                    self.remote_state, self.remote_until = None, 0.0
            except Exception as exc:
                code = getattr(exc, "code", None)
                if code is not None:  # engmem.remote_models.RemoteUnavailable: typed, retried with a growing wait
                    if code != self.remote_state:
                        print(json.dumps({"event": "l1_remote_unavailable", "code": code}), flush=True)
                    self.remote_state = code
                    wait = max(5.0, (getattr(exc, "retry_after_ms", None) or 0) / 1000)
                    self.remote_until = time.monotonic() + min(60.0, wait)
                else:
                    print(json.dumps({"event": "l1_vector_step_failed", "error": type(exc).__name__, "detail": str(exc)[:200]}), flush=True)
                busy = 0
            if time.monotonic() - self.saved_at >= SAVE_SECONDS:
                self.save()
            self.sync_remote()
            if not busy:
                stop.wait(POLL_SECONDS)


def serve(args):
    remote = None
    lane = None
    if args.remote_socket:
        from .remote_models import Lane, LaneReranker, LocalQwenEmbedder, Remote, RemoteEmbedder, RemoteReranker
        remote = Remote(args.remote_socket, args.remote_token_file, timeout=10.0)
        embedder = RemoteEmbedder(remote, args.remote_embedder)
        reranker = RemoteReranker(remote, args.remote_reranker) if args.remote_reranker else None
        model = args.remote_embedder
        if args.local_embedder:
            # The same embedder on this CPU behind one switch: recalls and new lines never wait for, or fail on, the V100.
            local = LocalQwenEmbedder(args.local_embedder, args.local_tokenizer, threads=args.threads)
            lane = embedder = Lane(remote, embedder, local)
            reranker = LaneReranker(lane, reranker) if reranker is not None else None
    else:
        from .retrieval_models import Embedder, Reranker
        embedder = Held(lambda: Embedder(args.embedder, args.tokenizer, args.profile, threads=args.threads, maximum=EMBED_TOKENS), args.idle_unload)
        reranker = Held(lambda: Reranker(args.reranker, args.reranker_tokenizer, threads=args.threads), args.idle_unload) if args.reranker else None
        # The CPU index was written before indexes were stamped: it stays unstamped, so the way back reads it as it is.
        model = None
    # One model call at a time: threads are bounded, and queries come first in a recall's own order.
    calls = threading.Lock()
    if remote is not None and not args.directory:
        raise SystemExit("a remote embedder needs --directory: its own index, never the CPU one")
    dense = None
    if remote is not None and getattr(args, 'remote_dense_index', None):
        from .remote_models import RemoteDenseIndex
        dense = RemoteDenseIndex(remote, model, args.remote_dense_index, available=lambda: lane is None or lane.side == 'v100')
    index = VectorIndex(Path(args.state) / "store.db", args.directory or Path(args.state) / "l1-vectors", embedder, gate=calls, model=model, remote_dense=dense)
    stop = threading.Event()

    def sweep():
        with calls:
            for held in (embedder, reranker):
                if isinstance(held, Held) and held.sweep():
                    print(json.dumps({"event": "l1_model_unloaded"}), flush=True)
    threading.Thread(target=index.run, args=(stop, sweep), name="memory-l1-vectors", daemon=True).start()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            for raw in self.rfile:
                try:
                    request = json.loads(raw)
                    began = time.monotonic()
                    if request["op"] == "status":
                        # Asked of a service that may be busy: no model, no lock.
                        if remote is not None:
                            value = {"ready": index.ready, "behind": index.behind(), "rows": len(index.rows), "reranker": reranker is not None,
                                     "remote": {"embedder": args.remote_embedder, "reranker": args.remote_reranker, "state": index.remote_state or "OK",
                                                **({"side": lane.side, "served": dict(lane.served)} if lane is not None else {})}}
                            if dense is not None:
                                value['remote']['dense'] = {'served': dict(index.dense_served), 'ready': index.remote_generation == index.generation,
                                                            'error': index.dense_error, 'revision': index.remote_revision}
                        else:
                            value = {"ready": index.ready, "behind": index.behind(), "rows": len(index.rows), "reranker": reranker is not None,
                                     "loaded": {"embedder": embedder.value is not None, "reranker": bool(reranker and reranker.value is not None)},
                                     "load_ms": {"embedder": embedder.load_ms, "reranker": reranker.load_ms if reranker else None}}
                    else:
                        until = began + float(request["within"]) if request.get("within") else None
                        index.ask()
                        try:
                            if until is not None and time.monotonic() >= until:
                                raise TimeoutError("waited past its deadline")
                            if request["op"] == "search":
                                value = {"hits": index.search(request["query"], request["scope"], int(request.get("limit", 50))), "ready": index.ready}
                            elif request["op"] == "rerank" and reranker is not None:
                                model = reranker.get() if isinstance(reranker, Held) else reranker
                                value = {"scores": [float(score) for score in model.scores(request["query"], request["texts"], until=until)]}
                            else:
                                value = {"error": "unknown_op"}
                        finally:
                            calls.release()
                    value["ms"] = round((time.monotonic() - began) * 1000, 1)
                except Exception as exc:
                    # A remote model's typed code (GPU_LOST, UNREACHABLE, ...) reaches the frame as rerank_unavailable:<code>.
                    value = {"error": getattr(exc, "code", None) or type(exc).__name__}
                try:
                    self.wfile.write(json.dumps(value).encode() + b"\n")
                    self.wfile.flush()
                except OSError:
                    return  # The caller stopped waiting, and has its answer another way.

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    Path(args.socket).unlink(missing_ok=True)
    os.umask(0o077)
    with Server(args.socket, Handler) as server:
        print(json.dumps({"event": "l1_vectors_listening", "rows": len(index.rows)}), flush=True)
        server.serve_forever()


def main():
    from .memtrim import one_arena, start_periodic
    one_arena()
    start_periodic()
    parser = argparse.ArgumentParser()
    for name in ("--state", "--socket"):
        parser.add_argument(name, required=True)
    for name in ("--embedder", "--tokenizer", "--profile"):
        parser.add_argument(name)
    parser.add_argument("--remote-socket")
    parser.add_argument("--remote-token-file")
    parser.add_argument("--remote-embedder")
    parser.add_argument("--remote-reranker")
    parser.add_argument('--remote-dense-index', help='derived vector cache id on the V100 node; original index stays local')
    parser.add_argument("--local-embedder", help="ONNX of the same embedder for this CPU, behind the switch")
    parser.add_argument("--local-tokenizer")
    parser.add_argument("--directory")
    parser.add_argument("--reranker")
    parser.add_argument("--reranker-tokenizer")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--idle-unload", type=float, default=IDLE_UNLOAD_SECONDS)
    args = parser.parse_args()
    if args.remote_socket:
        if not (args.remote_token_file and args.remote_embedder):
            parser.error("--remote-socket needs --remote-token-file and --remote-embedder")
    elif not (args.embedder and args.tokenizer and args.profile):
        parser.error("--embedder, --tokenizer and --profile are required without --remote-socket")
    serve(args)


if __name__ == "__main__":
    main()
