#!/usr/bin/python3
"""Measure an explicit layout contract against immutable staged PDF pixels.

This is a ruler, not a readability, completeness or aesthetic judge. Region
boundaries and acceptance thresholds must come from the requested layout.
"""
import hashlib
import json
import math
from pathlib import Path
import re
import resource
import subprocess
import sys
import tempfile

from page_whitespace_advisory import pgm_pixels, bounded_limit

SCHEMA = 'opencode.document.layout-contract/v1'
MAX_PIXELS = 16_000_000


def number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def validate(contract):
    if not isinstance(contract, dict) or contract.get('schema') != SCHEMA:
        raise ValueError('CONTRACT_SCHEMA_REQUIRED')
    if not re.fullmatch('[a-f0-9]{64}', str(contract.get('expected_sha256', ''))):
        raise ValueError('EXACT_SOURCE_SHA256_REQUIRED')
    count = contract.get('expected_pages')
    if type(count) is not int or not 1 <= count <= 20:
        raise ValueError('EXPECTED_PAGES_1_TO_20_REQUIRED')
    dpi = contract.get('dpi', 150)
    if type(dpi) is not int or not 72 <= dpi <= 300:
        raise ValueError('DPI_72_TO_300_REQUIRED')
    regions = contract.get('regions')
    if not isinstance(regions, list) or not 1 <= len(regions) <= 100:
        raise ValueError('EXPLICIT_REGIONS_REQUIRED')
    seen = set()
    for region in regions:
        if not isinstance(region, dict):
            raise ValueError('INVALID_REGION')
        page, name, box = region.get('page'), region.get('id'), region.get('box')
        if type(page) is not int or not 1 <= page <= count or not isinstance(name, str) or not 1 <= len(name) <= 64 or (page, name) in seen:
            raise ValueError('UNIQUE_PAGE_REGION_REQUIRED')
        seen.add((page, name))
        if not isinstance(box, list) or len(box) != 4 or not all(number(v, 0, 1) for v in box) or box[0] >= box[2] or box[1] >= box[3]:
            raise ValueError('NORMALIZED_BOX_X0_Y0_X1_Y1_REQUIRED')
        for key in ('min_bottom_reach', 'min_row_coverage', 'max_blank_band'):
            if not number(region.get(key), 0, 1):
                raise ValueError('ALL_THREE_EXPLICIT_THRESHOLDS_REQUIRED')
    if {r['page'] for r in regions} != set(range(1, count + 1)):
        raise ValueError('EVERY_EXPECTED_PAGE_NEEDS_REGIONS')
    return count, dpi


def measure(data, region):
    width, height, pixels = pgm_pixels(data, max_edge=10_000, max_pixels=MAX_PIXELS)
    x0, y0, x1, y1 = region['box']
    x0, y0, x1, y1 = math.floor(x0*width), math.floor(y0*height), math.ceil(x1*width), math.ceil(y1*height)
    if x1-x0 < 8 or y1-y0 < 8:
        raise ValueError('REGION_TOO_SMALL_AT_SELECTED_DPI')
    minimum = max(1, math.ceil((x1-x0)*.002))
    rows = [sum(p < 240 for p in pixels[y*width+x0:y*width+x1]) >= minimum for y in range(y0, y1)]
    longest = run = 0
    for ink in rows:
        run = 0 if ink else run+1
        longest = max(longest, run)
    marks = [i for i, ink in enumerate(rows) if ink]
    values = {'bottom_reach': (marks[-1]+1)/len(rows) if marks else 0,
              'row_coverage': len(marks)/len(rows), 'blank_band': longest/len(rows)}
    failures = [key for key, actual in values.items() if
                (actual > region['max_blank_band'] if key == 'blank_band' else actual < region['min_'+key])]
    return {'id': region['id'], 'page': region['page'], 'box': region['box'],
            'pixel_box': [x0, y0, x1, y1], 'metrics': values,
            'thresholds': {key: region[key] for key in ('min_bottom_reach', 'min_row_coverage', 'max_blank_band')},
            'status': 'FAIL_REQUIREMENTS' if failures else 'PASS_REQUIREMENTS', 'failed_metrics': failures}


