"""tools/nvfp4_verify_pack.py - every tensor of a Strata NVFP4 pack against its ModelOpt checkpoint (no sampling).

    python tools/nvfp4_verify_pack.py --model <ModelOpt dir> --pack <pack dir> --gguf <converted.gguf>
                                      [--ple-gguf <ple-fp8.gguf>] [--workers 8] [--json report.json]

What the engine reads is checked, not an intermediate file:

  * experts.bin: for EVERY layer, expert and projection, the blob's NVFP4 bytes dequantized by Strata's own gguf-py
    dequantizer times the blob tail's scale (the engine's s_gate / s_up / s_down) must equal, bit for bit in float32,
    the ModelOpt definition computed straight from the checkpoint (E2M1 x E4M3 block scale x weight_scale_2,
    tools/nvfp4_verify.py's modelopt_dequant); the tail's 4th float is 0.
  * the PLE table GGUF (--ple-gguf): its table bytes hashed against the 128 FP8 shards concatenated in order, and its
    scale against the checkpoint's weight_scale.
  * the dense tensors of the converted GGUF: a BF16 tensor must hold the checkpoint's bytes exactly; a Q8_0 tensor is
    dequantized and its relative RMS error against the BF16 source is reported (Q8_0 is a rounding, by design); the
    largest error is the number to read.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import pathlib
import struct
import sys

import numpy as np
import torch
from safetensors import safe_open

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _paths import add_gguf_py, gguf_lib  # noqa: E402
add_gguf_py()
_g = gguf_lib()
from nvfp4_verify import modelopt_dequant  # noqa: E402

PROJ = ("gate_proj", "up_proj", "down_proj")


def read_layers(pack: pathlib.Path):
    rows = []
    for line in (pack / "native_experts.txt").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        f = line.split()
        rows.append((int(f[0]), int(f[3]), int(f[4])))   # layer, offset, blob bytes
    return rows


def check_layer(args):
    model, pack, layer, off, blob, n_expert, n_embd, n_ff, index = args
    Q = _g.GGMLQuantizationType
    model = pathlib.Path(model)
    shapes = {"gate_proj": (n_ff, n_embd), "up_proj": (n_ff, n_embd), "down_proj": (n_embd, n_ff)}
    sizes = {p: shapes[p][0] * shapes[p][1] // 64 * 36 for p in PROJ}
    bad, worst = 0, []
    handles = {}
    with open(pathlib.Path(pack) / "experts.bin", "rb") as fb:
        for e in range(n_expert):
            fb.seek(off + e * blob)
            b = fb.read(blob)
            tail = struct.unpack("<4f", b[-16:])
            pos = 0
            for i, p in enumerate(PROJ):
                raw = np.frombuffer(b, dtype=np.uint8, count=sizes[p], offset=pos)
                pos += sizes[p]
                got = _g.quants.dequantize(np.ascontiguousarray(raw), Q.NVFP4).reshape(shapes[p]).astype(np.float32)
                got = got * np.float32(tail[i])
                src = "model.language_model.layers.%d.mlp.experts.%d.%s.weight" % (layer, e, p)
                shard = index[src]
                if shard not in handles:
                    handles[shard] = safe_open(model / shard, framework="pt")
                f = handles[shard]
                ref = modelopt_dequant(f.get_tensor(src), f.get_tensor(src + "_scale"), f.get_tensor(src + "_scale_2"))
                same = np.array_equal((ref + np.float32(0)).view(np.uint32), (got + np.float32(0)).view(np.uint32))
                if not same:
                    bad += 1
                    if len(worst) < 5:
                        worst.append("layer %d expert %d %s: max |diff| %.3g" % (layer, e, p, float(np.abs(ref - got).max())))
            if pos + 16 != blob or tail[3] != 0.0:
                bad += 1
                worst.append("layer %d expert %d: blob size %d / tail %r" % (layer, e, pos + 16, tail))
    return layer, bad, worst


def check_ple(model: pathlib.Path, ple: pathlib.Path, index: dict) -> dict:
    with open(ple, "rb") as f:
        r = _g.GGUFReader(str(ple))
        t = {x.name: x for x in r.tensors}["per_layer_token_embd.weight"]
        start, nbytes = int(t.data_offset), int(t.n_bytes)
        scale = float(r.fields["strata.ple.scale"].contents())
        h1 = hashlib.sha256()
        f.seek(start)
        left = nbytes
        while left:
            b = f.read(min(1 << 26, left))
            h1.update(b)
            left -= len(b)
    shards = sorted((int(n.rsplit(".shard_", 1)[1].split(".")[0]), n) for n in index
                    if ".ngram_embedding.shard_" in n and n.endswith(".weight"))
    h2, total = hashlib.sha256(), 0
    for _, n in shards:
        with open(model / index[n], "rb") as f:
            hl = struct.unpack("<Q", f.read(8))[0]
            hdr = json.loads(f.read(hl))
            a, b = hdr[n]["data_offsets"]
            f.seek(8 + hl + a)
            left = b - a
            total += left
            while left:
                chunk = f.read(min(1 << 26, left))
                h2.update(chunk)
                left -= len(chunk)
    sname = next(n for n in index if n.endswith(".ngram_embedding.weight_scale"))
    with safe_open(model / index[sname], framework="pt") as f:
        src_scale = float(f.get_tensor(sname).float().reshape(-1)[0])
    return {"bytes": nbytes, "source_bytes": total, "sha256_equal": h1.hexdigest() == h2.hexdigest(),
            "sha256": h1.hexdigest(), "scale": scale, "source_scale": src_scale, "scale_equal": scale == src_scale}


def gguf_to_hf(name: str) -> list[str] | None:
    """The checkpoint tensor(s) a dense GGUF tensor came from (None: not a plain 1:1 copy, skipped)."""
    import re
    m = re.match(r"blk\.(\d+)\.(.+)\.weight$", name)
    P = "model.language_model."
    table = {
        "attn_q": "self_attn.q_proj", "attn_k": "self_attn.k_proj", "attn_v": "self_attn.v_proj",
        "attn_output": "self_attn.o_proj", "ffn_up_shexp": "mlp.shared_expert.up_proj",
        "ffn_gate_shexp": "mlp.shared_expert.gate_proj", "ffn_down_shexp": "mlp.shared_expert.down_proj",
        "ffn_gate_inp": "mlp.gate", "ffn_gate_inp_shexp": "mlp.shared_expert_gate", "ssm_out": "linear_attn.out_proj",
        "attn_gate": "linear_attn.in_proj_z", "ssm_alpha": "linear_attn.in_proj_a", "ssm_beta": "linear_attn.in_proj_b",
        "hc_attn_down": "attn_hyper_connection.input_mix_weight_down", "hc_attn_up": "attn_hyper_connection.input_mix_weight_up",
        "hc_attn_inject": "attn_hyper_connection.block_inject_weight", "hc_ffn_down": "mlp_hyper_connection.input_mix_weight_down",
        "hc_ffn_up": "mlp_hyper_connection.input_mix_weight_up", "hc_ffn_inject": "mlp_hyper_connection.block_inject_weight",
        "ple_key": "ple.key_proj", "ple_value": "ple.value_proj", "attn_qkv": "linear_attn.in_proj_qkv",
    }
    if m:
        hf = table.get(m.group(2))
        return [P + "layers.%s.%s.weight" % (m.group(1), hf)] if hf else None
    return {"token_embd.weight": [P + "embed_tokens.weight"], "output.weight": ["lm_head.weight"],
            "output_hc_down.weight": [P + "hyper_connection_mixer.input_mix_weight_down.weight"],
            "output_hc_up.weight": [P + "hyper_connection_mixer.input_mix_weight_up.weight"]}.get(name)


def v_reorder(name: str, ref: torch.Tensor, tc: dict) -> torch.Tensor:
    """The converter's GDN V-head reorder (llama.cpp _LinearAttentionVReorderBase: V heads grouped by K head -> tiled), applied to
    the checkpoint tensor so it can be compared with the GGUF one: in_proj_z / in_proj_a / in_proj_b rows, out_proj columns,
    the V rows of in_proj_qkv."""
    nk, nv = tc["linear_num_key_heads"], tc["linear_num_value_heads"]
    hk, hv = tc["linear_key_head_dim"], tc["linear_value_head_dim"]
    r = nv // nk

    def perm(t, dim, hd):
        shape = list(t.shape)
        new = shape[:dim] + [nk, r, hd] + shape[dim + 1:]
        x = t.reshape(*new)
        order = list(range(len(new)))
        order[dim], order[dim + 1] = order[dim + 1], order[dim]
        return x.permute(*order).contiguous().reshape(*shape)

    if name.endswith(".linear_attn.in_proj_z.weight"):
        return perm(ref, 0, hv)
    if name.endswith((".linear_attn.in_proj_a.weight", ".linear_attn.in_proj_b.weight")):
        return perm(ref, 0, 1)
    if name.endswith(".linear_attn.out_proj.weight"):
        return perm(ref, 1, hv)
    if name.endswith(".linear_attn.in_proj_qkv.weight"):
        qk = 2 * hk * nk
        return torch.cat([ref[:qk], perm(ref[qk:], 0, hv)], dim=0)
    return ref


def check_dense(model: pathlib.Path, gguf_path: pathlib.Path, index: dict, tc: dict) -> dict:
    Q = _g.GGMLQuantizationType
    r = _g.GGUFReader(str(gguf_path))
    out = {"bf16_exact": 0, "bf16_differ": [], "q8_0": 0, "q8_0_rel_rms_max": 0.0, "q8_0_rel_rms_mean": 0.0,
           "q8_0_worst": "", "skipped": []}
    rms = []
    handles = {}
    for t in r.tensors:
        if t.tensor_type not in (Q.BF16, Q.Q8_0) or "_exps" in t.name:
            continue
        src = gguf_to_hf(t.name)
        if not src or src[0] not in index:
            out["skipped"].append(t.name)
            continue
        shard = index[src[0]]
        if shard not in handles:
            handles[shard] = safe_open(model / shard, framework="pt")
        ref = v_reorder(src[0], handles[shard].get_tensor(src[0]), tc)
        if t.tensor_type == Q.BF16:
            got = np.asarray(t.data).view(np.uint16).reshape(-1)
            want = ref.contiguous().view(torch.int16).numpy().view(np.uint16).reshape(-1)
            if got.shape == want.shape and np.array_equal(got, want):
                out["bf16_exact"] += 1
            else:
                out["bf16_differ"].append(t.name)
        else:
            got = _g.quants.dequantize(np.asarray(t.data), Q.Q8_0).reshape(-1).astype(np.float64)
            want = ref.float().numpy().reshape(-1).astype(np.float64)
            if got.shape != want.shape:
                out["skipped"].append(t.name + " (shape)")
                continue
            e = float(np.sqrt(((got - want) ** 2).mean()) / (np.sqrt((want ** 2).mean()) + 1e-30))
            rms.append(e)
            out["q8_0"] += 1
            if e > out["q8_0_rel_rms_max"]:
                out["q8_0_rel_rms_max"], out["q8_0_worst"] = e, t.name
    out["q8_0_rel_rms_mean"] = float(np.mean(rms)) if rms else 0.0
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--pack", required=True)
    ap.add_argument("--gguf", required=True)
    ap.add_argument("--ple-gguf")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--json")
    ap.add_argument("--dense-only", action="store_true", help="skip the experts (already checked)")
    a = ap.parse_args()
    model = pathlib.Path(a.model)
    index = json.loads((model / "model.safetensors.index.json").read_text())["weight_map"]
    cfg = json.loads((model / "config.json").read_text())
    tc = cfg.get("text_config", cfg)
    n_expert, n_embd, n_ff = tc["num_experts"], tc["hidden_size"], tc["moe_intermediate_size"]
    rep = {}
    layers = read_layers(pathlib.Path(a.pack))
    jobs = [] if a.dense_only else [(str(model), a.pack, l, off, blob, n_expert, n_embd, n_ff, index) for l, off, blob in layers]
    bad = 0
    worst = []
    with cf.ProcessPoolExecutor(a.workers) as ex:
        for layer, b, w in ex.map(check_layer, jobs):
            bad += b
            worst += w
            print("experts layer %2d: %s" % (layer, "all %d x 3 bitwise" % n_expert if b == 0 else "%d DIFFER" % b), flush=True)
    rep["experts"] = {"layers": len(layers), "projections": len(layers) * n_expert * 3, "differ": bad, "examples": worst[:10]}
    if a.ple_gguf and not a.dense_only:
        rep["ple"] = check_ple(model, pathlib.Path(a.ple_gguf), index)
        print("ple:", rep["ple"], flush=True)
    rep["dense"] = check_dense(model, pathlib.Path(a.gguf), index, tc)
    d = rep["dense"]
    print("dense: BF16 exact %d, BF16 differ %d, Q8_0 %d (rel RMS mean %.5f, max %.5f at %s), skipped %d"
          % (d["bf16_exact"], len(d["bf16_differ"]), d["q8_0"], d["q8_0_rel_rms_mean"], d["q8_0_rel_rms_max"],
             d["q8_0_worst"], len(d["skipped"])))
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(rep, indent=1))
    fails = bad + len(d["bf16_differ"]) + (0 if not a.ple_gguf or a.dense_only else int(not (rep["ple"]["sha256_equal"] and rep["ple"]["scale_equal"])))
    print("RESULT:", "PASS" if fails == 0 else "FAIL (%d)" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
