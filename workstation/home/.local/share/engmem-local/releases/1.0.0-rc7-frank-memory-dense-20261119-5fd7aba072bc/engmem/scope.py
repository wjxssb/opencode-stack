"""Scope identity. Fresh privacy-v2 banks bind all seven identity fields.

Branch and worktree separate engine consolidation as well as canonical readback.
A directory that is not a git checkout is its own project (path identity).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

FIELDS = ("account_id", "project_id", "workspace_id", "repo_id", "branch", "worktree_id", "trust_domain")


def stable_id(prefix, *parts):
    return prefix + "_" + hashlib.sha256("\0".join(str(p) for p in parts).encode()).hexdigest()[:32]


def canonical_remote(remote: str) -> str:
    remote = remote.strip()
    m = re.fullmatch(r"(?:[^/@]+@)?([^/:]+):(.+)", remote)
    if m and "://" not in remote:
        host, path = m.groups()
    elif "://" in remote:
        u = urlsplit(remote)
        host = (u.hostname or "").lower() + (f":{u.port}" if u.port else "")
        path = u.path
    else:
        return "local:" + str(Path(remote).resolve())
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return host.lower() + "/" + path


@dataclass(frozen=True)
class Scope:
    account_id: str
    project_id: str
    workspace_id: str
    repo_id: str | None
    branch: str | None
    worktree_id: str
    trust_domain: str = "host"
    project_label: str = ""

    def as_dict(self):
        d = asdict(self)
        d.pop("project_label")
        return d

    def bank_key(self):
        return tuple(self.as_dict()[field] for field in FIELDS)


def _git(directory, *args):
    try:
        r = subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True, timeout=3,
                           env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def resolve(account_id: str, directory: str, trust_domain: str = "host", *, git=True) -> Scope:
    if not account_id or not directory or not trust_domain:
        raise ValueError("explicit account, directory and trust domain required")
    path = str(Path(directory))
    top = remote = branch = None
    if git and Path(path).is_dir():
        top = _git(path, "rev-parse", "--show-toplevel")
        if top:
            remote = _git(top, "remote", "get-url", "origin")
            branch = _git(top, "rev-parse", "--abbrev-ref", "HEAD")
            # An initialized repository can have a valid symbolic branch before
            # its first commit. Keep the actual HEAD name rather than classifying
            # that new project as an unattested branch.
            if not branch:
                branch = _git(top, "symbolic-ref", "--quiet", "--short", "HEAD")
    if top:
        identity = canonical_remote(remote) if remote else "local-git:" + top
        label = identity.rsplit("/", 1)[-1]
    else:
        identity, label = "dir:" + path, path
    project = stable_id("project", account_id, identity)
    worktree_path = top or path
    return Scope(account_id, project, stable_id("workspace", account_id, worktree_path, trust_domain),
                 stable_id("repo", account_id, identity) if top else None, branch,
                 stable_id("worktree", account_id, identity, worktree_path, trust_domain), trust_domain, label)
