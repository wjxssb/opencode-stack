"""engmem: engineering memory service entrypoints and operator commands.

  engmem capture        run capture + episode composition loop (writes the store)
  engmem deliver        run the outbox -> Hindsight delivery loop
  engmem gate           run the LLM gate (memory engine -> shared Qwen)
  engmem relay          publish an identity-bound Hindsight container on loopback
  engmem bridge         run the recall/status HTTP bridge used by the OpenCode adapter
  engmem status         concise health/metrics view (JSON with --json)
  engmem once           one capture cycle (diagnostics)
  engmem episode-backfill --out <report.json> [--apply]   return episodes a transient GAP withdrew (dry run by default)
  engmem lineage-backfill --out <report.json> [--apply]   link messages to the memory they saw (dry run by default)
  engmem recall-accuracy build|run --set <set.json> ...   measure recall against a live bank, read-only
  engmem code-links <file or symbol> --directory <dir>    the recorded steps and lines that cite it, read-only
  engmem delivery-redrive --out <report.json> [--apply]   settle retains stuck in quarantine or dead letter (dry run by default)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time

from . import config as C
from . import memtrim


def _logging(name):
    logging.basicConfig(level=logging.INFO, format=f"%(asctime)s {name} %(levelname)s %(message)s", stream=sys.stdout)


def _write_status(cfg, name, payload):
    path = C.state_path(cfg, "status", f"{name}.json")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"updated_at": time.time(), "pid": os.getpid(), **payload}, default=str))
    os.replace(tmp, path)


STATUS_COUNTS_SECONDS = 60.0


def _counts_every(store, seconds=STATUS_COUNTS_SECONDS, clock=time.monotonic):
    """The store-wide counts for capture's status file, read again at most every `seconds`: (counts, when read).

    One read scans every index (2026-11-08: 286 MB of pages and 190 ms, the lineage GROUP BY alone 223 MB), and capture
    wrote its status after every 2 s cycle and each second inside one: about 200 MB/s read and a quarter of a core for
    counts only status and doctor show. Cycle stats stay current in every write."""
    held = {}

    def counts():
        if "at" not in held or clock() - held["at"] >= seconds:
            held.update(value=store.counts(), at=clock(), wall=time.time())
        return held["value"], held["wall"]
    return counts


def _stopper():
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return stop


def cmd_capture(cfg, args):
    from .capture import Capture
    from .privacy import Redactor
    from .sources.opencode import OpenCodeAPI
    from .store import Store
    _logging("capture")
    stop = _stopper()
    store = Store(C.state_path(cfg, "store.db"))
    red = Redactor.from_file(C.state_path(cfg, "redaction.key"))
    api = OpenCodeAPI.from_registry(cfg["opencode"]["registry"])
    cap = Capture(cfg, store, api, red)
    memtrim.report_on_signal(lambda: {"capture": cap})
    if cap.coordinator:
        cap.coordinator.reader.read_is_use = False
    # A stop request ends the current cycle at its next session, and cancels the owner read in progress at its next
    # request or response chunk (2026-10-21: a cold replay outlived systemd's 90 s stop timeout and was killed).
    # Reads come before every store transaction, so a cancelled sync has written nothing.
    cap.stop_event = stop
    if cap.coordinator is not None:
        cap.coordinator.reader.cancel = stop
        # Verified folds of long journals survive a capture restart (fold_checkpoint).
        from .fold_checkpoint import attach as attach_checkpoints
        attach_checkpoints(cap.coordinator.reader, cfg, 'capture')
    # What was just captured is searchable within seconds (L1); a failure here never touches capture.
    from .l1 import Writer as L1Writer
    try:
        L1Writer(store, C.state_path(cfg, "l1.db")).start()
    except Exception as exc:
        logging.warning(json.dumps({"event": "l1_unavailable", "error": type(exc).__name__, "detail": str(exc)[:200]}))
    last_progress = [0.0]
    last_remote_status=[0.0]
    counts = _counts_every(store)
    def status(**extra):
        value, at = counts()
        _write_status(cfg, "capture", {"stats": cap.stats, "counts": value, "counts_at": at, **extra})
    def remote_status(force=False):
        # The bottom-bar Memory chip status: at start, then every 20 s, also from inside a long cycle (the first cycle
        # after a start replays for minutes; 2026-10-22 the chip kept a stale "!" for 7 min after a restart).
        if 'remote_owner' not in cfg.get('opencode',{}) or not cap.coordinator:return
        if not force and time.monotonic()-last_remote_status[0]<20:return
        from .remote_status import publish
        try:publish(cfg,store,cap.coordinator.reader)
        except Exception as exc:logging.warning(json.dumps({'event':'remote_model_status_unavailable','error':type(exc).__name__}))
        last_remote_status[0]=time.monotonic()
    def progress():
        # In-cycle liveness for long replays. Writing after every session (with
        # store-wide counts) cost more than a whole steady cycle.
        if time.monotonic() - last_progress[0] >= 1.0:
            last_progress[0] = time.monotonic()
            status(in_cycle=True)
            remote_status()
    cap.progress = progress
    logging.info(json.dumps({"event": "capture_start", "directories": cap.directories, "backfill_days": cfg["capture"]["backfill_days"]}))
    remote_status(force=True)
    while not stop.is_set():
        if cfg["capture"]["enabled"]:
            try:
                result = cap.cycle()
                if result["errors"]:
                    logging.warning(json.dumps({"event": "cycle_errors", "errors": result["errors"][:5]}))
            except Exception as exc:
                logging.exception("capture cycle crashed: %s", type(exc).__name__)
            if cap.coordinator:
                cap.coordinator.reader.forget_idle()
            memtrim.after_cycle(cap.stats)
        status()
        remote_status()
        stop.wait(cfg["capture"]["owner_poll_seconds"] if cap.coordinator else cfg["capture"]["poll_seconds"])
    store.close()


def cmd_deliver(cfg, args):
    from .deliver import Deliverer, Hindsight
    from .store import Store
    import urllib.request
    _logging("deliver")
    stop = _stopper()
    store = Store(C.state_path(cfg, "store.db"))
    hs = Hindsight(cfg["hindsight"]["url"], C.secret(cfg, cfg["hindsight"]["token_file"]))
    g = cfg["llm_gate"]
    gate_token = C.secret(cfg, g["token_file"])

    def gate_status():
        req = urllib.request.Request(f"http://{g['listen_host']}:{g['listen_port']}/internal/status",
                                     headers={"Authorization": "Bearer " + gate_token})
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.load(r)
    dv = Deliverer(cfg, store, hs, gate_status)
    dv.stop = stop
    while not stop.is_set():
        outcome = None
        if cfg["delivery"]["enabled"]:
            ok, _ = hs.health()
            if ok:
                try:
                    outcome = dv.run_once()
                except Exception as exc:
                    logging.exception("deliver loop error: %s", type(exc).__name__)
            else:
                dv.stats["last_error"] = "hindsight_unhealthy"
        _write_status(cfg, "deliver", {"stats": dv.stats, "last_outcome": outcome})
        # A failed retain settled its own row, which backs off: the next one need not wait as a busy gate does.
        stop.wait(2 if outcome in ("acked", "deleted", "skipped", "retry", "quarantined", "deadletter") else 15)
    store.close()


def cmd_gate(cfg, args):
    from .llmgate import serve
    _logging("llm-gate")
    serve(cfg)


def cmd_relay(cfg, args):
    from .relay import serve
    serve(cfg)


def cmd_bridge(cfg, args):
    from .bridge import serve
    _logging("bridge")
    serve(cfg)


def cmd_status(cfg, args):
    from .status import collect, render
    data = collect(cfg)
    print(json.dumps(data, indent=2, default=str) if args.json else render(data))


def cmd_once(cfg, args):
    from .capture import Capture
    from .privacy import Redactor
    from .sources.opencode import OpenCodeAPI
    from .store import Store
    store = Store(C.state_path(cfg, "store.db"))
    cap = Capture(cfg, store, OpenCodeAPI.from_registry(cfg["opencode"]["registry"]),
                  Redactor.from_file(C.state_path(cfg, "redaction.key")))
    print(json.dumps(cap.cycle(), indent=1, default=str))
    print(json.dumps(store.counts(), indent=1))


def cmd_episode_backfill(cfg, args):
    from .episode_backfill import write_report
    write_report(cfg, args.out, apply=args.apply)


def cmd_lineage_backfill(cfg, args):
    from .lineage_backfill import write_report
    write_report(cfg, args.out, apply=args.apply, since=args.since, pause=args.pause, seconds=args.seconds)


def cmd_delivery_redrive(cfg, args):
    from .delivery_redrive import write_report
    write_report(cfg, args.out, apply=args.apply)


def cmd_probe(cfg, args):
    from .probe import main
    main(cfg, args)


def cmd_core_build(cfg, args):
    from .core_layer import main
    main(cfg, args)


def cmd_doctor(cfg, args):
    from .doctor import main
    main(cfg, args)


def cmd_exact_coverage(cfg, args):
    from .exact_coverage import main
    main(cfg, args)


def cmd_code_links(cfg, args):
    from .code_links import main
    main(cfg, args)


def cmd_recall_accuracy(cfg, args):
    from .recall_accuracy import main
    main(cfg, args)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="engmem")
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("capture", "deliver", "gate", "relay", "bridge", "once"):
        sub.add_parser(name)
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    backfill = sub.add_parser("episode-backfill")
    backfill.add_argument("--out", required=True)
    backfill.add_argument("--apply", action="store_true")
    coverage = sub.add_parser("exact-coverage")
    coverage.add_argument("--out", required=True)
    coverage.add_argument("--samples", type=int, default=300)
    coverage.add_argument("--seed", type=int, default=7)
    probe = sub.add_parser("probe")
    probe.add_argument("--force", action="store_true")
    core = sub.add_parser("core-build")
    core.add_argument("--force", action="store_true")
    doctor = sub.add_parser("doctor")
    doctor.add_argument("--json", action="store_true")
    lineage = sub.add_parser("lineage-backfill")
    lineage.add_argument("--out", required=True)
    lineage.add_argument("--apply", action="store_true")
    lineage.add_argument("--since", default="2026-10-25T00:00:00+00:00")
    lineage.add_argument("--pause", type=float, default=1.0)
    lineage.add_argument("--seconds", type=float, default=None)
    redrive = sub.add_parser("delivery-redrive")
    redrive.add_argument("--out", required=True)
    redrive.add_argument("--apply", action="store_true")
    links = sub.add_parser("code-links")
    links.add_argument("term")
    links.add_argument("--directory", required=True)
    links.add_argument("--page", type=int, default=0)
    accuracy = sub.add_parser("recall-accuracy")
    accuracy.add_argument("action", choices=("build", "run"))
    accuracy.add_argument("--set", required=True)
    accuracy.add_argument("--out")
    accuracy.add_argument("--record")
    accuracy.add_argument("--replay")
    accuracy.add_argument("--judge-answers", action="store_true")
    accuracy.add_argument("--per-class", type=int, default=12)
    accuracy.add_argument("--seed", type=int, default=7)
    accuracy.add_argument("--immutable", action="store_true")
    accuracy.add_argument("--paraphrase", type=int, default=0)
    args = ap.parse_args(argv)
    cfg = C.load(args.config)
    if args.cmd in ("capture", "deliver", "gate", "relay", "bridge"):
        memtrim.one_arena()
        memtrim.long_strings_mapped()
        memtrim.start_periodic()  # F19: long-lived services give freed heap back (see memtrim.py)
    {"capture": cmd_capture, "deliver": cmd_deliver, "gate": cmd_gate, "relay": cmd_relay, "bridge": cmd_bridge,
     "status": cmd_status, "doctor": cmd_doctor, "core-build": cmd_core_build, "probe": cmd_probe, "exact-coverage": cmd_exact_coverage, "once": cmd_once, "episode-backfill": cmd_episode_backfill, "lineage-backfill": cmd_lineage_backfill, "recall-accuracy": cmd_recall_accuracy, "code-links": cmd_code_links, "delivery-redrive": cmd_delivery_redrive}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
