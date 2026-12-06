"""M30, the thin link: `engmem --config <bank config.json> code-links <file or symbol> --directory <session directory> [--page N]`

The recorded steps and memory lines that cite a file or symbol, by the exact index and through every fence a recalled line passes. Read-only. There is no index of any source
tree: this finds what records say, by their words, and so also what merely mentions a name. Resolving a symbol to its definition stays with the LSP tool.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config as C
from .scope import resolve
from .sources.execution import StepIndex


def main(cfg, args):
    from .recall_accuracy import _open_store
    from .retrieval import Router
    store = _open_store(cfg, False)
    router = Router(cfg, store, None, None)
    try:
        steps = StepIndex(Path(cfg["opencode"]["db"]).parent / "execution")
        steps.refresh()
        print(json.dumps(router.code_links(resolve(cfg["account_id"], args.directory), args.term, page=args.page, steps=steps), ensure_ascii=False, indent=1))
    finally:
        router.pool.shutdown(wait=False)
        router.lane_pool.shutdown(wait=False)
        store.close()
