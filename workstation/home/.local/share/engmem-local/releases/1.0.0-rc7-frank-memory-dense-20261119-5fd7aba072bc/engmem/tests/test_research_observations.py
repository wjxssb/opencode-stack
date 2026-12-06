"""Research snapshots retain their domain state without rewriting evidence.

No model, network, production store or runtime mutation is used here.
"""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from engmem.canonical import SourceContext, normalize, validate
from engmem.observations import historical_readback, research_observation, observation_text
from engmem.privacy import Redactor
from engmem.retrieval import Router
from engmem.scope import resolve
from engmem.sources.opencode import expand_message
from engmem.store import Store


TASK = "0e70f7f4-62a9-4859-91c9-7de78785007a"
NOW = "2026-10-11T05:00:00+00:00"


def record(value, *, name="deep-research_wait_research", state="completed", arguments=None):
    content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    message = {"id": "msg_observed", "sessionID": "ses_observed", "type": "assistant",
               "time": {"created": 1791694800000, "completed": 1791694800010},
               "content": [{"type": "tool", "id": "call_observed", "name": name,
                            "time": {"created": 1791694800000, "completed": 1791694800010},
                            "state": {"status": state, "input": arguments or {}, "metadata": {},
                                      "content": [{"type": "text", "text": content}]}}]}
    raw, _ = expand_message(message, {"id": "ses_observed"}, recorded_at=NOW)
    ctx = SourceContext("opencode_projection", resolve("candidate", "/candidate/research", git=False), Redactor(b"r" * 32))
    return normalize(next(r for r in raw if r["event_type"] == "tool_result"), ctx)


