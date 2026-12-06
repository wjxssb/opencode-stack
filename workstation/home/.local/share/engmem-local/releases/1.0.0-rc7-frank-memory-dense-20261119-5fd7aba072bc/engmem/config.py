"""Configuration: one JSON file, defaults below, secrets only by file reference."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

HOME = Path.home()
DEFAULT_PATH = HOME / ".config/engineering-memory/config.json"

DEFAULTS = {
    "trusted_memory_epoch": None,
    "account_id": "frank@local",
    "state_dir": str(HOME / ".local/state/engineering-memory"),
    "secrets_dir": str(HOME / ".config/engineering-memory/secrets"),
    "opencode": {
        "registry": str(HOME / ".config/opencode/service-local.json"),
        "db": str(HOME / ".local/share/opencode/opencode.db"),
        "acp_root": str(HOME / ".local/share/opencode/acp/v1"),
        "media_archive": str(HOME / ".local/share/opencode/media-archive"),
        "tokenizer_config": str(HOME / ".config/opencode/opencode.jsonc"),
    },
    "capture": {
        "enabled": True,
        # Exact session directories whose sessions are captured (and their child sessions).
        "directories": [str(HOME)],
        "poll_seconds": 20,
        # Owner-journal mode: an unchanged session costs one probe, and Bridge
        # waits at most 650 ms for a just-written turn to become CURRENT.
        "owner_poll_seconds": 0.2,
        "full_resync_seconds": 30,
        "reconcile_seconds": 600,
        "backfill_days": 21,
        "backfill_pages_per_cycle": 20,
        "trace_root": str(HOME / ".local/share/opencode-trace"),
        "trace_enabled": True,
        "supervisor_enabled": True,
        "cwk_ledger": str(HOME / ".local/state/cwk/protected/ledger.sqlite3"),
        "cwk_enabled": True,
        "acp_enabled": True,
    },
    "hindsight": {
        "url": "http://127.0.0.1:18890",
        "token_file": "hindsight-api.token",
        "service_instance_id": "engmem-prod-1",
        "engine_commit": "fb11ddfeac4d5fe9e9ffd96ce144a5284ad7f5a5",
        "deliver_lanes": ["episodes", "claims"],
    },
    "llm_gate": {
        "listen_host": "172.30.77.1",
        "listen_port": 18892,
        "token_file": "llm-gate.token",
        "backend": "http://127.0.0.1:18083",
        "gateway_status": "http://127.0.0.1:18080/switch/status",
        "max_tokens": 3200,
        # Explicit extra shared-output allowance for a selected high/max retain
        # model. It does not guarantee the provider reserves visible tokens.
        "reasoning_headroom_tokens": 0,
        # Hold an extraction request until the shared model has been idle this long.
        "quiet_seconds": 45,
        "hold_seconds": 25,
        "daily_token_budget": 3_000_000,
        # Days an unsettled (reserved/unknown) reservation keeps deducting
        # from the daily budget before it ages out. The remote outcome is
        # unknowable after this horizon; a permanent hold exhausts the budget.
        "unknown_hold_days": 2,
    },
    "delivery": {
        "enabled": True,
        "quiet_seconds": 45,
        "lease_seconds": 600,
        "operation_wait_seconds": 240,
    },
    "bridge": {
        "host": "127.0.0.1",
        "port": 18891,
        "token_file": "bridge.token",
        "deadline_ms": 1500,
    },
    "retrieval": {
        # Content token tiers (actual tokenizer counts of the injected frame body).
        # Provenance: the qualification curve (08_INTEGRATED_RETRIEVAL.md) measured grounded
        # answers rising 2/5 -> 4/5 -> 5/5 between ~900, ~1550 and ~1870 full-frame tokens on
        # the finite corpus; tiers bracket that range and are policy (soft) limits.
        # Native epoch/scope/source identities make an authoritative observation
        # about 1600 tokens in the real OpenCode small-tier qualification.
        "tiers": {"t0": 0, "t1": 1800, "t2": 2400, "t3": 5000},
        "deep_page_tokens": 3000,
        # Explicit SOP recall retains the complete procedure plus every native
        # source/holdout dependency. Twelve real full-scope source envelopes
        # measured about 9200 tokens with the pinned Qwen tokenizer.
        # Automatic tiers and any caller-supplied budget remain authoritative.
        "manual_sop_frame_tokens": 10000,
        "min_relevance": 0.0,
        "auto_recall_directories": [],
        "manual_recall": True,
    },
    "code": {
        "enabled": True,
        "max_files": 4000,
    },
    "sop": {
        "enabled": True,
        "registry": "tencent",
    },
}


def _merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load(path=None):
    path = Path(path or os.environ.get("ENGMEM_CONFIG") or DEFAULT_PATH).expanduser()
    data = json.loads(path.read_text()) if path.exists() else {}
    cfg = _merge(DEFAULTS, data)
    output_limits(cfg["llm_gate"])
    cfg["_path"] = str(path)
    return cfg


def output_limits(gate):
    """Keep old ceilings unless an explicit bounded headroom policy is set."""
    base = gate["max_tokens"]
    extra = gate.get("reasoning_headroom_tokens", 0)
    if type(base) is not int or not 0 < base <= 32768:
        raise ValueError("invalid_output_limit")
    if type(extra) is not int or extra < 0 or base + extra > 65536:
        raise ValueError("invalid_reasoning_output_headroom")
    return base, extra


def gate_model(gate):
    """Require a configured or selection-resolved model before preparing a call."""
    model = gate.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("memory_model_configuration_required")
    return model


def secret(cfg, name):
    p = Path(cfg["secrets_dir"]).expanduser() / name
    if p.stat().st_mode & 0o077:
        raise PermissionError(f"secret {p} must be 0600")
    return p.read_text().strip()


def ensure_secret(cfg, name, nbytes=32):
    import secrets as _s
    d = Path(cfg["secrets_dir"]).expanduser()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = d / name
    if not p.exists():
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(_s.token_urlsafe(nbytes))
    return p.read_text().strip()


def state_path(cfg, *parts):
    p = Path(cfg["state_dir"]).expanduser().joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p
