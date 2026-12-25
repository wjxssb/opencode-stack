# Authority and architecture

Owner/domain: workspace subsystem · status: contract v2 · source: control.py, server.js, control.schema.json.

```mermaid
flowchart TD
  A[AGENTS minimal router] --> D[Docs and ExecPlan]
  D --> C[One CLI/controller]
  N[Native leaf permissions and shell mount guard] --> C
  C --> L[Append-only Ledger: committed workspace facts]
  L --> R[Registry current-state projection]
  L --> G[DAG, task.json and handoff snapshots]
  C --> F[Filesystem/Git: actual bytes]
  F --> V[doctor / reconcile]
  L --> V
  R --> V
  G --> V
  C -. actual session/tool-call references .-> T[Existing Trace]
```

| Fact | Single authority | Other surfaces |
|---|---|---|
| execution task status, scheduling, retry/cancel | SuperTask | workspace task_ref is opaque ID plus UNBOUND/UNKNOWN; query SuperTask live |
| runtime execution and intent/claim evidence | existing Trace | operation actor retains real Native session/tool-call IDs; no fabricated trace/span IDs |
| learned knowledge and recall/retain | Engineering Memory | handoff references are opaque, never adoption receipts |
| workspace identity, lifecycle, lineage, current canonical path | validated committed operation Ledger | Registry is rebuildable current state; a read starts from it only while its seal (control/registry.seal) names exactly these bytes, this controller version and the Ledger prefix they were derived from, and applies what was appended since. Anything else, an edit included, is replayed from the Ledger |
| physical bytes/source revision | filesystem/Git | content hashes are observations/preconditions, not replacement bytes |
| human intent/decisions/constraints | authored context and ExecPlan | handoff-context.json is bounded input; generated MD/JSON are historical views |
| project existence/source location | existing repository/filesystem | bookshelf/source references observe, never move or take runtime ownership |
| workspace mutation audit | control/operations.jsonl | old records/* observations explicitly carry no mutation/runtime authority |
| dependency edges | committed artifact inputs/supersedes | graph.json is deterministic, validated, rebuildable; no scheduler |

States are finite: managed → archived/quarantined/tombstoned; archive/quarantine → explicit restore; tombstone retains bytes in quarantine. Revisions strictly increase; IDs and creation time stay fixed. A package's active/complete/partial/blocked describes file workflow only. Old `task.json` remains a compatibility view.

The Registry deliberately contains enough current data to inspect quickly, including validated snapshots; it does not add an independently writable state store. Deleting it loses no committed workspace fact. Ledger monotonic sequence orders events; timestamps are UTC observations and are not the ordering authority. Checksums detect accidental changes, not a hostile same-user attacker forging history.

`work_package_id` records creation/provenance context when known; it is not inferred retroactively from a later path. Canonical placement determines which current package handoff indexes an artifact. Moving it preserves identity and historical producer context.
