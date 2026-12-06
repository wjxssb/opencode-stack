"""The V100 model lane (engmem.remote_models) against a scripted opencode-rag server: vectors and scores come back, every
failure is typed, an index is stamped with its model and never read with another, a down service holds lines back without
losing them.

Needs numpy, which only the engine image's venv has (same command as test_l1_vectors, module engmem.tests.test_remote_models).
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import unittest

try:
    import numpy
except ImportError:
    numpy = None

HEADER = struct.Struct(">BI")
TOKEN = "k" * 43


def vec(text, dim=64):
    v = numpy.zeros(dim, dtype=numpy.float32)
    for word in text.lower().split():
        v[int(hashlib.sha256(word.encode()).hexdigest()[:6], 16) % dim] = 1.0
    return v / max(numpy.linalg.norm(v), 1e-9)


class FakeRag:
    """Speaks the framing; ``mode`` scripts the answer: ok, GPU_LOST, mismatch, close."""

    def __init__(self, path, model="m-1"):
        self.path, self.model, self.mode, self.calls = path, model, "ok", []
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(8)
        threading.Thread(target=self.loop, daemon=True).start()

    def read(self, c):
        head = b""
        while len(head) < HEADER.size:
            b = c.recv(HEADER.size - len(head))
            if not b:
                return None
            head += b
        _, n = HEADER.unpack(head)
        body = b""
        while len(body) < n:
            body += c.recv(n - len(body))
        return json.loads(body)

    def send(self, c, obj):
        body = json.dumps(obj).encode()
        c.sendall(HEADER.pack(0x4A, len(body)) + body)

    def loop(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with c:
                hello = self.read(c)
                if hello is None or hello.get("token") != TOKEN:
                    self.send(c, {"type": "error", "code": "UNAUTHORIZED", "retryable": False})
                    continue
                self.send(c, {"type": "welcome"})
                req = self.read(c)
                self.calls.append(req)
                if self.mode == "close":
                    continue
                if self.mode == "hang":
                    time.sleep(3)
                    continue
                if req["type"] == "status" and self.mode == "ok":
                    self.send(c, {"type": "status", "tiers": [{"tier": "retrieval", "state": "READY", "embedder": self.model}]})
                    continue
                if self.mode != "ok":
                    self.send(c, {"type": "error", "code": self.mode, "retryable": True, "retry_after_ms": 7000})
                    continue
                if req.get("expect") not in (None, self.model):
                    self.send(c, {"type": "error", "code": "MODEL_MISMATCH", "retryable": False})
                elif req["type"] == "embed":
                    m = numpy.stack([vec(t) for t in req["texts"]]).astype("<f2")
                    self.send(c, {"type": "vectors", "model": self.model,
                                  "vectors": {"n": m.shape[0], "dim": m.shape[1], "f16": base64.b64encode(m.tobytes()).decode()}})
                elif req["type"] == "rerank":
                    q = set(req["query"].split())
                    self.send(c, {"type": "scores", "model": self.model, "scores": [len(q & set(t.split())) for t in req["texts"]]})

    def close(self):
        self.srv.close()


@unittest.skipUnless(numpy is not None, "numpy is only in the engine image")
class Remote(unittest.TestCase):
    def setUp(self):
        from engmem.remote_models import Remote as R
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tok = self.root / "token"
        self.tok.write_text(TOKEN + "\n")
        os.chmod(self.tok, 0o600)
        self.fake = FakeRag(str(self.root / "rag.sock"))
        self.remote = R(self.root / "rag.sock", self.tok, timeout=5)

    def tearDown(self):
        self.fake.close()
        self.tmp.cleanup()

    def test_dense_cutoff_near_tie_uses_original_scorer(self):
        from engmem.remote_models import RemoteDenseIndex, RemoteUnavailable
        class Script:
            hits = [['a', 'x', .8], ['b', 'y', .7], ['c', 'z', .6999999]]
            def call(inner, request, **kwargs):
                self.assertEqual(request['limit'], 3)
                return dict(type='search_result', revision='r', model='m', scope='s', hits=inner.hits)
        script = Script()
        cache = RemoteDenseIndex(script, 'm', 'i')
        with self.assertRaises(RemoteUnavailable) as cm:
            cache.search(numpy.array([1., 0.]), 's', 2, 'r')
        self.assertEqual(cm.exception.code, 'DENSE_TIE_GUARD')
        script.hits[-1][-1] = .6
        self.assertEqual(len(cache.search(numpy.array([1., 0.]), 's', 2, 'r')), 2)

    def test_vectors_and_scores(self):
        from engmem.remote_models import RemoteEmbedder, RemoteReranker
        e = RemoteEmbedder(self.remote, "m-1")
        v = e.passages([f"text {i} words" for i in range(300)])
        self.assertEqual(v.shape, (300, 64))
        self.assertEqual(len([c for c in self.fake.calls if c["type"] == "embed"]), 3, "passages go 128 a call")
        q = e.queries(["text 5"])
        self.assertEqual(q.shape, (1, 64))
        self.assertEqual(self.fake.calls[-1]["kind"], "query")
        s = RemoteReranker(self.remote, "m-1").scores("a b", ["a b c", "z"])
        self.assertGreater(s[0], s[1])

    def test_failures_are_typed(self):
        from engmem.remote_models import RemoteEmbedder, RemoteUnavailable
        e = RemoteEmbedder(self.remote, "m-1")
        self.fake.mode = "GPU_LOST"
        with self.assertRaises(RemoteUnavailable) as cm:
            e.queries(["x"])
        self.assertEqual((cm.exception.code, cm.exception.retry_after_ms), ("GPU_LOST", 7000))
        self.fake.mode = "ok"
        with self.assertRaises(RemoteUnavailable) as cm:
            RemoteEmbedder(self.remote, "other-model").queries(["x"])
        self.assertEqual(cm.exception.code, "MODEL_MISMATCH")
        self.fake.close()
        os.unlink(self.root / "rag.sock")  # the link is down: its forwarded socket is gone
        with self.assertRaises(RemoteUnavailable) as cm:
            e.queries(["x"])
        self.assertEqual(cm.exception.code, "UNREACHABLE")

    def test_token_must_be_private(self):
        from engmem.remote_models import RemoteEmbedder, RemoteUnavailable
        os.chmod(self.tok, 0o644)
        with self.assertRaises(RemoteUnavailable) as cm:
            RemoteEmbedder(self.remote, "m-1").queries(["x"])
        self.assertEqual(cm.exception.code, "TOKEN_NOT_PRIVATE")
        self.assertEqual(self.fake.calls, [], "nothing was sent")


@unittest.skipUnless(numpy is not None, "numpy is only in the engine image")
class StampedIndex(unittest.TestCase):
    def setUp(self):
        from engmem.remote_models import Remote as R, RemoteEmbedder
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        tok = self.root / "token"
        tok.write_text(TOKEN + "\n")
        os.chmod(tok, 0o600)
        self.fake = FakeRag(str(self.root / "rag.sock"))
        self.embedder = RemoteEmbedder(R(self.root / "rag.sock", tok, timeout=5), "m-1")
        self.store = self.root / "store.db"
        db = sqlite3.connect(self.store)
        db.execute("CREATE TABLE episodes (episode_id TEXT PRIMARY KEY, revision TEXT, status TEXT, scope_key TEXT, doc_json TEXT, updated_at REAL)")
        for n in range(5):
            text = f"[{hashlib.sha256(str(n).encode()).hexdigest()[:12]} USER_DECLARED] User: this line is about topic{n} today"
            db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?)", (f"e{n}", "r1", "current", "s", json.dumps({"text": text}), 100.0 + n))
        db.commit()
        db.close()

    def tearDown(self):
        self.fake.close()
        self.tmp.cleanup()

    def test_stamp_written_and_other_model_refused(self):
        from engmem.l1_vectors import VectorIndex
        index = VectorIndex(self.store, self.root / "v", self.embedder, model="m-1")
        while index.step():
            pass
        index.save()
        self.assertEqual(json.loads((self.root / "v" / "index.json").read_text())["model"], "m-1")
        self.assertEqual(len(VectorIndex(self.store, self.root / "v", self.embedder, model="m-1").rows), 5)
        with self.assertRaises(SystemExit):
            VectorIndex(self.store, self.root / "v", self.embedder, model="m-2")
        with self.assertRaises(SystemExit):
            VectorIndex(self.store, self.root / "v", self.embedder, model=None)

    def test_down_service_holds_lines_then_catches_up(self):
        from engmem.l1_vectors import VectorIndex
        self.fake.mode = "GPU_HOT"
        index = VectorIndex(self.store, self.root / "v", self.embedder, model="m-1")
        stop = threading.Event()
        t = threading.Thread(target=index.run, args=(stop,), daemon=True)
        t.start()
        for _ in range(50):
            if index.remote_state:
                break
            threading.Event().wait(0.05)
        self.assertEqual(index.remote_state, "GPU_HOT")
        self.assertEqual(len(index.rows), 0)
        self.fake.mode = "ok"
        index.remote_until = 0.0  # as if the wait had run out
        for _ in range(100):
            if len(index.by_episode) == 5:
                break
            threading.Event().wait(0.05)
        stop.set()
        t.join(5)
        self.assertEqual(len(index.by_episode), 5)
        self.assertIsNone(index.remote_state)


@unittest.skipUnless(numpy is not None, "numpy is only in the engine image")
class Service(unittest.TestCase):
    """The l1_vectors service in its remote form, as the bridge reaches it: search and rerank over its own socket."""

    def test_search_and_rerank_through_the_service(self):
        import subprocess
        import sys
        import time
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok = root / "token"
            tok.write_text(TOKEN + "\n")
            os.chmod(tok, 0o600)
            fake = FakeRag(str(root / "rag.sock"))
            db = sqlite3.connect(root / "store.db")
            db.execute("CREATE TABLE episodes (episode_id TEXT PRIMARY KEY, revision TEXT, status TEXT, scope_key TEXT, doc_json TEXT, updated_at REAL)")
            text = "[" + "a" * 12 + " USER_DECLARED] User: the pump seal must be replaced today"
            db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?)", ("e1", "r1", "current", "s", json.dumps({"text": text}), 100.0))
            db.commit()
            db.close()
            sock = root / "l1.sock"
            proc = subprocess.Popen([sys.executable, "-B", "-m", "engmem.l1_vectors", "--state", str(root), "--socket", str(sock),
                                     "--directory", str(root / "v"), "--remote-socket", str(root / "rag.sock"), "--remote-token-file", str(tok),
                                     "--remote-embedder", "m-1", "--remote-reranker", "m-1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                from engmem.l1_client import ModelClient
                for _ in range(100):
                    if sock.exists():
                        break
                    time.sleep(0.1)
                c = ModelClient(sock)
                for _ in range(100):
                    if c.status()["rows"]:
                        break
                    time.sleep(0.1)
                self.assertEqual(c.status()["remote"]["state"], "OK")
                hits = c.search("pump seal", "s")["hits"]
                self.assertEqual(hits[0][0], "e1")
                scores = c.rerank("pump seal", ["pump seal replaced", "nothing"])
                self.assertGreater(scores[0], scores[1])
                fake.mode = "GPU_LOST"
                from engmem.l1_client import ModelsUnavailable
                with self.assertRaises(ModelsUnavailable) as cm:
                    c.rerank("pump seal", ["x"])
                self.assertEqual(str(cm.exception), "GPU_LOST")
            finally:
                proc.terminate()
                proc.wait(10)
                fake.close()


class LocalFake:
    def __init__(self):
        self.calls = 0

    def queries(self, texts, timeout=None):
        self.calls += 1
        return numpy.stack([vec(t) for t in texts])

    def passages(self, texts):
        self.calls += 1
        return numpy.stack([vec(t) for t in texts])


@unittest.skipUnless(numpy is not None, "numpy is only in the engine image")
class Switch(unittest.TestCase):
    def setUp(self):
        from engmem.remote_models import Lane, LaneReranker, Remote as R, RemoteEmbedder, RemoteReranker
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        tok = root / "token"
        tok.write_text(TOKEN + "\n")
        os.chmod(tok, 0o600)
        self.fake = FakeRag(str(root / "rag.sock"))
        remote = R(root / "rag.sock", tok, timeout=5)
        self.local, self.lines = LocalFake(), []
        self.lane = Lane(remote, RemoteEmbedder(remote, "m-1"), self.local, log=self.lines.append, start_probe=False)
        self.rr = LaneReranker(self.lane, RemoteReranker(remote, "m-1"))

    def tearDown(self):
        self.fake.close()
        self.tmp.cleanup()

    def test_a_hung_link_costs_one_timeout_then_the_cpu_answers(self):
        self.assertEqual(self.lane.queries(["a b"]).shape[1], 64)
        self.assertEqual(self.lane.side, "v100")
        self.fake.mode = "hang"
        t = time.monotonic()
        v = self.lane.queries(["a b"])
        self.assertLess(time.monotonic() - t, 1.0)
        self.assertEqual((self.lane.side, self.local.calls, v.shape[0]), ("cpu", 1, 1))
        t = time.monotonic()
        self.lane.queries(["c"])  # already on the CPU: no wait at all
        self.assertLess(time.monotonic() - t, 0.2)
        self.assertEqual(len(self.lines), 1)
        self.assertIn('"side": "cpu"', self.lines[0])

    def test_rerank_is_skipped_silently_off_the_v100_and_the_switch_comes_back(self):
        from engmem.remote_models import RerankSkipped
        self.assertGreater(self.rr.scores("a b", ["a b c", "z"])[0], 0)
        self.fake.mode = "GPU_LOST"
        with self.assertRaises(RerankSkipped):
            self.rr.scores("a b", ["x"])
        self.assertEqual(self.lane.side, "cpu")
        self.assertEqual(self.lane.passages(["new line while offline"]).shape[0], 1, "new lines go to the CPU copy")
        self.assertFalse(self.lane.probe())
        self.fake.mode = "ok"
        self.assertTrue(self.lane.probe())
        self.assertEqual(self.lane.side, "v100")
        self.lane.queries(["back"])
        self.assertEqual(self.lane.served, {"v100": 1, "cpu": 1})

    def test_rerank_within_the_recall_deadline_even_if_the_link_hangs(self):
        from engmem.remote_models import RerankSkipped
        self.fake.mode = "hang"
        t = time.monotonic()
        with self.assertRaises(RerankSkipped):
            self.rr.scores("q", ["x"], until=time.monotonic() + 0.5)
        self.assertLess(time.monotonic() - t, 0.9)


if __name__ == "__main__":
    unittest.main()
