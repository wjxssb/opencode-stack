"""The watch's screen as a picture of what the wearer sees: the raw frame, cut to the round glass, as PNG (standard library only)."""
import math
import struct
import zlib


def frames(data):
    """Splits what `screencap` (without -p) wrote, one frame after another: [(width, height, rgba bytes)]."""
    out, at = [], 0
    while at + 16 <= len(data):
        w, h, fmt, _ = struct.unpack_from("<IIII", data, at)
        size = w * h * 4
        if fmt not in (1, 2) or not 0 < w < 4096 or not 0 < h < 4096 or at + 16 + size > len(data):
            break
        out.append((w, h, data[at + 16:at + 16 + size]))
        at += 16 + size
    return out


def dark(frame):
    """Whether nothing on it can be seen."""
    w, h, px = frame
    body = bytearray(px)
    del body[3::4]
    return max(body) <= 10


def rows(frame, circle=True):
    """The frame's rows; outside the circle transparent, the edge smoothed."""
    w, h, px = frame
    out = []
    r = min(w, h) / 2
    for y in range(h):
        row = bytearray(px[y * w * 4:(y + 1) * w * 4])
        row[3::4] = b"\xff" * w
        if circle and w == h:
            dy = abs(y + 0.5 - r)
            half = math.sqrt(max(0.0, r * r - dy * dy))
            left = r - half
            cut = int(left)
            row[:cut * 4] = bytes(cut * 4)
            row[(w - cut) * 4:] = bytes(cut * 4)
            edge = int(255 * (1 - (left - cut)))
            if cut < w // 2:
                row[cut * 4 + 3] = edge
                row[(w - 1 - cut) * 4 + 3] = edge
        out.append(bytes(row))
    return out


def png(lines, width):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, len(lines), 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + x for x in lines), 6)) + chunk(b"IEND", b""))


def picture(shots, per_row=4, gap=12):
    """One PNG of the frames, in reading order."""
    w, h = shots[0][:2]
    n = min(per_row, len(shots))
    width = n * w + (n - 1) * gap
    lines = []
    for at in range(0, len(shots), per_row):
        group = [rows(f) for f in shots[at:at + per_row]]
        if lines:
            lines += [bytes(width * 4)] * gap
        for y in range(h):
            line = bytes(gap * 4).join(g[y] for g in group)
            lines.append(line + bytes(width * 4 - len(line)))
    return png(lines, width)
