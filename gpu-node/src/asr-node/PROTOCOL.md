# opencode-asr wire protocol, version 1.3

**Changes in 1.3** (2026-12-03, additive):

- Flag `TOKEN_BUDGET` (5.5): the model stopped at its token limit, so `text` may end early. The daemon
  decodes such a segment once more with the model's whole limit before it says so; the flag is set only when
  the text is still cut after that. (Before 1.3 the engine set this flag and the daemon dropped it.)
- A segment in which the detector heard speech for less than `gates.min_speech_ms` (config; 160 ms as
  installed) is not decoded: its `final` has `"text":"","tier":null,"model":null,"identity":null,
  "flags":["NO_SPEECH"]`, no `error` precedes it and it has no `reason` (5.5). In a one-shot `result` such a
  segment is listed the same way.
- Audio shorter than `gates.prompt_min_ms` (config; 1,500 ms as installed) is decoded without the vocabulary
  prompt (5.1).
- Log keys `flags` (the flags of a segment as one word, joined by `.`) and `speech_ms` (11).
- The fake daemon's `state.speech` follows the loudness of the audio, with `--speech always|never` (12).

A client written against 1.2 keeps working: it sees one flag it does not know (5.5: clients ignore those)
and, for a segment that is too short, the empty final it already knows from `NO_SPEECH`.

**Changes in 1.2** (2026-11-13, additive; the installed service uses all of them). Later the
same day, without a version change: the guard's limits are 86 °C core / 84 °C memory
(back at 80 / 78 °C) instead of 80 / 60 °C, and `status.guard` has the added fields
`core_c`, `memory_c`, `memory_limit_c`, `memory_resume_c`, `interval_s`, `max_core_c`,
`max_memory_c` (7).

- The installed daemon has **one tier, the GPU model, and no fallback** (`welcome.tiers`
  lists only `gpu`; the capability `fallback` is absent). Section 5.8 says what a
  session does while that model is not READY: a typed state and no text.
- **Partials come from the GPU model** (`partial.tier` is `"gpu"`) and carry a new field
  `stable`: the prefix of `text` that did not change between the last two decodes
  (5.4). Capability `stable_partials`. The first partial of a segment comes once about
  900 ms of it exist (the segment begins about 400 ms before the speech), then one per about 480 ms of new audio.
- `final.reason` and `error.reason` (5.5, 5.8): why a segment got no text
  (`GPU_EVICTED`, `GPU_HOT`, `GPU_LOST`, `GPU_LOADING`, `GPU_ERROR`, `GPU_UNAVAILABLE`).
- `start` with `"tier":"cpu"` is refused (`ASR_ENGINE_UNAVAILABLE`) by a daemon without a
  CPU tier; `start` with `"tier":"auto"` is accepted while the GPU model is not READY.
- The fake daemon mirrors this with `--gpu-only` (section 12).

A client written against 1.1 keeps working: it sees `tier:"gpu"` on partials, one more
field, and finals with `tier:null` and the flag `FAILED` it already knows.

Changes in 1.1 over 1.0 (additive, as section 3 allows): reasons `GPU_HOT` and `GPU_LOST`
(5.3, 5.5, 5.7), the `guard` object in `status` (7), `reason` on tier entries (4),
log keys `temp_c` and `power_w` (11). A client written against 1.0 keeps working: it
sees two reason strings it does not know on an otherwise unchanged message.

This is the contract between the ASR daemon (`asrnode/server.py`, on Debian) and its
clients: the terminal voice-input plugin (streaming sessions), the evidence path
(one-shot clips) and a GPU scheduler (lease calls). `asrnode/fake.py` implements all of
it with scripted text and no model; `asrnode/client.py` is a reference client.
`asrnode/protocol.py` holds the constants below; if this text and that file disagree,
that is a bug in one of them.

Key words: **must** is a requirement; **may** is allowed; anything not described is
reserved.

## 1. Transport

- A Unix domain stream socket. Default path `$XDG_RUNTIME_DIR/opencode-asr/asr.sock`;
  the directory is mode 0700 and the socket 0600. There is no TCP listener. A remote
  client reaches it through an SSH stream-local forward to the same path.
- Socket permissions are not the access control: over an SSH forward, any process of
  the same user on the client host can connect. Every connection therefore carries a
  bearer token (section 3).
- Each direction is a sequence of frames:

  ```
  +------+----------------+------------------+
  | type | length (u32be) | payload          |
  +------+----------------+------------------+
    1 B        4 B           `length` bytes
  ```

  | type | byte | payload |
  |---|---|---|
  | `J` | 0x4A | one JSON object, UTF-8, no BOM; at most 65,536 bytes |
  | `A` | 0x41 | raw audio: PCM signed 16-bit little-endian, 16,000 Hz, mono; even length, at most 65,536 bytes |

