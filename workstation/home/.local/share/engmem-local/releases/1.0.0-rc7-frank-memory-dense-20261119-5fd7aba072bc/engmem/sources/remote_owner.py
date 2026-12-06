"""One local memory bank's pinned remote owner, over its loopback SSH forward.

Raw owner material lives only in memory. The existing owner reader still verifies
journal integrity, lineage, epoch and privacy gaps; this transport admits nothing.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import copy
import ctypes
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

from .owner import HEX, MAX_BODY, SUMMARY, OwnerExportError, OwnerSnapshotReader, digest_bytes, object_bytes


class RemoteACPReader:
    """Official owner-algorithm verdict, bound to this material's exact journal."""
    def __init__(self,reader):self.reader=reader

    def verify_history(self,captures,fingerprint=None):
        if not fingerprint:raise OwnerExportError('remote_acp_fingerprint_required')
        matches=[check for check in self.reader._remote_acp_checks
                 if check.get('entry_fingerprints')==list(fingerprint)]
        if (len(matches)!=1 or matches[0].get('status')!='verified'
                or matches[0].get('captures')!=len(captures)):
            raise OwnerExportError('remote_acp_history_unverified')
        return dict(matches[0])


# Owner refusals whose JSON body names a fact about the session, not about the owner (statuses alone cannot tell them
# apart: Core answers its fixed 32 MiB per-session material budget with the same 503 ServiceUnavailableError it uses
# under load). 2026-10-30: one idle child session over the budget was re-read every ~3 s for six days as
# remote_owner_http_503 (~30k refusals a day, ~250 ms of owner time each). Only these exact codes are taken from a
# body; any other refusal stays remote_owner_http_<status>, so no owner text reaches a reason code.
OWNER_REFUSAL_FACTS = {
    ("/api/experimental/owner/material", 503, "owner_material_byte_budget"): "remote_owner_material_byte_budget",
    ("/api/experimental/owner/material", 409, "owner_material_cursor_mismatch"): "remote_owner_cursor_refused",
    ("/api/experimental/owner/material", 409, "owner_material_generation_changed"): "remote_owner_export_moved",
    ("/api/experimental/owner/material", 409, "owner_material_item_changed"): "remote_owner_export_moved",
}


def refusal_code(path, error):
    """The reason code of an owner HTTP refusal: a known session fact named by its body, else the status alone."""
    code = f"remote_owner_http_{error.code}"
    try:
        body = json.loads(error.read(4096))
    except Exception:
        return code
    message = body.get("message") if isinstance(body, dict) else None
    return OWNER_REFUSAL_FACTS.get((path, error.code, message), code) if isinstance(message, str) else code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise OwnerExportError("remote_owner_redirect_refused")


def identity_key(value):
    try:
        process, database = value["process"], value["database"]
        result = {
            "owner_id": value["owner_id"], "epoch": value["epoch"],
            "host": process["host"], "boot_id": process["boot_id"],
            "pid": process["pid"], "proc_start": process["proc_start"],
            "executable_sha256": process["executable"]["sha256"],
            "database": {key: database[key] for key in ("kind", "path", "dev", "ino", "instance_id")},
            "owner_evidence_epoch": value["owner_evidence_epoch"],
        }
        if (value["schema"] != "opencode-owner-identity/v1"
                or not re.fullmatch(r"owner_[a-f0-9]{64}", result["owner_id"])
                or result["epoch"]["kind"] != "ephemeral-owner"
                or not re.fullmatch(r"ownerepoch_[a-f0-9]{64}", result["epoch"]["id"])
                or not re.fullmatch(r"[a-f0-9]{64}", result["executable_sha256"])
                or type(result["pid"]) is not int or result["pid"] < 1
                or not re.fullmatch(r"[0-9]+", result["proc_start"])):
            raise ValueError()
        return result
    except (KeyError, TypeError, ValueError):
        raise OwnerExportError("remote_owner_identity_invalid") from None


# Export protocol v2: bytes one session's assembled material may reach (rows of every page + journal page + slices).
MAX_ASSEMBLED = 512 * 1024 * 1024
# A rows page or slice answered at another event sequence than the main response: the session moved; the whole
# material is read again, this many times, before the sync gives up for this cycle.
V2_MOVED_RETRIES = 3
SLICE_BYTES = 4 * 1024 * 1024
BODY_CACHE_BYTES = 96 * 1024 * 1024
BODY_CACHE_ITEMS = 8192
KNOWN_DIGESTS = 8192
# Incremental export (protocol v2 `since`): per session, the revision this reader last read in full or by delta — its
# journal head, event sequence and every message row's identity (metadata, bytes, sha256; the bodies stay in the body
# cache). Bounded by sessions; a session is read without `since` again at least every DELTA_REANCHOR_S seconds or after
# DELTA_REANCHOR_COUNT deltas, so a row changed outside the journal cannot stay unnoticed.
# Gap codes of a session mid-change (an ACP compaction between its journaled steps); see coordinator.PENDING_GAPS.
PENDING_SCOPE_GAPS = frozenset({'owner_acp_coverage_intent_unresolved', 'acp_cas_history_not_bound'})
EXPORT_STATES = 64
DELTA_REANCHOR_S = 600
DELTA_REANCHOR_COUNT = 128
# Parsed message rows kept across reads (2026-10-24 recall-cost repair): a warm read of a 3.1 MB session parsed all 556
# rows again, walked them all for privacy material, and the bridge then deep-copied and re-hashed them, about 110 ms per
# MB per recall, so large sessions (9-44 MB) missed the 1.4 s automatic budget. Rows the owner reports unchanged (same
# body sha256 and metadata) now keep their parsed object, so every per-row pass recognises them by identity. Bounded by
# the measured Python object bytes of the rows held (5.6x their raw JSON on the 3.1 MB session) and by count; a session
# whose rows alone would fill the budget is not cached at all (it would only churn the cache), judged from the object/raw
# factor its earlier reads measured (ROW_OBJECT_FACTOR before any). Per reader: the primary serves small sessions, each
# heavy tree its own reader (SessionAffineOwner, at most HEAVY_READERS). 48 MB holds a ~6-20 MB session's parsed objects
# (measured object/raw factor ~2.8x); a larger one (the 44 MB Blender session) does not fit and falls back to the
# existing per-read parse with no regression. Bounded this low because the host runs ~1 GB free (2026-10-24).
ROW_OBJECT_CACHE_BYTES = 48 * 1024 * 1024
ROW_OBJECT_CACHE_ITEMS = 16384
ROW_OBJECT_FACTOR = 4.0
ROW_MEMO_ITEMS = 65536
# What is kept of the rows' digest chains, across sessions (about 400 bytes per row).
PROJECTION_CHAIN_BYTES = 32 * 1024 * 1024
# Material above this is read into a temporary file, not RAM (sqlite's page cache stays at its default). Its directory is private.
SPILL_BYTES = 16 * 1024 * 1024


