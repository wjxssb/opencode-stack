"""Operator status: one concise view across all memory components."""
from __future__ import annotations

import json
import subprocess
import time
import urllib.request

from . import config as C


def _unit(name):
    r = subprocess.run(["systemctl", "--user", "show", name, "-p", "ActiveState,SubState,MainPID,NRestarts"],
                       capture_output=True, text=True)
    return dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)


def collect(cfg):
    out = {"at": time.time(), "units": {}}
    for u in ("engineering-memory-postgres", "engineering-memory-hindsight", "engineering-memory-tencent-registry",
              "engineering-memory-llm-gate", "engineering-memory-hindsight-relay", "engineering-memory-tencent-relay",
              "engineering-memory-capture", "engineering-memory-deliver", "engineering-memory-bridge",
              "engineering-memory-backup.timer"):
        out["units"][u] = _unit(u if u.endswith(".timer") else u + ".service")
    sdir = C.state_path(cfg, "status", "x").parent
    for f in sdir.glob("*.json"):
        try:
            out[f.stem] = json.loads(f.read_text())
        except ValueError:
            out[f.stem] = {"error": "unreadable"}
    try:
        with urllib.request.urlopen(cfg["hindsight"]["url"] + "/health", timeout=3) as r:
            out["hindsight_health"] = json.load(r)
    except Exception as exc:
        out["hindsight_health"] = {"error": type(exc).__name__}
    try:
        tok = C.secret(cfg, cfg["llm_gate"]["token_file"])
        g = cfg["llm_gate"]
        req = urllib.request.Request(f"http://{g['listen_host']}:{g['listen_port']}/internal/status", headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=3) as r:
            out["llm_gate"] = json.load(r)
    except Exception as exc:
        out["llm_gate"] = {"error": type(exc).__name__}
    out["config"] = {"capture_directories": cfg["capture"]["directories"],
                     "auto_recall_directories": cfg["retrieval"]["auto_recall_directories"],
                     "manual_recall": cfg["retrieval"]["manual_recall"], "delivery": cfg["delivery"]["enabled"]}
    return out


def render(d):
    def age(ts):
        return f"{int(time.time() - ts)}s ago" if isinstance(ts, (int, float)) else "n/a"
    cap = (d.get("capture") or {})
    counts = cap.get("counts") or {}
    dl = (d.get("deliver") or {}).get("stats") or {}
    br = d.get("bridge") or {}
    gate = d.get("llm_gate") or {}
    deliveries = counts.get("deliveries") or {}
    pending = sum(v for k, v in deliveries.items() if k.endswith(":pending") or k.endswith(":retry"))
    lines = ["ENGINEERING MEMORY STATUS"]
    for u, s in d["units"].items():
        lines.append(f"  {u:34s} {s.get('ActiveState', '?')}/{s.get('SubState', '?')} pid={s.get('MainPID')} restarts={s.get('NRestarts')}")
    lines.append(f"  hindsight: {(d.get('hindsight_health') or {}).get('status', d.get('hindsight_health'))}")
    lines.append(f"  capture: last cycle {age(cap.get('updated_at'))}, {(cap.get('stats') or {}).get('last_cycle_ms')} ms, errors={(cap.get('stats') or {}).get('errors')}")
    lines.append(f"  evidence: {counts.get('evidence_total')} records, {counts.get('sessions')} sessions, episodes={counts.get('episodes')}, tombstones={counts.get('tombstones')}")
    lines.append(f"  capture gaps (open): {sum((counts.get('gaps_open') or {}).values())} {counts.get('gaps_open')}")
    lines.append(f"  outbox: pending/retry={pending} quarantined={sum(v for k, v in deliveries.items() if k.endswith(':quarantined'))} "
                 f"deadletter={sum(v for k, v in deliveries.items() if k.endswith(':deadletter'))} acked={sum(v for k, v in deliveries.items() if k.endswith(':acked'))}")
    lines.append(f"  deliver: acked={dl.get('acked')} failed={dl.get('failed')} deferred_busy={dl.get('deferred_busy')} last_error={dl.get('last_error')}")
    lines.append(f"  llm gate: quiet={gate.get('quiet_seconds')}s budget_left={gate.get('budget_remaining')} completed={gate.get('completed')} busy_rejects={gate.get('rejected_busy')}")
    lines.append(f"  jobs: {gate.get('job_budgets')}")
    capture_stats=cap.get('stats') or {}
    lag=sorted(capture_stats.get('capture_lag_ms') or [])
    pick=lambda q:lag[min(len(lag)-1,int(q*len(lag)))] if lag else None
    lines.append(f"  capture lag ms: p50={pick(.5)} p95={pick(.95)} max={lag[-1] if lag else None} (n={len(lag)}); "
                 f"paths={capture_stats.get('capture_paths')} listing={capture_stats.get('last_listing_ms')}ms slowest_sync={capture_stats.get('last_slowest_sync_ms')}ms")
    lines.append(f"  trusted epoch: {capture_stats.get('trusted_epoch')}; admission={counts.get('admission_states')}")
    lines.append(f"  recall: hit_rate={br.get('hit_rate')} unavailable_rate={br.get('unavailable_rate')} auto={br.get('latency_ms_auto')} manual={br.get('latency_ms_manual')} tokens={br.get('frame_tokens')}")
    lines.append(f"  config: {d['config']}")
    return "\n".join(lines)