- Any other type byte, or a length above the limit, loses framing: the server sends
  `error` `BAD_FRAME` or `FRAME_TOO_LARGE` and closes.
- Every JSON object has a string field `type`. Unknown fields **must** be ignored by
  both sides. An unknown `type` from the client is answered with `error`
  `UNKNOWN_MESSAGE` (the connection stays open); an unknown `type` from the server
  **must** be ignored by the client.

## 2. Connection life cycle

```
client                                  server
  | J hello {protocol, token, role}       |
  |-------------------------------------->|
  |                J welcome {…} + J identity (one per loaded tier)
  |<--------------------------------------|
  |  then any number of, one at a time:   |
  |   - a streaming session   (section 5) |
  |   - a one-shot request    (section 6) |
  |   - status / identity / ping / lease  (sections 7, 8)
  | close                                 |
```

- The first frame **must** be `hello`, within 5,000 ms of connecting (`HELLO_TIMEOUT`).
- One connection carries at most one open session or one-shot request at a time.
  Sessions may follow each other on the same connection. Clients that need two at
  once open two connections (the daemon-wide limit is in `welcome.limits`).
- Closing the connection during a session or request is the same as `cancel`.
- A connection with no open session and no frame for 120,000 ms is closed by the
  server. `ping` keeps it open.

## 3. Hello, bearer token, version negotiation

Client:

```json
{"type":"hello","protocol":[1],"token":"<bearer>","role":"client",
 "client":{"name":"opencode-voice","version":"0.1.0"}}
```

- `protocol`: the major versions the client speaks, as a list of integers.
- `token`: the bearer token. The daemon reads its tokens from files (mode 0600) and
  compares in constant time. A wrong or missing token gets `error` `UNAUTHORIZED` and
  a close, with no further detail.
- `role`: `"client"` (default) or `"scheduler"`. Lease calls need the scheduler token,
  a second secret; the client token used with `role:"scheduler"` is `UNAUTHORIZED`.
- `client.name` and `client.version` are optional, `[A-Za-z0-9._-]{1,64}`; they are
  the only client-supplied strings the daemon logs.

Server:

```json
{"type":"welcome","protocol":{"major":1,"minor":3},
 "server":{"name":"opencode-asr","version":"0.1.0","instance":"d-7f3a9c"},
 "capabilities":["stream","vocabulary","oneshot","partials","stable_partials","lease"],
 "limits":{"max_json_bytes":65536,"max_audio_frame_bytes":65536,
           "max_session_ms":300000,"max_clip_ms":300000,"max_segment_ms":30000,
           "max_backlog_ms":30000,"idle_audio_timeout_ms":10000,
           "finalize_timeout_ms":20000,"max_sessions":2,
           "max_vocabulary_terms":100,"max_vocabulary_bytes":2048},
 "tiers":[{"tier":"gpu","state":"READY","model":"<name>","identity":"<64 hex>","vocabulary":"prompt"}],
 "lease":null}
```

(This is the installed form: one GPU tier. A daemon configured with a CPU fallback tier
also lists `{"tier":"cpu",…}` and offers `fallback`.)

Negotiation rules:

- The server picks the highest major present in both lists. If there is none it sends
  `error` `PROTOCOL_UNSUPPORTED` with `"supported":[1]` and closes.
- Within a major version, changes are additive only: new optional fields, new server
  message types, new capability strings, new error codes. `minor` counts them. A
  client **must** handle an unknown error code by its `retryable` and `fatal` flags
  alone, and **must** test `capabilities` before relying on an optional feature.
- Removing or changing the meaning of anything needs a new major version.
- `limits` are the server's actual limits for this connection; clients **must** use
  these numbers and not the ones printed in this document.
- `server.instance` changes at every daemon start.

## 4. Tiers, worker states and identity

- A **tier** is `"gpu"` (the strong model in its own worker process on the GPU) or
  `"cpu"` (the small fallback model). Every `partial`, `final` and one-shot segment
  names the tier and model that produced it.
- Worker states (per tier, in `welcome.tiers`, `state.worker` and `status`):
  `UNLOADED`, `LOADING`, `READY`, `BUSY`, `RELEASING`, `ERROR`.
- `vocabulary` per tier says how a vocabulary list is used: `"prompt"` (context
  prompt), `"hotword"` (decoder biasing) or `"none"` (accepted and ignored).
