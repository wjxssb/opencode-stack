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
from itertools import islice

# Keep failure confined to this child process. The parent also sets a wall deadline. The address space holds one
# 50-million-pixel RGBA decode and the copies a view of it takes (about 200 MB each).
resource.setrlimit(resource.RLIMIT_CPU, (25, 26))
resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 * 1024 * 1024,) * 2)
resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat, __version__

EXPECTED_PILLOW = "10.2.0"
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_FRAMES = 240
# 2026-11-22: was 16 MP, which refused a 24 MP camera photo or a 6K screen outright.
Image.MAX_IMAGE_PIXELS = 50_000_000
warnings.simplefilter("error", Image.DecompressionBombWarning)


def open_rgb(path, preserve=False, require_source_samples=False):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ValueError("An absolute artifact path is required")
    if os.stat(path).st_size > MAX_INPUT_BYTES:
        raise ValueError("Image artifact exceeds 20 MiB")
    with Image.open(path) as source:
        if source.width * source.height > Image.MAX_IMAGE_PIXELS:
            raise ValueError("Image exceeds 50 million pixels")
        bits = 16 if '16' in source.mode else 32 if source.mode in ('I', 'F') else 8
        if source.format == 'PNG':
            with open(path, 'rb') as header:
                prefix = header.read(29)
            if prefix[:8] != b'\x89PNG\r\n\x1a\n' or prefix[12:16] != b'IHDR':
                raise ValueError('Invalid PNG precision header')
            bits = prefix[24]
        elif source.format == 'TIFF':
            declared = source.tag_v2.get(258, bits)
            bits = max(declared) if isinstance(declared, (tuple, list)) else int(declared)
        metadata = {'format': source.format, 'source_bit_depth': bits, 'source_mode': source.mode,
                    'orientation_applied': source.getexif().get(274, 1) != 1,
                    'source_pixels_preserved': source.mode == 'RGB' and bits <= 8}
        unsupported_mode = source.mode not in ('1', 'L', 'LA', 'P', 'RGB', 'RGBA', 'I', 'I;16', 'I;16B')
        unsupported_depth = bits > 8 and not (source.format in ('PNG', 'TIFF') and bits == 16 and source.mode in ('I', 'I;16', 'I;16B'))
        if preserve and (unsupported_depth or unsupported_mode and require_source_samples):
            raise ImagePrecisionError({'source_bit_depth': bits, 'source_mode': source.mode,
                'source_format': source.format, 'source_width': source.width, 'source_height': source.height,
                'precision_reduced': False, 'detail_returned': False})
        source.load()
        # In place: a large picture is not held twice (exif_transpose otherwise returns a copy even when upright).
        ImageOps.exif_transpose(source, in_place=True)
        if preserve and not unsupported_mode:
            result = source.copy()
            metadata['source_pixels_preserved'] = True
        elif preserve:
            try:
                result = source.convert('RGB')
            except ValueError:
                raise ImagePrecisionError({'source_bit_depth': bits, 'source_mode': source.mode,
                    'source_format': source.format, 'source_width': source.width, 'source_height': source.height,
                    'detail_returned': False})
            metadata['source_pixels_preserved'] = False
        elif "A" in source.getbands() or "transparency" in source.info:
            rgba = source if source.mode == "RGBA" else source.convert("RGBA")
            canvas = Image.new("RGBA", rgba.size, "white")
            result = Image.alpha_composite(canvas, rgba).convert("RGB")
            del rgba, canvas
            metadata['source_pixels_preserved'] = False
        else:
            result = source.convert("RGB")
        result.info['visual_source'] = metadata
        return result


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


class DetailBudgetError(ValueError):
    code = 'SOURCE_DETAIL_BUDGET'

    def __init__(self, details):
        super().__init__('Native detail exceeds the selected view budget; request one of the smaller original-pixel regions. No resized detail was returned.')
        self.details = details


class ImagePrecisionError(ValueError):
    code = 'SOURCE_PRECISION_UNSUPPORTED'

    def __init__(self, details):
        super().__init__('The supported PNG view codec cannot preserve this source mode or bit depth for the requested detail. No converted detail was returned; recover the original artifact or request its whole unchanged PNG when available and within budget.')
        self.details = details


def aim_font(size):
    try:
        return ImageFont.load_default(size=size)
    except (AttributeError, ImportError, OSError, TypeError):
        return ImageFont.load_default()


