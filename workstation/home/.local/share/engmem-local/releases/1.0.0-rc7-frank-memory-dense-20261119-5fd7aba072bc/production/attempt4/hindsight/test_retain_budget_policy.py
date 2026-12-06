"""Actual candidate policy/schema guards; no network or real model calls."""
import copy
import json
import os
import unittest
from unittest.mock import patch

from hindsight_api import engmem_retain_policy as policy
from hindsight_api.config import validate_retain_completion_token_budget
from hindsight_api.engine.retain.fact_extraction import FactExtractionResponse


FACT = {"what": "Native port receipt records 8123.", "when": "2026-10-09",
        "where": "isolated fixture", "who": "engineer", "why": "qualification",
        "fact_type": "world", "entities": []}


def response(content=None, finish="stop", **message):
    value = {"role": "assistant", "content": content or json.dumps({"facts": [FACT]})}
    value.update(message)
    return {"choices": [{"message": value, "finish_reason": finish}]}


class RetainPolicyTests(unittest.TestCase):
    def test_full_unrepaired_fact_schema(self):
        self.assertEqual(policy.validate_response(response(), FactExtractionResponse), {"facts": [FACT]})

    def test_unset_mode_preserves_legacy_chunk_validation(self):
        with patch.dict(os.environ, {"ENGMEM_RETAIN_BUDGET_MODE": ""}):
            validate_retain_completion_token_budget(llm_provider="openai", retain_max_completion_tokens=256, retain_chunk_size=128)
            with self.assertRaises(ValueError):
                validate_retain_completion_token_budget(llm_provider="openai", retain_max_completion_tokens=3200, retain_chunk_size=26000)

    def test_unknown_mode_rejected(self):
        with patch.dict(os.environ, {"ENGMEM_RETAIN_BUDGET_MODE": "other"}):
            with self.assertRaises(ValueError):
                policy.enabled()

    def test_boolean_completion_and_retry_rejected(self):
        with self.assertRaises(ValueError):
            policy.validate_configuration("openai", True, 26000)
        with self.assertRaises(ValueError):
            policy.validate_chunk("text", False, 3200, False)

    def test_private_gate_rejects_reserved_unspecified_and_multicast(self):
        for host in ("0.0.0.0", "224.0.0.1", "240.0.0.1", "169.254.1.1"):
            with self.subTest(host=host), patch.dict(os.environ, {"ENGMEM_JOB_GATE_URL": "http://" + host + ":8889", "HINDSIGHT_API_LLM_BASE_URL": "http://" + host + ":8889/v1"}):
                with self.assertRaises(ValueError):
                    policy.validate_configuration("openai", 3200, 26000)

    def test_unknown_and_truncated_finish_rejected(self):
        for finish in (None, "unknown", "length", "tool_calls"):
            with self.subTest(finish=finish), self.assertRaises(ValueError):
                policy.validate_response(response(finish=finish), FactExtractionResponse)

    def test_duplicate_facts_and_nested_field_rejected(self):
        for raw in ('{"facts": [' + json.dumps(FACT) + '], "facts": []}',
                    '{"facts": [' + json.dumps(FACT)[:-1] + ', "what": "replacement"}]}'):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                policy.validate_response(response(raw), FactExtractionResponse)

    def test_nonfinite_json_numbers_rejected(self):
        for literal in ("NaN", "Infinity", "-Infinity", "1e999"):
            with self.subTest(literal=literal), self.assertRaisesRegex(ValueError, "nonfinite"):
                policy.validate_response(response('{"facts": [], "bad": ' + literal + '}'), FactExtractionResponse)

    def test_fenced_repaired_or_reasoning_json_rejected(self):
        for raw in ('```json\n{"facts": []}\n```', '{"facts": [}', '<think>reason</think>{"facts": []}'):
            with self.assertRaises(ValueError):
                policy.validate_response(response(raw), FactExtractionResponse)

    def test_one_malformed_fact_rejects_entire_response(self):
        bad = copy.deepcopy(FACT)
        bad.pop("when")
        with self.assertRaises(ValueError):
            policy.validate_response(response(json.dumps({"facts": [FACT, bad]})), FactExtractionResponse)

    def test_entity_coercion_and_unknown_fact_fields_rejected(self):
        for change in ({"entities": [{"name": "drop me"}]}, {"unrecognized": "drop me"}):
            bad = {**FACT, **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                policy.validate_response(response(json.dumps({"facts": [bad]})), FactExtractionResponse)

    def test_nonassistant_refusal_and_function_call_rejected(self):
        for change in ({"role": "user"}, {"refusal": "refused"}, {"function_call": {}}, {"tool_calls": [{"id": "x"}]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                policy.validate_response(response(**change), FactExtractionResponse)

    def test_single_choice_and_fact_count_loss_rejected(self):
        value = response()
        value["choices"] *= 2
        with self.assertRaises(ValueError):
            policy.validate_response(value, FactExtractionResponse)
        with self.assertRaises(ValueError):
            policy.validate_fact_count(False, [FACT, FACT], [FACT])

    def test_actual_text_chunk_limit_before_dispatch(self):
        policy.validate_chunk("x" * 26000, 0, 3200, False)
        with self.assertRaises(ValueError):
            policy.validate_chunk("x" * 26001, 0, 3200, False)
        with self.assertRaises(ValueError):
            policy.validate_chunk("text", 0, 3200, True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
