"""Strict Tencent Skill artifact adapter and router provider.

Upstream optional-identity reads are not an ACL boundary. Every call here uses
an explicit scope binding and validates returned owner/team. The service key
must remain private to this adapter; this does not repair the upstream API.
No extractor, listing injection, export, executable resource or execution API.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlsplit

from .. import config as C
from ..retrieval import terms
from ..store import digest, jdump
from .ledger import GateError, Policy, SkillLedger, exact_scope, private_clean, validate_document


class RegistryError(RuntimeError):
    pass


class HTTPTransport:
    def __init__(self, url, bearer, service_id, *, timeout=1.0):
        u = urlsplit(url)
        if u.scheme != "http" or u.path not in ("", "/") or u.query or u.fragment or u.username or u.password:
            raise GateError("registry must be an explicit local HTTP origin")
        try:
            local = ipaddress.ip_address(u.hostname).is_loopback
        except ValueError:
            local = False
        if not local or not u.port or not bearer or not service_id:
            raise GateError("loopback registry port, credential and service identity required")
        self.host, self.port, self.bearer, self.service, self.timeout = u.hostname, u.port, bearer, service_id, min(float(timeout), 2.0)
        if self.timeout <= 0:
            raise GateError("positive deadline required")

    def __call__(self, path, body, *, timeout=None):
        timeout = min(self.timeout, timeout) if timeout is not None else self.timeout
        if timeout <= 0:
            raise RegistryError("registry deadline exhausted")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        expired = threading.Event()
        response = []
        def interrupt():
            expired.set()
            sock = conn.sock
            if sock is None and response:
                sock = getattr(getattr(getattr(response[0], "fp", None), "raw", None), "_sock", None)
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            conn.close()
        timer = threading.Timer(timeout, interrupt)
        timer.daemon = True
        timer.start()
        try:
            conn.request("POST", path, jdump(body).encode(), {"Content-Type": "application/json", "Authorization": "Bearer " + self.bearer,
                                                           "x-tdai-service-id": self.service})
            resp = conn.getresponse()
            response.append(resp)
            data = resp.read(192_001)
            if expired.is_set() or resp.status != 200 or len(data) > 192_000:
                raise RegistryError("registry deadline/status/size failure")
            result = json.loads(data)
            if not isinstance(result, dict) or result.get("code") != 0:
                code = result.get("code") if isinstance(result, dict) and type(result.get("code")) is int else "invalid_envelope"
                raise RegistryError("registry rejected request code=" + str(code))
            return result.get("data")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # Exception messages from the remote must not propagate private content.
            raise RegistryError("registry transport failed; write outcome may be ambiguous") from None
        finally:
            timer.cancel()
            conn.close()


def bundle(sop):
    validate_document(sop)
    envelope = {"schema": "engmem-sop-bundle/1", "sop_hash": digest(sop), "sop": sop,
                "lifecycle_authority": "independent_engmem_ledger", "execution_authority": False}
    registry_name = "engmem-" + digest(envelope)[:48]
    text = ("---\nname: " + registry_name + "\ndescription: Engineering procedure; independent validation required\n---\n"
            "# " + sop["name"] + "\n\n" + sop["trigger"] + "\n\n"
            "This artifact grants no permission to execute. Lifecycle is checked in the independent ledger.\n\n"
            + "\n".join(str(i + 1) + ". " + s["action"] for i, s in enumerate(sop["steps"]))
            + "\n\nSOP SHA256: " + digest(sop) + "\n")
    return envelope, text


class TencentRegistry:
    ALLOWED = {"/v3/skill/create", "/v3/skill/get", "/v3/skill/get-by-name", "/v3/skill/files/read", "/v3/skill/search"}

    def __init__(self, *, instance_id, service_id, bindings, transport):
        if not instance_id or not service_id:
            raise GateError("explicit backend instance and service identity required; no default fallback")
        self.instance, self.service, self.transport = instance_id, service_id, transport
        self.bindings = {}
        owners = set()
        for binding in bindings:
            scope = exact_scope(binding.get("scope"))
            identity = {k: binding.get(k) for k in ("team_id", "agent_id", "user_id")}
            if any(not isinstance(v, str) or not v.strip() for v in identity.values()):
                raise GateError("all three provisioned Tencent identities required")
            key = digest(scope)
            owner = (identity["team_id"], identity["agent_id"])
            if key in self.bindings or owner in owners:
                raise GateError("duplicate/reused registry scope mapping")
            owners.add(owner)
            self.bindings[key] = identity

    def identity(self, scope):
        try:
            return self.bindings[digest(exact_scope(scope))]
        except KeyError as exc:
            raise GateError("scope not explicitly allowlisted") from exc

    def call(self, scope, path, body, *, deadline=None):
        ident = self.identity(scope)
        if path not in self.ALLOWED or any(k in body for k in ("team_id", "agent_id", "user_id", "task_id", "scope")):
            raise GateError("unapproved registry operation or identity override")
        private_clean(body)
        if len(jdump(body).encode()) > 128_000:
            raise GateError("registry request too large")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RegistryError("registry readback deadline exhausted")
            if isinstance(self.transport, HTTPTransport):
                return self.transport(path, {**body, **ident, 'scope_hash':digest(exact_scope(scope))}, timeout=remaining)
        return self.transport(path, {**body, **ident, 'scope_hash':digest(exact_scope(scope))})

    def _head(self, scope, head):
        identity = self.identity(scope)
        if not isinstance(head, dict) or head.get("team_id") != identity["team_id"] or head.get("owner_agent_id") != identity["agent_id"] or head.get("user_id") != identity["user_id"]:
            raise GateError("registry response ownership mismatch")
        if head.get("status") != "active" or not head.get("skill_id") or type(head.get("version")) is not int:
            raise GateError("registry artifact not available")
        manifest = head.get("manifest")
        if not isinstance(manifest, list):
            raise GateError("resource manifest required")
        for resource in manifest:
            if resource.get("path") not in ("sop.json", "SKILL.md") or resource.get("is_executable") is True:
                raise GateError("unexpected or executable registry resource")
        private_clean(head.get("content"))
        return head

    def verify(self, sop, binding, *, deadline=None):
        if binding.get("instance_id") != self.instance or binding.get("service_id") != self.service or binding.get("scope_hash") != digest(exact_scope(sop["scope"])):
            raise GateError("registry binding instance/service/scope mismatch")
        if binding.get("trust_epoch_id") != sop.get("trust_epoch_id"):
            raise GateError("registry binding trust epoch mismatch")
        head = self._head(sop["scope"], self.call(sop["scope"], "/v3/skill/get", {"skill_id": binding["registry_skill_id"],
            "trust_epoch_id":sop['trust_epoch_id'],"expected_version":binding['registry_version'],"expected_status":"active",
            "include_content": True, "include_manifest": True}, deadline=deadline))
        envelope, md = bundle(sop)
        if head["version"] != binding["registry_version"] or head.get("name") != binding["registry_name"] or head.get("content") != md:
            raise GateError("registry head changed, deprecated, or mixed revision")
        if (head.get("metadata") or {}).get("engmem_bundle_hash") != digest(envelope) or (head.get("metadata") or {}).get("lifecycle") != "EXTERNALLY_GATED":
            raise GateError("registry bundle metadata mismatch")
        file = self.call(sop["scope"], "/v3/skill/files/read", {"skill_id": head["skill_id"], "version": head["version"],
            "trust_epoch_id":sop['trust_epoch_id'],"expected_status":"active","path": "sop.json", "encoding": "utf-8"}, deadline=deadline)
        if not isinstance(file, dict) or file.get("is_executable") is True or file.get("encoding", "utf-8") != "utf-8":
            raise GateError("unsafe registry resource")
        private_clean(file.get("content"))
        if file.get("content") != jdump(envelope) or binding["bundle_hash"] != digest(envelope):
            raise GateError("registry resource readback hash mismatch")
        # Immutable named artifacts: no update/patch, so a mixed content/resource
        # generation is never promoted. Read latest head again to fence races.
        final = self._head(sop["scope"], self.call(sop["scope"], "/v3/skill/get", {"skill_id": head["skill_id"],
            "trust_epoch_id":sop['trust_epoch_id'],"expected_version":binding['registry_version'],"expected_status":"active",
            "include_content": True, "include_manifest": True}, deadline=deadline))
        if final != head:
            raise GateError("registry head changed during readback")
        return binding

    def publish(self, sop):
        """One create attempt. Ambiguous failure must be reconciled, never retried."""
        envelope, md = bundle(sop)
        name = "engmem-" + digest(envelope)[:48]
        created = self.call(sop["scope"], "/v3/skill/create", {"name": name, "content": md,
            "resources": [{"path": "sop.json", "content": jdump(envelope), "encoding": "utf-8", "mime_type": "application/json", "is_executable": False}],
            "metadata": {"engmem_bundle_hash": digest(envelope), "engmem_sop_hash": digest(sop), "lifecycle": "EXTERNALLY_GATED"}})
        binding = {"backend": "tencent", "instance_id": self.instance, "service_id": self.service,
                   "trust_epoch_id": sop["trust_epoch_id"],
                   "registry_skill_id": created["skill_id"], "registry_name": name, "registry_version": created["version"],
                   "bundle_hash": digest(envelope), "scope_hash": digest(exact_scope(sop["scope"]))}
        return self.verify(sop, binding)

    def reconcile(self, sop):
        """Explicit read-only recovery after an ambiguous create acknowledgement."""
        envelope, _ = bundle(sop)
        name = "engmem-" + digest(envelope)[:48]
        head = self.call(sop["scope"], "/v3/skill/get-by-name", {"skill_name": name,"trust_epoch_id":sop['trust_epoch_id'],
            "expected_status":"active", "include_content": True, "include_manifest": True})
        binding = {"backend": "tencent", "instance_id": self.instance, "service_id": self.service, "registry_skill_id": head["skill_id"],
                   "trust_epoch_id": sop["trust_epoch_id"],
                   "registry_name": name, "registry_version": head["version"], "bundle_hash": digest(envelope), "scope_hash": digest(exact_scope(sop["scope"]))}
        return self.verify(sop, binding)


class SkillProvider:
    def __init__(self, cfg, canonical, *, ledger=None, registry=None):
        sc = cfg.get("sop", {})
        if not sc.get("enabled"):
            raise GateError("SOP provider disabled")
        if ledger is None:
            path = sc.get("ledger_path")
            if not path:
                raise GateError("explicit independent SOP ledger path required")
            ledger = SkillLedger(path, canonical, policy=Policy(**sc.get("validation_policy", {})), readonly=True)
        if registry is None:
            tc = sc.get("tencent", {})
            for k in ("url", "instance_id", "service_id", "token_file", "bindings"):
                if not tc.get(k):
                    raise GateError("explicit Tencent configuration required:" + k)
            transport = HTTPTransport(tc["url"], C.secret(cfg, tc["token_file"]), tc["service_id"], timeout=tc.get("timeout", .25))
            registry = TencentRegistry(instance_id=tc["instance_id"], service_id=tc["service_id"], bindings=tc["bindings"], transport=transport)
        self.ledger, self.registry, self.canonical = ledger, registry, canonical
        self.deadline = float(sc.get("deadline_seconds", .85))
        self.accepts_owner_scope = sc.get('native_owner_dynamic_scopes') is True
        self.owner_reader = None
        if self.accepts_owner_scope:
            from ..coordinator import configured_owner_reader
            if not cfg.get('trusted_memory_epoch'):
                raise GateError('dynamic SOP scope requires a trusted owner epoch')
            from ..bridge import bound_owner_reads, reuse_verified_snapshots
            self.owner_reader = reuse_verified_snapshots(bound_owner_reads(configured_owner_reader(cfg)))
            from ..coordinator import configured_epoch
            self.owner_epoch = configured_epoch(cfg)
            self.account = cfg['account_id']
            identities = list(self.registry.bindings.values())
            if len(identities) != 1:
                raise GateError('one explicitly authorized skill identity required for owner-derived scopes')
            self.dynamic_identity = dict(identities[0])

    def search(self, scope, query, limit=3, *, session_id=None, directory=None):
        registry = self.registry
        try:registry.identity(scope)
        except GateError:
            if not self.accepts_owner_scope or not session_id or not directory:
                raise
            from ..sources.owner import SUMMARY
            snapshot=self.owner_reader.snapshot(session_id,SUMMARY)
            observation=snapshot.get('scope_observation') or {}
            from ..admission import evaluate
            current=evaluate(snapshot,self.canonical.admission(session_id),scope,trusted_epoch=self.owner_epoch)
            if (snapshot.get('privacy_complete') is not True or snapshot.get('gaps')
                    or current['allowed'] is not True
                    or snapshot.get('native_scope_admission_verified') is not True
                    or observation.get('directory')!=directory or observation.get('scope')!=exact_scope(scope)
                    or exact_scope(scope).get('account_id')!=self.account):
                raise GateError('fresh native owner scope admission required')
            registry=TencentRegistry(instance_id=self.registry.instance,service_id=self.registry.service,
                bindings=[{**self.dynamic_identity,'scope':exact_scope(scope)}],transport=self.registry.transport)
        private_clean(query)
        # SOP names commonly use dashes/underscores while prose queries use spaces.
        def match_terms(text):return terms(text)|terms(text.replace('-',' ').replace('_',' '))
        start, q = time.monotonic(), match_terms(query[:2000])
        ranked = []
        for row in self.ledger.eligible(scope):
            sop = row["sop"]
            score = len(q & match_terms(sop["name"] + " " + sop["trigger"] + " " + jdump(sop["steps"])))
            if score:
                ranked.append((score, row))
        out = []
        for _, row in sorted(ranked, key=lambda x: (-x[0], x[1]["skill_id"]))[:min(max(int(limit), 0), 3)]:
            if time.monotonic() - start >= self.deadline:
                break
            registry.verify(row["sop"], row["binding"], deadline=start + self.deadline)
            fresh = self.ledger.get(row["skill_id"], row["version"])
            if fresh["state"] != "ACTIVE" or fresh["binding"] != row["binding"] or fresh["proof"] != row["proof"]:
                continue
            if self.ledger.validation(fresh, fresh["proof"]["receipts"]) != fresh["proof"]:
                continue
            sop = row["sop"]
            # Every episode member/closure can change the bound episode revision.
            # Expose all dependencies so Bridge fences every owner session before
            # and after retrieval, including independent holdout lineage.
            support_ids = list(dict.fromkeys(sop["source_evidence_ids"] + list(row["proof"]["receipts"])))
            refs = list(support_ids)
            episode_ids=list(dict.fromkeys(sop['source_episode_ids']+list(row['proof'].get('holdout_episodes',{}))))
            for episode_id in episode_ids:
                ep=self.canonical.episode(episode_id)
                if not ep:raise GateError('bound SOP episode unavailable during source expansion')
                refs.extend([*ep['member_ids'],ep['closing_ref']])
            refs=list(dict.fromkeys(refs))
            srcs = [self.canonical.get(eid) for eid in refs]
            if any(not source for source in srcs):raise GateError('bound SOP source unavailable during source expansion')
            item = {**sop, "status": "ACTIVE", "validated": True, "sop_hash": row["sop_hash"], "execution_authority": False,
                    "independent_support_ids": support_ids,
                    "validation_receipts": list(row["proof"]["receipts"]), "validation_scope": "finite_independent_holdout",
                    "holdout_successes": row["proof"]["holdout_successes"], "registry": {k: row["binding"][k] for k in ("instance_id", "registry_skill_id", "registry_version")}}
            out.append((item, srcs))
        return out