- A tier entry may carry `reason`, saying why it is not READY: `GPU_LOADING`,
  `GPU_EVICTED`, `GPU_UNAVAILABLE`, `GPU_ERROR`, `GPU_HOT`, `GPU_LOST`, `ENGINE_OOM`,
  `IDLE`.

### 4.1 Identity record

```json
{"type":"identity","tier":"gpu","digest":"<64 hex>",
 "engine":"<engine name>","model":"<model name>","model_revision":"<repo revision>",
 "model_manifest_sha256":"<64 hex>","code_sha256":"<64 hex>","lock_sha256":"<64 hex>",
 "dtype":"float16","device":{"kind":"cuda","uuid":"GPU-…","name":"Tesla V100-SXM2-16GB"},
 "decoding":{"…":"every setting that changes output"},
 "timestamp_basis":"vad_segment_bounds","loaded_at":"2026-11-12T15:04:05Z"}
```

- `model_manifest_sha256` is the sha256 of the sorted list `path<TAB>size<TAB>sha256`
  of every file in the model directory (the weights are a directory, not one file).
- `code_sha256` covers the daemon's Python sources; `lock_sha256` the pinned
  dependency lockfile.
- `digest` is the sha256 of the canonical JSON of all fields above except `type`,
  `digest` and `loaded_at`. Two results with the same `identity` came from the same
  weights, code, dependencies, precision, device and decoding settings.
- `timestamp_basis` states what `start_ms`/`end_ms` mean:

  | value | meaning |
  |---|---|
  | `vad_segment_bounds` | bounds of a voice-activity segment on the client's sample clock; not word times, not reported by the model |
  | `clip_bounds` | no segmentation was done; the times are the bounds of the submitted audio |
  | `model_native` | reserved: times reported by the recognition model |
  | `forced_alignment` | reserved: times from a separate alignment model |

- The server sends one `identity` per loaded tier right after `welcome`, again
  whenever a tier's record changes (reload, eviction, return), and on request
  (`{"type":"identity"}`; the answer is one `identity` per tier, an `UNLOADED` tier
  answers with `"digest":null`).
- For the evidence path: `asr_model_sha256` = `model_manifest_sha256`,
  `asr_binary_sha256` = sha256 of `code_sha256 + lock_sha256` as given in
  `runtime_sha256` of the one-shot `result` (section 6).

## 5. Streaming session

### 5.1 start

```json
{"type":"start","session":"v-01JD3","language":"zh",
 "vocabulary":["OpenCode","MCP","tmux"],"partials":true,"tier":"auto",
 "audio":{"format":"pcm_s16le","sample_rate":16000,"channels":1}}
```

| field | values | default |
|---|---|---|
| `session` | client-chosen id, `[A-Za-z0-9._-]{1,64}`; echoed in every message of the session | server-assigned |
| `language` | hint: `"auto"`, `"zh"`, `"en"` (others → `UNSUPPORTED_LANGUAGE`). `"zh"` means Mandarin that may contain English words | `"auto"` |
| `vocabulary` | list of terms the speaker is likely to say; at most `max_vocabulary_terms` items and `max_vocabulary_bytes` UTF-8 bytes in total (`VOCABULARY_TOO_LARGE`). Not used for audio shorter than the daemon's `gates.prompt_min_ms` (1.3): with little to hear, a model writes the prompt's own words | `[]` |
| `partials` | `false` suppresses `partial` messages | `true` |
| `tier` | `"auto"` (GPU when it is READY, else CPU), `"gpu"` (fail with `ASR_ENGINE_UNAVAILABLE` if the GPU tier cannot serve at start), `"cpu"` | `"auto"` |
| `audio` | only the values shown are accepted (`UNSUPPORTED_FORMAT`) | as shown |

The server answers with a `state` message (5.3) whose `phase` is `LISTENING`, or with
an `error`. Audio frames sent before that answer are accepted and belong to the
session.

### 5.2 Audio

- `A` frames. The intended frame is 20 ms = 320 samples = 640 bytes; any even length
  up to the limit is accepted. An odd length ends the session with `BAD_AUDIO_FRAME`.
- The session clock is the count of samples received: sample `n` is at
  `n / 16` ms. All `*_ms` times in session messages are on this clock, never wall
  time.
- An `A` frame with no open session is answered once with `error` `NO_SESSION` and
  then dropped silently until a session starts.

### 5.3 state

```json
{"type":"state","session":"v-01JD3","phase":"LISTENING","tier":"gpu","worker":"READY",
 "degraded":false,"reason":null,"speech":true,
 "audio_ms":7420,"remaining_ms":292580,"backlog_ms":40}
```

