"""The Vision Budget Contract on the capability side: one rule for sizing every picture a capability server shows a
model, the same rule the host (OpenCode Core) applies, so a picture is resampled once from its source and never cut
down again by anyone after the server.

The host states the calling model's limits in the request's `_meta["ai.opencode/vision"]`:
  maxSide, maxPixels      per picture
  grid                    the model encoder's side multiple (Qwen-VL: 32): a picture on the grid within maxPixels is
                          kept as it is by that encoder, so it is not resampled a second time
  requestPixels           pixels of pictures one request may carry in all
  tokensPerMegapixel      what a megapixel costs the model
A host that says nothing gets capkit's fixed inline budget (mcp_stdio.inline_budget), applied after the tool.

`fit()` gives the output size of one picture; `share()` the per-picture pixel budget when a result shows several
(at most half of the request's budget goes to one result, the rest is the conversation's); `view()` the record of
what was shown (`_meta.image_views`, Core's shared record: Trace and coverage read it).
"""
from __future__ import annotations

import hashlib
import math

# Fallback when the host states no limits: capkit's inline budget (mcp_stdio applies it after the tool)
FALLBACK = {"maxSide": 1024, "maxPixels": 2_400_000}
REQUEST_SHARE = 0.5          # one result takes at most this share of the request's pixel budget


def limits(meta: dict | None) -> dict | None:
    """The calling model's limits from a request's _meta, or None when the host says nothing."""
    v = (meta or {}).get("ai.opencode/vision") if isinstance(meta, dict) else None
    if not isinstance(v, dict) or not isinstance(v.get("maxSide"), (int, float)):
        return None
    return {k: int(v[k]) for k in ("maxSide", "maxPixels", "grid", "requestPixels", "tokensPerMegapixel", "maxBase64Bytes")
            if isinstance(v.get(k), (int, float)) and v[k] > 0}


def share(vision: dict | None, count: int) -> int | None:
    """Pixels one of `count` pictures may have: the per-picture limit, and the result's share of the request budget."""
    v = vision or FALLBACK
    px = v.get("maxPixels") or v["maxSide"] * v["maxSide"]
    if vision is None:
        return min(px, FALLBACK["maxPixels"] // max(1, count))
    if v.get("requestPixels"):
        px = min(px, int(v["requestPixels"] * REQUEST_SHARE) // max(1, count))
    return px


def fit(width: int, height: int, vision: dict | None, count: int = 1) -> tuple[int, int]:
    """Output size of a width x height picture shown as one of `count`: one uniform scale within maxSide and the
    pixel share, never up; on the model encoder's grid when it has one (each side floored to it), so the encoder
    keeps it as it is. The same rule as Core's Image.normalize (photon encoderSize)."""
    v = vision or FALLBACK
    px = share(vision, count)
    scale = min(1.0, v["maxSide"] / width, v["maxSide"] / height, math.sqrt(px / (width * height)) if px else 1.0)
    g = v.get("grid")
    if g:
        w, h = int(width * scale) // g * g, int(height * scale) // g * g
        if w >= g and h >= g:
            return w, h
    return max(1, int(width * scale)), max(1, int(height * scale))


def view(kind: str, source_box: tuple, out_size: tuple, data: bytes, **extra) -> dict:
    """One `_meta.image_views` entry: the source region shown, the size it was shown at, the scales and the hash of
    the bytes actually sent (so a host that passes the picture unchanged can prove what the model saw)."""
    x, y, w, h = source_box
    ow, oh = out_size
    return {"kind": kind, "source": {"x": x, "y": y, "width": w, "height": h}, "output": {"width": ow, "height": oh},
            "scale_x": round(ow / w, 5), "scale_y": round(oh / h, 5), "upscaled": ow > w or oh > h,
            "sha256": hashlib.sha256(data).hexdigest(), **extra}
