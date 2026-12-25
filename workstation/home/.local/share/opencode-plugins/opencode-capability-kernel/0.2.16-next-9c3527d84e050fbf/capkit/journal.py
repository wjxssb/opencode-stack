"""The kernel's record of what it keeps, as one protocol (2026-12-15, review 40b, findings 7, 11 and 12).

THE LEDGER IS THE RECORD. kernel/events.jsonl is a chain of entries; each entry carries
  seq      its place (1, 2, 3, ... without a gap),
  prev     the sha256 of the line before it ("0" * 64 for the first),
  changes  what it changed in the kept state (ops below), so that the state is rebuilt from the ledger alone,
  state    the sha256 of the state it leaves (digest()),
and whatever the change says of itself (op, id, version, ...). An entry is made by one append of a whole line, fsynced, put in the ledger's place
whole (store.Ledger.append_entry): that append is the change. Before it nothing changed, after it the change is made, whatever stops where.

kernel/state.json is a checkpoint of the state the ledger leaves at one of its entries: {schema, seq, head (the sha256 of that entry's line),
digest, ...the state}. It is written after the append, and only ever says what the ledger says: one that lags is brought level from the ledger,
one that is gone is rebuilt from it, and one that says something else (parseable or not, partial or whole) is refused, never believed.

Every reader and writer goes through fold(): every line of the ledger is read and checked (its place, the line before it, its changes leading to
the state it names), not only the last one. A ledger broken anywhere is refused as a whole.

ops: ["set", path, value]  ["del", path]  ["tail", path, k, items] (a list: its first k items dropped, items appended)
path: a list of dict keys from the state's top."""
from __future__ import annotations

import hashlib
import json

from capkit.store import canonical, sha256_bytes

ZERO = "0" * 64
EMPTY: dict = {"caps": {}}


class Broken(ValueError):
    """The ledger (or a checkpoint) is not what the kernel wrote: `at` is the entry (1-based) where it stops being so."""

    def __init__(self, at: int, why: str):
        super().__init__(f"entry {at}: {why}")
        self.at, self.why = at, why


def plain(x):
    return json.loads(json.dumps(x, default=str))


def digest(state: dict) -> str:
    return hashlib.sha256(canonical(state)).hexdigest()


def diff(before, after, path=()) -> list:
    """The ops that make `after` of `before` (both plain JSON)."""
    if isinstance(before, dict) and isinstance(after, dict):
        ops = []
        for k in before:
            if k not in after:
                ops.append(["del", [*path, k]])
        for k, v in after.items():
            if k not in before:
                ops.append(["set", [*path, k], v])
            elif before[k] != v:
                ops.extend(diff(before[k], v, (*path, k)))
        return ops
    if isinstance(before, list) and isinstance(after, list) and before != after:
        # failures, approvals, fixes...: appended to, and their oldest dropped past a limit
        for k in range(len(before) + 1):
            kept = before[k:]
            if after[:len(kept)] == kept:
                return [["tail", list(path), k, after[len(kept):]]]
    if before == after and type(before) is type(after):
        return []
    return [["set", list(path), after]]


def _at(doc, path):
    for k in path:
        if not isinstance(doc, dict) or k not in doc:
            raise KeyError(k)
        doc = doc[k]
    return doc


def apply(doc: dict, ops: list) -> dict:
    """`doc` with the ops done to it (in place; returned). An op that does not fit the state raises KeyError/TypeError/ValueError."""
    for op in ops:
        if not isinstance(op, list) or not op or op[0] not in ("set", "del", "tail"):
            raise ValueError(f"not an op: {str(op)[:80]}")
        kind, path = op[0], op[1]
        if not isinstance(path, list) or not all(isinstance(k, str) for k in path):
            raise ValueError("an op's path is a list of keys")
        if kind == "set" and not path:
            if not isinstance(op[2], dict):
                raise TypeError("the state is an object")
            doc.clear()
            doc.update(json.loads(json.dumps(op[2])))
            continue
        if not path:
            raise ValueError(f"{kind} of the whole state")
        parent = _at(doc, path[:-1])
        if not isinstance(parent, dict):
            raise TypeError("not an object")
        if kind == "set":
            parent[path[-1]] = json.loads(json.dumps(op[2]))
        elif kind == "del":
            if path[-1] not in parent:
                raise KeyError(path[-1])
            del parent[path[-1]]
        else:
            k, items = op[2], op[3]
            lst = parent.get(path[-1])
            if not isinstance(lst, list) or not isinstance(k, int) or not isinstance(items, list) or not 0 <= k <= len(lst):
                raise TypeError("a tail op on something that is not such a list")
            parent[path[-1]] = lst[k:] + json.loads(json.dumps(items))
    return doc