- `phase`: `LISTENING` → `FINALIZING` → `ENDED`. For one-shot requests: `QUEUED`,
  `DECODING`.
- `tier`: the tier that will produce the next final. `degraded` is true when that is
  not the tier the session asked for; `reason` then holds a code: `GPU_EVICTED`,
  `GPU_LOADING`, `GPU_ERROR`, `GPU_UNAVAILABLE`, `GPU_HOT` (the card reached its
  temperature limit and is resting) or `GPU_LOST` (the card does not answer).
- `speech`: whether the voice-activity detector currently hears speech.
- `remaining_ms`: audio time left before the session length limit.
- `backlog_ms`: audio received but not yet processed (section 9).
- Sent on every change of `phase`, `tier`, `degraded`, `worker` or `speech`, and at
  least once per second while `LISTENING`. In a session, `worker` shows `READY`
  for a worker that is ready or busy with a request.

### 5.4 partial

```json
{"type":"partial","session":"v-01JD3","segment":2,"rev":5,
 "text":"把 media-analysis 的模型换到 Debian 的","stable":"把 media-analysis 的模型换到",
 "tier":"gpu","start_ms":5120,"audio_ms":7420}
```

- `stable` (1.2; present when the capability `stable_partials` is offered): a prefix of
  `text`, character for character. It holds the units (CJK characters, Latin words,
  punctuation) that were the same in the previous partial of this segment, never the
  last unit of the current one (it may be a word cut off mid-way). It is empty for the
  first partial of a segment. It is a strong hint, not a promise: a later partial, and
  the final, may still differ. Suggested display: `stable` in the normal partial
  style, the rest of `text` dimmer.
- With GPU partials the model decodes the open segment from its start up to
  `audio_ms` again each time, so every partial is the best current reading of the whole
  segment so far.
- The whole current hypothesis for the **open** segment. It replaces any earlier
  partial with the same `segment`; it is not a delta. `rev` rises by at least one.
- Partial text is level-independent: it carries nothing about loudness, and the
  daemon sends no audio levels at all. A waveform is the client's job, drawn from its
  own capture.
- A partial may be the empty string. A partial may come from a different tier than
  the final for the same segment. At most 5 per second.
- Partials are advisory. Only finals are results.
- Finals take decoding time, so a `partial` for segment n+1 may arrive before the
  `final` for segment n. Clients key what they show by `segment`.

### 5.5 final

```json
{"type":"final","session":"v-01JD3","segment":2,
 "text":"把 media-analysis 的模型换到 Debian 的 V100 上，",
 "start_ms":5120,"end_ms":9840,"tier":"gpu","model":"<name>","identity":"<64 hex>",
 "fallback":false,"fallback_reason":null,"language":"zh",
 "decode_ms":412,"timestamp_basis":"vad_segment_bounds","flags":[]}
```

- Sent once per closed segment, in order; `segment` starts at 0 and has no gaps.
  After it, no further `partial` for that segment is sent and the final is never
  revised.
- The session text is the concatenation of the `text` of all finals in order, with
  no separator: the server puts a leading space into `text` where one is needed
  (Latin letter or digit on both sides of the joint).
- `reason` (1.2) is present on a `FAILED` final when the segment got no text because the
  GPU model was not available (5.8).
- `text` may be empty (a segment the detector opened on noise). `flags` explains:

  | flag | meaning |
  |---|---|
  | `NO_SPEECH` | the engine found no speech; `text` is empty |
  | `SUPPRESSED_REPETITION` | a looping output was cut; `text` holds what came before the loop |
  | `FORCED_CUT` | the segment hit `max_segment_ms` and was cut without a pause |
  | `FAILED` | no permitted tier could decode it; `text` is empty and an `error` precedes this message |
  | `TOKEN_BUDGET` | (1.3) the model stopped at its token limit, also when asked again with its whole limit: `text` may end before the speech does |

- (1.3) A segment with too little speech in it (under the daemon's `gates.min_speech_ms` of frames the detector
  took for speech; never the two parts of a forced cut) is not decoded at all: `text` is empty, `tier`, `model`
  and `identity` are null, `flags` is `["NO_SPEECH"]`, `decode_ms` is 0. No `error` precedes it and it carries
  no `reason`: nothing failed.

- Clients ignore flags they do not know.
- `fallback` is true when the segment was decoded by a tier other than the one the
  session was using when the segment opened; `fallback_reason` is then
  `GPU_EVICTED`, `GPU_LOADING`, `GPU_ERROR`, `GPU_UNAVAILABLE`, `GPU_HOT`,
  `GPU_LOST`, `ENGINE_FAILED` or `ENGINE_OOM`.
