"""Label native pixel crops of bounded shapes in an inspection region, without guessing their meaning."""
import colorsys
from itertools import groupby
import re

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont


MAX_AREA = 640_000
MAX_RUNS = 16_000
MAX_SPOTS = 64
RUN = re.compile(b"\xff+")


def rectangles(crop):
    """Connected edge runs whose top, bottom and side edges enclose a visible rectangle."""
    w, h = crop.size
    if w * h > MAX_AREA or min(w, h) < 8:
        return []
    channels = crop.convert("RGB").filter(ImageFilter.FIND_EDGES).split()
    mask = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    data = mask.point(lambda v: 255 if v >= 22 else 0).tobytes()
    parents, runs, previous = [], [], []

    def root(i):
        while i != parents[i]:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for y in range(1, h - 1):
        start = y * w
        current, j = [], 0
        for edge in RUN.finditer(data, start + 1, start + w - 1):
            if len(runs) >= MAX_RUNS:
                return []
            x0, x1 = edge.start() - start, edge.end() - start
            i = len(runs)
            runs.append((x0, x1, y))
            parents.append(i)
            while j < len(previous) and previous[j][1] < x0:
                j += 1
            k = j
            while k < len(previous) and previous[k][0] <= x1:
                parents[root(previous[k][2])] = root(i)
                k += 1
            current.append((x0, x1, i))
        previous = current

    rows = {}
    for i, (x0, x1, y) in enumerate(runs):
        spans = rows.setdefault(root(i), {})
        l, r, count = spans.get(y, (x0, x1, 0))
        spans[y] = (min(l, x0), max(r, x1), count + x1 - x0)
    boxes = []
    for spans in rows.values():
        t, last = min(spans), max(spans)
        l, r = min(v[0] for v in spans.values()), max(v[1] for v in spans.values())
        width, height = r - l, last - t + 1
        if (min(width, height) < 8 or max(width, height) > 520 or max(width, height) > 22 * min(width, height)
                or l <= 1 or t <= 1 or r >= w - 1 or last >= h - 2):
            continue
        # Antialiasing can extend two corner pixels one row beyond the flat rim.
        # Require an actual long horizontal edge near BOTH ends of this contour.
        rim_depth = max(1, min(3, height // 10))
        top_rim = max(spans[y][2] for y in range(t, t + rim_depth + 1))
        bottom_rim = max(spans[y][2] for y in range(last - rim_depth, last + 1))
        if (min(top_rim, bottom_rim) >= .74 * width
                and sum(right - left for left, right, _ in spans.values()) >= .88 * width * height):
            boxes.append((l, t, r, last + 1))
    if len(boxes) > 192:
        return []
    # A panel contains several other controls. A border enclosing only a
    # glyph or a second bevel should have a single label on its outer edge.
    boxes.sort(key=lambda b: -((b[2] - b[0]) * (b[3] - b[1])))
    unique = []
    for b in boxes:
        if not any(max(abs(i - j) for i, j in zip(b, other)) <= 3 for other in unique):
            unique.append(b)

    def encloses(outer, inner):
        return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]

    parents = [next((j for j in reversed(range(i)) if encloses(unique[j], box)), None)
               for i, box in enumerate(unique)]
    child_counts = [0] * len(unique)
    for j in parents:
        if j is not None:
            child_counts[j] += 1
    picked = [b for i, b in enumerate(unique) if child_counts[i] <= 2
              and (parents[i] is None or child_counts[parents[i]] > 2)]
    if len(picked) > MAX_SPOTS:
        return []
    return sorted(picked, key=lambda b: (b[1] // 3, b[0], b[1]))


def uniform_interior(crop, bounds):
    """Describe a visibly flat interior. Any contrasting glyph or texture disqualifies it."""
    left, top, right, bottom = bounds
    inset = min(3, (right - left) // 6, (bottom - top) // 6)
    if inset < 1:
        return None
    interior = crop.crop((left + inset, top + inset, right - inset, bottom - inset)).convert("RGB")
    extrema = interior.getextrema()
    if any(hi - lo > 5 for lo, hi in extrema):
        return None
    rgb = tuple((lo + hi) // 2 for lo, hi in extrema)
    hue, sat, value = colorsys.rgb_to_hsv(*(v / 255 for v in rgb))
    if value < .14:
        color = "black"
    elif sat < .12:
        color = "white" if value > .85 else "gray"
    else:
        palette = ("red", "orange", "yellow", "green", "green", "green", "cyan", "blue", "blue", "purple", "magenta", "red")
        color = palette[round(hue * 12) % 12]
    return f"{color} #{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def continued_strip(image, requested, client, clear, *, probe_budget=190_000):
    """Extend a clipped row or column only along aligned runs of repeated visible rectangles."""
    l, t, r, b = requested
    width, height = r - l, b - t
    if min(width, height) < 8 or max(width, height) < 1.8 * min(width, height):
        return None
    vertical = height > width

    # In this order a is along the strip and c is across it. This transform is its own inverse.
    def orient(rect):
        l, t, r, b = rect
        return (t, l, b, r) if vertical else rect

    window = orient(client)
    a0, c0, a1, c1 = orient(requested)

    def visible(rect):
        start, cross, end, far = rect
        box = (max(window[0], start), max(window[1], cross), min(window[2], end), min(window[3], far))
        rectangle = orient(box)
        if (box[0] >= box[2] or box[1] >= box[3] or (box[2]-box[0]) * (box[3]-box[1]) > probe_budget
                or not clear(rectangle)):
            return []
        left, top, _, _ = rectangle
        return [orient((left+x, top+y, left+ex, top+ey))
                for x, y, ex, ey in rectangles(image.crop(rectangle))
                if min(ex-x, ey-y) >= 10 and max(ex-x, ey-y) <= 160]

    def adjacent(first, second, *, strict):
        a, c, e, f = first
        aa, cc, ee, ff = second
        pitch, breadth = e-a, f-c
        other_pitch, other_breadth = ee-aa, ff-cc
        smaller = min(breadth, other_breadth)
        ratio = 1.35 if strict else 1.7
        return (0 <= aa-e <= (0.65 if strict else 1.0) * max(pitch, other_pitch)
                and max(pitch, other_pitch) <= ratio * min(pitch, other_pitch)
                and max(breadth, other_breadth) <= ratio * smaller
                and min(f, ff)-max(c, cc) >= (0.76 if strict else 0.5) * smaller)

    pad = min(52, c1-c0)
    seen = [s for s in visible((a0-2, c0-pad, a1+2, c1+pad))
            if min(s[2], a1)-max(s[0], a0) >= .45*(s[2]-s[0])
            and min(s[3], c1)-max(s[1], c0) >= .4*(s[3]-s[1])]
    seeds = {s for first in seen for second in seen if adjacent(first, second, strict=True) for s in (first, second)}
    if len(seeds) < 2:
        return None
    step = max(s[2]-s[0] for s in seeds)
    breadth = max(s[3]-s[1] for s in seeds)
    lo, hi = min(s[1] for s in seeds), max(s[3] for s in seeds)
    if hi-lo > 3.4*breadth:
        return None
    reach = min(1024, 32*step)
    probe_start = max(window[0], min(s[0] for s in seeds) - reach)
    probe_end = min(window[2], max(s[2] for s in seeds) + reach)
    boxes = visible((probe_start, lo-breadth-4, probe_end, hi+breadth+4))
    # At least three near-equal shapes with a repeating pitch must support each lane.
    following = {s: [n for n in boxes if adjacent(s, n, strict=True)] for s in boxes}
    stable = set()
    for source, neighbors in following.items():
        for middle in neighbors:
            for end in following[middle]:
                if abs((middle[0]-source[0]) - (end[0]-middle[0])) <= .25 * (middle[0]-source[0]):
                    stable.update((source, middle, end))
    reached = stable & seeds
    if len(reached) < 2:
        return None

    def peers(first, second):
        # Same physical row of a parallel lane: both sides already belong to a repeated run.
        a, c, e, f = first
        aa, cc, ee, ff = second
        return (abs(a-aa) <= .22*min(e-a, ee-aa) and abs(e-ee) <= .22*min(e-a, ee-aa)
                and 0 <= cc-f <= .55*min(f-c, ff-cc))

    connected, pending = {next(iter(reached))}, []
    pending.extend(connected)
    while pending:
        current = pending.pop()
        for other in stable - connected:
            if (adjacent(current, other, strict=False) or adjacent(other, current, strict=False)
                    or peers(current, other) or peers(other, current)):
                connected.add(other)
                pending.append(other)
    if not reached.issubset(connected):
        return None  # Two different runs were seen; don't guess which the caller meant.
    start, end = min(s[0] for s in connected), max(s[2] for s in connected)
    near, far = min(s[1] for s in connected), max(s[3] for s in connected)
    if (start >= a0-2 and end <= a1+2) or far-near > 3.4*breadth:
        return None
    if (probe_start > window[0] and start - probe_start <= step * 1.65 or
            probe_end < window[2] and probe_end - end <= step * 1.65):
        return None  # The run may continue beyond the inspected pixels.
    bounds = orient((max(window[0],start-3), max(window[1],near-3), min(window[2],end+3), min(window[3],far+3)))
    if not clear(bounds):
        return None
    left, top, _, _ = bounds
    local = [(x-left,y-top,ex-left,ey-top) for x,y,ex,ey in map(orient,connected)]
    return bounds, sorted(local, key=lambda b:(b[1]//3, b[0], b[1]))


def sheet(crop, boxes, first_label=1, *, fit_native_labels=False, stamp=None):
    """Preserve RGB and enlarge small glyphs. Captions sit outside the source pixels. stamp: the crop's
    opencode.screen-geometry/1; each tile is then stamped as it is cut, resized and placed (image.info["tiles"]:
    label, box on the sheet, geometry), so a point read off a tile maps to the root pixel it shows."""
    cell_w, cell_h = 106, 74
    if fit_native_labels:
        widths = sorted(right - left for left, _, right, _ in boxes)
        cell_w = min(204, max(cell_w, round(widths[len(widths) // 2] * 1.5) + 8))
    cols = min(len(boxes), 7, 820 // cell_w)
    positions = [(i % cols, i // cols) for i in range(len(boxes))]
    if fit_native_labels:
        # Dense keypads and tables are easier to compare with the client when each
        # physical row stays together. Irregular contours keep the compact sheet.
        rows = [list(row) for _,row in groupby(boxes, key=lambda b:b[1]//3)]
        widest = max(map(len,rows))
        if (len(rows)>=4 and 2<=widest<=cols and sum(len(row)==widest for row in rows)>=len(rows)*.75 and
                len(rows)*cell_h<=1200):
            cols = widest
            positions = [(x,y) for y,row in enumerate(rows) for x in range(len(row))]
    image = Image.new("RGB", (cols * cell_w, (positions[-1][1]+1) * cell_h), "#e8e8e8")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 15)
    except OSError:
        font = ImageFont.load_default()
    placed = []
    for i, rect in enumerate(boxes):
        col, row = positions[i]
        left, top = col * cell_w, row * cell_h
        draw.rectangle((left, top, left+cell_w-1, top+cell_h-1), outline="#b9bec4")
        label = f"s{first_label + i}"
        label_width = draw.textbbox((0, 0), label, font=font)[2]
        draw.text((left + (cell_w-label_width)//2, top), label, fill="#16283b", font=font)
        tile = crop.crop(rect)
        scale = min(4, (cell_w - 8) / tile.width, (cell_h - 24) / tile.height)
        tile = tile.resize((max(1, round(tile.width * scale)), max(1, round(tile.height * scale))),
                           Image.Resampling.NEAREST if scale >= 1 else Image.Resampling.LANCZOS)
        at = (left + (cell_w - tile.width) // 2, top + 20 + (cell_h - 22 - tile.height) // 2)
        image.paste(tile, at)
        if stamp is not None:
            import coordinate_mapping as cm
            l, t, r, b = rect
            st = cm.placed(cm.scaled(cm.cropped(stamp, [l, t, r - l, b - t]), tile.size), image.size, at)
            placed.append({"label": label, "box": [at[0], at[1], tile.width, tile.height], "geometry": st})
    if stamp is not None:
        image.info["tiles"] = placed
    return image
