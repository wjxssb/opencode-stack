"""What a model gets of a picture: never only a shrunken copy, every place with a name, nothing drawn over what is read; and what changed between two."""
import base64
import io
import math
import threading

from PIL import Image, ImageChops, ImageDraw, ImageFont

from screen import inside

VIEW, AREA = 1568, 2_000_000  # the long side and the pixels of one picture that every model takes in without shrinking it
BAND, OVERLAP = 26, 64      # the height of a ruler or a caption; what neighbouring sharp parts share, so that nothing is only on an edge
RIGHT, BOTTOM = 40, 20      # the rulers of screen pixels at the right of a picture (y) and below it (x)
GAP_X, GAP_Y = 64, 34       # how far apart, in the picture, two numbers of those rulers stand at least
THIN = 100                  # a strip (a bar) thinner than this is enlarged
PARTS = 12                  # sharp parts of one answer
PNG_MOST, JPEG_MOST, ALL_MOST = 700_000, 1_300_000, 6_000_000   # bytes of base64: of one picture, and of all pictures of one answer
COLUMNS, ROWS = 8, 5
INK, PAPER, MARK = (235, 235, 235), (32, 32, 32), (255, 138, 0)
NAMES = 'ABCDEFGHIJKL'
_fonts, _model = {}, threading.local()


def for_model(vision):
    """The room of one picture for the model this thread's call is from (its own image limits, as OpenCode sends them with a call), so that nothing is
    shrunk again on the way to it: "each pixel as it is" and the numbers on the rulers are true of what it sees (2026-12-23: a model that takes 1.05
    million pixels got 1.4 million as sharp, shrunk to 86 %)."""
    side, area = (vision or {}).get('maxSide'), (vision or {}).get('maxPixels')
    _model.room = (int(min(VIEW, side)) if side else VIEW, int(min(AREA, area)) if area else AREA)


def room_of():
    return getattr(_model, 'room', (VIEW, AREA))


def font(size):
    if size not in _fonts:
        for path in ('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'):
            try:
                _fonts[size] = ImageFont.truetype(path, size)
                break
            except OSError:
                continue
        else:
            _fonts[size] = ImageFont.load_default()
    return _fonts[size]


def encode(image, most=JPEG_MOST):
    """(mime, base64, quality or None) of a picture: PNG, or a JPEG without colour subsampling where the PNG is large (a photograph filling it)."""
    out = io.BytesIO()
    # Level 1: about three times faster than 6 for screenshots, a little larger; the budget below still holds.
    image.save(out, 'PNG', optimize=False, compress_level=1)
    mime, quality = 'image/png', None
    if out.tell() * 4 / 3 > min(PNG_MOST, most):
        for quality in (95, 92, 88, 80, 70, 55, 40, 25):
            out, mime = io.BytesIO(), 'image/jpeg'
            image.save(out, 'JPEG', quality=quality, subsampling=0)
            if out.tell() * 4 / 3 <= most:
                break
    return mime, base64.b64encode(out.getvalue()).decode('ascii'), quality


