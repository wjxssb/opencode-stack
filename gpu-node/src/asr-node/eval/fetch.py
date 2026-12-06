"""Download model weights and test data from their publishers and record every
file (source URL, size, sha256) in ROOT/eval/sources.jsonl.

    python fetch.py --root /srv/homelab-bulk/models/opencode-asr models [NAME…]
    python fetch.py --root … data [NAME…]

Hugging Face files are fetched at a pinned commit, so the URL names exact bytes.
Nothing here executes downloaded code.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

# name -> (repo, revision or None for "resolve now", allow patterns, licence, note)
MODELS = {
    "qwen3-asr-1.7b": ("Qwen/Qwen3-ASR-1.7B-hf", None, None, "Apache-2.0"),
    "qwen3-asr-0.6b": ("Qwen/Qwen3-ASR-0.6B-hf", None, None, "Apache-2.0"),
    "firered2-aed": ("FireRedTeam/FireRedASR2-AED", None, None, "Apache-2.0"),
    "funasr-nano-2512": ("FunAudioLLM/Fun-ASR-Nano-2512", None,
                         ["model.pt", "config.yaml", "configuration.json", "multilingual.tiktoken", "Qwen3-0.6B/*"], "Apache-2.0"),
    "sensevoice-small": ("FunAudioLLM/SenseVoiceSmall", None,
                         ["model.pt", "config.yaml", "configuration.json", "am.mvn", "chn_jpn_yue_eng_ko_spectok.bpe.model"],
                         "FunASR Model Open Source License 1.1 (card: other)"),
    "whisper-large-v3": ("openai/whisper-large-v3", None,
                         ["model.safetensors", "config.json", "generation_config.json", "preprocessor_config.json",
                          "tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "normalizer.json",
                          "added_tokens.json", "special_tokens_map.json"], "Apache-2.0"),
    "whisper-large-v3-turbo": ("openai/whisper-large-v3-turbo", None,
                               ["model.safetensors", "config.json", "generation_config.json", "preprocessor_config.json",
                                "tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "normalizer.json",
                                "added_tokens.json", "special_tokens_map.json"], "MIT"),
    "qwen3-forced-aligner-0.6b": ("Qwen/Qwen3-ForcedAligner-0.6B-hf", None, None, "Apache-2.0"),
    "x-asr-zh-en": ("GilgameshWind/X-ASR-zh-en", None,
                    ["deployment/models/chunk-480ms-model/*", "deployment/models/chunk-1920ms-model/*"], "Apache-2.0"),
}

AISHELL_TEST_SPEAKERS = [f"S{n:04d}" for n in range(764, 917)]

# name -> list of (kind, …)
DATA = {
    "aishell1": {"licence": "Apache-2.0 (AISHELL-1, free for academic use)", "hf": (
        "AISHELL/AISHELL-1", ["data_aishell/transcript/*"] + [f"data_aishell/wav/{s}.tar.gz" for s in AISHELL_TEST_SPEAKERS])},
    "fleurs-cmn": {"licence": "CC-BY-4.0", "hf": (
        "google/fleurs", ["data/cmn_hans_cn/audio/test.tar.gz", "data/cmn_hans_cn/test.tsv"])},
    "ascend": {"licence": "CC-BY-SA-4.0", "hf": ("CAiRE/ASCEND", ["main/test-*.parquet", "README.md"])},
    "csdialogue": {"licence": "CC-BY-NC-SA-4.0 (measuring only)", "hf": (
        "BAAI/CS-Dialogue", ["data/index/short_wav/test/*", "data/short_wav/*", "README.md"])},
    "librispeech-test-other": {"licence": "CC-BY-4.0", "url": [
        "https://www.openslr.org/resources/12/test-other.tar.gz"]},
    "esc50": {"licence": "CC-BY-NC-3.0 (measuring only)", "url": [
        "https://github.com/karolpiczak/ESC-50/archive/33c8ce9eb2cf0b1c2f8bcf322eb349b6be34dbb6.zip"]},
    "silero-vad": {"licence": "MIT", "url": [
        "https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.3/src/silero_vad/data/silero_vad.onnx"]},
}


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


def record(root: str, group: str, name: str, licence: str, url: str, path: str) -> None:
    row = {"group": group, "name": name, "licence": licence, "url": url, "path": os.path.relpath(path, root),
           "bytes": os.path.getsize(path), "sha256": sha256(path), "fetched": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with open(os.path.join(root, "eval", "sources.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def already(root: str) -> set[str]:
    path = os.path.join(root, "eval", "sources.jsonl")
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as handle:
        return {json.loads(line)["path"] for line in handle if line.strip()}


def fetch_hf(root: str, group: str, name: str, licence: str, repo: str, patterns: list[str] | None, repo_type: str) -> None:
    from huggingface_hub import HfApi, snapshot_download

    api = HfApi()
    info = api.repo_info(repo, repo_type=repo_type)
    revision = info.sha
    target = os.path.join(root, "models" if group == "model" else "data", name, "" if group == "model" else "raw")
    os.makedirs(target, exist_ok=True)
    print(f"[{name}] {repo}@{revision} -> {target}", flush=True)
    snapshot_download(repo, repo_type=repo_type, revision=revision, local_dir=target, allow_patterns=patterns, max_workers=4)
    prefix = "" if repo_type == "model" else "datasets/"
    done = already(root)
    for folder, dirs, files in os.walk(target):
        dirs[:] = [d for d in dirs if d not in (".cache", ".huggingface")]
        for file in sorted(files):
            path = os.path.join(folder, file)
            if os.path.relpath(path, root) in done:
                continue
            inner = os.path.relpath(path, target)
            record(root, group, name, licence, f"https://huggingface.co/{prefix}{repo}/resolve/{revision}/{inner}", path)
    with open(os.path.join(target, ".revision"), "w") as handle:
        handle.write(f"{repo}@{revision}\n")


def fetch_url(root: str, name: str, licence: str, url: str) -> None:
    target = os.path.join(root, "data", name, "raw")
    os.makedirs(target, exist_ok=True)
    path = os.path.join(target, url.rsplit("/", 1)[1])
    if os.path.relpath(path, root) in already(root):
        print(f"[{name}] have {path}", flush=True)
        return
    print(f"[{name}] {url} -> {path}", flush=True)
    subprocess.run(["curl", "-fL", "--retry", "5", "--retry-delay", "5", "-C", "-", "-sS", "-o", path, url], check=True)
    record(root, "data", name, licence, url, path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("what", choices=["models", "data"])
    ap.add_argument("names", nargs="*")
    args = ap.parse_args()
    os.makedirs(os.path.join(args.root, "eval"), exist_ok=True)
    failed = []
    if args.what == "models":
        for name in args.names or MODELS:
            repo, _rev, patterns, licence = MODELS[name]
            try:
                fetch_hf(args.root, "model", name, licence, repo, patterns, "model")
            except Exception as exc:  # keep going; report at the end
                print(f"[{name}] FAILED {type(exc).__name__}: {exc}", flush=True)
                failed.append(name)
    else:
        for name in args.names or DATA:
            spec = DATA[name]
            try:
                if "hf" in spec:
                    fetch_hf(args.root, "data", name, spec["licence"], spec["hf"][0], spec["hf"][1], "dataset")
                for url in spec.get("url", []):
                    fetch_url(args.root, name, spec["licence"], url)
            except Exception as exc:
                print(f"[{name}] FAILED {type(exc).__name__}: {exc}", flush=True)
                failed.append(name)
    print("FETCH_DONE failed=" + ",".join(failed), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
