"""Which paths a capability may touch, and how a refusal reads.

A capability writes only inside its roots (OPENCODE_CAP_ROOTS). It may also read, never write, from the folders the
agent's other tools leave files in (OPENCODE_CAP_READ_ROOTS, set by capctl): a screenshot the agent just took or an
image it just generated is opened where it is, instead of being refused until someone copies it (2026-11-10: GIMP
refused a screen-journal object the agent had captured a moment before).

A refusal is one short line for a terminal row; the full path and the folders stay in the structured result.
"""
import json
import os
from pathlib import Path

from capkit.mcp_stdio import ToolError
from capkit.say import short


def inside(real: str, roots: list[str]) -> bool:
    return any(real == r or real.startswith(r + os.sep) for r in roots)


class Roots:
    def __init__(self, write: list[str], read: list[str] = ()):
        self.write = [str(Path(r).expanduser().resolve()) for r in write]
        self.read = [str(Path(r).expanduser().resolve()) for r in read]
        # how the host names the place a session should put its files (set by capctl); without it, the first root
        hint = os.environ.get("OPENCODE_CAP_WORK_HINT")
        self.where = f"in {hint}" if hint else f"under {short(self.write[0])}" if self.write else None
        self.into = f"into {hint}" if hint else f"under {short(self.write[0])}" if self.write else None

    @classmethod
    def from_env(cls) -> "Roots":
        return cls(json.loads(os.environ.get("OPENCODE_CAP_ROOTS", "[]")), json.loads(os.environ.get("OPENCODE_CAP_READ_ROOTS", "[]")))

    def _real(self, path) -> str:
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ToolError("PATH_INVALID", "use an absolute path")
        return os.path.realpath(path)

    def writable(self, path: str) -> str:
        """A path this capability may create or change."""
        real = self._real(path)
        if not inside(real, self.write):
            raise ToolError("PATH_OUTSIDE_ROOTS", f"{short(path)} is outside the work folder",
                            next_action=f"use a path {self.where}" if self.where else None, path=path, roots=self.write)
        return real

    def readable(self, path: str) -> str:
        """An existing file to take as input: in a work folder, or where the agent's other tools keep their output."""
        real = self._real(path)
        if not inside(real, self.write) and not inside(real, self.read):
            raise ToolError("PATH_OUTSIDE_ROOTS", f"{short(path)} is not in a folder this tool reads",
                            next_action=f"copy it {self.into}, then use that path" if self.into else None,
                            path=path, roots=self.write, read_roots=self.read)
        if not os.path.isfile(real):
            raise ToolError("FILE_NOT_FOUND", f"no file at {short(path)}", path=path)
        return real

    def owned(self, path: str) -> bool:
        """True when the file is in a work folder (it stays where it is); False when it is another tool's output."""
        return inside(os.path.realpath(path), self.write)