def verify(pdf, contract):
    count, dpi = validate(contract)
    if pdf.stat().st_size > 64*1024*1024:
        raise ValueError('PDF_BYTE_LIMIT')
    with pdf.open('rb') as source:
        raw = source.read(64*1024*1024+1)
    if len(raw) > 64*1024*1024:
        raise ValueError('PDF_BYTE_LIMIT')
    sha = hashlib.sha256(raw).hexdigest()
    result = {'schema': SCHEMA, 'sha256': sha, 'expected_sha256': contract['expected_sha256'],
              'source_bytes': len(raw), 'dpi': dpi, 'visual_review': 'NOT_PERFORMED',
              'scope': 'Declared region pixel occupancy only; no claim of readable text, correct formulas, complete content or aesthetic quality.',
              'regions': [], 'raster_pages': []}
    if sha != contract['expected_sha256']:
        return dict(result, status='FAIL_SOURCE_IDENTITY')
    metadata = subprocess.run(['pdfinfo', '-f', '1', '-l', str(count), '-box', str(pdf)], check=True, capture_output=True, timeout=15, env={'PATH':'/usr/bin:/bin','LC_ALL':'C'})
    match = re.search(rb'^Pages:\s+(\d+)\s*$', metadata.stdout, re.M)
    if not match:
        raise ValueError('PAGE_COUNT_UNAVAILABLE')
    actual_count = int(match[1]); result['page_count'] = actual_count
    if actual_count != count:
        return dict(result, status='FAIL_PAGE_COUNT', expected_pages=count)
    # pdfinfo's displayed page size corresponds to CropBox; render that same
    # box. Refuse rather than silently reduce requested DPI or allocate first.
    sizes = {int(n):(float(w),float(h)) for n,w,h in re.findall(rb'^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+) pts',metadata.stdout,re.M)}
    if set(sizes) != set(range(1,count+1)):
        return dict(result,status='NOT_MEASURED',reason='PAGE_DIMENSIONS_UNAVAILABLE')
    planned_pixels = 0
    for page,(width,height) in sizes.items():
        x,y = math.ceil(width*dpi/72),math.ceil(height*dpi/72)
        planned_pixels += x*y
        if min(x,y)<32 or max(x,y)>10_000 or x*y>MAX_PIXELS or planned_pixels>100_000_000:
            return dict(result,status='NOT_MEASURED',reason='RASTER_DIMENSION_LIMIT',page=page,planned_pixels=x*y)
    total_pixels = 0
    with tempfile.TemporaryDirectory(prefix='layout-contract-') as scratch:
        for page in range(1, count+1):
            prefix = str(Path(scratch)/'page')
            subprocess.run(['pdftoppm','-f',str(page),'-l',str(page),'-singlefile','-cropbox','-r',str(dpi),'-gray',str(pdf),prefix], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
            image = Path(prefix+'.pgm')
            with image.open('rb') as raster:
                data = raster.read(MAX_PIXELS+4097)
            image.unlink()
            width, height, _ = pgm_pixels(data, max_edge=10_000, max_pixels=MAX_PIXELS)
            total_pixels += width*height
            if total_pixels > 100_000_000:
                raise ValueError('TOTAL_RASTER_PIXEL_LIMIT')
            result['raster_pages'].append({'page':page,'width':width,'height':height,'sha256':hashlib.sha256(data).hexdigest()})
            result['regions'].extend(measure(data,r) for r in contract['regions'] if r['page'] == page)
    with pdf.open('rb') as source:
        current = source.read(64*1024*1024+1)
    if hashlib.sha256(current).hexdigest() != sha:
        return dict(result, status='FAIL_SOURCE_CHANGED')
    return dict(result, status='PASS_REQUIREMENTS' if all(r['status']=='PASS_REQUIREMENTS' for r in result['regions']) else 'FAIL_REQUIREMENTS')


if __name__ == '__main__':
    # Inherited by Poppler. Limits apply before decoding, allocating or writing
    # a raster, including malformed PDFs that lie in their page metadata.
    bounded_limit(resource.RLIMIT_AS,384*1024*1024)
    bounded_limit(resource.RLIMIT_FSIZE,MAX_PIXELS+4096)
    bounded_limit(resource.RLIMIT_CPU,75)
    bounded_limit(resource.RLIMIT_CORE,0)
    try:
        with Path(sys.argv[2]).open('rb') as source:
            contract_raw=source.read(128*1024+1)
        if len(contract_raw)>128*1024:
            raise ValueError('CONTRACT_BYTE_LIMIT')
        output=verify(Path(sys.argv[1]),json.loads(contract_raw))
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        reason=str(error) if re.fullmatch('[A-Z_]+',str(error)) else type(error).__name__
        output={'schema':SCHEMA,'status':'NOT_MEASURED','reason':reason,'visual_review':'NOT_PERFORMED'}
    print(json.dumps(output,separators=(',',':')))
