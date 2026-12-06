"""Turn the downloaded test data into 16 kHz mono WAV files and manifests.

    python -m eval.prepare --root ROOT NAME…

Every set gets ROOT/data/NAME/manifest.jsonl with one object per utterance:
{"id", "set", "wav", "ref", "dur", "tags"}. Subsets are drawn with a fixed
seed, so every model sees the same utterances.
"""
from __future__ import annotations

import argparse
import csv
import glob
import io
import json
import os
import random
import sys
import tarfile
import zipfile

import numpy as np
import soundfile as sf

RATE = 16000
SEED = 20261112


def resample(audio: np.ndarray, rate: int) -> np.ndarray:
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if rate != RATE:
        import soxr

        audio = soxr.resample(audio, rate, RATE, quality="HQ")
    return audio.astype(np.float32)


def write_wav(path: str, audio: np.ndarray) -> float:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sf.write(path, audio, RATE, subtype="PCM_16")
    return round(len(audio) / RATE, 3)


def save_manifest(root: str, name: str, rows: list[dict]) -> None:
    path = os.path.join(root, "data", name, "manifest.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    hours = sum(r["dur"] for r in rows) / 3600
    print(f"[{name}] {len(rows)} utterances, {hours:.2f} h -> {path}", flush=True)


def subset(rows: list[dict], limit: int | None) -> list[dict]:
    rows = sorted(rows, key=lambda r: r["id"])
    if limit and len(rows) > limit:
        rows = sorted(random.Random(SEED).sample(rows, limit), key=lambda r: r["id"])
    return rows


def aishell1(root: str, limit: int | None) -> None:
    base = os.path.join(root, "data", "aishell1")
    refs = {}
    with open(os.path.join(base, "raw", "data_aishell", "transcript", "aishell_transcript_v0.8.txt"), encoding="utf-8") as handle:
        for line in handle:
            key, _, text = line.strip().partition(" ")
            refs[key] = text.replace(" ", "")
    members = []
    for tar_path in sorted(glob.glob(os.path.join(base, "raw", "data_aishell", "wav", "S*.tar.gz"))):
        with tarfile.open(tar_path) as tar:
            for member in tar:
                key = os.path.basename(member.name)[:-4]
                # test speakers are S0764-S0916 (S0724-S0763 are the dev set)
                if member.isfile() and member.name.endswith(".wav") and key in refs and 764 <= int(key[7:11]) <= 916:
                    members.append({"id": key, "tar": tar_path, "member": member.name})
    chosen = {r["id"] for r in subset(members, limit)}
    rows = []
    for tar_path in sorted({m["tar"] for m in members}):
        with tarfile.open(tar_path) as tar:
            for member in tar:
                key = os.path.basename(member.name)[:-4]
                if key in chosen:
                    audio, rate = sf.read(io.BytesIO(tar.extractfile(member).read()), dtype="float32")
                    wav = os.path.join(base, "wav", key + ".wav")
                    rows.append({"id": key, "set": "aishell1", "wav": wav, "ref": refs[key],
                                 "dur": write_wav(wav, resample(audio, rate)), "tags": ["zh"]})
    save_manifest(root, "aishell1", sorted(rows, key=lambda r: r["id"]))


def fleurs_cmn(root: str, limit: int | None) -> None:
    base = os.path.join(root, "data", "fleurs-cmn")
    raw = os.path.join(base, "raw", "data", "cmn_hans_cn")
    entries = []
    with open(os.path.join(raw, "test.tsv"), encoding="utf-8") as handle:
        for line in handle:
            cols = line.rstrip("\n").split("\t")
            entries.append({"id": cols[1][:-4], "file": cols[1], "ref": cols[2]})
    chosen = {r["file"]: r for r in subset(entries, limit)}
    rows = []
    with tarfile.open(os.path.join(raw, "audio", "test.tar.gz")) as tar:
        for member in tar:
            file = os.path.basename(member.name)
            if member.isfile() and file in chosen:
                audio, rate = sf.read(io.BytesIO(tar.extractfile(member).read()), dtype="float32")
                wav = os.path.join(base, "wav", file)
                rows.append({"id": "fleurs-" + chosen[file]["id"], "set": "fleurs-cmn", "wav": wav,
                             "ref": chosen[file]["ref"], "dur": write_wav(wav, resample(audio, rate)), "tags": ["zh"]})
    save_manifest(root, "fleurs-cmn", sorted(rows, key=lambda r: r["id"]))


def librispeech(root: str, limit: int | None) -> None:
    base = os.path.join(root, "data", "librispeech-test-other")
    refs = {}
    names = {}
    with tarfile.open(os.path.join(base, "raw", "test-other.tar.gz")) as tar:
        for member in tar:
            if member.name.endswith(".trans.txt"):
                for line in tar.extractfile(member).read().decode().splitlines():
                    key, _, text = line.partition(" ")
                    refs[key] = text
            elif member.name.endswith(".flac"):
                names[os.path.basename(member.name)[:-5]] = member.name
    chosen = {r["id"] for r in subset([{"id": k} for k in names if k in refs], limit)}
    rows = []
    with tarfile.open(os.path.join(base, "raw", "test-other.tar.gz")) as tar:
        for member in tar:
            key = os.path.basename(member.name)[:-5]
            if member.name.endswith(".flac") and key in chosen:
                audio, rate = sf.read(io.BytesIO(tar.extractfile(member).read()), dtype="float32")
                wav = os.path.join(base, "wav", key + ".wav")
                rows.append({"id": key, "set": "librispeech-test-other", "wav": wav, "ref": refs[key],
                             "dur": write_wav(wav, resample(audio, rate)), "tags": ["en"]})
    save_manifest(root, "librispeech-test-other", sorted(rows, key=lambda r: r["id"]))


def ascend(root: str, limit: int | None) -> None:
    import pyarrow.parquet as pq

    base = os.path.join(root, "data", "ascend")
    rows = []
    for path in sorted(glob.glob(os.path.join(base, "raw", "main", "test-*.parquet"))):
        table = pq.read_table(path).to_pylist()
        for item in table:
            rows.append(item)
    chosen = {r["id"] for r in subset([{"id": str(r["id"])} for r in rows], limit)}
    out = []
    for item in rows:
        key = str(item["id"])
        if key not in chosen:
            continue
        audio, rate = sf.read(io.BytesIO(item["audio"]["bytes"]), dtype="float32")
        wav = os.path.join(base, "wav", key + ".wav")
        out.append({"id": "ascend-" + key, "set": "ascend", "wav": wav, "ref": item["transcription"],
                    "dur": write_wav(wav, resample(audio, rate)), "tags": [str(item.get("language", ""))]})
    save_manifest(root, "ascend", sorted(out, key=lambda r: r["id"]))


def csdialogue(root: str, limit: int | None) -> None:
    """The archive holds train, dev and test together; only test files are unpacked."""
    import subprocess

    base = os.path.join(root, "data", "csdialogue")
    index = os.path.join(base, "raw", "data", "index", "short_wav", "test")
    refs, paths = {}, {}
    with open(os.path.join(index, "text"), encoding="utf-8") as handle:
        for line in handle:
            key, _, text = line.strip().partition(" ")
            refs[key] = text.strip()
    with open(os.path.join(index, "wav.scp"), encoding="utf-8") as handle:
        for line in handle:
            key, _, path = line.strip().partition(" ")
            paths[key] = path.strip()
    chosen = {r["id"] for r in subset([{"id": k} for k in refs if k in paths], limit)}
    wanted = {os.path.basename(paths[k]): k for k in chosen}
    parts = sorted(glob.glob(os.path.join(base, "raw", "data", "short_wav", "short_wav.tar.gz*")))
    cat = subprocess.Popen(["cat", *parts], stdout=subprocess.PIPE)
    rows = []
    with tarfile.open(fileobj=cat.stdout, mode="r|gz") as tar:
        for member in tar:
            file = os.path.basename(member.name)
            if member.isfile() and file in wanted:
                key = wanted[file]
                audio, rate = sf.read(io.BytesIO(tar.extractfile(member).read()), dtype="float32")
                wav = os.path.join(base, "wav", key + ".wav")
                rows.append({"id": "csd-" + key, "set": "csdialogue", "wav": wav, "ref": refs[key],
                             "dur": write_wav(wav, resample(audio, rate)), "tags": ["mixed"]})
                if len(rows) == len(wanted):
                    break
    cat.kill()
    save_manifest(root, "csdialogue", sorted(rows, key=lambda r: r["id"]))


ESC_PLAN = {"keyboard_typing": 20, "mouse_click": 4, "clock_tick": 2, "rain": 2, "wind": 2, "vacuum_cleaner": 2,
            "door_wood_knock": 2, "washing_machine": 2}


def nonspeech(root: str, limit: int | None) -> None:
    """50 clips with no speech: 8 silence, 6 synthetic noise, 36 recorded sounds
    (20 of them keyboard typing) from ESC-50."""
    base = os.path.join(root, "data", "nonspeech")
    rng = np.random.default_rng(SEED)
    rows = []

    def add(key: str, audio: np.ndarray, kind: str) -> None:
        wav = os.path.join(base, "wav", key + ".wav")
        rows.append({"id": key, "set": "nonspeech", "wav": wav, "ref": "", "dur": write_wav(wav, audio), "tags": [kind]})

    for index, seconds in enumerate((1, 3, 5, 10, 30)):
        add(f"silence-digital-{seconds}s", np.zeros(RATE * seconds, dtype=np.float32), "silence")
    for index, (seconds, db) in enumerate(((3, -70), (10, -60), (30, -55))):
        add(f"silence-room-{seconds}s", (10 ** (db / 20) * rng.standard_normal(RATE * seconds)).astype(np.float32), "silence")
    t = np.arange(RATE * 8) / RATE
    white = rng.standard_normal(len(t))
    pink = np.fft.irfft(np.fft.rfft(white) / np.sqrt(np.maximum(np.arange(len(t) // 2 + 1), 1)))
    pink /= np.abs(pink).max()
    brown = np.cumsum(white)
    brown = (brown - brown.mean()) / np.abs(brown - brown.mean()).max()
    synthetic = {
        "white-40db": 0.01 * white, "white-20db": 0.1 * white, "pink": 0.3 * pink, "brown-fan": 0.3 * brown,
        "hum-50hz": 0.1 * np.sin(2 * np.pi * 50 * t) + 0.03 * np.sin(2 * np.pi * 150 * t),
        "clicks": np.where(rng.random(len(t)) < 0.0005, 0.8, 0.0) * rng.choice([-1, 1], len(t)),
    }
    for key, audio in synthetic.items():
        add("noise-" + key, audio.astype(np.float32), "noise")
    archive = glob.glob(os.path.join(root, "data", "esc50", "raw", "*.zip"))[0]
    with zipfile.ZipFile(archive) as zf:
        meta = [n for n in zf.namelist() if n.endswith("meta/esc50.csv")][0]
        table = list(csv.DictReader(io.TextIOWrapper(zf.open(meta), encoding="utf-8")))
        prefix = meta[: -len("meta/esc50.csv")]
        for category, count in ESC_PLAN.items():
            files = sorted(r["filename"] for r in table if r["category"] == category)
            for file in random.Random(SEED).sample(files, count):
                audio, rate = sf.read(io.BytesIO(zf.read(prefix + "audio/" + file)), dtype="float32")
                add(f"esc50-{category}-{file[:-4]}", resample(audio, rate), "keyboard" if category == "keyboard_typing" else "sound")
    assert len(rows) == 50, len(rows)
    save_manifest(root, "nonspeech", rows)


def speed(root: str, limit: int | None) -> None:
    """Clips of exactly 3, 10 and 30 s of continuous read Mandarin, built by
    joining FLEURS test utterances (20 clips per length)."""
    base = os.path.join(root, "data", "speed")
    with open(os.path.join(root, "data", "fleurs-cmn", "manifest.jsonl"), encoding="utf-8") as handle:
        pool = [json.loads(line) for line in handle]
    rows = []
    for seconds in (3, 10, 30):
        for index in range(20):
            position = (index * 37 + seconds * 11) % len(pool)
            audio = np.zeros(0, dtype=np.float32)
            while len(audio) < RATE * seconds:
                piece, _ = sf.read(pool[position % len(pool)]["wav"], dtype="float32")
                # drop leading and trailing quiet so the clip is speech throughout
                loud = np.flatnonzero(np.abs(piece) > 0.01)
                if len(loud):
                    piece = piece[max(0, loud[0] - 1600):loud[-1] + 1600]
                audio = np.concatenate([audio, piece])
                position += 1
            key = f"speed-{seconds}s-{index:02d}"
            wav = os.path.join(base, "wav", key + ".wav")
            rows.append({"id": key, "set": "speed", "wav": wav, "ref": "", "dur": write_wav(wav, audio[: RATE * seconds]),
                         "tags": [f"{seconds}s"]})
    save_manifest(root, "speed", rows)


SETS = {"aishell1": aishell1, "fleurs-cmn": fleurs_cmn, "librispeech-test-other": librispeech, "ascend": ascend,
        "csdialogue": csdialogue, "nonspeech": nonspeech, "speed": speed}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--limit", type=int, default=None, help="utterances per set (fixed-seed sample)")
    ap.add_argument("names", nargs="+", choices=list(SETS))
    args = ap.parse_args()
    for name in args.names:
        SETS[name](args.root, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
