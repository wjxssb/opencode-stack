"""What an APK says it is: its package name and version, read from its binary manifest (standard library only)."""
import struct
import zipfile


def identity(path):
    """{"package", "version", "code"}; what cannot be read is None."""
    said = {"package": None, "version": None, "code": None}
    try:
        with zipfile.ZipFile(path) as z:
            data = z.read("AndroidManifest.xml")
        strings, at = [], 8
        while at + 8 <= len(data):
            kind, head, size = struct.unpack_from("<HHI", data, at)
            if size < 8:
                break
            if kind == 0x0001:
                strings = pool(data, at)
            elif kind == 0x0102:  # the first element is <manifest>
                body = at + head
                start, width, count = struct.unpack_from("<HHH", data, body + 8)
                for i in range(count):
                    _, name, raw, _, _, typed, value = struct.unpack_from("<iiiHBBi", data, body + start + i * width)
                    key = {"package": "package", "versionName": "version", "versionCode": "code"}.get(strings[name])
                    if key:
                        said[key] = strings[value] if typed == 3 else strings[raw] if raw >= 0 else value
                break
            at += size
    except (OSError, KeyError, IndexError, ValueError, struct.error, zipfile.BadZipFile):
        pass
    return said


def pool(data, at):
    count, _, flags, start, _ = struct.unpack_from("<IIIII", data, at + 8)
    found = []
    for offset in struct.unpack_from(f"<{count}I", data, at + 28):
        p = at + start + offset
        if flags & 0x100:  # UTF-8: the length in characters, then in bytes, each in one or two bytes
            p += 2 if data[p] & 0x80 else 1
            size = data[p]
            p += 1
            if size & 0x80:
                size = (size & 0x7F) << 8 | data[p]
                p += 1
            found.append(data[p:p + size].decode("utf-8", "replace"))
        else:
            size = struct.unpack_from("<H", data, p)[0]
            p += 2
            found.append(data[p:p + size * 2].decode("utf-16-le", "replace"))
    return found