- `identity` is the digest of the identity record of the tier that produced the text.

### 5.6 stop, cancel, end

- `{"type":"stop"}`: no more audio follows. The server sends `state` with phase
  `FINALIZING`, closes the open segment at the last sample received, sends the
  remaining finals and then `end`. If that takes longer than `finalize_timeout_ms`
  the server sends `error` `FINALIZE_TIMEOUT` and `end` with reason `error`.
- `{"type":"cancel"}`: discard. The server drops buffered audio and pending decodes,
  sends no further `partial` or `final`, and sends `end` with reason `cancelled`.
- `end` is always the last message of a session:

  ```json
  {"type":"end","session":"v-01JD3","reason":"stopped","error":null,
   "segments":3,"audio_ms":9840,"dropped_ms":0,"tiers_used":["gpu"]}
  ```

  | reason | when |
  |---|---|
  | `stopped` | after `stop`; every segment has its final |
  | `cancelled` | after `cancel` or a closed connection |
  | `max_length` | `max_session_ms` of audio was received: the server finalises what it has, exactly as for `stop`, and ignores later audio (counted in `dropped_ms`) |
  | `idle_timeout` | no audio frame for `idle_audio_timeout_ms` while `LISTENING`; finalised as for `stop` |
  | `error` | the session could not continue; `error` holds the code, and an `error` message came first |
  | `shutdown` | the daemon is stopping; finalised as for `stop` when time allows |

### 5.7 When the GPU model leaves during a session

The GPU model can be evicted by a lease (section 8), fail, be reloading, or be taken
off the card by the daemon's own guard: the daemon reads the card's core and memory
temperatures and its health every 10 s (every 2 s from 75 °C on), unloads the model
when the core reaches 86 °C or the memory 84 °C (`GPU_HOT`, back once the core is at
80 °C and the memory at 78 °C; the V100 itself slows down at 87 °C; back by
itself once the card has cooled) and when the card stops answering (`GPU_LOST`). A
session is never dropped for any of these reasons while the CPU tier works:

1. The server sends `state` with `"tier":"cpu","degraded":true,"reason":"GPU_EVICTED"`
   (or `GPU_ERROR`, `GPU_LOADING`, `GPU_HOT`, `GPU_LOST`).
2. The open segment, and every later segment until the GPU tier is READY again, is
   decoded by the CPU tier. Each such `final` says so itself:
   `"tier":"cpu","fallback":true,"fallback_reason":"GPU_EVICTED"`, with the CPU
   model's name and identity.
3. Finals already sent are not revised when the GPU returns. The next segment that
   opens after the GPU tier is READY uses it again, announced by a `state` with
   `"tier":"gpu","degraded":false`.
4. If the CPU tier is unavailable too, the server sends `error`
   `ASR_ENGINE_UNAVAILABLE` (`retryable` true, with `retry_after_ms`) and ends the
   session with reason `error`. The client still holds its audio and may retry.
5. A session started with `"tier":"gpu"` behaves the same way once it is running;
   the strict choice only applies at `start`.

### 5.8 A daemon without a fallback tier (the installed form since 1.2)

When `welcome.capabilities` has no `fallback`, there is only the GPU tier. While it is not
READY:

1. `state` has `"tier":null,"degraded":true` and `reason` says why: `GPU_LOADING` (the
   model is being loaded, at start or after a lease), `GPU_EVICTED` (a lease holds the
   card), `GPU_HOT` (the card reached its temperature limit and is resting),
   `GPU_LOST` (the card does not answer), `GPU_ERROR`, `GPU_UNAVAILABLE`. A client can
   show this as the state of the V100. No partials are sent.
2. The session goes on: audio is still received and segmented.
3. A segment that closes while the reason is `GPU_LOADING` waits for the model, up to
   15 s, and then gets its text from the GPU as usual (later than normal).
4. A segment that closes for any other reason, or whose wait runs out, gets no text:
   `error` `ASR_ENGINE_UNAVAILABLE` (`retryable` true, `reason`, `segment`,
   `retry_after_ms`), then its `final` with `"text":"","tier":null,"flags":["FAILED"]`
   and the same `reason`. The client still holds that audio and may send it again as a
   one-shot request once the model is back.
5. When the model is READY again, `state` says `"tier":"gpu","degraded":false`; segments
   that close from then on (including one that was open during the outage: its audio
   is all there) are decoded by it.
6. One-shot requests never fall back: `allow_fallback` has no effect.

## 6. One-shot request (whole clip)

```json
{"type":"transcribe","request":"r-17","language":"auto","vocabulary":[],
 "tier":"gpu","allow_fallback":false,"segmentation":"vad",
 "audio":{"format":"pcm_s16le","sample_rate":16000,"channels":1,"bytes":960000}}
```

