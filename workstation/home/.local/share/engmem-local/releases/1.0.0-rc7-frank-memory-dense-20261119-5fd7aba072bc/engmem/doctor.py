"""What each hop of Memory is doing right now, for a person and for the status chip.

  engmem --config <bank config.json> doctor [--json]

Every check reads and is bounded. ``hops`` answers within a second or two when every hop is up, and a hop that is down says which
and why; ``health`` turns them into one state: ok, verifying, backlog or error. Nothing here writes to the store or an engine.
"""
from __future__ import annotations

import json
import time
import urllib.request

from . import config as C

STALE_SECONDS = 90.0
BACKLOG_SHOWN = 20
PROBE_MAX_AGE = 4 * 3600.0


def _status_file(cfg, name):
    try:
        return json.loads(C.state_path(cfg, "status", name + ".json").read_text())
    except (OSError, ValueError):
        return None


def _get(url, *, token=None, timeout=2.0):
    began = time.monotonic()
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token} if token else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        body = response.read(2_000_000)
    return json.loads(body), round((time.monotonic() - began) * 1000)


def _hop(name, check):
    try:
        return {"hop": name, **check()}
    except Exception as exc:
        return {"hop": name, "state": "down", "why": f"{type(exc).__name__}: {str(exc)[:120]}"}


def hops(cfg, store=None):
    """[{hop, state: up|down|behind, ...}] in the order a memory travels."""
    def fresh(name, extra=lambda value: {}):
        def check():
            value = _status_file(cfg, name)
            if value is None:
                return {"state": "down", "why": "no status written"}
            age = time.time() - value.get("updated_at", 0)
            return {"state": "up" if age <= STALE_SECONDS else "down", "age_s": round(age), **({} if age <= STALE_SECONDS else {"why": f"its status is {round(age)}s old"}),
                    **extra(value)}
        return check

    def capture_extra(value):
        stats = value.get("stats") or {}
        return {"last_cycle_ms": stats.get("last_cycle_ms"), "slowest_sync_ms": stats.get("last_slowest_sync_ms"),
                "admission": stats.get("admission_states"), "scope_gaps": len(stats.get("scope_gaps") or ()) if not isinstance(stats.get("scope_gaps"), int) else stats.get("scope_gaps")}

    def outbox():
        counts = (_status_file(cfg, "capture") or {}).get("counts") or {}
        deliveries = counts.get("deliveries") or {}
        waiting = sum(v for k, v in deliveries.items() if k.split(":")[-1] in ("pending", "retry", "inflight"))
        stuck = sum(v for k, v in deliveries.items() if k.split(":")[-1] in ("quarantined", "deadletter"))
        # Twelve tries is an hour of refused waits: few as they are, these are not ordinary backlog.
        retrying = store.q("SELECT count(*) FROM deliveries WHERE state='retry' AND attempts>=12")[0][0] if store is not None else 0
        return {"state": "behind" if waiting > BACKLOG_SHOWN or retrying else "up", "waiting": waiting, "stuck": stuck, "retrying": retrying}

    def l1():
        from .l1 import Reader
        if store is None:
            return {"state": "up", "skipped": "no store"}
        behind = Reader(C.state_path(cfg, "l1.db"), store).behind()
        if behind is None:
            return {"state": "behind", "why": "index not built yet"}
        return {"state": "behind" if behind > 1000 else "up", "records_behind": behind}

    def engine():
        value, ms = _get(cfg["hindsight"]["url"] + "/health")
        return {"state": "up", "ms": ms, "status": value.get("status")}

    def gate():
        g = cfg["llm_gate"]
        value, ms = _get(f"http://{g['listen_host']}:{g['listen_port']}/internal/status", token=C.secret(cfg, g["token_file"]))
        sample = value.get("sample") or {}
        rejected = value.get("selection_rejected")
        if rejected:
            return {"state": "down", "why": str(rejected)[:120], "ms": ms}
        if sample and sample.get("ready") is False:
            return {"state": "down", "why": "the memory model is not ready: " + str(sample.get("error") or sample.get("state"))[:100], "ms": ms}
        return {"state": "up", "ms": ms, "completed": value.get("completed"), "conformed": value.get("answers_conformed"), "unusable": value.get("answers_unusable"),
                "backend_rejecting": value.get("backend_rejecting"), "model_ready": sample.get("ready")}

    def bridge():
        b = cfg["bridge"]
        value, ms = _get(f"http://{b['host']}:{b['port']}/healthz")
        return {"state": "up" if value.get("ok") else "down", "ms": ms}

    def models():
        retrieval = cfg.get("retrieval") or {}
        if retrieval.get("rerank_low") is None:
            return {"state": "up", "skipped": "not configured"}
        path = retrieval.get("models_socket") or C.state_path(cfg, "l1-models.sock")
        from .l1_client import ModelClient, ModelsUnavailable
        try:
            value = ModelClient(path).status(timeout=2.0)
        except ModelsUnavailable as exc:
            return {"state": "down", "why": f"vector lane and reranker not running ({exc}): recall is on exact and word search only"}
        out = {"rows": value.get("rows"), "reranker": value.get("reranker"), "loaded": value.get("loaded"), "records_behind": value.get("behind")}
        if not value.get("reranker"):
            return {"state": "down", "why": "no reranker: nothing judges what recall finds", **out}
        return {"state": "up" if value.get("ready") else "behind", **({} if value.get("ready") else {"why": "vectors still building: new lines first, older ones by exact and word search"}), **out}

    def probe():
        value = _status_file(cfg, "probe")
        if value is None:
            return {"state": "behind", "why": "no probe has finished yet"}
        age = time.time() - value.get("updated_at", 0)
        out = {"age_s": round(age), "ok": value.get("ok"), "steps": value.get("steps"), "source": value.get("source")}
        if value.get("running"):
            return {"state": "behind", "why": "running", **out}
        if value.get("skipped"):
            return {"state": "behind", "why": "skipped: " + str(value["skipped"]), **out}
        if not value.get("ok"):
            return {"state": "down", "why": str(value.get("failed") or "failed")[:160], **out}
        return {"state": "up" if age <= PROBE_MAX_AGE else "behind", **out}

    return [_hop("capture", fresh("capture", capture_extra)), _hop("l1_index", l1), _hop("models", models), _hop("outbox", outbox), _hop("deliver", fresh("deliver")),
            _hop("gate", gate), _hop("engine", engine), _hop("bridge", bridge), _hop("probe", probe)]


