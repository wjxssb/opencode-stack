#!/usr/bin/python3
"""Bounded pixel measurements, not a visual or editorial quality verdict.

Called only inside the existing no-network/no-GPU document bwrap sandbox.
Poppler is already used by render.js. P5 grayscale avoids image dependencies;
all page artwork contributes, whether or not the PDF contains a text layer.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
import time

MAX_PAGES = 20
MAX_EDGE = 640
MAX_PIXELS = MAX_EDGE * MAX_EDGE
MAX_IMAGE_BYTES = MAX_PIXELS + 4096
MAX_PDF_BYTES = 64 * 1024 * 1024
WALL_SECONDS = 20.0
PAGE_SECONDS = 3.0
MEMORY_BYTES = 256 * 1024 * 1024
FOOTER_FRACTION = 0.08


def bounded_limit(which, value):
    soft, hard = resource.getrlimit(which)
    values = [value] + [v for v in (soft, hard) if v != resource.RLIM_INFINITY]
    value = min(values)
    resource.setrlimit(which, (value, value))


def pgm_pixels(data, *, max_edge=MAX_EDGE, max_pixels=MAX_PIXELS):
    """Parse only bounded, 8-bit binary PGM; never decode compressed data."""
    if len(data) > max_pixels + 4096:
        raise ValueError('RASTER_BYTE_LIMIT')
    pos = 0

    def token():
        nonlocal pos
        while pos < len(data) and pos < 4096:
            if data[pos] in b' \t\r\n\v\f':
                pos += 1
            elif data[pos] == 35:
                end = data.find(b'\n', pos, 4096)
                if end < 0:
                    raise ValueError('PGM_HEADER')
                pos = end + 1
            else:
                start = pos
                while pos < len(data) and pos < 4096 and data[pos] not in b' \t\r\n\v\f#':
                    pos += 1
                return data[start:pos]
        raise ValueError('PGM_HEADER')

    magic, width, height, maximum = token(), int(token()), int(token()), int(token())
    if magic != b'P5' or maximum != 255:
        raise ValueError('PGM_FORMAT')
    if not (32 <= width <= max_edge and 32 <= height <= max_edge and width * height <= max_pixels):
        raise ValueError('RASTER_DIMENSION_LIMIT')
    if pos >= len(data) or data[pos] not in b' \t\r\n\v\f':
        raise ValueError('PGM_SEPARATOR')
    # Consume exactly the header delimiter, not any white-valued pixel bytes.
    pos += 2 if data[pos:pos + 2] == b'\r\n' else 1
    if len(data) - pos != width * height:
        raise ValueError('PGM_PAYLOAD_SIZE')
    return width, height, memoryview(data)[pos:]


def measure(data):
    width, height, pixels = pgm_pixels(data)
    x0, x1 = math.floor(width * .05), math.ceil(width * .95)
    y0, y1 = math.floor(height * .04), math.floor(height * (1 - FOOTER_FRACTION))
    row_width, body_height = x1 - x0, y1 - y0
    active_rows, ink = [], 0
    minimum_row_ink = max(2, math.ceil(row_width * .003))
    for y in range(y0, y1):
        n = sum(value < 240 for value in pixels[y * width + x0:y * width + x1])
        ink += n
        active_rows.append(n >= minimum_row_ink)
    longest = run = trailing = 0
    for active in active_rows:
        run = 0 if active else run + 1
        longest = max(longest, run)
    for active in reversed(active_rows):
        if active:
            break
        trailing += 1
    band_ratio, bottom_ratio = longest / body_height, trailing / body_height
    ink_fraction = ink / (body_height * row_width)
    reasons = []
    if bottom_ratio >= .28:
        reasons.append('LARGE_BOTTOM_WHITESPACE')
    if band_ratio >= .35:
        reasons.append('LARGE_VERTICAL_WHITESPACE_BAND')
    if ink_fraction < .004:
        reasons.append('SPARSE_OR_BLANK_BODY')
    # Full-width row occupancy misses an empty final column when another column
    # has text on every row. Measure bounded two-dimensional gaps as well.
    cols, rows = 24, 32
    grid = []
    for gy in range(rows):
        ya, yb = y0 + gy * body_height // rows, y0 + (gy + 1) * body_height // rows
        line = []
        for gx in range(cols):
            xa, xb = x0 + gx * row_width // cols, x0 + (gx + 1) * row_width // cols
            marks = sum(value < 240 for y in range(ya, yb) for value in pixels[y * width + xa:y * width + xb])
            line.append(marks == 0)
        grid.append(line)
    best = (0, 0, 0, 0, 0)
    for top in range(rows):
        free = [True] * cols
        for bottom in range(top, rows):
            free = [a and b for a, b in zip(free, grid[bottom])]
            start = 0
            for end in range(cols + 1):
                if end < cols and free[end]:
                    continue
                area = (end - start) * (bottom - top + 1)
                if area > best[0]:
                    best = (area, start, top, end, bottom + 1)
                start = end + 1
    area, left, top, right, bottom = best
    blank_rect = [(x0 + left * row_width / cols) / width, (y0 + top * body_height / rows) / height,
                  (x0 + right * row_width / cols) / width, (y0 + bottom * body_height / rows) / height]
    if area / (cols * rows) >= .12 and (right - left) / cols >= .2 and (bottom - top) / rows >= .2:
        reasons.append('LARGE_TWO_DIMENSIONAL_WHITESPACE')
    return {
        'status': 'REVIEW_SUGGESTED' if reasons else 'NO_LARGE_GAP_OBSERVED',
        'reasons': reasons,
        'width': width, 'height': height,
        'rasterSHA256': hashlib.sha256(data).hexdigest(),
        'bodyRectangle': [x0, y0, x1 - x0, body_height],
        'footerExcludedFraction': FOOTER_FRACTION,
        'inkFraction': round(ink_fraction, 5),
        'longestBlankBandFraction': round(band_ratio, 5),
        'bottomBlankFraction': round(bottom_ratio, 5),
        'largestBlankRectangle': [round(v, 5) for v in blank_rect],
        'largestBlankBodyFraction': round(area / (cols * rows), 5),
        'blankRectangleCoordinates': 'NORMALIZED_DISPLAYED_PAGE_LEFT_TOP_RIGHT_BOTTOM',
        'measurementGrid': [cols, rows],
        'interpretation': 'ADVISORY_ONLY_COVER_IMAGE_OR_SECTION_PAGES_MAY_BE_INTENTIONAL',
    }


def scan(pdf, total_pages, out_dir, selected_pages=None):
    started = time.monotonic()
    deadline = started + WALL_SECONDS
    result = {
        'schema': 'opencode.document.pixel-whitespace-advisory/v1',
        'status': 'NOT_REVIEWED', 'visualReview': 'NOT_PERFORMED',
        'measurement': 'LOW_RES_COMPLETE_PAGE_PIXELS_INCLUDING_IMAGES',
        'policy': 'ADVISORY_ONLY_NEVER_BLOCKS_WRITE',
        'limitations': ['Does not judge paragraph splits, reading order or typography.',
                        'Covers, image pages and intentional whitespace can trigger review.',
                        'Dark or textured page backgrounds can hide whitespace.'],
        'totalPages': total_pages, 'pages': [], 'unreviewed': [],
        'limits': {'pages': MAX_PAGES, 'edgePixels': MAX_EDGE,
                   'wallSeconds': WALL_SECONDS, 'perPageSeconds': PAGE_SECONDS,
                   'perProcessAddressSpaceBytes': MEMORY_BYTES,
                   'maxConcurrentRendererProcesses': 1, 'pdfBytes': MAX_PDF_BYTES},
    }
    if not isinstance(total_pages, int) or not 1 <= total_pages <= 1_000_000:
        result['reason'] = 'PAGE_COUNT_UNAVAILABLE'
        return result
    if selected_pages is not None and (not selected_pages or len(selected_pages) > MAX_PAGES or
            any(not isinstance(p, int) or not 1 <= p <= total_pages for p in selected_pages)):
        raise ValueError('SELECTED_PAGES_INVALID')
    if selected_pages is not None:
        result['requestedPages'] = selected_pages
        result['coverage'] = 'SELECTED_PAGES_ONLY'
    st = os.stat(pdf, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_PDF_BYTES:
        result['unreviewed'] = [{'first': 1, 'last': total_pages, 'status': 'NOT_REVIEWED', 'reason': 'PDF_SIZE_OR_TYPE_LIMIT'}]
        return result
    digest = hashlib.sha256()
    with open(pdf, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            if time.monotonic() >= deadline:
                result['unreviewed'] = [{'first': 1, 'last': total_pages, 'status': 'NOT_REVIEWED', 'reason': 'TIME_BUDGET'}]
                return result
            digest.update(block)
    result['stagedPdfSHA256'] = digest.hexdigest()
    prefix = Path(out_dir) / 'pixel-page'
    raster = prefix.with_suffix('.pgm')
    last_attempted = 0
    selection = selected_pages if selected_pages is not None else list(range(1, min(MAX_PAGES, total_pages) + 1))
    attempted = 0
    for page in selection:
        remaining = deadline - time.monotonic()
        if remaining <= .05:
            break
        last_attempted = page
        attempted += 1
        try:
            raster.unlink(missing_ok=True)
            completed = subprocess.run(
                ['/usr/bin/pdftoppm', '-gray', '-scale-to', str(MAX_EDGE),
                 '-f', str(page), '-l', str(page), '-singlefile', str(pdf), str(prefix)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=min(PAGE_SECONDS, remaining), check=False)
            if completed.returncode != 0:
                raise ValueError('RASTER_RENDER_FAILED')
            if raster.stat().st_size > MAX_IMAGE_BYTES:
                raise ValueError('RASTER_BYTE_LIMIT')
            row = measure(raster.read_bytes())
            result['pages'].append({'page': page, **row})
        except subprocess.TimeoutExpired:
            result['unreviewed'].append({'first': page, 'last': page, 'status': 'NOT_REVIEWED', 'reason': 'PAGE_TIME_BUDGET'})
        except (OSError, ValueError, MemoryError) as error:
            reason = str(error) if isinstance(error, ValueError) else type(error).__name__
            result['unreviewed'].append({'first': page, 'last': page, 'status': 'NOT_REVIEWED', 'reason': reason})
        finally:
            raster.unlink(missing_ok=True)
    if selected_pages is not None:
        result['unreviewed'].extend({'first': p, 'last': p, 'status': 'NOT_REVIEWED', 'reason': 'TIME_BUDGET'} for p in selection[attempted:])
    elif last_attempted < total_pages:
        result['unreviewed'].append({'first': last_attempted + 1, 'last': total_pages, 'status': 'NOT_REVIEWED',
                                    'reason': 'PAGE_LIMIT' if last_attempted == MAX_PAGES else 'TIME_BUDGET'})
    result['status'] = 'ADVISORY_AVAILABLE' if result['pages'] else 'NOT_REVIEWED'
    result['reviewSuggestedPages'] = [row['page'] for row in result['pages'] if row['status'] == 'REVIEW_SUGGESTED']
    result['elapsedSeconds'] = round(time.monotonic() - started, 3)
    return result


def main():
    try:
        bounded_limit(resource.RLIMIT_AS, MEMORY_BYTES)
        bounded_limit(resource.RLIMIT_CPU, 25)
        bounded_limit(resource.RLIMIT_FSIZE, 2 * 1024 * 1024)
        bounded_limit(resource.RLIMIT_NOFILE, 64)
        if len(sys.argv) not in (3, 4) or sys.argv[1] != '/work/in/r.pdf':
            raise ValueError('SANDBOX_ARGUMENTS_REQUIRED')
        selected = [int(p) for p in sys.argv[3].split(',')] if len(sys.argv) == 4 else None
        result = scan(Path(sys.argv[1]), int(sys.argv[2]), Path('/work/out'), selected)
    except Exception as error:
        # Neither document content nor parser stderr is copied into the advice.
        result = {'schema': 'opencode.document.pixel-whitespace-advisory/v1',
                  'status': 'NOT_REVIEWED', 'visualReview': 'NOT_PERFORMED',
                  'reason': type(error).__name__}
    print(json.dumps(result, separators=(',', ':')))


if __name__ == '__main__':
    main()