followed by `A` frames whose payloads total exactly `audio.bytes`.

| field | values | default |
|---|---|---|
| `request` | client-chosen id, same alphabet as `session` | server-assigned |
| `audio.bytes` | exact PCM byte count, even, at most `max_clip_ms` × 32 (`CLIP_TOO_LONG`) | required |
| `tier` | `"gpu"`, `"cpu"`, `"auto"` | `"gpu"` |
| `allow_fallback` | `false`: only the named tier may answer; if it cannot, the request fails with `ASR_ENGINE_UNAVAILABLE` or, when a lease took the model during the request, `GPU_EVICTED`; nothing partial is returned. `true`: as in 5.7, per segment | `false` |
| `segmentation` | `"vad"` (split at pauses; times are `vad_segment_bounds`) or `"none"` (one segment; `clip_bounds`; refused with `CLIP_TOO_LONG` above `max_segment_ms`) | `"vad"` |
| `vocabulary` | as in 5.1. The evidence path must send none | `[]` |

The server sends `state` messages with phase `QUEUED` then `DECODING` (at least every
5,000 ms, so a caller that waits in slices sees progress), then exactly one of
`result` or `error`:

```json
{"type":"result","request":"r-17","status":"TRANSCRIBED","audio_ms":30000,
 "pcm_sha256":"<64 hex of the PCM bytes received>",
 "text":"…","timestamp_basis":"vad_segment_bounds",
 "segments":[{"segment":0,"start_ms":480,"end_ms":6210,"text":"…","tier":"gpu",
              "model":"<name>","identity":"<64 hex>","fallback":false,
              "fallback_reason":null,"language":"zh","decode_ms":390,"flags":[]}],
 "identities":{"<64 hex>":{"…identity record without type…":""}},
 "runtime_sha256":"<64 hex>","queue_ms":12,"decode_ms":390}
```

- `status`: `TRANSCRIBED` (at least one segment with text) or `NO_SPEECH` (none).
  `NO_SPEECH` is a statement about the detector and the model, not proof of silence.
- `pcm_sha256` lets the caller check that the daemon decoded the bytes it sent. It is
  returned to the caller and not logged.
- `cancel` during a request discards it; the answer is `error` `CANCELLED`.
- Sending fewer bytes than announced and then another JSON message fails the request
  with `CLIP_INCOMPLETE`.

## 7. Small requests

| client sends | server answers |
|---|---|
| `{"type":"ping","id":"…"}` | `{"type":"pong","id":"…"}` |
| `{"type":"identity"}` | one `identity` per tier |
| `{"type":"status"}` | `{"type":"status","tiers":[…as in welcome…],"lease":null,"sessions":1,"queue":0,"uptime_ms":…,"vram":{"cap_mib":…,"peak_mib":…},"last_load_ms":{"gpu":…,"cpu":…},"guard":{"state":"OK"|"HOT"|"LOST","temp_c":…,"core_c":…,"memory_c":…,"power_w":…,"limit_c":86,"resume_c":80,"memory_limit_c":84,"memory_resume_c":78,"interval_s":10|2,"max_temp_c":…,"max_core_c":…,"max_memory_c":…}}` (`guard` is null when the GPU tier is not watched; `temp_c` is the hotter of core and memory; `memory_limit_c` is null when the card reports no memory temperature; the values shown are the installed ones and are read from here, not assumed) |

## 8. Lease: asking the ASR model to leave the GPU and come back

For a scheduler that needs the whole card for a vision model. Needs
`role:"scheduler"` (otherwise `FORBIDDEN`). The lease is keyed by GPU UUID.

```json
{"type":"lease_acquire","gpu_uuid":"GPU-xxxxxxxx-…","holder":"vision-scheduler",
 "ttl_ms":600000}
{"type":"lease_renew","lease":"L-5b1c","ttl_ms":600000}
{"type":"lease_release","lease":"L-5b1c"}
```

- `lease_acquire`: the daemon lets the current decode finish (at most 3,000 ms, then
  the worker is killed), moves the GPU worker `RELEASING` → `UNLOADED` (the worker
  process exits, so its memory really returns to the driver) and answers

  ```json
  {"type":"lease","lease":"L-5b1c","state":"GRANTED","gpu_uuid":"GPU-…",
   "holder":"vision-scheduler","expires_in_ms":600000,"release_ms":840}
  ```

  only after the worker process has exited. Errors: `GPU_UUID_MISMATCH` (the daemon's
  model is not on that GPU), `LEASE_HELD` (another holder has it; `retry_after_ms`),
  `LEASE_TOO_LONG` (`ttl_ms` above 3,600,000).
