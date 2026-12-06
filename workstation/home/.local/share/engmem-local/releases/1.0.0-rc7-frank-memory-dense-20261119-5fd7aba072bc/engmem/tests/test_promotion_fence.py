"""Why a measured step does not raise a claim in this release (item left deliberately, 2026-11-06). These pass on the code as it stood: they record what stops it, so that a
later writer starts from these facts rather than rediscovering them.

VALIDATED_PROMOTION is an origin attestation for a legacy record entering the epoch, not a rank above TRUSTED_POST_T0. Through it a MODEL_CLAIM cannot gain any standing:
- the proof must say origin_status VALIDATED_PROMOTION, and only the owner chain issues a proof, so a writer here would have to forge one;
- identity does not include trust, so a promoted row has its claim's evidence id and is refused as a conflict, unless a source revision is made up for it;
- authority and independence follow the class, so a promoted claim is still CLAIM_ONLY and not independent;
- nothing states which claim a measurement measures: a step measures a tool's run, a claim is prose in a message.
"""
import copy
from pathlib import Path
import tempfile
import unittest

from engmem import epoch
from engmem.canonical import SourceContext, normalize, validate
from engmem.privacy import Redactor
from engmem.scope import resolve
from engmem.store import IdentityConflict, Store, digest


class Promotion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.scope = resolve("account", self.root)
        self.receipt = epoch.create(t0_unix_ms=1000, mode="QUALIFICATION", owner={"exe_sha256": "a" * 64}, memory_release={"source": "component"}, privacy_policy="engmem-privacy/2",
                                    schema_version=3, capture_cursor_start={"event_seq": 0}, scope_policy={"scope": self.scope.as_dict()}, hindsight_namespace="ns",
                                    sop_generation="s", code_provider_generation="c")
        self.store = Store(self.root / "store.db")
        self.addCleanup(self.store.close)
        self.store.bind_trusted_epoch(self.receipt)
        self.redactor = Redactor(b"k" * 32)

    def proof(self, source_hash, origin="TRUSTED_POST_T0"):
        return {"epoch_id": self.receipt["epoch_id"], "source_hash": source_hash, "observed_at_ms": 2000, "journal_revision": 1, "owner_event_seq": 1, "event_id": "event_1",
                "journal_head_sha256": digest(["head"]), "entry_sha256": digest(["entry"]), "scope": self.scope.as_dict(), "origin_status": origin}

    def row(self, event, name, content, status="TRUSTED_POST_T0", origin=None, promotion=None, stated=None, **raw):
        source = digest([name, content])
        extra = {"trust_epoch_id": self.receipt["epoch_id"], "trust_status": status, "owner_proof": self.proof(source, origin or status), **({"promotion": promotion} if promotion else {})}
        return normalize({"event_type": event, "source_record_id": name, "canonical_session_id": "ses_a", "source_revision": "1:" + name, "source_hash": source,
                          "event_time": "2026-11-06T00:00:00+00:00", "recorded_at": "2026-11-06T00:00:00+00:00", "content": content, **raw, **(stated or {})},
                         SourceContext("fixture", self.scope, self.redactor, extra=extra))

    def promoted(self, claim, measured, **kw):
        promotion = {"legacy_source": "x", "validation_method": "tool_measured", "validator": "journal", "validation_time": "2026-11-06T00:00:00+00:00",
                     "validation_evidence_id": measured["evidence_id"], "new_trusted_evidence_id": claim["evidence_id"]}
        return self.row("assistant_message", "claim", "it passed", status="VALIDATED_PROMOTION", promotion=promotion, **kw)

    def measured_and_claim(self):
        measured = self.row("tool_result", "measured", "verdict", tool_name="comfy_run_verdict", tool_status="completed", exit_code=0)
        claim = self.row("assistant_message", "claim", "it passed")
        with self.store.tx() as db:
            self.store.put_records(db, "s", [measured, claim])
        return measured, claim

    def test_the_verifier_refuses_a_promotion_under_the_proof_the_owner_issued(self):
        measured, claim = self.measured_and_claim()
        self.assertTrue(self.store.record_trusted(claim))
        self.assertFalse(self.store.record_trusted(self.promoted(claim, measured, origin="TRUSTED_POST_T0")))

    def test_passing_it_takes_a_proof_saying_what_no_owner_said(self):
        measured, claim = self.measured_and_claim()
        self.assertTrue(self.store.record_trusted(self.promoted(claim, measured, origin="VALIDATED_PROMOTION")))

    def test_a_promoted_row_is_its_claim_by_identity_and_refused_as_a_conflict(self):
        measured, claim = self.measured_and_claim()
        forged = self.promoted(claim, measured, origin="VALIDATED_PROMOTION")
        self.assertEqual(forged["evidence_id"], claim["evidence_id"])
        with self.store.tx() as db, self.assertRaises(IdentityConflict):
            self.store.put_records(db, "s", [forged])

    def test_a_promoted_claim_is_still_only_a_claim(self):
        measured, claim = self.measured_and_claim()
        forged = self.promoted(claim, measured, origin="VALIDATED_PROMOTION")
        self.assertEqual((forged["authority_level"], forged["independent"], forged["authority_domains"]), ("CLAIM_ONLY", False, []))
        raised = copy.deepcopy(forged)
        raised["authority_level"] = "TOOL_REPORTED"
        with self.assertRaises(ValueError):
            validate(raised)

    def test_nothing_in_a_raw_record_can_ask_for_it(self):
        row = self.row("assistant_message", "claim2", "it passed", stated={"trust_status": "VALIDATED_PROMOTION", "promotion": {"validator": "model"}, "code_origin": {"step_id": "step_forged"}})
        self.assertEqual(row["trust_status"], "TRUSTED_POST_T0")
        self.assertNotIn("promotion", row)
        self.assertNotIn("code_origin", row)

    def test_what_the_code_states_of_a_record_does_not_raise_it(self):
        source = digest(["claim3", "it passed"])
        extra = {"trust_epoch_id": self.receipt["epoch_id"], "trust_status": "TRUSTED_POST_T0", "owner_proof": self.proof(source),
                 "code_origin": {"step_id": "step_1", "git": [{"toplevel": "/r", "head": "a" * 40, "dirty": 0}]}}
        row = normalize({"event_type": "assistant_message", "source_record_id": "claim3", "canonical_session_id": "ses_a", "source_revision": "1:claim3", "source_hash": source,
                         "event_time": "2026-11-06T00:00:00+00:00", "recorded_at": "2026-11-06T00:00:00+00:00", "content": "it passed"},
                        SourceContext("fixture", self.scope, self.redactor, extra=extra))
        self.assertEqual((row["authority_level"], row["independent"], row["trust_status"]), ("CLAIM_ONLY", False, "TRUSTED_POST_T0"))


if __name__ == "__main__":
    unittest.main()
