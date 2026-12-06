# opencode-rag wire protocol 1.1

Embedding, reranking and document parsing on Debian's Tesla V100, for Engineering Memory and the document library on the
workstation. One daemon (`ragnode.server`) on a Unix socket, reached from the workstation through an SSH-forwarded socket
(`opencode-rag-link.service`); no TCP port on either host.

## 1. Transport and framing

- Socket: `/run/user/1000/opencode-rag/rag.sock` on Debian (0600 in a 0700 directory), forwarded to
  `/run/user/1000/opencode-rag/rag.sock` on the workstation (same modes).
- Frames: 1 byte type, 4 bytes big-endian length, payload. `J` (0x4A) is a UTF-8 JSON object with a string `type`; `B`
  (0x42) is binary (a document), sent right after the JSON frame that announces it. The framing is the speech daemon's
  (asrnode PROTOCOL.md 2).
- Limits (`welcome.limits`): JSON 8 MiB, binary 200 MiB, 512 texts per embed, 128 per rerank, 16,000 characters a text,
  4,000 a query, 64 parse jobs queued.

## 2. Hello

```json
{"type":"hello","protocol":[1],"token":"<bearer>","client":{"name":"engmem-l1","version":"1"}}
```

The token is compared in constant time with the one in the daemon's 0600 file. Wrong or missing: `UNAUTHORIZED` and the
connection is closed. Within 5 s or `HELLO_TIMEOUT`. Answer:

```json
{"type":"welcome","protocol":{"major":1,"minor":0},"server":{"name":"opencode-rag","version":"0.1.0","instance":"r-…"},
 "limits":{…},"capabilities":["embed","rerank","parse"],"tiers":[…],"guard":{…}}
```

Then any number of requests on the connection, one answer each, in order. An `id` in a request is echoed in its answer.
Version 1.1 adds the `parse_integrity_v1`, `parse_idempotency_v1` and `parse_cancel_queued` capabilities; 1.0 clients
remain accepted. Clients requiring upload verification must check those capabilities rather than assuming an older
server enforces them.

## 3. Requests

| request | answer |
|---|---|
| `{"type":"status"}` | `status`: `tiers` (below), `guard` (state, core/memory °C, power, limits: the same guard code as the speech daemon), `lease`, `uptime_ms` |
| `{"type":"embed","texts":[…],"kind":"query"\|"passage","task":"memory"\|"docs","expect":"<model id>"}` | `{"type":"vectors","model":"<id>","vectors":{"n","dim","f16":"<base64 little-endian float16 rows, L2-normalised>"},"ms"}` |
| `{"type":"rerank","query":"…","texts":[…],"task":…,"expect":"<model id>","within_ms":…}` | `{"type":"scores","model":"<id>","scores":[…],"ms"}`, one score per text, higher is more relevant; for Qwen3-Reranker the score is log-odds logit(yes) − logit(no) |
| `{"type":"parse_submit","pages":[1,2,…]?}` + one `B` frame (PDF, PNG or JPEG) | `{"type":"parse_job","job":"j-…","state":"QUEUED",…}` |
| `{"type":"parse_status","job":"j-…"}` | `parse_job`: `state` QUEUED / WAITING_GPU / RUNNING / DONE / FAILED, `reason`, `pages`, `queued_s`, `parse_s` |
| `{"type":"parse_result","job":"j-…","drop":true}` | `{"type":"parse_result","job","parser","pages":[{"page":n,"markdown":"…","blocks":[{"type","bbox":[x0,y0,x1,y1] as page fractions,"text"\|"html"\|"latex"}]}],"seconds"}`; with `drop` (default) the result is deleted once sent |
| `{"type":"parse_cancel","job":"j-…"}` | A queued/waiting job becomes `CANCELLED`; a running job is never interrupted and returns `cancelled:false`. |
| `{"type":"ping"}` | `{"type":"pong"}` |

`expect` names the model the caller's index was built with. If it is not the model loaded, the answer is `MODEL_MISMATCH`
and nothing is computed: an index is never queried or extended with another model's vectors. Model ids are the configured
id plus a digest of the weight files, profile, maximum length and dimension (`status.tiers[].embedder`).

Queries and reranks go before bulk passage embedding (a priority queue in front of the one GPU worker; bulk work is cut into
64-text calls, so a query waits for one of them at most).

For idempotent parsing, submit `request_key`, `bytes`, `sha256` and the same page selection on every retry. The server
checks the received byte count and SHA-256 before queueing, echoes the digest in submit and result replies, and returns
the existing job for the same key and input. Reusing a key with different input or pages returns `IDEMPOTENCY_CONFLICT`;
bad upload bytes return `CHECKSUM_MISMATCH`. Keyed results remain readable for the configured result TTL even when
`drop:true` is requested, so a lost reply can be retried. A queued cancellation is retained for that TTL too.
`expect_parser` binds submission to the parser advertised by `welcome`; a mismatch returns `MODEL_MISMATCH`.
The parser identity hashes its full model assets and relevant decoding settings. A queued checkpoint from a different
parser fails with `RECOVERY_MODEL_MISMATCH` and is preserved rather than silently running under new weights.

