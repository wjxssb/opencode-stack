# Unified methods, protocol 1.2

Protocol 1.3 adds `memory.index.put`: a disposable, bounded vector snapshot on
the V100 host. It is not a new source database or an index migration. Upload
little-endian float32 bytes plus `[episode,line,scope]` rows, exact model/dim,
byte count, SHA256 and a revision hashing model + canonical rows + vector bytes.
The RAM cache holds at most 64 MiB/four snapshots; eviction or daemon restart
returns `INDEX_NOT_READY`. `memory.search` with index/revision/expect/scope and
one packed query_vector returns dense candidates from exactly that snapshot.
Canonical BM25 fusion, source, time, conflict checks and context assembly stay
with the existing Memory authority; its reranker continues on this same API.
The small matrix dot product runs on the V100 host CPU, while embeddings and
reranking use the V100 GPU. No GPU allocation or persistent source copy is added.

The existing Memory client synchronizes in its maintenance thread. Updates or
withdrawals invalidate the remote generation immediately; a racing query is
discarded. Missing/stale caches or network failure use the same authoritative
local vectors until synchronized again. No new embedding space is introduced,
and existing source/index files, checkpoints and the qualified CPU lane remain.

PDF block/word boxes use `displayed_media_box` coordinates, matching the existing
client renderer. GPU recognition still sees the CropBox view; its output boxes
are transformed back through crop offset and rotation. Image inputs use image
coordinates. Original source bytes are never changed by these transforms.

Same private authenticated Unix socket and existing JSON/binary framing as PROTOCOL.md. Legacy 1.0 calls remain valid. Capabilities advertise only configured methods. No TCP listener, extra database or job authority is introduced.

| Method | Request and result |
| --- | --- |
| document.parse | PDF/image upload, auto routing; returns existing parse_job; poll parse_status/parse_result |
| document.ocr | Same upload, explicit GPU OCR |
| document.analyze | PDF upload, deterministic text-layer extraction and per-page decisions, no GPU loading |
| memory.embed | Alias of embed; exact model ID and dimension returned |
| memory.rerank | Alias of rerank |
| memory.search | query, candidates[1..512], optional precomputed vectors+vector_model, owner, as_of, limit; BM25+dense RRF then rerank; no persistent copy of the caller's index |
| speech.transcribe | Binary 16kHz mono signed16 PCM, bytes, sha256, optional language/vocabulary/expect; existing ASR GPU, no CPU fallback, VAD segment bounds |
| speech.align | Explicit transcript and language Chinese/English plus <=30sec PCM, bytes, sha256, optional expect; on-demand ForcedAligner word intervals |

Document request_key requires sha256. Its identity includes source bytes, pages, parsing mode and full parser assets/settings/code. Duplicate submissions reuse the durable job and retained result. Interrupted running jobs may compute again after recovery; this is not exactly-once GPU computation. Queued work can be cancelled; running work is not interrupted. Checkpoint recovery errors are preserved.

Native analysis returns page numbers, normalized block/word coordinates, original text-layer text and explicit routing reasons. Auto parsing sends only pages requiring OCR to the GPU and merges them with native pages in source order. Text-layer content does not establish visual accuracy; OCR does not establish an exact quotation. Confidence is null where no calibrated recognition score exists. Cross-page table reconstruction is not implemented by this change.

`document.ocr` with `geometry: "words"` and exactly one selected PDF page provides precise OCR word boxes through the same durable queue. It uses the pinned small Tesseract coordinate helper on the V100 host (two CPU threads, bounded renderer/OCR subprocesses), not a second document-understanding pipeline. GLM-OCR remains the document recognition/structure model. This helper exists because the GPU layout model provides region boxes rather than word boxes; its text/confidence never establishes a verbatim quotation. It loads no GPU model. Capability `document.ocr.words` is advertised only when its assets are configured. The workstation needs no OCR model weights.

memory.search searches only the supplied candidate set. Candidate metadata (source, version, owner, conflict) is returned unchanged; expired, future or other-owner entries are filtered when the corresponding metadata is present. Omitted provenance cannot be recovered by the ranker. Caller authorization and source authority remain upstream. Old-space vectors are refused; no existing index is overwritten.

Speech gateway configuration augments asr with client_source (the installed ASR reference-client package) and client_token_file. Alignment configuration is optional: id, path, python (ASR environment), cap_mib. Alignment shares GPU admission with retrieval and parsing, is bounded to four waiting/active callers, and unloads after 30 seconds idle. Idle alignment is evicted before a document worker loads; active requests are protected. Ordinary streaming dictation continues through its existing low-latency transport.

NO_SPEECH is not evidence of audio silence. Forced alignment follows the supplied transcript and does not validate its truth. No automatic alignment is performed during dictation.


## Full-quality document migration (2026-11-16)

The default and legacy `auto` parse execute the existing V100 PP-DocLayoutV3 + GLM-OCR pipeline on every selected page. Native PDF text is auxiliary evidence, never a parse shortcut. `document.ocr geometry=words` reuses those same models and reports conservative `block` envelopes with unknown confidence; it does not load a separate recognizer. Native PDF word boxes remain available as deterministic source evidence.

No separate visual model or local CPU document model is installed by this release. Image understanding belongs to the calling image-capable model or the existing Native visual delegate. Running jobs can be cancelled; RPC timeouts are explicit `DEADLINE`, oversized results are nonretryable `RESULT_TOO_LARGE`, retry backoff is per job, and owned workers exit if their daemon dies. Completed and interrupted keyed jobs retain integrity-bound checkpoints.