def well_formed(state) -> str | None:
    """What makes a state one this kernel could have written, or None. (The digest says it is what the ledger says; this says the ledger never
    named something no command makes: a capability without versions, an active version it does not have.)"""
    if not isinstance(state, dict) or not isinstance(state.get("caps"), dict):
        return "it has no capabilities object"
    for cid, c in state["caps"].items():
        if not isinstance(c, dict) or c.get("id") != cid:
            return f"capability {cid!r} is not an object with its own id"
        if not isinstance(c.get("versions"), dict) or not all(isinstance(v, dict) for v in c["versions"].values()):
            return f"capability {cid!r} has no versions object"
        if not isinstance(c.get("state"), str):
            return f"capability {cid!r} has no state"
        for k in ("active", "pinned"):
            if c.get(k) is not None and c.get(k) not in c["versions"]:
                return f"capability {cid!r}: its {k} version {c.get(k)!r} is not one of its versions"
        for ver, v in c["versions"].items():
            if not isinstance(v.get("dir"), str) or not isinstance(v.get("manifest"), dict):
                return f"capability {cid!r} {ver}: no package folder or manifest"
        for k in ("failures", "fixes", "lessons", "approvals"):
            if k in c and not isinstance(c[k], list):
                return f"capability {cid!r}: {k} is not a list"
    return None


def fold(lines: list[bytes]) -> tuple[dict, int, str, list[str]]:
    """(the state the ledger leaves, its last seq, the sha256 of its last line, the state digest after each entry). Every line is checked: it parses,
    follows the line before it, has its place, and its changes lead to the state it names. Raises Broken where it does not."""
    state, prev, after = json.loads(json.dumps(EMPTY)), ZERO, []
    for i, line in enumerate(lines, 1):
        try:
            e = json.loads(line)
        except ValueError:
            raise Broken(i, "not a whole JSON line") from None
        if not isinstance(e, dict):
            raise Broken(i, "not an entry")
        if e.get("prev") != prev:
            raise Broken(i, "it does not follow the line before it (that line was changed, or one was taken out or put in)")
        if e.get("seq") != i:
            raise Broken(i, f"its place is {e.get('seq')!r}, not {i}")
        if not isinstance(e.get("changes"), list) or not isinstance(e.get("state"), str):
            raise Broken(i, "it does not say what it changed (an entry of no kernel that keeps this ledger)")
        try:
            apply(state, e["changes"])
        except (KeyError, TypeError, ValueError, IndexError) as x:
            raise Broken(i, f"its changes do not fit the state before it ({x})") from None
        d = digest(state)
        if d != e["state"]:
            raise Broken(i, "its changes do not lead to the state it names")
        why = well_formed(state)
        if why:
            raise Broken(i, f"it leaves a state no command makes: {why}")
        after.append(d)
        prev = sha256_bytes(line)
    return state, len(lines), prev, after


def checkpoint(state: dict, seq: int, head: str, schema: str, **more) -> dict:
    return {"schema": schema, "seq": seq, "head": head, "digest": digest(state), **more, **state}


CHECKPOINT_KEYS = ("schema", "seq", "head", "digest", "kernel", "updated")


def content_of(doc: dict) -> dict:
    """The kept state in a checkpoint: all but its own record."""
    return {k: v for k, v in doc.items() if k not in CHECKPOINT_KEYS}


def check_checkpoint(doc, schema: str, seq: int, head: str, after: list[str], lines: list[bytes]) -> str | None:
    """None when the checkpoint says what the ledger says at its entry (it may lag the ledger: the caller brings it level); else what is wrong.
    A checkpoint ahead of the ledger means the ledger lost entries: nothing is taken from either."""
    if not isinstance(doc, dict) or doc.get("schema") != schema:
        return "it is not a state this kernel writes"
    n = doc.get("seq")
    if not isinstance(n, int) or n < 0:
        return "it names no entry of the ledger"
    if n > seq:
        return f"it is the state after entry {n} and the ledger ends at entry {seq}: the ledger lost entries"
    if n == 0:
        return None if content_of(doc) == EMPTY and doc.get("head") == ZERO else "it holds a state no entry of the ledger made"
    if doc.get("head") != sha256_bytes(lines[n - 1]):
        return f"it names entry {n} of another ledger"
    if digest(content_of(doc)) != after[n - 1] or doc.get("digest") != after[n - 1]:
        return f"it is not the state entry {n} left (changed, or partly written by somebody else)"
    return None