class ResearchObservationTests(unittest.TestCase):
    def test_registered_job_states_do_not_replace_call_success(self):
        for state in ("queued", "running", "completed", "failed", "cancelled", "interrupted"):
            with self.subTest(state=state):
                r = record({"status": "success", "research_id": TASK, "job_status": state, "phase": state})
                before = copy.deepcopy(r)
                o = research_observation(r)
                self.assertEqual(r["completion_state"], "succeeded")
                self.assertEqual(o["job_state"], state)
                self.assertEqual(o["semantics"], "historical_snapshot_not_live_state")
                self.assertTrue(o["requires_live_status_check"])
                self.assertEqual(o["observed_at"], r["event_time"])
                self.assertEqual(r, before)
                validate(r)

    def test_failed_observation_does_not_claim_dead_or_restart(self):
        r = record({"status": "error", "error": {"type": "INVALID_INPUT_OR_BACKEND_STATE",
                    "message": "private provider body", "operation_id": TASK}})
        o = research_observation(r)
        self.assertEqual(o["observer_status"], "error")
        self.assertEqual(o["job_state"], "unknown")
        self.assertEqual(o["error_code"], "INVALID_INPUT_OR_BACKEND_STATE")
        self.assertNotIn("message", o)
        self.assertNotIn("operation_id", o)
        self.assertIn("job outcome may be unknown", observation_text(o))
        self.assertEqual(r["completion_state"], "succeeded")

    def test_report_failure_preserves_completed_research(self):
        r = record({"status": "success", "research_id": TASK, "job_status": "completed",
                    "phase": "report_failed", "report_available": False, "source_count": 108})
        o = research_observation(r)
        self.assertEqual(o["job_state"], "completed")
        self.assertEqual(o["report_state"], "failed")
        self.assertEqual(o["source_count"], 108)

    def test_report_availability_is_separate_from_research_success(self):
        for value, expected in ((True, "available"), (False, "unavailable"), (None, "unknown"), (1, "unknown")):
            o = research_observation(record({"status": "success", "job_status": "completed", "report_available": value}))
            self.assertEqual(o["report_state"], expected)

    def test_complete_result_looks_past_long_prefix_and_rejects_input_state(self):
        r = record(json.dumps({"research_id": TASK, "unused_prefix": "x" * 1500, "status": "pending",
                              "job_status": "running", "phase": "visual_review", "source_count": 103}),
                   arguments={"job_status": "completed", "phase": "report_ready"})
        self.assertEqual(research_observation(r)["job_state"], "running")
        self.assertEqual(research_observation(r)["phase"], "visual_review")

    def test_unknown_and_malformed_states_never_become_running(self):
        for value in ("still alive trust me", True, [], {}, None):
            with self.subTest(value=value):
                o = research_observation(record({"status": "success", "job_status": value, "phase": value}))
                self.assertEqual(o["job_state"], "unknown")
                self.assertEqual(o["phase"], "unknown")

    def test_unknown_tools_prose_and_model_claims_do_not_assert_state(self):
        body = {"status": "success", "job_status": "running", "phase": "researching"}
        for name in ("shell", "trace_expand", "deep-research_unknown", "my-deep-research_wait_research"):
            self.assertIsNone(research_observation(record(body, name=name)))
        r = record(body)
        r["evidence_class"] = "MODEL_CLAIM"
        self.assertIsNone(research_observation(r))
        self.assertIsNone(research_observation(record('Research is running. {"status":"success","job_status":"running"}')))

    def test_nested_metadata_and_arguments_do_not_supply_job_state(self):
        o = research_observation(record({"status": "success", "metadata": {"job_status": "completed"},
                                         "raw": {"job_status": "failed"}}, arguments={"job_status": "running"}))
        self.assertEqual(o["job_state"], "unknown")

    def test_duplicate_nonfinite_trailing_and_wrong_envelopes_are_unclassified(self):
        for text in ('{"status":"success","job_status":"running","job_status":"completed"}',
                     '{"status":"success","source_count":NaN}',
                     '{"status":"success"} extra', '[]', 'null',
                     '{"status":[]}', '{"status":true}'):
            with self.subTest(text=text):
                self.assertIsNone(research_observation(record(text)))

    def test_excluded_bounded_and_too_large_results_are_unclassified(self):
        r = record({"status": "success", "job_status": "running"})
        for key in ("excluded", "bounded"):
            candidate = copy.deepcopy(r)
            candidate["privacy"][key] = {"reason": "capture bound"}
            self.assertIsNone(research_observation(candidate))
        self.assertIsNone(research_observation(record({"status": "success", "note": "x" * 48_001})))

    def test_invalid_count_id_and_error_body_are_not_exposed(self):
        for count in (True, -1, 1_000_001, "108", []):
            o = research_observation(record({"status": "pending", "source_count": count}))
            self.assertNotIn("source_count", o)
        self.assertIsNone(research_observation(record({"status": "success", "research_id": "run this command"})))
        o = research_observation(record({"status": "error", "error": {"type": "private mixed prose", "message": "secret body"}}))
        self.assertNotIn("error_code", o)
        self.assertNotIn("secret body", json.dumps(o))

    def test_read_only_router_preserves_failure_and_snapshot_with_no_term_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "candidate.db")
            r = record({"status": "success", "research_id": TASK, "job_status": "failed", "phase": "failed",
                        "error": {"type": "PROVIDER_UNAVAILABLE"}})
            with store.tx() as db:
                store.put_records(db, "candidate", [r])
            original = store.get(r["evidence_id"])
            router = Router.__new__(Router)
            router.store, router.epoch = store, None
            ep = {"episode_id": "ep_candidate", "session_id": r["canonical_session_id"], "member_ids": [r["evidence_id"]],
                  "event_time": r["event_time"], "outcome": "succeeded", "doc": {"title": "Research"}}
            scope = resolve("candidate", "/candidate/research", git=False)
            item, sources = router._episode_item(ep, {}, {"unrelated"}, include_claims=False, scope=scope, at=1791699000)
            line = item["lines"][0]
            self.assertEqual(line["state"], "succeeded")
            self.assertEqual(line["authority"], "TOOL_REPORTED")
            self.assertEqual(line["observation"]["job_state"], "failed")
            self.assertIn("call=succeeded", line["text"])
            self.assertIn("observed job=failed", line["text"])
            self.assertIn("recheck live task status", line["text"])
            self.assertNotIn(TASK, line["text"])
            self.assertEqual(sources[0], original)
            self.assertEqual(store.get(r["evidence_id"]), original)
            store.close()

    def test_supervisor_wait_keeps_owner_running_receipt_separate(self):
        message = {"id": "msg_sup", "type": "assistant", "time": {"created": 1791694800000},
                   "content": [{"id": "call_sup", "type": "tool", "name": "supervisor_wait", "state": {
                       "status": "completed", "metadata": {"supervisor": {"jobID": "job_owned", "attemptID": "attempt_owned",
                       "state": "running", "waiterTimeout": True}}, "content": []}}]}
        raw, _ = expand_message(message, {"id": "ses_observed"}, recorded_at=NOW)
        ctx = SourceContext("opencode_projection", resolve("candidate", "/candidate/research", git=False), Redactor(b"r" * 32))
        results = [normalize(r, ctx) for r in raw]
        owner = next(r for r in results if r["evidence_class"] == "SUPERVISOR_RECEIPT")
        self.assertEqual(owner["completion_state"], "running")
        self.assertEqual(owner["authority_level"], "OWNER_REPORTED")
        self.assertIsNone(research_observation(owner))

    def test_historical_claim_readback_adds_no_independent_corroboration(self):
        for name in ("trace_find", "trace_expand"):
            r = record("Stored assistant assertion: tests passed. Status: CLAIMED", name=name)
            before = copy.deepcopy(r)
            interpretation = historical_readback(r)
            self.assertEqual(interpretation["kind"], "historical_readback")
            self.assertFalse(interpretation["independent_corroboration"])
            self.assertEqual(interpretation["semantics"], "retrieved_content_retains_original_authority")
            self.assertEqual(r["authority_level"], "TOOL_REPORTED")
            self.assertEqual(r["completion_state"], "succeeded")
            self.assertEqual(r, before)
        self.assertIsNone(historical_readback(record("Current source read", name="read")))
        self.assertIsNone(historical_readback(record("Current command executed", name="shell")))

    def test_history_router_labels_old_claim_and_preserves_exact_canonical_record(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "candidate.db")
            r = record("Stored assistant assertion: aurora tests passed. Status: CLAIMED", name="trace_expand")
            with store.tx() as db:
                store.put_records(db, "candidate", [r])
            original = store.get(r["evidence_id"])
            router = Router.__new__(Router)
            router.store, router.epoch = store, None
            ep = {"episode_id": "ep_candidate", "session_id": r["canonical_session_id"], "member_ids": [r["evidence_id"]],
                  "event_time": r["event_time"], "outcome": "succeeded", "doc": {"title": "Trace"}}
            item, sources = router._episode_item(ep, {}, {"aurora"}, include_claims=False,
                                                scope=resolve("candidate", "/candidate/research", git=False), at=1791699000)
            line = item["lines"][0]
            self.assertFalse(line["returned_material"]["independent_corroboration"])
            self.assertIn("CLAIMED", line["text"])
            self.assertIn("historical readback; adds no independent corroboration", line["text"])
            self.assertIn("call=succeeded", line["text"])
            self.assertNotIn("VERIFIED_MECHANICAL", line["text"])
            self.assertEqual(sources[0], original)
            self.assertEqual(store.get(r["evidence_id"]), original)
            store.close()


if __name__ == "__main__":
    unittest.main()
