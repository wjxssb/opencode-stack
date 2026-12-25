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
| `visual_measure` | ffprobe and ffmpeg measurements of a local file, no model; a `verification` only against stated `limits` |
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

PDF pages and PPTX slides are rendered at 216 DPI (3×), the long edge at most
4096 px, and kept as lossless PNG (a page whose PNG passes 8 MiB, a photograph
filling it, is JPEG q92 4:4:4 at the same size); every crop and review view of
a page is cut from that raster. For a detail still too small there, observe the
page with `regions:[{page:2,x:90,y:150,width:60,height:80}]`. Coordinates are
displayed PDF points with a top-left origin, including rotated pages. The region
is rendered again from the source PDF at up to 432 DPI, as large as the viewing
model takes it (its `maxSide` and `maxPixels`; 1568 px without a profile); its
evidence records the source hash, page, effective rectangle, render DPI and
encoding. A region's page is rendered even when `pages` does not name it, and the
result says so. Retrieve that region using `visual_evidence` with
`include_image:true`. Merely capturing a page does not send its pixels to the
model, and a region image does not establish that the whole page was inspected.
One capture keeps at most 60 MiB of images, pages and regions before thumbnails
and word crops; past it the omitted images are counted in a warning.

Native visual review attaches up to three curated images per round (PNG, or JPEG at the same size when the PNG does not fit) and can continue for up to four rounds in one native child with tools denied. Round one shows real pictures: regions or frames the caller asked for, then whole pages, decoded frames or checkpoints spread over the capture; never page thumbnails or automatic word crops, and slideshow or screencast frames only when there is nothing else. The model can request another registered image or an original-artifact crop; the review preserves earlier observations, validates its actual model and supplied evidence citations, records the delivered views, and persists visible findings with unresolved coverage. The qualified model is `zai-coding-plan/glm-5.3-flash#low`; no Qwen test/fallback or local model replacement is used. Model judgments remain fallible; deterministic geometry and independent fixture state establish acceptance.

Who reviews is decided at each call: the configured `reasonerModels`, then the session's own model; the first that is in the catalog, takes pictures and, when it runs on this machine, whose server answers with a model loaded (`/health`, which starts nothing). When none can look, or the local server goes away while it looks, the V100's video model does, through the media gateway: found by the gateway's own configuration (`~/.config/opencode-media/gateway.json`), nothing to set up. It takes video, so the prepared pictures go to it as a short clip without loss (`src/adapters/media/still-clip.js`), each whole and, above 0.8 MP, also in parts at their own size. The result names it (`model_selection`, the review's limitations and `provider`), because it reads small text and exact numbers less surely. A card another program's job holds is not waited for; speech or retrieval on it is, for two minutes. If neither can look, `VLM_UNAVAILABLE` gives the reason of each. `mediaGateway: false` turns this off; a path names another configuration.

## Limits and operations

Default storage: `~/.local/share/opencode-visual/store`, 2 GiB global, 256 MiB per session, 64 MiB artifacts per job, 14-day unpinned retention. Capture defaults to 48 frames with a hard 240-frame bound; each adapter has additional duration/input/event limits. Image delivery follows the next section. Budget omissions and partial captures are explicit. Pixel change alone never proves improvement, task completion or aesthetic quality.

Pin retained timelines before expiry; use job health/GC for quota and retention. Lock repair refuses live or unknown owners. Background cancellation requires both the exact Visual job ID and native shell ID. No extra scheduler, daemon, desktop controller or provider client is installed.

Node 22+ and existing pinned CPU dependencies are required: Playwright/Chromium, system Pillow, FFmpeg/bubblewrap, document-author Python packages/LibreOffice and the public OCU integration. [Adapters](docs/ADAPTERS.md) and [operations](docs/OPERATIONS.md) document exact qualified paths, versions and measured platform limits. Desktop X11 is qualified; Wayland and arbitrary minimized-window capture are not. PPT playback capability is reported per document; PowerPoint animation equivalence is not assumed.

## Views sized for the model

Sizes follow the viewing model's `Model.Info.capabilities.vision` (`maxSide`, `maxPixels`, `tokensPerMegapixel`, `overviewSide`): the session's model, or the reviewer for a native review. With no profile, overview frames scale to 1280 px, zoom and sheets to 1568 px, and a delivered image is at most 1568 px. With one, overview frames use `overviewSide`, while zoom, look and watch sheets, document regions and curated images use `maxSide` and `maxPixels`. Either way a view has up to 3.75 MiB, Core's per-view read budget (a review's three share it), and a whole picture whose PNG does not fit comes as JPEG at the same size before it is ever made smaller. Overview frames are scaled with Lanczos and kept as JPEG at ffmpeg quality 2. Images and video frames up to 50 million pixels are observed; a source-native PNG (a whole frame or a region) is at most 16 million pixels, so a larger source gives its native pixels in regions. A browser capture's checkpoints are PNG; a checkpoint region is rasterized again by the browser (CDP clip scale, as `browser_zoom`) at up to 4× within the model's limits, its scale recorded with the frame. `browser_look` and `browser_zoom` divide their clip scale by the browser's own device factor, measured with a small capture, so a picture is its CSS size times the stated scale on any screen.