def encoded(pictures):
    """[(mime, base64)] of an answer's pictures within its budget, and what to say of the ones that are not exact."""
    most = min(JPEG_MOST, ALL_MOST // max(1, len(pictures)))
    done = [encode(p, most) for p in pictures]
    lossy = [(n, q) for n, (_, _, q) in enumerate(done, 1) if q]
    words = [f"Picture{'s' if len(lossy) > 1 else ''} {', '.join(str(n) for n, _ in lossy)} {'are' if len(lossy) > 1 else 'is'} JPEG (a photograph fills {'them' if len(lossy) > 1 else 'it'}; quality {min(q for _, q in lossy)}): close to the pixels, not exactly them."] if lossy else []
    return [(mime, data) for mime, data, _ in done], words


# ---------------------------------------------------------------- places by name
def grid(size):
    if max(size) > 8 * min(size):
        return (COLUMNS, 1) if size[0] >= size[1] else (1, COLUMNS)
    return (COLUMNS, ROWS) if size[0] >= size[1] else (ROWS, COLUMNS)


def cell_box(box, cells, c0, r0, c1, r1):
    """The box of a block of cells of a sheet, in the picture."""
    x, y, w, h = box
    x0, y0, x1, y1 = x + w * c0 / cells[0], y + h * r0 / cells[1], x + w * (c1 + 1) / cells[0], y + h * (r1 + 1) / cells[1]
    return round(x0), round(y0), max(1, round(x1) - round(x0)), max(1, round(y1) - round(y0))


def step_of(factor, gap):
    """The screen pixels between two numbers of a ruler: a round number that stands at least `gap` pixels of the picture from the next."""
    return next((step for step in (5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000) if step * factor >= gap), 10000)


def marks(origin, length, factor, gap):
    """[(where in the picture, screen pixel, has a number)] along one side of a picture of `length` pixels whose first pixel is the screen pixel `origin`,
    `factor` picture pixels for each screen pixel: every multiple of a round step has a number, a mark half way between has none."""
    step = step_of(factor, gap)
    half = step // 2 if step % 2 == 0 and step / 2 * factor >= 8 else step
    first, last = -(-origin // half) * half, origin + length / factor
    return [((v - origin) * factor, v, v % step == 0) for v in range(first, int(last) + 1, half) if (v - origin) * factor < length]


def ruled(image, cells, caption='', pixels=None):
    """The picture with letters above and numbers beside it: a way to name a part of it that does not depend on pixel counting. With `pixels`
    (x, y, factor: where its corner is on the screen and how much larger it is drawn), screen pixels stand below it (x) and at its right (y): a point
    read there is a point of the screen, whatever the picture's own size."""
    columns, rows = cells
    top = BAND * (2 if caption else 1)
    pixels = None if pixels is None else (round(pixels[0]), round(pixels[1]), pixels[2])
    out = Image.new('RGB', (image.width + BAND + (RIGHT if pixels else 0), image.height + top + (BOTTOM if pixels else 0)), PAPER)
    out.paste(image, (BAND, top))
    draw = ImageDraw.Draw(out)
    if caption:
        draw.text((BAND, BAND / 2), caption, fill=INK, font=font(17), anchor='lm')
    for c in range(columns):
        x0, x1 = BAND + image.width * c / columns, BAND + image.width * (c + 1) / columns
        draw.line([(x0, top - 22), (x0, top - 1)], fill=INK)
        draw.text(((x0 + x1) / 2, top - BAND / 2), chr(65 + c), fill=INK, font=font(17), anchor='mm')
    for r in range(rows):
        y0, y1 = top + image.height * r / rows, top + image.height * (r + 1) / rows
        draw.line([(4, y0), (BAND - 1, y0)], fill=INK)
        draw.text((BAND / 2, (y0 + y1) / 2), str(r + 1), fill=INK, font=font(17), anchor='mm')
    if pixels:
        x, y, factor = pixels
        low, side = top + image.height, BAND + image.width
        for at, value, named in marks(x, image.width, factor, GAP_X):
            draw.line([(BAND + at, low), (BAND + at, low + (6 if named else 3))], fill=INK)
            if named:
                words = str(value)
                half = font(13).getlength(words) / 2
                draw.text((min(max(BAND + at, half + 1), out.width - half - 1), low + 13), words, fill=INK, font=font(13), anchor='mm')
        for at, value, named in marks(y, image.height, factor, GAP_Y):
            draw.line([(side, top + at), (side + (6 if named else 3), top + at)], fill=INK)
            if named:
                draw.text((side + 8, min(max(top + at, 8), out.height - 8)), str(value), fill=INK, font=font(13), anchor='lm')
    return out


def larger(image, times):
    return image if times == 1 else image.resize((image.width * times, image.height * times), Image.LANCZOS)


def enlargement(size):
    """How often a small picture is enlarged: what is small on the screen must not be small for the model, too."""
    long = max(size)
    side, area = room_of()
    return next((t for t in (6, 4, 3) if t * long <= 720), 2 if 2 * long <= side - BAND - RIGHT and 4 * size[0] * size[1] <= area / 2 else 1)


def said(times):
    return 'each pixel as it is' if times == 1 else f'enlarged {times} times'


# ---------------------------------------------------------------- strips
def quiet_cuts(image, n, reach):
    """Where to cut a wide strip into n pieces: near the even places, where the least is drawn."""
    flow = [0] * image.width
    for dx, dy in ((1, 0), (0, 1)):     # along the strip, and across it: inside of an icon of one colour nothing moves along
        moved = ImageChops.difference(image, ImageChops.offset(image, dx, dy)).split()
        flow = [a + b for a, b in zip(flow, ImageChops.lighter(ImageChops.lighter(moved[0], moved[1]), moved[2]).convert('F').resize((image.width, 1), Image.BOX).getdata())]
    cuts = [0]
    for k in range(1, n):
        even = round(image.width * k / n)
        best = min(range(max(8, even - reach), min(image.width - 8, even + reach) + 1), key=lambda x: (sum(flow[x - 6:x + 7]), abs(x - even)), default=even)
        cuts.append(best)
    return [*cuts, image.width]


def strips(image):
    """A long strip (a bar) as pieces one above the other, or beside one another, never smaller than on the screen: thin ones larger, each piece with a number
    and letters. (None, '', {}) when it is no such strip, or too thick for that."""
    wide = image.width >= image.height
    long, short = max(image.size), min(image.size)
    if long <= 8 * short or long <= 640:
        return None, '', {}
    band, (view, area) = BAND if wide else 2 * BAND, room_of()
    for times in (3, 2, 1) if short < 28 else (2, 1) if short < THIN else (1,):
        room = view // times if wide else (view - BAND) // times
        n = 1 if long <= room else -(-long // int(0.9 * room))
        n += 1 - n % 2 if wide else 0       # an odd number: what stands in the middle of a bar is whole
        thick = n * (short * times + band + 10)
        if thick <= view and thick * min(long, room) * times <= area:
            break
    else:
        return None, '', {}
    flat = image if wide else image.transpose(Image.TRANSPOSE)
    cuts = quiet_cuts(flat, n, max(0, (room - -(-long // n)) // 2))
    sheets, parts = {}, []
    for k, (a, b) in enumerate(zip(cuts, cuts[1:]), 1):
        box = (a, 0, b - a, short) if wide else (0, a, short, b - a)
        sheets[str(k)] = (box, (COLUMNS, 1) if wide else (1, COLUMNS))
        parts.append((k, larger(image.crop((box[0], box[1], box[0] + box[2], box[1] + box[3])), times)))
    if wide:
        out = Image.new('RGB', (max(p.width for _, p in parts), sum(p.height + band + 10 for _, p in parts)), PAPER)
    else:
        out = Image.new('RGB', (sum(p.width + band + 10 for _, p in parts), BAND + max(p.height for _, p in parts)), PAPER)
    draw, at = ImageDraw.Draw(out), 0
    for k, p in parts:
        if wide:
            for c in range(COLUMNS):
                x0, x1 = p.width * c / COLUMNS, p.width * (c + 1) / COLUMNS
                draw.line([(x0, at + 4), (x0, at + band - 1)], fill=INK)
                draw.text(((x0 + x1) / 2, at + band / 2), f'{k}:{chr(65 + c)}', fill=INK, font=font(15), anchor='mm')
            out.paste(p, (0, at + band))
            at += p.height + band + 10
        else:
            draw.text((at + band + p.width / 2, BAND / 2), str(k), fill=INK, font=font(17), anchor='mm')
            for r in range(COLUMNS):
                y0, y1 = BAND + p.height * r / COLUMNS, BAND + p.height * (r + 1) / COLUMNS
                draw.line([(at + 4, y0), (at + band - 1, y0)], fill=INK)
                draw.text((at + band / 2, (y0 + y1) / 2), f'{k}:A{r + 1}', fill=INK, font=font(13), anchor='mm')
            out.paste(p, (at + band, BAND))
            at += p.width + band + 10
    order = ('from left to right, one above the other' if wide else 'from top to bottom, one beside the other') if n > 1 else ''
    return out, (f'cut into {n} pieces {order}, ' if n > 1 else '') + said(times), sheets


# ---------------------------------------------------------------- sharp parts
def spans(length, most):
    """Where the sharp parts of one direction begin and end."""
    n = 1 if length <= most else -(-(length - OVERLAP) // (most - OVERLAP))
    size = -(-(length + OVERLAP * (n - 1)) // n)
    return [(min(i * (size - OVERLAP), max(0, length - size)), min(length, i * (size - OVERLAP) + size)) for i in range(n)]


def tiles(size):
    """Boxes (x, y, w, h) that cover a picture, each, with its ruler and caption, taken in by every model as it is."""
    side, area = room_of()
    most = side - 2 * BAND
    columns, rows = spans(size[0], side - BAND), spans(size[1], most)
    while (columns[0][1] - columns[0][0] + BAND) * (rows[0][1] - rows[0][0] + 2 * BAND) > area:
        most -= 64
        rows = spans(size[1], most)
    return [(x0, y0, x1 - x0, y1 - y0) for y0, y1 in rows for x0, x1 in columns]


def plain(image):
    """Nothing to read there, not even faint words or ones that differ from their ground in colour alone: one colour, or a soft ground."""
    for dx, dy in ((1, 0), (0, 1)):
        moved = ImageChops.difference(image, ImageChops.offset(image, dx, dy)).crop((dx, dy, image.width, image.height)).split()
        if sum(ImageChops.lighter(ImageChops.lighter(moved[0], moved[1]), moved[2]).histogram()[6:]) >= 6:
            return False
    return True


PIXELS = 'The numbers below it and at its right are screen pixels (x below, y at the right): a point read there is [x, y] for desktop_act.'


def overview_scale(size):
    """How large the overview of a picture that does not fit in one is drawn: as large as one picture with all its rulers takes in."""
    side, area = room_of()
    beside, below = BAND + RIGHT, BAND + BOTTOM
    # (width * s + beside) * (height * s + below) = area, less what rounding both sides up to a whole pixel can add
    a, b, c = size[0] * size[1], size[0] * below + size[1] * beside, beside * below - (area - side)
    return min((side - beside) / size[0], (side - below) / size[1], (math.sqrt(b * b - 4 * a * c) - b) / (2 * a))


def fits(size):
    """One picture, with its rulers, holds it at its own size."""
    side, area = room_of()
    w, h = size[0] + BAND + RIGHT, size[1] + BAND + BOTTOM
    return w <= side and h <= side and w * h <= area


def present(image, at=(0, 0), changes=None, detail=False, scales=None):
    """What the model gets of a picture: ([(words, picture or None)], sheets). Never only a shrunk copy unless it says so: what one picture cannot hold at
    its own size comes as an overview, with screen pixels on its rulers, and its sharp parts only with `detail` (they are many: six for a 4K screen; a
    region, a cell or a part is the way to one place at full size). `at`: where its corner is on the screen. `changes`: what changed since an earlier look:
    outlined in the overview (what is read stays unmarked), and parts without any are left out. `sheets`: {number or '': (box in the picture, (columns,
    rows))}, for names like C2 or 3:C2: only those of pictures that were sent. `scales`, when given, is filled with {sheet: (screen pixels per pixel of
    the picture sent, (width, height) of that picture)}: what a place named or read in it stands on (aim_gate, 2026-12-06 round 3)."""
    size = f'{image.width}x{image.height} pixels'
    scales = {} if scales is None else scales
    strip, how, sheets = strips(image)
    if strip:
        times = 1 if 'as it is' in how else int(how.rsplit('enlarged ', 1)[1].split(' ')[0])
        scales.update({name: (1 / times, strip.size) for name in sheets})
        return [(f'The picture: {size}, {how}. Places in it: piece:letter, "3:D".' if len(sheets) > 1 else f'The picture: {size}, {how}.', strip)], sheets
    cells = grid(image.size)
    if fits(image.size):
        times = enlargement(image.size)
        sent = ruled(larger(image, times), cells, pixels=(at[0], at[1], times))
        scales[''] = (1 / times, sent.size)
        return [(f'The picture: {size}, {said(times)}. {PIXELS}', sent)], {'': ((0, 0, *image.size), cells)}
    boxes, sheets = tiles(image.size), {'': ((0, 0, *image.size), cells)}
    scale = overview_scale(image.size)
    over = outlined(image, scale, changes or [])
    overview = ruled(over, cells, pixels=(at[0], at[1], over.width / image.width))
    scales[''] = (image.width / over.width, overview.size)
    if not detail:
        return [(f'Picture 1 is an overview: {size} at {round(scale * 100)} % of their size, for where things are; read nothing small from it. {PIXELS}', overview),
                (f'Its {len(boxes)} sharp parts (each pixel as it is) are not sent: detail=true (or detail="full") sends them; region=[x, y, width, height] or region="p12" (a numbered part) '
                 'shows one place at full size; zoom="C2" a cell of this overview.', None)], sheets
    out, empty, same, more = [(f'Picture 1 is an overview: {size} at {round(scale * 100)} % of their size, for where things are; read nothing small from it. {PIXELS} The next ones are its parts, each pixel as it is:', overview)], [], [], []
    for n, (x, y, w, h) in enumerate(boxes, 1):
        part, place = image.crop((x, y, x + w, y + h)), [x + at[0], y + at[1], w, h]
        if changes is not None and not any(inside((x, y, w, h), c) for c in changes):
            same.append(f'{n} {place}')
        elif plain(part):
            empty.append(f'{n} {place}')
        elif len(out) > PARTS:
            more.append(f'{n} {place}')
        else:
            sheets[str(n)] = ((x, y, w, h), grid((w, h)))
            sent = ruled(part, grid((w, h)), f'part {n} of {len(boxes)}   x {place[0]}-{place[0] + w}   y {place[1]}-{place[1] + h}   (cells {n}:A1 …)')
            scales[str(n)] = (1.0, sent.size)
            out.append((f'- picture {len(out) + 1}: part {n} of {len(boxes)}, {place}', sent))
    if empty:
        out.append((f"- nothing to read there, left out: part {', part '.join(empty)}", None))
    if same:
        out.append((f"- unchanged since then, left out: part {', part '.join(same)}", None))
    if more:
        out.append((f"- more than one answer holds, left out: part {', part '.join(more)}; look at them with region=[…]", None))
    return out, sheets


# ---------------------------------------------------------------- what changed
def difference(before, now):
    """255 where any channel of a pixel differs."""
    moved = ImageChops.difference(before, now).convert('RGB').split()
    return ImageChops.lighter(ImageChops.lighter(moved[0], moved[1]), moved[2]).point(lambda v: 255 if v else 0)


def changed_pixels(before, now):
    return difference(before, now).histogram()[255]


def changed(before, now):
    """Boxes (x, y, w, h) of what differs, the largest first, and how many pixels do. Captures are exact: any difference is one."""
    level = difference(before, now)
    total = level.histogram()[255]
    if not total:
        return [], 0
    exact = level.convert('F')          # averages of a block must not be rounded away
    for step in (8, 32, 96):
        boxes = blocks(exact, step, now.size)
        if len(boxes) <= 80:
            break
    # Two boxes that overlap are one change (a menu and its shadow).
    merged = len(boxes) <= 300
    while merged and len(boxes) > 1:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                if inside(boxes[i], boxes[j]):
                    a, b = boxes[i], boxes[j]
                    x, y = min(a[0], b[0]), min(a[1], b[1])
                    boxes[i] = (x, y, max(a[0] + a[2], b[0] + b[2]) - x, max(a[1] + a[3], b[1] + b[3]) - y)
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return sorted(boxes, key=lambda b: -(b[2] * b[3])), total


def blocks(level, step, size):
    small = level.reduce(step)
    width, height = small.size
    hit = [v > 0 for v in small.getdata()]
    seen, boxes = bytearray(width * height), []
    for start in range(width * height):
        if not hit[start] or seen[start]:
            continue
        seen[start] = 1
        stack, x0, y0, x1, y1 = [start], width, height, -1, -1
        while stack:
            at = stack.pop()
            x, y = at % width, at // width
            x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x), max(y1, y)
            for dy in (-2, -1, 0, 1, 2):
                for dx in (-2, -1, 0, 1, 2):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < width and 0 <= ny < height and hit[ny * width + nx] and not seen[ny * width + nx]:
                        seen[ny * width + nx] = 1
                        stack.append(ny * width + nx)
        left, top = x0 * step, y0 * step
        boxes.append((left, top, min(size[0], (x1 + 1) * step) - left, min(size[1], (y1 + 1) * step) - top))
    return boxes


def pairs(before, now, boxes, when, over=True):
    """The largest changes, before and after, at their own size (small ones larger, unmarked), below a small map that says where they are: the picture, how
    many it shows, and whether one was too large for that."""
    side, area = room_of()
    whole = max(now.size) + BAND > side or now.width * now.height > area
    over = None if not over or whole or strips(now)[0] is not None else outlined(now, min(1.0, 560 / now.width, 300 / now.height), boxes)       # the overview of a big one is its map
    rows, height, width, shrunk, most = [], (over.height + 12 if over else 0), max(460, over.width if over else 0), False, 700 if len(boxes) == 1 else 360
    for name, (x, y, w, h) in zip(NAMES[:6], boxes):
        pad = 24
        crop = (max(0, x - pad), max(0, y - pad), min(now.width, x + w + pad), min(now.height, y + h + pad))
        two = [image.crop(crop) for image in (before, now)]
        # one above the other, below the map: w * s * (2 * h * s + top) = area
        (w0, h0), top = two[0].size, 64 + (0 if rows else height)
        scale = min(1.0, side / w0, most / h0, (math.sqrt((top * w0) ** 2 + 8 * w0 * h0 * area) - top * w0) / (4 * w0 * h0))
        times = next((t for t in (4, 3, 2) if t * max(two[0].size) <= (720 if len(boxes) == 1 else 288)), 1)
        if scale < 1:
            two = [p.resize((max(1, round(p.width * scale)), max(1, round(p.height * scale))), Image.LANCZOS) for p in two]
        elif times > 1:
            two = [larger(p, times) for p in two]
        note = '' if scale == times == 1 else f'  ({round(scale * 100)} % of its size)' if scale < 1 else f'  ({times} times)'
        words = f'{name}  before, {when[0]}{note}'
        second = max(two[0].width + 16, round(font(17).getlength(words)) + 24)      # where the second stands, beside the first: each below its words
        beside = second + two[0].width <= side
        need = two[0].height * (1 if beside else 2) + (34 if beside else 64)
        broad = max(width, second + two[0].width if beside else two[0].width)
        if rows and (height + need > side or broad * (height + need) > area):
            break
        shrunk = shrunk or scale < 1
        rows.append((name, words, two, second if beside else 0))
        height, width = height + need, broad
    out = Image.new('RGB', (width, height), PAPER)
    draw, y = ImageDraw.Draw(out), 0
    if over:
        out.paste(over, (0, 0))
        y = over.height + 12
    for name, words, two, second in rows:
        draw.text((2, y + 15), words, fill=INK, font=font(17), anchor='lm')
        out.paste(two[0], (0, y + 30))
        if not second:
            y += two[0].height + 30
            draw.text((2, y + 15), f'{name}  now, {when[1]}', fill=MARK, font=font(17), anchor='lm')
        else:
            draw.text((second, y + 15), f'now, {when[1]}', fill=MARK, font=font(17), anchor='lm')
        out.paste(two[1], (second, y + 30))
        y += two[1].height + 34
    return out, len(rows), shrunk


def outlined(image, scale, boxes):
    """A smaller copy with an outline and a letter for each of these places. What is read is never drawn over."""
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    out = image.copy() if size == image.size else image.resize(size, Image.LANCZOS)
    draw = ImageDraw.Draw(out)
    for name, (x, y, w, h) in zip(NAMES, boxes):
        x0, y0, x1, y1 = round(x * scale) - 3, round(y * scale) - 3, round((x + w) * scale) + 2, round((y + h) * scale) + 2
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(out.width - 1, x1), min(out.height - 1, y1)
        draw.rectangle([x0, y0, max(x0, x1), max(y0, y1)], outline=MARK, width=2)
        at = (x0, y0 - 22) if y0 >= 22 else (x0, y1 + 1) if y1 + 23 <= out.height else (x0 + 4, y0 + 2)
        draw.text(at, name, fill=MARK, font=font(17), stroke_width=2, stroke_fill=(0, 0, 0))
    return out


def crosshair(image, at, reach=90):
    """What lies around a point, enlarged, with the point marked around (not on) it."""
    x, y = at
    crop = (max(0, x - reach), max(0, y - reach), min(image.width, x + reach), min(image.height, y + reach))
    part = image.crop(crop)
    times = max(1, 480 // max(part.size))
    out = larger(part, times)
    draw, cx, cy = ImageDraw.Draw(out), (x - crop[0] + 0.5) * times, (y - crop[1] + 0.5) * times
    for r, width in ((9 * times, 2),):
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(0, 0, 0), width=width + 2)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=MARK, width=width)
    return out
