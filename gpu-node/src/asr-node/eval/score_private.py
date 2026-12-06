"""Score a private set of the user's own dictation, once the user has opted in
and recordings exist. Nothing here records anything.

The set is a folder the user fills:

    DIR/0001.wav   16 kHz mono PCM (what the voice plugin keeps with `voice.keep`)
    DIR/0001.txt   what was actually said, typed by the user
    …

Run against a daemon (real or on a private socket):

    python -m eval.score_private --dir DIR --socket SOCK --token-file TOKEN \
        [--tier gpu] [--no-vocabulary] [--glossary eval/glossary.txt] [--out report.json]

For every clip it sends one one-shot request with language "zh", with and
without the glossary as the vocabulary list, and reports the mixed error rate,
the recall of glossary terms the references contain, glossary terms invented,
and the latency. The report holds numbers and term names, not the transcripts,
unless --show-text is given.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import statistics
import time

from asrnode import protocol as P
from asrnode.client import AsrClient, read_wav
from eval.build_terms import glossary as load_glossary
from eval.metrics import ErrorRate, TermRecall
from eval.normalize import tokens_mixed


async def run(args: argparse.Namespace) -> dict:
    terms = load_glossary(args.glossary)
    token = P.read_token_file(args.token_file)
    pairs = []
    for wav in sorted(glob.glob(os.path.join(args.dir, "*.wav"))):
        txt = wav[:-4] + ".txt"
        if os.path.exists(txt):
            with open(txt, encoding="utf-8") as handle:
                pairs.append((wav, handle.read().strip()))
    if not pairs:
        raise SystemExit(f"no NAME.wav + NAME.txt pairs in {args.dir}")
    report: dict = {"clips": len(pairs), "glossary_terms": len(terms), "tier": args.tier, "variants": {}}
    client = await AsrClient.connect(args.socket, token, name="score-private")
    try:
        report["server"] = client.welcome.get("server")
        report["tiers"] = client.welcome.get("tiers")
        variants = [("without_vocabulary", [])] + ([] if args.no_vocabulary else [("with_vocabulary", terms)])
        for label, vocabulary in variants:
            rate, recall = ErrorRate(), TermRecall()
            latencies, shown, tiers = [], [], {}
            for wav, ref in pairs:
                pcm = read_wav(wav)
                began = time.monotonic()
                result = await client.transcribe(pcm, language="zh", vocabulary=vocabulary, tier=args.tier,
                                                 allow_fallback=False)
                latencies.append((time.monotonic() - began) * 1000)
                hyp = result["text"]
                rate.add(tokens_mixed(ref), tokens_mixed(hyp))
                recall.add(ref, hyp, terms)
                for segment in result["segments"]:
                    tiers[segment["model"]] = tiers.get(segment["model"], 0) + 1
                if args.show_text:
                    shown.append({"wav": os.path.basename(wav), "ref": ref, "hyp": hyp})
            latencies.sort()
            entry = {"mixed_error_rate": rate.as_dict(), "terms": recall.as_dict(),
                     "per_term": {t: {"said": v[0], "recognised": v[1]} for t, v in sorted(recall.per_term.items())},
                     "latency_ms": {"p50": round(statistics.median(latencies)),
                                    "p95": round(latencies[int(round(0.95 * (len(latencies) - 1)))])},
                     "models": tiers}
            if shown:
                entry["text"] = shown
            report["variants"][label] = entry
    finally:
        await client.close()
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", required=True)
    ap.add_argument("--socket", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--tier", default="gpu", choices=["gpu", "cpu", "auto"])
    ap.add_argument("--glossary")
    ap.add_argument("--no-vocabulary", action="store_true")
    ap.add_argument("--show-text", action="store_true")
    ap.add_argument("--out")
    args = ap.parse_args()
    report = asyncio.run(run(args))
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
