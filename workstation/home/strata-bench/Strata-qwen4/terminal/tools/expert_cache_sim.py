"""tools/expert_cache_sim.py - replay routing traces through VRAM expert-cache policies (offline, no GPU).

    python tools/expert_cache_sim.py --train T1.trace ... --test U1.trace ... --layers 40 --experts 256 --k 8 \
        --slots 6000 [--split 20] [--blob-bytes 1769472] [--json out.json]

The traces are what `strata --dump-routing PATH` writes: per routed token and layer, int32 layer, int32 k, k int32 expert
ids, k float weights.  The test traces are replayed one after another as one long-running server would see them (the
cache persists across requests).  Every policy starts from the same state, the static profile's top pairs (what Strata
loads at start-up), except `cold`, which starts empty and fills on demand (no hotness information at all).

Policies (every hit and miss counted per routed (token, expert) entry; a "swap" is one expert copied host -> device):

  static        the --train profile's most-routed pairs (per card when --split), never changed           (Strata: adaptive off)
  cold          starts empty, a miss is loaded into a free slot until the cache is full, then never changed
  lru           every miss is loaded, evicting the least recently used pair of its card
  lfu           every miss is loaded, evicting the pair of its card with the fewest routings so far (counts kept
                for pairs that are not resident too, "perfect LFU")
  ema-demand    per token h = a*h + (1-a)*[routed]; a miss is loaded only when its h beats the coldest resident pair's
                h by --margin (hysteresis), else it is computed where it is (CPU / PCIe share)
  strata        Strata's adaptive tier (generate.cpp a_pick): usage += 1 per routed entry; every --every windows
                (here: tokens) up to --swaps pairs with usage >= 2 that beat their layer's least-used resident pair by
                --min-gain are swapped in; then usage *= --decay.  Rank-equivalent to an EMA with alpha = decay per round.

Output per policy: hit rate (entries), swaps and bytes moved (swaps x --blob-bytes), and per test trace the hit rate.
"""
from __future__ import annotations

import argparse
import collections
import heapq
import json
import math
import struct
import sys
from pathlib import Path

import numpy as np


def read_trace(path: str, k_expect: int) -> list[tuple[int, tuple[int, ...]]]:
    """(layer, ids) per routed token and layer, in file order."""
    blob = Path(path).read_bytes()
    out, off = [], 0
    while off + 8 <= len(blob):
        layer, k = struct.unpack_from("<ii", blob, off)
        off += 8
        ids = struct.unpack_from("<%di" % k, blob, off)
        off += 8 * k
        if k != k_expect:
            raise SystemExit(f"{path}: a record with k={k}, expected {k_expect}")
        out.append((layer, ids))
    return out


class Cards:
    """Which card holds a layer, and each card's slot count."""
    def __init__(self, layers: int, split: list[int], slots: list[int]):
        self.card_of = [0] * layers
        for c, first in enumerate(split, start=1):
            for l in range(first, layers):
                self.card_of[l] = c
        self.slots = slots


