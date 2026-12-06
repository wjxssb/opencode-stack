#!/usr/bin/env python3
"""One-shot CPU image analysis. JSON in/out; no services, models, or network."""
import base64
import io
import json
import math
import os
import resource
import sys
import warnings

# Keep failure confined to this child process. The parent also sets a wall deadline.
resource.setrlimit(resource.RLIMIT_CPU, (25, 26))
resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))

from PIL import Image, ImageChops, ImageOps, ImageStat, __version__

EXPECTED_PILLOW = "10.2.0"
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_FRAMES = 240
Image.MAX_IMAGE_PIXELS = 16_000_000
warnings.simplefilter("error", Image.DecompressionBombWarning)


def open_rgb(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ValueError("An absolute artifact path is required")
    if os.stat(path).st_size > MAX_INPUT_BYTES:
        raise ValueError("Image artifact exceeds 20 MiB")
    with Image.open(path) as source:
        if source.width * source.height > Image.MAX_IMAGE_PIXELS:
            raise ValueError("Image exceeds 16 million pixels")
        source.load()
        source = ImageOps.exif_transpose(source)
        if "A" in source.getbands() or "transparency" in source.info:
            rgba = source.convert("RGBA")
            canvas = Image.new("RGBA", rgba.size, "white")
            return Image.alpha_composite(canvas, rgba).convert("RGB")
        return source.convert("RGB")


def dhash(image):
    pixels = list(image.convert("L").resize((9, 8), Image.Resampling.LANCZOS).getdata())
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (pixels[y * 9 + x] > pixels[y * 9 + x + 1])
    return f"{bits:016x}"


def load_frame(frame):
    image = open_rgb(frame["path"])
    width, height = image.size
    image.thumbnail((384, 384), Image.Resampling.LANCZOS)
    return {"id": frame["id"], "image": image, "width": width, "height": height,
            "dhash": dhash(image)}


def difference(left, right):
    a, b = left["image"], right["image"]
    dimension_changed = (left["width"], left["height"]) != (right["width"], right["height"])
    # Resize only for a descriptive difference metric; geometry changes are separate.
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.LANCZOS)
    delta = ImageChops.difference(a, b)
    channels = delta.split()
    maximum = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    mask = maximum.point(lambda value: 255 if value > 16 else 0)
    hist = mask.histogram()
    change_ratio = hist[255] / (a.width * a.height)
    strong_hist = maximum.point(lambda value: 255 if value > 48 else 0).histogram()
    mean = sum(ImageStat.Stat(delta).mean) / 3
    box = mask.getbbox()
    bbox = None
    if box:
        scale_x, scale_y = left["width"] / a.width, left["height"] / a.height
        bbox = {"x": math.floor(box[0] * scale_x), "y": math.floor(box[1] * scale_y),
                "width": math.ceil((box[2] - box[0]) * scale_x),
                "height": math.ceil((box[3] - box[1]) * scale_y)}
    return {"from_frame_id": left["id"], "to_frame_id": right["id"],
            "change_ratio": round(change_ratio, 7), "mean_absolute_rgb_error": round(mean, 5),
            "changed_pixels": hist[255], "strong_changed_pixels": strong_hist[255],
            "sampled_pixels": a.width * a.height,
            "normalized_mae": round(mean / 255, 7),
            "dhash_distance": (int(left["dhash"], 16) ^ int(right["dhash"], 16)).bit_count(),
            "dimension_changed": dimension_changed, "bbox": bbox}


def curate(path, bbox=None, output_format='jpeg'):
    if output_format not in ('jpeg', 'png'):
        raise ValueError('Image format must be jpeg or png')
    image = open_rgb(path)
    original_size = image.size
    if bbox is not None:
        import math
        values = [bbox.get(key) for key in ("x", "y", "width", "height")]
        if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise ValueError("Crop requires finite pixel coordinates")
        x, y, width, height = values
        if x < 0 or y < 0 or width <= 0 or height <= 0 or x + width > image.width or y + height > image.height:
            raise ValueError("Crop must be inside the source image")
        image = image.crop((int(x), int(y), int(x + width), int(y + height)))
    crop_size = image.size
    image.thumbnail((1568, 1568), Image.Resampling.LANCZOS)
    for _ in range(8):
        for quality in ((None,) if output_format == 'png' else (88, 78, 68, 58, 48, 38)):
            buffer = io.BytesIO()
            if output_format == 'png':
                image.save(buffer, format='PNG', optimize=True)
            else:
                image.save(buffer, format="JPEG", quality=quality, optimize=True)
            value = buffer.getvalue()
            if len(value) <= 350_000:
                return {"base64": base64.b64encode(value).decode("ascii"), "mime": "image/"+output_format,
                        "width": image.width, "height": image.height, "bytes": len(value),
                        "original_width": original_size[0], "original_height": original_size[1],
                        "quality": quality, "background": "white", "crop": bbox,
                        "lossless_encoding": output_format == 'png', "resized": image.size != crop_size}
        image = image.resize((max(1, round(image.width * .8)), max(1, round(image.height * .8))),
                             Image.Resampling.LANCZOS)
    raise ValueError("Unable to curate within the byte budget")


def main():
    if __version__ != EXPECTED_PILLOW:
        raise ValueError(f"Unqualified Pillow version {__version__}; expected {EXPECTED_PILLOW}")
    raw = sys.stdin.buffer.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Worker input exceeds 2 MB")
    request = json.loads(raw)
    operation = request.get("operation")
    if operation == "curate":
        return curate(request["path"], request.get("bbox"), request.get('format', 'jpeg'))
    frames = request.get("frames", [])
    if len(frames) > MAX_FRAMES:
        raise ValueError(f"Frame count exceeds {MAX_FRAMES}")
    decoded = {frame["id"]: load_frame(frame) for frame in frames}
    if len(decoded) != len(frames):
        raise ValueError("Duplicate frame identifiers")
    if operation == "analyze":
        pairs = [{"left": a["id"], "right": b["id"]} for a, b in zip(frames, frames[1:])]
    elif operation == "compare":
        pairs = request.get("pairs", [])
    else:
        raise ValueError("Unknown worker operation")
    if len(pairs) > MAX_FRAMES:
        raise ValueError("Too many image pairs")
    return {"worker": {"pillow": __version__, "mode": "cpu", "thumbnail_long_edge": 384,
                       "metric": "thumbnail_mean_absolute_rgb_error", "pixel_threshold": 16,
                       "hash": "difference_hash_64", "ssim": "NOT_COMPUTED"},
            "frames": [{key: frame[key] for key in ("id", "width", "height", "dhash")}
                       for frame in decoded.values()],
            "pairs": [difference(decoded[pair["left"]], decoded[pair["right"]]) for pair in pairs]}


try:
    result = main()
    print(json.dumps({"ok": True, "result": result}, separators=(",", ":"), allow_nan=False))
except Exception as error:
    print(json.dumps({"ok": False, "error": {"type": type(error).__name__, "message": str(error)}}))
    sys.exit(1)