Keyed job metadata, input until completion, and completed results live in the existing private parse work directory.
On restart, completed jobs are restored; queued or interrupted jobs with intact input are requeued under the same key;
missing or corrupt inputs fail visibly and are preserved. A crash while GPU work is running may repeat computation after
restart, so this is idempotent job identity and result delivery, not exactly-once GPU execution. Unknown and legacy
directories and recovery failures are left untouched for inspection. TTL expiry removes an ordinary completed keyed job
and its key; later submission is a new job.

## 4. Tiers and typed unavailability

`status.tiers[]`: `{"tier":"retrieval","state","reason","embedder","reranker","load_ms","queue"}` and
`{"tier":"parse","state","reason","parser","queue"}`. There is no CPU tier here: a client that must never wait for the card
keeps the same models on its own CPU (Engineering Memory does, behind one switch in engmem.remote_models). States: `READY`, `LOADING`, `UNLOADED`, `GPU_HOT`, `GPU_LOST`,
`GPU_BUSY` (reason `FOREIGN`: someone else's process holds memory, e.g. the user's training; `NO_ROOM`: the card is full),
`LEASED`, `ERROR`.

Every refused request is an `error` frame with `code`, `retryable`, `retry_after_ms` where it helps, `state` and `reason`.

| code | retryable | meaning |
|---|---|---|
| `UNAUTHORIZED` | no | wrong or missing token (fatal: closed) |
| `MODEL_MISMATCH` | no | `expect` is not the loaded model |
| `GPU_HOT` | yes | the guard holds the card (≥ 86 °C core or ≥ 84 °C memory until 80 / 78 °C) |
| `GPU_LOST` | yes | the driver does not answer; models are ended and come back after three good readings |
| `GPU_BUSY` | yes | not enough free memory to load (see reason) |
| `MODEL_LOADING` | yes | the worker is (re)loading |
| `DEADLINE` | yes | `within_ms` passed |
| `CHECKSUM_MISMATCH`, `IDEMPOTENCY_CONFLICT` | no | upload integrity or request-key conflict |
| `QUEUE_FULL`, `NO_JOB`, `UNSUPPORTED_FORMAT`, `TOO_MANY_TEXTS`, `TEXT_TOO_LONG`, `BAD_MESSAGE`, `BAD_FRAME`, `INTERNAL` | as named | |

## 5. The card: one arbiter, the speech daemon's lease

The V100 is shared with `opencode-asr` (Qwen3-ASR-1.7B, resident, cap 5,120 MiB) and sometimes with the user's own training.
`ragnode.arbiter` reads the driver before any worker of ours loads and classifies memory as speech, ours or foreign:

- **FIT**: free memory covers the worker's cap plus 768 MiB: it loads next to speech. This is the normal case for the
  retrieval slice and for parsing.
- **BUSY/FOREIGN**: more than 256 MiB held by a process that is neither speech nor ours: nothing of ours loads; it never
  kills or signals another process; requests answer `GPU_BUSY` and parse jobs wait (`WAITING_GPU`, reason `FOREIGN`).
- **LEASE**: only for parse jobs, only with `parse.bulk_lease: true` and `lease_policy: "idle"`, and only when the speech
  daemon reports no session, no queue and no lease: the arbiter takes the speech daemon's own lease (PROTOCOL 8 there,
  scheduler role, TTL 10 min, renewed per job) and gives it back when the parse queue is empty. There is no second lease
  protocol. Off by default: the speech service has no fallback tier, so a dictation that starts under a lease fails.

## 6. Thermal and power

The daemon runs the speech daemon's guard (same code, same limits: stop 86 °C core / 84 °C memory, resume 80 / 78 °C,
sampling every 10 s and every 2 s from 75 °C). Workers pace bulk work: mean power over 30 s at or below 200 W, and after
240 s of continuous work a rest until the card is back at 60 °C. These were added after the card left the bus on
2026-11-14 02:59 UTC at 68 °C and ~290 W; since that day the card also has a 200 W power cap (`nvidia-smi -pl 200`, set by
the user; not persistent across reboots).

## 7. Logging

One JSON object per line, keys from an allow-list, values numbers or ids only: no text, query, file name, path or token
ever reaches a log. For keyed jobs, input is deleted after the result checkpoint is durable; results and terminal job
metadata are retained for the configured TTL (one hour by default). Unkeyed 1.0 jobs keep the old drop-on-fetch behavior.
