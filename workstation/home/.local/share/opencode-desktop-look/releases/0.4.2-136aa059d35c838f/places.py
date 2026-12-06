"""Where a part is that an application tells of: from its own measures to the screen's pixels. Nothing here talks to anybody."""


def fit(frame, relative, box, outer):
    """(scale, dx, dy): what is at (x, y) for the application is at (x * scale + dx, y * scale + dy) on the screen. None when the window it tells of is not the
    one that is there. GTK 4 tells places within its own window, others on the screen; on a 200 % screen all of them tell half the pixels."""
    if not frame:
        return None
    for base in (box, outer):
        for scale in (1, 2, 3):
            if abs(frame[2] * scale - base[2]) <= 4 * scale and abs(frame[3] * scale - base[3]) <= 4 * scale:
                if relative:
                    return scale, base[0] - frame[0] * scale, base[1] - frame[1] * scale
                # On the screen; a title bar the desktop draws may be counted or not.
                if abs(base[0] - frame[0] * scale) <= 60 * scale and abs(base[1] - frame[1] * scale) <= 60 * scale:
                    return scale, 0, 0
    if not relative:
        # The window without its title bar.
        x, y, w, h = frame
        for scale in (1, 2, 3):
            if box[0] <= x * scale + 2 and box[1] <= y * scale + 2 and (x + w) * scale <= box[0] + box[2] + 2 and (y + h) * scale <= box[1] + box[3] + 2 and w * scale >= box[2] - 8 * scale:
                return scale, 0, 0
    return None


def alike(size, popup, scale=None):
    """A menu that an application tells of is this window of the screen: GTK 4 tells its size, not where it is."""
    return any(abs(size[0] * k - popup[0]) <= 2 * k and abs(size[1] * k - popup[1]) <= 2 * k for k in ((scale,) if scale else (1, 2, 3)))


def place(part, frame, relative, box, outer, popups):
    """(box, the point to aim at) of a part on the screen, or None when that is not certain. `popups` are the boxes of its application's own open menus."""
    if not part.get('box') or not part.get('point'):
        return None
    (x, y, w, h), (px, py) = part['box'], part['point']
    if part.get('root'):
        hits = [p for p in popups if alike(part['root'], p[2:])]
        if len(hits) != 1:
            return None
        scale = next(k for k in (1, 2, 3) if alike(part['root'], hits[0][2:], k))
        dx, dy = hits[0][:2]
    else:
        found = fit(frame, relative, box, outer)
        if found is None:
            return None
        scale, dx, dy = found
    return (round(x * scale + dx), round(y * scale + dy), round(w * scale), round(h * scale)), (round(px * scale + dx), round(py * scale + dy))
