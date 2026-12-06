#!/usr/bin/env python3
"""media-compare capability: measure a candidate against a reference (image, video, audio, text) and report the result
as an acceptance signal (protocol v1.1) that Trace keeps as a goal with its differences.

Read-only on the inputs: any absolute local path may be compared. Diff pictures and reports are written under the
capability's state dir only. The measurements live in capkit/compare.py; this file declares the tools.

env: OPENCODE_CAP_STATE, OPENCODE_CAP_VERSION
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
from capkit import compare as CMP  # noqa: E402
from capkit.mcp_stdio import Result, Server  # noqa: E402

VERSION = os.environ.get("OPENCODE_CAP_VERSION", "dev")
STATE = Path(os.environ.get("OPENCODE_CAP_STATE", os.path.expanduser("~/.local/state/opencode-capabilities/media-compare")))
STATE.mkdir(parents=True, exist_ok=True)
OUT = STATE / "compare"

srv = Server("media-compare", VERSION, instructions=(
    "Measure a candidate against a reference: compare_image, compare_video, compare_audio, compare_text. Each result "
    "carries an acceptance signal (pass, measure, up to 8 findings saying where and what differs, diff pictures); "
    "pass the key Trace gave the reference (e.g. ref:abc123) so the measurement lands on that goal. Paths are absolute "
    "local paths. compare_text is a heuristic (word overlap and exact key terms), not an understanding of the text. "
    "A candidate built from the reference's own material (pasted pixels, frames or samples, quoted requirements) FAILS "
    "as not independent: fix the candidate instead. When you fixed a given file, pass it as source. Only when the task really wants the reference reproduced (a golden "
    "file, an expected text) pass allow_reference_material: true; the result records that it was allowed."))

CTX = {"type": "object", "additionalProperties": False, "description": "Why/where this step belongs (goal, task, step ids).",
       "properties": {"goal_id": {"type": "string", "maxLength": 120}, "task_id": {"type": "string", "maxLength": 120},
                      "step_id": {"type": "string", "maxLength": 120}, "why": {"type": "string", "maxLength": 400}}}
SOURCE = {"type": "string", "minLength": 1, "maxLength": 4096,
          "description": "absolute path of the file the work started from (the given candidate before your fix): material the "
                         "source already shared with the reference is not counted as copied, and reference material the source "
                         "never had is"}
ALLOW = {"type": "boolean", "description": "true only when the task wants the reference itself reproduced (golden file, expected "
         "text); otherwise a candidate made of the reference's own material fails as not independent (default false)"}
KEY = {"type": "string", "minLength": 1, "maxLength": 200,
       "description": "acceptance key to report under, e.g. ref:abc123 registered by Trace (default media_compare:<modality>:<reference file name>)"}


def path(what):
    return {"type": "string", "minLength": 1, "maxLength": 4096, "description": f"absolute local path of the {what}"}


def obj(props, required=()):
    return {"type": "object", "additionalProperties": False, "properties": {**props, "context": CTX}, "required": list(required)}


def reply(out: dict) -> Result:
    imgs = [("image/png", Path(p).read_bytes()) for p in out.pop("inline", [])[:2] if p and Path(p).is_file()]
    return Result(CMP.render_text(out), out, imgs, meta={"why": {"intent": out["summary"][:200], "source": "media-compare-capability"}})


@srv.tool("compare_image", "Compare a candidate image with a reference: SSIM (luma, Gaussian window, at 512 px), mean colour "
          "difference (CIE76 ΔE in Lab), edge agreement (F1 of Sobel edge maps, 2 px tolerance) and silhouette IoU (foreground "
          "against the border colour, enclosed areas included). The candidate is resized to the reference, or with "
          "align='content' its content box is fitted onto the reference's. Pass: SSIM ≥ threshold (default 0.85) AND edge F1 ≥ edge_threshold (0.5) AND, when a silhouette "
          "is measurable, silhouette IoU ≥ shape_threshold (0.85) — tone alone passes a wrongly shaped drawing. Findings "
          "name the regions that differ (pixel box of the reference) and how: darker/brighter, colour shift, missing/extra "
          "structure, blur; and a silhouette of other proportions. Returns a side-by-side + heatmap picture.",
          obj({"reference": path("reference image"), "candidate": path("candidate image"), "source": SOURCE, "key": KEY, "allow_reference_material": ALLOW,
               "threshold": {"type": "number", "minimum": 0, "maximum": 1, "description": "SSIM needed to pass (default 0.85)"},
               "region": {"type": "object", "additionalProperties": False, "required": ["x", "y", "w", "h"],
                          "description": "compare only this box, in reference pixels (the candidate's matching box after alignment)",
                          "properties": {k: {"type": "integer", "minimum": 0, "maximum": 100000} for k in ("x", "y", "w", "h")}},
               "shape_threshold": {"type": "number", "minimum": 0, "maximum": 1, "description": "silhouette IoU needed when measurable (default 0.85)"},
               "edge_threshold": {"type": "number", "minimum": 0, "maximum": 1, "description": "edge F1 needed (default 0.5)"},
               "align": {"type": "string", "enum": ["resize", "content"],
                         "description": "resize (default): candidate stretched to the reference size; content: content bounding boxes fitted (needs a one-colour background)"}},
              ["reference", "candidate"]), read_only=True)
def compare_image(args, ctx):
    return reply(CMP.compare_image(args["reference"], args["candidate"], OUT, key=args.get("key"), threshold=args.get("threshold", 0.85),
                                   region=args.get("region"), align=args.get("align", "resize"), ctx=ctx,
                                   shape_threshold=args.get("shape_threshold", 0.85), edge_threshold=args.get("edge_threshold", 0.5),
                                   allow_reference_material=bool(args.get("allow_reference_material")), source=args.get("source")))


@srv.tool("compare_video", "Compare a candidate video with a reference: probe both (duration, fps, size, codecs), sample frames "
          "(default 4 per second, 160 px wide), align them in time (frame layout and motion signatures), SSIM per aligned "
          "frame, scene-cut agreement, and the audio (as compare_audio) when both have sound. Pass: mean aligned SSIM ≥ "
          "threshold (default 0.8) and durations within 5% (audio is reported, not gating). Findings give time ranges "
          "(reference time) where the picture differs and how, missing or extra material, cut and stream differences. "
          "Returns a contact sheet of reference/candidate frame pairs under an SSIM timeline.",
          obj({"reference": path("reference video"), "candidate": path("candidate video"), "key": KEY, "allow_reference_material": ALLOW,
               "threshold": {"type": "number", "minimum": 0, "maximum": 1, "description": "mean aligned SSIM needed to pass (default 0.8)"},
               "sample_fps": {"type": "number", "minimum": 0.2, "maximum": 10, "description": "frames sampled per second (default 4; lowered for long videos, at most 2400 frames)"}},
              ["reference", "candidate"]), read_only=True)
def compare_video(args, ctx):
    return reply(CMP.compare_video(args["reference"], args["candidate"], OUT, key=args.get("key"), threshold=args.get("threshold", 0.8),
                                   sample_fps=args.get("sample_fps", 4.0), ctx=ctx,
                                   allow_reference_material=bool(args.get("allow_reference_material"))))


@srv.tool("compare_audio", "Compare candidate audio with a reference (any file ffmpeg decodes, video included): EBU R128 "
          "integrated loudness and true peak, duration, time offset (log-energy envelopes, refined on onsets), octave-band "
          "tonal balance (10 bands, 31.5 Hz-16 kHz, overall level removed), tempo (onset autocorrelation) and loudness/"
          "spectrum per one-second window. Pass when every tolerance holds: |ΔLUFS| ≤ lufs_db (1), band distance (RMS of "
          "the band differences) ≤ band_db (3 dB), |Δtempo| ≤ tempo_pct (3%), |Δduration| ≤ duration_pct (5%), no window "
          "differing by more than window_db (6 dB) beyond the overall difference. Returns both spectrograms and their difference.",
          obj({"reference": path("reference audio"), "candidate": path("candidate audio"), "source": SOURCE, "key": KEY, "allow_reference_material": ALLOW,
               "tolerances": {"type": "object", "additionalProperties": False, "description": "override any default tolerance",
                              "properties": {"lufs_db": {"type": "number", "minimum": 0, "maximum": 60},
                                             "band_db": {"type": "number", "minimum": 0, "maximum": 60},
                                             "tempo_pct": {"type": "number", "minimum": 0, "maximum": 100},
                                             "duration_pct": {"type": "number", "minimum": 0, "maximum": 1000},
                                             "window_db": {"type": "number", "minimum": 0, "maximum": 120}}}},
              ["reference", "candidate"]), read_only=True)
def compare_audio(args, ctx):
    return reply(CMP.compare_audio(args["reference"], args["candidate"], OUT, key=args.get("key"), tolerances=args.get("tolerances"), ctx=ctx,
                                   allow_reference_material=bool(args.get("allow_reference_material")), source=args.get("source")))


@srv.tool("compare_text", "Check a candidate text against a reference spec, brief or expected text (each an absolute path or "
          "the text itself). The reference is split into requirement units (bullets, numbered items, sentences with "
          "must/should/需要/要/不要 …); each is checked against the candidate by normalized word overlap and the exact "
          "presence of its key terms (quoted strings, numbers with units, identifiers). A prohibition is contradicted when "
          "the candidate states the forbidden thing. HEURISTIC, not understanding: the result says so. Pass: coverage "
          "(met + half of partial, over all units) ≥ threshold (default 0.9). Findings: missing, contradicted and partial "
          "requirements with their line numbers; for near-identical texts the changed lines.",
          obj({"reference": {"type": "string", "minLength": 1, "maxLength": 1_000_000, "description": "absolute path of the reference text, or the text itself"},
               "candidate": {"type": "string", "minLength": 1, "maxLength": 1_000_000, "description": "absolute path of the candidate text, or the text itself"},
               "key": KEY, "allow_reference_material": ALLOW, "threshold": {"type": "number", "minimum": 0, "maximum": 1, "description": "coverage needed to pass (default 0.9)"}},
              ["reference", "candidate"]), read_only=True)
def compare_text(args, ctx):
    return reply(CMP.compare_text(args["reference"], args["candidate"], OUT, key=args.get("key"), threshold=args.get("threshold", 0.9), ctx=ctx,
                                   allow_reference_material=bool(args.get("allow_reference_material"))))


def main():
    srv.serve()


if __name__ == "__main__":
    main()
