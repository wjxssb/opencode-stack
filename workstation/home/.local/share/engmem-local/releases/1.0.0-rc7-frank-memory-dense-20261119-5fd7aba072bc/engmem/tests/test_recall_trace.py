"""Recall tracing and recent-window health (memory audit 2026-10-18 Phase 1)."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from engmem import bridge
from engmem.recall_trace import RecallTrace, TraceSink, active, recent_health, digest
from engmem.sources.owner import SUMMARY


class Tracing(unittest.TestCase):
    def test_stages_and_the_stage_a_deadline_struck(self):
        trace = RecallTrace("auto")
        with trace.stage("owner_session"):
            pass
        with self.assertRaises(TimeoutError):
            with trace.stage("retrieval"):
                with trace.stage("hindsight"):
                    raise TimeoutError("recall_deadline")
        record = trace.record()
        self.assertEqual([s["name"] for s in record["stages"]], ["owner_session", "hindsight", "retrieval"])
        self.assertEqual(record["deadline_stage"], "hindsight")
        self.assertTrue(all(s["end_us"] >= s["start_us"] and s["elapsed_us"] >= 0 for s in record["stages"]))
        self.assertEqual(record["stages"][1]["outcome"], "TimeoutError")

    def test_sink_is_private_absolute_and_holds_no_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            sink = TraceSink(Path(tmp) / "traces")
            trace = RecallTrace("auto")
            trace.set(session=digest("ses_secret_session"), status="available")
            sink.write(trace.record())
            files = list((Path(tmp) / "traces").glob("recall-*.jsonl"))
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].is_absolute())
            self.assertEqual(os.stat(files[0]).st_mode & 0o777, 0o600)
            text = files[0].read_text()
            self.assertNotIn("ses_secret_session", text)
            self.assertEqual(json.loads(text)["trace_id"], trace.trace_id)

    def test_old_trace_files_are_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "traces"
            directory.mkdir()
            old = directory / "recall-2026-01-01.jsonl"
            old.write_text("{}\n")
            os.utime(old, (time.time() - 60 * 86400,) * 2)
            TraceSink(directory).write(RecallTrace().record())
            self.assertFalse(old.exists())


def records(statuses, now, total_ms=300):
    return [{"trace_id": str(i), "at": now - 10 + i * 0.01, "status": s, "total_us": total_ms * 1000, "stages": []} for i, s in enumerate(statuses)]


class Health(unittest.TestCase):
    def test_states_come_from_the_recent_window(self):
        now = time.time()
        self.assertEqual(recent_health([], now=now)["state"], "STALE")
        self.assertEqual(recent_health(records(["available"] * 9 + ["empty"], now), now=now)["state"], "HEALTHY")
        self.assertEqual(recent_health(records(["available"] * 6 + ["unavailable"] * 4, now), now=now)["state"], "DEGRADED")
        self.assertEqual(recent_health(records(["unavailable"] * 9 + ["available"], now), now=now)["state"], "UNAVAILABLE")
        recovering = records(["unavailable"] * 30 + ["available"] * 40, now)
        self.assertEqual(recent_health(recovering, now=now)["state"], "RECOVERING")
        still = records(["unavailable"] * 30 + ["available"] * 39 + ["unavailable"], now)
        self.assertEqual(recent_health(still, now=now)["state"], "DEGRADED")
        # Old requests are outside the window: they decide nothing now.
        stale = [{**r, "at": now - 3600} for r in records(["unavailable"] * 10, now)]
        self.assertEqual(recent_health(stale, now=now)["state"], "STALE")
        slow = records(["available"] * 10, now, total_ms=2400)
        self.assertEqual(recent_health(slow, now=now)["state"], "DEGRADED")

    def test_expired_component_status_is_never_fresh(self):
        b = object.__new__(bridge.Bridge)
        b.traces = TraceSink(tempfile.mkdtemp())
        b.last_proof = {}
        b.store = type("S", (), {"q": lambda self, sql: [("CURRENT", 3), ("GAP", 2)]})()
        now = time.time()
        for r in records(["available"] * 10, now):
            b.traces.recent.append(r)
        fresh = {name: {"updated_at": now - 5} for name in ("capture", "deliver", "bridge")}
        self.assertEqual(b.health(fresh, True, now)["state"], "HEALTHY")
        expired = {**fresh, "capture": {"updated_at": now - 600}}
        health = b.health(expired, True, now)
        self.assertEqual(health["components"]["capture"]["state"], "STALE_EXPIRED")
        self.assertEqual(health["state"], "DEGRADED")
        self.assertEqual(health["gaps"], 2)
        self.assertEqual(b.health(fresh, False, now)["state"], "UNAVAILABLE")


class CacheCounters(unittest.TestCase):
    def test_hits_and_misses_reach_the_current_trace(self):
        class Owner:
            _remote_lock = threading.RLock()
            expected = {"epoch": 1}
            def probe(self, ids):
                return json.dumps(sorted(ids))
            def snapshot(self, sid, consumer=None):
                return {"session_id": sid, "ancestors": [], "ancestry_privacy_complete": True}
        owner = bridge.reuse_verified_snapshots(Owner())
        trace = RecallTrace()
        with active(trace):
            owner.snapshot("ses_root", SUMMARY)
            owner.snapshot("ses_root", SUMMARY)
        self.assertEqual((trace.attrs["cache_misses"], trace.attrs["cache_hits"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
