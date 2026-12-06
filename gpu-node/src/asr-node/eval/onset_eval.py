"""Start-of-utterance and live-partial accuracy, measured through a running daemon.

    python -m eval.onset_eval build --root ROOT --out DIR            (on Debian: passages from public clips)
    python -m eval.onset_eval run   --socket S --token-file T --dir DIR --label NAME [--oracle]
    python -m eval.onset_eval score --dir DIR NAME [NAME …]

A passage is several public utterances with known transcripts, separated by
pauses, the way someone dictates; some start right at the beginning of the
stream (lead 0 ms), as when speech begins the moment the key is pressed.
`run` streams every passage in real time and records the partials and finals
(text stays in DIR, which holds public clips only). `--oracle` also decodes
every utterance alone as a one-shot request (exact bounds, 300 ms of quiet on
each side): the same model without the VAD and without streaming.

`score` reports, per run:
- MER of the finals per utterance, and errors in the first three reference
  units (CJK character or Latin word) with the share of utterances whose first
  unit is right; the same for the oracle, so clipping by the VAD shows as the
  difference;
- where each segment starts relative to the utterance (negative: audio before
  the speech is included; positive: the start of the speech was cut off);
- the partials: error of the shown text against the reference prefix it stands
  for (trailing reference not yet spoken is free), for all partials and for the
  first partial of each segment; for the "stable" part when the daemon marks one;
  and how much shown text was later taken back.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import random
import statistics
import sys
import time

SEED = 20261113
LEADS_MS = (0, 0, 150, 400)
GAP_MS = 1200


# ---- build (needs numpy and soundfile; run on Debian) ----------------------------

def build(args: argparse.Namespace) -> None:
    import numpy as np
    import soundfile as sf

    rng = random.Random(SEED)
    pool = []
    for name, limit in (("ascend", 36), ("csdialogue", 24)):
        with open(os.path.join(args.root, "data", name, "manifest.jsonl"), encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle]
        rows = [r for r in rows if 1.5 <= r["dur"] <= 8.0 and len(r["ref"].strip()) >= 4]
        if name == "ascend":
            rows = [r for r in rows if r["tags"][0] in ("mixed", "zh")]
        pool += rng.sample(sorted(rows, key=lambda r: r["id"]), limit)
    rng.shuffle(pool)
    os.makedirs(args.out, exist_ok=True)
    noise = np.random.default_rng(SEED)
    plan = []
    per = 4
    for index in range(0, len(pool), per):
        group = pool[index:index + per]
        lead = LEADS_MS[(index // per) % len(LEADS_MS)]
        parts, utterances, at = [], [], 0
        if lead:
            parts.append(np.zeros(lead * 16, dtype=np.float32))
            at += lead * 16
        for k, row in enumerate(group):
            audio, rate = sf.read(row["wav"], dtype="float32")
            assert rate == 16000
            utterances.append({"id": row["id"], "set": row["set"], "ref": row["ref"],
                               "start_ms": at // 16, "end_ms": (at + len(audio)) // 16})
            parts.append(audio)
            at += len(audio)
            if k < len(group) - 1:
                parts.append(np.zeros(GAP_MS * 16, dtype=np.float32))
                at += GAP_MS * 16
        parts.append(np.zeros(800 * 16, dtype=np.float32))
        joined = np.concatenate(parts)
        joined = joined + (10 ** (-62 / 20)) * noise.standard_normal(len(joined)).astype(np.float32)  # a microphone's floor
        name = f"p{len(plan):02d}"
        sf.write(os.path.join(args.out, name + ".wav"), np.clip(joined, -1, 1), 16000, subtype="PCM_16")
        plan.append({"passage": name, "lead_ms": lead, "audio_ms": len(joined) // 16, "utterances": utterances})
    with open(os.path.join(args.out, "plan.json"), "w", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=1)
    print(len(plan), "passages,", sum(len(p["utterances"]) for p in plan), "utterances,",
          round(sum(p["audio_ms"] for p in plan) / 60000, 1), "min")


# ---- run (standard library; works through the SSH link) -----------------------------

async def run_all(args: argparse.Namespace) -> None:
    from asrnode import protocol as P
    from asrnode.client import AsrClient, read_wav

    with open(os.path.join(args.dir, "plan.json"), encoding="utf-8") as handle:
        plan = json.load(handle)
    token = P.read_token_file(args.token_file)
    out = {"label": args.label, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "passages": []}
    client = await AsrClient.connect(args.socket, token, name="onset-eval")
    out["welcome"] = {k: client.welcome.get(k) for k in ("protocol", "capabilities", "tiers")}
    try:
        for passage in plan:
            pcm = read_wav(os.path.join(args.dir, passage["passage"] + ".wav"))
            began = time.monotonic()
            events = []

            def on_message(message: dict, began=began, events=events) -> None:
                kind = message["type"]
                if kind in ("partial", "final", "state", "error", "end"):
                    keep = {k: message.get(k) for k in ("type", "segment", "rev", "text", "stable", "tier", "start_ms", "end_ms",
                                                        "audio_ms", "reason", "code", "flags", "decode_ms", "fallback")}
                    keep["t_ms"] = round((time.monotonic() - began) * 1000)
                    events.append(keep)

            await client.stream(pcm, realtime=True, on_message=on_message, language="zh")
            record = {"passage": passage["passage"], "events": events}
            if args.oracle:
                oracle = []
                for utt in passage["utterances"]:
                    a, b = utt["start_ms"] * 32, utt["end_ms"] * 32
                    pad = b"\x00\x00" * (300 * 16)
                    result = await client.transcribe(pad + pcm[a:b] + pad, language="zh", tier="gpu",
                                                     segmentation="none", allow_fallback=False)
                    oracle.append(result["text"])
                record["oracle"] = oracle
            out["passages"].append(record)
            print(f"{passage['passage']}: {sum(1 for e in events if e['type'] == 'final')} finals, "
                  f"{sum(1 for e in events if e['type'] == 'partial')} partials", flush=True)
            await asyncio.sleep(0.5)
    finally:
        await client.close()
    with open(os.path.join(args.dir, f"run-{args.label}.json"), "w", encoding="utf-8") as handle:
        json.dump(out, handle, ensure_ascii=False)


# ---- score ------------------------------------------------------------------------

def align(ref: list[str], hyp: list[str]) -> list[tuple[str, int | None, int | None]]:
    """Minimal edit alignment as (op, ref index, hyp index); op in = s d i."""
    n, m = len(ref), len(hyp)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = i
    for j in range(m + 1):
        d[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i][j] = min(d[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]), d[i - 1][j] + 1, d[i][j - 1] + 1)
    ops = []
    i, j = n, m
    while i or j:
        if i and j and d[i][j] == d[i - 1][j - 1] + (ref[i - 1] != hyp[j - 1]):
            ops.append(("=" if ref[i - 1] == hyp[j - 1] else "s", i - 1, j - 1))
            i, j = i - 1, j - 1
        elif i and d[i][j] == d[i - 1][j] + 1:
            ops.append(("d", i - 1, None))
            i -= 1
        else:
            ops.append(("i", None, j - 1))
            j -= 1
    return ops[::-1]


def onset_errors(ref: list[str], hyp: list[str], k: int = 3) -> tuple[int, bool]:
    """Errors on the first k reference units (insertions before unit k count),
    and whether the first unit is right."""
    errors, seen, first_ok = 0, 0, False
    for op, i, _j in align(ref, hyp):
        if i is not None and i >= k:
            break
        if op != "=":
            errors += 1
        if i == 0:
            first_ok = op == "="
    return errors, first_ok


def prefix_errors(shown: list[str], ref: list[str]) -> int:
    """Edit distance between the shown text and the best-matching reference prefix."""
    n, m = len(shown), len(ref)
    prev = list(range(m + 1))
    for i in range(1, n + 1):
        cur = [i] + [0] * m
        for j in range(1, m + 1):
            cur[j] = min(prev[j - 1] + (shown[i - 1] != ref[j - 1]), prev[j] + 1, cur[j - 1] + 1)
        prev = cur
    return min(prev)


def score(args: argparse.Namespace) -> None:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from eval.metrics import edit_counts
    from eval.normalize import tokens_mixed

    with open(os.path.join(args.dir, "plan.json"), encoding="utf-8") as handle:
        plan = {p["passage"]: p for p in json.load(handle)}
    table = {}
    for label in args.labels:
        with open(os.path.join(args.dir, f"run-{label}.json"), encoding="utf-8") as handle:
            run = json.load(handle)
        units = errs = onset = onset_units = first_ok = utts = 0
        o_errs = o_onset = o_first = 0
        offsets, clipped = [], 0
        p_err = p_tok = f_err = f_tok = s_err = s_tok = 0
        retracted = shown_total = 0
        first_partial_ms, n_partials, n_segments = [], 0, 0
        by_lead: dict[int, list[int]] = {}
        for record in run["passages"]:
            spec = plan[record["passage"]]
            utt = spec["utterances"]
            finals = [e for e in record["events"] if e["type"] == "final"]
            n_segments += len(finals)
            texts = [""] * len(utt)
            seg_owner = {}
            for f in finals:
                best, owner = 0, None
                for k, u in enumerate(utt):
                    overlap = min(f["end_ms"], u["end_ms"]) - max(f["start_ms"], u["start_ms"])
                    if overlap > best:
                        best, owner = overlap, k
                if owner is None:
                    continue
                seg_owner[f["segment"]] = owner
                texts[owner] += f["text"] or ""
            # segment start against the utterance it belongs to (first segment of each utterance)
            firsts = {}
            for f in finals:
                owner = seg_owner.get(f["segment"])
                if owner is not None and owner not in firsts:
                    firsts[owner] = f["start_ms"] - utt[owner]["start_ms"]
            for owner, offset in firsts.items():
                offsets.append(offset)
                clipped += offset > 0
            for k, u in enumerate(utt):
                ref, hyp = tokens_mixed(u["ref"]), tokens_mixed(texts[k])
                s, d, i = edit_counts(ref, hyp)
                units += len(ref)
                errs += s + d + i
                e, ok = onset_errors(ref, hyp)
                onset += e
                onset_units += min(3, len(ref))
                first_ok += ok
                utts += 1
                if k == 0:
                    by_lead.setdefault(spec["lead_ms"], [0, 0])
                    by_lead[spec["lead_ms"]][0] += e
                    by_lead[spec["lead_ms"]][1] += min(3, len(ref))
                if "oracle" in record:
                    oh = tokens_mixed(record["oracle"][k])
                    s, d, i = edit_counts(ref, oh)
                    o_errs += s + d + i
                    e, ok = onset_errors(ref, oh)
                    o_onset += e
                    o_first += ok
            # partials
            seen_first = set()
            last_by_seg: dict[int, list[str]] = {}
            for e in record["events"]:
                if e["type"] != "partial" or e["segment"] not in seg_owner:
                    continue
                ref = tokens_mixed(utt[seg_owner[e["segment"]]]["ref"])
                shown = tokens_mixed(e["text"] or "")
                if not shown:
                    continue
                n_partials += 1
                pe = prefix_errors(shown, ref)
                p_err += pe
                p_tok += len(shown)
                if e["segment"] not in seen_first:
                    seen_first.add(e["segment"])
                    f_err += pe
                    f_tok += len(shown)
                    seg_start = next(f["start_ms"] for f in finals if f["segment"] == e["segment"])
                    first_partial_ms.append(e["audio_ms"] - seg_start)
                if e.get("stable"):
                    st = tokens_mixed(e["stable"])
                    if st:
                        s_err += prefix_errors(st, ref)
                        s_tok += len(st)
                prev = last_by_seg.get(e["segment"])
                if prev:
                    keep = 0
                    while keep < min(len(prev), len(shown)) and prev[keep] == shown[keep]:
                        keep += 1
                    retracted += len(prev) - keep
                    shown_total += len(prev)
                last_by_seg[e["segment"]] = shown
        rate = lambda a, b: round(100 * a / b, 2) if b else None
        table[label] = {
            "utterances": utts, "segments": n_segments,
            "final_MER": rate(errs, units), "onset3_error": rate(onset, onset_units), "first_unit_right": rate(first_ok, utts),
            "onset3_error_by_lead_ms": {str(k): rate(v[0], v[1]) for k, v in sorted(by_lead.items())},
            "oracle_MER": rate(o_errs, units) if o_errs or any("oracle" in r for r in run["passages"]) else None,
            "oracle_onset3_error": rate(o_onset, onset_units) if any("oracle" in r for r in run["passages"]) else None,
            "oracle_first_unit_right": rate(o_first, utts) if any("oracle" in r for r in run["passages"]) else None,
            "segment_start_minus_speech_ms": {"p10": round(sorted(offsets)[len(offsets) // 10]) if offsets else None,
                                             "median": round(statistics.median(offsets)) if offsets else None,
                                             "max": max(offsets) if offsets else None, "cut_into_speech": clipped,
                                             "of": len(offsets)},
            "partials": n_partials, "partial_prefix_error": rate(p_err, p_tok),
            "first_partial_prefix_error": rate(f_err, f_tok), "stable_prefix_error": rate(s_err, s_tok),
            "partial_text_taken_back": rate(retracted, shown_total),
            "first_partial_after_segment_start_ms": {"median": round(statistics.median(first_partial_ms)),
                                                     "p95": round(sorted(first_partial_ms)[int(0.95 * (len(first_partial_ms) - 1))])}
            if first_partial_ms else None,
        }
    print(json.dumps(table, ensure_ascii=False, indent=1))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(table, handle, ensure_ascii=False, indent=1)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--root", required=True)
    b.add_argument("--out", required=True)
    r = sub.add_parser("run")
    r.add_argument("--socket", required=True)
    r.add_argument("--token-file", required=True)
    r.add_argument("--dir", required=True)
    r.add_argument("--label", required=True)
    r.add_argument("--oracle", action="store_true")
    s = sub.add_parser("score")
    s.add_argument("--dir", required=True)
    s.add_argument("--out")
    s.add_argument("labels", nargs="+")
    args = ap.parse_args()
    if args.cmd == "build":
        build(args)
    elif args.cmd == "run":
        asyncio.run(run_all(args))
    else:
        score(args)


if __name__ == "__main__":
    main()