- While a lease is held the GPU tier is `UNLOADED`, `welcome.lease`/`status.lease`
  show `{"holder","gpu_uuid","expires_in_ms"}`, sessions run on the CPU tier and say
  so (5.7), and one-shot requests with `allow_fallback:false` fail with
  `ASR_ENGINE_UNAVAILABLE` and a `retry_after_ms`.
- `lease_release`, or expiry of `ttl_ms`, answers `{"type":"lease","state":"RELEASED",…}`
  and starts loading the GPU model again (`LOADING` → `READY`). The answer does not
  wait for the load. If the load fails because the memory is still taken, the tier
  stays `UNLOADED` with reason `GPU_UNAVAILABLE` and the daemon retries with a
  growing delay (5 s to 60 s). It never kills or signals another process.
- `lease_renew` extends the lease; `LEASE_UNKNOWN` if it has expired.
- A holder that disappears is covered by the TTL only; closing the scheduler's
  connection does not release the lease.

## 9. Back-pressure

**Client to server (audio).**
- During a streaming session the server always keeps reading the socket, so `stop`
  and `cancel` are never stuck behind audio.
- Audio that has arrived but has not been processed is the backlog, reported as
  `backlog_ms` in every `state`. A live microphone produces 1 s of audio per second
  and the backlog stays near zero. A client that replays buffered audio may send
  faster than real time as long as the backlog stays under `max_backlog_ms`.
- When the backlog passes `max_backlog_ms` the server sends `error`
  `BACKPRESSURE_OVERFLOW` (`retryable` true), finalises the audio it accepted, counts
  the rest in `end.dropped_ms` and ends the session with reason `error`. A client
  should slow down when `backlog_ms` passes half the limit.
- In a one-shot request the server reads the clip as fast as the client writes it;
  the clip size is bounded by `max_clip_ms`.

**Server to client (text).**
- The server queues outbound messages per connection. If the client reads slowly,
  queued `partial` messages for the same segment and queued periodic `state`
  messages are replaced by the newest one. `final`, `end`, `result`, `error`,
  `identity` and `lease` are never dropped or replaced.
- If more than 1 MiB is queued, or a queued message has waited 10,000 ms, the server
  closes the connection. The client reconnects; it still has its audio.

**Daemon-wide.**
- At most `max_sessions` streaming sessions run at once; one more `start` gets
  `SERVER_BUSY` with `retry_after_ms`. One-shot requests queue behind each other
  (queue length 8, then `SERVER_BUSY`). Streaming segments are decoded before queued
  one-shot work.

## 10. Errors

```json
{"type":"error","code":"GPU_EVICTED","message":"English, for logs and developers",
 "retryable":true,"retry_after_ms":2000,"fatal":false,"session":"v-01JD3"}
```

- `code` is stable and upper-case; clients switch on it. `message` may change.
- `retryable`: the same request can succeed later without the client changing
  anything. `retry_after_ms` (optional) is the earliest sensible time.
- `fatal`: the server closes the connection after this message.
- `session` / `request`: present when the error belongs to one.

