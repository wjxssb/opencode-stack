"""cgci — Code Intelligence Appliance gateway package.

Layers:
  SCIP / Tree-sitter code graph   -> CodeGraphContext (FalkorDB Lite)
  Exact lexical / regex search    -> Zoekt
  Git structural history          -> gitmeta (churn / co-change / hotspots)
  Historical reasoning            -> Engineering Memory bridge (late fusion)
"""

import os
from pathlib import Path

__version__ = "0.1.0"

APPLIANCE_ROOT = str(Path(__file__).resolve().parents[2])
STATE_DIR = os.environ["CGCI_STATE_DIR"]
if not os.path.isabs(STATE_DIR) or Path(STATE_DIR).resolve().is_relative_to(Path(APPLIANCE_ROOT)):
    raise RuntimeError("CGCI_PRIVATE_MUTABLE_STATE_REQUIRED")
REGISTRY_PATH = f"{STATE_DIR}/repos.json"
ZOEKT_ROOT = f"{STATE_DIR}/zoekt"
GITS_TATS_DIR = f"{STATE_DIR}/gitstats"
LOG_DIR = f"{STATE_DIR}/logs"
DAEMON_HOST = "127.0.0.1"
DAEMON_PORT = int(os.environ.get("CGCI_DAEMON_PORT", "0"))
