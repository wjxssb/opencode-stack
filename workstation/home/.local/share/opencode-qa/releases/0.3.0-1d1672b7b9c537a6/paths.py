"""Where a picture or recording is: a file path, or the `media:` handle (or archive path) every picture in a session
carries (screenshots of the web, desktop and sandbox tools, renders, canvas exports, attachments). So the same
measurements close the loop on whatever any tool showed (2026-12-06: 通用到 computer use、网页视觉、设计视觉)."""
import os
import re
from pathlib import Path

HANDLE = re.compile(r"^media:([a-f0-9]{12,64})$")


def archive_dir() -> Path:
    if os.environ.get("QA_MEDIA_ARCHIVE"):
        return Path(os.environ["QA_MEDIA_ARCHIVE"])
    import pwd
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    return data / "opencode/media-archive"


def resolve(text) -> Path:
    """A path (~ expanded) or a media: handle → an existing file. Raises FileNotFoundError with what was tried."""
    s = str(text or "").strip()
    m = HANDLE.match(s)
    if m:
        d = archive_dir()
        hits = sorted(p for p in d.glob(m.group(1) + "*") if p.is_file()) if d.is_dir() else []
        if len(hits) == 1 or len({h.stem for h in hits}) == 1:
            return hits[0]          # one hash stored under several extensions is the same bytes
        if not hits:
            raise FileNotFoundError(f"{s}: no file in the media archive {d} starts with that hash")
        raise FileNotFoundError(f"{s}: {len(hits)} archive files start with that hash; give more of it")
    p = Path(s).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"{p}: not a file (give a path or a media: handle from a tool's picture)")
    return p.resolve()