def health(found, *, proven=True, source_matches=True):
    """(state, reason, backlog) of the chip: error names the first hop down, in travel order; a release not yet proven is verifying,
    not an error, unless its probe said no."""
    down = [hop for hop in found if hop.get("state") == "down"]
    probe = next((hop for hop in found if hop["hop"] == "probe"), {})
    if down:
        first = down[0]
        return "error", f"{first['hop']}: {first.get('why', 'down')}"[:200], None
    outbox = next((hop for hop in found if hop["hop"] == "outbox"), {})
    if not proven or not source_matches or probe.get("why") == "running" or str(probe.get("why")).startswith("skipped"):
        return "verifying", None, None
    if outbox.get("state") == "behind":
        return "backlog", None, outbox.get("waiting")
    return "ok", None, None


def main(cfg, args):
    from .store import Store
    store = Store(C.state_path(cfg, "store.db"), readonly=True)
    try:
        found = hops(cfg, store)
    finally:
        store.close()
    state, reason, backlog = health(found)
    if getattr(args, "json", False):
        print(json.dumps({"state": state, "reason": reason, "backlog": backlog, "hops": found}, ensure_ascii=False, indent=1))
        return
    print(f"memory: {state}" + (f" ({reason})" if reason else "") + (f" backlog {backlog}" if backlog else ""))
    for hop in found:
        details = " ".join(f"{k}={v}" for k, v in hop.items() if k not in ("hop", "state") and v not in (None, {}, []))
        print(f"  {hop['hop']:9s} {hop['state']:7s} {details}"[:300])