def annotated(image, annotate, source_size):
    """A copy of a whole-picture view with what a model aims by: labelled cells and numbered crop boxes."""
    view = image.copy()
    draw = ImageDraw.Draw(view)
    grid = annotate.get('grid')
    if grid:
        columns, rows = grid['columns'], grid['rows']
        cell_width, cell_height = view.width / columns, view.height / rows
        font = aim_font(max(10, min(24, int(min(cell_width, cell_height) * .22))))
        for column in range(columns):
            for row in range(rows):
                x, y = column * cell_width, row * cell_height
                draw.rectangle([x, y, x + cell_width, y + cell_height], outline=(255, 255, 0))
                name = f'{chr(65 + column)}{row + 1}'
                box = draw.textbbox((x + 3, y + 1), name, font=font)
                draw.rectangle([x + 1, y + 1, box[2] + 3, box[3] + 3], fill=(0, 0, 0))
                draw.text((x + 3, y + 1), name, fill=(255, 255, 0), font=font)
    font = aim_font(max(12, min(28, view.width // 60)))
    scale_x, scale_y = view.width / source_size[0], view.height / source_size[1]
    for mark in annotate.get('boxes', []):
        x, y = mark['x'] * scale_x, mark['y'] * scale_y
        draw.rectangle([x, y, x + mark['width'] * scale_x, y + mark['height'] * scale_y], outline=(255, 40, 40), width=3)
        box = draw.textbbox((x + 4, y + 2), str(mark['n']), font=font)
        draw.rectangle([x + 1, y + 1, box[2] + 4, box[3] + 3], fill=(255, 40, 40))
        draw.text((x + 4, y + 2), str(mark['n']), fill=(255, 255, 255), font=font)
    return view


def curate(path, bbox=None, output_format='png', byte_budget=350_000, require_source_samples=False, max_edge=1568, max_pixels=None, keep_pixels=False, annotate=None):
    if output_format not in ('jpeg', 'png'):
        raise ValueError('Image format must be jpeg or png')
    if type(byte_budget) is not int or not 1_000 <= byte_budget <= 3_932_160:
        raise ValueError('Image byte budget must be 1000..3932160')
    if type(require_source_samples) is not bool or type(keep_pixels) is not bool:
        raise ValueError('require_source_samples and keep_pixels must be boolean')
    if type(max_edge) is not int or not 1 <= max_edge <= 16384 or (max_pixels is not None and (type(max_pixels) is not int or max_pixels < 1)):
        raise ValueError('Image limits must be positive integers')
    if annotate is not None and (bbox is not None or not isinstance(annotate, dict)):
        raise ValueError('Only a whole-picture view can be annotated')
    within = lambda width, height: max(width, height) <= max_edge and (max_pixels is None or width * height <= max_pixels)
    image = open_rgb(path)
    original_size = image.size
    source_info = image.info['visual_source']
    raw = None
    if source_info['format'] == 'PNG' and not source_info['orientation_applied']:
        with open(path, 'rb') as source_file:
            raw = source_file.read()
    full = bbox is None or all(bbox.get(k) == v for k, v in zip(('x','y','width','height'), (0,0,*original_size)))
    if annotate is None and raw is not None and full and output_format == 'png' and within(*original_size) and len(raw) <= byte_budget:
        return {'base64': base64.b64encode(raw).decode('ascii'), 'mime': 'image/png', 'width': image.width, 'height': image.height,
                'bytes': len(raw), 'original_width': image.width, 'original_height': image.height,
                'quality': None, 'background': 'source', 'crop': bbox, 'lossless_encoding': True, 'resized': False,
                'purpose': 'source_detail' if bbox is not None else 'navigation_overview',
                'source_pixels_preserved': True, 'source_bit_depth': source_info['source_bit_depth'],
                'view_bit_depth': source_info['source_bit_depth'], 'precision_reduced': False,
                'source_mode': source_info['source_mode'], 'view_mode': source_info['source_mode'], 'color_mode_changed': False,
                'original_encoding_preserved': True, 'byte_budget': byte_budget}
    if bbox is not None:
        values = [bbox.get(key) for key in ("x", "y", "width", "height")]
        if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise ValueError("Crop requires finite pixel coordinates")
        x, y, width, height = values
        if x < 0 or y < 0 or width <= 0 or height <= 0 or x + width > image.width or y + height > image.height:
            raise ValueError("Crop must be inside the source image")
        left, top, right, bottom = math.floor(x), math.floor(y), math.ceil(x + width), math.ceil(y + height)
        # The whole decoded view is not needed for a crop: let it go before decoding the source samples again.
        image = None
        try:
            native = open_rgb(path, preserve=output_format == 'png', require_source_samples=require_source_samples)
            source_info = native.info['visual_source']
            image = native.crop((left, top, right, bottom))
        except ImagePrecisionError as error:
            error.details['requested_region'] = {'x': left, 'y': top, 'width': right-left, 'height': bottom-top}
            raise
        bbox = {'x': left, 'y': top, 'width': right-left, 'height': bottom-top}
    crop_size = image.size
    if bbox is None:
        image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        if max_pixels is not None and image.width * image.height > max_pixels:
            ratio = math.sqrt(max_pixels / (image.width * image.height))
            image = image.resize((max(1, math.floor(image.width * ratio)), max(1, math.floor(image.height * ratio))), Image.Resampling.LANCZOS)
    else:
        native = io.BytesIO()
        image.save(native, format='PNG', optimize=True)
        if not within(*image.size) or len(native.getvalue()) > byte_budget:
            # These are fresh crops of the original pixels, never resized views.
            # Bound the recovery catalogue to three exact, verified-fit regions.
            tw, th = min(max_edge, image.width), min(max_edge, image.height)
            while True:
                boxes = list(islice(((xx, yy, min(xx+tw, image.width), min(yy+th, image.height))
                         for yy in range(0, image.height, th) for xx in range(0, image.width, tw)), 3))
                sizes = []
                for box in boxes:
                    out = io.BytesIO()
                    image.crop(box).save(out, format='PNG', optimize=True)
                    sizes.append(len(out.getvalue()))
                if all(size <= byte_budget for size in sizes) and (max_pixels is None or tw * th <= max_pixels):
                    break
                if tw == 1 and th == 1:
                    raise ValueError('Native single-pixel PNG exceeds the selected byte budget')
                tw, th = max(1, math.floor(tw*.75)), max(1, math.floor(th*.75))
            count = math.ceil(image.width/tw)*math.ceil(image.height/th)
            raise DetailBudgetError({'byte_budget': byte_budget, 'max_edge': max_edge,
                'requested_region': bbox, 'source_width': original_size[0], 'source_height': original_size[1],
                'regions': [{'x': bbox['x']+b[0], 'y': bbox['y']+b[1], 'width': b[2]-b[0], 'height': b[3]-b[1], 'png_bytes': size}
                            for b, size in zip(boxes, sizes)], 'remaining_regions': count-len(boxes),
                'coordinate_space': 'original-artifact-pixels', 'resized_detail_returned': False})
    for _ in range(8):
        # Drawn at each size, so a smaller view keeps legible labels.
        view = image if annotate is None else annotated(image, annotate, original_size)
        for quality in ((None,) if output_format == 'png' else (88, 78, 68, 58, 48, 38)):
            buffer = io.BytesIO()
            if output_format == 'png':
                view.save(buffer, format='PNG', optimize=True)
            else:
                view.save(buffer, format="JPEG", quality=quality, optimize=True)
            value = buffer.getvalue()
            if len(value) <= byte_budget:
                view_bits = value[24] if output_format == 'png' else 8
                if bbox is not None and output_format == 'png' and view_bits < source_info['source_bit_depth']:
                    raise ImagePrecisionError({'source_bit_depth': source_info['source_bit_depth'], 'view_bit_depth': view_bits,
                        'source_width': original_size[0], 'source_height': original_size[1], 'requested_region': bbox,
                        'precision_reduced': False, 'detail_returned': False})
                return {"base64": base64.b64encode(value).decode("ascii"), "mime": "image/"+output_format,
                        "width": image.width, "height": image.height, "bytes": len(value),
                        "original_width": original_size[0], "original_height": original_size[1],
                        "quality": quality, "background": "source" if bbox is not None and output_format == 'png' else "white", "crop": bbox,
                        "lossless_encoding": output_format == 'png', "resized": image.size != crop_size,
                        'purpose': 'source_detail' if bbox is not None else 'navigation_overview',
                        'source_pixels_preserved': annotate is None and image.size == crop_size and output_format == 'png' and source_info['source_pixels_preserved'] and source_info['source_bit_depth'] <= view_bits,
                        'source_bit_depth': source_info['source_bit_depth'],
                        'view_bit_depth': view_bits,
                        'precision_reduced': source_info['source_bit_depth'] > view_bits,
                        'source_mode': source_info['source_mode'], 'view_mode': image.mode,
                        'color_mode_changed': source_info['source_mode'] != image.mode,
                        'byte_budget': byte_budget}
        if bbox is not None:
            raise ValueError('Explicit detail did not fit its native encoding; no resized fallback applied')
        if keep_pixels and output_format == 'png':
            # A photo as PNG fits the budget only at a fraction of the size the model can take; the view says what it is.
            output_format = 'jpeg'
            continue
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
        return curate(request["path"], request.get("bbox"), request.get('format', 'png'), request.get('byte_budget', 350_000), request.get('require_source_samples', False),
                      request.get('max_edge', 1568), request.get('max_pixels'), request.get('keep_pixels', False), request.get('annotate'))
    if operation == "size":
        image = open_rgb(request["path"])
        return {"width": image.width, "height": image.height}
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
    print(json.dumps({"ok": False, "error": {"type": type(error).__name__, "message": str(error),
          **({'code': error.code, 'details': error.details} if isinstance(error, (DetailBudgetError, ImagePrecisionError)) else {})}}))
    sys.exit(1)
