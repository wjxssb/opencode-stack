# Qwen4-35B-A3B NVFP4 on Strata (local port, branch `qwen4-35b-a3b-nvfp4`)

Qwen4-35B-A3B (`Qwen4MoeForConditionalGeneration`, model_type `qwen4_moe`) is the architecture Qwen3.8-Flash-Next already
used, at another size: hidden 2048, 40 layers (30 Gated DeltaNet + 10 Qwen Sparse Attention), 16/2 attention heads, 32 GDN
value heads, hyper-connections of rank 256, 256 experts top-8 + 1 shared, expert FF 512, n-gram (PLE) table of 160M rows x 128
at layer 1, one MTP layer, native 1,048,576-token context (rope theta 1e7, no scaling). Upstream's `q4_lite` geometry is that
shape, so the port is: the engine built with `-DSTRATA_GEOMETRY=q4_lite`, the converters taught the Qwen4 names and formats,
and the places that still assumed Flash-Next fixed. Measured on 2 x RTX 5070 Ti 16 GB (sm_120, PCIe 4.0 x8 each),
Ryzen 7 7745HX, 61 GiB RAM, WD_BLACK SN850X, CUDA 13.3.1, Linux 7.0.

## Production (since 2026-12-03 23:23 PST)

Qwen4 is the active profile of the local model switcher (`qwen-switch`, registry
`/home/frank/local-inference-production/qwen-models.json`, profile `qwen4-strata`): `qwen4-strata.service` +
`qwen4-strata-watchdog.service` (copies in `deploy/qwen4/`, config `/home/frank/strata-bench/qwen4/production/qwen4-strata.json`),
enabled under `ai-stack.target`, guarded by the gaming marker. The gateway (127.0.0.1:18080, and the compat ports 18081/18094)
serves it as `qwen4-35b-a3b`; OpenCode keeps using `local-qwen-auto/qwen` (4 admission slots, 2,097,152-token K/V budget, output
131,072; effort variants none/low/medium/high/xhigh map to Qwen4's off/low/high/high/xhigh - Qwen4 has no "medium"); engmem's
gate and bank route to it; legacy names (`flash`, `flash-next`, `qwen-27b`, ...) resolve to it. Vision: Qwen4's own ViT
(`mmproj-qwen4-35b-a3b-bf16.gguf`, `nvfp4_convert.py --mmproj`), encoder on the CPU.

Qwen3.8-Flash-Next (`qwen-flash`) is sealed: disabled, stopped, files untouched (`Strata/SEALED.md`). Rollback:
`qwen-switch switch qwen-flash`; the configs from before the switch are in `/home/frank/strata-bench/qwen4/production/backup-*`.
Daily use: `gpu-mode free` / `gpu-mode model` (deploy/qwen4/stop.sh / start.sh call them).

Checked after the switch: through the gateway text, a thinking variant, the legacy name `flash` and an image (shape, colour
and number read correctly); `opencode run -m local-qwen-auto/qwen` answered (48K-token OpenCode prompt read in ~6 s).

## Weights

`RadixArk/Qwen4-35B-A3B-NVFP4` @ `7d83fac3c8f038eebf69d6373e332853fb5001a7` (46.9 GB, 11 shards; base_model
`Qwen/Qwen4-35B-A3B`): ModelOpt 0.48 NVFP4 (E2M1, E4M3 scale per 16, FP32 weight_scale_2) on the 30,720 routed-expert
linears, the n-gram table FP8 E4M3 with one scale, everything else BF16 byte for byte with the official checkpoint (7 tensors
range-read from `Qwen/Qwen4-35B-A3B@c06f0c19` compared). Chosen over `local-inference-lab/...` (MXFP8 attention/GDN).

## Build and convert

```
cmake -G Ninja -S engine -B build-q4lite -DCMAKE_BUILD_TYPE=Release -DSTRATA_ENABLE_CUDA=ON \
    -DSTRATA_GEOMETRY=q4_lite -DCMAKE_CUDA_ARCHITECTURES=120-real && ninja -C build-q4lite strata
python terminal/tools/nvfp4_convert.py --model <RadixArk dir> --outfile qwen4-35b-a3b-nvfp4.gguf
python terminal/tools/iq_pack.py --gguf qwen4-35b-a3b-nvfp4.gguf --out pack
python terminal/tools/ple_fp8_pack.py --model <RadixArk dir> --out ple-fp8.gguf
python terminal/tools/mtp_local.py --model <RadixArk dir> --out mtp-bf16
python terminal/tools/mtp_pack.py --src mtp-bf16 --experts q8_0 --out mtp-q8_0.gguf && python terminal/tools/mtp_rt.py --gguf mtp-q8_0.gguf --out mtp-rt
python terminal/tools/make_profile.py --no-base --n-layer 40 --n-expert 256 --out profiles/neutral.bin
python terminal/tools/nvfp4_verify_pack.py --model <RadixArk dir> --pack pack --gguf qwen4-35b-a3b-nvfp4.gguf --ple-gguf ple-fp8.gguf
```

What changed for Qwen4:

- `nvfp4_convert.py`: registers `Qwen4MoeForConditionalGeneration` / `...ForCausalLM` on the vendored qwen4exp converter (as
  llama.cpp #33626 does; vendored files untouched), reads the vocabulary from `tokenizer-compat/` (its `tokenizer_class`
  `TokenizersBackend` is transformers 5's; read as `PreTrainedTokenizerFast`), names the pre-tokenizer `qwen4`.
- `strata_tokenizer.py`: pre-tokenizer `qwen4` = the qwen35 rule + ignore_merges (tiktoken). Checked against the official
  tiktoken encoding: 311 texts, 52,559 tokens, 0 differences. `quant_quality.py ids` uses the folder's pre-tokenizer.
- `ple_fp8_pack.py`: an F32 table scale (ModelOpt) besides BF16. `mtp_local.py` (new), `mtp_rt.py` / `make_profile.py`
  take the shape from the files / `--n-layer` instead of Flash-Next's.
- Engine: the trained context for the rope check comes from `<arch>.context_length` when the file names no scaling (was
  Flash-Next's 262144, a false warning at 512K; the rotation itself was already the model's).
- Tests: 23 tests that hardcoded Flash-Next sizes derive them from `kCompiledGeometry` (pass in both shapes).

`nvfp4_verify_pack.py` (new) checks what the engine reads, every tensor: all 30,720 expert projections in `experts.bin`
bit-identical in float32 to the ModelOpt dequantization of the checkpoint; the PLE table's bytes (sha256) and scale; 384 BF16
dense tensors byte-exact (after the converter's GDN V-head reorder); 252 Q8_0 dense tensors 0.67 % mean / 0.93 % max relative
RMS - Strata serves attention, GDN in/out, shared experts, embedding and head as Q8_0 (no BF16 GEMV), a rounding by design.

## Correctness

Teacher-forced log-probabilities (5 x 1,000 tokens: code, docs, English, multilingual, agent) against llama.cpp mainline
(with Qwen4 support) on the same token ids. The model is ill-conditioned: llama.cpp's own GPU and CPU expert paths differ by
top-1 90.7 % / KL 0.095, and a ~1e-7 summation-order change in one Strata kernel moves KL by 0.016. The reference is therefore
llama.cpp with the experts dequantized exactly to F32 and F32 activations (R3):

| vs R3 | top-1 | KL mean | PPL (R3 6.182) |
|---|---:|---:|---:|
| llama.cpp GPU path | 90.91 % | 0.094 | 6.212 |
| llama.cpp CPU path | 94.33 % | 0.045 | 6.316 |
| Strata, 1 GPU | 94.23 % | 0.053 | 6.166 |
| Strata, 2 GPUs, experts in VRAM | 94.21 % | 0.049 | 6.256 |

Prompt path (first-token logits after 256-1000 tokens, 20 prompts): Strata (NVFP4 W4A4 prefill) top-1 20/20, KL mean 0.052,
median 0.0023; llama.cpp GPU 19/20, 0.059, 0.0024. No routed expert is skipped (`STRATA_ROUTE_TAIL_SKIP=0`, counted 0).

## Running: 4 sessions x 524,288 tokens

`deploy/qwen4/`: `start.sh` (transient user unit `qwen4-strata`, 127.0.0.1:8000, model `qwen4-35b-a3b-nvfp4-strata`,
MemoryMax 48G, no swap for it), `stop.sh`, `status.sh` (GPU / RAM / expert statistics), `check.sh` (environment, sizes;
without `--quick` also sha256 against `MANIFEST.sha256`), `qwen4-512k-x4.json`, `opencode-provider.example.jsonc` (a separate provider, only needed off the switcher). Both GPUs must be free (`gpu-mode free`; the live model returns with `gpu-mode model`).

Placement (`qwen4-512k-x4.json`):

- VRAM: layer split 21 (layers 0-20 on GPU0, 21-39 + head + MTP on GPU1); every one of the 10,240 experts resident (5,376 +
  4,864 slots); per session 49,152 K/V cells per QSA layer on the GPU; prompt path does not borrow expert slots
  (`STRATA_PREFILL_LEND_PCT=0`), so no RAM copy of experts is kept (`--resident-budget-gib 1` -> 0.00 GiB pinned).
- RAM: each session's whole 524,288-cell K/V, q4_0 (2.81 GiB per slot + 1.41 GiB solo session), pinned; parked
  conversations capped at 2 GiB (`--conversation-cache-mib 2048`).
- NVMe: the n-gram table (`--ple-io direct`: O_DIRECT row reads on an I/O thread, bounded row cache) - 0.000 GiB of it in
  the page cache before and after every run; experts would be read from `experts.bin` if not resident.
- Scheduling: `--batch 4` (server `"parallel": 4`) in 2 pipelined groups (`--batch-groups 2`: the two cards work on
  different slots at once); MTP drafts on the solo path with `--spec 2`; adaptive tier off (`--adapt-every 100000`: with
  every expert resident there is nothing to swap); thinking capped at 262,144 tokens (Qwen: 262,144 reasoning + 131,072
  answer, ~400K).
- `--expert-stats`: per-expert counts / EMA / hit kinds in `qwen4/run/expert-stats.json` (`status.sh`).

Speed changes against the first working configuration, same weights and kernels, greedy output identical in all 5 checked
streams (`qwen4/tools/speed.py`, short prompts, 512 tokens):

| | solo decode | 4 streams together |
|---|---:|---:|
| first config (adaptive tier, split 20, spec 3) | 164.5 tok/s | 284.5 tok/s (71 per stream) |
| + `--batch-groups 2` | 162.6 | 394.1 (98.5) |
| + `--spec 2` (final) | 172.4 | 390.7 (97.7) |

`--spec 4`: 138 tok/s solo. Solo window pipelining (`STRATA_PW_WITH_BATCH=1`): 154 tok/s solo and one stream's text
changed - not used. Solo decode profile (`STRATA_DECODE_TIMING=1`, spec 3): 12.1 ms per window = 10.1 GPU verify + 1.9
MTP draft + 0.2 commit, CPU experts 0; ~4.3 GB of weights per window at 896 GB/s per card with the two cards in series puts
the verify at ~48 % of bandwidth.

Acceptance on the final configuration (one run, `qwen4/tools/acceptance.py`, results in `qwen4/acceptance/final2/`):

| | result |
|---|---|
| one 499,146-token prompt, 5 needles at 2-97 % depth | all 5 recalled in order; first token 91.6 s (~5,400 tok/s prefill) |
| 4 concurrent ~120K-token prompts, different documents, 2 needles each | each answer has its own codes, none of another's; all 4 done in 86.5 s; all 4 decoding together: 347.5 tok/s total (86.9 per stream); decode goes on while another prompt is read |
| VRAM peak | GPU0 15.4 GiB, GPU1 15.8 GiB of 16.3 |
| RAM | engine RSS <= 20.5 GiB; system MemAvailable >= 21.6 GiB; swap-out 0, swap-in <= 162 MB |
| NVMe | 6.0 GiB read during the 500K request (n-gram rows and expert reads), 3.9 GiB during the concurrent run |
| one session alone, short context | 172 tok/s decode |

## Tuning review (2026-12-04, after Basalt PR #1263 and SGLang's RTX 5090 recipe)

What those two do and where Strata stands, measured on this machine:

| idea | here | result |
|---|---|---|
| hc read split into two kernels (Basalt hc8) | `STRATA_GR_V3`, on by default on sm_120 > 13 GiB | on in production (the bisection of 2026-12-03 saw it act) |
| fused hc up + mix | `STRATA_HC_UPMIX` | on (sm_120 table) |
| int8 hc projections | `STRATA_HC_REQ8` | not available: the engine ignores it under a layer split; rounding-level anyway, would save ~0.3 GB of the ~3.8 GB a window reads (~3 %) |
| wide dense dequant (TTFT) | `STRATA_DEQUANT_WIDE` | does nothing here: only Q4_K/Q5_K/Q6_K/IQ4_XS dense weights; ours are Q8_0/BF16 |
| n-gram table in RAM / page cache | `--ple-io mmap` | same bytes, texts identical; TTFT of a 499K prompt unchanged (91.6 s); decode 176 vs 172 tok/s solo, 404 vs 391 with 4 streams (+2-3 %, about the run-to-run spread); 4.8 GiB more page cache. Kept `direct` |
| larger prompt chunks | `STRATA_NV_CHUNK=16` | 91.8 s, unchanged |
| MTP | `--spec 2` | on; 121-123 of 133-160 drafts accepted in these runs |
| batch identity (Basalt's batch_identity.py) | `deploy/qwen4/tools/identity.py` | 4 prompts alone (MTP) vs as 4 slots vs again: character-identical, with direct and with mmap |

Floor (Basalt's method): per verify window GPU0 reads 1.75 GB and GPU1 2.09 GB at T=2 (attention+GDN 1.4 GB, hyper-connections
0.68 GB BF16, head 0.54 GB, experts ~1.0 GB); at 896 GB/s a card and the two cards in series (layer split) the floor is 4.3 ms
(T=2) / 4.7 ms (T=3). Measured at spec 3: 10.1 ms verify + 1.9 ms draft, ~2.2x the floor. The remaining gap is launch and
small-kernel time and the serial split; the 500K prompt (5,470 tok/s) is bound by long-context attention, not by n-gram reads or
chunk size. No lossless switch found that moves it beyond noise; the next step was kernel-level profiling (below).

## Kernel profile and the router (2026-12-04)

`deploy/qwen4/tools/nsys_capture.sh graph|node OUT` runs the production config under Nsight Systems (2025.x,
`--cuda-graph-trace=node` to see the kernels inside the CUDA graphs) and captures 256 decode tokens after a warm-up. Node-level
result (4.5 s, 936,482 kernels): the cards are busy 66 % / 71 % of the time; GPU time on GPU0: `native_mmvq_multi` 24 %,
**`router_top10_kernel` 15.6 % (17.5 us a call, ~14x what it reads)**, `native_gu_fused` 12 %, `native_down_lds` 9 %,
`gr_up_v3` 8 %, `gr_down_v3` 8 % (GPU1 alike, router 13 %).

The router's cost was its serial parts: an ascending FP64 sum on one thread, k selection passes with two block barriers
each, and a renormalisation that re-reads its weights from global memory. Upstream already had a fast kernel for AMD
(S6, `router_top10_fast_kernel`) that is **bitwise the same by construction**: a tree sum is used only when the bracket
`[tree(1-2^-40), tree(1+2^-40)]` maps to one float `1/sum` (then that float is the serial sum's), otherwise thread 0 runs the
serial sum; the selection runs on one warp from registers with the same tie rule; the renormalisation sums in rank order.
It is now the default on CUDA too for 64 < experts <= 512, k <= 32 (`STRATA_ROUTER_OLD=1`: the old kernel).

- `cuda_router_fast` (tests/cuda/router_fast.cpp): 65,536 rows each of 512/k10 and 256/k8 logits (ties, near-ties, wide
  spreads, all-equal rows, NaN rows) plus the forced serial path: **0 rows differ** in ids or weights. Per single-token call
  on Qwen4's shape 17.48 -> 7.93 us (512/10: 28.67 -> 12.55 us).
- Same binary, same window, old vs new router: solo 150.8 -> 190.7 tok/s, 4 streams 347 -> 427 tok/s; identity.py clean
  in both; the new router's texts equal the production baseline (`speed-final`, `identity-base-direct`) character for
  character.
- Live since 2026-12-04 01:43 PST (engine sha256 5c7a652f..., previous binary in
  `/home/frank/strata-bench/qwen4/production/backup-router-20261204/`): 185.8 tok/s solo, 427 tok/s with 4 streams
  (production baseline of 2026-12-03: 172.4 / 390.7), texts equal to the baseline.

Run-to-run note: one of the four concurrent streams in `speed.py` sometimes diverges from the baseline mid-text (seen with
the old router in this window and in an earlier run); it depends on when the streams join the batch, not on the router.
Solo texts and identity.py's slot runs have been stable in every run.

## Dense GEMV and TP=2 (2026-12-04)

**Single-card operator.** `native_mmvq_multi_kernel` (Q8_0, 2 columns) was 24 % of decode GPU time. Per shape against
this card's measured streaming-read ceiling (~848 GB/s, `deploy/qwen4/tools/probes/read_ceiling.cu`, 896 on paper):
`bench/micro/q8_decode_bench.cu` (2 columns, matrices rotated over 224 MiB so the L2 holds none, bitwise against the
packed-plane kernel):

| shape | default | best bitwise variant |
|---|---|---|
| 2048 -> 8192 (attn_qkv / attn_q) | 24.04 us, 743 GB/s | Q8R 4 rows + streaming loads: 21.81 us, 817 GB/s (96 % of the ceiling) |
| 2048 -> 4096 (attn_gate) | 13.01 us | Q8R 4 rows: 11.97 us |
| 4096 -> 2048 (ssm_out / attn_output) | 13.52 us | Q8R 2 rows: 11.75 us (packed planes: 12.12 us) |

Tried and slower: rows staged through shared memory by cp.async (any row count), the packed planes' persistent grid
at n_in 2048. A 96 MiB rotation flatters streaming loads (evict-first lines survive a cyclic sweep), so every number
above is from 224 MiB. **In the engine Q8R does not pay**: under PDL the default kernel's weight prefetch already
overlaps the previous kernel, and Q8R's 4x fewer blocks start early less; nsys put the same calls at 25.4 / 13.1 /
13.1 us (default 24.1 / 12.5 / 12.5) and decode moved +0.3 % solo / +0.8 % with 4 streams, texts identical. Q8R is
therefore opt-in (`STRATA_Q8R=auto`), not default.

**TP=2 instead of the layer split.** Strata has no tensor-parallel mode. Measured inputs: peer access works between the
two cards (P2P over the host bridge, `deploy/qwen4/tools/probes/p2p_hop.cu`); one card-to-card hop (kernel + copy + cross-device wait) costs 6.7 us at 16 KB,
14 us at 64 KB, 30 us at 256 KB. Per verify window the two cards do 9.2 ms of GPU work: 6.1 ms streaming weights (TP
halves it), 0.7 ms small latency-bound GEMVs and 2.4 ms other per-layer work (router, GDN steps, attention, norms),
which a split does not shrink. A bitwise TP (split by output rows / heads / experts, results gathered, no cross-card
partial sums) would need >= 2 gathers per layer (~1.2 ms a window) and would see a token's 8 experts split ~5:3
between the cards. Estimate: ~7.0-7.8 ms per window on each card in parallel against ~9.2 ms in series now: **one
stream +20-30 %**; **4 streams -20-30 %**, because the layer split with two batch groups already keeps both cards
busy (its throughput bound is 4.6 ms of work per card per window) while TP repeats the fixed work on both cards and
adds the hops. Not switched: production is designed for 4 concurrent sessions, and TP is a new subsystem (sharded
GDN/QSA state and K/V, expert placement, cross-device graphs, prefill).

## Four sessions: prompt admission (2026-12-04)

Symptom: with 4 sessions, prompts waited for each other and everything stopped while one was read. On this layer split
(21 + 19 layers, `--batch-groups 2`) the engine admits one prompt at a time and, by default, stops every decoding slot
for the whole read (#1906). Today's log showed the real cost was **re-reads**: one conversation went 311K -> 346K ->
354K -> 395K tokens with every turn read from token 0 (47-65 s each), because the RAM conversation cache (2 GiB) could
not hold a 2.3-3.2 GiB conversation ("skip parking (snapshot N MiB exceeds available budget)") and a 1.4 GiB one evicted
the next. (The other skip, "slot not parked ... no per-slot draft K/V without --batch-mtp", only hit conversations under
1,000 tokens.) The SSD tier of the conversation cache would be the natural place, but it is single-stage only
(`stages.empty()`: a layer split's stage images are not written), so it cannot be switched on here.

Changed (configuration only, live 2026-12-04 13:12 PST, engine unchanged): `--conversation-cache-mib 10240`,
`--conversation-cache-min-free-mib 8192` (a park needs the snapshot plus 8 GiB free, so it never presses the PC's other
services), `STRATA_PIPED_CONCURRENT=1` (a prompt is read on a thread of its own while the slot groups keep decoding).
Measured with `deploy/qwen4/tools/conc_test.py` (same binary, base = the previous config):

| | before | after |
|---|---|---|
| a 273K conversation's next turn, after a 232K conversation in between | 41.0 s (273,258 tokens read again) | **1.2 s** (273,234 reused + 24 read) |
| 3 streams decoding while a 260K prompt is read (pieces per stream during the read) | ~21, then stopped for the read | **~2,120** |
| that 260K read | 37.5 s | 42.4 s (+13 %, it shares the cards) |
| texts | | streams, the new prompt and both first turns identical; the continued turn differs from a full re-read as any cache restore does (the reply's K/V came from decoding, not from reading it as prompt): equivalent answers |

Not done: parallel reads of several cold prompts (the engine has no such path, and one read already keeps the cards
busy).

### Conversations on the NVMe, across restarts (live 2026-12-04 13:3x PST, engine 75c0043b)

The conversation cache's SSD tier was single-stage only. Now (`include/strata/core/conversation_spill.hpp`,
`src/program/generate.cpp`):

- A layer split's parked conversation is written as one session file per stage: `conv-N.session` (the first stage's image)
  and `conv-N.stage1` ... (each later stage's own image, its own layer range); the index file (`SPM2`) records the stage
  count and the total bytes, and a restart adopts an entry only when every stage file is there and the sizes add up. Each
  stage is read back under its own stage's limits (layer range, K/V sizes; the MTP draft layer's bounds go to the stage
  that holds it), then restored and validated as a RAM-parked image is. A stage image whose background copy is still
  running is not written; a failed stage write removes every file of the entry.
- At QUIT (every `gpu-mode free`, restart, go-live), with a persistent tier, the live conversation is parked and every
  parked conversation goes to the SSD tier, then the writer is waited for (measured: 2 conversations, 4.3 GiB, 1.75 s;
  the server waits 20 s for the engine). `STRATA_SPILL_ON_QUIT=0` turns it off. Batch-slot conversations are covered
  since 2026-12-05 (`STRATA_SLOT_PARK_STALE_DRAFT=1`, next section). Correction (2026-12-05): under the systemd unit
  this never ran until then: `KillMode=control-group` sent SIGTERM to the engine too, which ended before the server
  could send QUIT (production engine.log: 0 "at QUIT" lines; the measurement above was a server started by hand). The
  unit now has `KillMode=mixed`.
- Production: `--conversation-spill-dir ~/strata-bench/qwen4/conversation-spill --conversation-spill-mib 65536
  --conversation-spill-persist` (the folder is per model fingerprint; other fingerprints' folders are removed at start).

Checks: `conversation_spill_test` 174 checks (new: three-stage round trip exact, limits per stage, wrong layer range
refused, failed stage write leaves nothing, pending stage refused, drop, adopt with stage files, broken entry and orphan
stage file swept), `conversation_file_test` 212. Engine (`deploy/qwen4/tools/spill_test.py`, RAM budget 5 GiB): a 273K
conversation parked at QUIT, adopted after the restart and read back from the NVMe in 1.86 s (time to first token 2.3 s
against 39.4 s re-read), its answer identical to the one before the restart; speed 185.1 / 424 tok/s with texts equal to
the production baseline, identity scan clean.

## Prompt reads and decoding on the same cards (2026-12-05)

Symptom: while one session's prompt is read (`STRATA_PIPED_CONCURRENT=1`), the other sessions decode slower. From the
production log (process of 2026-12-04 15:36 to 12-05 18:15, 4,484 concurrent reads): the slot windows run at ~235/s
without a read, a median 114/s during short reads and 54/s during a 252K read (a quarter), while the read itself keeps
~6,100 tok/s. The decode streams already have the highest CUDA stream priority; a prompt chunk's kernels fill the cards
anyway. So the lever is fewer long reads.

What was changed (live 2026-12-05 ~18:40 PST, engine sha256 6ff490f7…, config + unit only otherwise):

- `STRATA_SLOT_PARK_STALE_DRAFT=1` (opt-in, `generate.cpp` park_slot). Without `--batch-mtp` a batch slot had no
  draft K/V of its own, so an admission overwrote an idle slot without parking it (1,226 times in that log, median 64K
  tokens): what the slot had decoded (the reply) was lost, and with it the conversation's newest copy. The slot's image
  now takes the solo drafter's K/V as it stands, which is what the solo path already drafts from after a slot hands a
  conversation back (`copy_from_slot` leaves the drafter untouched without `--batch-mtp`); drafts only change how many
  are accepted, never the text. At QUIT the idle slots are parked too, so they reach the SSD tier across restarts.
- `KillMode=mixed` in the unit (see above): QUIT, and so the SSD tier across restarts, now runs at every stop.
- `STRATA_REUSE_CHECK=1` (opt-in, diagnostics only): every read of 16K tokens or more logs `reuse check: prompt N,
  resumed at R, shared S with a conversation of M tokens (where)`. S well above R: the cells were held but no
  checkpoint was near the end of the shared part. S equal to R: the prompt itself changed there (a client that rewrote
  the history, or a new conversation).

Measured (`deploy/qwen4/tools/slot_park_test.py`, 8 conversations of ~45K tokens, turn 1 in concurrent pairs so the
four slots fill and are overwritten, then A and B come back; greedy, thinking off):

| run | A turn 2 | B turn 2 | slot overwrites |
|---|---|---|---|
| base (switch unset) | 48,164 reused + 216 read (the reply read again) | 44,503 + 23 | 4 unparked |
| switch on | 48,357 reused + 23 read | 44,503 + 23 | 4 parked, 68-117 ms each |
| switch on, then restart (slot images written at QUIT) | 48,375 reused + 5 read, from the SSD | 44,521 + 5 | |

A's and B's turn-2 texts with the switch on, and after the restart, are identical to the control (A and B never leave
their slots: the existing hand-back path). Decode 188-193 tok/s in all runs, drafts accepted 71 of 98 (control 74 of 98).
`conversation_cache_test` 14,408 checks and `conversation_spill_test` 174 checks pass.

Not established: how many of the production log's long re-reads this removes. The large ones resumed at a system-prompt
root (35,382 / 23,354 / 12,194 tokens). A traced case (287,349 tokens, 35,382 reused) shared only those 35,382 tokens
with the slot that had just been overwritten, so it was another conversation, or this one with its history rewritten
(OpenCode's ACP compaction rewrites history). Parking would not have saved that read. `STRATA_REUSE_CHECK` tells the
two causes apart on real traffic. If S is well above R, the next step is checkpoints spaced by position in the
conversation (`--prompt-cache-every` counts fresh tokens per request, so a conversation that grows a few thousand tokens
a turn gets none between its root and its last few turn ends).

Rollback: `qwen4/production/strata-pre-slotpark-3758f0b` (the previous binary), `qwen4-strata.json.before-slotpark-20261205`
and `qwen4-strata.service.before-slotpark-20261205` beside the live files; or only drop the two env switches.

## Limits and not done

- Prompt reading: without expert loans the 500K prompt reads at ~5,400 tok/s (72 s -> 92 s to first token against the
  loaning configuration, which pinned 4.8 GiB more RAM). `STRATA_PREFILL_LEND_PCT` unset brings the loans back.
- 8 x 512K started and ran (all 8 decoding together: 226 tok/s total) but pinned ~40 GiB and pushed the PC's other services
  into swap (MemAvailable 1.9 GiB); withdrawn for 4 x 512K. 1M x 4 was not run: 5 sessions x 5.6 GiB of q4_0 K/V = 28 GiB
  pinned plus the expert copy is past what this PC leaves free beside its services; active K/V from the NVMe is not
  implemented (only parked conversations go to disk).
- K/V is q4_0 (rotated 4-bit) to fit RAM; dense layers Q8_0 as above.
- Kernel work: the CUDA router (live). The dense GEMV is at the read ceiling standalone and gains nothing in the engine (above). The `fused_gr.cu` register spills at rank 256 are in the Q8_0
  hyper-connection path (`STRATA_HC_Q8`), which this model's BF16 projections do not use. Running the two cards in
  parallel within one window (instead of in series) is the large remaining lever and is not done.
- Test suite at q4_lite: 3 failures not from the port (`quant_parity` and `native_i8_parity` fail the same at flash_next on
  this toolchain; `prefill_fused_iq_test_q2n` host-model tolerance calibrated on Flash-Next). `fused_gr.cu` gr_down_q8
  kernels spill registers at rank 256 (speed only).