`visual_measure` reports stream facts, PTS and DTS, A/V alignment (container-level, not lip sync), loudness (`ebur128=peak=true`), clipped samples, and silence, black and frozen ranges, each with its method and status. A measure that did not finish in its budget is null and listed in `cut_short`. `{"limits":{"lufs":[-16,-13],"true_peak_max":-1,"max_av_offset_ms":40}}` adds `verification` at the top level, which Core's journal reads; with no limits there is none. Past 60 s use `visual_job` `{"action":"submit","measure":{...}}`, whose `status` returns the result.

A review of a video states `video_coverage`: `frames_examined` against `total_frames`, and `coverage` `sampled` or `complete`. The numbers come from the timeline and the views shown, never from the review; `complete` needs a counted total and every frame seen whole. Nothing stops a caller ignoring it: Core has no gate on it.

Every result that gives a model a picture states it in its metadata as `image_views`, the shape Core's `read` uses: the source by sha256 and size, and per view its kind, source box, output size, scale, whether it was enlarged and the sha256 of the picture given, which Core's journal matches to the part. A video frame adds `time_ms` (its source-relative interval), `pts_ms` and `frame_index`; a page view adds `viewport` and `scroll`, its box in document CSS px. `visual_evidence` and a still attached by `visual_observe` state what was delivered; a review states what its child was given (`shown_to: "review_child"`); `browser_look`, `browser_zoom` and `browser_watch` state the page or player picture. A page or a page's video has no bytes, so its `source_sha256` names it by URL and size and says so in `source_identity`; a player gives no frame index or PTS, only its time. Sound measured or read is `audio_views`: source milliseconds and what came of it (`measurement`, or caption cues counted), never words. `video_coverage` counts frames examined from these views. From Core 5.18, a picture that is several views (a contact sheet's frames, a full-page sheet's columns) credits each at its own pixels, `image_views_also` credits its own source, and `audio_views` is recorded as sound measured or read, never as heard; earlier Cores credit one view and ignore the other two. None of it is in the text the model reads.

`intent` on `visual_observe` says why a capture is being taken: it stays with the timeline, comes back in the result, is recorded as the call's `why`, and is the task of a later `visual_inspect review:true` that gives none. Core drops any argument a tool's schema does not declare, without an error, so every argument Visual reads is declared or is set only by Visual itself.

`long_edge` on `visual_observe` frames and `sheet_width` on `browser_look` and `browser_watch` ask for a larger or cheaper picture. A request is clamped to the model's limit and reported as requested and applied. Results state output against source size, the approximate token cost when the profile gives a rate, and how to see more when a view was shrunk; tool descriptions stay static. A still image attaches in the `visual_observe` call when the profile is known or with `include_image:true`, under the same checks as `visual_evidence`. PDF and PPTX page renders and desktop captures keep their own sizes; only their delivered views, and document regions, follow the model. Core's tool layer applies its own `media.image` limits (by default 2000 px and 5 MiB of base64) to every tool-result image afterwards, so those must allow what a profile promises.

## Aiming by cell

A model can miss pixel coordinates on a picture it saw scaled: on Bonsai 27B pixel boxes covered a target at least half in 0 of 11, an 8×5 labelled grid with half a cell of padding 11 of 11. `grid:true` on `visual_evidence`, a still `visual_observe`, `browser_look` or a `visual_inspect` review draws cells, A.. left to right and 1.. top to bottom, eight on the long side. `bbox`, `regions`, review `next_views`, `browser_zoom` `region` and checkpoint `region` take `{cell:"F3"}` or `{cell:"E2:F3"}`, padded by half a cell and clipped. Any of them can carry a `label`, echoed with a note to check the view shows it. A whole picture beside a crop (`overview:true` or `grid:true` with `bbox`, or both in a review round) has a numbered box where the crop came from. Without these fields nothing changes, except for that box in a review round.

## Develop and release

```sh
npm test
node scripts/qualify-failures.mjs
node scripts/release.mjs
node scripts/verify-release.mjs /absolute/immutable/release
```

A release requires clean committed source and archives only the runtime, package metadata and this README. Test RPCs, model harnesses, fixtures, receipts and recovered conversation logs do not enter the installed plugin. Source files and qualified external dependency identities are hashed. No generated binary build or upstream patch is required.

Authoritative documentation: [architecture](docs/ARCHITECTURE.md), [contracts](docs/CONTRACTS.md), [adapters](docs/ADAPTERS.md), [reasoner](docs/REASONER.md), [security](docs/SECURITY.md), [failure semantics](docs/FAILURE_SEMANTICS.md), [qualification](docs/QUALIFICATION.md), [benchmarks](docs/BENCHMARKS.md), [operations](docs/OPERATIONS.md), [capability matrix](docs/CAPABILITY_MATRIX.md), [final report](docs/FINAL_REPORT.md). Historical first-slice plans are archived separately.
