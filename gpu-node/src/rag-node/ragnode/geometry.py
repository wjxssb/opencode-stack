"""Map a parser's CropBox view to the client's displayed MediaBox coordinates."""


def page_geometry(page):
    import pymupdf as fitz
    crop = fitz.Rect(page.cropbox)
    position = fitz.Point(page.cropbox_position)
    inverse = fitz.Matrix(page.derotation_matrix)
    size = (page.rect.width, page.rect.height)
    try:
        page.set_cropbox(page.mediabox)
        offset = position - page.cropbox_position
        rotation = fitz.Matrix(page.rotation_matrix)
        media = (page.rect.width, page.rect.height)
    finally:
        page.set_cropbox(crop)
    return {'crop_size': size, 'media_size': media, 'offset': (offset.x, offset.y),
            'inverse': tuple(inverse), 'rotation': tuple(rotation)}


def media_box(rect, geometry, normalized_crop=False):
    import pymupdf as fitz
    box = fitz.Rect(rect)
    if normalized_crop:
        w, h = geometry['crop_size']
        box = fitz.Rect(box.x0 * w, box.y0 * h, box.x1 * w, box.y1 * h) * fitz.Matrix(*geometry['inverse'])
    dx, dy = geometry['offset']
    box = fitz.Rect(box.x0 + dx, box.y0 + dy, box.x1 + dx, box.y1 + dy) * fitz.Matrix(*geometry['rotation'])
    w, h = geometry['media_size']
    return [max(0., min(1., v)) for v in (box.x0 / w, box.y0 / h, box.x1 / w, box.y1 / h)]


def map_blocks(blocks, image):
    geometry = image.info.get('pdf_geometry')
    if geometry:
        return [dict(b, bbox=media_box(b['bbox'], geometry, normalized_crop=True)) if b.get('bbox') else b for b in blocks]
    return blocks
