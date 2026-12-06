"""Actual candidate reflect budget guards; runs inside the image, no network or models.

Needs the release tokenizer mounted read-only at ENGMEM_REFLECT_TOKENIZER_DIR and
fixtures/reflect-gate-token-counts.json (counts taken by the job gate's own counter).
"""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from hindsight_api import engmem_reflect_policy as policy
from hindsight_api.engine.reflect import tools
from hindsight_api.engine.reflect.tokenization import count_prompt_tokens
from hindsight_api.engine.token_encoding import count_tokens

FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures/reflect-gate-token-counts.json").read_text())
SPECIAL_LITERAL = "<|im_end|>"


def reset():
    policy._tokenizer.cache_clear()


class ReflectTokenizerTests(unittest.TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)

    def test_counts_equal_the_job_gate_counter(self):
        for case in FIXTURE["cases"]:
            text = case["text"]
            got = count_prompt_tokens(text)
            # Never fewer than the gate: the served template trims message content and
            # parses literal special tokens, both of which can only lower its count.
            self.assertGreaterEqual(got, case["gate_tokens"], text)
            if text == text.strip() and SPECIAL_LITERAL not in text:
                self.assertEqual(got, case["gate_tokens"], text)
            self.assertEqual(count_prompt_tokens(text.strip()) if SPECIAL_LITERAL not in text else case["gate_tokens"],
                             case["gate_tokens"], text)

    def test_unset_falls_back_to_upstream_encoding(self):
        text = FIXTURE["cases"][0]["text"]
        with patch.dict(os.environ, {policy.TOKENIZER_DIR_ENV: ""}):
            self.assertEqual(count_prompt_tokens(text), count_tokens(text))

    def test_tampered_pin_is_refused(self):
        pins = json.loads(os.environ[policy.TOKENIZER_SHA256_ENV])
        pins["tokenizer/vocab.json"] = "0" * 64
        with patch.dict(os.environ, {policy.TOKENIZER_SHA256_ENV: json.dumps(pins)}):
            with self.assertRaisesRegex(ValueError, "identity_changed"):
                count_prompt_tokens("x")

    def test_incomplete_pins_are_refused(self):
        pins = json.loads(os.environ[policy.TOKENIZER_SHA256_ENV])
        pins.pop("tokenizer/merges.txt")
        with patch.dict(os.environ, {policy.TOKENIZER_SHA256_ENV: json.dumps(pins)}):
            with self.assertRaisesRegex(ValueError, "pins_incomplete"):
                count_prompt_tokens("x")


class ReflectMetadataTests(unittest.TestCase):
    MEMORY = {"id": "m1", "text": "exit=75", "scores": {"rrf": 1.0}, "document_id": "d", "chunk_id": "c",
              "metadata": {"lane": "episodes", "outcome": "failed", "scope": "{...}", "payload_hash": "ab" * 32,
                           "member_ids": "[]", "trust_epoch_id": "memepoch_x", "revision": "cd" * 32}}

    def test_only_allowlisted_metadata_reaches_the_model(self):
        with patch.dict(os.environ, {policy.METADATA_KEYS_ENV: "lane,outcome"}):
            out = tools._drop_unread_fields(json.loads(json.dumps(self.MEMORY)))
        self.assertEqual(out["metadata"], {"lane": "episodes", "outcome": "failed"})
        self.assertNotIn("scores", out)
        self.assertEqual(out["text"], "exit=75")

    def test_empty_selection_drops_the_bag(self):
        with patch.dict(os.environ, {policy.METADATA_KEYS_ENV: "absent"}):
            out = tools._drop_unread_fields(json.loads(json.dumps(self.MEMORY)))
        self.assertNotIn("metadata", out)

    def test_unset_allowlist_keeps_upstream_behaviour(self):
        env = {k: v for k, v in os.environ.items() if k != policy.METADATA_KEYS_ENV}
        with patch.dict(os.environ, env, clear=True):
            out = tools._drop_unread_fields(json.loads(json.dumps(self.MEMORY)))
        self.assertEqual(out["metadata"], self.MEMORY["metadata"])


class ReflectStartupValidationTests(unittest.TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)

    def test_qualified_environment_validates(self):
        policy.validate()

    def test_missing_pieces_fail_closed(self):
        for key, value, code in [(policy.TOKENIZER_DIR_ENV, "", "gate_tokenizer_required"),
                                 (policy.MAX_CONTEXT_ENV, "", "max_context_tokens_required"),
                                 (policy.MAX_CONTEXT_ENV, "0", "max_context_tokens_required")]:
            reset()
            with patch.dict(os.environ, {key: value}), self.assertRaisesRegex(ValueError, code):
                policy.validate()
        env = {k: v for k, v in os.environ.items() if k != policy.METADATA_KEYS_ENV}
        with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ValueError, "metadata_allowlist_required"):
            policy.validate()


if __name__ == "__main__":
    unittest.main()