| code | retryable | fatal | meaning |
|---|---|---|---|
| `HELLO_TIMEOUT` | yes | yes | no `hello` in time |
| `UNAUTHORIZED` | no | yes | missing or wrong token |
| `FORBIDDEN` | no | no | the call needs the scheduler role |
| `PROTOCOL_UNSUPPORTED` | no | yes | no common major version; `supported` lists the server's |
| `BAD_FRAME` | no | yes | unknown frame type or malformed frame |
| `FRAME_TOO_LARGE` | no | yes | frame above the limit |
| `BAD_MESSAGE` | no | no | JSON does not parse, is not an object, or a field has a wrong type or value; `field` names it |
| `UNKNOWN_MESSAGE` | no | no | unknown `type` |
| `NO_SESSION` | no | no | audio, `stop` or `cancel` without an open session |
| `SESSION_ALREADY_OPEN` | no | no | `start` or `transcribe` while one is open on this connection |
| `UNSUPPORTED_FORMAT` | no | no | audio format other than PCM16 16 kHz mono |
| `UNSUPPORTED_LANGUAGE` | no | no | language hint not offered |
| `VOCABULARY_TOO_LARGE` | no | no | vocabulary above the limits |
| `BAD_AUDIO_FRAME` | no | no | odd-length audio frame; the session ends |
| `CLIP_TOO_LONG` | no | no | one-shot clip above `max_clip_ms`, or unsegmented above `max_segment_ms` |
| `CLIP_INCOMPLETE` | no | no | fewer audio bytes than announced |
| `CANCELLED` | no | no | the one-shot request was cancelled by the client |
| `SERVER_BUSY` | yes | no | session or queue limit reached |
| `BACKPRESSURE_OVERFLOW` | yes | no | backlog above `max_backlog_ms`; the session ends |
| `ASR_ENGINE_UNAVAILABLE` | yes | no | no permitted tier can serve |
| `GPU_EVICTED` | yes | no | one-shot only, `allow_fallback:false`: a lease took the model during the request |
| `ENGINE_FAILED` | yes | no | decoding failed on every permitted tier; in a session the segment gets a `FAILED` final and the session continues |
| `ENGINE_OOM` | yes | no | the GPU worker ran out of memory twice (one automatic restart is tried first) |
| `FINALIZE_TIMEOUT` | yes | no | finals did not arrive within `finalize_timeout_ms` after `stop` |
| `SHUTTING_DOWN` | yes | yes | the daemon is stopping |
| `INTERNAL` | yes | no | a bug; the session or request ends |
| `GPU_UUID_MISMATCH` | no | no | lease for a GPU the daemon does not use |
| `LEASE_HELD` | yes | no | another holder has the lease |
| `LEASE_UNKNOWN` | no | no | no such lease, or it expired |
| `LEASE_TOO_LONG` | no | no | `ttl_ms` above the maximum |

## 11. What the daemon writes down

The daemon's log is one JSON object per line with an allow-list of keys, enforced in
code (`protocol.LOG_KEYS`; a record with any other key is refused by the logger):

`ts`, `event`, `instance`, `conn`, `role`, `client_name`, `client_version`, `session`,
`request`, `segment`, `tier`, `model`, `identity`, `worker_state`, `phase`, `reason`,
`code`, `lease`, `holder`, `gpu_uuid`, `audio_ms`, `decode_ms`, `queue_ms`,
`load_ms`, `release_ms`, `backlog_ms`, `dropped_ms`, `duration_ms`, `segments`,
`vram_mib`, `pid`, `exit_code`, `temp_c`, `power_w`, `flags`, `speech_ms`.

That is: durations, counts of segments, ids, state names, error codes, a segment's flags
(as one word, for example `NO_SPEECH.FORCED_CUT`) and how long the detector heard speech in
it, and the card's temperature and power draw. The daemon
never writes audio, audio hashes, transcript text (partial or final), vocabulary
terms, tokens or error messages that quote any of these, to its log, to disk or to
standard output, and it keeps audio and text in memory only for the life of the
session or request. Engine libraries are run with their own text logging off. The
service unit sets `LimitCORE=0`.

## 12. The fake daemon

```
python3 -m asrnode.fake --socket /tmp/x/asr.sock --token-file /tmp/x/token --new-token
python3 -m asrnode.client --socket /tmp/x/asr.sock --token-file /tmp/x/token stream clip.wav --realtime
```

- Speaks this protocol completely; needs only the Python standard library.
- `--gpu-only` mirrors the installed service (1.2): one tier, partials with `tier:"gpu"`
  and `stable`, and no text while the GPU is away (5.8). Without it the fake behaves
  like a daemon with a CPU fallback tier (1.1).
- For any PCM it receives it plays a script: every 320 ms of audio a longer partial
  (tier `cpu`, lower-case and unpunctuated, so the replacement by the final is
  visible), every 2,400 ms a final (tier `gpu`). `--script FILE.json` replaces the
  built-in sentences: `{"segments":[{"final":"…","draft":"…"}]}`.
- `--scheduler-token-file` enables the lease calls; a granted lease moves the fake to
  the CPU tier exactly as in 5.7. `--evict-at-ms N` does the same by itself at audio
  time N of every session, for `--evict-for-ms M`.
- `--consume-rate R` limits how fast the fake processes audio (R × real time), to
  provoke `BACKPRESSURE_OVERFLOW`; `--decode-delay-ms` delays finals;
  `--fail-segment K` makes segment K fail (`ENGINE_FAILED` plus a `FAILED` final);
  `--no-cpu` removes the CPU tier (`ASR_ENGINE_UNAVAILABLE` under eviction).
- The text it returns has nothing to do with the audio.
- `state.speech` (1.3) follows the loudness of the audio (a sample at -40 dB below full scale or louder, held
  for 300 ms) and a `state` is sent when it changes, as the daemon does for its detector. `--speech always`
  says speech whenever a segment has audio (the fake before 1.3 computed this and never sent it);
  `--speech never` stands for sound the real detector does not take for speech.