def private_json(path,maximum=1024*1024):
    """Operator-selected local control files, never a remote source pathname."""
    path=Path(path)
    if not path.is_absolute() or path.parent.resolve(strict=True)!=path.parent:
        raise OwnerExportError('remote_owner_control_canonical_path_required')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as file:
        st=os.fstat(file.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077 or st.st_size>maximum:
            raise OwnerExportError('remote_owner_control_private_file_required')
        raw=file.read(maximum+1)
        if len(raw)>maximum:raise OwnerExportError('remote_owner_control_byte_budget')
        after=os.fstat(file.fileno())
        if (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
            raise OwnerExportError('remote_owner_control_changed_during_read')
    return json.loads(raw),raw


def _load_libcrypto():
    """OpenSSL's SHA-256 with its state in plain bytes, or None: hashlib's state cannot be kept across a restart."""
    for name in ('libcrypto.so.3', 'libcrypto.so.1.1', 'libcrypto.so'):
        try:
            lib = ctypes.CDLL(name)
            lib.SHA256_Init.argtypes = [ctypes.c_void_p]
            lib.SHA256_Update.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
            lib.SHA256_Final.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            context, out = ctypes.create_string_buffer(SHA256_STATE_BYTES), ctypes.create_string_buffer(32)
            lib.SHA256_Init(context)
            lib.SHA256_Update(context, b'abc', 3)
            lib.SHA256_Final(out, context)
            if out.raw == hashlib.sha256(b'abc').digest():
                return lib
        except (OSError, AttributeError):
            continue
    return None


# sizeof(SHA256_CTX): eight 32-bit words, two for the length, sixteen of block, two more; stable across OpenSSL 1.1 and 3.
SHA256_STATE_BYTES = 112
_LIBCRYPTO = _load_libcrypto()


class _Chain:
    """SHA-256 as hashlib gives it, whose state at any point can be written down and taken up again."""
    __slots__ = ('context',)

    def __init__(self, state=None):
        self.context = ctypes.create_string_buffer(SHA256_STATE_BYTES)
        if state is None:
            _LIBCRYPTO.SHA256_Init(self.context)
        else:
            self.context.raw = state

    def update(self, data):
        _LIBCRYPTO.SHA256_Update(self.context, bytes(data), len(data))

    def state(self):
        return self.context.raw

    def hexdigest(self):
        out, context = ctypes.create_string_buffer(32), ctypes.create_string_buffer(self.context.raw, SHA256_STATE_BYTES)
        _LIBCRYPTO.SHA256_Final(out, context)
        return out.raw.hex()


class _ProjectionStream:
    """RemoteOwnerReader.projection_digest over rows taken one at a time: the same digest, and a row's bytes are asked for only
    from the first row that differs from the last read. The chain's state per row is kept with the sealed memo, so that after a
    restart an unchanged session needs no row and a session that grew needs only its new rows (2026-11-06: 234 MB and 13.7 s for an
    unchanged session, after each restart)."""
    _encode = staticmethod(lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode())
    COST = 400

    def __init__(self, reader, sid):
        self.reader, self.sid = reader, sid
        self.cached = reader._projection_chains.get(sid) if _LIBCRYPTO is not None else None
        self.signatures, self.at = [], 0
        self.chain, self.states = None, None
        if self.cached is None:
            self._start(self._new(), [])

    @staticmethod
    def _new():
        if _LIBCRYPTO is None:
            return hashlib.sha256(b'{"messages":[')
        chain = _Chain()
        chain.update(b'{"messages":[')
        return chain

    def _start(self, chain, before):
        self.chain = chain
        self.states = [*before, chain.state()] if _LIBCRYPTO is not None else None

    def add(self, meta, row):
        from .owner import _json_digest
        signature = (_json_digest(meta), self.reader._projection_rows[self.sid][meta['id']])
        index = len(self.signatures)
        self.signatures.append(signature)
        if self.chain is None:
            if index < len(self.cached[0]) and self.cached[0][index] == signature:
                self.at = index + 1
                return
            self._start(_Chain(self.cached[1][index]), list(self.cached[1][:index]))
        if index:
            self.chain.update(b',')
        self.chain.update(self._encode(row()))
        if self.states is not None:
            self.states.append(self.chain.state())
        self.reader.transport_stats['projection_hashed_rows'] = self.reader.transport_stats.get('projection_hashed_rows', 0) + 1

    def hexdigest(self, session):
        reader = self.reader
        if self.chain is None:
            # Every row equals the start of the last read.
            count = len(self.signatures)
            self._start(_Chain(self.cached[1][count]), list(self.cached[1][:count]))
        reader.transport_stats['projection_reused_rows'] = reader.transport_stats.get('projection_reused_rows', 0) + self.at
        if self.states is not None:
            cost = (len(self.signatures) + 1) * self.COST
            reader._projection_chains.pop(self.sid, None)
            while reader._projection_chains and (sum(entry[2] for entry in reader._projection_chains.values()) + cost > PROJECTION_CHAIN_BYTES):
                reader._projection_chains.popitem(last=False)
            if cost <= PROJECTION_CHAIN_BYTES:
                reader._projection_chains[self.sid] = (tuple(self.signatures), self.states, cost)
        self.chain.update(b'],"session":')
        self.chain.update(self._encode(session))
        self.chain.update(b'}')
        return self.chain.hexdigest()


class RemoteOwnerReader(OwnerSnapshotReader):
    remote = True

    def __init__(self, base_url, password, *, expected_identity, epoch=None, timeout=8,
                 max_bytes=MAX_BODY, max_rows=20000, max_journal=20000, max_ancestors=32):
        url = urllib.parse.urlsplit(base_url)
        try:
            loopback = ipaddress.ip_address(url.hostname or "").is_loopback
        except ValueError:
            loopback = False
        if (url.scheme != "http" or not loopback or not url.port or url.path not in ("", "/")
                or url.username or url.password or url.query or url.fragment
                or not isinstance(password, str) or not password or re.search(r"[\x00-\x1f\x7f]", password)):
            raise OwnerExportError("remote_owner_authenticated_loopback_required")
        if not 0 < max_bytes <= MAX_BODY:
            raise OwnerExportError("remote_owner_byte_budget_invalid")
        super().__init__(":memory:", epoch=epoch, max_bytes=max_bytes, max_rows=max_rows,
                         max_journal=max_journal, max_ancestors=max_ancestors)
        # The deployment caller may retain/reload its configuration object.
        # Its later mutation must never rewrite this reader's immutable pin.
        self.expected = copy.deepcopy(identity_key(expected_identity))
        if self.expected["owner_evidence_epoch"] != self.epoch:
            raise OwnerExportError("remote_owner_memory_epoch_mismatch")
        self.owner_id = self.expected["owner_id"]
        self.base, self.timeout = base_url.rstrip("/"), timeout
        self._auth = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self._remote_scopes = []
        self._remote_outputs = {}
        self._remote_output_bindings = {}
        self._remote_acp_checks = []
        self._pages = None
        # Whether this owner's ACP check covers a session's whole journal on a paged export (None: unknown).
        self._acp_paged = None
        # Export protocol v2 (2026-10-20): message rows come in pages at one event sequence, an item larger than one
        # response comes as a stub read in slices. None: not yet known (the first material request finds out; an owner
        # without v2 rejects the field and v1 continues). The material of one session assembled from those responses
        # may be far larger than one response; MAX_ASSEMBLED bounds it.
        self._v2 = None
        # Content only, never a cached scope or admission verdict. Every export still
        # supplies fresh structure, heads, generation and scope checks. The instance
        # is pinned to one owner epoch; restart/continuation clears these bytes.
        self._bodies = OrderedDict()
        self._restored_bodies = {}
        self._projection_rows = {}
        self._projection_digests = OrderedDict()
        self._body_bytes = 0
        self.body_cache_bytes = BODY_CACHE_BYTES
        self.body_cache_items = BODY_CACHE_ITEMS
        self._known_supported = None
        self._output_stubs = False
        self.transport_stats = {'requests': 0, 'bytes': 0, 'body_hits': 0, 'body_misses': 0, 'reused_bytes': 0,
                                'delta_unchanged': 0, 'delta': 0, 'delta_full_required': 0, 'delta_deleted': 0,
                                'delta_fallback': 0, 'exports_evicted': 0}
        self._exports = OrderedDict()
        self._exports_pending = {}
        self._delta_used = {}
        # Whether the owner answers `since` (None: not known yet; an older owner ignores the field).
        self._delta_supported = None
        # Parsed rows by (session, row id): [body sha256, metadata, the row object, its object bytes, privacy material or
        # None]; _row_index maps id(row object) back to its key while the object is held here (see cached_row);
        # _row_factor holds each session's measured object/raw ratio (rows_fit).
        self._row_objects = OrderedDict()
        self._row_index = {}
        self._row_object_bytes = 0
        self._row_totals = {}
        self.row_object_cache_bytes = ROW_OBJECT_CACHE_BYTES
        self.row_object_cache_items = ROW_OBJECT_CACHE_ITEMS
        self.max_assembled_bytes = MAX_ASSEMBLED
        # A lean reader's callers use no parsed rows (capture, delivery). It keeps per row what it verified and judged, by the
        # row's exact bytes (body sha256) and metadata, instead of its parsed or raw row, and takes its largest values as bytes.
        self.lean_rows = False
        self.lean_read = False
        # Unchanged rows of a lean read come as identity only; off for one read that turned out to need their bytes.
        self.rows_by_identity = True
        self.lean_off = False
        self.row_judge = None
        self._row_memos = OrderedDict()
        self._projection_chains = OrderedDict()
        self.acp_reader = RemoteACPReader(self)
        self._remote_lock = threading.RLock()
        self.registry=None
        self.continuation=None

    @classmethod
    def from_registry(cls, registry, **kwargs):
        continuation=kwargs.pop('continuation',None)
        record,_=private_json(registry,65536)
        reader=cls(record['url'],record['password'],**kwargs)
        reader.registry=str(registry);reader.continuation=continuation
        reader._refresh_registration()
        return reader

    def _continue_owner(self,value):
        if not self.continuation:raise OwnerExportError('remote_owner_identity_changed_requalification_required')
        next_key=identity_key(value)
        immutable=lambda key:{'owner_id':key['owner_id'],'host':key['host'],'database':key['database']}
        receipt,_=private_json(self.continuation)
        wanted=next_key;seen={str(self.continuation)}
        for _ in range(16):
            previous=identity_key(receipt.get('previous_owner'))
            current=identity_key(receipt.get('current_owner'))
            if (receipt.get('schema')!='engineering-memory-owner-continuation/v3'
                or receipt.get('status')!='PASS_REMOTE_OWNER_CONTINUATION'
                or receipt.get('stable_owner_id')!=self.owner_id
                or receipt.get('origin')!=self.epoch or current['owner_evidence_epoch']!=self.epoch
                or previous['owner_evidence_epoch']!=self.epoch or current!=wanted
                or immutable(current)!=immutable(self.expected) or immutable(previous)!=immutable(self.expected)):
                raise OwnerExportError('remote_owner_continuation_binding_invalid')
            self._verify_continuation(receipt,previous,current)
            if previous==self.expected:break
            reference=receipt.get('previous') or {};filename=reference.get('path','')
            if filename in seen:raise OwnerExportError('remote_owner_continuation_cycle')
            seen.add(filename)
            receipt,raw=private_json(filename)
            if hashlib.sha256(raw).hexdigest()!=reference.get('sha256'):
                raise OwnerExportError('remote_owner_continuation_history_pin_changed')
            wanted=previous
        else:raise OwnerExportError('remote_owner_continuation_depth')
        # No partially verified chain may change this reader's immutable pin.
        self.expected=copy.deepcopy(next_key)
        self._remote_scopes=[];self._remote_outputs={};self._remote_output_bindings={};self._remote_acp_checks=[]
        with self._cache_lock:self._journal_cache.clear();self._ancestry.clear()
        self._acp_paged=None
        self._clear_bodies()

    def _verify_continuation(self,receipt,previous,current):
        qualification=receipt.get('qualification') or {}
        proof_ref=qualification.get('recovery_owner') or {}
        proof,raw=private_json(proof_ref.get('path',''))
        freeze_ref=qualification.get('source_freeze') or {}
        freeze,freeze_raw=private_json(freeze_ref.get('path',''))
        preservation=proof.get('preservation') or {}
        before,after=preservation.get('journal_before'),preservation.get('journal_after')
        if (hashlib.sha256(raw).hexdigest()!=proof_ref.get('sha256')
                or hashlib.sha256(freeze_raw).hexdigest()!=freeze_ref.get('sha256')
                or proof.get('schema')!='engmem.remote-owner-continuation-qualification/v1'
                or proof.get('status')!='PASS_ACTUAL_REMOTE_OWNER_CONTINUATION'
                or proof.get('origin')!=self.epoch or proof.get('previous_identity')!=previous
                or proof.get('current_identity')!=current or before!=after
                or not isinstance(before,dict) or type(before.get('count')) is not int or before['count']<0
                or not re.fullmatch(r'[a-f0-9]{64}',before.get('sha256',''))
                or freeze.get('schema')!='engmem.remote-reader-source-freeze/v1'):
            raise OwnerExportError('remote_owner_continuation_qualification_invalid')
        sources=freeze.get('sources') or {}
        required=[Path(__file__).resolve(),Path(__file__).with_name('owner.py').resolve()]
        if any(sources.get(str(path))!=hashlib.sha256(path.read_bytes()).hexdigest() for path in required):
            raise OwnerExportError('remote_owner_continuation_source_changed')

    def _refresh_registration(self):
        if not self.registry:return
        record,_=private_json(self.registry,65536)
        if record.get('url','').rstrip('/')!=self.base:
            raise OwnerExportError('remote_owner_registry_endpoint_changed')
        password=record.get('password')
        if not isinstance(password,str) or not password or re.search(r'[\x00-\x1f\x7f]',password):
            raise OwnerExportError('remote_owner_registry_password_invalid')
        if 'schema' in record:
            value=record.get('owner')
            if (record['schema']!='opencode.ssh.owner-registration.v1' or not isinstance(value,dict)
                    or record.get('pid')!=value.get('process',{}).get('pid')
                    or not re.fullmatch(r'[a-f0-9]{64}',record.get('catalogDigest',''))):
                raise OwnerExportError('remote_owner_registration_invalid')
            actual=identity_key(value)
            # The registration is only a locator; a restart of the same armed
            # owner is followed through its fresh authenticated identity.
            if actual!=self.expected and not self._same_armed_owner(actual):self._continue_owner(value)
        self._auth='Basic '+base64.b64encode(('opencode:'+password).encode()).decode()

    def _same_armed_owner(self,key):
        """A restart of this bank's owner: process fields change; owner, host, DB file and memory epoch do not.

        The memory epoch is read by the native from its operator-armed control
        file, so only an owner started with this bank's T0 can present it.
        """
        stable=lambda value:{'owner_id':value['owner_id'],'host':value['host'],'database':value['database'],
            'owner_evidence_epoch':value['owner_evidence_epoch']}
        return self.epoch is not None and key['owner_evidence_epoch']==self.epoch and stable(key)==stable(self.expected)

    def _follow_restart(self,value,key):
        """Re-pin to the restarted owner and refresh the infrastructure registration it is reached through."""
        self.expected=copy.deepcopy(key)
        self._remote_scopes=[];self._remote_outputs={};self._remote_output_bindings={};self._remote_acp_checks=[]
        with self._cache_lock:self._journal_cache.clear();self._ancestry.clear()
        self._acp_paged=None
        self._clear_bodies()
        if not self.registry:return
        record,_=private_json(self.registry,65536)
        if 'schema' not in record or identity_key(record.get('owner'))==key:return
        record={**record,'owner':copy.deepcopy(value),'pid':value['process']['pid'],'updatedAt':int(time.time()*1000)}
        path=Path(self.registry);temporary=path.with_name(path.name+'.restart-'+os.urandom(8).hex())
        with os.fdopen(os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'w') as output:
            json.dump(record,output,ensure_ascii=False)
        os.replace(temporary,path)

    def _request(self, path, body=None, *, timeout=None):
        if path not in ("/api/experimental/owner/identity", "/api/experimental/owner/material", "/api/experimental/owner/code", "/api/experimental/owner/probe"):
            raise OwnerExportError("remote_owner_route_refused")
        cancel = getattr(self, 'cancel', None)
        if cancel is not None and cancel.is_set():
            raise OwnerExportError("remote_owner_cancelled")
        with self._remote_lock:self._refresh_registration()
        raw = None if body is None else json.dumps(body, separators=(",", ":")).encode()
        request = urllib.request.Request(self.base + path, data=raw,
            headers={"Authorization": self._auth, "Content-Type": "application/json", "Accept": "application/json"})
        started = time.monotonic()
        timeout = self.timeout if timeout is None else min(27, timeout)
        if timeout <= 0:
            raise OwnerExportError('remote_owner_read_deadline')
        deadline = started + timeout
        try:
            with self._opener.open(request, timeout=timeout) as response:
                chunks, size = [], 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise OwnerExportError("remote_owner_read_deadline")
                    if cancel is not None and cancel.is_set():
                        raise OwnerExportError("remote_owner_cancelled")
                    socket = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                    if socket is not None:
                        socket.settimeout(remaining)
                    chunk = response.read1(min(65536, self.max_bytes + 1 - size))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise OwnerExportError("remote_owner_response_byte_budget")
                    chunks.append(chunk)
        except OwnerExportError:
            raise
        except urllib.error.HTTPError as error:
            raise OwnerExportError(refusal_code(path, error)) from None
        except (OSError, ValueError):
            raise OwnerExportError("remote_owner_unavailable") from None
        try:
            value = json.loads(b"".join(chunks))
            self.transport_stats['requests'] += 1
            self.transport_stats['bytes'] += size
            from ..recall_trace import current
            trace = current()
            if trace:
                trace.bump('owner_requests')
                trace.bump('owner_response_bytes', size)
            return value, size
        except ValueError:
            raise OwnerExportError("remote_owner_json_invalid") from None

    def _identity(self):
        value, _ = self._request("/api/experimental/owner/identity")
        self._check(value)

    def _check(self,value):
        """Apply the same immutable pin to every owner-bearing response."""
        key = identity_key(value)
        if key == self.expected:
            return
        if self._same_armed_owner(key):
            with self._remote_lock:
                self._follow_restart(value, key)
            return
        raise OwnerExportError("remote_owner_identity_changed_requalification_required")

    def _open(self, session_ids, cursors=None):
        """One page of owner material. ``cursors`` (sid -> (revision, sha256)) ask a paging
        owner for the v2 journal after those verified entries and name the sessions wanted;
        an owner without paging ignores them and exports every journal from its first entry."""
        if not session_ids or not all(re.fullmatch(r"ses_[A-Za-z0-9_-]{1,128}", sid) for sid in session_ids):
            raise OwnerExportError("session_id_invalid")
        self._restored_bodies.clear()
        self._projection_rows.clear()
        self._exports_pending, self._delta_used = {}, {}
        self._identity()
        after = {sid: {"revision": revision, "sha256": sha256 or ""} for sid, (revision, sha256) in (cursors or {}).items()}
        materials, supplements, used, pages = {}, [], 0, {}
        for sid in session_ids:
            body = {"owner_id": self.owner_id, "session_id": sid, **({"journal_after": after} if after else {})}
            value, size = None, 0
            if self._v2 is True:
                try:
                    value, size = self._material_delta(sid, body, after)
                except OwnerExportError as error:
                    # The session moved between the probe and this `since` request, or between its responses (the
                    # owner answers 409 owner_material_generation_changed): the delta says nothing about the session.
                    # The plain read below starts from the owner's current state, and a repeat there becomes
                    # remote_owner_export_moved (transient). 2026-10-24: 321 such 409s in two days escaped here as
                    # remote_owner_http_409, which capture classified as a scope fact and withdrew the session to GAP.
                    if str(error) not in ('remote_owner_http_409', 'remote_owner_export_moved'):
                        raise
                    self.transport_stats['delta_moved'] = self.transport_stats.get('delta_moved', 0) + 1
                    self._delta_used = {}
                    value, size = None, 0
            if value is None:
                value, size = self._material_v2(sid, body) if self._v2 is not False else (None, 0)
            if value is None:
                value, size = self._request("/api/experimental/owner/material", body)
            used += size
            if used > self.max_assembled_bytes:
                raise OwnerExportError("remote_owner_response_byte_budget")
            if (value.get("schema") != "opencode-owner-material/v1" or value.get("session_id") != sid
                    or value.get("consistent") is not True or value.get("privacy_admission_required") is not True
                    or identity_key(value.get("owner")) != self.expected):
                raise OwnerExportError("remote_owner_material_binding_invalid")
            sessions = value.get("sessions")
            supplemental = dict(value.get('supplemental') or {})
            extra = [o for item in (value.get("sessions") or []) for o in item.pop("_v2_full_outputs", [])]
            if extra:
                supplemental["full_outputs"] = [*supplemental.get("full_outputs", []), *extra]
            supplements.append(supplemental)
            if not isinstance(sessions, list) or not sessions or len(sessions) > self.max_ancestors:
                raise OwnerExportError("remote_owner_ancestor_budget")
            selected = False
            for item in sessions:
                if not isinstance(item, dict):
                    raise OwnerExportError("remote_owner_session_invalid")
                key = item.get("session_id")
                if not isinstance(key, str) or not re.fullmatch(r"ses_[A-Za-z0-9_-]{1,128}", key):
                    raise OwnerExportError("remote_owner_session_invalid")
                complete, start = item.get("journal_complete", True), item.get("journal_after_revision", 0)
                if (type(complete) is not bool or type(start) is not int
                        or start not in (0, after.get(key, {}).get("revision", 0))):
                    raise OwnerExportError("remote_owner_journal_page_invalid")
                pages[key] = {"present": True, "complete": complete, "after": start}
                selected |= key == sid
                if key in materials and materials[key] != item:
                    raise OwnerExportError("remote_owner_material_changed_between_probes")
                materials[key] = item
            if not selected:
                raise OwnerExportError("remote_owner_selected_session_missing")
        self._identity()
        self._pages = pages
        db = sqlite3.connect('' if self.lean_read and used > SPILL_BYTES else ":memory:")
        try:
            self._load(db, materials)
            self._load_supplemental(supplements)
            db.commit()
            for item in materials.values():
                self._record_export(item)
            db.execute("PRAGMA query_only=1")
            for item in () if self.lean_read else materials.values():
                sid = item['session_id']
                for row in item.get('message_rows', []):
                    self._remember_body(('row', sid, row['id']), row['data'])
                for entry in item.get('kv', []):
                    if not entry['key'].endswith('/head'):
                        self._remember_body(('kv', sid, entry['key']), entry['value'])
            materials.clear()
            self._restored_bodies.clear()
            return db
        except Exception:
            self._restored_bodies.clear()
            db.close()
            raise

    def _record_export(self, item):
        """The revision this material was read at, kept for `since` once the snapshot made from it succeeds."""
        sid = item['session_id']
        if not self.epoch or item.get('journal_complete') is not True or item.get('session_row') is None:
            return
        head = next((entry['value'] for entry in item.get('kv') or []
                     if entry['key'] == f"owner-evidence/v2/{self.epoch['epoch_id']}/{sid}/head"), None)
        try:
            head = json.loads(head) if head else None
        except ValueError:
            return
        if not isinstance(head, dict) or type(head.get('revision')) is not int or head['revision'] < 1 or not HEX.fullmatch(str(head.get('sha256', ''))):
            return
        digests = self._projection_rows.get(sid) or {}
        rows = OrderedDict()
        for row in item.get('message_rows') or []:
            sha = digests.get(row['id'])
            if sha is None:
                return
            rows[row['id']] = {**{key: row[key] for key in ('id', 'session_id', 'type', 'seq', 'time_created', 'time_updated')},
                               'sha256': sha, 'bytes': row['bytes'] if row.get('data') is None else len(row['data'].encode())}
        carried = self._delta_used.get(sid)
        self._exports_pending[sid] = {'revision': head['revision'], 'sha256': head['sha256'], 'generation': item.get('event_seq'),
                                      'rows': rows, 'anchored': carried['anchored'] if carried else time.monotonic(),
                                      'deltas': carried['deltas'] + 1 if carried else 0}

    def _promote_exports(self):
        for sid, state in self._exports_pending.items():
            self._exports.pop(sid, None)
            while len(self._exports) >= EXPORT_STATES:
                self._exports.popitem(last=False)
                self.transport_stats['exports_evicted'] += 1
            self._exports[sid] = state
        self._exports_pending = {}

    def _material_delta(self, sid, body, after):
        """The material of `sid` assembled from the owner's answer to `since` (protocol v2 incremental export), or
        (None, 0) when the plain read must be made: no revision held for every wanted session, a revision due to be
        re-anchored, an owner without `since`, an answer other than unchanged/delta, or a row body no longer cached.

        Rows the journal entries after the held revision did not change are the rows of that revision (their bodies
        from the body cache, by sha256); the result is checked against the owner's current row count, bytes and
        largest seq. The snapshot then verifies the whole material exactly as a plain read's."""
        if self._delta_supported is False or not after or sid not in after or (self.lean_read and not self.rows_by_identity):
            return None, 0
        states = {}
        for key, cursor in after.items():
            state = self._exports.get(key)
            if (state is None or state['revision'] != cursor['revision'] or state['sha256'] != cursor['sha256']
                    or time.monotonic() - state['anchored'] > DELTA_REANCHOR_S or state['deltas'] >= DELTA_REANCHOR_COUNT):
                return None, 0
            states[key] = state
        since = {key: {'revision': state['revision'], 'sha256': state['sha256'], 'generation': state['generation']}
                 for key, state in states.items()}
        known = {kind: values for kind, values in self._known(sid).items() if kind != 'data'}
        try:
            value, size = self._request("/api/experimental/owner/material",
                                        {**body, "v2": {"rows": "page", "since": since, **({'known': known} if known else {})}})
        except OwnerExportError as error:
            if str(error) == 'remote_owner_http_400':
                self._delta_supported = False
                return None, 0
            raise
        export = value.get('export') or {}
        if export.get('mode') != 'delta':
            # an owner without `since` answered a plain read: it is read the usual way from here on
            self._delta_supported = False
            return None, 0
        self._delta_supported = True
        if identity_key(value.get('owner')) != self.expected:
            raise OwnerExportError('remote_owner_material_binding_invalid')
        overall = export.get('delta')
        if overall not in ('unchanged', 'delta'):
            self.transport_stats['delta_deleted' if overall == 'deleted' else 'delta_full_required'] += 1
            return None, 0
        generation = dict(export.get('generation') or {})
        self._output_stubs = isinstance((value.get('supplemental') or {}).get('full_output_stubs'), list)
        try:
            self._fill_output_stubs(value)
        except OwnerExportError as error:
            if str(error) != 'remote_owner_known_output_missing':
                raise
            self.transport_stats['delta_fallback'] += 1
            return None, 0
        sessions = value.get('sessions') or []
        if sorted(item.get('session_id') for item in sessions) != sorted(states):
            raise OwnerExportError('remote_owner_delta_invalid')
        for item in sessions:
            delta, state = item.pop('delta', None), states[item['session_id']]
            if (not isinstance(delta, dict) or delta.get('state') not in ('unchanged', 'delta')
                    or delta.get('base_revision') != state['revision'] or item.get('journal_after_revision') != state['revision']
                    or item.get('journal_complete') is not True
                    or delta.get('generation') != item.get('event_seq')
                    or (delta['state'] == 'unchanged' and (item.get('message_rows') or delta.get('rows_changed') or delta.get('rows_deleted')))):
                raise OwnerExportError('remote_owner_delta_invalid')
            rows = self._delta_rows(item, delta, state)
            if rows is None:
                self.transport_stats['delta_fallback'] += 1
                return None, 0
            item['message_rows'] = rows
            size += self._fill_stubs(item, body, sid, generation)
            if size > self.max_assembled_bytes:
                raise OwnerExportError("remote_owner_assembled_byte_budget")
            self._delta_used[item['session_id']] = state
        self.transport_stats['delta_unchanged' if overall == 'unchanged' else 'delta'] += 1
        from ..recall_trace import current
        trace = current()
        if trace:
            trace.bump('owner_delta_' + overall)
        return value, size

    def _delta_rows(self, item, delta, state):
        """The session's current rows: the held revision's rows, minus `rows_deleted`, with the changed rows the answer
        carries; None when a held body is no longer cached or the result disagrees with the owner's row statistics."""
        sid = item['session_id']
        changed = item.get('message_rows') or []
        if (sorted(row.get('id') for row in changed) != sorted(delta.get('rows_changed') or [])
                or any(row.get('session_id') != sid for row in changed)
                or set(delta.get('rows_deleted') or []) & set(delta.get('rows_changed') or [])):
            raise OwnerExportError('remote_owner_delta_invalid')
        replaced = {row['id'] for row in changed} | set(delta.get('rows_deleted') or [])
        rows, total = [], 0
        for rid, meta in state['rows'].items():
            if rid in replaced:
                continue
            if self.lean_read:
                if self._row_memo_of(sid, meta) is None:
                    return None
                rows.append({**{k: meta[k] for k in ('id', 'session_id', 'type', 'seq', 'time_created', 'time_updated')},
                             'data': None, 'sha256': meta['sha256'], 'bytes': meta['bytes']})
                total += meta['bytes']
                continue
            key = ('row', sid, rid)
            cached = self._bodies.get(key)
            if cached is None or cached[:2] != (meta['sha256'], meta['bytes']):
                return None
            self._bodies.move_to_end(key)
            rows.append({**{k: meta[k] for k in ('id', 'session_id', 'type', 'seq', 'time_created', 'time_updated')},
                         'data': self._restore_body(key, cached)})
            total += meta['bytes']
        for row in changed:
            stub = row.get('data_stub')
            total += stub['bytes'] if isinstance(stub, dict) and type(stub.get('bytes')) is int else len(str(row.get('data', '')).encode())
            rows.append(row)
        rows.sort(key=lambda row: (row['seq'], row['id']))
        stats = delta.get('rows') or {}
        if (len(rows) != stats.get('count') or total != stats.get('bytes')
                or (rows[-1]['seq'] if rows else None) != stats.get('max_seq')
                or len({row['seq'] for row in rows}) != len(rows)):
            return None
        return rows

    def _material_v2(self, sid, body):
        """One session's material by export protocol v2, assembled into the v1 shape; (None, 0) when the owner has no v2."""
        for attempt in range(V2_MOVED_RETRIES + 1):
            try:
                known = self._known(sid)
                value, size = self._request("/api/experimental/owner/material", {**body, "v2": {"rows": "page", **({'known': known} if known else {})}})
            except OwnerExportError as error:
                if known and str(error) == 'remote_owner_http_400':
                    # A v2 owner predating known must keep paging, rather than
                    # fall back to the oversized v1 response.
                    self._known_supported = False
                    continue
                if self._v2 is None and str(error) == "remote_owner_http_400":
                    self._v2 = False  # this owner knows no v2 field: v1 from here on
                    return None, 0
                raise
            if "export" not in value:
                # an owner without v2 ignores the field and answers this very request in v1: that answer is the material
                self._v2 = False
                return value, size
            self._v2 = True
            if identity_key(value.get('owner')) != self.expected:
                raise OwnerExportError('remote_owner_material_binding_invalid')
            generation = {k: v for k, v in (value["export"].get("generation") or {}).items()}
            self._output_stubs = isinstance((value.get('supplemental') or {}).get('full_output_stubs'), list)
            try:
                self._fill_output_stubs(value)
                for item in value.get("sessions") or []:
                    # Rows are checked against the journal's end: a page that does not reach it needs none, and a long
                    # session used to read all its rows again for every page of its journal.
                    if item.get('journal_complete', True):
                        size += self._fill_rows(item, body, generation)
                    size += self._fill_stubs(item, body, sid, generation)
                    if size > self.max_assembled_bytes:
                        raise OwnerExportError("remote_owner_assembled_byte_budget")
                return value, size
            except OwnerExportError as error:
                if str(error) == 'remote_owner_known_output_missing' and attempt < V2_MOVED_RETRIES:
                    for key in [key for key in self._bodies if key[0] == 'output']:
                        self._body_bytes -= self._bodies.pop(key)[3]
                    continue
                if str(error) not in ("remote_owner_http_409", "remote_owner_export_moved") or attempt == V2_MOVED_RETRIES:
                    raise OwnerExportError("remote_owner_export_moved") if str(error) == "remote_owner_http_409" else error
                # the session moved between responses: read it again, whole
        raise OwnerExportError("remote_owner_export_moved")

    def _fill_rows(self, item, body, generation):
        """Message rows of one session, page by page, all at the main response's event sequence."""
        page = item.get("rows_page")
        if not page:
            return 0
        size, rows = 0, []
        cursor, sid = page.get("next"), item["session_id"]
        pages = 0
        while cursor:
            known = self._known(sid)
            value, n = self._request("/api/experimental/owner/material",
                                     {"owner_id": body["owner_id"], "session_id": body["session_id"],
                                      "v2": {"rows_after": {sid: cursor}, "generation": {sid: generation.get(sid)},
                                             **({'known': known} if known else {})}})
            size += n
            if value.get("export", {}).get("mode") != "rows" or identity_key(value.get("owner")) != self.expected:
                raise OwnerExportError("remote_owner_material_binding_invalid")
            self._fill_output_stubs(value)
            sessions = [s for s in value.get("sessions") or [] if s.get("session_id") == sid]
            if len(sessions) != 1 or not isinstance(sessions[0].get("message_rows"), list):
                raise OwnerExportError("remote_owner_rows_page_invalid")
            got = sessions[0]["message_rows"]
            if not got and sessions[0].get("rows_page", {}).get("next"):
                raise OwnerExportError("remote_owner_rows_page_invalid")
            rows.extend(got)
            for output in (value.get("supplemental") or {}).get("full_outputs", []):
                item.setdefault("_v2_full_outputs", []).append(output)
            cursor = sessions[0].get("rows_page", {}).get("next")
            pages += 1
            if pages > 4096 or len(rows) > self.max_rows:
                raise OwnerExportError("remote_owner_message_budget_or_binding")
        if len(rows) != page.get("total_rows"):
            raise OwnerExportError("remote_owner_rows_page_invalid")
        item["message_rows"] = rows
        return size

    def _fill_stubs(self, item, body, sid, generation=None):
        """Oversize rows and KV values of one session, read in slices and verified against their stubs."""
        size = 0
        for row in item.get("message_rows") or []:
            stub = row.pop("data_stub", None)
            if stub and self.lean_read and self.rows_by_identity and self._row_memo_of(item["session_id"], {**row, 'sha256': stub.get('sha256'), 'bytes': stub.get('bytes')}) is not None:
                row.update(data=None, sha256=stub['sha256'], bytes=stub['bytes'])
            elif stub:
                row["data"], n = self._body_or_slices("row", item["session_id"], row["id"], stub, body, generation); size += n
        for entry in item.get("kv") or []:
            stub = entry.pop("value_stub", None)
            if stub:
                entry["value"], n = self._body_or_slices("kv", item["session_id"], entry["key"], stub, body, generation); size += n
        return size

    def forget_idle(self, seconds=None):
        """As a reader does, and the bodies of the sessions that left: a body is a cache a later read checks by hash, and one it misses it reads again. With no fold left
        all that was parsed for them goes too. Never waits for a read in progress."""
        super().forget_idle(*([] if seconds is None else [seconds]))
        # Under a bridge the lock is a recall's, which only waits; its own lock is what can be tried.
        lock = getattr(self._remote_lock, 'lock', self._remote_lock)
        if not lock.acquire(blocking=False):
            return
        try:
            if not self._journal_cache:
                self._clear_bodies()
                return
            for key in [key for key in self._bodies if key[0] != 'output' and key[1] not in self._journal_cache]:
                self._body_bytes -= self._bodies.pop(key)[3]
                self._restored_bodies.pop(key, None)
        finally:
            lock.release()

    def _clear_bodies(self):
        self._bodies.clear()
        self._restored_bodies.clear()
        self._projection_rows.clear()
        self._projection_digests.clear()
        self._body_bytes = 0
        self._row_objects.clear()
        self._row_index.clear()
        self._row_totals.clear()
        self._row_object_bytes = 0
        self._verified_outputs.clear()
        self._known_supported = None
        self._output_stubs = False
        # Held revisions belong to the owner process they were read from: a restart reads every session in full once.
        self._exports.clear()
        self._exports_pending = {}
        self._delta_supported = None

    # ------------------------------------------------------------- parsed rows
    _ROW_META = ('id', 'session_id', 'type', 'seq', 'time_created', 'time_updated')

    def projection_stream(self, sid):
        return _ProjectionStream(self, sid)

    def _row_memo_of(self, sid, row):
        """What this reader verified of these exact row bytes and metadata, or None. ``row`` carries sha256 and bytes."""
        memo = self._row_memos.get((sid, row['id']))
        if memo is None or memo[0] != row.get('sha256') or memo[1] != row.get('bytes') or memo[2] != tuple(row.get(field) for field in self._ROW_META):
            return None
        return memo

    def row_memo(self, sid, meta):
        """(digest, verdict, recovered, excluded) of the row just loaded, if this reader has judged its exact bytes."""
        sha = (self._projection_rows.get(sid) or {}).get(meta['id'])
        memo = self._row_memos.get((sid, meta['id']))
        if memo is None or memo[0] != sha or memo[2] != tuple(meta.get(field) for field in self._ROW_META):
            return None
        self._row_memos.move_to_end((sid, meta['id']))
        return memo[3:]

    def remember_row_memo(self, sid, meta, raw_bytes, digest, verdict, excluded, asked, clean):
        """A walk may be replayed only if it left no gap; ``asked``: what it asked of the reader's outputs, asked again each read."""
        if not clean:
            self._row_memos.pop((sid, meta['id']), None)
            return
        sha = self._projection_rows[sid][meta['id']]
        self._row_memos.pop((sid, meta['id']), None)
        self._row_memos[(sid, meta['id'])] = (sha, raw_bytes, tuple(meta.get(field) for field in self._ROW_META), digest, verdict, list(excluded), list(asked))
        while len(self._row_memos) > ROW_MEMO_ITEMS:
            self._row_memos.popitem(last=False)

    def row_memos_of(self, sessions):
        """What restore_row_memos needs for these sessions after a restart."""
        wanted = set(sessions)
        return {'memos': {key: value for key, value in self._row_memos.items() if key[0] in wanted},
                'chains': {sid: self._projection_chains[sid] for sid in wanted if sid in self._projection_chains}}

    def restore_row_memos(self, kept):
        for key, value in (kept.get('memos') or {}).items():
            self._row_memos.setdefault(key, value)
        for sid, chain in (kept.get('chains') or {}).items():
            self._projection_chains.setdefault(sid, chain)

    def rows_fit(self, sid, raw_bytes):
        """Whether a session's rows may use the parsed-row cache: not when they alone would fill it, judged by the
        object/raw factor of the rows of this session held now (ROW_OBJECT_FACTOR before any is held)."""
        objects, raw = self._row_totals.get(sid, (0, 0))
        factor = objects / raw if raw else ROW_OBJECT_FACTOR
        return raw_bytes * factor <= self.row_object_cache_bytes * 0.9

    def cached_row(self, sid, meta, raw):
        """The message row object for (sid, meta['id']) with its parsed ``data``: the object of the last read when the
        body sha256 (as _load recorded it) and the row metadata are unchanged, else a fresh parse that replaces it."""
        rid = meta['id']
        sha = (self._projection_rows.get(sid) or {}).get(rid) or hashlib.sha256(raw.encode()).hexdigest()
        ident = tuple(meta.get(field) for field in self._ROW_META)
        key = (sid, rid)
        entry = self._row_objects.get(key)
        if entry is not None and entry[0] == sha and entry[1] == ident:
            self._row_objects.move_to_end(key)
            return entry[2]
        row = {**{field: meta.get(field) for field in self._ROW_META}, 'data': json.loads(raw)}
        size = object_bytes(row)  # measured once per row object: the cache is bounded by what the rows really occupy
        if entry is not None:
            self._forget_row(key)
        if size > self.row_object_cache_bytes or self.row_object_cache_items <= 0:
            return row
        while self._row_objects and (self._row_object_bytes + size > self.row_object_cache_bytes
                                     or len(self._row_objects) >= self.row_object_cache_items):
            self._forget_row(next(iter(self._row_objects)))
        self._row_objects[key] = [sha, ident, row, size, None, len(raw), None]
        self._row_index[id(row)] = key
        self._row_object_bytes += size
        totals = self._row_totals.setdefault(sid, [0, 0])
        totals[0] += size; totals[1] += len(raw)
        return row

    def row_object_bytes(self, row):
        """The measured Python object size of a cached row (bridge._snapshot_estimate), else None."""
        _, entry = self._row_entry(row)
        return None if entry is None else entry[3]

    def _forget_row(self, key):
        entry = self._row_objects.pop(key, None)
        if entry is not None:
            self._row_index.pop(id(entry[2]), None)
            self._row_object_bytes -= entry[3]
            totals = self._row_totals.get(key[0])
            if totals is not None:
                totals[0] -= entry[3]; totals[1] -= entry[5]
                if totals[1] <= 0:
                    self._row_totals.pop(key[0], None)

    def _row_entry(self, row):
        key = self._row_index.get(id(row))
        entry = self._row_objects.get(key) if key is not None else None
        return (key, entry) if entry is not None and entry[2] is row else (None, None)

    def row_identity(self, row, sid=None):
        """What identifies a cached row object's bytes: (session, row id, body sha256, metadata), or None for any other
        object. A privacy verdict for the row is a function of exactly these, so a judge may memoize by them instead
        of serializing and hashing the row again."""
        key, entry = self._row_entry(row)
        return None if entry is None else (key[0], key[1], entry[0], list(entry[1]))

    def row_digest(self, row):
        """A fold's digest of a row, kept with a cached row object (``==`` used to walk every row of a session on every read)."""
        from .owner import _row_digest
        _, entry = self._row_entry(row)
        if entry is None:
            return _row_digest(row)
        if entry[6] is None:
            entry[6] = _row_digest(row)
        return entry[6]

    def row_privacy(self, row):
        """The (recovered items, exclusions) the privacy-material walk produced for this row object before, or None."""
        _, entry = self._row_entry(row)
        return None if entry is None else entry[4]

    def remember_row_privacy(self, row, recovered, excluded):
        _, entry = self._row_entry(row)
        if entry is not None:
            entry[4] = (list(recovered), list(excluded))

    def _remember_body(self, key, raw):
        existing = self._bodies.get(key)
        if existing is not None and (existing[2] is raw or self._restored_bodies.get(key) is raw):
            self._bodies.move_to_end(key)
            return
        encoded = raw.encode('utf8') if isinstance(raw, str) else raw
        sha = hashlib.sha256(encoded).hexdigest()
        if existing is not None and existing[:2] == (sha, len(encoded)):
            self._bodies.move_to_end(key)
            return
        old = self._bodies.pop(key, None)
        if old:
            self._body_bytes -= old[3]
        packed = zlib.compress(encoded, level=1) if len(encoded) >= 65536 else b''
        compressed = bool(packed) and sys.getsizeof(packed) < sys.getsizeof(raw) * 0.8
        stored = packed if compressed else raw
        codec = ('text' if isinstance(raw, str) else 'bytes') if compressed else None
        cost = sys.getsizeof(stored) + 512
        if cost > self.body_cache_bytes or self.body_cache_items <= 0:
            return
        while self._bodies and (self._body_bytes + cost > self.body_cache_bytes or len(self._bodies) >= self.body_cache_items):
            # Folded historical journal bodies must not evict current message
            # rows, which every projection needs again on the next turn.
            victim = next((k for k in self._bodies if k[0] == 'kv'), None)
            if victim is None and key[0] == 'kv':
                return
            victim = victim if victim is not None else next(iter(self._bodies))
            evicted = self._bodies.pop(victim)
            self._body_bytes -= evicted[3]
        self._bodies[key] = (sha, len(encoded), stored, cost, codec)
        self._body_bytes += cost

    def _known(self, sid):
        if self._known_supported is False:
            return {}
        result = {'data': [], 'kv': [], 'outputs': []}
        if self.lean_read and self.rows_by_identity:
            for session in (sid, *self._ancestry.get(sid, ())):
                result['data'].extend(memo[0] for (owner, _), memo in reversed(self._row_memos.items()) if owner == session)
            result['data'] = result['data'][:KNOWN_DIGESTS // 2]
        for (kind, session, _), cached in reversed(self._bodies.items()):
            if kind == 'output' and self._output_stubs:
                result['outputs'].append(cached[0])
            elif session in (sid, *self._ancestry.get(sid, ())) and kind in ('row', 'kv'):
                result['data' if kind == 'row' else 'kv'].append(cached[0])
            if sum(map(len, result.values())) >= KNOWN_DIGESTS:
                break
        return {kind: list(dict.fromkeys(values)) for kind, values in result.items() if values}

    def _fill_output_stubs(self, value):
        supplemental = value.get('supplemental') or {}
        for entry in supplemental.pop('full_output_stubs', []):
            try:
                binding = tuple(entry.get(field) for field in ('session_id', 'shell_id', 'project_id'))
                key = ('output', entry['path'], (entry['sha256'], entry['bytes'], binding))
                cached = self._bodies.get(key)
                if cached is None or cached[:2] != (entry['sha256'], entry['bytes']):
                    raise OwnerExportError('remote_owner_known_output_missing')
                self._bodies.move_to_end(key)
                self.transport_stats['body_hits'] += 1
                self.transport_stats['reused_bytes'] += entry['bytes']
                raw = self._restore_body(key, cached)
                supplemental.setdefault('full_outputs', []).append({**entry, 'content_base64': base64.b64encode(raw).decode()})
            except (KeyError, TypeError):
                raise OwnerExportError('remote_full_output_binding_invalid') from None

    def _body_or_slices(self, kind, sid, ident, stub, body, generation=None):
        if (not isinstance(stub, dict) or type(stub.get('bytes')) is not int or stub['bytes'] < 0
                or not HEX.fullmatch(str(stub.get('sha256', '')))):
            raise OwnerExportError('remote_owner_stub_invalid')
        key = (kind, sid, ident)
        cached = self._bodies.get(key)
        if cached and cached[:2] == (stub['sha256'], stub['bytes']):
            self._bodies.move_to_end(key)
            self.transport_stats['body_hits'] += 1
            self.transport_stats['reused_bytes'] += stub['bytes']
            from ..recall_trace import current
            trace = current()
            if trace:
                trace.bump('owner_body_cache_hits')
                trace.bump('owner_reused_bytes', stub['bytes'])
            # Reused raw bytes still count against the assembled-material bound.
            return self._restore_body(key, cached), stub['bytes']
        self.transport_stats['body_misses'] += 1
        return self._slices(kind, sid, ident, stub, body, generation)

    def _restore_body(self, key, cached):
        raw = zlib.decompress(cached[2]) if cached[4] else cached[2]
        if cached[4] == 'text':
            raw = raw.decode('utf8')
        self._restored_bodies[key] = raw
        return raw

    def _slices(self, kind, session_id, ident, stub, body, generation=None):
        if not isinstance(stub, dict) or type(stub.get("bytes")) is not int or not HEX.fullmatch(str(stub.get("sha256", ""))):
            raise OwnerExportError("remote_owner_stub_invalid")
        if stub["bytes"] > self.max_assembled_bytes:
            raise OwnerExportError("remote_owner_assembled_byte_budget")
        parts, offset, size = [], 0, 0
        while offset < stub["bytes"]:
            value, n = self._request("/api/experimental/owner/material",
                                     {"owner_id": body["owner_id"], "session_id": body["session_id"],
                                      "v2": {"slice": {"kind": kind, "session_id": session_id, "id": ident, "sha256": stub["sha256"],
                                                       "offset": offset, "length": min(SLICE_BYTES, stub["bytes"] - offset)},
                                             **({'generation': generation} if generation else {})}})
            size += n
            part = value.get("slice") or {}
            if (identity_key(value.get("owner")) != self.expected or part.get("kind") != kind or part.get("id") != ident
                    or part.get("offset") != offset or type(part.get("length")) is not int or part["length"] <= 0
                    or not isinstance(part.get("content"), str) or part.get("bytes_total") != stub["bytes"]):
                raise OwnerExportError("remote_owner_slice_invalid")
            parts.append(part["content"].encode())
            offset += part["length"]
        whole = b"".join(parts)
        parts.clear()
        if len(whole) != stub["bytes"] or hashlib.sha256(whole).hexdigest() != stub["sha256"]:
            raise OwnerExportError("remote_owner_slice_integrity")
        return (whole if self.lean_read else whole.decode()), size

    def _load(self, db, materials):
        self._projection_rows = {}
        columns = None
        for item in materials.values():
            if item.get("session_row") is not None:
                row = item["session_row"]
                if not isinstance(row, dict):
                    raise OwnerExportError("remote_owner_session_row_invalid")
                native_columns = set(row)
                if columns is not None and columns != native_columns:
                    raise OwnerExportError("remote_owner_session_columns_inconsistent")
                columns = native_columns
        # A deleted-only export still needs a table for the existing reader's
        # point queries. Live rows retain their exact native column set: adding
        # synthetic null columns changes their projection watermark.
        if columns is None:
            columns = {"id", "directory", "parent_id", "fork_session_id", "metadata", "time_updated"}
        if any(not re.fullmatch(r"[a-z_][a-z0-9_]{0,80}", key) for key in columns) or len(columns) > 128:
            raise OwnerExportError("remote_owner_session_columns_invalid")
        columns = sorted(columns)
        db.execute("CREATE TABLE session_v2 (" + ",".join('"' + key + '"' for key in columns) + ")")
        db.executescript("CREATE TABLE session_message(id TEXT PRIMARY KEY,session_id TEXT,type TEXT,seq INTEGER,time_created INTEGER,time_updated INTEGER,data TEXT); CREATE TABLE event_sequence(aggregate_id TEXT PRIMARY KEY,seq INTEGER); CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT);")
        self._remote_scopes = []
        rows, journals = 0, 0
        for sid, item in materials.items():
            row = item.get("session_row")
            if row is not None:
                if row.get("id") != sid or any(type(value) not in (str, int, float, type(None)) for value in row.values()):
                    raise OwnerExportError("remote_owner_session_row_invalid")
                db.execute("INSERT INTO session_v2 VALUES(" + ",".join("?" for _ in columns) + ")", [row.get(key) for key in columns])
            sequence = item.get("event_seq")
            if sequence is not None:
                if type(sequence) is not int:
                    raise OwnerExportError("remote_owner_sequence_invalid")
                db.execute("INSERT INTO event_sequence VALUES(?,?)", (sid, sequence))
            for row in item.get("message_rows", []):
                rows += 1
                identity = self.lean_read and row.get("data") is None and isinstance(row.get("sha256"), str)
                if rows > self.max_rows or row.get("session_id") != sid or not (identity or isinstance(row.get("data"), (bytes, str) if self.lean_read else str)):
                    raise OwnerExportError("remote_owner_message_budget_or_binding")
                # CAST: bytes stay this text's exact UTF-8 in the table, and no wider Python string is made of them.
                db.execute("INSERT INTO session_message VALUES(?,?,?,?,?,?,CAST(? AS TEXT))", [row[key] for key in ("id", "session_id", "type", "seq", "time_created", "time_updated", "data")])
                if identity:
                    self._projection_rows.setdefault(sid, {})[row['id']] = row['sha256']
                    continue
                if self.lean_read:
                    encoded = row['data'] if isinstance(row['data'], bytes) else row['data'].encode()
                    row.update(sha256=hashlib.sha256(encoded).hexdigest(), bytes=len(encoded), data=None)
                    self._projection_rows.setdefault(sid, {})[row['id']] = row['sha256']
                    del encoded
                    continue
                key = ('row', sid, row['id'])
                cached = self._bodies.get(key)
                sha = (cached[0] if cached and (self._restored_bodies.get(key) is row['data'] or cached[2] is row['data'])
                       else hashlib.sha256(row['data'].encode()).hexdigest())
                self._projection_rows.setdefault(sid, {})[row['id']] = sha
            kv = {}
            prefixes = [f"owner-evidence/v1/{sid}/"]
            if self.epoch:
                prefixes.append(f"owner-evidence/v2/{self.epoch['epoch_id']}/{sid}/")
            directory=(item.get('session_row') or {}).get('directory')
            if not isinstance(directory,str):
                for candidate in item.get('kv',[]):
                    if candidate.get('key') in [prefix+'head' for prefix in prefixes]:
                        directory=(json.loads(candidate['value']).get('scope_observation') or {}).get('directory')
                        if isinstance(directory,str):break
            scope_prefix=None
            if self.epoch and isinstance(directory,str):
                scope_prefix=f"owner-scope/v1/{self.epoch['epoch_id']}/{hashlib.sha256(directory.encode()).hexdigest()}/"
            for entry in item.get("kv", []):
                key, raw = entry["key"], entry["value"]
                allowed = key == "session-frames/" + sid or any(
                    key == prefix + "head" or re.fullmatch(re.escape(prefix) + r"entry/[0-9]+", key) for prefix in prefixes)
                if scope_prefix:
                    allowed=allowed or key==scope_prefix+'head' or bool(re.fullmatch(re.escape(scope_prefix)+r'entry/[0-9]{16}',key))
                if not allowed or not isinstance(raw, (bytes, str) if self.lean_read else str) or key in kv:
                    raise OwnerExportError("remote_owner_kv_binding_invalid")
                journals += "/entry/" in key
                if journals > self.max_journal:
                    raise OwnerExportError("remote_owner_journal_budget")
                # Only a head is read back from here. A journal entry stays in the table alone: holding it here too was a second
                # full copy of every page, and its text can be four times its bytes.
                kv[key] = raw if key.endswith('/head') or not self.lean_read else None
                existing=db.execute('SELECT value FROM kv WHERE key=?',(key,)).fetchone()
                if existing:
                    same=existing[0]==(raw.decode() if isinstance(raw,bytes) else raw)
                    if not same:raise OwnerExportError('remote_owner_shared_scope_revision_changed')
                else:db.execute("INSERT INTO kv VALUES(?,CAST(? AS TEXT))", (key, raw))
                if self.lean_read:
                    entry['value'] = raw if key.endswith('/head') else None
            for check in item.get("scope_checks", []):
                raw = kv.get(check.get("head_key"))
                if (raw is None or not check["head_key"].endswith("/head")
                        or hashlib.sha256(raw.encode()).hexdigest() != check.get("value_sha256")
                        or type(check.get("current")) is not bool):
                    raise OwnerExportError("remote_owner_scope_binding_invalid")
                self._remote_scopes.append((copy.deepcopy(json.loads(raw).get("scope_observation")), check["current"]))

    def _page_of(self, sid):
        return (self._pages or {}).get(sid, {"present": False, "complete": False})

    def projection_digest(self, session, rows):
        # This is the exact full JSON SHA, with only deterministic hash prefixes
        # retained. Session metadata and changed/inserted/deleted/reordered rows
        # are still hashed anew. No scope, admission or privacy result lives here.
        from .owner import _json_digest
        sid = session.get('id') if isinstance(session, dict) else None
        digests = self._projection_rows.get(sid, {})
        if not sid or len(rows) > 8192 or any(row['id'] not in digests for row in rows):
            return _json_digest({'session': session, 'messages': rows})
        encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
        signatures = tuple((_json_digest({k: v for k, v in row.items() if k != 'data'}), digests[row['id']]) for row in rows)
        cached = self._projection_digests.get(sid)
        common = 0
        if cached is not None:
            while common < min(len(signatures), len(cached[0])) and signatures[common] == cached[0][common]:
                common += 1
            states = cached[1][:common + 1]
            state = states[-1].copy()
        else:
            state = hashlib.sha256(b'{"messages":[')
            states = [state.copy()]
        for index in range(common, len(rows)):
            if index:
                state.update(b',')
            state.update(encode(rows[index]))
            states.append(state.copy())
        self.transport_stats['projection_reused_rows'] = self.transport_stats.get('projection_reused_rows', 0) + common
        self.transport_stats['projection_hashed_rows'] = self.transport_stats.get('projection_hashed_rows', 0) + len(rows) - common
        cost = (len(rows) + 1) * 1024  # signatures + Python/OpenSSL SHA contexts, conservatively bounded
        self._projection_digests.pop(sid, None)
        while self._projection_digests and (len(self._projection_digests) >= 64 or
                sum(entry[2] for entry in self._projection_digests.values()) + cost > 8 * 1024 * 1024):
            self._projection_digests.popitem(last=False)
        if cost <= 8 * 1024 * 1024:
            self._projection_digests[sid] = (signatures, states, cost)
        state.update(b'],"session":')
        state.update(encode(session))
        state.update(b'}')
        return state.hexdigest()

    def scope_current(self, observed):
        matches = [current for observation, current in self._remote_scopes if observation == observed]
        return bool(matches) and all(matches)

    def _load_supplemental(self,supplements):
        outputs,bindings,checks={},{},[]
        used=0
        for supplemental in supplements:
            for entry in supplemental.get('full_outputs',[]):
                try:
                    raw=base64.b64decode(entry['content_base64'],validate=True)
                    if (type(entry['bytes']) is not int or len(raw)!=entry['bytes']
                            or hashlib.sha256(raw).hexdigest()!=entry['sha256']
                            or not isinstance(entry['path'],str)):
                        raise ValueError()
                    used+=len(raw)
                    if used>self.max_bytes:raise ValueError()
                    key=(entry['path'],entry['sha256'],entry['bytes'])
                    if key in outputs and outputs[key]!=raw:raise ValueError()
                    outputs[key]=raw
                    if any(field in entry for field in ('session_id','shell_id','project_id')):
                        binding={field:entry[field] for field in ('session_id','shell_id','project_id')}
                        if (not re.fullmatch(r'ses_[A-Za-z0-9_-]+',binding['session_id'])
                                or not re.fullmatch(r'sh_[A-Za-z0-9]+',binding['shell_id'])
                                or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}',binding['project_id'])
                                or not entry['path'].endswith('/shell/'+binding['project_id']+'/'+binding['shell_id']+'.out')):
                            raise ValueError()
                        if key in bindings and bindings[key]!=binding:raise ValueError()
                        bindings[key]=binding
                    cache_binding = tuple(entry.get(field) for field in ('session_id', 'shell_id', 'project_id'))
                    self._remember_body(('output', entry['path'], (entry['sha256'], entry['bytes'], cache_binding)), raw)
                except (KeyError,TypeError,ValueError):raise OwnerExportError('remote_full_output_binding_invalid') from None
            for check in supplemental.get('acp_history_checks',[]):
                if check not in checks:checks.append(copy.deepcopy(check))
        self._remote_outputs,self._remote_output_bindings,self._remote_acp_checks=outputs,bindings,checks

    def recover_full_output(self,metadata):
        receipt=metadata.get('outputReceipt') or {}
        if not isinstance(receipt,dict) or receipt.get('version')!=1:raise OwnerExportError('remote_full_output_receipt_invalid')
        key=(metadata.get('outputPath'),receipt.get('sha256'),receipt.get('bytes'))
        if 'shell_id' in receipt and self._remote_output_bindings.get(key)!={field:receipt.get(field) for field in ('session_id','shell_id','project_id')}:
            raise OwnerExportError('remote_shell_output_binding_invalid')
        raw=self._remote_outputs.get(key)
        if raw is None:raise OwnerExportError('remote_full_output_unavailable')
        return {'kind':'native_full_output','sha256':key[1],'bytes':key[2],'content_bytes':raw,
                'independent_evidence':False,'privacy_admission_required':True}

    def scope_for(self, account_id, directory, session_id):
        return self.scope_snapshot(account_id, directory, session_id)[0]

    def scope_snapshot(self, account_id, directory, session_id):
        """Return scope and its exact fresh snapshot for one admission decision.

        Derive scope only from one fresh, fully verified remote journal.

        A current head alone cannot attest historical privacy or lineage. A
        terminal deletion still has an attested last_session and must reach
        the coordinator's withdrawal path. No local path resolver is called.
        """
        from ..scope import FIELDS, Scope
        with self._remote_lock:
            value = self.snapshot(session_id, SUMMARY)
            observed = value.get("scope_observation") or {}
            fields = observed.get("scope")
            native = value.get("session") or value.get("last_session") or {}
            if (value.get("session_id") != session_id or value.get("owner_id") != self.owner_id
                    or value.get("epoch") != self.epoch or self.epoch is None
                    or value.get("consistent") is not True or value.get("privacy_complete") is not True
                    or value.get("gaps") or value.get("trust_state") != "TRUSTED_POST_T0"
                    or observed.get("status") != "ATTESTED" or not self.scope_current(observed)
                    or native.get("id") != session_id or native.get("directory") != directory
                    or observed.get("directory") != directory
                    or not isinstance(fields, dict) or set(fields) != set(FIELDS)
                    or fields.get("account_id") != account_id):
                # when privacy alone blocks and every gap names the projection, say so:
                # the coordinator admits it as an explicit PROJECTION_* state (.21)
                gaps = value.get("gaps") or []
                others = (value.get("session_id") != session_id or value.get("owner_id") != self.owner_id
                          or value.get("epoch") != self.epoch or self.epoch is None
                          or value.get("consistent") is not True or value.get("trust_state") != "TRUSTED_POST_T0"
                          or observed.get("status") != "ATTESTED" or not self.scope_current(observed)
                          or native.get("id") != session_id or native.get("directory") != directory
                          or observed.get("directory") != directory
                          or not isinstance(fields, dict) or set(fields) != set(FIELDS)
                          or fields.get("account_id") != account_id)
                if (not others and gaps
                        and all(isinstance(g, dict) and str(g.get("code", "")).startswith("owner_projection_") for g in gaps)):
                    raise OwnerExportError("remote_owner_scope_projection:" + str(gaps[0].get("code")))
                codes = [g.get("code") if isinstance(g, dict) else None for g in gaps]
                if (not others and codes and all(code in PENDING_SCOPE_GAPS for code in codes)
                        and "owner_acp_coverage_intent_unresolved" in codes):
                    # mid-change, not missing (coordinator.PENDING_GAPS): capture keeps the prior admission and reads again
                    raise OwnerExportError("remote_owner_scope_pending:owner_acp_coverage_intent_unresolved")
                raise OwnerExportError("remote_owner_scope_unavailable")
            if (any(not isinstance(fields.get(key), str) or not fields[key]
                    for key in ("account_id", "project_id", "workspace_id", "worktree_id", "trust_domain"))
                    or any(fields[key] is not None and not isinstance(fields[key], str)
                           for key in ("repo_id", "branch"))):
                raise OwnerExportError("remote_owner_scope_invalid")
            return Scope(**fields, project_label=fields["project_id"]), value

    def snapshot(self, session_id, consumer=None):
        # Serialize material-specific scope checks independently of the journal
        # cache lock. No local path is substituted for a remote path.
        with self._remote_lock:
            try:
                try:
                    result = super().snapshot(session_id, consumer)
                except OwnerExportError as error:
                    reason = str(error)
                    # A generation or slice race says nothing about the journal cursor.
                    # Only an exact authenticated owner refusal may delete its checkpoint.
                    if reason not in ('remote_owner_cursor_refused', 'remote_owner_http_409'):
                        raise
                    dropped = self._drop_restored(discard=reason == 'remote_owner_cursor_refused')
                    if not dropped:
                        raise
                    counter = 'checkpoint_refused_by_owner' if reason == 'remote_owner_cursor_refused' else 'checkpoint_legacy_conflict_retry'
                    self.transport_stats[counter] = self.transport_stats.get(counter, 0) + 1
                    # Old owners return an untyped 409. A single fully verified T0
                    # read remains compatible, but a failed retry keeps the sealed
                    # checkpoint intact. Suppress restoration only for this retry.
                    self._checkpoint_skip = dropped
                    try:
                        result = super().snapshot(session_id, consumer)
                    finally:
                        self._checkpoint_skip = set()
                self._promote_exports()
                return {**result, "owner_id": self.owner_id,
                        "remote_session_key": f"{self.owner_id}/{session_id}"}
            finally:
                self._exports_pending = {}
                self._restored_bodies.clear()
                self.rows_by_identity = True
                self.lean_off = False

    def _probe_rows(self, session_ids):
        if not session_ids or len(set(session_ids)) != len(session_ids) or not all(
                isinstance(sid, str) and re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid) for sid in session_ids):
            raise OwnerExportError('session_id_invalid')
        value, _ = self._request('/api/experimental/owner/probe',
                                 {'owner_id': self.owner_id, 'session_ids': session_ids})
        if value.get('schema') != 'opencode-owner-probe/v1' or not isinstance(value.get('sessions'), list):
            raise OwnerExportError('remote_owner_probe_binding_invalid')
        self._check(value.get('owner'))
        items = value['sessions']
        if (len(items) != len(session_ids) or [item.get('session_id') for item in items] != list(session_ids)
                or any(item.get('session') is not None and item['session'].get('id') != item['session_id'] for item in items)):
            raise OwnerExportError('remote_owner_probe_binding_invalid')
        return items

    def session_directory(self, session_id):
        # A fresh authenticated point read, never a cached authorization input.
        # The full session API reconstructs large session metadata unnecessarily.
        from .opencode import ExportError
        with self._remote_lock:
            item = self._probe_rows([session_id])[0]
            if item['session'] is None:
                raise ExportError('owner_session_deleted', status=404)
            directory = item['session'].get('directory')
            if not isinstance(directory, str) or not directory.startswith('/'):
                raise OwnerExportError('remote_owner_probe_directory_invalid')
            return directory

    def snapshot_probe(self, session_ids):
        # Older cores cannot freshly attest filesystem scope in a point probe;
        # they keep exact snapshots instead of reusing a cached scope grant.
        return self.probe(session_ids, require_scope=True)

    def probe(self, session_ids, *, require_scope=False):
        with self._remote_lock:
            if not self.epoch:
                return None
            if not all(re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid) for sid in session_ids):
                raise OwnerExportError('session_id_invalid')
            try:
                items = self._probe_rows(session_ids)
                if require_scope and any(item.get('scope_current') is not True for item in items):
                    return None
                rows = [[item["session_id"],
                         [item["head"]] if item.get("head") is not None else None,
                         [item["event_seq"]] if item.get("event_seq") is not None else None,
                         [item["frames"]] if item.get("frames") is not None else None,
                         list(item["session"].values()) if item.get("session") else None,
                         [item["messages"]["count"], item["messages"]["max_seq"], item["messages"]["max_time_updated"], item["messages"]["sum_bytes"]]]
                        for item in items]
                return digest_bytes(json.dumps(rows, default=lambda v: v.hex() if isinstance(v, bytes) else str(v)).encode())
            except Exception:
                if require_scope:
                    return None
                return super().probe(session_ids)

    def legacy_origin(self, sid):
        """The base rule on the head alone, read through the owner's point-read probe."""
        with self._remote_lock:
            if not self.epoch:
                return False
            if not re.fullmatch(r'ses_[A-Za-z0-9_-]+', sid):
                raise OwnerExportError('session_id_invalid')
            try:
                value, _ = self._request("/api/experimental/owner/probe", {"owner_id": self.owner_id, "session_ids": [sid]})
                if value.get("schema") != "opencode-owner-probe/v1" or not isinstance(value.get("sessions"), list):
                    raise OwnerExportError("remote_owner_probe_binding_invalid")
                self._check(value.get("owner"))
                item = next((item for item in value["sessions"] if item.get("session_id") == sid), None)
                if item is None:
                    raise OwnerExportError("remote_owner_probe_binding_invalid")
            except OwnerExportError as error:
                if str(error) == "remote_owner_identity_changed_requalification_required":
                    raise
                return super().legacy_origin(sid)
            if item.get("head") is None:
                return True
            head = json.loads(item["head"])
            return head.get('epoch') == self.epoch and head.get('trust_state') != 'TRUSTED_POST_T0'
