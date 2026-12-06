"""Deterministic PDF evidence and conservative routing, owned by the V100 service.

Runs in a bounded subprocess before any GPU parser is loaded. Coordinates are
normalized against the visible page; text is from the PDF text layer, not OCR.
The decision is a heuristic, never a claim that the embedded text is visible.
"""
from __future__ import annotations

import json
import sys


def analyze(path, pages=None):
    import pymupdf as fitz
    result = []
    with fitz.open(path) as doc:
        if len(doc) > 2000 or doc.needs_pass:
            raise ValueError("PDF is encrypted or exceeds the page limit")
        wanted = list(dict.fromkeys(pages)) if pages is not None else list(range(1, len(doc) + 1))
        if any(n < 1 or n > len(doc) for n in wanted):
            raise ValueError("page outside document")
        for n in wanted:
            page = doc[n - 1]
            width, height = page.rect.width, page.rect.height
            if width <= 0 or height <= 0:
                raise ValueError("invalid page dimensions")
            from .geometry import page_geometry, media_box
            geometry = page_geometry(page)
            def visible_box(rect):
                return media_box(rect, geometry)
            blocks, symbols = [], False
            for raw in page.get_text("dict", sort=True)["blocks"]:
                if raw.get("type") != 0:
                    continue
                lines = []
                for line in raw.get("lines", []):
                    lines.append("".join(s["text"] for s in line["spans"]))
                    symbols |= any(any(k in s.get("font", "").lower() for k in ("symbol", "math", "cmmi", "cmsy")) for s in line["spans"])
                text = "\n".join(lines)
                if text.strip():
                    blocks.append({"type": "text", "text": text, "bbox": visible_box(raw["bbox"]),
                                   "source_kind": "pdf_text_layer", "confidence": None})
            text = "\n\n".join(b["text"] for b in blocks)
            image_area = sum(max(0, r[2] - r[0]) * max(0, r[3] - r[1]) for r in
                             (i["bbox"] for i in page.get_image_info())) / (width * height)
            left = any(b["bbox"][0] < .45 and b["bbox"][2] < .57 for b in blocks)
            right = any(b["bbox"][0] > .43 and b["bbox"][2] > .6 for b in blocks)
            reasons = []
            if len("".join(text.split())) < 40:
                reasons.append("sparse_text")
            if image_area > .35:
                reasons.append("image_dominant")
            if "\ufffd" in text or "\x00" in text:
                reasons.append("corrupted_text")
            if left and right:
                reasons.append("multiple_columns")
            if symbols or any(c in text for c in "∑∫√∂∇≤≥≠"):
                reasons.append("mathematics")
            if len(page.get_drawings()) >= 8:
                reasons.append("structured_graphics_or_table")
            words = [{"text": w[4], "bbox": visible_box(w[:4])} for w in page.get_text("words", sort=True)]
            result.append({"page": n, "blocks": blocks, "words": words, "markdown": text,
                           "decision": {"requires_ocr": bool(reasons), "reasons": reasons, "method": "native-gate-v1"},
                           "source_kind": "pdf_text_layer", "uncertainty": ["Text-layer bytes do not establish visual accuracy."]})
            result[-1]['coordinate_space'] = 'displayed_media_box'
    return {"pages": result, "engine": "pymupdf-text-layer-v1"}


if __name__ == "__main__":
    from .protocol import arm_parent_guard
    arm_parent_guard()
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
    resource.setrlimit(resource.RLIMIT_CPU, (55, 55))
    encoded = json.dumps(analyze(sys.argv[1], json.loads(sys.argv[2])), ensure_ascii=False)
    if len(encoded.encode()) > 8 << 20:
        raise ValueError("native output exceeds the frame limit")
    print(encoded)
