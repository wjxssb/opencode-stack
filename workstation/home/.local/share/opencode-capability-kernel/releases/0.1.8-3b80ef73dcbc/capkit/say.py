"""How a refusal reads in a terminal row: paths as a person writes them, lists without brackets and cut to a line.

The full values stay in the structured result (a caller that needs every item reads them there)."""
import os

HOME = os.path.expanduser("~")


def short(path, width: int = 56) -> str:
    """~ for the home folder; the middle left out when the path is long."""
    p = str(path)
    if p == HOME or p.startswith(HOME + os.sep):
        p = "~" + p[len(HOME):]
    if len(p) <= width:
        return p
    name = os.path.basename(p)
    if len(name) > 28:  # content-addressed names: both ends identify the file
        stem, ext = os.path.splitext(name)
        name = stem[:10] + "…" + stem[-6:] + ext
    folder, room = os.path.dirname(p), width - len(name) - 1
    if len(folder) <= room:
        return folder + os.sep + name
    head = folder[:max(8, room - 2)]
    cut = head.rfind(os.sep)
    return (head[:cut] if cut > 0 else head) + os.sep + "…" + os.sep + name


def listed(items, limit: int = 12) -> str:
    """a, b, c … and 7 more"""
    items = [str(i) for i in items]
    more = len(items) - limit
    return ", ".join(items[:limit]) + (f" … and {more} more" if more > 0 else "") if items else "none"
