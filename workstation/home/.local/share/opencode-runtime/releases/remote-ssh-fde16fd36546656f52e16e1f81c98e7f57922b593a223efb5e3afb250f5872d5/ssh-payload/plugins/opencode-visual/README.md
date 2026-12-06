# OpenCode Unified Visual Runtime

A shared, session-owned timeline for browser pages, images, GIF/APNG/video, PDF/PPTX and desktop windows. Six native tools capture structure and pixels, replay bounded actions, compare evidence and request an explicitly routed native visual review. OpenCode owns permissions, sessions, cancellation, background execution and Supervisor notifications.

## Use

Enable the immutable plugin through the existing OpenCode configuration. The qualified production entry, release identity and rollback receipts are tracked in [production report](docs/PRODUCTION_REPORT.md). All plugin feature flags default off until configured.

| Tool | Purpose |
|---|---|
| `visual_observe` | Capture URL, local file, or explicit desktop window |
| `visual_replay` | Capture a regenerated file or replay a bounded semantic scenario |
| `visual_compare` | Compare owned timelines at matching checkpoints |
| `visual_inspect` | Recover full IDs, page structure/findings, or request a native review |
| `visual_evidence` | Retrieve an owned artifact; optionally attach a bounded JPEG/crop |
| `visual_job` | Native background submit/status/cancel, pin, health, GC and safe lock repair |

Examples of tool arguments:

```json
{"source":"http://127.0.0.1:3000","max_frames":24}
{"path":"/absolute/report.pdf","pages":[1,2]}
{"path":"/absolute/presentation.pptx","slideshow":false,"slides":[1,2]}
{"source":{"kind":"desktop","window":{"title":"Exact title","pid":1234,"start_ticks":"123456"}}}
{"timeline_id":"vt_…","review":true,"rubric":"document","intent":"Review title visibility and clipping"}
```

Document pages/slides are 1-based. Semantic desktop mutations additionally require exact process identity and native verification. No uncertain action is automatically repeated. `visual_inspect {recent:true}` recovers owner-scoped durable IDs after compaction. A source passed to inspect dispatches observation automatically.

For a PDF detail that is too small in the page preview, observe only the relevant
page with `regions:[{page:2,x:90,y:150,width:60,height:80}]`. Coordinates are
displayed PDF points with a top-left origin, including rotated pages. The region
is rendered again from the source PDF at up to 432 DPI, bounded to a 1568-pixel
long edge; its evidence records the source hash, page, effective rectangle and
render DPI. Retrieve that region using `visual_evidence` with
`include_image:true`. Merely capturing a page does not send its pixels to the
model, and a region image does not establish that the whole page was inspected.

Native visual review attaches up to three curated PNGs per round and can continue for up to four rounds in one native child with tools denied. The model can request another registered image or an original-artifact crop; the review preserves earlier observations, validates its actual model and supplied evidence citations, records the delivered views, and persists visible findings with unresolved coverage. The qualified model is `zai-coding-plan/glm-5.3-flash#low`; no Qwen test/fallback or local model replacement is used. Model judgments remain fallible; deterministic geometry and independent fixture state establish acceptance.

## Limits and operations

Default storage: `~/.local/share/opencode-visual/store`, 2 GiB global, 256 MiB per session, 64 MiB artifacts per job, 14-day unpinned retention. Capture defaults to 48 frames with a hard 240-frame bound; each adapter has additional duration/input/event limits. Image delivery is at most 350 KB and 1568 px per JPEG. Budget omissions and partial captures are explicit. Pixel change alone never proves improvement, task completion or aesthetic quality.

Pin retained timelines before expiry; use job health/GC for quota and retention. Lock repair refuses live or unknown owners. Background cancellation requires both the exact Visual job ID and native shell ID. No extra scheduler, daemon, desktop controller or provider client is installed.

Node 22+ and existing pinned CPU dependencies are required: Playwright/Chromium, system Pillow, FFmpeg/bubblewrap, document-author Python packages/LibreOffice and the public OCU integration. [Adapters](docs/ADAPTERS.md) and [operations](docs/OPERATIONS.md) document exact qualified paths, versions and measured platform limits. Desktop X11 is qualified; Wayland and arbitrary minimized-window capture are not. PPT playback capability is reported per document; PowerPoint animation equivalence is not assumed.

## Develop and release

```sh
npm test
node scripts/qualify-failures.mjs
node scripts/release.mjs
node scripts/verify-release.mjs /absolute/immutable/release
```

A release requires clean committed source and archives only the runtime, package metadata and this README. Test RPCs, model harnesses, fixtures, receipts and recovered conversation logs do not enter the installed plugin. Source files and qualified external dependency identities are hashed. No generated binary build or upstream patch is required.

Authoritative documentation: [architecture](docs/ARCHITECTURE.md), [contracts](docs/CONTRACTS.md), [adapters](docs/ADAPTERS.md), [reasoner](docs/REASONER.md), [security](docs/SECURITY.md), [failure semantics](docs/FAILURE_SEMANTICS.md), [qualification](docs/QUALIFICATION.md), [benchmarks](docs/BENCHMARKS.md), [operations](docs/OPERATIONS.md), [capability matrix](docs/CAPABILITY_MATRIX.md), [final report](docs/FINAL_REPORT.md). Historical first-slice plans are archived separately.
