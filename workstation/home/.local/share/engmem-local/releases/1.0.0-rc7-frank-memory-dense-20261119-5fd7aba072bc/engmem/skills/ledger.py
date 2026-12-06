"""Independent, immutable SOP versions and evidence-checked lifecycle.

Validation consumes canonical receipts from explicitly pinned validator commands.
Neither model output nor a caller-supplied PASS flag is a validation receipt.
This module does not execute a procedure, validator, tool, or model.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from ..canonical import validate as validate_canonical
from ..privacy import POLICY_VERSION, Redactor
from ..scope import FIELDS
from ..store import digest, jdump


class GateError(ValueError):
    pass


def exact_scope(value):
    value = value.as_dict() if hasattr(value, "as_dict") else value
    if not isinstance(value, dict) or any(k not in value for k in FIELDS):
        raise GateError("complete explicit scope required")
    if any(not isinstance(value[k], str) or not value[k] for k in FIELDS if k not in ("repo_id", "branch")):
        raise GateError("empty scope identity")
    if any(value[k] is not None and (not isinstance(value[k], str) or not value[k]) for k in ("repo_id", "branch")):
        raise GateError("repository and branch must be explicit strings or null")
    return {k: value[k] for k in FIELDS}


def private_clean(value):
    # Validation only: never store the replacement or the original secret.
    if isinstance(value, str) and Redactor.private_message(value):
        raise GateError("private content rejected before persistence/transport")
    findings = []
    clean = Redactor(b"engmem-sop-reject-only-policy-key").value(value, findings)
    if findings or clean != value:
        raise GateError("unredacted private material rejected before persistence/transport")


def _time(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("timezone required")
        return result.timestamp()
    except (ValueError, TypeError, AttributeError) as exc:
        raise GateError("invalid validity timestamp") from exc


@dataclass(frozen=True)
class Policy:
    min_training_successes: int = 1
    min_holdout_successes: int = 1
    # recipe_id -> command_sha256 + validator_sha256. Empty means no promotion.
    validator_recipes: dict = field(default_factory=dict)
    source_systems: tuple = ("opencode_projection", "trace_canonical", "supervisor_journal", "cwk_ledger")
    # Optional additional pin; the canonical Store epoch is always authoritative.
    trust_epoch_id: str | None = None

    def __post_init__(self):
        if self.min_training_successes < 1 or self.min_holdout_successes < 1:
            raise GateError("independent successful training and holdout are mandatory")


def validate_document(sop):
    private_clean(sop)
    if not isinstance(sop, dict):
        raise GateError("SOP must be an object")
    for key in ("skill_id", "name", "trigger", "rollback"):
        if not isinstance(sop.get(key), str) or not sop[key].strip():
            raise GateError("missing SOP field:" + key)
    if not isinstance(sop.get("trust_epoch_id"), str) or not sop["trust_epoch_id"].strip():
        raise GateError("explicit trusted epoch required for SOP proposal")
    if len(sop["skill_id"]) > 120 or len(sop["name"]) > 64:
        raise GateError("SOP identity too long")
    if type(sop.get("version")) is not int or sop["version"] < 1:
        raise GateError("positive integer SOP version required")
    exact_scope(sop.get("scope"))
    for key in ("preconditions", "required_permissions", "steps", "checkpoints", "validation", "abort_conditions", "known_failures", "source_episode_ids", "source_evidence_ids"):
        if not isinstance(sop.get(key), list) or (key != "known_failures" and not sop[key]):
            raise GateError("missing SOP list:" + key)
    if not isinstance(sop.get("environment"), dict) or not sop["environment"]:
        raise GateError("explicit environment required")
    refs = sop["source_evidence_ids"]
    if len(refs) != len(set(refs)) or len(sop["source_episode_ids"]) != len(set(sop["source_episode_ids"])):
        raise GateError("duplicate evidence cannot increase support")
    if set(sop.get("source_hashes", {})) != set(refs):
        raise GateError("each source needs an exact canonical source_hash")
    for step in sop["steps"]:
        if not isinstance(step, dict) or not step.get("action") or not step.get("evidence") or not set(step["evidence"]) <= set(refs):
            raise GateError("each step must cite canonical source evidence")
    if any(k in sop for k in ("status", "validated", "validation_receipts", "registry_binding")):
        raise GateError("lifecycle fields belong to the independent ledger")
    _time(sop.get("valid_from"))
    _time(sop.get("valid_to"))
    if sop.get("valid_from") and sop.get("valid_to") and _time(sop["valid_to"]) <= _time(sop["valid_from"]):
        raise GateError("invalid validity interval")
    if len(jdump(sop).encode()) > 96_000:
        raise GateError("SOP exceeds bounded document size")


class SkillLedger:
    def __init__(self, path, canonical, *, policy=None, readonly=False):
        self.path, self.canonical, self.policy, self.readonly = Path(path), canonical, policy or Policy(), readonly
        self.lock = threading.RLock()
        for p in (self.path, *(Path(str(self.path) + s) for s in ("-wal", "-shm", "-journal"))):
            if p.is_symlink() or (p.exists() and (not p.is_file() or p.stat().st_nlink != 1)):
                raise GateError("ledger and sidecars must be ordinary unlinked files")
        if readonly:
            self.db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            self.db = sqlite3.connect(self.path, check_same_thread=False)
            self.db.executescript("""
              CREATE TABLE IF NOT EXISTS versions(
                skill_id TEXT, version INTEGER, scope_hash TEXT NOT NULL, sop_hash TEXT NOT NULL,
                sop_json TEXT NOT NULL, state TEXT NOT NULL, proof_json TEXT, binding_json TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(skill_id,version));
              CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, skill_id TEXT NOT NULL, version INTEGER NOT NULL,
                from_state TEXT, to_state TEXT NOT NULL, detail_json TEXT NOT NULL, at REAL NOT NULL);
            """)
        self.db.row_factory = sqlite3.Row

    def close(self):
        self.db.close()

    def _write(self):
        if self.readonly:
            raise GateError("read-only ledger")

    def get(self, skill_id, version):
        with self.lock:
            r = self.db.execute("SELECT * FROM versions WHERE skill_id=? AND version=?", (skill_id, version)).fetchone()
        if not r:
            raise GateError("unknown SOP version")
        return {**dict(r), "sop": json.loads(r["sop_json"]), "proof": json.loads(r["proof_json"]) if r["proof_json"] else None,
                "binding": json.loads(r["binding_json"]) if r["binding_json"] else None}

    def _event(self, sid, version, old, new, detail):
        self.db.execute("INSERT INTO events(skill_id,version,from_state,to_state,detail_json,at) VALUES (?,?,?,?,?,?)",
                        (sid, version, old, new, jdump(detail), time.time()))

    def draft(self, sop):
        self._write()
        validate_document(sop)
        now, h = time.time(), digest(sop)
        with self.lock, self.db:
            existing = self.db.execute("SELECT sop_hash FROM versions WHERE skill_id=? AND version=?", (sop["skill_id"], sop["version"])).fetchone()
            if existing:
                if existing[0] != h:
                    raise GateError("immutable SOP version changed; create a new version")
                return self.get(sop["skill_id"], sop["version"])
            self.db.execute("INSERT INTO versions VALUES (?,?,?,?,?,'DRAFT',NULL,NULL,?,?)",
                            (sop["skill_id"], sop["version"], digest(exact_scope(sop["scope"])), h, jdump(sop), now, now))
            self._event(sop["skill_id"], sop["version"], None, "DRAFT", {"extractor": sop.get("extractor", "custom-advisory")})
        return self.get(sop["skill_id"], sop["version"])

    def _record(self, eid, scope, *, independent=True):
        r = self.canonical.get(eid)
        if not r or r.get("evidence_id") != eid or exact_scope(r) != exact_scope(scope):
            raise GateError("missing or foreign-scope canonical evidence")
        try:
            validate_canonical(r)
        except (ValueError, TypeError, KeyError) as exc:
            raise GateError("invalid canonical source identity/content hash") from exc
        epoch_id = self.trusted_epoch_id()
        try:
            admitted = self.canonical.record_trusted(r)
        except Exception as exc:
            raise GateError("canonical epoch admission unavailable") from exc
        if admitted is not True or r.get("trust_epoch_id") != epoch_id or r.get("trust_status") not in ("TRUSTED_POST_T0", "VALIDATED_PROMOTION"):
            raise GateError("legacy or unadmitted canonical evidence cannot support SOP")
        # Canonical Store exposes capture admission; component fixtures explicitly
        # lack this API. Fresh owner revision fencing also surrounds Bridge recall.
        if callable(getattr(self.canonical,'admission',None)):
            captured=self.canonical.admission(r['canonical_session_id'])
            if (not captured or captured.get('state')!='CURRENT' or captured.get('privacy_epoch')!=2
                    or captured.get('scope')!=exact_scope(scope) or captured.get('trust_epoch_id')!=epoch_id):
                raise GateError('SOP source session is not CURRENT in the trusted epoch')
        if r.get("privacy", {}).get("policy") != POLICY_VERSION:
            raise GateError("source requires current privacy policy migration")
        if self.canonical.tombstoned([eid, "session:" + r["canonical_session_id"]]):
            raise GateError("tombstoned canonical evidence")
        if r.get("privacy", {}).get("excluded") or r.get("memory_origin") or r.get("synthetic") or r.get("fork_copy_of"):
            raise GateError("private, synthetic, recalled, or fork-copy evidence")
        if r.get("source_system") not in self.policy.source_systems:
            raise GateError("untrusted source system")
        if independent and (not r.get("independent") or r.get("evidence_class") in ("MODEL_CLAIM", "DERIVED_SUMMARY", "MEMORY_RECALL", "STATE_PROJECTION")):
            raise GateError("non-independent evidence")
        now = time.time()
        if r.get("valid_from") and _time(r["valid_from"]) > now or r.get("valid_to") and _time(r["valid_to"]) <= now:
            raise GateError("source outside current validity interval")
        private_clean(r.get("content"))
        return r

    def trusted_epoch_id(self):
        try:
            epoch = self.canonical.trusted_epoch()
        except Exception as exc:
            raise GateError("authoritative canonical epoch unavailable") from exc
        if not isinstance(epoch, dict) or not isinstance(epoch.get("epoch_id"), str) or not epoch["epoch_id"]:
            raise GateError("canonical Store must be bound to a trusted epoch")
        if self.policy.trust_epoch_id is not None and self.policy.trust_epoch_id != epoch["epoch_id"]:
            raise GateError("SOP policy epoch differs from canonical Store")
        return epoch["epoch_id"]

    def _episode(self, eid, scope):
        ep = self.canonical.episode(eid)
        if not ep or ep.get("status") != "current" or not ep.get("closing_ref"):
            raise GateError("current closed episode required")
        if ep.get("trust_epoch_id") != self.trusted_epoch_id():
            raise GateError("closed episode belongs to missing or different trust epoch")
        c = self._record(ep["closing_ref"], scope, independent=False)
        if c.get("event_type") != "projected_transition" or not isinstance(c.get("content"), dict) or c["content"].get("type") != "idle":
            raise GateError("episode must have canonical idle closure")
        if ep["session_id"] != c["canonical_session_id"]:
            raise GateError("closure session mismatch")
        return ep

    def training(self, sop):
        epoch_id = self.trusted_epoch_id()
        if sop.get("trust_epoch_id") != epoch_id:
            raise GateError("SOP proposal must belong to the current trusted epoch")
        records = {eid: self._record(eid, sop["scope"]) for eid in sop["source_evidence_ids"]}
        if any(r.get("source_hash") != sop["source_hashes"][eid] for eid, r in records.items()):
            raise GateError("canonical source hash changed")
        episodes = [self._episode(eid, sop["scope"]) for eid in sop["source_episode_ids"]]
        membership = set().union(*(set(ep["member_ids"]) for ep in episodes))
        if not set(records) <= membership:
            raise GateError("training evidence not in cited closed episodes")
        if any(not any(eid in ep["member_ids"] and r["canonical_session_id"] == ep["session_id"] for ep in episodes) for eid, r in records.items()):
            raise GateError("training evidence session does not match its episode")
        successes = {r["canonical_session_id"] for r in records.values() if self._outcome(r) == "succeeded"}
        if len(successes) < self.policy.min_training_successes:
            raise GateError("insufficient independent successful training sessions")
        return {"trust_epoch_id": epoch_id, "episodes": {e["episode_id"]: e["revision"] for e in episodes}, "sessions": sorted({e["session_id"] for e in episodes}),
                "source_hashes": {eid: r["source_hash"] for eid, r in records.items()}, "success_sessions": len(successes)}

    @staticmethod
    def _outcome(r):
        if r.get("evidence_class") not in ("TOOL_RESULT", "TRACE_RECEIPT", "SUPERVISOR_RECEIPT", "CWK_RECEIPT"):
            return None
        if "execution_outcome" not in r.get("authority_domains", []):
            return None
        return r.get("completion_state")

    def nominate(self, sid, version):
        row = self.get(sid, version)
        support = self.training(row["sop"])
        return self._transition(row, "CANDIDATE", {"training": support}, allowed=("DRAFT",))

    def validation(self, row, receipt_ids, *, holdout_episode_ids=None):
        support = self.training(row["sop"])
        sessions, hashes, receipts, episodes = set(), set(), {}, {}
        candidates=holdout_episode_ids
        if candidates is None and row.get('proof'):
            candidates=list(row['proof'].get('holdout_episodes',{}))
        if candidates is not None:
            if (not isinstance(candidates,(list,tuple)) or not candidates
                    or any(not isinstance(x,str) or not x for x in candidates) or len(candidates)!=len(set(candidates))):
                raise GateError('explicit distinct holdout episode IDs required')
        for eid in receipt_ids:
            r = self._record(eid, row["sop"]["scope"])
            if self._outcome(r) != "succeeded" or r.get("exit_code") != 0 or not r.get("tool_call_id"):
                raise GateError("successful execution receipt with exit code and call id required")
            report = r.get("content")
            if isinstance(report, str):
                try:
                    report = json.loads(report)
                except ValueError as exc:
                    raise GateError("structured validator report required") from exc
            # Native OpenCode Shell receipts preserve their bounded output
            # envelope. Accept only a complete, untruncated UTF-8 readback;
            # keep the immutable envelope in canonical storage unchanged.
            if isinstance(report,dict) and set(report)=={'output','cursor','size','truncated'}:
                output=report['output']
                if (not isinstance(output,str) or report['truncated'] is not False or
                    type(report['cursor']) is not int or type(report['size']) is not int or
                    report['cursor']!=report['size'] or report['size']!=len(output.encode('utf-8'))):
                    raise GateError('complete native validator output required')
                try:report=json.loads(output)
                except ValueError as exc:raise GateError('structured native validator stdout required') from exc
            if not isinstance(report, dict) or report.get("schema") != "engmem-sop-validation/1":
                raise GateError("unrecognized validator report")
            if report.get("trust_epoch_id") != row["sop"].get("trust_epoch_id"):
                raise GateError("holdout receipt is not bound to SOP trust epoch")
            recipe = self.policy.validator_recipes.get(report.get("validator_id"))
            command = (r.get("tool_arguments") or {}).get("command")
            if not recipe or not isinstance(command, str) or hashlib.sha256(command.encode()).hexdigest() != recipe.get("command_sha256") or report.get("validator_sha256") != recipe.get("validator_sha256"):
                raise GateError("validator command/artifact is not independently pinned")
            observed = r.get("execution_identity") or {}
            if (observed.get('observer')!='native_owner' or observed.get('verified') is not True
                    or observed.get('command_sha256')!=recipe['command_sha256']):
                raise GateError('verified native-owner command/artifact observation required')
            if observed.get("validator_sha256") != recipe.get("validator_sha256"):
                raise GateError("observer-attested validator artifact hash required; self-report insufficient")
            if observed.get("validator_sha256_before") != recipe["validator_sha256"]:
                raise GateError("validator artifact changed across execution")
            if report.get("sop_hash") != row["sop_hash"] or exact_scope(report.get("scope")) != row["sop"]["scope"]:
                raise GateError("validator bound to different SOP version or scope")
            if report.get("outcome") != "PASS" or report.get("holdout") is not True or not report.get("checks") or any(c.get("passed") is not True or not c.get("name") for c in report["checks"]):
                raise GateError("all named holdout checks must pass")
            # A native idle closure occurs after validator stdout. The report can
            # bind the already-created session; host supplies closed episode IDs
            # only after capture, without editing the validator's raw report.
            if report.get('canonical_session_id') is not None and report['canonical_session_id']!=r['canonical_session_id']:
                raise GateError('validator reported a different canonical session')
            if not report.get('episode_id') and report.get('canonical_session_id')!=r['canonical_session_id']:
                raise GateError('validator must bind its observed canonical session')
            choices=candidates if candidates is not None else [report.get('episode_id')]
            matching=[]
            for candidate in choices:
                ep=self._episode(candidate,row['sop']['scope'])
                if eid in ep['member_ids'] and ep['session_id']==r['canonical_session_id']:matching.append(ep)
            if len(matching)!=1:
                raise GateError('receipt must belong to exactly one supplied closed holdout episode')
            ep=matching[0]
            if report.get('episode_id') is not None and report['episode_id']!=ep['episode_id']:
                raise GateError('validator episode differs from closed membership')
            if ep["session_id"] in support["sessions"]:
                raise GateError("holdout must be a disjoint closed session containing this receipt")
            if r["source_hash"] in support["source_hashes"].values() or r["source_hash"] in hashes:
                raise GateError("duplicate or training receipt cannot count as holdout")
            hashes.add(r["source_hash"])
            sessions.add(ep["session_id"])
            receipts[eid] = r["source_hash"]
            episodes[ep["episode_id"]] = ep["revision"]
        if len(sessions) < self.policy.min_holdout_successes:
            raise GateError("insufficient independent holdout sessions")
        if candidates is not None and set(episodes)!=set(candidates):
            raise GateError('every supplied holdout episode must contain a validated receipt')
        return {"training": support, "receipts": receipts, "holdout_episodes": episodes, "holdout_successes": len(sessions),
                "policy_hash": digest(self.policy.__dict__), "sop_hash": row["sop_hash"]}

    def validate(self, sid, version, receipt_ids, *, holdout_episode_ids=None):
        row = self.get(sid, version)
        proof = self.validation(row, receipt_ids,holdout_episode_ids=holdout_episode_ids)
        return self._transition(row, "VALIDATED", proof, allowed=("CANDIDATE",), proof=proof)

    def bind_registry(self, sid, version, binding):
        self._write()
        row = self.get(sid, version)
        private_clean(binding)
        for k in ("backend", "instance_id", "service_id", "registry_skill_id", "registry_name", "bundle_hash", "scope_hash"):
            if not binding.get(k):
                raise GateError("incomplete registry readback binding")
        if binding["backend"] != "tencent" or binding["scope_hash"] != row["scope_hash"] or type(binding.get("registry_version")) is not int:
            raise GateError("wrong registry binding scope/backend/version")
        if binding.get("trust_epoch_id") != row["sop"].get("trust_epoch_id"):
            raise GateError("wrong registry binding trust epoch")
        with self.lock, self.db:
            self.db.execute("UPDATE versions SET binding_json=?,updated_at=? WHERE skill_id=? AND version=?",
                            (jdump(binding), time.time(), sid, version))
            self._event(sid, version, row["state"], row["state"], {"registry_binding": binding})

    def activate(self, sid, version):
        row = self.get(sid, version)
        if not row["proof"] or self.validation(row, row["proof"]["receipts"]) != row["proof"]:
            raise GateError("validation evidence changed")
        if not row["binding"]:
            raise GateError("registry read-after-write binding required")
        self._write()
        with self.lock, self.db:
            if row["state"] != "VALIDATED":
                raise GateError("illegal lifecycle transition")
            cur = self.db.execute("UPDATE versions SET state='ACTIVE',updated_at=? WHERE skill_id=? AND version=? AND state='VALIDATED'", (time.time(), sid, version))
            if cur.rowcount != 1:
                raise GateError("concurrent lifecycle transition")
            self._event(sid, version, "VALIDATED", "ACTIVE", {"reason": "independent_validation_and_registry_binding"})
            others = self.db.execute("SELECT version FROM versions WHERE skill_id=? AND state='ACTIVE' AND version<>?", (sid, version)).fetchall()
            for old in others:
                self.db.execute("UPDATE versions SET state='DEPRECATED',updated_at=? WHERE skill_id=? AND version=?", (time.time(), sid, old[0]))
                self._event(sid, old[0], "ACTIVE", "DEPRECATED", {"superseded_by": version})
        return self.get(sid, version)

    def retire(self, sid, version, *, state="DEPRECATED", reason):
        if state not in ("DEPRECATED", "QUARANTINED") or not reason:
            raise GateError("explicit retirement/quarantine reason required")
        private_clean(reason)
        return self._transition(self.get(sid, version), state, {"reason": reason}, allowed=("DRAFT", "CANDIDATE", "VALIDATED", "ACTIVE"))

    def invalidate_deleted_sources(self, *, limit=128, after=None):
        """Capture maintenance withdraws descendants of explicit deletions.

        Read-only retrieval already revalidates and fails closed. This write-side
        sweep persists QUARANTINED for source/closure/holdout tombstones, without
        turning a transient unavailable read into irreversible invalidation.
        """
        self._write()
        if type(limit) is not int or not 1<=limit<=1000:raise GateError("invalid maintenance bound")
        after=after or ("",0)
        with self.lock:
            rows=self.db.execute("SELECT skill_id,version FROM versions WHERE state IN ('DRAFT','CANDIDATE','VALIDATED','ACTIVE') AND (skill_id>? OR (skill_id=? AND version>?)) ORDER BY skill_id,version LIMIT ?",(after[0],after[0],after[1],limit)).fetchall()
        quarantined=0
        for sid,version in rows:
            row=self.get(sid,version);proof=row.get('proof') or {}
            refs=set(row['sop']['source_evidence_ids']) | set(proof.get('receipts',{}))
            episode_ids=set(row['sop']['source_episode_ids']) | set(proof.get('holdout_episodes',{}))
            explicitly_deleted=False
            for episode_id in episode_ids:
                ep=self.canonical.episode(episode_id)
                if ep:
                    explicitly_deleted |= ep.get('status')=='deleted'
                    refs.add('session:'+ep['session_id'])
                    if ep.get('closing_ref'):refs.add(ep['closing_ref'])
            for eid in tuple(refs):
                record=self.canonical.get(eid)
                if record:refs.add('session:'+record['canonical_session_id'])
            if explicitly_deleted or self.canonical.tombstoned(refs):
                try:self.retire(sid,version,state='QUARANTINED',reason='canonical source or holdout tombstoned')
                except GateError:
                    # A concurrent explicit retirement may already have withdrawn it.
                    if self.get(sid,version)['state'] not in ('QUARANTINED','DEPRECATED'):raise
                quarantined+=1
        return {'examined':len(rows),'quarantined':quarantined,'next_cursor':list(rows[-1]) if len(rows)==limit else None}

    def summary(self):
        """Bounded lifecycle status; no SOP/query/source contents."""
        with self.lock:
            counts={r[0]:r[1] for r in self.db.execute('SELECT state,count(*) FROM versions GROUP BY state')}
            event=self.db.execute('SELECT seq,from_state,to_state,at FROM events ORDER BY seq DESC LIMIT 1').fetchone()
        return {'states':counts,'last_transition':dict(event) if event else None,'execution_authority':False,
                'active_label':'registered lifecycle state; every retrieval revalidates canonical evidence'}

    def _transition(self, row, state, detail, *, allowed, proof=None):
        self._write()
        if row["state"] not in allowed:
            raise GateError("illegal lifecycle transition")
        with self.lock, self.db:
            cur = self.db.execute("UPDATE versions SET state=?,proof_json=COALESCE(?,proof_json),updated_at=? WHERE skill_id=? AND version=? AND state=?",
                                 (state, jdump(proof) if proof else None, time.time(), row["skill_id"], row["version"], row["state"]))
            if cur.rowcount != 1:
                raise GateError("concurrent lifecycle transition")
            self._event(row["skill_id"], row["version"], row["state"], state, detail)
        return self.get(row["skill_id"], row["version"])

    def eligible(self, scope):
        with self.lock:
            rows = self.db.execute("SELECT skill_id,version FROM versions WHERE scope_hash=? AND state='ACTIVE'", (digest(exact_scope(scope)),)).fetchall()
        result = []
        for sid, version in rows:
            row = self.get(sid, version)
            try:
                now = time.time()
                if row["sop"].get("valid_from") and _time(row["sop"]["valid_from"]) > now or row["sop"].get("valid_to") and _time(row["sop"]["valid_to"]) <= now:
                    continue
                if row["proof"] and row["binding"] and self.validation(row, row["proof"]["receipts"]) == row["proof"]:
                    result.append(row)
            except GateError:
                continue  # Read-only retrieval fails closed; maintenance may quarantine.
        return result
