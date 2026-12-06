"""tools/mtp_local.py - the MTP block's tensors out of a LOCAL checkpoint, in the folder form tools/mtp_pack.py reads.

    python tools/mtp_local.py --model <checkpoint dir> --out <dir>

tools/mtp_fetch.py reads the `mtp.*` tensors of Qwen3.8-Flash-Next's BF16 checkpoint over HTTP ranges. A checkpoint that is
already on disk and keeps the MTP block in BF16 (RadixArk's Qwen4-35B-A3B-NVFP4: "all 31 MTP/NextN tensors retain source
BF16") needs no download: this copies each tensor's bytes out of its safetensors shard into `<dir>/<name>.bin` and writes
`mtp-manifest.json` (name, file, dtype, shape, shard, sha256) as mtp_fetch.py does. Bytes are copied, never converted;
a tensor that is not BF16 is refused (mtp_pack.py reads BF16 only).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path


def header(path: Path):
    with open(path, "rb") as f:
        n = struct.unpack("<Q", f.read(8))[0]
        return json.loads(f.read(n)), 8 + n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    model, out = Path(a.model), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    wmap = json.loads((model / "model.safetensors.index.json").read_text(encoding="utf-8"))["weight_map"]
    names = sorted(n for n in wmap if n.startswith("mtp."))
    if not names:
        sys.exit("no mtp.* tensors in " + str(model))
    rows, total = [], 0
    for name in names:
        shard = wmap[name]
        hdr, base = header(model / shard)
        t = hdr[name]
        if t["dtype"] != "BF16":
            sys.exit(f"{name} is {t['dtype']}, not BF16: mtp_pack.py reads BF16 tensors only")
        lo, hi = t["data_offsets"]
        h = hashlib.sha256()
        fname = name + ".bin"
        with open(model / shard, "rb") as src, open(out / fname, "wb") as dst:
            src.seek(base + lo)
            left = hi - lo
            while left:
                b = src.read(min(64 << 20, left))
                if not b:
                    sys.exit("short read: " + name)
                h.update(b)
                dst.write(b)
                left -= len(b)
        rows.append({"name": name, "file": fname, "dtype": t["dtype"], "shape": t["shape"], "shard": shard,
                     "bytes": hi - lo, "sha256": h.hexdigest()})
        total += hi - lo
        print(f"{name}: {t['shape']} {(hi - lo) / 1e6:.1f} MB", flush=True)
    (out / "mtp-manifest.json").write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    print(f"{len(rows)} tensors, {total / 1e9:.3f} GB -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
