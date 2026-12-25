"""Observe a selected native tab revealing a control on the same private screen."""
import hashlib
import os
import shutil
import unicodedata

CHILD_ROLES = {"check box", "toggle button", "radio button", "switch", "spin button", "combo box"}
TAB = "page tab"


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def key(name):
    clean = " ".join(unicodedata.normalize("NFKC", name or "").lower().split())
    return digest(clean) if 2 <= len(clean) <= 64 else None


def executable(command):
    """Identify a program build. Only path/inode metadata are read, never file contents or document arguments."""
    if not command:
        return None
    program = shutil.which(command[0])
    if not program:
        return None
    files = [program]
    name = os.path.basename(os.path.realpath(program))
    if name.startswith("python") or name in {"node", "bun"}:
        script = next((part for part in command[1:] if part not in ("-B", "-I", "-u")), "")
        if not os.path.isabs(script) or not script.lower().endswith((".py", ".pyw", ".js", ".mjs")):
            return None
        files.append(script)
    elif name in {"sh", "bash", "zsh", "env", "flatpak", "bwrap"}:
        return None
    try:
        parts = []
        for file in files:
            meta = os.stat(file)
            parts.extend((os.path.realpath(file), str(meta.st_dev), str(meta.st_ino), str(meta.st_size), str(meta.st_mtime_ns)))
        return digest("\0".join(parts))
    except OSError:
        return None


def screen(program, parts):
    if not program or not parts or parts.get("partial") or parts.get("modal"):
        return None
    windows = {(w["name"], w["dest"], w["path"]) for p in parts["items"]
               if (w := p.get("window")) and w.get("name") and w.get("dest") and w.get("path")}
    if len(windows) != 1:
        return None
    window, dest, path = next(iter(windows))
    tabs = {}
    children = set()
    by_tab = {}
    duplicates = set()
    for p in parts["items"]:
        owner = p.get("window") or {}
        if (owner.get("dest"), owner.get("path")) != (dest, path) or "disabled" in p.get("states", ()):
            continue
        label = key(p.get("name"))
        if not label or not p.get("path") or not p.get("dest"):
            continue
        if p["role"] == TAB:
            if label in tabs:
                duplicates.add(label)
            tabs[label] = (p["id"], p["dest"], p["path"], "selected" in p["states"])
        elif p["role"] in CHILD_ROLES:
            children.add(label)
            if p.get("tab_parent"):
                by_tab.setdefault(tuple(p["tab_parent"]), set()).add(label)
    for duplicate in duplicates:
        tabs.pop(duplicate)
    if not 1 <= len(tabs) <= 32 or len(children) > 80:
        return None
    return {"app": digest(program + "\0" + window), "window": (dest, path), "tabs": tabs, "children": children, "by_tab": by_tab, "gen": parts["gen"]}


def transition(before, after, target):
    if not before or not after or before["app"] != after["app"] or before["window"] != after["window"] or before["gen"] >= after["gen"]:
        return None
    label = key(target.get("name"))
    a, b = before["tabs"].get(label), after["tabs"].get(label)
    if not a or not b or a[1:3] != b[1:3] or (target.get("dest"), target.get("path")) != a[1:3] or a[3]:
        return None
    if not b[3]:
        selected_before = {v[1:3] for v in before["tabs"].values() if v[3]}
        selected_after = {v[1:3] for v in after["tabs"].values() if v[3]}
        if len(selected_before) == 1 and selected_after == selected_before:
            return {"app": after["app"], "tab": label, "outcome": "still_unselected"}
        return None
    # A notification or another panel becoming visible at the same time cannot teach a route.
    children = after["by_tab"].get(b[1:3], set())
    return {"app": after["app"], "tab": label, "revealed": sorted(children - before["children"])[:12],
            "visible": sorted(children)}


def lookup(current, words):
    wanted = key(words) if isinstance(words, str) else None
    if not current or not wanted or wanted in current["children"]:
        return None
    tabs = [{"part": t[0], "key": label} for label, t in current["tabs"].items() if not t[3]]
    return {"app": current["app"], "wanted": wanted, "tabs": tabs} if tabs else None