def profile_rank(train: list, layers: int, experts: int):
    freq = np.zeros((layers, experts), np.int64)
    for rec in train:
        for layer, ids in rec:
            for e in ids:
                freq[layer, e] += 1
    order = np.argsort(-freq, axis=None, kind="stable")
    return [(int(i) // experts, int(i) % experts) for i in order], freq


def initial(rank, cards: Cards):
    left = list(cards.slots)
    res = set()
    for layer, e in rank:
        c = cards.card_of[layer]
        if left[c] > 0:
            res.add((layer, e))
            left[c] -= 1
    return res


def run(policy: str, tests: list, rank, cards: Cards, a) -> dict:
    res = set() if policy == "cold" else initial(rank, cards)
    free = [cards.slots[c] - sum(1 for p in res if cards.card_of[p[0]] == c) for c in range(len(cards.slots))]
    hits = entries = swaps = 0
    per_trace = []
    # LRU: an OrderedDict per card (oldest first); LFU / EMA: lazy heaps per card
    lru = [collections.OrderedDict() for _ in cards.slots]
    for p in res:
        lru[cards.card_of[p[0]]][p] = True
    count = collections.Counter()
    h = {}            # ema-demand: pair -> (value, token)
    tok = collections.Counter()   # tokens seen per layer
    usage = collections.Counter()  # strata
    alpha = a.alpha
    since = 0

    def ema(p, t):
        v = h.get(p)
        return 0.0 if v is None else v[0] * alpha ** (t - v[1])

    # victim heaps per card, lazily invalidated: LFU keyed by count, EMA by log h - s * log alpha (the order of
    # h * alpha^(T - s) for a common T, so a key stays valid while tokens pass)
    heaps = [[] for _ in cards.slots]
    la = math.log(alpha)

    def ekey(p):
        v = h.get(p)
        return -1e300 if v is None or v[0] <= 0 else math.log(v[0]) - v[1] * la

    def push(c, p):
        if policy == "lfu":
            heapq.heappush(heaps[c], (count[p], p))
        elif policy == "ema-demand":
            heapq.heappush(heaps[c], (ekey(p), p))

    def victim(c):
        hp = heaps[c]
        while hp:
            key, q = hp[0]
            cur = count[q] if policy == "lfu" else ekey(q)
            if q in res and key == cur:
                return q
            heapq.heappop(hp)
        return None

    for p in res:
        push(cards.card_of[p[0]], p)

    for trace in tests:
        th = te = 0
        for layer, ids in trace:
            c = cards.card_of[layer]
            t = tok[layer]
            tok[layer] += 1
            for e in ids:
                p = (layer, e)
                entries += 1
                te += 1
                hit = p in res
                hits += hit
                th += hit
                count[p] += 1
                if policy == "ema-demand":
                    h[p] = (ema(p, t) + (1 - alpha), t)   # h_t = alpha^(t-s) h_s + (1 - alpha)
                if hit and policy in ("lfu", "ema-demand"):
                    push(c, p)
                if policy == "strata":
                    usage[p] += 1
                if hit:
                    if policy == "lru":
                        lru[c].move_to_end(p)
                    continue
                if policy == "static":
                    continue
                if policy == "cold":
                    if free[c] > 0:
                        res.add(p); free[c] -= 1; swaps += 1
                    continue
                if policy == "lru":
                    if free[c] > 0:
                        free[c] -= 1
                    else:
                        victim, _ = lru[c].popitem(last=False)
                        res.discard(victim)
                    res.add(p); lru[c][p] = True; swaps += 1
                elif policy == "lfu":
                    if free[c] > 0:
                        free[c] -= 1
                    else:
                        res.discard(victim(c))
                    res.add(p); push(c, p); swaps += 1
                elif policy == "ema-demand":
                    if free[c] > 0:
                        free[c] -= 1; res.add(p); push(c, p); swaps += 1
                        continue
                    q = victim(c)
                    if q is not None and h[p][0] > ema(q, t) + a.margin:
                        res.discard(q)
                        res.add(p); push(c, p); swaps += 1
            if policy == "strata" and layer == cards_last_layer(cards):
                since += 1
                if since >= a.every:
                    since = 0
                    swaps += strata_round(res, usage, cards, a)
                    for q in list(usage):
                        usage[q] *= a.decay
        per_trace.append(th / te if te else 0.0)
    return {"policy": policy, "hit_rate": hits / entries if entries else 0.0, "entries": entries, "swaps": swaps,
            "swap_bytes": swaps * a.blob_bytes, "per_trace_hit_rate": [round(x, 4) for x in per_trace]}


def cards_last_layer(cards: Cards) -> int:
    return len(cards.card_of) - 1


def strata_round(res: set, usage, cards: Cards, a) -> int:
    """generate.cpp a_pick: per layer, the hottest non-resident pairs (usage >= 2) against the coldest resident ones."""
    by_layer_res = collections.defaultdict(list)
    for p in res:
        by_layer_res[p[0]].append(p)
    cand_by_layer = collections.defaultdict(list)
    for p, u in usage.items():
        if p not in res and u >= 2.0:
            cand_by_layer[p[0]].append(p)
    allc = []
    for layer, cand in cand_by_layer.items():
        vict = by_layer_res.get(layer, [])
        if not vict:
            continue
        cand.sort(key=lambda p: -usage[p])
        vict.sort(key=lambda p: usage[p])
        for ci, vi in zip(cand, vict):
            if usage[ci] < usage[vi] + a.min_gain:
                break
            allc.append((usage[ci] - usage[vi], ci, vi))
    allc.sort(key=lambda x: -x[0])
    n = 0
    for _, ci, vi in allc[: a.swaps]:
        if vi in res and ci not in res:
            res.discard(vi)
            res.add(ci)
            n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--train", nargs="+", required=True)
    ap.add_argument("--test", nargs="+", required=True)
    ap.add_argument("--layers", type=int, required=True)
    ap.add_argument("--experts", type=int, required=True)
    ap.add_argument("--k", type=int, required=True)
    ap.add_argument("--slots", type=int, nargs="+", required=True, help="slots per card (one number per card)")
    ap.add_argument("--split", type=int, nargs="*", default=[], help="first layer of each later card")
    ap.add_argument("--blob-bytes", type=int, default=1769472, help="one expert's bytes (Qwen4-35B-A3B NVFP4: 1,769,472)")
    ap.add_argument("--alpha", type=float, default=0.95)
    ap.add_argument("--margin", type=float, default=0.02)
    ap.add_argument("--every", type=int, default=4)
    ap.add_argument("--swaps", type=int, default=96)
    ap.add_argument("--decay", type=float, default=0.7)
    ap.add_argument("--min-gain", type=float, default=1.0)
    ap.add_argument("--policies", nargs="+", default=["cold", "static", "lru", "lfu", "ema-demand", "strata"])
    ap.add_argument("--json")
    a = ap.parse_args()
    if len(a.slots) != len(a.split) + 1:
        sys.exit("--slots needs one number per card (len(--split) + 1)")
    cards = Cards(a.layers, a.split, a.slots)
    train = [read_trace(t, a.k) for t in a.train]
    tests = [read_trace(t, a.k) for t in a.test]
    rank, _ = profile_rank(train, a.layers, a.experts)
    out = {"slots": a.slots, "split": a.split, "train": len(train), "test": len(tests),
           "params": {k: getattr(a, k) for k in ("alpha", "margin", "every", "swaps", "decay", "min_gain")}, "results": []}
    for pol in a.policies:
        r = run(pol, tests, rank, cards, a)
        out["results"].append(r)
        print("%-11s hit %.4f  swaps %8d  (%.2f GB)" % (pol, r["hit_rate"], r["swaps"], r["swap_bytes"] / 1e9), flush=True)
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
