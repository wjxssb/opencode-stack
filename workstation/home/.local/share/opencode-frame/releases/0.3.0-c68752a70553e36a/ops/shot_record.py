#!/usr/bin/env python3
"""The record of a shot's render, for whoever continues it: state, the next action, checkpoints, what the appearance
memory holds and which sides are unseen, refused candidates, findings, media. Derived from the ledger each time.

  <python> ops/shot_record.py WORKDIR [--no-check] [--json]
Writes WORKDIR/record.json and WORKDIR/brief.md and prints the brief (or the record with --json).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from framerender.record import brief, write_record  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('workdir')
    ap.add_argument('--no-check', action='store_true', help='do not hash the checkpoints\' files now')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args()
    record = write_record(a.workdir, check=not a.no_check)
    print(json.dumps(record, indent=1, ensure_ascii=False, default=str) if a.json else brief(record), flush=True)
    return 0


sys.exit(main())
